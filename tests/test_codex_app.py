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

from codex_app_events import COMMAND, FILE, item_event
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
            waiting = cx.ui(cid,'takeover',{'thread':tid})
            assert waiting['links'][0]['takeover'] == 'releasing' and waiting['offerReleaseSettings']
            assert cx.db.thread(tid)['owner']=='desktop'
            with pytest.raises(Problem,match='只读'):
                cx.work.send(tid,'不应送达')
            other.call(g,'turn/start',{'threadId':tid,'input':[{'type':'text','text':'STREAM_QA','text_elements':[]}]})
            assert fx.server.partial.wait(10)
            def running():
                cx.refresh(cx.db.thread(tid))
                return cx.db.thread(tid)['state'] == 'running'
            wait_for(running,8)
            cx.work.advance_takeover(tid, cx.work.waiting[tid].next_try)
            assert not cx.work.loaded(tid) and cx.work.waiting[tid].state == 'active'
            fx.server.gate.set()
            wait_for(lambda:other.call(g,'thread/read',{'threadId':tid})['thread']['status']['type']=='idle',15)
            other.call(g,'thread/unsubscribe',{'threadId':tid})
            def acquired():
                cx.work.restore()
                return cx.work.loaded(tid)
            wait_for(acquired,8)
            page = cx.db.read(cid,tid,full=True)
            assert [e['text'] for e in page['events'] if e['kind']=='user_message']==['首次合成消息','STREAM_QA']
            assert cx.db.thread(tid)['owner']=='workbench'
            assert cx.work.loaded(tid)
            assert completion == [True]  # Recovery and desktop history are not new completions.
        finally:
            other.close()
            cx.shutdown()
            d.store.db.close()
