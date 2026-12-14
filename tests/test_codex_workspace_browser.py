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
                links['links'][0]['problem']='Codex 桌面端仍在使用这个会话 · 只读。'
                shots(pg,panel.get_by_text('切走聊天不一定会释放',exact=False),'双Agent-交还冲突')
                expect(btn(panel,'尝试交还给 Claude')).to_be_enabled()
                assert not errors
                br.close()
        finally:
            lab.close()
