"""Browser acceptance: real official CLIs, entirely synthetic localhost providers."""

import json
import os
import sqlite3
import time
from pathlib import Path

from playwright.sync_api import expect, sync_playwright
from offline_lab import Lab
from test_codex_app import (codex_fixture, finished, init, new_thread, op, rows, state)
from test_dsh_browser import browser, btn, window
from test_turn_recovery import wait_for


def reveal(pg, name):
    btn(pg, name).click()
    tab = pg.get_by_role('tab', name='Codex', exact=True)
    if not tab.is_visible():
        btn(pg, '会话详情').click()
    tab.click()
    return pg.get_by_role('region', name='Codex 工作区')


def shots(pg, target, name):
    folder = os.getenv('CCFRONTSTAGE_CODEX_SHOTS')
    if not folder:
        return
    p = Path(folder); p.mkdir(parents=True, exist_ok=True)
    widths = (('宽', 1366, 850), ('窄', 780, 650))
    for theme in ('light','dark'):
        pg.emulate_media(color_scheme=theme)
        for label, width, height in widths:
            pg.set_viewport_size({'width':width, 'height':height})
            expect(target).to_be_visible()
            target.scroll_into_view_if_needed()
            assert target.evaluate('el => el.getBoundingClientRect().right <= innerWidth + 1')
            pg.screenshot(path=str(p / f'{name}-{label}-{theme}.png'))
    pg.set_viewport_size({'width':1366, 'height':850})
    pg.emulate_media(color_scheme='light')


def approvals(lab, cid):
    for run in lab.api('runs')['runs']:
        if run['chat'] != cid:
            continue
        for q in run['approvals']:
            assert q['tool'] in ('mcp__frontstage-codex__codex_create', 'mcp__frontstage-codex__codex_send')
            lab.api(f"runs/{run['id']}/approval/{q['id']}", 'POST', {'decision':'allow'})


def test_both_official_clis_approval_wake_and_correction(tmp_path, monkeypatch):
    monkeypatch.setenv('ENABLE_TOOL_SEARCH','false')
    with codex_fixture(tmp_path,monkeypatch) as fx:
        lab = Lab(tmp_path, os.getenv('INKHARBOR_TEST_EXE'))
        name = '双 Agent 工作台验收'
        lab.mock.frontstage_create = str(fx.project)
        try:
            cid, base = init(lab, name)
            with sync_playwright() as pw:
                br = browser(pw)
                pg, errors = window(br, lab, {'width':1366,'height':850})
                panel = reveal(pg, name)
                r = lab.turn(cid, 'FRONTSTAGE_CREATE_QA')
                wait_for(lambda: approvals(lab,cid) or any(a['kind']=='create' and a['state']=='confirm' for a in state(lab,base)['actions']),28)
                lab.finish(r)
                assert not state(lab,base)['links'] and not fx.server.calls
                btn(panel, '确认新建').click()
                tid = wait_for(lambda: next((a['id'] for a in state(lab,base)['links'] if a['origin']=='frontstage' and a['ownership']=='workbench'),None),18)
                wait_for(lambda: approvals(lab,cid) or fx.server.partial.is_set(), 30)
                assert lab.mock.frontstage_target == tid
                assert fx.server.partial.is_set()
                live = panel.locator('li[data-live=true]').filter(has_text='已核对导出')
                expect(live).to_be_visible()
                expect(panel.locator('[data-kind="user_message"]').first).to_contain_text('开始合成任务')
                expect(panel.locator('.cxExpand').first).to_have_attribute('aria-expanded','false')
                shots(pg, live, '双Agent-流式回复')
                assert any('Codex 会话已创建' in c['prompt'] for c in lab.mock.calls)
                assert not any('正在检查配置' in c['prompt'] for c in lab.mock.calls)
                with sqlite3.connect(lab.data/'history.sqlite3') as db:
                    db.execute('update cx_chats set lastwake=? where chat=?',(time.time()-121,cid))
                fx.server.gate.set()
                box = pg.get_by_role('dialog', name='批准 Codex 命令？')
                expect(box).to_be_visible(timeout=15000)
                shots(pg, box, '双Agent-审批')
                reports = lambda: [m for m in lab.api('chats/'+cid)['messages'] if m['meta'].get('codexReport')]
                wait_for(lambda: any('等待用户审批' in m['text'] for m in reports()),24)
                wait_for(lambda: state(lab,base)['pending']==0,18)
                assert not (fx.project/'approved.txt').exists()
                # Advance only the synthetic integration's throttling clock between explicit T2 events.
                with sqlite3.connect(lab.data/'history.sqlite3') as db:
                    db.execute('update cx_chats set lastwake=? where chat=?',(time.time()-121,cid))
                btn(box,'批准一次').click()
                wait_for(lambda: approvals(lab,cid) or any('请核对第二项' in c['user'] for c in fx.server.calls),42)
                finished(lab,base,tid,'CORRECTION_OK')
                assert (fx.project/'approved.txt').read_text('ascii').strip()=='QA_ONLY'
                assert any('CX_FINISHED_QA' in m['text'] for m in reports())
                assert '开始合成任务' in fx.server.calls[-1]['user']
                assert sum(a['state']=='done' and a['kind']=='send' for a in state(lab,base)['receipts'])==2
                assert len(reports())==3
                expect(panel.locator('.cxSeen')).to_have_text('Claude 已看到这里')
                report_cards = pg.locator('article.msg').filter(has=pg.locator('.cxReport'))
                expect(report_cards).to_have_count(3, timeout=12000)
                expect(report_cards.locator('.userbody')).to_have_count(0)
                shots(pg, panel.get_by_role('heading',name='Codex 工作区'), '双Agent-工作台')
                assert panel.evaluate('el => el.scrollWidth <= el.clientWidth + 1')
                assert not errors
                br.close()
        finally:
            lab.close()


