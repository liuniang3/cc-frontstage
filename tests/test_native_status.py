"""User-visible model resolution, per-session capacity and native permission boundaries."""
import io
import json
from types import SimpleNamespace
import pytest
from playwright.sync_api import expect, sync_playwright
from cli_control import discover_permissions
from engine import Problem, cli_args, cli_env
from metrics import Meter, context_record
from native_history import long_path
from service import Job
from test_dsh_sessions import lab, new, run
from test_dsh_browser import browser, window, btn


def test_native_args_each_mode_no_host_tool_policy(monkeypatch):
    monkeypatch.setenv('ENABLE_TOOL_SEARCH', 'auto')
    assert cli_env()['ENABLE_TOOL_SEARCH']=='auto'
    modes=discover_permissions('  --permission-mode <mode> (choices: "manual", "auto", "dontAsk", "acceptEdits", "plan", "bypassPermissions")')
    for mode, flag in modes.items():
        for slash in (None, 'context'):
            args=cli_args(['claude'],'fixture',True,'sonnet',access=mode,native_access=flag,slash=slash)
            assert args[args.index('--permission-mode')+1]==flag
            assert args[args.index('--permission-prompt-tool')+1]=='stdio'
            assert not set(args) & {'--tools','--disallowedTools','--allowedTools','--settings','--setting-sources','--mcp-config','--strict-mcp-config','--safe-mode','--disable-slash-commands','--dangerously-skip-permissions'}


def test_context_window_bound_to_main_request_tier():
    m=Meter(); m.observe({'type':'system','subtype':'init','model':'model-A[1m]'})
    m.observe({'type':'assistant','message':{'id':'aa','model':'model-A','usage':{'input_tokens':10,'cache_read_input_tokens':20,'cache_creation_input_tokens':30}}})
    m.observe({'type':'assistant','parent_tool_use_id':'child','message':{'id':'bb','model':'model-B','usage':{'input_tokens':10000}}})
    m.observe({'type':'result','modelUsage':{'model-A':{'contextWindow':200000},'model-A[1m]':{'contextWindow':1000000},'model-B':{'contextWindow':99}}})
    d=m.snapshot();assert (d['contextModel'],d['contextUsed'],d['contextWindow'])==('model-A[1m]',60,1000000)
    del m.final['modelUsage']['model-A[1m]']; assert 'contextWindow' not in m.snapshot()
    assert context_record({'model':'model-A','totalTokens':0,'maxTokens':90,'rawMaxTokens':100})=={'contextModel':'model-A','contextUsed':0,'contextWindow':100,'contextSource':'get_context_usage'}
    assert not context_record({'model':'model-A','totalTokens':9,'maxTokens':0})


def test_native_question_never_approves_blank_or_edits_other_tool_input():
    j=Job('x','y'); pipe=io.BytesIO();j.proc=SimpleNamespace(stdin=pipe)
    request={'questions':[{'question':'Choose a format?', 'multiSelect':False,'options':[{'label':'Text'}]}]}
    j.control({'type':'control_request','request_id':'x','request':{'subtype':'can_use_tool','tool_name':'AskUserQuestion','input':request}})
    key=j.snapshot()['approvals'][0]['id']
    with pytest.raises(Problem): j.decide(key,'allow')
    assert not pipe.getvalue();j.decide(key,'allow',answers={'Choose a format?':'Text'})
    assert json.loads(pipe.getvalue())['response']['response']['updatedInput']=={**request,'answers':{'Choose a format?':'Text'}}


def test_native_model_catalogue_real_overrides_and_session_context(lab):
    settings=lab.cfg/'settings.json'; data=json.loads(settings.read_text()); data['env'].update(ANTHROPIC_MODEL='claude-sonnet-4-6[1m]', ANTHROPIC_DEFAULT_SONNET_MODEL='fixture-sonnet-custom');settings.write_text(json.dumps(data),'utf-8')
    route=lab.api('health')['routeId']; models=lab.api('models','POST',{'expectedRoute':route,'project':None})['models']
    assert models['sonnet']=='fixture-sonnet-custom' and models['default']=='claude-sonnet-4-6[1m]' and not lab.mock.calls and not lab.mock.token_counts
    cid=new(lab,'上下文验收'); result=run(lab,cid,'PINE-27'); detail=lab.api('chats/'+cid)
    meta=detail['messages'][-1]['meta']; assert meta['contextWindow']>0 and meta['contextModel']==models['default'] and meta['contextUsed']==34
    count=len(lab.mock.calls); sid=lab.api('chats/'+cid+'/identity')['id']; native=next(long_path(lab.cfg).glob('projects/*/'+sid+'.jsonl')); before=native.read_bytes()
    ctx=lab.api('chats/'+cid+'/context-usage','POST',{'expectedRoute':route,'model':'default'})
    assert ctx['contextWindow']==meta['contextWindow'] and ctx['contextModel']==models['default'] and ctx['contextUsed']>=34
    assert len(lab.mock.calls)==count and lab.api('chats/'+cid)['messages']==detail['messages'] and native.read_bytes()==before
    runid=lab.api('chats/'+cid+'/turn','POST',{'text':'model switch', 'model':'sonnet'})['run']; assert lab.finish(runid)[0]['state']=='done'
    assert lab.mock.calls[-1]['model']==models['sonnet'] and lab.api('chats/'+cid+'/identity')['id']==sid


