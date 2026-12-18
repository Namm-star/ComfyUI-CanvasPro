"""No production credentials. Real loopback HTTP, SQLite, Pillow and torch."""
import importlib.util
import io
import json
import os
from pathlib import Path
import sys
import tempfile
import threading
import time
import unittest
import subprocess
from unittest.mock import patch
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from email.parser import BytesParser
from email.policy import default

ROOT = Path(__file__).resolve().parents[1]
spec = importlib.util.spec_from_file_location("canvaspro", ROOT / "__init__.py", submodule_search_locations=[str(ROOT)])
plugin = importlib.util.module_from_spec(spec)
sys.modules["canvaspro"] = plugin
spec.loader.exec_module(plugin)
from canvaspro.client import Client, origin
from canvaspro.store import Store
from canvaspro.batch import submit_batch, query_batch
from canvaspro.protocol import build_request, MODELS
from canvaspro import nodes
from PIL import Image
import torch


class Service(ThreadingHTTPServer):
    daemon_threads = True
    def __init__(self):
        super().__init__(("127.0.0.1", 0), Handler)
        self.base = f"http://127.0.0.1:{self.server_port}"
        self.lock = threading.Lock()
        self.tasks, self.posts, self.gets, self.auth = {}, [], [], []
        self.active, self.peak, self.download_active, self.download_peak = 0, 0, 0, 0


class Handler(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass
    def respond(self, code, body, content_type="application/json"):
        blob = json.dumps(body).encode() if isinstance(body, dict) else body
        self.send_response(code)
        self.send_header("Content-Type", content_type)
        if self.command=="POST":self.send_header("X-Request-Id","mock-request-1")
        self.send_header("Content-Length", str(len(blob)))
        self.end_headers()
        try:
            self.wfile.write(blob)
        except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError):
            pass
    def do_POST(self):
        s = self.server
        blob = self.rfile.read(int(self.headers["Content-Length"]))
        if self.headers["Content-Type"].startswith("multipart/"):
            msg = BytesParser(policy=default).parsebytes(("Content-Type: " + self.headers["Content-Type"] + "\r\nMIME-Version: 1.0\r\n\r\n").encode() + blob)
            parts = [(p.get_param("name", header="content-disposition"), p.get_filename(), p.get_payload(decode=True)) for p in msg.iter_parts()]
            body = {name: value.decode() for name, filename, value in parts if not filename}
            body["upload_fields"] = [name for name, filename, value in parts if filename]
            body["uploads"] = [value for name, filename, value in parts if filename]
        else:
            body = json.loads(blob)
        prompt = body.get("prompt") or body["contents"][0]["parts"][0]["text"]
        with s.lock:
            task_id = str(len(s.posts))
            s.posts.append((self.path, body))
            s.active += 1
            s.peak = max(s.peak, s.active)
            s.tasks[task_id] = {"prompt": prompt, "queries": 0}
        try:
            time.sleep(1.3 if prompt == "submit-timeout" else 0.06)
            if prompt == "bad-submit":
                self.respond(503, {"error": "Bearer fake-secret"})
            elif prompt == "missing-id":
                self.respond(200, {"status": "queued"})
            elif prompt == "html-submit":
                self.respond(200,b"<html>gateway fake-secret</html>","text/html")
            elif self.path in ("/v1/images/generations","/v1/images/edits"):
                import base64
                if prompt=="invalid-sync": self.respond(200,{"data":[{"b64_json":"bad!"}]})
                elif prompt=="sync-url": self.respond(200,{"data":[{"url":s.base+"/image/"+task_id}]})
                else:
                    b=io.BytesIO();Image.new("RGB",(24,32),(10,20,30)).save(b,format="PNG")
                    self.respond(200,{"data":[{"b64_json":base64.b64encode(b.getvalue()).decode()}]})
            else:
                self.respond(200, {"id" if self.path.startswith("/aistars/") else "task_id": task_id, "status": "queued"})
        finally:
            with s.lock:
                s.active -= 1
    def do_GET(self):
        s = self.server
        s.auth.append((self.path, self.headers.get("Authorization")))
        if self.path.startswith("/image/") or self.path.startswith("/v1/tasks/"):
            with s.lock:
                s.download_active += 1
                s.download_peak = max(s.download_peak, s.download_active)
            try:
                time.sleep(0.04)
                index = int(self.path.split("/")[3] if self.path.startswith("/v1/tasks/") else self.path.split("/")[-1])
                image = Image.new("RGB", (16+index, 12+index), (index, 100, 200))
                b = io.BytesIO()
                image.save(b, format="PNG")
                self.respond(200, b.getvalue(), "image/png")
            finally:
                with s.lock:
                    s.download_active -= 1
            return
        task_id = self.path.split("/")[-1]
        with s.lock:
            s.gets.append(self.path)
            t = s.tasks[task_id]
            t["queries"] += 1
        if t["prompt"] == "query-retry" and t["queries"] < 2:
            self.respond(503, {})
            return
        if t["prompt"] == "always-pending":
            status = "processing"
        elif t["queries"] == 1:
            status = "queued"
        else:
            status = "failed" if t["prompt"] == "fail" else "succeeded"
        body = {"task_id": task_id, "status": status}
        if self.path.startswith("/aistars/"):
            self.respond(200, {"id":task_id,"status":"failed" if t["prompt"]=="fail" else "completed",
                "artifacts":[] if t["prompt"]=="fail" else [{"content_url":f"/v1/tasks/{task_id}/artifacts/image-0/content"}]})
            return
        if status == "succeeded":
            body["data"] = [{"url": s.base + "/image/" + task_id}]
        if status == "failed":
            body["error"] = {"message": "fake-secret (must not persist)"}
        self.respond(200, body)