def test_browser_questions_and_handoff_states(tmp_path, monkeypatch):
    with codex_fixture(tmp_path,monkeypatch) as fx:
        lab = Lab(tmp_path, os.getenv('INKHARBOR_TEST_EXE'))
        name = 'Codex 问题与交接验收'
        try:
            cid, base = init(lab,name)
            tid = new_thread(lab,base,fx,effort='low',mode='plan')
            op(lab,base,'watch',thread=tid,policy='manual')
            with sync_playwright() as pw:
                br = browser(pw)
                pg, errors = window(br,lab,{'width':1366,'height':850})
                panel = reveal(pg,name)
                composer = panel.get_by_role('textbox',name='给 Codex 发消息')
                composer.fill('ASK_QA'); composer.press('Enter')
                q = pg.get_by_role('dialog',name='Codex 正在提问')
                expect(q).to_be_visible(timeout=14000)
                btn(q,'其他…').click()
                custom = q.get_by_label('自定义答案')
                custom.fill('翡翠绿 · 自定义')
                shots(pg,q,'双Agent-提问')
                pg.keyboard.press('Escape')
                expect(q).not_to_be_visible()
                assert len(state(lab,base)['requests'])==1
                panel.get_by_role('button',name='Codex 正在提问 · 工作台验收任务').click()
                expect(custom).to_have_value('翡翠绿 · 自定义')
                btn(q,'提交回答').click()
                finished(lab,base,tid,'INPUT_OK')
                assert '翡翠绿 · 自定义' in str(fx.server.calls[-1]['answer'])
                assert state(lab,base)['requests']==[]
                composer.fill('交接时保留的草稿')
                # These three UI-only captures simulate ownership snapshots without activating a real desktop.
                links = state(lab,base)
                def hand(route):
                    route.fulfill(content_type='application/json', body='{"pending":true}')
                pg.route('**/codex/handoff',hand)
                def snapshot(route):
                    route.fulfill(content_type='application/json', body=json.dumps(links, ensure_ascii=False))
                pg.route('**/codex/state',snapshot)
                btn(panel,'在 Codex 中接手').click()
                links['links'][0]['ownership']='releasing'
                shots(pg,panel.get_by_text('等待本轮结束并释放',exact=False),'双Agent-释放中')
                expect(btn(panel,'发送给 Codex')).to_be_disabled()
                links['links'][0]['ownership']='desktop'
                shots(pg,panel.get_by_text('已交给 Codex 桌面端，工作台只读跟踪。'),'双Agent-桌面接手')
                expect(composer).to_have_value('交接时保留的草稿')
                links['links'][0]['takeover']='releasing'
                shots(pg,panel.get_by_text('正在等待 Codex 桌面端释放',exact=False),'双Agent-交还冲突')
                expect(btn(panel,'取消等待')).to_be_enabled()
                def cancel_wait(route):
                    links['links'][0]['takeover']=''
                    route.fulfill(json=links)
                pg.route('**/codex/canceltakeover',cancel_wait)
                btn(panel,'取消等待').click()
                expect(btn(panel,'尝试交还给 Claude')).to_be_enabled()
                config = fx.home / 'config.toml'
                original = config.read_bytes()
                pg.route('**/codex/takeover',lambda route: route.fulfill(json={**links,'offerReleaseSettings':True}))
                btn(panel,'尝试交还给 Claude').click()
                dlg = pg.get_by_role('dialog',name='让 Codex 桌面端更快释放会话')
                expect(dlg).to_contain_text('请手动重启')
                assert config.read_bytes() == original
                btn(dlg,'确认启用').click()
                expect(dlg).not_to_be_visible()
                newline = b'\r\n' if b'\r\n' in original else b'\n'
                assert config.read_bytes() == b'thread_unload_delay_secs = 5' + newline + original
                btn(pg,'连接与设置').click()
                btn(pg,'撤销释放设置').click()
                expect(pg.get_by_text('已恢复原设置',exact=False)).to_be_visible()
                assert config.read_bytes() == original
                pg.keyboard.press('Escape')
                links['links'][0]['takeover']='timedout'
                links['links'][0]['canForce']=True
                links['links'][0]['problem']='等待超时：Codex 仍持有写入权。'
                expect(panel.get_by_text('等待超时',exact=False)).to_be_visible()
                expect(btn(panel,'尝试交还给 Claude')).to_be_enabled()
                force_calls = []
                def force(route):
                    verb = route.request.url.rsplit('/',1)[-1]
                    force_calls.append((verb, route.request.post_data_json))
                    if verb == 'forceprepare':
                        route.fulfill(json={'token':str(len(force_calls)), 'active':links['links'][0]['takeover']=='active'})
                    elif verb == 'forcecancel':
                        route.fulfill(json={'cancelled':True})
                    else:
                        links['links'][0].update(takeover='',canForce=False,problem='',ownership='workbench',
                                                 notice='已接管写入。之后可手动打开 Codex。')
                        route.fulfill(json=links)
                pg.route('**/codex/force*',force)
                btn(panel,'强制接管').click()
                force_dlg = pg.get_by_role('dialog',name='强制接管 Codex 会话？')
                expect(force_dlg).to_contain_text('未发送的草稿可能丢失')
                expect(force_dlg.get_by_text('当前会话正在运行',exact=False)).to_have_count(0)
                assert force_calls == [('forceprepare', {'thread':tid})]
                with pg.expect_response('**/codex/forcecancel'):
                    pg.keyboard.press('Escape')
                expect(force_dlg).not_to_be_visible()
                assert force_calls[-1] == ('forcecancel', {'thread':tid,'token':'1'})
                links['links'][0].update(takeover='active',problem='')
                expect(panel.get_by_text('结束或在桌面端停止后',exact=False)).to_be_visible()
                btn(panel,'强制接管').click()
                expect(force_dlg.locator('strong')).to_contain_text('当前会话正在运行或等待审批')
                expect(force_dlg).to_contain_text('需要你手动重新打开')
                assert [verb for verb,_ in force_calls] == ['forceprepare','forcecancel','forceprepare']
                with pg.expect_response('**/codex/forceconfirm'):
                    btn(force_dlg,'关闭 Codex 并接管').click()
                expect(panel.get_by_text('已接管写入',exact=False)).to_be_visible()
                expect(btn(panel,'在 Codex 中接手')).to_be_enabled()
                expect(composer).to_have_value('交接时保留的草稿')
                assert force_calls[-1] == ('forceconfirm', {'thread':tid,'token':'3'})
                assert not errors
                br.close()
        finally:
            lab.close()