def test_compact_ring_hover_focus_and_native_model_options(lab):
    cid=new(lab,'容量会话'); run(lab,cid,'PINE-27'); meta=lab.api('chats/'+cid)['messages'][-1]['meta']; cap=meta['contextWindow']
    with sync_playwright() as pw:
        br=browser(pw); pg,errors=window(br,lab); btn(pg,'容量会话').click(); sel=pg.get_by_label('模型',exact=True)
        expect(sel.locator('option:checked')).to_contain_text(meta['contextModel']); access=pg.get_by_label('工具权限',exact=True)
        assert not access.locator('option[value="read"]').count(); expect(access).to_have_value('manual')
        foot=pg.locator('.compactFoot'); ring=foot.locator('.contextBadge'); expect(ring).to_be_visible(); before=foot.bounding_box()['height']; assert before<=31
        ring.hover(); tip=pg.get_by_role('tooltip'); expect(tip).to_contain_text(f'{cap:,} tokens');expect(tip).to_contain_text(meta['contextModel']);expect(tip).to_contain_text('已用 34 tokens'); assert foot.bounding_box()['height']==before
        pg.mouse.move(0,0);ring.focus();expect(tip).to_be_visible();ring.press('Escape');expect(tip).to_have_count(0)
        btn(pg,'用量明细').click();expect(foot).to_contain_text('输入 34');assert foot.bounding_box()['height']==before
        pg.set_viewport_size({'width':390,'height':840});ring.click();expect(foot.get_by_role('group',name='上下文详情')).to_be_visible();assert pg.evaluate('document.documentElement.scrollWidth<=innerWidth')
        assert not errors;br.close()


def test_control_reader_is_not_a_second_writer(tmp_path, monkeypatch):
    import native_console
    import native_models
    from uuid import uuid4

    monkeypatch.setenv('CLAUDE_CONFIG_DIR', str(tmp_path))
    monkeypatch.setattr(native_console, 'alive', lambda pid: True)
    pid = 527512
    sid = str(uuid4())
    sessions = tmp_path / 'sessions'
    sessions.mkdir()
    (sessions / f'{pid}.json').write_text(json.dumps({'pid': pid, 'cwd': str(tmp_path),
                                                     'sessionId': sid, 'kind': 'sdk'}))
    assert native_console.native_status(sid, tmp_path)['kind'] == 'external'
    with native_models._readers_lock:
        native_models._readers.add(pid)
    try:
        assert native_console.native_status(sid, tmp_path) is None
    finally:
        with native_models._readers_lock:
            native_models._readers.discard(pid)


def test_terminal_status_needs_current_prompt_and_respects_live_shell(monkeypatch):
    from native_console import Console

    term = Console.__new__(Console)
    term.control_tail = ""
    term.picker = term.startup_picker = term.bracketed = term.prompt_idle = False
    term.writer_pid = 123
    term.journal = SimpleNamespace(background_count=0)
    shell = {"status": "shell"}
    child_running = True
    monkeypatch.setattr("native_console.shell_child_running", lambda pid: child_running)

    term.observe_input_signal("\x1b[?200")
    term.observe_input_signal("4h")
    assert term.input_state(shell) == ("busy", False, 1)
    term.observe_input_signal("\x1b]0;✳")
    term.observe_input_signal(" Claude Code\x1b\\")
    assert term.input_state(shell) == ("idle", True, 1)
    child_running = False
    assert term.input_state(shell) == ("idle", True, 0)
    assert term.input_state({"status": "future-editor"}) == ("idle", True, 0)
    assert term.input_state({"status": "waiting"}) == ("waiting", False, 0)

    term.picker = True
    assert term.input_state(shell) == ("waiting", False, 0)
    term.picker = False
    term.observe_input_signal("\x1b]0;◐ Claude Code\x1b\\")
    assert term.input_state({"status": "future-editor"}) == ("busy", False, 0)
    assert term.input_state({"status": "busy"}) == ("busy", True, 0)
    term.observe_input_signal("\x1b[?2004l")
    assert term.input_state(shell) == ("busy", False, 1)

    term.startup_picker = True
    term.observe_input_signal("\x1b[?2004h")
    assert term.input_state(None) == ("waiting", False, 0)