@pytest.mark.parametrize('delay', [0, 5])
def test_desktop_config_unload_delay_without_cli_override(tmp_path, monkeypatch, delay):
    with codex_fixture(tmp_path, monkeypatch) as fx:
        # A second official process models the desktop's subscription, without
        # impersonating its client identity or touching the real desktop.
        from pathlib import Path
        from codex_app_server import Cli
        exe = Path(os.environ['CCF_CODEX'])
        cli = Cli((str(exe),), exe, 'bundled')
        config = fx.home / 'config.toml'
        config.write_bytes(f'thread_unload_delay_secs = {delay}\n'.encode() + config.read_bytes())
        notices = []
        desktop = AppServer(fx.home, fx.project, lambda _, msg: notices.append(msg), lambda _: None,
                            resolve=lambda: cli, unload_delay=None)
        other = AppServer(fx.home, fx.project, lambda *_: None, lambda _: None, resolve=lambda: cli)
        try:
            gen, viewer = desktop.ensure(), other.ensure()
            cfg = desktop.call(gen, 'config/read', {'includeLayers': False})['config']
            print('unload config', cfg.get('thread_unload_delay_secs'), exe.parent.name)
            assert cfg.get('thread_unload_delay_secs') == delay
            thread = desktop.call(gen, 'thread/start', {'cwd': str(fx.project)})['thread']['id']
            def rpc(server, generation, method, **params):
                return server.call(generation, method, {'threadId': thread, **params})
            turn = rpc(desktop, gen, 'turn/start', input=[{'type':'text','text':'STREAM_QA','text_elements':[]}])
            wait_for(lambda: fx.server.partial.is_set(), 15)
            g = rpc(other, viewer, 'thread/read', includeTurns=True)['thread']
            print('foreign active',g.get('status'),[t.get('status') for t in g.get('turns', [])])
            rpc(desktop, gen, 'thread/unsubscribe')
            time.sleep(.25 if delay == 0 else 5.2)
            with pytest.raises(RpcError) as exc:
                rpc(other, viewer, 'thread/resume', excludeTurns=True)
            assert exc.value.writer
            assert not any(m.get('method') == 'thread/closed' and m.get('params',{}).get('threadId') == thread for m in notices)
            # The check above proves an in-flight turn kept the lock. Subscribe
            # again, finish that turn, and measure an *idle* unsubscribe.
            rpc(desktop, gen, 'thread/resume', excludeTurns=True)
            fx.server.gate.set()
            wait_for(lambda:any(m.get('method')=='turn/completed' and m.get('params',{}).get('turn',{}).get('id') == turn['turn']['id'] for m in notices),20)
            for _ in range(3):
                notices.clear()
                rpc(desktop, gen, 'thread/unsubscribe')
                try:
                    rpc(desktop, gen, 'thread/resume', excludeTurns=True)
                except RpcError as exc:
                    assert delay == 0 and 'is closing' in str(exc)
                    print('zero caused a closing/resume race')
                    wait_for(lambda:any(m.get('method') == 'thread/closed' for m in notices), 5)
                    rpc(desktop, gen, 'thread/resume', excludeTurns=True)
            notices.clear()
            start = time.monotonic()
            rpc(desktop, gen, 'thread/unsubscribe')
            def acquire():
                try: return rpc(other, viewer, 'thread/resume', excludeTurns=True)
                except RpcError as err:
                    if not err.writer: raise
            result = wait_for(acquire, delay + 9)
            elapsed = time.monotonic() - start
            print('idle release secs', round(elapsed,3))
            assert max(0, delay-.4) <= elapsed <= delay+4 and result['thread']['id'] == thread
            if delay == 5:
                approval_thread = desktop.call(gen, 'thread/start', {'cwd':str(fx.project), 'approvalPolicy':'untrusted'})['thread']['id']
                desktop.call(gen, 'turn/start', {'threadId': approval_thread, 'input':[{'type':'text','text':'APPROVE_QA','text_elements':[]}]})
                approval = wait_for(lambda:next((m for m in notices if m.get('method') == COMMAND and 'id' in m),None),15)
                desktop.call(gen, 'thread/unsubscribe', {'threadId': approval_thread})
                time.sleep(5.25)
                with pytest.raises(RpcError) as err:
                    other.call(viewer,'thread/resume',{'threadId':approval_thread})
                assert err.value.writer and not (fx.project/'approved.txt').exists()
                assert not any(m.get('method') == 'thread/closed' and m.get('params',{}).get('threadId')==approval_thread for m in notices)
                desktop.call(gen,'thread/resume',{'threadId':approval_thread})
                desktop.reply(gen,approval['id'],result={'decision':'decline'})
                wait_for(lambda:any(m.get('method')=='turn/completed' and m.get('params',{}).get('threadId')==approval_thread for m in notices),15)
        finally:
            fx.server.gate.set()
            other.close()
            desktop.close()


@pytest.mark.parametrize('existing', [False, True])
def test_desktop_release_setting_backup_and_undo_preserve_bytes(tmp_path, existing):
    from codex_release import KEY, DELAY, ReleaseSettings

    store = Store(tmp_path/'private.db')
    home = tmp_path/'codex-fixture';home.mkdir()
    config = home/'config.toml'
    first = b'"thread_unload_delay_secs"  =  3_20 # preserve formatting\r\n' if existing else b''
    original = b'\xef\xbb\xbf' + first + b'# keep\r\n[example]\r\nthread_unload_delay_secs = 99 # not a top-level key\r\n'
    config.write_bytes(original)
    setting = ReleaseSettings(home, store)
    try:
        assert setting.offer() and not setting.offer()
        with pytest.raises(Problem,match='请确认'):
            setting.change('enable',False)
        assert config.read_bytes() == original and not list(home.glob('*.bak'))
        assert setting.change('enable',True) == {'enabled':True,'managed':True,'delay':DELAY,'recommended':DELAY}
        expected = (original.replace(b'3_20',str(DELAY).encode(),1) if existing else
                    original[:3] + f'{KEY} = {DELAY}\r\n'.encode() + original[3:])
        assert config.read_bytes() == expected
        assert [f.read_bytes() for f in home.glob('*.bak')] == [original]
        latest = b'# independently edited\r\n'
        config.write_bytes(expected + latest)
        assert not setting.change('undo',True)['managed']
        assert config.read_bytes() == original + latest
        assert len(list(home.glob('*.bak'))) == 2
        assert not setting.offer()
    finally:
        store.close()