def test_turn_pages_keep_prompts_live_replies_and_attention_visible(tmp_path, monkeypatch):
    from uuid import uuid4
    from test_codex_collab import transcript
    from codex_app_events import event
    name = '回合进度'
    home = tmp_path / 'codex-turns'
    tid = str(uuid4())
    transcript(home, tid)
    monkeypatch.setenv('CCFRONTSTAGE_QA_CODEX_HOME', str(home))
    lab = Lab(tmp_path, os.getenv('INKHARBOR_TEST_EXE'))
    try:
        cid, base = init(lab, name)
        op(lab, base, 'link', thread=tid)
        snap = state(lab, base)
        link = snap['links'][0]
        events, live, forwarded = [], [], []
        def add(kind, turn, text='', **data):
            seq = len(events) + 1
            events.append(dict(event(kind, turn, str(seq), text, data), seq=seq, at=time.time() - 192))
            link['head'] = seq
            return seq
        for n in range(9):
            t = str(n)
            add('turn_started', t)
            add('user_message', t, f'任务 {n}')
            if n == 6:
                add('turn_failed', t, '任务出错，检查目录')
            elif n == 7:
                add('turn_interrupted', t)
            else:
                add('final_answer', t, f'结果 {n}')
                add('turn_completed', t, durationMs=2400000)
        t = 'running'
        add('turn_started', t)
        add('user_message', t, '请核对文件')
        add('plan', t, '检查步骤', steps=[{'step':str(i), 'status':'completed' if i<2 else 'pending'} for i in range(5)])
        for i in range(64):
            add('command', t, f'check {i}', exit=0, output='折叠的输出')
        add('file_change', t, files=[{'path':'check.md'}])
        add('web_search', t, '检查文档')
        anchor = add('reasoning_summary', t, '仅公开摘要')
        add('commentary', t, '正在**复查**。')
        add('needs_attention', t, '需要用户批准操作')
        live.extend([dict(event('command',t,'cmd','pytest -q',{'item':'cmd','output':'实时日志'}), live=True),
                     dict(event('commentary',t,'msg','阶段**进度**',{'item':'msg'}), live=True)])
        link.update(seen=anchor, state='running', turnId=t)
        def read(route):
            start = route.request.post_data_json['since']
            route.fulfill(json={'events':events[start:], 'cursor':len(events), 'hasMore':False, 'live':live})
        def forward(route):
            forwarded.append(route.request.post_data_json['seq'])
            route.fulfill(json={'queued':True})
        with sync_playwright() as pw:
            br = browser(pw); pg, errors = window(br, lab)
            pg.route('**/codex/state',lambda route: route.fulfill(json=snap))
            pg.route('**/codex/read',read); pg.route('**/codex/forward', forward)
            panel = reveal(pg, name)
            expect(panel.locator('.cxTurn')).to_have_count(8)
            expect(panel.get_by_text('任务 0', exact=True)).to_have_count(0)
            expect(panel.get_by_text('任务出错，检查目录')).to_be_visible()
            expect(panel.locator('.cxExpand').filter(has_text='已中止')).to_have_count(1)
            panel.get_by_role('button', name='显示较早记录', exact=False).click()
            expect(panel.locator('.cxTurn')).to_have_count(10)
            expect(panel.get_by_text('任务 0', exact=True)).to_be_visible()
            turn = panel.locator('.cxTurn').last
            expect(turn.locator('[data-kind=user_message]')).to_contain_text('请核对文件')
            expect(turn.get_by_text('需要用户批准操作')).to_be_visible()
            expect(turn.locator('[data-kind=commentary] strong')).to_have_text(['复查','进度'])
            toggle = turn.locator('.cxExpand')
            expect(toggle).to_contain_text('运行中 · 已用 3 分')
            expect(toggle).to_contain_text('69 步 · 计划 2/5')
            expect(toggle).to_contain_text('当前：pytest -q')
            expect(turn.locator('.cxSteps')).to_have_count(0)
            expect(turn.locator('.cxSeen')).to_be_visible()
            toggle.click()
            expect(turn.locator('.cxSteps .cxEvent')).to_have_count(69)
            expect(turn.locator('.cxSteps .cxSeen')).to_be_visible()
            expect(turn.locator('[data-kind=file_change]')).to_contain_text('check.md')
            expect(turn.locator('.cxPlan li')).to_have_count(5)
            turn.locator('[data-kind=command][data-live] summary').click()
            expect(turn.get_by_text('实时日志')).to_be_visible()
            with pg.expect_response('**/codex/forward'):
                btn(turn, f'立即转给 Claude #{anchor}').click()
            assert forwarded == [anchor]
            toggle.click()
            add('command', t, 'pytest -q', item='cmd', exit=0)
            add('commentary', t, '阶段**进度**', item='msg')
            live[:] = [dict(event('final_answer',t,'final','### 最终检查\n\n**通过**',{'item':'final'}),live=True)]
            title = turn.locator('[data-kind=final_answer] h3')
            expect(title).to_have_text('最终检查')
            title.evaluate('e=>window.liveHeading=e')
            add('final_answer', t, live[0]['text'], item='final')
            add('turn_completed', t, durationMs=2400000)
            link.update(state='completed',turnId='');live.clear()
            expect(toggle).to_contain_text('已处理 40 分钟 · 69 步')
            expect(title).to_have_count(1)
            assert title.evaluate('e=>e===window.liveHeading')
            expect(turn.locator('[data-live]')).to_have_count(0)
            expect(turn.locator('.cxSteps')).to_have_count(0)
            assert not errors
            br.close()
    finally:
        lab.close()