class Integration(unittest.TestCase):
    def setUp(self):
        try:
            from comfy_execution.graph_utils import ExecutionBlocker
        except ImportError:
            from types import ModuleType
            graph_utils=ModuleType("comfy_execution.graph_utils")
            class ExecutionBlocker:
                def __init__(self,message):self.message=message
            graph_utils.ExecutionBlocker=ExecutionBlocker
            modules=patch.dict(sys.modules,{"comfy_execution":ModuleType("comfy_execution"),"comfy_execution.graph_utils":graph_utils})
            modules.start();self.addCleanup(modules.stop)
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.service = Service()
        self.thread = threading.Thread(target=self.service.serve_forever, daemon=True)
        self.thread.start()
        self.store = Store(self.root)
        self.client = Client(self.service.base, "fake-secret", 1)
    def test_edit_transport_failure_and_text_success_are_distinct_and_not_replayed(self):
        import requests
        post=requests.post
        def transport(url,**kwargs):
            if url.endswith('/edits'):raise requests.ConnectionError('fake-secret connection reset')
            return post(url,**kwargs)
        with patch.object(nodes,'runtime',return_value=(self.store,self.client)),patch.object(nodes,'interrupt'),patch.object(nodes,'progress',return_value=lambda n,t:None),patch('canvaspro.batch.upload',return_value='https://i.ibb.co/mock.png'),patch('canvaspro.batch.host_key',return_value='fake-host'),patch('canvaspro.client.requests.post',side_effect=transport) as request:
            edit=nodes.AsyncSubmit().execute('即梦-46-gpt-image-2.5-flare','edit',queue_key='two-jobs',seed=0,unique_id='1',image_1=torch.zeros(1,4,4,3))
            text=nodes.AsyncSubmit().execute('即梦-46-gpt-image-2.5-flare','text',queue_key='two-jobs',seed=0,unique_id='1')
            replay=nodes.AsyncSubmit().execute('即梦-46-gpt-image-2.5-flare','edit',queue_key='two-jobs',seed=0,unique_id='1',image_1=torch.zeros(1,4,4,3))
            self.assertEqual(request.call_count,2)
            query=nodes.AsyncQuery().execute(queue_key='two-jobs')['result']
        self.assertEqual(len(self.store.queue_batches('two-jobs')),2);self.assertEqual(len(self.service.posts),1)
        self.assertEqual(edit['ui']['canvaspro_submission'][0]['acknowledged'],0)
        self.assertEqual(text['ui']['canvaspro_submission'][0]['acknowledged'],1)
        self.assertIn('submit_connection_error_outcome_unknown',edit['result'][1])
        self.assertEqual(replay['ui']['canvaspro_submission'][0]['mode'],'restored_existing')
        self.assertNotIn('fake-secret',edit['result'][1]);self.assertEqual(json.loads(query[1])['counts'],{'submit_unknown':1,'succeeded':1})

    def test_edit_and_text_each_post_with_same_seed_and_queue(self):
        with patch.object(nodes,'runtime',return_value=(self.store,self.client)),patch.object(nodes,'interrupt'),patch.object(nodes,'progress',return_value=lambda n,t:None),patch('canvaspro.batch.upload',return_value='https://i.ibb.co/mock.png'),patch('canvaspro.batch.host_key',return_value='fake-host'):
            edit=nodes.AsyncSubmit().execute('即梦-46-gpt-image-2.5-flare','same prompt',queue_key='two',seed=0,unique_id='1',image_1=torch.zeros(1,4,4,3))
            text=nodes.AsyncSubmit().execute('即梦-46-gpt-image-2.5-flare','same prompt',queue_key='two',seed=0,unique_id='1')
        self.assertEqual(len(self.service.posts),2)
        self.assertEqual({p.rsplit('/',1)[-1] for p,b in self.service.posts},{'edits','generations'})
        self.assertNotEqual(edit['result'][2],text['result'][2])
        self.assertTrue(all(x['ui']['canvaspro_submission'][0]['acknowledged']==1 for x in (edit,text)))

    def test_non_json_receipt_preserves_http_status_without_response_body(self):
        with patch.object(nodes,'runtime',return_value=(self.store,self.client)),patch.object(nodes,'interrupt'),patch.object(nodes,'progress',return_value=lambda n,t:None):
            result=nodes.AsyncSubmit().execute('gpt-image-2','html-submit')['result']
        info=json.loads(result[1]);receipt=info['query']['items'][0]['submission_receipt']
        self.assertEqual(receipt['http_status'],200);self.assertEqual(receipt['error_code'],'submit_response_not_json_outcome_unknown')
        self.assertEqual(info['submission']['new_acknowledged'],0);self.assertNotIn('fake-secret',result[1]);self.assertEqual(len(self.service.posts),1)

    def test_query_snapshot_ignores_legacy_wait_and_never_polls_until_done(self):
        with patch.object(nodes,'runtime',return_value=(self.store,self.client)),patch.object(nodes,'interrupt'),patch.object(nodes,'progress',return_value=lambda n,t:None):
            submitted=nodes.AsyncSubmit().execute('gpt-image-2','always-pending',queue_key='snapshot',count=8)
            for expected in (8,16):
                result=nodes.AsyncQuery().execute(queue_key='snapshot',wait_seconds=600)
                self.assertEqual(len(self.service.gets),expected)
                self.assertEqual(json.loads(result['result'][1])['counts'],{'processing':8})
                self.assertEqual(result['ui']['canvaspro_query'][0]['counts'],{'processing':8})
                self.assertEqual(json.loads(result['result'][1])['query_mode'],'snapshot')
            single=nodes.AsyncQuery().execute(tasks_json=submitted['result'][0],wait_seconds=600)
            self.assertEqual(len(self.service.gets),24);self.assertEqual(json.loads(single['result'][1])['counts'],{'processing':8})
        self.assertEqual(len(self.service.posts),8)

    def test_query_snapshot_error_returns_then_manual_query_gets_result(self):
        with patch.object(nodes,'runtime',return_value=(self.store,self.client)),patch.object(nodes,'interrupt'),patch.object(nodes,'progress',return_value=lambda n,t:None):
            nodes.AsyncSubmit().execute('gpt-image-2','query-retry',queue_key='retry')
            first=nodes.AsyncQuery().execute(queue_key='retry')['result']
            self.assertEqual(len(self.service.gets),1);self.assertIn('query_http_503',first[1])
            self.assertEqual(type(first[0][0]).__name__,'ExecutionBlocker')
            second=nodes.AsyncQuery().execute(queue_key='retry')['result']
            self.assertEqual(len(self.service.gets),2);self.assertTrue(torch.is_tensor(second[0][0]))
        self.assertEqual(len(self.service.posts),1)

    def test_incremental_queue_emits_sparse_new_results_and_retains_history(self):
        with patch.object(nodes,'runtime',return_value=(self.store,self.client)),patch.object(nodes,'interrupt'),patch.object(nodes,'progress',return_value=lambda n,t:None):
            submitted=nodes.AsyncSubmit().execute('gpt-image-2','incremental',queue_key='inc',count=3)
            task_ids=[task['task_id'] for task in json.loads(submitted['result'][0])['tasks']]
            def response(path,*args,**kwargs):
                i=path.rsplit('/',1)[-1]
                return {'task_id':i,'status':'processing'} if i==task_ids[1] else {'task_id':i,'status':'succeeded','data':[{'url':self.service.base+'/image/'+i}]}
            with patch.object(self.client,'query',side_effect=response) as query:
                first=nodes.AsyncQuery().execute(queue_key='inc')['result']
                self.assertEqual([x['index'] for x in json.loads(first[1])['output_map']],[0,2]);self.assertEqual(query.call_count,3)
                query.reset_mock()
                second=nodes.AsyncQuery().execute(queue_key='inc')['result']
                self.assertEqual(query.call_count,1);self.assertEqual(type(second[0][0]).__name__,'ExecutionBlocker')
                info=json.loads(second[1]);self.assertEqual([x['index'] for x in info['batches'][0]['query']['items']],[1]);self.assertEqual(info['skipped_task_count'],2)
            with patch.object(self.client,'query',return_value={'task_id':task_ids[1],'status':'succeeded','data':[{'url':self.service.base+'/image/'+task_ids[1]}]}):
                third=nodes.AsyncQuery().execute(queue_key='inc')['result']
                self.assertEqual([x['index'] for x in json.loads(third[1])['output_map']],[1]);self.assertEqual(len(third[0]),1)
            resumed=Store(self.root)
            with patch.object(nodes,'runtime',return_value=(resumed,self.client)),patch.object(self.client,'query',side_effect=AssertionError('completed history must not poll')),patch.object(self.client,'download',side_effect=AssertionError('completed history must not download')):
                empty=nodes.AsyncQuery().execute(queue_key='inc')['result'];info=json.loads(empty[1])
                self.assertEqual(info['batches'],[]);self.assertEqual(info['new_output_count'],0);self.assertEqual(info['queue_summary']['already_output'],3)
                history=nodes.AsyncQuery().execute(queue_key='inc',include_history=True)['result'];self.assertEqual(len(history[0]),3)
                manual=nodes.RecoverResults().execute(submitted['result'][0],wait_seconds=0)['result'];self.assertEqual(len(manual[0]),3)
        self.assertEqual(len(self.service.posts),3)

    def test_incremental_download_failure_stays_pending_and_only_failed_item_retries(self):
        from canvaspro.client import ClientError
        with patch.object(nodes,'runtime',return_value=(self.store,self.client)),patch.object(nodes,'interrupt'),patch.object(nodes,'progress',return_value=lambda n,t:None):
            handle=nodes.AsyncSubmit().execute('gpt-image-2','download retry',queue_key='downloads',count=2)['result'][0]
            batch=json.loads(handle)['batch_id']
            for i in range(2):self.store.update(batch,i,status='succeeded',urls=[self.service.base+'/image/'+str(i)])
            real=self.client.download
            def download(url,**kwargs):
                if url.endswith('/1'):raise ClientError('download_unavailable')
                return real(url,**kwargs)
            with patch.object(self.client,'download',side_effect=download):
                first=nodes.AsyncQuery().execute(queue_key='downloads')['result'];self.assertEqual(len(first[0]),1)
            with patch.object(self.client,'query',side_effect=AssertionError('saved URLs need no query')),patch.object(self.client,'download',wraps=real) as fetch:
                second=nodes.AsyncQuery().execute(queue_key='downloads')['result'];self.assertEqual(len(second[0]),1)
                self.assertEqual([x['index'] for x in json.loads(second[1])['output_map']],[1]);self.assertEqual(fetch.call_count,1)
            self.assertEqual(self.store.queue_work('downloads'),{})

    def test_terminal_notices_report_once_and_remain_available_in_history(self):
        with patch.object(nodes,'runtime',return_value=(self.store,self.client)),patch.object(nodes,'interrupt'),patch.object(nodes,'progress',return_value=lambda n,t:None):
            nodes.AsyncSubmit().execute('gpt-image-2','bad-submit',queue_key='notices',seed=1)
            nodes.AsyncSubmit().execute('gpt-image-2','fail',queue_key='notices',seed=2)
            first=json.loads(nodes.AsyncQuery().execute(queue_key='notices')['result'][1]);self.assertEqual(first['batch_count'],2)
            second=json.loads(nodes.AsyncQuery().execute(queue_key='notices')['result'][1]);self.assertEqual(second['batch_count'],1);self.assertEqual(second['counts'],{'failed':1})
            third=json.loads(nodes.AsyncQuery().execute(queue_key='notices')['result'][1]);self.assertEqual(third['batches'],[])
            self.assertEqual(third['queue_summary']['counts'],{'failed':1,'submit_unknown':1})
            queries=len(self.service.gets)
            history=json.loads(nodes.AsyncQuery().execute(queue_key='notices',include_history=True)['result'][1]);self.assertEqual(history['batch_count'],2)
            self.assertEqual(len(self.service.gets),queries)
        self.assertEqual(len(self.service.posts),2)

    def test_upgrade_treats_previous_cached_images_as_history_without_deleting_data(self):
        batch=submit_batch(self.store,self.client,'old-cached','gpt-image-2',['cached','not-downloaded'])
        self.store.add_queue('old',batch)
        blob=io.BytesIO();Image.new('RGB',(3,3)).save(blob,format='PNG')
        self.store.update(batch,0,status='succeeded',image=blob.getvalue())
        self.store.update(batch,1,status='succeeded',urls=[self.service.base+'/image/1'])
        with self.store.connect() as db:db.execute('DROP TABLE queue_progress')
        upgraded=Store(self.root)
        self.assertEqual(upgraded.queue_work('old'),{batch:[1]});self.assertEqual(upgraded.queue_work('old',True),{batch:[0,1]})
        self.assertEqual(upgraded.read(batch)[1][0]['image'],blob.getvalue())

    def test_interrupted_queue_run_does_not_consume_earlier_downloads(self):
        with patch.object(nodes,'runtime',return_value=(self.store,self.client)),patch.object(nodes,'interrupt'),patch.object(nodes,'progress',return_value=lambda n,t:None):
            for i in range(2):
                handle=nodes.AsyncSubmit().execute('gpt-image-2','interrupted',queue_key='interrupt',seed=i)['result'][0]
                self.store.update(json.loads(handle)['batch_id'],0,status='succeeded',urls=[self.service.base+'/image/'+str(i)])
            real=nodes.Fetch.execute;calls=[]
            def fetch(obj,*args,**kwargs):
                calls.append(1)
                if len(calls)==2:raise RuntimeError('interrupted test run')
                return real(obj,*args,**kwargs)
            with patch.object(nodes.Fetch,'execute',new=fetch):
                with self.assertRaises(RuntimeError):nodes.AsyncQuery().execute(queue_key='interrupt')
            self.assertEqual(self.store.queue_summary('interrupt')['already_output'],0)
            retry=nodes.AsyncQuery().execute(queue_key='interrupt')['result'];self.assertEqual(len(retry[0]),2)
            self.assertEqual(self.store.queue_work('interrupt'),{})

    def test_output_tracking_is_per_queue_and_atomic(self):
        batch=submit_batch(self.store,self.client,'shared','gpt-image-2',['shared'])
        self.store.add_queue('one',batch);self.store.add_queue('two',batch)
        self.store.update(batch,0,status='succeeded',urls=[self.service.base+'/image/0'])
        with patch.object(nodes,'runtime',return_value=(self.store,self.client)),patch.object(nodes,'interrupt'),patch.object(nodes,'progress',return_value=lambda n,t:None):
            for key in ('one','two'):self.assertEqual(len(nodes.AsyncQuery().execute(queue_key=key)['result'][0]),1)
        self.assertEqual(self.store.record_queue_run('one',[(batch,0)],[]),set())
        self.assertEqual(self.store.record_queue_run('one',[(batch,0)],[],True),{(batch,0)})
        self.assertEqual(len(self.service.posts),1)

    def test_cache_clear_preserves_queue_history_and_redownloads_without_generation(self):
        with patch.object(nodes,'runtime',return_value=(self.store,self.client)),patch.object(nodes,'interrupt'),patch.object(nodes,'progress',return_value=lambda n,t:None):
            nodes.AsyncSubmit().execute('gpt-image-2','cache recovery',queue_key='cache')
            nodes.AsyncQuery().execute(queue_key='cache')
            done=nodes.AsyncQuery().execute(queue_key='cache')['result'];self.assertTrue(torch.is_tensor(done[0][0]))
            with patch.object(nodes,'Store',return_value=self.store):
                cleared=nodes.CacheManager().execute(nodes.CacheManager.ACTIONS[2]);self.assertEqual(json.loads(cleared['result'][0])['removed_images'],1)
            with patch('canvaspro.client.requests.post',side_effect=AssertionError('cache never resubmits')):
                empty=nodes.AsyncQuery().execute(queue_key='cache')['result'];self.assertEqual(type(empty[0][0]).__name__,'ExecutionBlocker')
                restored=nodes.AsyncQuery().execute(queue_key='cache',include_history=True)['result'];self.assertTrue(torch.is_tensor(restored[0][0]))
        self.assertEqual(len(self.service.posts),1)

    def test_temporary_host_failure_retries_upload_but_generates_only_once(self):
        import requests
        from unittest.mock import MagicMock
        real=requests.post;attempts=[]
        response=MagicMock();response.status_code=200;response.__enter__.return_value=response
        response.json.return_value={'success':True,'data':{'expiration':'10800','url':'https://i.ibb.co/mock.png'}}
        def transport(url,**kwargs):
            if url=='https://api.imgbb.com/1/upload':
                attempts.append(1)
                if len(attempts)==1:raise requests.exceptions.SSLError('host-secret transient TLS')
                return response
            return real(url,**kwargs)
        refs=dict(image_1=torch.zeros(1,4,4,3))
        with patch.object(nodes,'runtime',return_value=(self.store,self.client)),patch.object(nodes,'interrupt'),patch.object(nodes,'progress',return_value=lambda n,t:None),patch('canvaspro.batch.host_key',return_value='host-secret'),patch('canvaspro.image_host.requests.post',side_effect=transport):
            result=nodes.AsyncSubmit().execute('即梦-67-gpt-image-2.5-sunburst','host retry',seed=99,**refs)['result']
            nodes.AsyncSubmit().execute('即梦-67-gpt-image-2.5-sunburst','host retry',seed=99,**refs)
        info=json.loads(result[1]);note=info['query']['items'][0]['submission_receipt']['reference_uploads'][0]
        self.assertEqual(note['attempts'],2);self.assertEqual(note['history'][0]['error_code'],'imgbb_tls_error');self.assertEqual(note['status'],'succeeded')
        self.assertEqual(info['submission']['new_post_attempts'],1);self.assertEqual(len(self.service.posts),1);self.assertEqual(len(attempts),2)
        self.assertNotIn('host-secret',result[0]+result[1])

    def test_failed_shared_host_upload_has_three_attempts_and_zero_generation_posts(self):
        import requests
        with patch.object(nodes,'runtime',return_value=(self.store,self.client)),patch.object(nodes,'interrupt'),patch.object(nodes,'progress',return_value=lambda n,t:None),patch('canvaspro.batch.host_key',return_value='host-secret'),patch('canvaspro.image_host.requests.post',side_effect=requests.ConnectionError('host-secret unreachable')) as post:
            result=nodes.AsyncSubmit().execute('即梦-67-gpt-image-2.5-sunburst','host failure',seed=1,count=3,image_1=torch.zeros(1,4,4,3))
        info=json.loads(result['result'][1]);self.assertEqual(post.call_count,3);self.assertEqual(self.service.posts,[])
        self.assertEqual(info['submission']['new_post_attempts'],0);self.assertEqual(info['query']['counts'],{'failed':3})
        self.assertIn('本批未向CanvasPro提交',info['guidance']);self.assertEqual(result['ui']['canvaspro_submission'][0]['reference_failed'],3)
        notes=[x['submission_receipt']['reference_uploads'][0] for x in info['query']['items']]
        self.assertEqual(sorted(n['attempts'] for n in notes),[0,0,3]);self.assertNotIn('host-secret',result['result'][1])

    def test_all_new_hc_models_route_generate_edit_query_and_recover(self):
        from canvaspro.protocol import HC_NATIVE,query_path
        self.assertEqual(len(HC_NATIVE),10)
        with patch.object(nodes,'runtime',return_value=(self.store,self.client)),patch.object(nodes,'interrupt'),patch.object(nodes,'progress',return_value=lambda n,t:None),patch('canvaspro.batch.upload',return_value='https://i.ibb.co/mock.png'),patch('canvaspro.batch.host_key',return_value='host-test'):
            for i,(model,spec) in enumerate(HC_NATIVE.items()):
                opts=dict(reference_urls='https://example.com/a.png') if i%2 else dict(image_1=torch.zeros(1,4,4,3))
                task=nodes.PromptTask().execute(model,'native HC',width=1280,height=720,background='transparent',output_format='png',quality=spec['qualities'][-1],**opts)[0]
                result=nodes.BatchExecute().execute(task,'hc-native-'+str(i),wait_seconds=5)['result']
                self.assertTrue(torch.is_tensor(result[0][0]),result[1])
                body=self.service.posts[-1][1];self.assertEqual(self.service.posts[-1][0],spec['path']+'/v1/images/edits')
                self.assertEqual(body['n'],1);self.assertIn('image',body);self.assertNotIn('images',body);self.assertNotIn('response_format',body)
                self.assertEqual(body['background'],'transparent');self.assertEqual(body['output_format'],'png')
                self.assertTrue(any(path.startswith(spec['path']+'/v1/images/tasks/') for path in self.service.gets))
                with patch('canvaspro.client.requests.post',side_effect=AssertionError('do not regenerate')):
                    self.assertTrue(torch.is_tensor(nodes.RecoverResults().execute(result[2],wait_seconds=0)['result'][0][0]))
        self.assertEqual(len(self.service.posts),10)

    def test_hc_native_parameter_rejections_precede_network(self):
        model='gpt-image-2.6-flare-HC'
        for opts in [dict(quality='max'),dict(background='transparent'),dict(background='transparent',output_format='gif'),dict(width=3840,height=2160),dict(reference_urls='https://example.com/a.png#x')]:
            with self.assertRaises(ValueError):nodes.PromptTask().execute(model,'native',**opts)
        self.assertEqual(self.service.posts,[])
        task=nodes.PromptTask().execute(model,'x'*9000,width=1234,height=789,output_format='gif')[0][0]
        path,body,_=build_request(model,task['prompt'],task['size'],output_format='gif')
        self.assertEqual(path,'/hc-token/v1/images/generations');self.assertEqual(body['size'],'1234x789')

    def test_hc_native_long_urls_and_family_quality_contracts(self):
        from canvaspro.protocol import HC_NATIVE
        url='https://example.com/'+('x'*3000)+'.png'
        for model,spec in HC_NATIVE.items():
            _,body,_=build_request(model,'prompt','1024x1024',urls=[url],quality=spec['qualities'][-1])
            self.assertEqual(body['image'],url)
            if 'gif' not in spec['formats']:
                with self.assertRaises(ValueError):build_request(model,'prompt','1024x1024',output_format='gif')
        with self.assertRaises(ValueError):build_request('gpt-image-2','prompt',background='transparent',output_format='png')

    def test_transparent_native_result_keeps_alpha(self):
        b=io.BytesIO();Image.new('RGBA',(8,8),(10,20,30,0)).save(b,format='PNG')
        batch,_=self.store.create('alpha','alpha',self.client.base,'gpt-image-2-HC',1)
        self.store.update(batch,0,status='succeeded',image=b.getvalue())
        with patch.object(nodes,'runtime',return_value=(self.store,self.client)),patch.object(nodes,'interrupt'),patch.object(nodes,'progress',return_value=lambda n,t:None):
            image=nodes.Fetch().execute(self.store.handle(batch),1,30)['result'][0][0]
        self.assertEqual(image.shape[-1],4);self.assertEqual(float(image[...,3].sum()),0)

    def test_new_aistars_xhigh_max_models_generate_edit_nine_refs_and_recover(self):
        from canvaspro.protocol import AISTARS,reference_limit
        models=[m for m in AISTARS if m.endswith(('-Xhigh','-Max'))]
        self.assertEqual(len(models),4)
        refs={f'image_{i}':torch.zeros(1,4,4,3) for i in range(1,10)}
        with patch.object(nodes,'runtime',return_value=(self.store,self.client)),patch.object(nodes,'interrupt'),patch.object(nodes,'progress',return_value=lambda n,t:None),patch('canvaspro.batch.upload',return_value='https://i.ibb.co/mock.png'):
            for i,model in enumerate(models):
                self.assertEqual(reference_limit(model),9)
                for images in ({},refs):
                    handle=nodes.AsyncSubmit().execute(model,'new tier',reference_count=9,seed=i,image_size='4K',aspect_ratio='3:4',**images)['result'][0]
                    path,body=self.service.posts[-1]
                    self.assertEqual(path,'/aistars/v1/images/'+('edits' if images else 'generations'))
                    self.assertEqual(body['resolution'],'4K');self.assertNotIn('quality',body)
                    if images:self.assertEqual(len(body['images']),9)
                    with patch('canvaspro.client.requests.post',side_effect=AssertionError('recovery never submits')):
                        result=nodes.RecoverResults().execute(handle,wait_seconds=0)['result'];self.assertTrue(torch.is_tensor(result[0][0]))
                with self.assertRaises(ValueError):nodes.PromptTask().execute(model,'too many',reference_count=10)
        self.assertEqual(len(self.service.posts),8)

    def test_hc_progress_preserves_zero_omits_invalid_and_is_not_success(self):
        from canvaspro.protocol import HC_NATIVE
        for i,model in enumerate(['s-gpt-image-2','s-gpt-image-2.5-flare','s-gpt-image-2.5-sunburst',*HC_NATIVE]):
            batch,_=self.store.create('pct-'+str(i),'pct',self.client.base,model,1)
            self.store.update(batch,0,status='queued',task_id='pct')
            for pct in (0,42,'42',42.5,True,None,-1,101):
                with patch.object(self.client,'query',return_value={'task_id':'pct','status':'processing','progress':pct}):query_batch(self.store,self.client,batch,0,.2,1)
                item=self.store.resources(batch)[0]
                if type(pct) is int and 0<=pct<=100:self.assertEqual(item['progress'],pct)
                else:self.assertNotIn('progress',item)
            with patch.object(self.client,'query',return_value={'task_id':'pct','status':'failed','progress':42,'error':{'message':'素材未通过安全审核 fake-secret https://private.example/x?signature=abc Bearer token_secret'}}):
                query_batch(self.store,self.client,batch,0,.2,1)
            item=self.store.resources(batch)[0];self.assertEqual(item['progress'],100);self.assertIn('安全审核',item['error_message'])
            text=self.store.handle(batch);self.assertNotIn('fake-secret',text);self.assertNotIn('private.example',text);self.assertNotIn('token_secret',text)
            self.assertEqual(self.store.read(batch,False)[1][0]['status'],'failed')
        self.assertEqual(self.service.posts,[])

    def test_single_hc_snapshot_exposes_real_progress_to_ui_without_polling(self):
        batch,_=self.store.create('ui-pct','ui-pct',self.client.base,'gpt-image-2-HC',1)
        self.store.add_queue('pct',batch);self.store.update(batch,0,status='queued',task_id='pct')
        with patch.object(nodes,'runtime',return_value=(self.store,self.client)),patch.object(nodes,'interrupt'),patch.object(nodes,'progress',return_value=lambda n,t:None),patch.object(self.client,'query',return_value={'task_id':'pct','status':'processing','progress':0}) as query:
            result=nodes.AsyncQuery().execute(queue_key='pct');query.assert_called_once()
        self.assertEqual(result['ui']['canvaspro_query'][0]['progress'],0)
        self.assertEqual(json.loads(result['result'][1])['counts'],{'processing':1})

    def test_native_sunburst_sync_text_and_ordered_sixteen_reference_edits(self):
        model='gpt-image-2.5-sunburst(原生高质量支持真4K)'
        refs={f'image_{i}':torch.full((1,4,4,3),i/16) for i in range(1,17)}
        with patch.object(nodes,'runtime',return_value=(self.store,self.client)),patch.object(nodes,'interrupt'),patch.object(nodes,'progress',return_value=lambda n,t:None):
            for number in (0,1,2,16):
                selected={k:v for i,(k,v) in enumerate(refs.items()) if i<number}
                out=nodes.ImageGenerate().execute(model,'native sunburst',width=3840,height=2160,reference_count=16,seed=number,**selected)['result']
                self.assertTrue(torch.is_tensor(out[0][0]),out[1]);path,body=self.service.posts[-1]
                self.assertEqual(path,'/v1/images/'+('edits' if number else 'generations'))
                self.assertEqual(body['model'],model);self.assertEqual(body['size'],'3840x2160');self.assertNotIn('quality',body);self.assertNotIn('output_format',body)
                if number:
                    self.assertEqual(len(body['uploads']),number)
                    self.assertEqual(body['uploads'],[nodes.encode_images(v)[0] for v in selected.values()])
                    self.assertEqual(body['upload_fields'],['image' if number==1 else 'image[]']*number)
                with patch('canvaspro.client.requests.post',side_effect=AssertionError('no replay')):
                    again=nodes.ImageGenerate().execute(model,'native sunburst',width=3840,height=2160,reference_count=16,seed=number,**selected)['result'];self.assertEqual(again[2],out[2])
        self.assertEqual(len(self.service.posts),4);self.assertEqual(self.service.gets,[])
        self.assertNotIn(model,nodes.async_models())

    def test_native_sunburst_locked_quality_and_dimensions_preflight(self):
        model='gpt-image-2.5-sunburst(原生高质量支持真4K)'
        for opts in [dict(quality='auto'),dict(quality='high'),dict(reference_urls='https://example.com/ref.png'),dict(size_mode='auto'),dict(width=4096,height=4096),dict(reference_count=16,image_1=torch.zeros(17,4,4,3))]:
            with self.assertRaises(ValueError):nodes.PromptTask().execute(model,'p',**opts)
        for size in ['1024x1024','2048x2048','3840x2160','2160x3840']:
            path,body,uploads=build_request(model,'p',size=size);self.assertEqual(path,'/v1/images/generations');self.assertEqual(body,{'model':model,'prompt':'p','size':size,'n':1})
        self.assertEqual(build_request('gpt-image-2.5-sunburst','p',size='1024x1024')[0],'/kr/gpt/v1/images/generations')
        self.assertEqual(self.service.posts,[])

    def test_native_sunburst_timeout_is_unknown_and_never_auto_retries(self):
        import requests
        model='gpt-image-2.5-sunburst(原生高质量支持真4K)'
        task=nodes.PromptTask().execute(model,'timeout')[0]
        with patch.object(nodes,'runtime',return_value=(self.store,self.client)),patch.object(nodes,'interrupt'),patch.object(nodes,'progress',return_value=lambda n,t:None),patch('canvaspro.client.requests.post',side_effect=requests.Timeout) as post:
            first=nodes.BatchExecute().execute(task,'native-timeout',wait_seconds=0)['result']
            again=nodes.BatchExecute().execute(task,'native-timeout',wait_seconds=0)['result']
        self.assertEqual(post.call_count,1);self.assertIn('sync_submit_timeout_outcome_unknown_no_retry',first[1]);self.assertEqual(first[2],again[2])

    def test_submit_report_distinguishes_new_acknowledgement_from_fixed_restore(self):
        with patch.object(nodes,'runtime',return_value=(self.store,self.client)),patch.object(nodes,'interrupt'),patch.object(nodes,'progress',return_value=lambda n,t:None):
            new=nodes.AsyncSubmit().execute('gpt-image-2','ack',seed=1)['result']
            old=nodes.AsyncSubmit().execute('gpt-image-2','ack',seed=1)['result']
        first=json.loads(new[1]);second=json.loads(old[1])
        self.assertEqual(first['submission']['new_post_attempts'],1);self.assertEqual(first['submission']['new_acknowledged'],1)
        self.assertEqual(second['submission']['mode'],'restored_existing');self.assertEqual(second['submission']['new_post_attempts'],0)
        self.assertIn('没有发送新的',second['guidance'])
        receipt=first['query']['items'][0]['submission_receipt']
        self.assertEqual(receipt['http_status'],200);self.assertEqual(receipt['request_id'],'mock-request-1')
        self.assertEqual(receipt['acknowledgement'],'task_id_received');self.assertEqual(len(self.service.posts),1)
        self.assertNotIn('fake-secret',new[0]+new[1])

    def test_failed_or_missing_id_never_claims_submit_accepted(self):
        with patch.object(nodes,'runtime',return_value=(self.store,self.client)),patch.object(nodes,'interrupt'),patch.object(nodes,'progress',return_value=lambda n,t:None):
            for seed,prompt,status in [(1,'bad-submit',503),(2,'missing-id',200)]:
                result=nodes.AsyncSubmit().execute('gpt-image-2',prompt,seed=seed)['result']
                info=json.loads(result[1]);self.assertEqual(info['submission']['new_acknowledged'],0)
                self.assertIn('不能认定提交成功',info['guidance'])
                receipt=info['query']['items'][0]['submission_receipt'];self.assertEqual(receipt['http_status'],status);self.assertEqual(receipt['acknowledgement'],'none')
        self.assertEqual(len(self.service.posts),2)

    def test_upload_failure_receipt_has_no_generation_post(self):
        from canvaspro.image_host import UploadError
        with patch.object(nodes,'runtime',return_value=(self.store,self.client)),patch.object(nodes,'interrupt'),patch.object(nodes,'progress',return_value=lambda n,t:None),patch('canvaspro.batch.upload',side_effect=UploadError('upload_failed')):
            result=nodes.AsyncSubmit().execute('即梦-67-gpt-image-2.5-sunburst','ref',seed=1,image_1=torch.zeros(1,4,4,3))['result']
        info=json.loads(result[1]);self.assertEqual(info['submission']['new_post_attempts'],0)
        self.assertFalse(info['query']['items'][0]['submission_receipt']['post_attempted']);self.assertEqual(self.service.posts,[])

    def test_queue_query_never_filters_mixed_models_by_manual_model_parameter(self):
        models=['gpt-image-2','T香蕉2.1','即梦-67-gpt-image-2.5-sunburst']
        with patch.object(nodes,'runtime',return_value=(self.store,self.client)),patch.object(nodes,'interrupt'),patch.object(nodes,'progress',return_value=lambda n,t:None):
            for seed,model in enumerate(models):nodes.AsyncSubmit().execute(model,'mixed',queue_key='mixed-query',seed=seed)
            nodes.AsyncQuery().execute(queue_key='mixed-query')
            result=nodes.AsyncQuery().execute(queue_key='mixed-query',model='gpt-image-2',wait_seconds=10,include_history=True)['result']
        self.assertEqual(len(result[0]),3)
        returned={item['model'] for batch in json.loads(result[1])['batches'] for item in batch['query']['items']}
        self.assertEqual(returned,set(models));self.assertEqual(len(self.service.posts),3)

    def test_query_skips_during_submit_stage_then_runs_after_submit_disabled(self):
        graph={'1':{'class_type':'CanvasProAsyncSubmit','inputs':{'queue_key':'step-queue'}}}
        with patch.object(nodes,'runtime',return_value=(self.store,self.client)),patch.object(nodes,'interrupt'),patch.object(nodes,'progress',return_value=lambda n,t:None):
            skipped=nodes.AsyncQuery().execute(queue_key='step-queue',prompt=graph)['result']
            self.assertTrue(json.loads(skipped[1])['query_skipped']);self.assertEqual(self.service.gets,[])
            for seed in [1,2,3]:nodes.AsyncSubmit().execute('gpt-image-2','p',queue_key='step-queue',seed=seed)
            self.assertEqual(self.service.gets,[])
            nodes.AsyncQuery().execute(queue_key='step-queue',wait_seconds=0,prompt={})
            result=nodes.AsyncQuery().execute(queue_key='step-queue',wait_seconds=5,prompt={})['result']
            self.assertEqual(len(result[0]),3)
        self.assertEqual(len(self.service.posts),3)

    def test_async_three_submissions_accumulate_and_query_without_reposting(self):
        with patch.object(nodes,'runtime',return_value=(self.store,self.client)),patch.object(nodes,'interrupt'),patch.object(nodes,'progress',return_value=lambda n,t:None):
            for seed in [11,12,13]:
                result=nodes.AsyncSubmit().execute('gpt-image-2','queued prompt',queue_key='my-queue',seed=seed)['result']
                self.assertTrue(result[2]);self.assertTrue(json.loads(result[1])['submit_only'])
            nodes.AsyncSubmit().execute('gpt-image-2','queued prompt',queue_key='my-queue',seed=13)
            self.assertEqual(len(self.service.posts),3);self.assertEqual(self.service.gets,[])
            self.assertEqual(len(self.store.queue_batches('my-queue')),3)
            resumed_store=Store(self.root)
            with patch.object(nodes,'runtime',return_value=(resumed_store,self.client)),patch('canvaspro.client.requests.post',side_effect=AssertionError('queries never submit')):
                pending=nodes.AsyncQuery().execute(queue_key='my-queue',wait_seconds=0)['result']
                self.assertEqual(type(pending[0][0]).__name__,'ExecutionBlocker')
                done=nodes.AsyncQuery().execute(queue_key='my-queue',wait_seconds=5)['result']
                self.assertEqual(len(done[0]),3);self.assertEqual(json.loads(done[1])['batch_count'],3)
                self.assertEqual(len(json.loads(done[1])['output_map']),3)
                with patch.object(self.client,'query',side_effect=AssertionError('cached tasks do not poll')):
                    again=nodes.AsyncQuery().execute(tasks_json=done[2],wait_seconds=0)['result']
                    self.assertEqual(type(again[0][0]).__name__,'ExecutionBlocker')
        self.assertEqual(len(self.service.posts),3)

    def test_async_submit_rejects_sync_models_and_invalid_queues_before_post(self):
        for opts in [dict(model='gpt-image-2.6-flare-W'),dict(model='gpt-image-2',model_input='gpt-image-2-SR'),dict(model='gpt-image-2',queue_key=''),dict(model='gpt-image-2',queue_key='x'*129)]:
            with self.assertRaises(ValueError):nodes.AsyncSubmit().execute(prompt='p',**opts)
        self.assertTrue(all(not m.endswith(('-W','-SR','-FULL')) for m in nodes.async_models()))
        self.assertEqual(self.service.posts,[])

    def test_async_query_imports_original_platform_ids_without_submit(self):
        batch=submit_batch(self.store,self.client,'source','gpt-image-2',['p'])
        task_id=self.store.read(batch)[1][0]['task_id']
        with patch.object(nodes,'runtime',return_value=(self.store,self.client)),patch.object(nodes,'interrupt'),patch.object(nodes,'progress',return_value=lambda n,t:None),patch('canvaspro.client.requests.post',side_effect=AssertionError('no POST')):
            nodes.AsyncQuery().execute(tasks_json=task_id,model='gpt-image-2')
            result=nodes.AsyncQuery().execute(tasks_json=task_id,model='gpt-image-2',wait_seconds=5)['result']
            self.assertTrue(torch.is_tensor(result[0][0]));self.assertIn('resource_urls',result[1])
        self.assertEqual(len(self.service.posts),1)

    def test_async_unknown_submission_is_retained_in_queue_without_replay(self):
        with patch.object(nodes,'runtime',return_value=(self.store,self.client)),patch.object(nodes,'interrupt'),patch.object(nodes,'progress',return_value=lambda n,t:None):
            first=nodes.AsyncSubmit().execute('gpt-image-2','bad-submit',queue_key='unknown',seed=99)['result']
            again=nodes.AsyncSubmit().execute('gpt-image-2','bad-submit',queue_key='unknown',seed=99)['result']
            queried=nodes.AsyncQuery().execute(queue_key='unknown',wait_seconds=0)['result']
        self.assertEqual(first[0],again[0]);self.assertEqual(len(self.service.posts),1)
        self.assertEqual(len(self.store.queue_batches('unknown')),1);self.assertIn('submit_unknown',queried[1])

    def test_simple_node_complete_prompt_count_concurrency_and_fixed_restore(self):
        prompt='主体：陶瓷杯\n构图：俯拍\n背景：纯白'
        with patch.object(nodes,'runtime',return_value=(self.store,self.client)),patch.object(nodes,'interrupt'),patch.object(nodes,'progress',return_value=lambda n,t:None):
            first=nodes.ImageGenerate().execute('gpt-image-2.6-flare-W',prompt,count=3,concurrency=3,seed=123,unique_id='simple-1')['result']
            again=nodes.ImageGenerate().execute('gpt-image-2.6-flare-W',prompt,count=3,seed=123,unique_id='simple-1')['result']
            self.assertEqual(first[2],again[2]);self.assertEqual(len(first[0]),3);self.assertEqual(len(self.service.posts),3)
            self.assertGreaterEqual(self.service.peak,2)
            changed=nodes.ImageGenerate().execute('gpt-image-2.6-flare-W',prompt+' changed',count=1,seed=123,unique_id='simple-1')['result']
            self.assertNotEqual(json.loads(first[2])['batch_id'],json.loads(changed[2])['batch_id'])
        self.assertTrue(all(body['prompt']==prompt for _,body in self.service.posts[:3]))
        self.assertNotIn('job_key',nodes.ImageGenerate.INPUT_TYPES()['optional'])

    def test_simple_multireference_generation_uses_all_existing_protocol_families(self):
        models=['gpt-image-2','T香蕉2.1','s-gpt-image-2','即梦-67-gpt-image-2.5-sunburst','gpt-image-2.6-flare-W','gpt-image-2.6-sunburst']
        refs=dict(image_1=torch.zeros(1,12,8,3),image_2=torch.ones(1,9,5,3))
        with patch.object(nodes,'runtime',return_value=(self.store,self.client)),patch.object(nodes,'interrupt'),patch.object(nodes,'progress',return_value=lambda n,t:None),patch('canvaspro.batch.host_key',return_value='host-test'),patch('canvaspro.batch.upload',return_value='https://i.ibb.co/test/ref.png') as upload:
            for model in models:
                images,info,handle=nodes.ImageGenerate().execute(model,'keep subject\nchange background',seed=1,wait_seconds=8,**refs)['result']
                self.assertTrue(torch.is_tensor(images[0]),info)
                recovered=nodes.RecoverResults().execute(handle,wait_seconds=0)['result']
                self.assertTrue(torch.is_tensor(recovered[0][0]))
            self.assertEqual(upload.call_count,2)
        self.assertEqual(len(self.service.posts),6)
        paths=[path for path,_ in self.service.posts]
        self.assertEqual(paths,['/kr/v1/images/edits','/kr/gemini/v1/images/generations','/hc/v1/images/edits/upload','/aistars/v1/images/edits','/v1/images/edits','/kr/gpt/v1/images/edits'])

    def test_simple_validation_and_empty_result_remain_safe(self):
        for value in [0,9,True,1.5]:
            with self.assertRaises(ValueError):nodes.ImageGenerate().execute('gpt-image-2','p',count=value)
        self.assertEqual(self.service.posts,[])
        with patch.object(nodes,'runtime',return_value=(self.store,self.client)),patch.object(nodes,'interrupt'),patch.object(nodes,'progress',return_value=lambda n,t:None):
            first=nodes.ImageGenerate().execute('gpt-image-2.6-flare-W','bad-submit',seed=77)['result']
            again=nodes.ImageGenerate().execute('gpt-image-2.6-flare-W','bad-submit',seed=77)['result']
        self.assertEqual(type(first[0][0]).__name__,'ExecutionBlocker');self.assertIn('submit_http_503',first[1]);self.assertEqual(first[2],again[2]);self.assertEqual(len(self.service.posts),1)

    def test_recovery_from_async_report_has_urls_and_never_posts(self):
        batch=submit_batch(self.store,self.client,'recover-report','gpt-image-2',['recovery'])
        query_batch(self.store,self.client,batch,0,.2,1)
        record=json.dumps({'query':{'batch_id':batch}})
        with patch.object(nodes,'runtime',return_value=(self.store,self.client)),patch.object(nodes,'interrupt'),patch.object(nodes,'progress',return_value=lambda n,t:None):
            result=nodes.RecoverResults().execute(record,wait_seconds=5)['result']
            self.assertEqual(len(result[0]),1)
            data=json.loads(result[1]);item=data['query']['items'][0]
            self.assertEqual(item['task_id'],'0');self.assertEqual(item['resource_urls'],[self.service.base+'/image/0'])
            self.assertTrue(item['cached_image']);self.assertTrue(item['resources'][0]['requires_api_key'])
            with patch.object(self.client,'query',side_effect=AssertionError('do not re-query completed')),patch.object(self.client,'download',side_effect=AssertionError('use cached data')):
                again=nodes.RecoverResults().execute(batch,wait_seconds=0)['result']
                self.assertEqual(len(again[0]),1)
        self.assertEqual(len(self.service.posts),1)

    def test_async_recovery_can_refresh_expired_resource_url(self):
        batch=submit_batch(self.store,self.client,'expired','gpt-image-2',['recovery'])
        self.store.update(batch,0,status='succeeded',urls=['https://expired.example.invalid/old.png'])
        body={'task_id':'0','status':'succeeded','data':[{'url':self.service.base+'/image/0'}]}
        with patch.object(nodes,'runtime',return_value=(self.store,self.client)),patch.object(nodes,'interrupt'),patch.object(nodes,'progress',return_value=lambda n,t:None),patch.object(self.client,'query',return_value=body) as query:
            recovered=nodes.RecoverResults().execute(batch,wait_seconds=0,refresh_urls=True)['result']
            query.assert_called_once();self.assertTrue(torch.is_tensor(recovered[0][0]))
            self.assertIn(self.service.base+'/image/0',recovered[1])
        self.assertEqual(len(self.service.posts),1)

    def test_refresh_does_not_erase_completed_resource(self):
        batch=submit_batch(self.store,self.client,'keep-url','gpt-image-2',['recovery'])
        original=self.service.base+'/image/0'
        self.store.update(batch,0,status='succeeded',urls=[original])
        with patch.object(self.client,'query',return_value={'task_id':'0','status':'queued'}):
            query_batch(self.store,self.client,batch,0,.2,1,refresh_success=True)
        saved=self.store.read(batch)[1][0]
        self.assertEqual(saved['status'],'succeeded');self.assertEqual(saved['urls'],[original])

    def test_sync_recovery_uses_url_or_cache_without_any_submit(self):
        task=nodes.PromptTask().execute('gpt-image-2.6-flare-W','sync-url')[0]
        with patch.object(nodes,'runtime',return_value=(self.store,self.client)),patch.object(nodes,'interrupt'),patch.object(nodes,'progress',return_value=lambda n,t:None):
            result=nodes.BatchExecute().execute(task,'sync-recover',wait_seconds=0)['result']
            data=json.loads(result[1]);self.assertTrue(data['query']['items'][0]['resource_urls'])
            self.assertFalse(data['query']['items'][0]['resources'][0]['requires_api_key'])
            with patch('canvaspro.client.requests.post',side_effect=AssertionError('recovery never submits')),patch.object(self.client,'download',side_effect=AssertionError('cached')):
                recovered=nodes.RecoverResults().execute(result[1],wait_seconds=0)['result']
                self.assertTrue(torch.is_tensor(recovered[0][0]))
        self.assertEqual(len(self.service.posts),1)

    def test_sync_timeout_blocks_only_images_and_preserves_original_batch(self):
        import requests
        task=nodes.PromptTask().execute('gpt-image-2.5-sunburst-W','timeout')[0]
        with patch.object(nodes,'runtime',return_value=(self.store,self.client)),patch.object(nodes,'interrupt'),patch.object(nodes,'progress',return_value=lambda n,t:None),patch('canvaspro.client.requests.post',side_effect=requests.Timeout) as post:
            result=nodes.BatchExecute().execute(task,'timeout-batch',wait_seconds=0,sync_timeout=900)['result']
            again=nodes.BatchExecute().execute(task,'timeout-batch',wait_seconds=0)['result']
        self.assertEqual(type(result[0][0]).__name__,'ExecutionBlocker')
        self.assertIn('sync_submit_timeout_outcome_unknown_no_retry',result[1])
        self.assertTrue(json.loads(result[1])['download']['no_images'])
        self.assertEqual(result[2],again[2]);self.assertEqual(post.call_count,1)
        self.assertEqual(post.call_args.kwargs['timeout'],900)

    def test_sync_failed_download_retry_and_cache_without_regeneration(self):
        from canvaspro.client import ClientError
        task=nodes.PromptTask().execute('gpt-image-2.6-flare-W','sync-url')[0]
        with patch.object(nodes,'runtime',return_value=(self.store,self.client)),patch.object(nodes,'interrupt'),patch.object(nodes,'progress',return_value=lambda n,t:None):
            with patch.object(self.client,'download',side_effect=ClientError('download_transport_error')):
                failed=nodes.BatchExecute().execute(task,'download-only',wait_seconds=0)['result']
            self.assertEqual(type(failed[0][0]).__name__,'ExecutionBlocker')
            self.assertIn('download_transport_error',failed[1])
            recovered=nodes.BatchExecute().execute(task,'download-only',wait_seconds=0)['result']
            self.assertEqual(len(recovered[0]),1);self.assertTrue(torch.is_tensor(recovered[0][0]))
            with patch.object(self.client,'download',side_effect=AssertionError('cached image must not download')) as download:
                cached=nodes.BatchExecute().execute(task,'download-only',wait_seconds=0)['result']
                self.assertEqual(len(cached[0]),1);download.assert_not_called()
        self.assertEqual(len(self.service.posts),1)
        self.assertEqual(json.loads(failed[2])["batch_id"],json.loads(recovered[2])["batch_id"]);self.assertEqual(recovered[2],cached[2])

    def test_shared_imgbb_key_without_local_configuration_and_overrides(self):
        self.assertNotIn("imgbb_api_key",nodes.BatchExecute.INPUT_TYPES()["optional"])
        from canvaspro.image_host import host_key
        with patch('canvaspro.image_host.DEFAULT_IMGBB_KEY','bundled-test-key'),patch.dict(os.environ,{'CANVASPRO_IMGBB_API_KEY':'','LOCALAPPDATA':str(self.root)}):
            self.assertEqual(host_key(),'bundled-test-key')
            self.assertEqual(host_key('personal-key'),'personal-key')
            with patch.dict(os.environ,{'CANVASPRO_IMGBB_API_KEY':'env-key'}):self.assertEqual(host_key(),'env-key')
            private=self.root/'CanvasProComfyUI/imgbb-key.txt';private.parent.mkdir();private.write_text('local-key')
            self.assertEqual(host_key(),'local-key')

    def test_imgbb_references_deduplicate_order_and_resume(self):
        model='即梦-67-gpt-image-2.5-sunburst'
        refs=dict(image_1=torch.zeros(1,12,8,3),image_2=torch.ones(1,10,6,3))
        tasks=nodes.PromptTask().execute(model,'edit',**refs)[0]*2
        calls=[]
        def hosted(blob,key,**kwargs):
            self.assertEqual(key,'host-secret');calls.append(blob);return f'https://i.ibb.co/fake/{len(calls)}.png'
        with patch('canvaspro.batch.upload',side_effect=hosted),patch.object(nodes,'runtime',return_value=(self.store,self.client)),patch.object(nodes,'interrupt'),patch.object(nodes,'progress',return_value=lambda n,t:None):
            result=nodes.BatchExecute().execute(tasks,'hosted',wait_seconds=5,imgbb_api_key='host-secret')['result']
            again=nodes.BatchExecute().execute(tasks,'hosted',wait_seconds=5)['result']
        self.assertEqual(len(calls),2);self.assertEqual(len(self.service.posts),2)
        self.assertEqual(len(result[0]),2);self.assertEqual(result[2],again[2])
        for path,body in self.service.posts:
            self.assertEqual(path,'/aistars/v1/images/edits');self.assertEqual(body['images'],['https://i.ibb.co/fake/1.png','https://i.ibb.co/fake/2.png'])
        self.assertNotIn('host-secret',result[1]+result[2]);self.assertNotIn(b'host-secret',(self.root/'tasks.sqlite3').read_bytes())

    def test_imgbb_failure_prevents_generation(self):
        from canvaspro.image_host import UploadError
        task=nodes.PromptTask().execute('即梦-67-gpt-image-2.5-sunburst','edit',image_1=torch.zeros(1,4,4,3))[0]
        with patch('canvaspro.batch.upload',side_effect=UploadError('imgbb_upload_failed')),patch.object(nodes,'runtime',return_value=(self.store,self.client)),patch.object(nodes,'interrupt'),patch.object(nodes,'progress',return_value=lambda n,t:None):
            result=nodes.BatchExecute().execute(task,'host-fail',wait_seconds=0,imgbb_api_key='host-secret')['result']
        self.assertEqual(self.service.posts,[]);self.assertIn('reference_upload_failed_no_generation',result[1])

    def test_imgbb_expiration_and_secret_isolation(self):
        from canvaspro.image_host import upload,UploadError
        from unittest.mock import MagicMock
        response=MagicMock();response.status_code=200;response.json.return_value={'success':True,'data':{'expiration':'10800','url':'https://i.ibb.co/fake/ref.png'}}
        response.__enter__.return_value=response
        with patch('canvaspro.image_host.requests.post',return_value=response) as post:
            self.assertEqual(upload(b'image','host-secret'),'https://i.ibb.co/fake/ref.png')
            self.assertEqual(post.call_args.kwargs['data'],{'key':'host-secret','expiration':'10800'})
            self.assertNotIn('headers',post.call_args.kwargs)
            response.json.return_value['data']['expiration']='0'
            with self.assertRaises(UploadError):upload(b'image','host-secret')

    def test_new_kr25_routes_prompt_pixels_uploads_and_recovery(self):
        from canvaspro.protocol import KR25,query_path
        tasks=[]
        for model in KR25:
            for refs in [{},{'image_1':torch.zeros(1,12,16,3),'image_2':torch.zeros(1,9,5,3)},{'reference_urls':'https://example.com/a.png\nhttps://example.com/b.png'}]:
                tasks.extend(nodes.PromptTask().execute(model,'new KR',quality='max',width=1280,height=720,**refs)[0])
            self.assertTrue(query_path(model,'123').startswith('/kr/gpt/'))
            build_request(model,'猫'*32000,size='auto',quality='xhigh')
            for args in [dict(size='16:9'),dict(size='1024x1024',image_size='2K'),dict(size='4096x4096')]:
                with self.assertRaises(ValueError):build_request(model,'p',**args)
            with self.assertRaises(ValueError):build_request(model,'猫'*32001,size='auto')
        with patch.object(nodes,'runtime',return_value=(self.store,self.client)),patch.object(nodes,'interrupt'),patch.object(nodes,'progress',return_value=lambda n,t:None):
            first=nodes.BatchExecute().execute(tasks,'new-kr25',wait_seconds=30)['result']
            again=nodes.BatchExecute().execute(tasks,'new-kr25',wait_seconds=30)['result']
        self.assertEqual(len(first[0]),12,first[1]);self.assertEqual(len(again[0]),12)
        self.assertEqual(len(self.service.posts),12)
        self.assertTrue(all(path.startswith('/kr/gpt/') for path,_ in self.service.posts))
        self.assertTrue(any('/artifacts/image-1/content' in p for p,_ in self.service.auth))

    def test_w_auto_and_no_download_key(self):
        item=nodes.PromptTask().execute('gpt-image-2.6-flare-W','sync-url',size_mode='auto')[0]
        self.assertEqual(item[0]['size'],'auto')
        with patch.object(nodes,'runtime',return_value=(self.store,self.client)),patch.object(nodes,'interrupt'),patch.object(nodes,'progress',return_value=lambda n,t:None):
            images,info,handle=nodes.BatchExecute().execute(item,'w-no-key',wait_seconds=5)['result']
        self.assertEqual(len(images),1)
        self.assertTrue(all(auth is None for _,auth in self.service.auth))
        self.assertEqual(self.service.posts[0][1]['output_format'],'png')

    def test_sync_all_models_file_edit_resume_and_mixed(self):
        from canvaspro.protocol import SYNC
        self.assertEqual(len(MODELS),62)
        items=[]
        for model in SYNC:
            items.extend(nodes.PromptTask().execute(model,"sync b64",quality="high" if SYNC[model]["qualities"] else "",width=1280,height=720)[0])
            items.extend(nodes.PromptTask().execute(model,"sync-url",image_1=torch.zeros(1,12,16,3),image_2=torch.ones(1,8,10,3))[0])
        items.extend(nodes.PromptTask().execute("T香蕉2.1","async banana")[0])
        with patch.object(nodes,"runtime",return_value=(self.store,self.client)),patch.object(nodes,"interrupt"),patch.object(nodes,"progress",return_value=lambda n,t:None):
            result=nodes.BatchExecute().execute(items,"sync-mixed",wait_seconds=5,concurrency=4)["result"]
            self.assertEqual(len(result[0]),len(items))
            self.assertEqual(result[0][0].shape[1:3],(32,24))
            persisted=Store(self.root)
            with patch.object(nodes,"runtime",return_value=(persisted,self.client)):
                again=nodes.BatchExecute().execute(items,"sync-mixed",wait_seconds=5)["result"]
            self.assertEqual(len(again[0]),len(items))
        self.assertEqual(len(self.service.posts),len(items))
        self.assertTrue(all('/kr/gemini/' in u for u in self.service.gets))
        for path,body in self.service.posts:
            if path=='/v1/images/edits': self.assertEqual(body['upload_fields'],['image[]','image[]'])
        self.assertNotIn('b64_json',result[1]+result[2])

    def test_sync_transport_timeout_no_retry_and_unknown_aistars(self):
        import requests
        with patch('canvaspro.client.requests.post',side_effect=requests.Timeout) as post:
            batch=submit_batch(self.store,self.client,'lost-sync','gpt-image-2-SR',['p'],size='1024x1024')
            submit_batch(self.store,self.client,'lost-sync','gpt-image-2-SR',['p'],size='1024x1024')
            self.assertEqual(post.call_count,1)
            self.assertEqual(post.call_args.kwargs['timeout'],600)
            self.assertEqual(self.store.read(batch)[1][0]['status'],'submit_unknown')
        self.assertEqual(Client.normalize_aistars({'id':'123','status':'unknown'},'123')['status'],'unknown')
        self.assertEqual(build_request('即梦-23-gemini-nano-banana-2.1','p',size='1:1',image_size='2K',urls=['http://example.com/a.png'])[0],'/aistars/v1/images/edits')

    def test_sync_validation_and_uncertain_submit_never_replays(self):
        from canvaspro.protocol import SYNC
        for model in SYNC:
            for args in [dict(size='16:9'),dict(size='4096x4096'),dict(size='1024x576'),dict(size='1024x1024',image_size='1K'),dict(size='1024x1024',urls=['https://example.com/a.png']),dict(size='1024x1024',files=[b'a']*17)]:
                with self.assertRaises(ValueError):build_request(model,'p',**args)
        with self.assertRaises(ValueError):build_request('gpt-image-2-SR','p',size='1024x1024',quality='max')
        for prompt in ['bad-submit','invalid-sync']:
            batch=submit_batch(self.store,self.client,prompt,'gpt-image-2-SR',[prompt],size='1024x1024')
            self.assertEqual(self.store.read(batch)[1][0]['status'],'submit_unknown')
            submit_batch(self.store,self.client,prompt,'gpt-image-2-SR',[prompt],size='1024x1024')
        self.assertEqual(len(self.service.posts),2)

    def test_independent_multiline_tasks(self):
        a = nodes.PromptTask().execute("gpt-image-2", "主体：键盘\n构图：俯拍\n保留文字", image_1=torch.zeros(1,7,11,3))[0]
        b = nodes.PromptTask().execute("gpt-image-2", "主体：小猫\n背景：纯白", image_1=torch.ones(1,13,5,3))[0]
        tasks = nodes.MergeTasks().execute(a,b)[0]
        with patch.object(nodes, "runtime", return_value=(self.store,self.client)), patch.object(nodes,"interrupt"), patch.object(nodes,"progress",return_value=lambda n,t:None):
            result = nodes.SubmitTasks().execute(tasks,"independent",2,1)
            self.assertEqual(result,nodes.SubmitTasks().execute(tasks,"independent",2,1))
            changed = [{**a[0], "prompt":"changed"}, b[0]]
            with self.assertRaises(ValueError):
                nodes.SubmitTasks().execute(changed,"independent",2,1)
        bodies = {body["prompt"]:body for _,body in self.service.posts}
        self.assertEqual(set(bodies),{a[0]["prompt"],b[0]["prompt"]})
        self.assertEqual(Image.open(io.BytesIO(bodies[a[0]["prompt"]]["uploads"][0])).size,(11,7))
        self.assertEqual(Image.open(io.BytesIO(bodies[b[0]["prompt"]]["uploads"][0])).size,(5,13))
        invalid = [{**a[0],"quality":"invalid"}, b[0]]
        with self.assertRaises(ValueError):
            submit_batch(self.store,self.client,"invalid","gpt-image-2",[x["prompt"] for x in invalid],task_items=invalid)
        self.assertEqual(len(self.service.posts),2)
        banana = nodes.PromptTask().execute("T香蕉2","test")[0]
        with self.assertRaises(ValueError):
            nodes.MergeTasks().execute(a,banana)

    def test_combined_wait_fetch_and_resume(self):
        batch = self.submit(["a", "fail", "b"])
        with patch.object(nodes, "runtime", return_value=(self.store,self.client)), patch.object(nodes,"interrupt"), patch.object(nodes,"progress",return_value=lambda n,t:None):
            result = nodes.WaitFetch().execute(self.store.handle(batch), 5)
            images, info = result["result"]
            self.assertEqual(len(images),2)
            self.assertNotEqual(images[0].shape,images[1].shape)
            self.assertEqual(json.loads(info)["download"]["output_indices"],[0,2])
            again = nodes.WaitFetch().execute(self.store.handle(batch),0)
            self.assertEqual(len(again["result"][0]),2)
        self.assertEqual(len(self.service.posts),3)
        pending = submit_batch(self.store,self.client,"pending-combined","gpt-image-2",["always-pending"])
        with patch.object(nodes, "runtime", return_value=(self.store,self.client)), patch.object(nodes,"interrupt"), patch.object(nodes,"progress",return_value=lambda n,t:None):
            images, info = nodes.WaitFetch().execute(self.store.handle(pending),1)["result"]
            self.assertEqual(type(images[0]).__name__,"ExecutionBlocker")
            self.assertIn("wait_timeout_query_again",info)
        self.assertEqual(len(self.service.posts),4)

    def test_mixed_batch_execute_and_process_resume(self):
        bundles = [nodes.PromptTask().execute(model, "完整提示词\n第二行" + str(i))[0]
            for i,model in enumerate(["gpt-image-2", "T香蕉2", "s-gpt-image-2.5-flare"])]
        with patch.object(nodes,"runtime",return_value=(self.store,self.client)), patch.object(nodes,"interrupt"), patch.object(nodes,"progress",return_value=lambda n,t:None):
            result = nodes.BatchExecute().execute(bundles[0], "mixed-batch",3,wait_seconds=5,
                task_2=bundles[1], task_3=bundles[2])
            images, info, handle = result["result"]
            self.assertEqual(len(images),3)
            self.assertEqual(json.loads(info)["download"]["output_indices"],[0,1,2])
            batch = self.store.resolve(handle)
            saved = self.store.read(batch)[1]
            for t in saved:
                from canvaspro.protocol import query_path
                self.assertIn(query_path(t["model"],t["task_id"]),self.service.gets)
            nodes.BatchExecute().execute(bundles[0], "mixed-batch",8,wait_seconds=0,task_2=bundles[1],task_3=bundles[2])
            with self.assertRaises(ValueError):
                nodes.BatchExecute().execute(bundles[0],"mixed-batch",3,wait_seconds=0,task_2=bundles[2],task_3=bundles[1])
        self.assertEqual(len(self.service.posts),3)
        self.assertGreaterEqual(self.service.peak,2)
        script = "import sys; sys.path.insert(0,sys.argv[1]); import test_integration; from canvaspro.store import Store; from canvaspro.client import Client; from canvaspro.batch import query_batch; from pathlib import Path; s=Store(Path(sys.argv[2])); b=s.by_key('mixed-batch'); query_batch(s,Client(sys.argv[3],'fake-secret',1),b,0,.2,3); assert len({t['model'] for t in s.read(b)[1]})==3; print('mixed resume passed')"
        resumed = subprocess.run([sys.executable,"-c",script,str(ROOT/'tests'),str(self.root),self.service.base],capture_output=True,text=True,timeout=30)
        self.assertEqual(resumed.returncode,0,resumed.stderr)
        self.assertEqual(len(self.service.posts),3)

    def test_mixed_preflight_all_tasks_before_post(self):
        good = nodes.PromptTask().execute("gpt-image-2","valid")[0]
        bad = [{**good[0], "model":"T香蕉2", "size":"1024x1024"}]
        with patch.object(nodes,"runtime",return_value=(self.store,self.client)), patch.object(nodes,"interrupt"), patch.object(nodes,"progress",return_value=lambda n,t:None):
            with self.assertRaises(ValueError):
                nodes.BatchExecute().execute(good,"invalid-mixed",task_2=bad)
            with self.assertRaises(ValueError):
                nodes.BatchExecute().execute(good*257,"too-many")
        self.assertEqual(self.service.posts,[])

    def test_legacy_database_migration(self):
        import sqlite3
        legacy = self.root / "legacy"
        legacy.mkdir()
        with sqlite3.connect(legacy / "tasks.sqlite3") as db:
            db.executescript("CREATE TABLE batches (id TEXT PRIMARY KEY,job_key TEXT UNIQUE,fingerprint TEXT,base TEXT,model TEXT,created REAL); CREATE TABLE tasks (batch TEXT,position INTEGER,status TEXT,task_id TEXT,detail TEXT,urls TEXT DEFAULT '[]',PRIMARY KEY(batch,position));")
            db.execute("INSERT INTO batches VALUES ('old','old-key','fp',?,'T香蕉2',0)",(self.service.base,))
            db.execute("INSERT INTO tasks VALUES ('old',0,'queued','existing','','[]')")
        db.close()
        migrated = Store(legacy)
        self.assertEqual(migrated.by_key("old-key"),"old")
        self.assertEqual(migrated.read("old")[1][0]["model"],"T香蕉2")
        self.assertEqual(Store(legacy).handle("old"),migrated.handle("old"))

    def test_batch_status_events(self):
        from types import SimpleNamespace
        events=[]
        fake = SimpleNamespace(PromptServer=SimpleNamespace(instance=SimpleNamespace(send_sync=lambda name,data:events.append((name,data)))))
        task = nodes.PromptTask().execute("gpt-image-2","status")[0]
        with patch.dict(sys.modules, {"server":fake}), patch.object(nodes,"runtime",return_value=(self.store,self.client)), patch.object(nodes,"interrupt"), patch.object(nodes,"progress",return_value=lambda n,t:None):
            result = nodes.BatchExecute().execute(task,"events",wait_seconds=5,unique_id="99")
        self.assertEqual(len(result["result"][0]),1)
        self.assertEqual(events[-1][0],"canvaspro.batch_status")
        self.assertEqual(events[-1][1]["node_id"],"99")
        self.assertEqual(events[-1][1]["counts"]["succeeded"],1)
        self.assertNotIn("fake-secret",json.dumps(events))

    def test_direct_node_key_without_server_configuration(self):
        task = nodes.PromptTask().execute("gpt-image-2","direct key")[0]
        env = dict(CANVASPRO_API_KEY="",CANVASPRO_KEY_FILE=str(self.root/"absent-key"),CANVASPRO_DATA_DIR=str(self.root),CANVASPRO_BASE_URL=self.service.base,CANVASPRO_ALLOW_LOCAL_TEST="1")
        with patch.dict(os.environ,env), patch.object(nodes,"interrupt"), patch.object(nodes,"progress",return_value=lambda n,t:None):
            images, info, handle = nodes.BatchExecute().execute(task,"direct-key",wait_seconds=5,api_key="fake-secret")["result"]
            self.assertEqual(len(images),1)
            self.assertTrue(all(auth=="Bearer fake-secret" for _,auth in self.service.auth))
            self.assertNotIn("fake-secret",info+handle)
            self.assertNotIn(b"fake-secret",(self.root/"tasks.sqlite3").read_bytes())
            from canvaspro.config import settings
            with patch.dict(os.environ,{"CANVASPRO_API_KEY":"other-key"}):
                self.assertEqual(settings("fake-secret")[1],"fake-secret")
            with self.assertRaises(ValueError): settings("bad key")

    def test_separate_width_height_and_legacy_size(self):
        self.assertNotIn("pixel_size",nodes.PromptTask.INPUT_TYPES()["optional"])
        for w,h in [(1024,1024),(2048,2048),(3840,2160),(2160,3840)]:
            item=nodes.PromptTask().execute("gpt-image-2","size",width=w,height=h)[0][0]
            self.assertEqual(item["size"],f"{w}x{h}")
        legacy=nodes.PromptTask().execute("gpt-image-2","old",pixel_size="1536x1024")[0][0]
        self.assertEqual(legacy["size"],"1536x1024")
        ratio=nodes.PromptTask().execute("gpt-image-2","ratio",size_mode="ratio",aspect_ratio="16:9",image_size="4K",width=1024,height=1024)[0][0]
        self.assertEqual((ratio["size"],ratio["image_size"]),("16:9","4K"))
        with self.assertRaises(ValueError):
            nodes.PromptTask().execute("gpt-image-2","invalid",width=4096,height=4096)
        with self.assertRaises(ValueError):
            nodes.PromptTask().execute("gpt-image-2","invalid",width=1024)

    def test_batch_seed_resumes_or_creates_new_paid_batch(self):
        task = nodes.PromptTask().execute("gpt-image-2", "seed test")[0]
        changed = nodes.PromptTask().execute("gpt-image-2", "changed prompt")[0]
        env = dict(CANVASPRO_API_KEY="fake-secret", CANVASPRO_DATA_DIR=str(self.root),
            CANVASPRO_BASE_URL=self.service.base, CANVASPRO_ALLOW_LOCAL_TEST="1")
        with patch.dict(os.environ, env), patch.object(nodes, "interrupt"), patch.object(nodes, "progress", return_value=lambda n,t:None):
            run = nodes.BatchExecute().execute
            first = run(task, "seed-batch", seed=123, wait_seconds=5)["result"]
            resumed = run(task, "seed-batch", seed=123, wait_seconds=5)["result"]
            self.assertEqual(first[2], resumed[2])
            self.assertEqual(len(self.service.posts), 1)
            with self.assertRaisesRegex(ValueError, "seed"):
                run(changed, "seed-batch", seed=123, wait_seconds=5)
            self.assertEqual(len(self.service.posts), 1)
            second = run(changed, "seed-batch", seed=124, wait_seconds=5)["result"]
            self.assertNotEqual(first[2], second[2])
            self.assertEqual(len(self.service.posts), 2)
            self.assertEqual(json.loads(second[1])["effective_job_key"], "seed-batch::seed=124")
            self.assertNotIn("seed", self.service.posts[0][1])
            for bad in [-1, 9007199254740992, 1.5, True]:
                with self.assertRaises(ValueError): run(task, "invalid", seed=bad)
            self.assertEqual(len(self.service.posts), 2)

    def test_linked_model_and_dimensions_override_manual_fields(self):
        task = nodes.PromptTask()
        item = task.execute("T香蕉2", "wired", width=1024, height=1024,
            model_input=" gpt-image-2 ", width_input=1280, height_input=720)[0][0]
        self.assertEqual((item["model"], item["size"]), ("gpt-image-2", "1280x720"))
        single = task.execute("gpt-image-2", "single", width=1024, height=1280, width_input=720)[0][0]
        self.assertEqual(single["size"], "720x1280")
        banana = task.execute("gpt-image-2", "banana", model_input="T香蕉2",
            width_input=1280, height_input=720, aspect_ratio="16:9", image_size="2K")[0][0]
        self.assertEqual((banana["model"], banana["size"], banana["image_size"]), ("T香蕉2", "16:9", "2K"))
        for kwargs in [{"model_input":""}, {"model_input":"unknown"}, {"width_input":True},
                {"height_input":-1}, {"width_input":1.5}, {"width_input":4096, "height_input":4096}]:
            with self.assertRaises(ValueError): task.execute("gpt-image-2", "bad", width=1024, height=1024, **kwargs)
        for name in ("model_input", "width_input", "height_input"):
            self.assertTrue(task.INPUT_TYPES()["optional"][name][1]["forceInput"])

    def tearDown(self):
        self.service.shutdown()
        self.service.server_close()
        self.thread.join()
        self.tmp.cleanup()
    def submit(self, prompts, **kwargs):
        return submit_batch(self.store, self.client, "batch", "gpt-image-2", prompts, **kwargs)

    def test_order_partial_failure_concurrency_restart_and_no_replay(self):
        batch = self.submit(["a", "fail", "b", "c", "d"], concurrency=2)
        self.assertEqual(self.service.gets, [])
        self.assertEqual(len(self.service.posts), 5)
        self.assertLessEqual(self.service.peak, 2)
        restarted = Store(self.root)
        self.assertEqual(batch, submit_batch(restarted, self.client, "batch", "gpt-image-2", ["a", "fail", "b", "c", "d"]))
        self.assertEqual(len(self.service.posts), 5)
        query_batch(restarted, self.client, batch, 5, .2, 2)
        _, tasks = restarted.read(batch)
        self.assertEqual([t["position"] for t in tasks], list(range(5)))
        self.assertEqual([t["status"] for t in tasks], ["succeeded", "failed", "succeeded", "succeeded", "succeeded"])
        self.assertNotIn("fake-secret", restarted.handle(batch))
        self.assertNotIn(b"fake-secret", restarted.path.read_bytes())

    def test_submit_timeout_http_failure_and_missing_id_not_retried(self):
        batch = self.submit(["submit-timeout", "bad-submit", "missing-id"], concurrency=2)
        self.assertEqual(len(self.service.posts), 3)
        self.assertTrue(all(t["status"] == "submit_unknown" for t in self.store.read(batch)[1]))
        self.submit(["submit-timeout", "bad-submit", "missing-id"])
        query_batch(self.store, self.client, batch, 1, .2, 2)
        self.assertEqual(len(self.service.posts), 3)
        self.assertEqual(self.service.gets, [])

    def test_new_process_restores_without_post(self):
        batch = self.submit(["a", "b"])
        script = """
import sys
sys.path.insert(0, sys.argv[1])
from test_integration import Store, Client, submit_batch, query_batch
from pathlib import Path
store = Store(Path(sys.argv[2]))
client = Client(sys.argv[3], 'fake-secret', 1)
batch = submit_batch(store, client, 'batch', 'gpt-image-2', ['a', 'b'])
query_batch(store, client, batch, 5, .2, 2)
assert all(t['status'] == 'succeeded' for t in store.read(batch)[1])
print(batch)
"""
        result = subprocess.run([sys.executable, "-c", script, str(ROOT / "tests"), str(self.root), self.client.base], capture_output=True, text=True, timeout=30)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout.strip(), batch)
        self.assertEqual(len(self.service.posts), 2)

    def test_preflight_and_job_key_conflict(self):
        with self.assertRaises(ValueError):
            self.submit(["ok", ""], concurrency=2)
        self.assertEqual(self.service.posts, [])
        self.submit(["ok"])
        with self.assertRaises(ValueError):
            self.submit(["different"])
        self.assertEqual(len(self.service.posts), 1)

    def test_query_timeout_and_get_retry(self):
        batch = self.submit(["always-pending", "query-retry"])
        query_batch(self.store, self.client, batch, 2, .2, 2)
        tasks = self.store.read(batch)[1]
        self.assertEqual(tasks[0]["detail"], "wait_timeout_query_again")
        self.assertEqual(tasks[1]["status"], "succeeded")
        self.assertEqual(len(self.service.posts), 2)
        query_batch(self.store, self.client, batch, 0, .2, 2)
        self.assertEqual(len(self.service.posts), 2)

    def test_crash_sending_and_prepared_records_never_replayed(self):
        batch, _ = self.store.create("batch", "fingerprint", self.client.base, "gpt-image-2", 2)
        self.store.claim(batch, 0)
        restarted = Store(self.root)
        self.assertEqual(restarted.read(batch)[1][0]["status"], "submit_unknown")
        self.assertEqual(restarted.create("batch", "fingerprint", self.client.base, "gpt-image-2", 2), (batch, False))
        self.assertEqual(self.service.posts, [])

    def test_cancel_wait_preserves_task(self):
        batch = self.submit(["always-pending"])
        start = time.monotonic()
        def interrupt():
            if time.monotonic() - start > .4:
                raise InterruptedError("user cancelled")
        with self.assertRaises(InterruptedError):
            query_batch(self.store, self.client, batch, 30, .2, 1, interrupt=interrupt)
        task = self.store.read(batch)[1][0]
        self.assertEqual(task["detail"], "wait_cancelled")
        self.assertTrue(task["task_id"])
        self.assertEqual(len(self.service.posts), 1)

    def test_all_models_native_paths_and_upload_fields(self):
        b = io.BytesIO()
        Image.new("RGB", (4, 4)).save(b, format="PNG")
        files = [b.getvalue(), b.getvalue()]
        for index, model in enumerate(MODELS[:7]):
            submit_batch(self.store, self.client, str(index), model, ["edit"], files=files)
        paths = [p for p, _ in self.service.posts]
        self.assertEqual(paths, ["/kr/v1/images/edits"] + ["/kr/gemini/v1/images/generations"]*3 + ["/hc/v1/images/edits/upload"]*3)
        self.assertEqual(self.service.posts[0][1]["upload_fields"], ["image[]"]*2)
        self.assertEqual(self.service.posts[4][1]["upload_fields"], ["image"]*2)
        self.assertEqual(self.service.posts[4][1]["uploads"], files)
        body = self.service.posts[1][1]
        self.assertEqual(len(body["contents"][0]["parts"]), 3)
        self.assertNotIn("size", body)

    def test_banana_21_text_edit_query_and_wired_model(self):
        from canvaspro.protocol import query_path
        self.assertIn("T香蕉2.1", nodes.PromptTask.INPUT_TYPES()["required"]["model"][0])
        self.assertIn("T香蕉2.1", nodes.ModelSubmit.INPUT_TYPES()["required"]["model"][0])
        text = nodes.PromptTask().execute("T香蕉2.1", "text generation", aspect_ratio="16:9", image_size="2K")[0]
        edit = nodes.PromptTask().execute("gpt-image-2", "multi-image edit", model_input="T香蕉2.1",
            image_size="4K", image_1=torch.zeros((1,7,11,3)), image_2=torch.zeros((1,5,9,3)))[0]
        env = dict(CANVASPRO_API_KEY="fake-secret", CANVASPRO_DATA_DIR=str(self.root),
            CANVASPRO_BASE_URL=self.service.base, CANVASPRO_ALLOW_LOCAL_TEST="1")
        with patch.dict(os.environ, env), patch.object(nodes,"interrupt"), patch.object(nodes,"progress",return_value=lambda n,t:None):
            images, info, handle = nodes.BatchExecute().execute(text, "banana-21", task_2=edit, concurrency=1, wait_seconds=5)["result"]
        self.assertEqual(len(images), 2)
        for path, body in self.service.posts:
            self.assertEqual(path, "/kr/gemini/v1/images/generations")
            self.assertEqual(body["model"], "T香蕉2.1")
            self.assertNotIn("quality", body)
            self.assertNotIn("size", body)
        self.assertEqual(self.service.posts[0][1]["generationConfig"]["imageConfig"], {"aspectRatio":"16:9", "imageSize":"2K"})
        self.assertEqual(len(self.service.posts[1][1]["contents"][0]["parts"]), 3)
        self.assertEqual(query_path("T香蕉2.1", "example-id"), "/kr/gemini/v1/images/tasks/example-id")
        self.assertTrue(all(t["model"] == "T香蕉2.1" for t in json.loads(handle)["tasks"]))
        self.assertEqual(json.loads(info)["query"]["counts"]["succeeded"], 2)
        with self.assertRaises(ValueError): build_request("T香蕉2.1", "too many", files=[b"a"]*15)
        with self.assertRaises(ValueError): build_request("T香蕉2.1", "URL", urls=["https://example.com/ref.png"])

    def test_expanded_banana_ratios_keep_gpt_and_pro_limits(self):
        from canvaspro.protocol import ratios
        for model in ("T香蕉2","T香蕉2.1","T香蕉pro"):
            for ratio in ratios(model):
                _,body,_=build_request(model,"test",size=ratio,image_size="2K")
                self.assertEqual(body['generationConfig']['imageConfig']['aspectRatio'],ratio)
        for ratio in ("1:4","4:1","1:8","8:1"):
            with self.assertRaises(ValueError):build_request("T香蕉pro","test",size=ratio)
        with self.assertRaises(ValueError):build_request("gpt-image-2","test",size="1:8")

    def test_new_image_models_text_url_edit_query_download_and_no_replay(self):
        from canvaspro.protocol import AISTARS
        tasks=[]
        for model,spec in AISTARS.items():
            for ratio in spec['ratios']:
                for tier in spec['resolutions']:
                    build_request(model,'contract',size=ratio,image_size=tier)
            with self.assertRaises(ValueError):
                build_request(model,'too many',size=spec['ratios'][0],image_size=spec['resolutions'][0],
                    urls=['https://example.com/ref.png']*(spec['references']+1))
            for prompt,urls in [('text',''),('edit','https://example.com/ref.png')]:
                tasks.extend(nodes.PromptTask().execute(model,prompt,aspect_ratio=spec['ratios'][0],
                    image_size=spec['resolutions'][0],reference_urls=urls)[0])
        env=dict(CANVASPRO_API_KEY="fake-secret",CANVASPRO_DATA_DIR=str(self.root),CANVASPRO_BASE_URL=self.service.base,CANVASPRO_ALLOW_LOCAL_TEST="1")
        with patch.dict(os.environ,env),patch.object(nodes,'interrupt'),patch.object(nodes,'progress',return_value=lambda n,t:None):
            first=nodes.BatchExecute().execute(tasks,'new-models',concurrency=8,wait_seconds=10)['result']
            again=nodes.BatchExecute().execute(tasks,'new-models',concurrency=8,wait_seconds=10)['result']
        self.assertEqual(len(first[0]),len(tasks));self.assertEqual(len(self.service.posts),len(tasks))
        self.assertEqual(first[2],again[2])
        for path,body in self.service.posts:
            self.assertEqual(path,'/aistars/v1/images/'+('edits' if body['prompt']=='edit' else 'generations'))
            self.assertIn(body['resolution'],AISTARS[body['model']]['resolutions'])
            self.assertNotIn('quality',body);self.assertNotIn('size',body)
        self.assertTrue(all(p.startswith('/aistars/v1/tasks/') for p in self.service.gets))
        with self.assertRaises(ValueError):build_request('即梦-65-seedream-5-lite','test',size='1:1',image_size='1K')
        with self.assertRaises(ValueError):build_request('即梦-55-gpt-image-2','test',size='21:9',image_size='1K')
        with self.assertRaises(ValueError):build_request('即梦-55-gpt-image-2','test',size='1:1',image_size='1K',files=[b'image'])

    def test_jimeng_banana3_wide_edit_nine_images_query_and_restore(self):
        model='即梦-23-gemini-nano-banana-3'
        refs={f'image_{i}':torch.full((1,4,4,3),i/10) for i in range(1,10)}
        urls=[f'https://i.ibb.co/fake/{i}.png' for i in range(1,10)]
        with patch.object(nodes,'runtime',return_value=(self.store,self.client)),patch.object(nodes,'interrupt'),patch.object(nodes,'progress',return_value=lambda n,t:None),patch('canvaspro.batch.upload',side_effect=urls) as upload:
            handle=nodes.AsyncSubmit().execute(model,'wide edit',reference_count=9,seed=123,aspect_ratio='21:9',image_size='4K',**refs)['result'][0]
            path,body=self.service.posts[0]
            self.assertEqual(path,'/aistars/v1/images/edits')
            self.assertEqual(body,dict(model=model,prompt='wide edit',aspect_ratio='21:9',resolution='4K',n=1,images=urls))
            self.assertEqual(upload.call_count,9)
            with patch('canvaspro.client.requests.post',side_effect=AssertionError('query/restore must not submit')):
                queried=nodes.AsyncQuery().execute(tasks_json=handle)['result']
                restored=nodes.RecoverResults().execute(handle,wait_seconds=0)['result']
                self.assertTrue(torch.is_tensor(queried[0][0]));self.assertTrue(torch.equal(queried[0][0],restored[0][0]))
            self.assertEqual(len(self.service.posts),1)
            with self.assertRaises(ValueError):nodes.PromptTask().execute(model,'ten refs',reference_count=10)
            with self.assertRaises(ValueError):nodes.PromptTask().execute(model,'unsupported ratio',aspect_ratio='1:8')

    def test_seedream_55_new_1k_generate_edit_rejects_4k_before_submission(self):
        model='即梦-65-seedream-5.5'
        with patch.object(nodes,'runtime',return_value=(self.store,self.client)),patch.object(nodes,'interrupt'),patch.object(nodes,'progress',return_value=lambda n,t:None):
            for seed,refs in enumerate(({},dict(reference_urls='https://example.com/reference.png'))):
                nodes.AsyncSubmit().execute(model,'new 1K',seed=seed,aspect_ratio='9:16',image_size='1K',**refs)
                path,body=self.service.posts[-1]
                self.assertEqual(path,'/aistars/v1/images/'+('edits' if refs else 'generations'))
                self.assertEqual(body['resolution'],'1K');self.assertEqual(body['aspect_ratio'],'9:16')
            with self.assertRaises(ValueError):nodes.AsyncSubmit().execute(model,'invalid 4K',seed=99,image_size='4K')
        self.assertEqual(len(self.service.posts),2)

    def test_hc26_high_is_a_quality_value_not_document_prose(self):
        for model in ('s-gpt-image-2.6-flare-HC','s-gpt-image-2.6-sunburst-HC'):
            path,body,_=build_request(model,'high quality',size='1024x1024',quality='high')
            self.assertEqual(path,'/hc-gpt/v1/images/generations');self.assertEqual(body['quality'],'high')
            for value in ('high；本款不开放xhigh／max','xhigh','max'):
                with self.assertRaises(ValueError):build_request(model,'invalid quality',quality=value)
        capabilities=json.loads((ROOT/'capabilities.json').read_text(encoding='utf-8'))['images']
        self.assertEqual(capabilities['count'],len(MODELS));self.assertEqual({m['model'] for m in capabilities['models']},set(MODELS))

    def test_banana3_layers_complete_cache_alpha_and_download_retry(self):
        from canvaspro.client import ClientError
        batch,_=self.store.create('layers','layers',self.client.base,'T香蕉3',1)
        self.store.update(batch,0,status='processing',task_id='layers-id')
        body={'task_id':'layers-id','status':'succeeded','data':[{'url':'https://example.com/a.png'},{'url':'https://example.com/b.jpg'}]}
        with patch.object(self.client,'query',return_value=body):query_batch(self.store,self.client,batch,0,2,1)
        blobs=[]
        for mode in ['RGBA','RGB']:
            b=io.BytesIO();Image.new(mode,(8,8),(1,2,3,0) if mode=='RGBA' else (1,2,3)).save(b,format='PNG' if mode=='RGBA' else 'JPEG');blobs.append(b.getvalue())
        with patch.object(nodes,'runtime',return_value=(self.store,self.client)),patch.object(nodes,'interrupt'),patch.object(nodes,'progress',return_value=lambda n,t:None):
            with patch.object(self.client,'download',side_effect=[blobs[0],ClientError('download_error')]):
                failed=nodes.Fetch().execute(self.store.handle(batch),1,30)['result']
                self.assertIn('download_failed',failed[1]);self.assertIsNone(self.store.read(batch)[1][0]['image'])
            with patch.object(self.client,'download',side_effect=blobs) as download:
                images=nodes.Fetch().execute(self.store.handle(batch),1,30)['result'][0];self.assertEqual(download.call_count,2)
            with patch.object(self.client,'download',side_effect=AssertionError('cached layers must not download')):
                restored=nodes.Fetch().execute(self.store.handle(batch),1,30)['result'][0]
            self.assertEqual(len(images),2);self.assertEqual(len(restored),2)
            self.assertEqual(images[0].shape[-1],4);self.assertEqual(float(images[0][...,3].sum()),0)
            self.assertTrue(all(torch.equal(a,b) for a,b in zip(images,restored)))

    def test_banana3_and_jimeng_8k_have_distinct_contracts(self):
        from canvaspro.protocol import reference_limit,ratios
        self.assertEqual(reference_limit('T香蕉3'),14);self.assertEqual(len(ratios('T香蕉3')),14)
        path,body,_=build_request('T香蕉3','layers',size='1:8',image_size='4K',files=[b'image']*14)
        self.assertEqual(path,'/kr/gemini/v1/images/generations');self.assertEqual(len(body['contents'][0]['parts']),15)
        with self.assertRaises(ValueError):build_request('T香蕉3','invalid',image_size='8K')
        with self.assertRaises(ValueError):build_request('T香蕉3','invalid',files=[b'image']*15)
        path,body,_=build_request('即梦-23-gemini-nano-banana-3','wide',size='21:9',image_size='8K')
        self.assertEqual(body['resolution'],'8K');self.assertEqual(path,'/aistars/v1/images/generations')
        with self.assertRaises(ValueError):build_request('即梦-23-gemini-nano-banana-2.1','invalid',size='1:1',image_size='8K')

    def test_aistars_rejects_mismatched_ids_and_unsafe_artifacts(self):
        from canvaspro.client import ClientError
        for body in [{'id':'wrong','status':'completed','artifacts':[]},
            {'id':'123','status':'completed','artifacts':[{'content_url':'https://evil.example/image'}]},
            {'id':'123','status':'completed','artifacts':[{'content_url':'/v1/tasks/123/artifacts/../content'}]}]:
            with self.assertRaises(ClientError):Client.normalize_aistars(body,'123')
        self.assertEqual(Client.normalize_aistars({'id':'123','status':'in_progress'},'123')['status'],'processing')

    def test_url_edit_is_multipart_and_hc_is_json(self):
        submit_batch(self.store, self.client, "kr", "gpt-image-2", ["edit"], urls=["https://example.com/a.png"])
        self.assertEqual(self.service.posts[0][1]["image_url"], "https://example.com/a.png")
        submit_batch(self.store, self.client, "hc", "s-gpt-image-2", ["edit"], urls=["https://example.com/a.png"])
        self.assertEqual(self.service.posts[1][0], "/hc/v1/images/edits")
        self.assertEqual(self.service.posts[1][1]["image"], "https://example.com/a.png")

    def test_nodes_real_images_order_partial_success_and_import(self):
        old_env = dict(os.environ)
        old_interrupt, old_progress = nodes.interrupt, nodes.progress
        try:
            os.environ.update(CANVASPRO_DATA_DIR=str(self.root), CANVASPRO_API_KEY="fake-secret", CANVASPRO_BASE_URL=self.client.base, CANVASPRO_ALLOW_LOCAL_TEST="1")
            nodes.interrupt = lambda: None
            nodes.progress = lambda: lambda n, t: None
            submitted = nodes.Submit().execute("node", "s-gpt-image-2", "a\nfail\nb\nc", "", "", "", "paired", 2, 1, torch.zeros((4, 8, 8, 3)))
            handle = submitted["result"][0]
            waited = nodes.Wait().execute(handle, 5, .2, 2, 1)["result"][0]
            fetched = nodes.Fetch().execute(waited, 2, 1)["result"]
            self.assertEqual(len(fetched[0]), 3)
            indices = json.loads(fetched[1])["output_indices"]
            self.assertEqual(indices, [0, 2, 3])
            self.assertTrue(all(t.ndim == 4 and t.shape[0] == 1 for t in fetched[0]))
            self.assertEqual(len({tuple(t.shape) for t in fetched[0]}), 3)
            self.assertLessEqual(self.service.download_peak, 2)
            restored = nodes.Restore().execute("node")[0]
            self.assertEqual(json.loads(restored)["batch_id"], json.loads(handle)["batch_id"])
            ids = "\n".join(t["task_id"] for t in self.store.read(json.loads(handle)["batch_id"])[1])
            imported = nodes.ImportTasks().execute("s-gpt-image-2", ids)[0]
            self.assertEqual(len(json.loads(imported)["tasks"]), 4)
            self.assertEqual(len(self.service.posts), 4)
            self.assertTrue(all(auth == "Bearer fake-secret" for path, auth in self.service.auth))
        finally:
            os.environ.clear()
            os.environ.update(old_env)
            nodes.interrupt, nodes.progress = old_interrupt, old_progress

    def test_parameter_limits(self):
        bad = [dict(model="s-gpt-image-2", prompt="p", size="1:1"),
               dict(model="s-gpt-image-2", prompt="p", size="2880x2880"),
               dict(model="T香蕉2", prompt="p", quality="high"),
               dict(model="gpt-image-2", prompt="p", files=[b"a"]*17),
               dict(model="gpt-image-2", prompt="😀"*2001),
               dict(model="gpt-image-2", prompt="p", urls=["http://localhost/a"])]
        for args in bad:
            with self.assertRaises(ValueError):
                build_request(**args)

    def test_multiport_preserves_dimensions_and_model_parameter_mapping(self):
        old_env = dict(os.environ)
        old_interrupt, old_progress = nodes.interrupt, nodes.progress
        try:
            os.environ.update(CANVASPRO_DATA_DIR=str(self.root), CANVASPRO_API_KEY="fake-secret", CANVASPRO_BASE_URL=self.client.base, CANVASPRO_ALLOW_LOCAL_TEST="1")
            nodes.interrupt = lambda: None
            nodes.progress = lambda: lambda n,t: None
            submit = nodes.ModelSubmit()
            images = {"image_1": torch.zeros((1,7,11,3)), "image_2": torch.zeros((1,13,5,3))}
            for i,model in enumerate(["gpt-image-2","T香蕉2","s-gpt-image-2.5-flare"]):
                submit.execute(str(i),model,"edit","shared",2,1,quality="high",image_size="2K",aspect_ratio="16:9",**images)
            self.assertEqual([Image.open(io.BytesIO(b)).size for b in self.service.posts[0][1]["uploads"]],[(11,7),(5,13)])
            self.assertNotIn("image_size",self.service.posts[0][1])
            banana=self.service.posts[1][1]
            self.assertEqual(banana["generationConfig"]["imageConfig"],{"aspectRatio":"16:9","imageSize":"2K"})
            self.assertNotIn("quality",banana)
            self.assertNotIn("image_size",self.service.posts[2][1])
            with self.assertRaises(ValueError):
                submit.execute("overflow","T香蕉2","edit","shared",2,1,reference_count=15)
            with self.assertRaises(ValueError):
                submit.execute("hidden","gpt-image-2","edit","shared",2,1,image_3=images["image_1"])
            self.assertEqual(len(self.service.posts),3)
        finally:
            os.environ.clear(); os.environ.update(old_env)
            nodes.interrupt,nodes.progress=old_interrupt,old_progress

    def test_simultaneous_same_job_has_one_submit(self):
        results = []
        def call():
            results.append(self.submit(["a", "b"], concurrency=2))
        threads = [threading.Thread(target=call) for _ in range(4)]
        for t in threads: t.start()
        for t in threads: t.join()
        self.assertEqual(len(set(results)), 1)
        self.assertEqual(len(self.service.posts), 2)

    def test_download_auth_removed_on_cross_origin_redirect(self):
        class Response:
            def __init__(self, status, headers):
                self.status_code, self.headers = status, headers
            def __enter__(self): return self
            def __exit__(self, *args): self.close()
            def close(self): pass
            def iter_content(self, size): return iter([b"image"])
        responses = [Response(302, {"Location": "https://cdn.example.com/image.png"}), Response(200, {})]
        calls = []
        def get(url, **kwargs):
            calls.append((url, kwargs["headers"]))
            return responses.pop(0)
        with patch("canvaspro.client.requests.get", get):
            self.assertEqual(self.client.download("/protected/image"), b"image")
        self.assertEqual(calls[0][1], {"Authorization": "Bearer fake-secret"})
        self.assertEqual(calls[1][1], {})

    def test_download_failure_preserves_other_images(self):
        old_env = dict(os.environ)
        old_interrupt, old_progress = nodes.interrupt, nodes.progress
        try:
            os.environ.update(CANVASPRO_DATA_DIR=str(self.root), CANVASPRO_API_KEY="fake-secret", CANVASPRO_BASE_URL=self.client.base, CANVASPRO_ALLOW_LOCAL_TEST="1")
            nodes.interrupt = lambda: None
            nodes.progress = lambda: lambda n, t: None
            batch = self.submit(["a", "b"])
            query_batch(self.store, self.client, batch, 5, .2, 2)
            self.store.update(batch, 0, urls=["http://untrusted.example.com/a"])
            images, info = nodes.Fetch().execute(self.store.handle(batch), 2, 1)["result"]
            self.assertEqual(len(images), 1)
            self.assertEqual(json.loads(info)["output_indices"], [1])
            self.assertEqual(len(self.service.posts), 2)
        finally:
            os.environ.clear()
            os.environ.update(old_env)
            nodes.interrupt, nodes.progress = old_interrupt, old_progress