def test_desktop_release_wait_skips_active_times_out_and_can_cancel(tmp_path, monkeypatch):
    from codex_workspace import RELEASE_TIMEOUT
    from uuid import uuid4
    d = SimpleNamespace(store=Store(tmp_path/'workbench.db'), root=tmp_path,
                        index_changed=lambda:None, on_task_finished=lambda:None)
    cx = Collaboration(d,home=tmp_path/'empty-codex')
    cid = d.store.create(); cx.db.enable(cid, True)
    tid = str(uuid4()); cx.db.link(cid,tid,'仅测试会话')
    monkeypatch.setattr(cx, 'refresh', lambda row:None)
    calls = []
    writer = RpcError({'message': 'thread already has an active writer'})
    def acquire(thread, **kwargs):
        calls.append(thread)
        raise writer
    monkeypatch.setattr(cx.work, 'acquire', acquire)
    try:
        for status in ('running','waiting'):
            cx.work.cancel_takeover(cid,tid)
            cx.db.update_thread(tid,state=status)
            assert cx.work.request_takeover(cid,tid)
            intent = cx.work.waiting[tid]
            cx.work.advance_takeover(tid,intent.next_try + 60)
            assert intent.state == 'active' and intent.deadline is None and not calls
        cx.db.update_thread(tid,state='completed')
        now = intent.next_try
        cx.work.advance_takeover(tid,now)
        assert calls == [tid] and intent.deadline == now + RELEASE_TIMEOUT and intent.state == 'releasing'
        cx.work.advance_takeover(tid,intent.deadline)
        assert cx.work.waiting[tid].state == 'timedout' and '等待超时' in cx.work.errors[tid]
        assert cx.panel(cid)['links'][0]['canForce']
        other = d.store.create(); cx.db.enable(other, True); cx.db.link(other,tid,'同一测试会话')
        assert cx.work.request_takeover(other,tid)
        intent = cx.work.waiting[tid]
        assert intent.chat == other
        cx.work.cancel_takeover(other,tid)
        before = calls.copy()
        cx.work.advance_takeover(tid,intent.next_try + 1)
        assert before == calls and tid not in cx.work.waiting
        assert cx.db.thread(tid)['owner'] == 'desktop'
    finally:
        cx.shutdown()
        d.store.close()


def test_desktop_force_targets_require_package_and_live_ancestry():
    from codex_desktop import DESKTOP_FAMILY, Process, desktop_targets

    rows = [
        Process(10, 1, 100, DESKTOP_FAMILY),
        Process(11, 10, 110), Process(12, 11, 120),
        Process(20, 1, 105, 'OpenAI.ChatGPT-Desktop_2p2nqsd0c76g0'),
        Process(21, 20, 115), Process(22, 10, 116, 'OpenAI.ChatGPT-Desktop_2p2nqsd0c76g0'),
        Process(30, 10, 95),  # former child of a now-recycled parent PID
        Process(31, 10, 100),  # unverified ancestry with equal timestamps
        Process(32, 10, 115, None),  # package identity could not be queried
        Process(40, 1, 112),  # independently launched Codex CLI
        Process(45, 10, 113), Process(46, 45, 119, DESKTOP_FAMILY),  # workbench tree
        Process(50, 10, 114, DESKTOP_FAMILY), Process(51, 50, 120),  # explicit own server exclusion
        Process(60, 1, 111, 'OpenAI.Codex_test_otherfamily'),
        Process(70, 1, 112, DESKTOP_FAMILY),  # desktop in tray, no window needed
    ]
    assert {p.pid for p in desktop_targets(reversed(rows), {45, 50})} == {10, 11, 12, 70}


