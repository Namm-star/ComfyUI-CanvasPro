import test from "node:test";
import assert from "node:assert/strict";
import { installModelUI, restoreModelUI } from "../web/model_ui.mjs";

function fixture() {
    const values = { model: "gpt-image-2", reference_count: 2, size_mode: "pixels", pixel_size: "1024x1024", aspect_ratio: "1:1", quality: "", image_size: "1K", reference_urls: "" };
    return {
        widgets: Object.entries(values).map(([name, value]) => ({ name, value, type: "combo", options: {}, inputEl: { style: {} } })),
        inputs: Array.from({length: 16}, (_, i) => ({name: `image_${i+1}`, type: "IMAGE", link: null})),
        size: [350, 600], addInput(name, type) { this.inputs.push({name, type, link: null}); },
        removeInput(index) { this.inputs.splice(index, 1); },
        computeSize() { return [350, 300 + this.inputs.length*20]; },
        setSize(size) { this.size = size; }, setDirtyCanvas() {},
    };
}
const widget = (n, name) => n.widgets.find(w => w.name === name);
function change(n, name, value) { const w = widget(n, name); w.value = value; w.callback?.(value); }
const shown = (n, name) => !widget(n, name).hidden;

test("Banana 2.1 uses ratio/tier controls and fourteen reference ports",()=>{
    const n=fixture(); installModelUI(n,()=>{});
    change(n,'model','T香蕉2.1');
    assert(shown(n,'aspect_ratio'));assert(shown(n,'image_size'));
    for(const name of ['quality','reference_urls','size_mode','pixel_size'])assert(!shown(n,name));
    change(n,'reference_count',16);
    assert.equal(n.inputs.length,14);
});

test("ratios and resolution choices follow exact model capabilities",()=>{
    const n=fixture();installModelUI(n,()=>{});
    change(n,'model','T香蕉2.1');assert(widget(n,'aspect_ratio').options.values.includes('1:8'));
    change(n,'aspect_ratio','1:8');change(n,'model','T香蕉pro');
    assert(!widget(n,'aspect_ratio').options.values.includes('1:8'));assert.equal(widget(n,'aspect_ratio').value,'1:1');
    change(n,'model','即梦-65-seedream-5-lite');
    assert.equal(n.inputs.length,2);assert(shown(n,'reference_urls'));assert(!shown(n,'pixel_size'));
    assert.deepEqual(widget(n,'image_size').options.values,['2K','4K']);assert.equal(widget(n,'image_size').value,'2K');
    change(n,'model','即梦-55-gpt-image-2.5-flare');assert(!widget(n,'aspect_ratio').options.values.includes('21:9'));
    change(n,'model','gpt-image-2');assert(!widget(n,'aspect_ratio').options.values.includes('21:9'));
});

test("URL references must be cleared before switching to Banana", () => {
    const n=fixture(); installModelUI(n,()=>{});
    widget(n,"reference_urls").value="https://example.com/reference.png";
    change(n,"model","T香蕉2");
    assert.equal(widget(n,"model").value,"gpt-image-2");
    assert.equal(widget(n,"reference_urls").value,"https://example.com/reference.png");
});

test("model parameters, quality choices and reference port ceilings", () => {
    const n=fixture(); installModelUI(n, ()=>{});
    assert.deepEqual(n.inputs.map(i=>i.name), ["image_1", "image_2"]);
    assert(shown(n,"pixel_size")); assert(!shown(n,"image_size"));
    change(n,"size_mode","ratio");
    assert(!shown(n,"pixel_size")); assert(shown(n,"aspect_ratio")); assert(shown(n,"image_size"));
    change(n,"model","T香蕉pro");
    assert(!shown(n,"quality")); assert(!shown(n,"reference_urls")); assert(!shown(n,"size_mode"));
    assert(shown(n,"aspect_ratio")); assert(shown(n,"image_size"));
    assert.equal(widget(n,"reference_count").options.max,14);
    change(n,"reference_count",16); assert.equal(n.inputs.length,14);
    change(n,"model","s-gpt-image-2.5-flare");
    assert.equal(widget(n,"reference_count").options.max,15);
    assert(shown(n,"quality")); assert(shown(n,"pixel_size")); assert(!shown(n,"image_size"));
    assert(widget(n,"quality").options.values.includes("max"));
    change(n,"quality","max"); change(n,"model","gpt-image-2");
    assert.equal(widget(n,"quality").value,"");
    assert(!widget(n,"quality").options.values.includes("max"));
});