class HostUploadDiagnostics(unittest.TestCase):
    def response(self,status=200,body=None):
        from unittest.mock import MagicMock
        r=MagicMock();r.status_code=status;r.__enter__.return_value=r
        r.json.return_value=body if body is not None else {'success':True,'data':{'expiration':'10800','url':'https://i.ibb.co/mock.png'}}
        return r
    def test_tls_retry_is_bounded_and_never_exposes_key_or_disables_verification(self):
        import requests
        from canvaspro.image_host import upload
        receipt={}
        with patch('canvaspro.image_host.requests.post',side_effect=[requests.exceptions.SSLError('host-secret'),requests.exceptions.SSLError('host-secret'),self.response()]) as post,patch('canvaspro.image_host.time.sleep'):
            self.assertEqual(upload(b'image','host-secret',receipt=receipt),'https://i.ibb.co/mock.png')
        self.assertEqual(post.call_count,3);self.assertEqual(receipt['attempts'],3);self.assertEqual(receipt['status'],'succeeded')
        self.assertNotIn('host-secret',json.dumps(receipt));self.assertEqual(len(receipt['history']),3)
        for call in post.call_args_list:
            self.assertNotIn('verify',call.kwargs);self.assertEqual(call.kwargs['data']['expiration'],'10800')
    def test_transient_http_retries_preserve_each_status(self):
        from canvaspro.image_host import upload
        receipt={}
        with patch('canvaspro.image_host.requests.post',side_effect=[self.response(503),self.response(429),self.response()]),patch('canvaspro.image_host.time.sleep'):
            upload(b'image','host-secret',receipt)
        self.assertEqual([h['http_status'] for h in receipt['history']],[503,429,200]);self.assertEqual(receipt['http_status'],200)
    def test_permission_errors_are_not_retried(self):
        from canvaspro.image_host import upload,UploadError
        for status in (400,401,403):
            receipt={}
            with patch('canvaspro.image_host.requests.post',return_value=self.response(status,{'error':'host-secret'})) as post:
                with self.assertRaises(UploadError):upload(b'image','host-secret',receipt)
            self.assertEqual(post.call_count,1);self.assertEqual(receipt['error_code'],'imgbb_http_'+str(status));self.assertNotIn('host-secret',json.dumps(receipt))
    def test_non_json_response_retries_then_reports_parse_problem(self):
        from canvaspro.image_host import upload,UploadError
        receipt={};r=self.response();r.json.side_effect=ValueError('host-secret HTML')
        with patch('canvaspro.image_host.requests.post',return_value=r) as post,patch('canvaspro.image_host.time.sleep'):
            with self.assertRaises(UploadError):upload(b'image','host-secret',receipt)
        self.assertEqual(post.call_count,3);self.assertEqual(receipt['error_code'],'imgbb_response_not_json');self.assertEqual(receipt['http_status'],200)
    def test_unconfirmed_expiration_and_invalid_url_do_not_retry(self):
        from canvaspro.image_host import upload,UploadError
        for data,code in [({'expiration':'0','url':'https://i.ibb.co/x.png'},'imgbb_expiration_not_confirmed'),({'expiration':'10800','url':'https://evil.example.com/x.png'},'imgbb_invalid_image_url')]:
            receipt={}
            with patch('canvaspro.image_host.requests.post',return_value=self.response(body={'success':True,'data':data})) as post:
                with self.assertRaises(UploadError):upload(b'image','host-secret',receipt)
            self.assertEqual(post.call_count,1);self.assertEqual(receipt['error_code'],code)
    def test_cancelled_upload_never_sends_request(self):
        from canvaspro.image_host import upload,UploadError
        cancel=threading.Event();cancel.set();receipt={}
        with patch('canvaspro.image_host.requests.post') as post:
            with self.assertRaises(UploadError):upload(b'image','host-secret',receipt,cancel)
        post.assert_not_called();self.assertEqual(receipt['attempts'],0);self.assertEqual(receipt['error_code'],'reference_upload_cancelled')
    def test_api_rejection_is_distinct_from_transport_failure(self):
        from canvaspro.image_host import upload,UploadError
        receipt={}
        with patch('canvaspro.image_host.requests.post',return_value=self.response(body={'success':False,'error':{'message':'host-secret'}})) as post:
            with self.assertRaises(UploadError):upload(b'image','host-secret',receipt)
        self.assertEqual(post.call_count,1);self.assertEqual(receipt['error_code'],'imgbb_api_rejected');self.assertNotIn('host-secret',json.dumps(receipt))


