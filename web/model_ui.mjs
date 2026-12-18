import { IMAGE_MODELS } from "./image_models.mjs";

export function modelPolicy(model, mode = "pixels") {
    const banana = model.startsWith("T香蕉");
    const native=IMAGE_MODELS.hc_native[model];
    const hc = model.startsWith("s-") || Boolean(native);
    const kr25 = IMAGE_MODELS.kr25[model];
    const sync = IMAGE_MODELS.sync[model];
    const aistars = IMAGE_MODELS.aistars[model];
    return {
        max: aistars ? aistars.references : banana ? 14 : hc ? 15 : 16,
        ratios: aistars?.ratios || IMAGE_MODELS.banana_ratios[model] || ["1:1","3:4","4:3","9:16","16:9"],
        resolutions: aistars?.resolutions || ["1K","2K","4K"],
        visible: new Set([
            "reference_count",
            ...(native ? ["background","output_format"] : []),
            ...((sync?.auto || kr25 || (!sync && !aistars && !banana && !hc)) ? ["size_mode"] : []),
            ...(!aistars && (hc || ((sync || kr25) && mode !== "auto") || (!banana && mode === "pixels")) ? ["pixel_size", "width", "height"] : []),
            ...(aistars || banana || (!kr25 && !sync && !hc && mode === "ratio") ? ["aspect_ratio", "image_size"] : []),
            ...(aistars ? ["reference_urls"] : sync ? (sync.qualities.length ? ["quality"] : []) : !banana ? ["quality", "reference_urls"] : []),
        ]),
        qualities: native ? ["",...native.qualities] : kr25 ? ["",...kr25.qualities] : sync ? ["", ...sync.qualities] : ["", "auto", "low", "medium", "high", ...(hc && model !== "s-gpt-image-2" ? ["xhigh", "max"] : [])],
    };
}

const parameters = ["size_mode", "pixel_size", "width", "height", "aspect_ratio", "quality", "image_size", "reference_urls","background","output_format"];
const widget = (node, name) => node.widgets?.find(w => w.name === name);

export function syncModelUI(node, notify = () => {}, restoring = false) {
    const model = widget(node, "model").value;
    const pixelsOnly=IMAGE_MODELS.sync[model] && !IMAGE_MODELS.sync[model].auto;
    const policy = modelPolicy(model, pixelsOnly ? 'pixels' : widget(node, "size_mode")?.value);
    // Linked models can be computed upstream. Keep their parameter choices
    // available until backend validation resolves the actual model.
    if (node.inputs?.some(i => i.name === "model_input" && i.link != null)) {
        policy.max = 16;
        for (const name of parameters) policy.visible.add(name);
        policy.qualities = ["", "auto", "low", "medium", "high", "xhigh", "max"];
        policy.ratios = [...new Set(Object.values(IMAGE_MODELS.banana_ratios).flat())];
        policy.resolutions = ["1K","2K","4K","8K"];
    }
    // New task nodes use numeric dimensions. Hide the compatibility field at
    // the base policy level, so later model/UI refreshes cannot reveal it.
    if (widget(node, "width") && widget(node, "height")) policy.visible.delete("pixel_size");
    if (!restoring && IMAGE_MODELS.sync[model] && widget(node,"reference_urls")?.value?.trim()) {
        notify("此同步型号仅支持本地IMAGE参考图，请先清空reference_urls，再切换模型；原内容已保留。");
        return false;
    }
    if (!restoring && model.startsWith("T香蕉") && widget(node, "reference_urls")?.value?.trim()) {
        notify("香蕉不支持 URL 参考图，请先清空 reference_urls，再切换模型；原内容已保留。");
        return false;
    }
    const sizeMode=widget(node,"size_mode");
    if(sizeMode) {const constrained=IMAGE_MODELS.kr25[model] || IMAGE_MODELS.sync[model]?.auto;sizeMode.options.values=constrained?["pixels","auto"]:["pixels","ratio","auto"];if(constrained && sizeMode.value==="ratio")sizeMode.value="pixels";}
    if(sizeMode && pixelsOnly){sizeMode.options.values=['pixels'];sizeMode.value='pixels';}
    const countWidget = widget(node, "reference_count");
    const count = Math.max(0, Math.min(policy.max, Math.round(Number(countWidget.value) || 2)));
    const removed = (node.inputs || []).filter(input => {
        const m = /^image_(\d+)$/.exec(input.name);
        return m ? Number(m[1]) > count : parameters.includes(input.name) && !policy.visible.has(input.name);
    });
    // Refuse a switch that would discard wiring. During load preserve links and
    // let backend validation identify the incompatible workflow instead.
    if (removed.some(input => input.link != null)) {
        if (!restoring) {
            notify("请先断开不兼容的图片/参数连线，再切换模型或减少参考图端口；现有连线已保留。");
            return false;
        }
    }
    for (let i = (node.inputs?.length || 0) - 1; i >= 0; i--) {
        if (removed.includes(node.inputs[i]) && node.inputs[i].link == null) node.removeInput(i);
    }
    for (let i = 1; i <= count; i++) {
        if (!node.inputs?.some(input => input.name === `image_${i}`)) node.addInput(`image_${i}`, "IMAGE");
    }
    countWidget.value = Math.max(1,count);
    countWidget.options.max = Math.max(1,policy.max);
    for(const [name,values] of [["aspect_ratio",policy.ratios],["image_size",policy.resolutions]]) {
        const w=widget(node,name);
        if(w) {w.options.values=values;if(!values.includes(w.value))w.value=values.includes("1:1")?"1:1":values[0];}
    }
    for (const name of parameters) {
        const w = widget(node, name);
        if (!w) continue;
        if (!w.canvasproOriginal) w.canvasproOriginal = { type: w.type, computeSize: w.computeSize, draw: w.draw };
        const visible = policy.visible.has(name);
        w.type = visible ? w.canvasproOriginal.type : "converted-widget";
        w.hidden = !visible;
        w.draw = visible ? w.canvasproOriginal.draw : () => {};
        w.computeSize = visible ? w.canvasproOriginal.computeSize : () => [0, -4];
        // DOM-backed multiline widgets need their element hidden as well.
        if (w.inputEl) w.inputEl.style.display = visible ? "" : "none";
        if (w.element) w.element.style.display = visible ? "" : "none";
    }
    const quality = widget(node, "quality");
    quality.options.values = policy.qualities;
    if (!policy.qualities.includes(quality.value)) quality.value = "";
    node.setSize([node.size[0], node.computeSize()[1]]);
    node.setDirtyCanvas(true, true);
    return true;
}

export function installModelUI(node, notify) {
    for (const name of ["model", "size_mode", "reference_count"]) {
        const w = widget(node, name);
        const callback = w.callback;
        let previous = w.value;
        w.callback = function (value, ...args) {
            if (!syncModelUI(node, notify)) {
                w.value = previous;
                return;
            }
            previous = w.value;
            return callback?.call(this, w.value, ...args);
        };
        // Restored widgets may replace initial values without firing callback.
        w.canvasproRemember = () => { previous = w.value; };
    }
    syncModelUI(node, notify, true);
}

export function restoreModelUI(node, notify) {
    syncModelUI(node, notify, true);
    for (const name of ["model", "size_mode", "reference_count"]) widget(node, name).canvasproRemember?.();
}