def test_force_takeover_confirmation_cancel_and_writer_timeout(tmp_path, monkeypatch):
    d = SimpleNamespace(store=Store(tmp_path/'workbench.db'), root=tmp_path,
                        index_changed=lambda:None, on_task_finished=lambda:None)
    cx = Collaboration(d, home=tmp_path/'empty-codex')
    cid = d.store.create(); cx.db.enable(cid, True)
    tid = str(uuid.uuid4()); cx.db.link(cid,tid,'仅测试会话')
    closes = []
    writer = RpcError({'message': 'thread already has an active writer'})
    def acquire(*args, **kwargs):
        raise writer
    monkeypatch.setattr(cx.work, 'acquire', acquire)
    monkeypatch.setattr(cx, 'refresh', lambda _: None)
    monkeypatch.setattr('codex_workspace.close_desktop', lambda protected: closes.append(protected))
    def op(verb, **args):
        return cx.ui(cid, verb, {'thread':tid, **args})
    try:
        with pytest.raises(Problem, match='状态已变化'):
            op('forceprepare')
        op('takeover')
        first = op('forceprepare')
        assert not first['active'] and not closes
        op('forcecancel', token=first['token'])
        with pytest.raises(Problem, match='重新确认'):
            op('forceconfirm', token=first['token'])
        second = op('forceprepare')
        cx.db.update_thread(tid, state='waiting')
        with pytest.raises(Problem, match='重新确认'):
            op('forceconfirm', token=second['token'])
        assert not closes
        third = op('forceprepare')
        assert third['active']
        result = op('forceconfirm', token=third['token'])['links'][0]
        assert closes == [set()] and result['takeover'] == 'forced' and not result['canForce']
        with pytest.raises(Problem, match='状态已变化'):
            op('forceconfirm', token=third['token'])
        intent = cx.work.waiting[tid]
        cx.work.advance_takeover(tid, intent.next_try)
        assert intent.state == 'forced' and not cx.work.errors.get(tid)
        cx.work.advance_takeover(tid, intent.deadline)
        result = cx.panel(cid)['links'][0]
        assert '强制接管超时' in result['problem'] and result['ownership'] == 'desktop' and result['canForce']
        assert closes == [set()]
    finally:
        cx.shutdown()
        d.store.close()