test("changing model or count never silently disconnects a linked image", () => {
    const n=fixture(), messages=[]; installModelUI(n,m=>messages.push(m));
    change(n,"reference_count",16); n.inputs[15].link=123;
    change(n,"model","T香蕉2");
    assert.equal(widget(n,"model").value,"gpt-image-2");
    assert.equal(n.inputs[15].link,123); assert.equal(n.inputs.length,16);
    change(n,"reference_count",2);
    assert.equal(widget(n,"reference_count").value,16); assert.equal(messages.length,2);
});

test("reload restores saved selection, count, links and widget values", () => {
    const n=fixture(); installModelUI(n,()=>{});
    widget(n,"model").value="T香蕉2"; widget(n,"reference_count").value=4;
    widget(n,"aspect_ratio").value="16:9"; restoreModelUI(n,()=>{});
    n.inputs[1].link=45;
    assert.equal(n.inputs.length,4); assert.equal(widget(n,"aspect_ratio").value,"16:9");
    change(n,"model","gpt-image-2"); change(n,"reference_count",1);
    assert.equal(widget(n,"reference_count").value,4); assert.equal(n.inputs[1].link,45);
});

test("incompatible connected parameter blocks model switch", () => {
    const n=fixture(); installModelUI(n,()=>{});
    n.inputs.push({name:"quality",type:"STRING",link:777});
    change(n,"model","T香蕉2");
    assert.equal(widget(n,"model").value,"gpt-image-2");
    assert.equal(n.inputs.find(i=>i.name==="quality").link,777);
});


test("numeric dimension nodes never reveal legacy pixel size on model refresh", () => {
    const n=fixture();
    for(const name of ["width","height"]) n.widgets.push({name,value:1024,type:"number",options:{}});
    installModelUI(n,()=>{});
    assert(!shown(n,"pixel_size")); assert(shown(n,"width"));
    change(n,"model","s-gpt-image-2");
    assert(!shown(n,"pixel_size")); assert(shown(n,"width")); assert(shown(n,"height"));
    restoreModelUI(n,()=>{}); assert(!shown(n,"pixel_size"));
    change(n,"model","T香蕉2"); assert(!shown(n,"width")); assert(!shown(n,"pixel_size"));
    change(n,"model","gpt-image-2"); change(n,"size_mode","ratio");
    assert(!shown(n,"pixel_size")); assert(!shown(n,"width"));
});

test("SR FULL expose pixel controls and exact quality choices",()=>{
 const n=fixture(); installModelUI(n,()=>{}); change(n,'model','gpt-image-2.6-SR');
 assert(!shown(n,'size_mode'));assert(shown(n,'pixel_size'));assert(!shown(n,'reference_urls'));assert(!shown(n,'image_size'));
 assert(widget(n,'quality').options.values.includes('max'));
 change(n,'model','gpt-image-2-SR');assert(!widget(n,'quality').options.values.includes('max'));
});

test("new KR and W offer pixels or auto, Seedream 5.5 offers 1K and 2K",()=>{
 const n=fixture(); installModelUI(n,()=>{});
 for(const model of ['gpt-image-2.6-flare','gpt-image-2.6-flare-W']){
  change(n,'model',model);assert(shown(n,'size_mode'));assert(!shown(n,'image_size'));assert(!shown(n,'aspect_ratio'));
  assert.deepEqual(widget(n,'size_mode').options.values,['pixels','auto']);change(n,'size_mode','auto');assert(!shown(n,'pixel_size'));
 }
 change(n,'model','即梦-65-seedream-5.5');assert.deepEqual(widget(n,'image_size').options.values,['1K','2K']);
});