class CacheBudget(unittest.TestCase):
    def setUp(self):
        self.tmp=tempfile.TemporaryDirectory();self.root=Path(self.tmp.name)
        self.store=Store(self.root)
    def tearDown(self):self.tmp.cleanup()
    def cached(self,name,size=1024**2,output=True,model='gpt-image-2'):
        batch,_=self.store.create(name,name,'https://api.canvasproai.com',model,1)
        self.store.update(batch,0,status='succeeded',task_id='task_'+name,urls=['https://images.example.com/'+name+'.png'],image=b'x'*size)
        if output:self.store.mark_output([(batch,0)])
        return batch

    def test_quota_evicts_oldest_output_and_shrinks_physical_database(self):
        ids=[self.cached(str(i)) for i in range(3)]
        with self.store.connect() as db:
            for i,b in enumerate(ids):db.execute('UPDATE cache_entries SET output_at=? WHERE batch=?',(time.time()-100+i,b))
        before=self.store.path.stat().st_size;self.store.set_cache_policy(1,0)
        info=self.store.maintain_cache();self.assertEqual(info['removed_images'],2);self.assertEqual(info['cache_bytes'],1024**2)
        self.assertLess(self.store.path.stat().st_size,before)
        for i,b in enumerate(ids):
            task=self.store.read(b)[1][0];self.assertEqual(task['task_id'],'task_'+str(i));self.assertTrue(task['urls'])
            self.assertEqual(task['image'] is not None,i==2)

    def test_expiry_uses_last_output_and_can_be_disabled(self):
        old=self.cached('old');recent=self.cached('recent')
        with self.store.connect() as db:db.execute('UPDATE cache_entries SET output_at=? WHERE batch=?',(time.time()-8*86400,old))
        self.store.set_cache_policy(1024,0);self.assertEqual(self.store.maintain_cache()['removed_images'],0)
        self.store.set_cache_policy(1024,7);self.assertEqual(self.store.maintain_cache()['removed_images'],1)
        self.assertIsNotNone(self.store.read(recent)[1][0]['image'])

    def test_unretrieved_and_other_pending_queues_are_protected_even_when_over_limit(self):
        unread=self.cached('unread',output=False);queued=self.cached('queued')
        self.store.add_queue('still-pending',queued)
        old=self.cached('clearable');self.store.set_cache_policy(1,0)
        info=self.store.maintain_cache(clear_all=True)
        self.assertEqual(info['removed_images'],1);self.assertTrue(info['over_limit']);self.assertEqual(info['protected_bytes'],2*1024**2)
        for b in (unread,queued):self.assertIsNotNone(self.store.read(b)[1][0]['image'])
        self.assertIsNone(self.store.read(old)[1][0]['image'])

    def test_current_output_is_deferred_instead_of_deleted_before_return(self):
        old=self.cached('old');current=self.cached('current',size=2*1024**2,output=False)
        self.store.set_cache_policy(1,0);info=self.store.mark_output([(current,0)])
        self.assertIsNone(self.store.read(old)[1][0]['image']);self.assertIsNotNone(self.store.read(current)[1][0]['image'])
        self.assertTrue(info['over_limit']);self.assertEqual(info['current_output_protected_bytes'],2*1024**2)
        self.assertEqual(self.store.maintain_cache()['removed_images'],1)

    def test_manager_inspect_is_read_only_and_clear_keeps_output_files_and_settings(self):
        batch=self.cached('managed');self.store.set_cache_policy(512,14)
        saved=self.root/'saved-output.png';saved.write_bytes(b'keep saved result')
        with patch.object(nodes,'Store',return_value=self.store):
            before=self.store.path.stat().st_size
            inspected=json.loads(nodes.CacheManager().execute(nodes.CacheManager.ACTIONS[0],1,1)['result'][0])
            self.assertEqual(inspected['cached_images'],1);self.assertEqual(self.store.path.stat().st_size,before)
            info=json.loads(nodes.CacheManager().execute(nodes.CacheManager.ACTIONS[2],1,1)['result'][0]);self.assertEqual(info['removed_images'],1)
        self.assertEqual(self.store.cache_policy(),{'limit_mb':512,'max_age_days':14})
        self.assertEqual(saved.read_bytes(),b'keep saved result');self.assertEqual(self.store.read(batch)[1][0]['status'],'succeeded')

    def test_manager_settings_persist_and_invalid_settings_do_not_change_policy(self):
        with patch.object(nodes,'Store',return_value=self.store):nodes.CacheManager().execute(nodes.CacheManager.ACTIONS[1],256,0)
        self.assertEqual(Store(self.root).cache_policy(),{'limit_mb':256,'max_age_days':0})
        for limit,days in ((0,7),(True,7),(1024,-1),(65537,1)):
            with self.assertRaises(ValueError):self.store.set_cache_policy(limit,days)
        self.assertEqual(self.store.cache_policy(),{'limit_mb':256,'max_age_days':0})

    def test_legacy_unmarked_blobs_stay_protected_and_queue_outputs_can_be_cleared(self):
        legacy=self.cached('legacy',output=False);known=self.cached('known')
        self.store.add_queue('q',known);self.store.record_queue_run('q',[(known,0)],[])
        with self.store.connect() as db:db.execute('DROP TABLE cache_entries')
        migrated=Store(self.root);info=migrated.maintain_cache(clear_all=True)
        self.assertEqual(info['removed_images'],1);self.assertIsNotNone(migrated.read(legacy)[1][0]['image'])
        self.assertEqual(migrated.queue_work('q'),{});self.assertEqual(migrated.queue_summary('q')['already_output'],1)

    def test_legacy_database_compaction_migrates_to_incremental_reclamation(self):
        import sqlite3
        self.cached('legacy-size',size=2*1024**2)
        db=sqlite3.connect(self.store.path,isolation_level=None);db.execute('PRAGMA auto_vacuum=NONE');db.execute('VACUUM');db.close()
        before=self.store.path.stat().st_size;info=self.store.maintain_cache(clear_all=True)
        self.assertEqual(info['compaction'],'completed');self.assertLess(self.store.path.stat().st_size,before)
        with self.store.connect() as db:self.assertEqual(db.execute('PRAGMA auto_vacuum').fetchone()[0],2)

    def test_automatic_maintenance_failure_does_not_fail_output(self):
        import sqlite3
        batch=self.cached('deferred',output=False)
        with patch.object(self.store,'maintain_cache',side_effect=sqlite3.OperationalError('database busy')):
            info=self.store.mark_output([(batch,0)])
        self.assertEqual(info,{'maintenance':'deferred_storage_error'});self.assertIsNotNone(self.store.read(batch)[1][0]['image'])

    def test_cleared_sync_blob_without_url_reports_saved_output_needed(self):
        batch=self.cached('sync-only',model='gpt-image-2.6-flare-W');self.store.update(batch,0,task_id=None,urls=[])
        self.store.maintain_cache(clear_all=True)
        client=Client('https://api.canvasproai.com','fake-secret')
        with patch.object(nodes,'runtime',return_value=(self.store,client)),patch.object(nodes,'interrupt'),patch.object(nodes,'progress',return_value=lambda n,t:None),patch.object(nodes,'image_output',side_effect=lambda images:images),patch('canvaspro.client.requests.post',side_effect=AssertionError('never generate')):
            result=nodes.Fetch().execute(self.store.handle(batch),1,30)['result']
        self.assertIn('cache_unavailable_no_resource_url_use_saved_output',result[1]);self.assertEqual(result[0],[])


if __name__ == "__main__":
    unittest.main()