def test_codex_markdown_math_images_scoped_links_and_overflow(tmp_path, monkeypatch):
    import base64
    from uuid import uuid4
    from test_attachments import PNG
    from test_codex_collab import append, item, record, transcript
    from test_reference_browser import add_rows
    home = tmp_path / 'codex-markdown'
    tid, mid, oid = (str(uuid4()) for _ in range(3))
    p = transcript(home, tid)
    monkeypatch.setenv('CCFRONTSTAGE_QA_CODEX_HOME', str(home))
    lab = Lab(tmp_path, os.getenv('INKHARBOR_TEST_EXE'))
    try:
        name = '工作区排版'
        cid, base = init(lab, name)
        folder = lab.data / 'workspace'
        image = folder / 'sample.png'
        image.write_bytes(base64.b64decode(PNG))
        (folder / 'checked.txt').write_text('fixture', 'utf8')
        add_rows(lab, cid, [(mid, 'assistant', '验收附件')])
        meta = {'outputs':[{'id':oid,'relative':'checked.txt','name':'checked.txt','canOpen':True}]}
        with sqlite3.connect(lab.data / 'history.sqlite3') as db:
            db.execute('update messages set meta=? where id=?', (json.dumps(meta), mid))
        text = '\n\n'.join(['# 标题一','## 标题二','### 标题三','#### 标题四','1. 公式 $x^2$\n2. 预览',
            '![样图一](sample.png) ![样图二](<' + image.as_posix() + '>) ![无效](../missing.png)',
            '[外部文档](https://example.invalid/docs) [已登记](./checked.txt) [未登记](C:/elsewhere/not-registered.exe)',
            f'[本机对话](ccfrontstage://session/{cid})', '`C:/' + 'verylong' * 40 + '.md`',
            '|'+'|'.join(['列名']*12)+'|\n|'+'---|'*12+'\n|'+'内容|'*12, '表格下方。'])
        append(p, record('task_started'), item('AgentMessage', phase='final_answer', text=text),
               record('task_complete', last_agent_message=text))
        op(lab,base,'link',thread=tid)
        with sync_playwright() as pw:
            br = browser(pw); pg, errors = window(br, lab)
            opened = []
            route = f'**/api/chats/{cid}/messages/{mid}/outputs/{oid}/*'
            def capture(req):
                opened.append((req.request.url.rsplit('/', 1)[-1],req.request.post_data_json))
                req.fulfill(json={'ok':True})
            pg.route(route, capture)
            panel = reveal(pg, name)
            pg.get_by_role('separator', name='调整右侧面板宽度').press('Home')
            md = panel.locator('.cxMarkdown')
            expect(md).to_have_count(1)
            for i, px in enumerate(('14px','13px','12.5px','12px'), 1):
                expect(md.locator(f'h{i}')).to_have_css('font-size', px)
            expect(md.locator('.katex')).to_have_count(1)
            expect(md.get_by_role('link')).to_have_count(1)
            expect(md.get_by_role('link')).to_have_attribute('target','_blank')
            expect(md.get_by_role('link')).to_have_attribute('href','https://example.invalid/docs')
            expect(btn(md,'本机对话')).to_be_visible()
            path = 'C:/elsewhere/not-registered.exe'
            expect(md.locator('.pathLabel').filter(has_text='未登记')).to_contain_text(path)
            btn(md, '复制路径：' + path).click()
            expect(btn(md, '复制路径：' + path)).to_have_attribute('title', '已复制')
            assert pg.evaluate('navigator.clipboard.readText()') == path
            expect(md.locator('.pathLabel .dshOutputLink, .pathLabel a')).to_have_count(0)
            expect(md.locator('a[href=""]')).to_have_count(0)
            with pg.expect_response(route):
                btn(md,'已登记').click()
            btn(md,'已登记').click(button='right')
            with pg.expect_response(route):
                pg.get_by_role('menuitem',name='在文件资源管理器中显示').click()
            assert opened == [('open',{}),('reveal',{})]
            thumb = btn(md,'预览图片：样图一')
            thumb.scroll_into_view_if_needed()
            expect(thumb.locator('img')).to_be_visible()
            expect(md.locator('.pathLabel').filter(has_text='无效')).to_contain_text('../missing.png')
            btn(md, '复制路径：../missing.png').click()
            expect(btn(md, '复制路径：../missing.png')).to_have_attribute('title', '已复制')
            assert pg.evaluate('navigator.clipboard.readText()') == '../missing.png'
            thumb.click(); dialog = pg.get_by_role('dialog', name='大图预览')
            expect(dialog.get_by_role('img',name='样图一')).to_be_visible()
            pg.keyboard.press('ArrowRight')
            expect(dialog.get_by_role('img',name='样图二')).to_be_visible()
            pg.keyboard.press('Escape')
            table = md.get_by_role('region',name='表格横向滚动')
            assert table.evaluate('e=>{e.scrollLeft=12;return e.scrollLeft>0}')
            assert md.evaluate('e=>e.scrollWidth<=e.clientWidth+1')
            assert panel.locator('.cxPanel').evaluate('e=>e.scrollWidth<=e.clientWidth+1')
            assert not errors and not lab.mock.calls
            br.close()
    finally:
        lab.close()