@pytest.mark.parametrize('phase', ['idle', 'streaming', 'approval'])
def test_official_force_takeover_preserves_completed_history(tmp_path, monkeypatch, phase):
    import codex_desktop
    from codex_app_server import Cli
    from codex_events import desktop_snapshot, locate, tail

    with codex_fixture(tmp_path, monkeypatch) as fx:
        exe = Path(os.environ['CCF_CODEX'])
        cli = Cli((str(exe),), exe, 'bundled')
        notices = []
        desktop = AppServer(fx.home, fx.project, lambda _, msg: notices.append(msg), lambda _: None,
                            resolve=lambda: cli, unload_delay=None)
        d = SimpleNamespace(store=Store(tmp_path/'workbench.db'), root=tmp_path, workspace=fx.project,
                            index_changed=lambda:None, on_task_finished=lambda:None)
        cx = Collaboration(d, home=fx.home)
        verifier = AppServer(fx.home, fx.project, lambda *_:None, lambda *_:None, resolve=lambda:cli)
        cid = d.store.create(); cx.db.enable(cid, True)
        opened = []
        monkeypatch.setattr('codex_workspace.open_desktop', lambda tid: opened.append(tid))
        try:
            gen = desktop.ensure()
            tid = desktop.call(gen,'thread/start',{'cwd':str(fx.project), 'approvalPolicy':'untrusted'})['thread']['id']
            def start(prompt):
                return desktop.call(gen,'turn/start',{'threadId':tid, 'input':[{'type':'text','text':prompt,'text_elements':[]}]})['turn']['id']
            first = start('保留已完成的历史')
            wait_for(lambda:any(m.get('method')=='turn/completed' and m['params']['turn']['id']==first for m in notices),15)
            if phase == 'streaming':
                start('STREAM_QA')
                assert fx.server.partial.wait(15)
            if phase == 'approval':
                start('APPROVE_QA')
                wait_for(lambda:any(m.get('method') == COMMAND and 'id' in m for m in notices),15)
            path = wait_for(lambda:locate(fx.home,tid,managed=True),8)
            cx.db.link(cid, tid, '隔离强制接管')
            cx.db.update_thread(tid, path=str(path), project=str(fx.project))
            assert cx.work.request_takeover(cid,tid)
            ticket = cx.work.prepare_force(cid,tid)
            assert ticket['active'] == (phase != 'idle')
            proc = desktop.process  # only the official process this test just started
            work_pid = cx.work.app.process.pid if cx.work.app.process else None
            def only_test_process(processes, protected):
                assert proc.pid not in protected and proc.poll() is None
                if work_pid:
                    assert work_pid in protected
                selected = [entry for entry in processes if entry.pid == proc.pid]
                assert len(selected) == 1
                return selected
            # Never run the production selector against the actual desktop.
            # The retained Popen handle pins this test-owned PID until after exit.
            monkeypatch.setattr(codex_desktop, 'desktop_targets', only_test_process)
            cx.work.force_takeover(cid, tid, ticket['token'])
            assert proc.poll() is not None
            fx.server.gate.set()
            end, complete = tail(path, None)
            snapshot = desktop_snapshot(path, end)
            with path.open('ab') as f:
                f.write(b'{"type":"event_msg","payload":{"type":"task_complete"')
            assert tail(path, None) == (end, complete)
            assert desktop_snapshot(path, None) == snapshot
            cx.work.advance_takeover(tid, cx.work.waiting[tid].next_try)
            row = cx.panel(cid)['links'][0]
            assert row['ownership'] == 'workbench' and '手动打开' in row['notice'] and not opened
            assert cx.work.app.online() and not (fx.project/'approved.txt').exists()
            actual = cx.work.app.call(cx.work.app.generation,'thread/turns/list',{'threadId':tid,'itemsView':'full'})['data']
            kept = next(t for t in actual if t['id']==first)
            assert kept['status'] == 'completed' and '保留已完成的历史' in str(kept['items']) and 'APP_SERVER_OK' in str(kept['items'])
            with pytest.raises(RpcError) as busy:
                verifier.call(verifier.ensure(),'thread/resume',{'threadId':tid,'excludeTurns':True})
            assert busy.value.writer
            follow = cx.work.send(tid, '恢复后继续')
            wait_for(lambda: any(r['turn']==follow['turn'] and r['kind']=='turn_completed' for r in cx.db.read(cid,tid,full=True)['events']),15)
            _, appended = tail(path, end)
            assert any(e['turn']==follow['turn'] and e['kind']=='turn_completed' for e in appended)
            cx.work.unload(tid, cx.work.app.generation)
            vg = verifier.ensure()
            verifier.call(vg, 'thread/resume', {'threadId':tid, 'excludeTurns':True})
            reloaded = verifier.call(vg,'thread/turns/list',{'threadId':tid,'itemsView':'full'})['data']
            assert {first, follow['turn']} <= {t['id'] for t in reloaded if t['status']=='completed'}
        finally:
            verifier.close()
            desktop.close()
            cx.shutdown()
            d.store.close()


