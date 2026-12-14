"""Official Codex CLI + a localhost scripted Responses server, never a live account."""

from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from types import SimpleNamespace
import json
import os
import threading
import time
import uuid

import pytest

from codex_app_events import FILE, item_event
from codex_app_server import AppServer, child_environment, find_cli, RpcError
from codex_collab import Collaboration
from engine import Problem
from inkharbor import open_local_server
from offline_lab import Lab
from store import Store
from test_turn_recovery import wait_for

MODEL = 'gpt-5.4-mini'
MARKER = 'Set-Content -LiteralPath ./approved.txt -Value QA_ONLY -Encoding ascii'
QUESTION_RELEASE = '选择验收颜色？'


class Responses(BaseHTTPRequestHandler):
    def log_message(self, *_):
        pass

    def do_GET(self):
        self.send_error(404)

    def do_POST(self):
        if self.path.rstrip('/') != '/v1/responses':
            self.send_error(404)
            return
        body = json.loads(self.rfile.read(int(self.headers['Content-Length'])))
        user = [c['text'] for m in body['input'] if m.get('role') == 'user'
                for c in m.get('content', []) if isinstance(c, dict) and c.get('type') == 'input_text']
        tail = user[-1] if user else ''
        answered = [x for x in body['input'] if x.get('type') == 'function_call_output']
        has_answer = bool(body['input'] and body['input'][-1].get('type') == 'function_call_output')
        fixture = self.server
        fixture.calls.append({'user': user, 'answer': answered})
        self.send_response(200)
        self.send_header('Content-Type', 'text/event-stream')
        self.send_header('Connection', 'close')
        self.end_headers()
        rid = 'resp_' + uuid.uuid4().hex
        seq = 0
        out = []

        def event(name, **data):
            nonlocal seq
            key = 'response.' + name
            payload = {'type': key, 'sequence_number':seq, **data}
            self.wfile.write(('event: ' + key + '\ndata: ' + json.dumps(payload) + '\n\n').encode())
            self.wfile.flush()
            seq += 1

        def message(text, *, phase='final_answer', gate=None):
            iid = 'msg_' + uuid.uuid4().hex
            obj = {'type':'message','id':iid,'role':'assistant','phase':phase,'status':'in_progress','content':[]}
            n = len(out)
            event('output_item.added', output_index=n, item=obj)
            ct = {'type':'output_text', 'text':'', 'annotations':[]}
            event('content_part.added', output_index=n, item_id=iid, content_index=0, part=ct)
            split = max(1, len(text)//2) if gate else len(text)
            event('output_text.delta', output_index=n, item_id=iid, content_index=0, delta=text[:split])
            if gate:
                fixture.partial.set()
                gate.wait(25)
                event('output_text.delta', output_index=n, item_id=iid, content_index=0, delta=text[split:])
            event('output_text.done', output_index=n, item_id=iid, content_index=0, text=text)
            ct['text'] = text
            event('content_part.done', output_index=n, item_id=iid, content_index=0, part=ct)
            obj.update(status='completed', content=[ct])
            event('output_item.done', output_index=n, item=obj)
            out.append(obj)

        def fn(name, value, namespace=None):
            iid = uuid.uuid4().hex
            item = {'type':'function_call', 'id':'fc_'+iid, 'call_id':'call_'+iid, 'name':name,
                    'status':'completed', 'arguments':json.dumps(value, ensure_ascii=False)}
            if namespace:
                item['namespace'] = namespace
            n = len(out)
            event('output_item.added', output_index=n, item={**item,'status':'in_progress','arguments':''})
            event('function_call_arguments.delta', item_id=item['id'], output_index=n, delta=item['arguments'])
            event('function_call_arguments.done', item_id=item['id'], output_index=n, arguments=item['arguments'])
            event('output_item.done', output_index=n, item=item)
            out.append(item)

        try:
            response = {'id':rid, 'object':'response', 'status':'in_progress', 'model':MODEL, 'output':[]}
            event('created', response=response)
            if tail == '开始合成任务' and not has_answer:
                message('已核对导出格式，正在检查配置。', phase='commentary', gate=fixture.gate)
                fn('exec_command', {'cmd': MARKER, 'login':False, 'sandbox_permissions':'require_escalated', 'justification':'写入隔离测试标记？'})
            elif tail in ('APPROVE_QA', 'DECLINE_QA') and not has_answer:
                fn('exec_command', {'cmd': MARKER, 'login':False})
            elif tail == 'ASK_QA' and not has_answer:
                fn('request_user_input', {'questions':[{'id':'route', 'header':'颜色', 'question':QUESTION_RELEASE,
                    'isOther':True, 'isSecret':False,
                    'options':[{'label':'蓝色','description':'使用清晰的浅蓝配色'},{'label':'绿色','description':'使用明亮的深绿配色'}]}]}, 'message_user')
            elif tail == 'STREAM_QA':
                message('这是逐步显示的测试答复。', gate=fixture.gate)
            elif tail == 'WAIT_QA':
                message('可中断的测试输出。', gate=fixture.gate)
            else:
                message({'ASK_QA':'INPUT_OK', 'APPROVE_QA':'APPROVED_OK', 'DECLINE_QA':'DECLINED_OK',
                         '开始合成任务':'CX_FINISHED_QA', '请核对第二项':'CORRECTION_OK',
                         '补充检查端口':'STEER_OK'}.get(tail, 'APP_SERVER_OK'))
            response.update(status='completed', output=out, usage={'input_tokens':24,'output_tokens':11,
                'total_tokens':35,'input_tokens_details':{'cached_tokens':4}})
            event('completed', response=response)
        except (BrokenPipeError, ConnectionError):
            pass


@contextmanager
def codex_fixture(tmp_path, monkeypatch):
    try:
        cli = find_cli()
    except Problem as exc:
        pytest.skip(str(exc))
    home = tmp_path / 'fake-codex'
    home.mkdir()
    project = tmp_path / 'codex-project'
    project.mkdir()
    server = open_local_server(ThreadingHTTPServer, Responses)
    server.calls = []
    server.gate, server.partial = threading.Event(), threading.Event()
    bg = threading.Thread(target=server.serve_forever, daemon=True)
    bg.start()
    def q(x):
        return json.dumps(str(x))
    (home/'config.toml').write_text(f'''model = {q(MODEL)}
model_provider = "fixture"
check_for_update_on_startup = false
sandbox_mode = "read-only"
approval_policy = "on-request"
[analytics]
enabled = false
[model_providers.fixture]
name = "Local Responses fixture"
base_url = "http://127.0.0.1:{server.server_port}/v1"
wire_api = "responses"
requires_openai_auth = false
request_max_retries = 0
stream_max_retries = 0
[projects.{q(project)}]
trust_level = "trusted"
''', 'utf8')
    monkeypatch.setenv('CCFRONTSTAGE_QA_CODEX_HOME', str(home))
    monkeypatch.setenv('CODEX_HOME', str(home))
    monkeypatch.setenv('PATH', str(cli.path.parent) + os.pathsep + os.environ['PATH'])
    monkeypatch.setenv('USERPROFILE', str(tmp_path))
    monkeypatch.setenv('HOME', str(tmp_path))
    monkeypatch.setenv('APPDATA', str(tmp_path / 'test-roaming'))
    monkeypatch.setenv('LOCALAPPDATA', str(tmp_path / 'test-local'))
    for k in ('HTTP_PROXY', 'HTTPS_PROXY', 'ALL_PROXY'):
        monkeypatch.setenv(k,'http://127.0.0.1:1')
    scratch = tmp_path / 'tmp-process'
    scratch.mkdir()
    for k in ('TEMP', 'TMP'):
        monkeypatch.setenv(k, str(scratch))
    monkeypatch.setenv('NO_PROXY','127.0.0.1,localhost')
    monkeypatch.delenv('OPENAI_API_KEY', raising=False)
    try:
        yield SimpleNamespace(home=home, project=project, server=server)
    finally:
        server.gate.set()
        server.shutdown()
        server.server_close()
        bg.join(3)


def init(lab, title='官方协议验收'):
    cid = lab.api('chats','POST',{})['id']
    lab.api(f'chats/{cid}','PATCH',{'title':title})
    base = f'chats/{cid}/codex/'
    lab.api(base+'enable','POST',{'enabled':True})
    return cid, base


def state(lab, base):
    return lab.api(base+'state')


def op(lab, base, verb, **body):
    return lab.api(base+verb,'POST',body)


def new_thread(lab, base, fx, **settings):
    rid = op(lab,base,'create',title='工作台验收任务',project=str(fx.project),**settings)['id']
    rec = wait_for(lambda: next((r for r in state(lab,base)['receipts'] if r['id']==rid and r['state'] in ('done','failed','unknown')),None),22)
    assert rec['state']=='done', rec
    return rec['thread']


def rows(lab, base, tid):
    return op(lab,base,'read',thread=tid)


def finished(lab, base, tid, marker):
    wait_for(lambda: any(r['text']==marker for r in rows(lab,base,tid)['events']),25)
    wait_for(lambda: not state(lab,base)['links'][0]['turnId'], 12)


def test_codex_child_never_inherits_chat_identity(monkeypatch, tmp_path):
    monkeypatch.setenv('CODEX_INTERNAL_ORIGINATOR_OVERRIDE', 'parent-identity-only')
    monkeypatch.setenv('CODEX_APP_TOOLS_PIPE_PATH', 'not used')
    monkeypatch.setenv('CODEX_THREAD_ID', 'not used')
    monkeypatch.setenv('OPENAI_API_KEY', 'fixture-only')
    env = child_environment(tmp_path)
    assert set(k for k in env if k.upper().startswith('CODEX_')) == {'CODEX_HOME'}
    assert env['CODEX_HOME'] == str(tmp_path) and 'OPENAI_API_KEY' not in env


def test_projection_and_no_raw_reasoning():
    e = item_event({'type':'reasoning','id':'r','summary':['公开摘要'], 'content':['NOT FOR DISPLAY']}, 'turn')
    assert e['text']=='公开摘要' and 'NOT FOR DISPLAY' not in str(e)
    assert item_event({'type':'reasoning','id':'r','content':['NOT FOR DISPLAY']},'turn') is None
    assert '［含敏感字段' in item_event({'type':'commandExecution','id':'x','command':'API_KEY=dummy-secret','aggregatedOutput':'ok'},'turn')['text']


def test_official_api_turns_question_and_command_permissions(tmp_path, monkeypatch):
    with codex_fixture(tmp_path,monkeypatch) as fx:
        lab = Lab(tmp_path, os.getenv('INKHARBOR_TEST_EXE'))
        try:
            cid, base = init(lab)
            tid = new_thread(lab, base, fx, effort='low', approval='untrusted')
            op(lab,base,'watch',thread=tid,policy='manual')
            assert state(lab,base)['cli']['running']
            assert state(lab,base)['links'][0]['effort']=='low'
            assert op(lab,base,'send',thread=tid,message='STREAM_QA')['dispatch']=='start'
            assert fx.server.partial.wait(12)
            wait_for(lambda: any(v['text'] for v in rows(lab,base,tid)['live']), 12)
            assert op(lab,base,'send',thread=tid,message='补充检查端口')['dispatch']=='steer'
            fx.server.gate.set()
            finished(lab,base,tid,'STEER_OK')
            assert 'STREAM_QA' in fx.server.calls[-1]['user']
            assert op(lab,base,'read',thread=tid,since=rows(lab,base,tid)['cursor'])['events']==[]
            fx.server.gate.clear(); fx.server.partial.clear()
            op(lab,base,'send',thread=tid,message='WAIT_QA')
            assert fx.server.partial.wait(12)
            assert op(lab,base,'interrupt',thread=tid)['interrupted']
            wait_for(lambda:any(r['kind']=='turn_interrupted' for r in rows(lab,base,tid)['events']),12)
            fx.server.gate.set()
            for decision, prompt, answer in [('decline','DECLINE_QA','DECLINED_OK'),('accept','APPROVE_QA','APPROVED_OK')]:
                op(lab,base,'send',thread=tid,message=prompt)
                q = wait_for(lambda: next((x for x in state(lab,base)['requests'] if x['kind']=='approval'),None),12)
                assert q['command'] and not (fx.project/'approved.txt').exists()
                assert any(e['kind']=='needs_attention' for e in rows(lab,base,tid)['events'])
                native = decision if decision in q['decisions'] else 'cancel'
                assert native in q['decisions'], q
                op(lab,base,'respond',thread=tid,id=q['id'],decision=native)
                if native=='cancel':
                    wait_for(lambda: not state(lab,base)['links'][0]['turnId'], 12)
                else:
                    finished(lab,base,tid,answer)
                assert (fx.project/'approved.txt').exists()==(decision=='accept')
            op(lab,base,'settings',thread=tid,mode='plan',effort='low')
            op(lab,base,'send',thread=tid,message='ASK_QA')
            q = wait_for(lambda: next((x for x in state(lab,base)['requests'] if x['kind']=='question'),None),12)
            assert q['questions'][0]['id']=='route'
            op(lab,base,'respond',thread=tid,id=q['id'],decision='allow',answers={'route':'青绿色，自定义'})
            finished(lab,base,tid,'INPUT_OK')
            assert '青绿色，自定义' in str(fx.server.calls[-1]['answer'])
            assert state(lab,base)['links'][0]['usage']['total']['totalTokens'] > 0
            assert not (lab.data/'codex-collaboration'/'CC Frontstage Relay').exists()
        finally:
            lab.close()


def test_crash_restore_takeover_and_single_writer(tmp_path, monkeypatch):
    with codex_fixture(tmp_path,monkeypatch) as fx:
        completion = []
        d = SimpleNamespace(store=Store(tmp_path/'workbench.db'),root=tmp_path,workspace=fx.project,index_changed=lambda:None,
                            on_task_finished=lambda:completion.append(True))
        cx = Collaboration(d,home=fx.home)
        cid = d.store.create(); cx.db.enable(cid, True)
        other = AppServer(fx.home, fx.project, lambda *_:None, lambda *_:None)
        opened = []
        monkeypatch.setattr('codex_workspace.open_desktop', lambda tid: opened.append(tid))
        try:
            create = {'title':'待迁移会话','project':str(fx.project),'effort':'low','requestId':'test-create'}
            r = cx.tool(cid,'codex_create',create)
            assert r['state']=='confirm'
            cx.action_cycle()
            assert not cx.db.links(cid)
            cx.approve(cid, {'id':r['id'],'decision':'approve'})
            cx.action_cycle()
            done = cx.tool(cid,'codex_create',create)
            tid = done['thread'];assert done['id']==r['id'] and done['state']=='done', done
            assert not cx.work.app.problem
            run = cx.work.send(tid,'首次合成消息')
            wait_for(lambda:cx.db.thread(tid)['state']=='completed' and completion,20)
            gen = cx.work.app.generation
            cx.work.message(gen, {'method':'turn/completed','params':{'threadId':tid,'turn':{'id':run['turn'],'status':'completed'}}})
            assert completion == [True]
            assert cx.work.app.call(gen,'thread/read',{'threadId':tid})['thread']['originator']=='cc_frontstage'
            before = len(fx.server.calls)
            cx.work.app.process.kill()
            wait_for(lambda:not cx.work.loaded(tid),8)
            cx.work.restore()
            assert cx.work.loaded(tid) and cx.work.app.generation > gen
            assert len(fx.server.calls)==before and cx.db.thread(tid)['state']=='completed'
            g = other.ensure()
            with pytest.raises(RpcError,match='只读') as err:
                other.call(g,'thread/resume',{'threadId':tid})
            assert err.value.writer
            cx.work.handoff(tid)
            cx.work.advance_handoff(tid)
            assert opened==[tid] and cx.db.thread(tid)['owner']=='desktop'
            assert cx.work.app.online() and tid in cx.work.closed
            other.call(g,'thread/resume',{'threadId':tid})
            with pytest.raises(RpcError,match='只读'):
                cx.ui(cid,'takeover',{'thread':tid})
            assert cx.db.thread(tid)['owner']=='desktop'
            with pytest.raises(Problem,match='只读'):
                cx.work.send(tid,'不应送达')
            other.call(g,'turn/start',{'threadId':tid,'input':[{'type':'text','text':'模拟桌面续写','text_elements':[]}]})
            wait_for(lambda:len(fx.server.calls)>before,15)
            other.close()
            cx.ui(cid,'takeover',{'thread':tid})
            page = cx.db.read(cid,tid,full=True)
            assert [e['text'] for e in page['events'] if e['kind']=='user_message']==['首次合成消息','模拟桌面续写']
            assert cx.db.thread(tid)['owner']=='workbench'
            assert cx.work.loaded(tid)
            assert completion == [True]  # Recovery and desktop history are not new completions.
        finally:
            other.close()
            cx.shutdown()
            d.store.db.close()