test('Jimeng Banana 3 keeps wide ratio and nine linked references on restore',()=>{
 const n=fixture();installModelUI(n,()=>{});
 change(n,'model','即梦-23-gemini-nano-banana-3');change(n,'reference_count',9);change(n,'aspect_ratio','21:9');
 assert.equal(n.inputs.length,9);n.inputs[8].link=99;
 assert(shown(n,'reference_urls'));assert(!shown(n,'quality'));assert(!shown(n,'pixel_size'));
 restoreModelUI(n,()=>{});assert.equal(widget(n,'aspect_ratio').value,'21:9');assert.equal(n.inputs[8].link,99);
 change(n,'model','即梦-23-gemini-nano-banana-2.1');assert.equal(widget(n,'model').value,'即梦-23-gemini-nano-banana-3');
 n.inputs[8].link=null;change(n,'model','即梦-65-seedream-5.5');
 assert.equal(widget(n,'aspect_ratio').value,'1:1');assert.deepEqual(widget(n,'image_size').options.values,['1K','2K']);
 change(n,'image_size','1K');restoreModelUI(n,()=>{});assert.equal(widget(n,'image_size').value,'1K');
});


test('HC native policy follows exact quality, reference and pixel contracts',async()=>{
 const {modelPolicy}=await import('../web/model_ui.mjs');
 for(const model of ['gpt-image-2-HC','svip-gpt-image-2.5-flare-HC','s-gpt-image-2.6-sunburst-HC']){
  const p=modelPolicy(model);assert.equal(p.max,15);assert.ok(p.visible.has('width'));assert.ok(p.visible.has('background'));assert.ok(!p.visible.has('image_size'));
  assert.equal(p.qualities.includes('max'),model.includes('2.5'));
 }
});


test('new Xhigh and Max models expose nine references with ratio and resolution only',async()=>{
 const {modelPolicy}=await import('../web/model_ui.mjs');
 for(const model of ['即梦-66-gpt-image-2.6-flare-Xhigh','即梦-66-gpt-image-2.6-sunburst-Xhigh','即梦-67-gpt-image-2.6-flare-Max','即梦-67-gpt-image-2.6-sunburst-Max']){
  const p=modelPolicy(model);assert.equal(p.max,9);assert.deepEqual(p.resolutions,['1K','2K','4K']);assert.ok(p.visible.has('aspect_ratio'));assert.ok(!p.visible.has('quality'));
 }
});


test('native Sunburst fixes pixel mode and hides locked quality and URL inputs',async()=>{
 const {modelPolicy,syncModelUI}=await import('../web/model_ui.mjs');
 const model='gpt-image-2.5-sunburst(原生高质量支持真4K)',p=modelPolicy(model);
 assert.equal(p.max,16);for(const name of ['quality','reference_urls','aspect_ratio','image_size'])assert.ok(!p.visible.has(name));
 const n=fixture();n.widgets.find(w=>w.name==='model').value=model;n.widgets.find(w=>w.name==='size_mode').value='auto';
 syncModelUI(n,()=>{},true);assert.equal(n.widgets.find(w=>w.name==='size_mode').value,'pixels');assert.equal(n.widgets.find(w=>w.name==='quality').hidden,true);
 n.widgets.find(w=>w.name==='reference_urls').value='https://example.com/reference.png';assert.equal(syncModelUI(n,()=>{}),false);
});

test('Banana 3 and Jimeng Banana 3 expose distinct resolution and reference limits',()=>{
 const n=fixture();installModelUI(n,()=>{});change(n,'model','T香蕉3');change(n,'reference_count',14);
 assert.equal(n.inputs.length,14);assert(widget(n,'aspect_ratio').options.values.includes('1:8'));assert(!shown(n,'reference_urls'));
 assert.deepEqual(widget(n,'image_size').options.values,['1K','2K','4K']);
 change(n,'model','即梦-23-gemini-nano-banana-3');assert.equal(n.inputs.length,9);assert(shown(n,'reference_urls'));
 assert.deepEqual(widget(n,'image_size').options.values,['1K','2K','4K','8K']);change(n,'image_size','8K');
 change(n,'model','T香蕉3');assert.equal(widget(n,'image_size').value,'1K');
});

test('HC 2.6 quality choices contain only API enum values',()=>{
 const n=fixture();installModelUI(n,()=>{});
 for(const model of ['s-gpt-image-2.6-flare-HC','s-gpt-image-2.6-sunburst-HC']){
  change(n,'model',model);assert.deepEqual(widget(n,'quality').options.values,['','auto','low','medium','high']);
  change(n,'quality','high');restoreModelUI(n,()=>{});assert.equal(widget(n,'quality').value,'high');
 }
});