def test_claude_management_permissions_and_official_handoff(tmp_path, monkeypatch):
    with codex_fixture(tmp_path, monkeypatch) as fx:
        d = SimpleNamespace(store=Store(tmp_path/'workbench.db'), root=tmp_path,
                            index_changed=lambda:None, on_task_finished=lambda:None)
        cx = Collaboration(d, home=fx.home)
        cid, other = d.store.create(), d.store.create()
        for c in (cid, other):
            cx.db.enable(c, True)
        opened = []
        def launch(tid=None):
            opened.append(tid)
            return {'opened': True}
        monkeypatch.setattr('codex_workspace.open_desktop', launch)
        monkeypatch.setattr('codex_collab.open_desktop', launch)
        monkeypatch.setattr('codex_workspace.close_desktop', lambda _: pytest.fail('unexpected close'))
        def call(name, **args):
            return cx.tool(cid, 'codex_' + name, args)
        try:
            args = dict(title='测试管理', project=str(fx.project), model=MODEL, effort='low', requestId='one')
            assert call('status')['permissions'] == {'manage':False, 'force':False, 'changeSandbox':False}
            pending = call('create', **args)
            assert pending['state'] == 'confirm'
            existing = str(uuid.uuid4())
            cx.db.link(other, existing, '合成桌面会话')
            link = 'codex://threads/' + existing
            assert call('link', thread=link)['state'] == 'confirm'
            assert not cx.db.links(cid)
            for tool in ('unlink','settings','handoff','takeover','force_takeover'):
                with pytest.raises(Problem, match='自主管理'):
                    call(tool, thread=existing, reason='测试')
            assert not opened
            cx.ui(cid, 'permissions', {'manage':True})
            assert call('status')['permissions'] == {'manage':True, 'force':False, 'changeSandbox':False}
            assert not cx.tool(other, 'codex_status', {})['permissions']['manage']
            assert call('link', thread=link)['thread'] == existing
            assert call('open', thread=link)['opened'] and opened == [existing]
            assert call('unlink', thread=existing)['state'] == 'unlinked'
            assert cx.db.linked(other, existing) == existing
            for bad in ('.', str(tmp_path/'absent')):
                with pytest.raises(Problem, match='绝对目录'):
                    call('create', project=bad)
            result = call('create', **args)
            assert result['state'] == 'done' and result['id'] == pending['id'], result
            tid = result['thread']
            assert call('create', **args)['thread'] == tid
            assert len(cx.db.links(cid)) == 1 and Path(cx.db.thread(tid)['project']).samefile(fx.project)
            assert not cx.panel(cid)['actions']
            for forbidden in ({'sandbox':'danger-full-access','confirmFullAccess':True}, {'approval':'never'}):
                with pytest.raises(Problem, match='权限'):
                    call('settings', thread=tid, **forbidden)
            assert not d.store.preference('fullAccessConfirmed')
            cx.ui(cid, 'settings', {'thread':tid,'sandbox':'read-only','approval':'untrusted'})
            options = call('settings', thread=tid, model=MODEL, effort='high', mode='plan')['options']
            assert options == dict(model=MODEL, effort='high', mode='plan', sandbox='read-only', approval='untrusted')
            assert 'mode' not in call('settings', thread=tid, mode='default')['options']
            cx.work.send(tid, '合成首轮')
            wait_for(lambda:cx.db.thread(tid)['state']=='completed', 20)
            assert cx.work.sessions[tid]['options']['effort'] == 'high'
            assert call('handoff', thread=tid)['pending']
            cx.work.advance_handoff(tid)
            assert opened[-1] == tid and cx.db.thread(tid)['owner'] == 'desktop'
            assert call('takeover', thread=tid)['state'] == 'acquired'
            assert cx.work.loaded(tid)
            cx.ui(cid, 'confirmfull', {'thread':tid,'confirmFullAccess':True})
            assert call('settings', thread=tid, sandbox='workspace-write')['options']['sandbox']=='workspace-write'
            for name in ('respond','confirmfull','permissions','forceconfirm'):
                with pytest.raises(Problem):
                    call(name, thread=tid, decision='accept')
            rows = cx.ui(cid, 'log', {})['rows']
            assert all(r['at'] and 'Claude' in r['body'] for r in rows)
            assert any('交回' in r['body'] and r['thread'] == tid for r in rows)
            assert not cx.ui(other, 'log', {})['rows']
        finally:
            cx.shutdown()
            d.store.close()