def test_management_switches_and_chat_receipt(tmp_path, monkeypatch):
    monkeypatch.setenv('ENABLE_TOOL_SEARCH','false')
    with codex_fixture(tmp_path,monkeypatch) as fx:
        lab = Lab(tmp_path, os.getenv('INKHARBOR_TEST_EXE'))
        name = '自主管理验收'
        lab.mock.frontstage_create = str(fx.project)
        try:
            cid, base = init(lab, name)
            with sync_playwright() as pw:
                br = browser(pw)
                pg, errors = window(br, lab, {'width':940,'height':720})
                panel = reveal(pg, name)
                manage = panel.get_by_label('允许 Claude 自主管理 Codex 会话')
                force = panel.get_by_label('允许 Claude 强制接管')
                expect(manage).not_to_be_checked()
                expect(force).to_have_count(0)
                manage.click()
                expect(manage).to_be_checked()
                expect(panel.locator('.cxAuthority')).to_contain_text('关闭整个 Codex 桌面端')
                force.click()
                expect(force).to_be_checked()
                wait_for(lambda:state(lab,base)['permissions']['force'],5)
                manage.click()
                expect(manage).not_to_be_checked()
                expect(force).to_have_count(0)
                manage.click()
                expect(manage).to_be_checked()
                expect(force).not_to_be_checked()
                r = lab.turn(cid,'FRONTSTAGE_CREATE_QA')
                wait_for(lambda: approvals(lab,cid) or state(lab,base)['links'],30)
                lab.finish(r)
                assert not state(lab,base)['actions']
                for container in (panel,pg.locator('.dshTranscript')):
                    expect(container.locator('.cxLog summary')).to_contain_text('已新建并关联')
                assert not errors
                br.close()
        finally:
            lab.close()