def test_claude_force_needs_separate_grant_reason_and_wait(tmp_path, monkeypatch):
    d = SimpleNamespace(store=Store(tmp_path/'db'), root=tmp_path, index_changed=lambda:None)
    cx = Collaboration(d, home=tmp_path/'empty')
    cid, tid = d.store.create(), str(uuid.uuid4())
    cx.db.enable(cid, True)
    cx.db.link(cid,tid,'合成会话')
    cx.db.update_thread(tid, state='running')
    closes = []
    monkeypatch.setattr('codex_workspace.close_desktop', lambda protected: closes.append(protected))
    def run(tool, **kw):
        return cx.tool(cid, 'codex_'+tool, {'thread':tid, **kw})
    try:
        assert not cx.ui(cid,'permissions', {'force': True})['permissions']['force']
        cx.ui(cid,'permissions', {'manage':True})
        assert run('takeover')['state']=='active'
        with pytest.raises(Problem, match='允许 Claude 强制接管'):
            run('force_takeover', reason='不能关闭')
        assert run('takeover', cancel=True)['state'] == 'cancelled'
        cx.ui(cid,'permissions', {'manage':True, 'force':True})
        with pytest.raises(Problem, match='接管状态'):
            run('force_takeover', reason='跳过等待')
        assert run('takeover')['state'] == 'active'
        with pytest.raises(Problem, match='原因'):
            run('force_takeover', reason='  ')
        assert not closes and not cx.force_notice
        assert run('force_takeover', reason='测试释放')['state']=='waiting'
        assert closes == [set()] and cx.work.waiting[tid].state=='forced'
        row = cx.ui(cid,'log',{})['rows'][-1]
        assert row['id']==cx.force_notice['id'] and '测试释放' in row['body'] and '关闭' in row['body']
        cx.ui(cid,'permissions', {'manage':False})
        assert not cx.ui(cid,'permissions', {'manage':True})['permissions']['force']
    finally:
        cx.shutdown()
        d.store.close()


def test_completed_history_cannot_wake_or_skip_live_events(tmp_path, monkeypatch):
    from codex_app_events import event
    d = SimpleNamespace(store=Store(tmp_path/'db'), root=tmp_path)
    cx = Collaboration(d, home=tmp_path/'empty')
    cid, tid = d.store.create(), str(uuid.uuid4())
    cx.db.enable(cid, True)
    cx.db.link(cid,tid,'合成会话')
    def turn(key):
        return {'id':key,'status':'completed','items':[
            {'id':str(i),'type':'reasoning','summary':['历史摘要']} for i in range(29)]}
    pages = {None:{'data':[turn('recent')], 'nextCursor':'page2'}, 'page2':{'data':[turn('anchor')]}}
    monkeypatch.setattr(cx.work.app,'call',lambda gen, name, p: pages[p.get('cursor')])
    try:
        cx.db.record(tid,[event('turn_completed','anchor')],baseline=True)
        for _ in range(2):
            cx.work.history(tid,1,'desktop')
        assert len(cx.db.read(cid,tid,full=True)['events'])==31
        assert not cx.pending_counts() and not cx.db.prepare(cid, cause='user')
        cx.db.record(tid,[event('commentary','now','a','新的进度')])
        pages[None]={'data':[turn('other'),turn('recent')]}
        cx.work.history(tid,1,'workbench')
        batch=cx.db.prepare(cid, cause='user')
        assert '新的进度' in batch['body'] and '历史摘要' not in batch['body']
    finally:
        cx.shutdown()
        d.store.close()
