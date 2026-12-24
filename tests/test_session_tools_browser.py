"""Real frontend and CLI; no remote account or model in these tests."""

import json
import re
import threading
import time
from datetime import datetime

import pytest
from playwright.sync_api import sync_playwright, expect
from test_dsh_sessions import lab, new, run
from test_dsh_browser import browser, window, btn, item, emit
from quota import plans


def test_default_terminal_first_send_hidden_stop_prompt_and_direct_switch(tmp_path):
    import os
    from native_history import long_path
    from offline_lab import Lab
    from test_turn_recovery import wait_for

    fixture = Lab(tmp_path, os.getenv('INKHARBOR_TEST_EXE'), conversation='terminal')
    gate = fixture.mock.meter_continue = threading.Event()
    try:
        assert fixture.api('preferences')['conversationMode'] == 'terminal'
        cwd = fixture.data / 'workspace'
        (fixture.cfg / '.claude.json').write_text(json.dumps({'hasCompletedOnboarding':True,
            'projects':{cwd.as_posix():{'hasTrustDialogAccepted':True}}}), 'utf-8')
        cid = new(fixture, '默认原生对话')
        chat = f'chats/{cid}'
        with sync_playwright() as pw:
            br = browser(pw)
            pg, errors = window(br, fixture)
            btn(pg, '默认原生对话').click()
            box = pg.get_by_role('textbox', name='消息', exact=True)
            box.fill('  PINE-27 原样送达\n原生模式首轮')
            btn(pg,'发送').click()
            panel = pg.get_by_role('region', name='原生终端')
            expect(panel).to_be_visible(timeout=16000)
            expect(panel.locator('.xterm-rows')).to_contain_text('原生模式首轮', timeout=16000)
            send = btn(pg,'发送到原生终端')
            latest = lambda: (fixture.api(chat)['messages'] or [{}])[-1]
            wait_for(lambda: latest().get('state')=='done' and latest().get('role')=='assistant', 18)
            assert fixture.api(chat)['messages'][0]['text'] == '  PINE-27 原样送达\n原生模式首轮'
            info = fixture.api(chat+'/terminal'); lease = info['lease']
            native = fixture.api(chat+'/identity')['id']
            btn(pg,'关闭会话详情').click()
            expect(panel).to_have_count(0)
            box.fill('RECALL_MARKER'); send.click()
            expect(pg.get_by_text('记得：PINE-27。', exact=True)).to_be_visible(timeout=16000)
            expect(panel).to_have_count(0)
            wait_for(lambda: latest()['state']=='done', 12)
            box.fill('LIVE_METER_QA 停止'); send.click()
            expect(btn(pg,'停止')).to_be_visible(timeout=15000)
            btn(pg,'停止').click()
            wait_for(lambda: latest()['state']=='stopped', 15)
            expect(panel).to_have_count(0)
            expect(send).to_have_attribute('data-terminal-ready','true',timeout=12000)
            box.fill('PERMISSION_QA_WRITE=not-approved.txt'); send.click()
            expect(pg.get_by_text('终端在等你确认',exact=False)).to_be_visible(timeout=15000)
            expect(panel.locator('.xterm-rows')).to_contain_text('Do you want to create',timeout=12000)
            assert fixture.api(chat+'/terminal')['lease'] == lease and not (cwd/'not-approved.txt').exists()
            fixture.api(f'{chat}/terminal/{lease}/input','POST',{'text':'\x1b'})
            expect(send).to_have_attribute('data-terminal-ready','true',timeout=12000)
            btn(pg, '连接与设置').click()
            mode = pg.get_by_label('对话方式')
            expect(mode).to_have_value('terminal')
            mode.select_option('print')
            wait_for(lambda: fixture.api('preferences')['conversationMode']=='print', 8)
            pg.keyboard.press('Escape')
            btn(pg,'结束终端连接').click()
            expect(btn(pg,'发送')).to_be_visible(timeout=12000)
            box.fill('RECALL_MARKER'); btn(pg,'发送').click()
            wait_for(lambda: latest()['state']=='done' and latest()['meta'].get('source')!='terminal', 15)
            assert latest()['text']=='记得：PINE-27。' and fixture.api(chat+'/identity')['id']==native
            journal = next(long_path(fixture.cfg/'projects').rglob(f'{native}.jsonl'))
            rows = [json.loads(line) for line in journal.read_text('utf-8').splitlines() if '"entrypoint"' in line]
            users = [row for row in rows if row.get('type')=='user' and row.get('message', {}).get('role')=='user']
            assert users[0]['entrypoint'] == 'cli' and users[-1]['entrypoint'] == 'sdk-cli'
            assert not errors
            br.close()
    finally:
        gate.set()
        fixture.close()


@pytest.mark.parametrize('stale_shell', [False, True], ids=['idle', 'stale-shell'])
def test_default_idle_terminal_retires_and_resumes_same_native_session(tmp_path, monkeypatch, stale_shell):
    from native_console import registration
    from offline_lab import Lab, resident_mcp, resident_mcp_parent
    from service import Desk
    from test_turn_recovery import wait_for
    from update_install import idle as allow_update

    # Exercise the production timer against the official CLI with a short clock
    # window. The browser test above separately uses the packaged HTTP entry point.
    fixture = Lab(tmp_path, conversation='terminal')
    desk = None
    try:
        for key, value in fixture.env.items():
            monkeypatch.setenv(key, value)
        monkeypatch.setattr('service.TERMINAL_IDLE_SECONDS', 2.0)
        monkeypatch.setattr('service.TERMINAL_VIEW_GRACE', .6)
        root = tmp_path / 'idle-desk'; root.mkdir()
        cwd = root / 'workspace'
        profile = {'hasCompletedOnboarding':True, 'projects':{cwd.as_posix():{'hasTrustDialogAccepted':True}}}
        if stale_shell:
            mcp, marker = resident_mcp(tmp_path)
            profile['mcpServers'] = {'resident-fixture': mcp}
        (fixture.cfg / '.claude.json').write_text(json.dumps(profile), 'utf-8')
        desk = Desk(root)
        cid = desk.store.create()
        first = desk.conversation_turn(cid, {'text':'PINE-27 记住上下文'})['terminal']
        original = desk.terminal_lease(cid,first)
        wait_for(lambda: desk.detail(cid)['messages'] and desk.detail(cid)['messages'][-1]['state']=='done', 15)
        original.input({'text':'a'})
        assert desk.has_activity() and original.manual_edit
        if stale_shell:
            wait_for(marker.is_file, 10)
            mcp_parent = resident_mcp_parent(marker, original.writer_pid)

            def shell_after_turn(pid):
                row = registration(pid)
                return {**row, 'status': 'shell'} if row and row['status'] == 'idle' else row

            monkeypatch.setattr('service.registration', shell_after_turn)
            monkeypatch.setattr('native_console.registration', shell_after_turn)
        original.input({'text':'\x7f'})
        try:
            wait_for(lambda: not original.manual_edit, 5)
        except AssertionError:
            raise AssertionError(repr(original.poll(0)["data"][-1800:])) from None
        wait_for(lambda: not desk.has_activity(), 5)
        allow_update(desk)
        assert original.closed.wait(10)
        if stale_shell:
            wait_for(lambda: not mcp_parent.is_running(), 7)
        assert desk.detail(cid)['nativeId'] == original.native
        second = desk.conversation_turn(cid, {'text':'RECALL_MARKER'})['terminal']
        assert first != second and desk.terminal_lease(cid,second).mode == 'resume'
        wait_for(lambda: desk.detail(cid)['messages'][-1]['text']=='记得：PINE-27。',15)
        assert desk.detail(cid)['nativeId'] == original.native
    finally:
        if desk:
            desk.shutdown()
            desk.store.close()
        fixture.close()


def test_default_terminal_waits_for_native_directory_trust(tmp_path):
    import os
    from offline_lab import Lab
    from test_turn_recovery import wait_for

    fixture = Lab(tmp_path, os.getenv('INKHARBOR_TEST_EXE'), conversation='terminal')
    try:
        (fixture.cfg / '.claude.json').write_text(json.dumps({'hasCompletedOnboarding':True}), 'utf-8')
        folder = tmp_path / 'untrusted-project'; folder.mkdir()
        project = fixture.api('projects','POST',{'path':str(folder)})['project']['id']
        cid = new(fixture, '信任确认', project)
        chat = f'chats/{cid}'
        with sync_playwright() as pw:
            br = browser(pw); pg, errors = window(br, fixture)
            btn(pg, '信任确认').click()
            box = pg.get_by_role('textbox', name='消息', exact=True)
            box.fill('PINE-27 信任后才发送')
            btn(pg,'发送').click()
            console = pg.get_by_role('region',name='原生终端')
            expect(console.locator('.xterm-rows')).to_contain_text(re.compile('trust this (folder|repository)|project you.*trust',re.I),timeout=10000)
            expect(pg.get_by_text('终端就绪后发送这条消息。',exact=False)).to_be_visible(timeout=15000)
            assert not fixture.mock.calls and not fixture.api(chat)['messages']
            assert not pg.evaluate("Boolean(document.activeElement?.closest('.nativeScreen'))")
            lease = fixture.api(chat+'/terminal')['lease']
            # Emulates the user confirming in this isolated ConPTY, without
            # injecting keyboard events into any Windows window or app.
            if 'No, exit' in console.locator('.xterm-rows').inner_text():
                fixture.api(f'{chat}/terminal/{lease}/input','POST',{'text':'\x1b[B'})
                expect(console.locator('.xterm-rows')).to_contain_text(re.compile(r'❯\s*Yes',re.I))
            fixture.api(f'{chat}/terminal/{lease}/input','POST',{'text':'\r'})
            wait_for(lambda: any('PINE-27 信任后才发送' in call['prompt'] for call in fixture.mock.calls), 18)
            expect(box).to_have_value('')
            assert not errors
            br.close()
    finally:
        fixture.close()


def test_terminal_idle_operations_and_parallel_exit(tmp_path):
    import os
    from offline_lab import Lab
    from test_turn_recovery import wait_for

    fixture = Lab(tmp_path, os.getenv('INKHARBOR_TEST_EXE'), conversation='terminal')
    gate = fixture.mock.meter_continue = threading.Event()
    try:
        cwd = fixture.data / 'workspace'
        (fixture.cfg / '.claude.json').write_text(json.dumps({'hasCompletedOnboarding':True,
            'projects':{cwd.as_posix():{'hasTrustDialogAccepted':True}}}), 'utf-8')

        def start(name, prompt):
            cid = new(fixture, name)
            chat = f'chats/{cid}'
            lease = fixture.api(chat+'/turn','POST',{'text':prompt})['terminal']
            return cid, chat, lease

        def idle(cid, chat):
            return wait_for(lambda: len(fixture.api(chat)['messages']) >= 2 and
                            fixture.api(chat+'/terminal')['status']=='idle' and
                            cid not in fixture.api('runs')['terminalActiveChats'], 16)

        archived, chat, _ = start('归档前确认','LIVE_METER_QA')
        wait_for(lambda: archived in fixture.api('runs')['terminalActiveChats'], 12)
        from test_dsh_sessions import reject
        reject(409, lambda: fixture.api('quit','POST',{}))
        reject(409, lambda: fixture.api(chat,'DELETE',{}))
        reject(409, lambda: fixture.api(chat,'PATCH',{'archived':True}))
        assert fixture.api(chat+'/terminal')['kind'] == 'owned'
        fixture.api(chat,'PATCH',{'archived':True,'stopActive':True})
        assert fixture.api(chat)['archived'] and fixture.api(chat+'/terminal')['kind'] != 'owned'
        gate.set()

        cid, chat, lease = start('空闲可删除','PINE-27')
        idle(cid, chat)
        import psutil
        sid = fixture.api(chat+'/identity')['id']
        pid = next(int(reg.stem) for reg in (fixture.cfg/'sessions').glob('*.json')
                   if sid in reg.read_text('utf-8'))
        before = time.monotonic()
        try:
            fixture.api(chat,'DELETE',{})
        except OSError as exc:
            state = fixture.api(chat+'/terminal')
            screen = fixture.api(f'{chat}/terminal/{lease}/poll','POST',{'after':0})['data']
            processes = [(p.name(), p.status(), p.num_threads()) for p in psutil.Process(pid).children()] if psutil.pid_exists(pid) else []
            raise AssertionError((state, time.monotonic()-before, psutil.pid_exists(pid), processes, screen[-650:])) from exc
        reject(404, lambda: fixture.api(chat))
        cid, chat, _ = start('空闲可归档','PINE-27')
        idle(cid, chat)
        fixture.api(chat,'PATCH',{'archived':True})
        assert fixture.api(chat)['archived'] and fixture.api(chat+'/terminal')['kind'] != 'owned'
        idle_terms = [start(f'闲置终端 {n}','PINE-27') for n in range(4)]
        for cid, chat, _ in idle_terms:
            idle(cid, chat)
        with sync_playwright() as pw:
            br = browser(pw); pg, errors = window(br, fixture)
            btn(pg,'连接与设置').click()
            pg.route('**/api/updates/check', lambda req: req.fulfill(json={
                'available':True,'installable':True,'latest':'1.14.1','size':900}))
            setup = pg.get_by_role('dialog', name='连接与设置')
            btn(setup,'检查更新').click()
            expect(btn(setup,'下载并安装 v1.14.1')).to_be_enabled()
            started = time.monotonic()
            with pg.expect_response('**/api/quit') as done:
                btn(setup,'退出工作台').click()
            assert done.value.status == 200 and done.value.request.post_data_json == {}
            assert pg.get_by_role('dialog',name='退出本机工作台？').count()==0
            assert fixture.proc.wait(timeout=9)==0
            assert time.monotonic() - started < 9
            assert not errors
            br.close()
    finally:
        gate.set()
        fixture.close()


def test_terminal_reopens_on_cc_switch_route_change(tmp_path):
    import os
    import sqlite3
    from offline_lab import Lab
    from test_turn_recovery import wait_for

    fixture = Lab(tmp_path, os.getenv('INKHARBOR_TEST_EXE'), conversation='terminal')
    try:
        cwd = fixture.data / 'workspace'
        settings = {'hasCompletedOnboarding':True, 'projects':{cwd.as_posix():{'hasTrustDialogAccepted':True}}}
        (fixture.cfg / '.claude.json').write_text(json.dumps(settings), 'utf-8')
        cid = new(fixture,'切换供应商')
        chat = f'chats/{cid}'
        with sync_playwright() as pw:
            br = browser(pw); pg, errors = window(br, fixture)
            btn(pg,'切换供应商').click()
            box = pg.get_by_role('textbox', name='消息', exact=True)
            box.fill('PINE-27'); btn(pg,'发送').click()
            wait_for(lambda: len(fixture.api(chat)['messages']) >= 2 and fixture.api(chat+'/terminal')['status']=='idle', 16)
            old = fixture.api(chat+'/terminal')['lease']
            native = fixture.api(chat+'/identity')['id']
            route = fixture.api('health')['routeId']
            with sqlite3.connect(fixture.cc/'cc-switch.db') as db:
                db.execute("update providers set id='second-fixture', name='第二个模拟供应商'")
            (fixture.cc/'settings.json').write_text(json.dumps({'currentProviderClaude':'second-fixture'}), 'utf-8')
            assert fixture.api('health')['routeId'] != route
            btn(pg,'关闭会话详情').click()
            box.fill('RECALL_MARKER'); btn(pg,'发送到原生终端').click()
            expect(pg.get_by_text('记得：PINE-27。', exact=True)).to_be_visible(timeout=20000)
            assert fixture.api(chat+'/terminal')['lease'] != old and fixture.api(chat+'/identity')['id']==native
            assert fixture.api(chat)['lastRoute'] == fixture.api('health')['routeId']
            assert len([c for c in fixture.mock.calls if c['tools'] and c['prompt'].endswith('RECALL_MARKER')]) == 1
            assert pg.get_by_role('region', name='原生终端').count()==0 and not errors
            br.close()
    finally:
        fixture.close()


def test_meter_sidebar_quota_and_terminal_panel(lab):
    p = lab.api("projects", "POST", {"path": str(lab.root)})["project"]["id"]
    cid = new(lab, "计量验收", p)
    run(lab, cid, "PINE-27")
    run(lab, cid, "RECALL_MARKER")
    d = lab.api("chats/" + cid)
    cost = d["messages"][-1]["meta"]["reportedTotals"]["costUsd"]
    (lab.cfg / ".claude.json").write_text(
        json.dumps({"hasCompletedOnboarding": True}), "utf-8"
    )
    with sync_playwright() as pw:
        br = browser(pw)
        pg, errors = window(br, lab)
        btn(pg, "计量验收").click()
        meter = pg.get_by_label("会话用量")
        expect(meter.locator(".contextBadge svg circle").first).to_be_visible()
        expect(meter).to_contain_text(f"API ${cost:g}")
        expect(meter).to_contain_text("缓存命中 0%")
        btn(meter, "用量明细").click()
        expect(meter).to_contain_text("2 轮 · 2 步")
        expect(meter).to_contain_text("输入 68")
        expect(meter).to_contain_text("输出 36")
        btn(meter, "用量明细").click()
        q = btn(pg, "PingCodes Claude 额度")
        assert q.bounding_box()["y"] < btn(pg, "连接与设置").bounding_box()["y"]
        q.hover()
        expect(pg.locator(".quotaPreview")).to_have_count(0)
        q.click()
        dlg = pg.get_by_role("dialog", name="PingCodes Claude 额度")
        expect(dlg.get_by_text("打开官方订阅页，获取自己的凭证 ↗")).to_be_visible()
        assert dlg.locator("input[type=password]").count() == 2
        expect(dlg.get_by_role("button", name="验证并绑定")).to_be_visible()
        btn(dlg, "关闭弹窗").click()
        btn(pg, "打开侧栏").click()
        expect(btn(pg, "展开会话侧栏")).to_be_focused()
        expect(btn(pg, "打开侧栏")).to_have_count(0)
        pg.set_viewport_size({"width": 540, "height": 800})
        expect(btn(pg, "打开侧栏")).to_be_visible()
        expect(btn(pg, "展开会话侧栏")).to_have_count(0)
        btn(pg, "打开侧栏").click()
        expect(q).to_be_visible()
        pg.set_viewport_size({"width": 1400, "height": 900})
        btn(pg, "展开会话侧栏").click()
        expect(btn(pg, "打开侧栏")).to_be_focused()
        btn(pg, "项目选项：" + lab.root.name).click()
        item(pg, "刷新原生 CLI 会话").click()
        expect(pg.locator(".toast")).to_contain_text("刷新完成")
        btn(pg, "会话详情").click()
        pg.get_by_role("tab", name="原生终端").click()
        panel = pg.get_by_role("region", name="原生终端")
        expect(panel).to_contain_text("会话空闲")
        go = btn(panel, "打开原生终端")
        expect(go).to_be_enabled()
        go.click()
        expect(panel.locator(".xterm")).to_be_visible(timeout=18000)
        expect(panel.get_by_text("结束终端连接")).to_be_visible()
        expect(btn(pg, "查看原生终端")).to_be_visible()
        lease = lab.api(f"chats/{cid}/terminal")["lease"]
        pg.get_by_role("tab", name="详情", exact=True).click()
        expect(btn(pg, "查看原生终端")).to_be_visible()
        assert lab.api(f"chats/{cid}/terminal")["lease"] == lease
        btn(pg, "新建对话").click()
        expect(pg.get_by_role("textbox", name="消息", exact=True)).to_be_enabled()
        assert lab.api("health")["terminalChats"] == [cid]
        btn(pg, "计量验收").click()
        pg.get_by_role("tab", name="原生终端").click()
        expect(panel.locator(".xterm")).to_be_visible(timeout=12000)
        assert lab.api(f"chats/{cid}/terminal")["lease"] == lease
        btn(panel, "结束终端连接").click()
        expect(btn(pg, "查看原生终端")).to_have_count(0, timeout=12000)
        assert not lab.api("health")["terminalChats"]
        assert not errors
        br.close()


def test_quota_timing_details_and_hover(lab):
    now = datetime.fromisoformat("2026-12-09T08:00:00Z").timestamp()
    base = {
        "status": "active",
        "starts_at": "2026-12-01T00:00:00Z",
        "group": {
            "name": "测试套餐 A",
            "platform": "anthropic",
            "daily_limit_usd": 10,
            "weekly_limit_usd": 50,
            "monthly_limit_usd": 200,
        },
        "expires_at": "2026-12-20T04:15:16Z",
        "daily_usage_usd": 2,
        "daily_window_start": "2026-12-09T01:30:00Z",
        "weekly_usage_usd": 15,
        "weekly_window_start": "2026-12-06T16:30:00Z",
        "monthly_usage_usd": 25,
    }
    data = {
        "bound": True,
        "note": "",
        "at": int(now * 1000),
        "plans": plans([
            base,
            {**base, "group": {**base["group"], "name": "测试套餐 B"},
             "weekly_window_start": None, "expires_at": "2026-12-29T07:20:30Z"},
            {**base, "group": {**base["group"], "name": "测试套餐 C", "weekly_limit_usd": None},
             "expires_at": "2027-01-10T00:00:00Z"},
        ], now),
    }
    calls, errors = [], []
    week = "2026-12-14 00:30:00 GMT+08:00"
    ends = ["2026-12-20 12:15:16 GMT+08:00", "2026-12-29 15:20:30 GMT+08:00",
            "2027-01-10 08:00:00 GMT+08:00"]

    def status(route):
        calls.append(route.request.method)
        route.fulfill(json=data)

    def check_times(rows):
        expect(rows).to_have_count(3)
        for i, (name, reset, end) in enumerate(zip(
            ("测试套餐 A", "测试套餐 B", "测试套餐 C"),
            (week, "未报告有效刷新时间", "该套餐未设置周额度"), ends,
        )):
            row = rows.nth(i)
            expect(row.locator("strong")).to_have_text(name)
            expect(row.locator(".quotaTimes dt")).to_have_text(["周额度下次刷新", "套餐到期时间"])
            expect(row.locator(".quotaTimes dd")).to_have_text([reset, end])
        first = rows.first.locator(".quotaTimes time")
        expect(first.nth(0)).to_have_attribute("datetime", "2026-12-13T16:30:00.000Z")
        expect(first.nth(1)).to_have_attribute("datetime", "2026-12-20T04:15:16.000Z")

    with sync_playwright() as pw:
        br = browser(pw)
        ctx = br.new_context(locale="zh-CN", timezone_id="Asia/Shanghai",
                             viewport={"width": 1440, "height": 880}, reduced_motion="reduce")
        ctx.route("**/api/quota", status)
        ctx.route("**/api/quota/refresh", lambda route: route.fulfill(
            json={**data, "note": "额度服务暂时不可用。"}))
        pg = ctx.new_page()
        pg.set_default_timeout(7000)
        pg.on("pageerror", lambda e: errors.append(str(e)))
        pg.goto(lab.origin + "/#key=" + lab.key)
        q = btn(pg, "PingCodes Claude 额度")
        preview = pg.get_by_role("tooltip").and_(pg.locator(".quotaPreview"))
        settings = btn(pg, "连接与设置")
        expect(q).to_contain_text("测试套餐 A")
        expect(q).to_contain_text("另有 2 个套餐")
        expect(q.locator("[title]")).to_have_count(0)
        expect(preview).to_have_count(0)
        before = q.bounding_box()
        q.get_by_text("周额度", exact=True).hover()
        expect(preview).to_be_visible()
        check_times(preview.locator(".quotaPreviewPlan"))
        expect(preview.get_by_text(ends[-1], exact=True)).to_be_in_viewport(ratio=1)
        assert q.bounding_box() == before
        emit(pg, "quota-timing-desktop-hover.png")
        # Must stay open when the mouse moves from the compact card to the preview.
        preview.hover()
        expect(preview).to_be_visible()
        pg.keyboard.press("Escape")
        expect(preview).to_have_count(0)
        assert calls == ["GET"]
        pg.mouse.move(1000, 100)
        settings.focus()
        pg.keyboard.press("Shift+Tab")
        expect(q).to_be_focused()
        expect(preview).to_be_visible()
        expect(q).to_have_accessible_description(re.compile("周额度下次刷新.*套餐到期时间"))
        pg.keyboard.press("Escape")
        expect(preview).to_have_count(0)
        expect(q).to_be_focused()
        pg.keyboard.press("Enter")
        dlg = pg.get_by_role("dialog", name="PingCodes Claude 额度")
        expect(dlg).to_be_visible()
        expect(preview).to_have_count(0)
        check_times(dlg.locator(".quotaPlan"))
        expect(dlg.get_by_text(week, exact=True)).to_be_in_viewport(ratio=1)
        expect(dlg.get_by_text(ends[-1], exact=True)).to_be_in_viewport(ratio=1)
        emit(pg, "quota-timing-desktop-details.png")
        btn(dlg, "刷新额度").click()
        expect(dlg.get_by_text("上次数据", exact=False)).to_be_visible()
        btn(dlg, "关闭弹窗").click()
        pg.set_viewport_size({"width": 360, "height": 410})
        btn(pg, "打开侧栏").click()
        q.hover()
        expect(preview.get_by_text("上次数据 · 额度服务暂时不可用。", exact=True)).to_be_visible()
        box = preview.bounding_box()
        assert 0 <= box["x"] and box["x"] + box["width"] <= 360 and 0 <= box["y"]
        expect(preview.get_by_text(week, exact=True)).to_be_in_viewport(ratio=1)
        emit(pg, "quota-timing-narrow-hover.png")
        preview.hover()
        pg.mouse.wheel(0, 500)
        expect(preview.get_by_text(ends[-1], exact=True)).to_be_in_viewport(ratio=1)
        pg.mouse.move(357, 405)
        expect(preview).to_have_count(0)
        q.click()
        expect(dlg).to_be_visible()
        expiry = dlg.get_by_text(ends[-1], exact=True)
        expiry.scroll_into_view_if_needed()
        expect(expiry).to_be_in_viewport(ratio=1)
        assert calls == ["GET"] and not errors and not lab.mock.calls
        br.close()


def test_stream_footer_reports_partial_tokens_and_estimate_before_result(lab):
    cid = new(lab, "实时计量验收")
    run(lab, cid, "PINE-27")
    gate = lab.mock.meter_continue = threading.Event()
    with sync_playwright() as pw:
        br = browser(pw)
        pg, errors = window(br, lab)
        try:
            btn(pg, "实时计量验收").click()
            box = pg.get_by_role("textbox", name="消息", exact=True)
            box.fill("LIVE_METER_QA")
            box.press("Enter")
            meter = pg.get_by_label("会话用量")
            expect(meter).to_contain_text("API ≈$", timeout=12000)
            expect(meter).to_contain_text(re.compile(r"[0-9]+(?:\.[0-9]+)? tok/s"))
            expect(meter).to_contain_text("缓存命中 69.2%")
            expect(meter.locator('.contextBadge')).to_have_text("13%")
            meter.locator('.contextBadge').hover()
            expect(meter.get_by_role("tooltip")).to_contain_text("已用 130,030 tokens")
            expect(btn(pg, "停止")).to_be_visible()
            btn(meter, "用量明细").click()
            expect(meter).to_contain_text("输出 48")
            gate.set()
            expect(btn(pg, "停止")).to_have_count(0, timeout=15000)
            expect(meter).not_to_contain_text("API ≈$")
            cost = lab.api(f"chats/{cid}")["messages"][-1]["meta"]["reportedTotals"]["costUsd"]
            expect(meter).to_contain_text(f"API ${cost:.6f}".rstrip("0").rstrip("."))
            assert not errors
        finally:
            gate.set()
            br.close()


def test_terminal_same_process_with_live_journal_and_resize(lab):
    cwd = lab.data / "workspace"
    (lab.cfg / ".claude.json").write_text(json.dumps({"hasCompletedOnboarding": True,
        "projects":{cwd.as_posix(): {"hasTrustDialogAccepted": True}}}),"utf-8")
    cid = new(lab, "共享原生终端")
    run(lab, cid, "PINE-27")
    native = lab.api(f"chats/{cid}/identity")["id"]
    term = f"chats/{cid}/terminal"
    gate = lab.mock.markdown_continue = threading.Event()
    with sync_playwright() as pw:
        br = browser(pw)
        pg, errors = window(br, lab)
        try:
            btn(pg, "共享原生终端").click()
            btn(pg, "会话详情").click()
            pg.get_by_role("tab", name="原生终端").click()
            panel = pg.get_by_label("会话详情面板")
            handle = pg.get_by_role("separator", name="调整右侧面板宽度")
            default = panel.bounding_box()["width"]
            btn(pg, "打开原生终端").click()
            send = btn(pg, "发送到原生终端")
            expect(send).to_have_attribute("data-terminal-ready", "true", timeout=15000)
            lease = lab.api(term)["lease"]
            before = lab.api(term)["cols"]
            pg.set_viewport_size({"width": 550, "height": 300})
            expect(panel.locator('.nativeScreen')).to_be_in_viewport(ratio=.99)
            expect(btn(panel, "结束终端连接")).to_be_in_viewport(ratio=.99)
            assert panel.evaluate("""(el) => { const r = el.getBoundingClientRect();
              return el.contains(document.elementFromPoint(r.left + 9, r.top + 70)); }""")
            pg.set_viewport_size({"width": 1440, "height": 880})
            from test_turn_recovery import wait_for
            wait_for(lambda: lab.api(term)["cols"] == before, 8)
            drag = handle.bounding_box()
            x, y = drag['x']+drag['width']/2, drag['y']+10
            pg.mouse.move(x, y); pg.mouse.down(); pg.mouse.move(x-103, y, steps=10); pg.mouse.up()
            pg.wait_for_function("document.querySelector('.dshDetails').getBoundingClientRect().width > "+str(default+80))
            width = panel.bounding_box()["width"]
            for _ in range(30):
                if lab.api(term)["cols"] > before:
                    break
                time.sleep(.08)
            assert lab.api(term)["cols"] > before
            pg.reload()
            expect(send).to_have_attribute("data-terminal-ready", "true", timeout=15000)
            assert abs(panel.bounding_box()["width"]-width) < 3 and lab.api(term)["lease"] == lease
            handle.dblclick()
            pg.wait_for_function("Math.abs(document.querySelector('.dshDetails').getBoundingClientRect().width-"+str(default)+") < 3")
            pg.wait_for_function("document.querySelector('.xterm').getBoundingClientRect().width > 0")
            for _ in range(30):
                if lab.api(term)["cols"] <= before:
                    break
                time.sleep(.08)
            assert lab.api(term)["cols"] <= before
            box = pg.get_by_role('textbox', name='消息', exact=True)
            text = "  MARKDOWN_STREAM_QA 原生同一输入\n中文第二行"
            box.fill(text)
            send.click()
            expect(pg.locator("article .userbody").last).to_contain_text("中文第二行")
            expect(btn(pg, "停止")).to_be_visible()
            assert lab.api('runs')['runs'] == []
            live = lab.api(f"chats/{cid}")["messages"]
            assert live[-2]['text'] == text and live[-1]['state'] == 'running'
            pty = term+'/'+lease
            trace = lab.api(pty+'/poll','POST',{'after':0})['data']
            assert 'MARKDOWN_STREAM_QA' in trace
            gate.set()
            expect(pg.locator("article").last.get_by_text("排版完成。", exact=True)).to_be_visible(timeout=15000)
            expect(send).to_have_attribute("data-terminal-ready", "true", timeout=12000)
            assert lab.api(f"chats/{cid}/identity")["id"] == native
            assert lab.api(f"chats/{cid}")["messages"][-1]["meta"]["source"] == "terminal"
            # The native terminal window is not the earlier print result's 1M.
            meter = pg.get_by_label("会话用量")
            expect(meter.locator(".contextBadge")).to_have_text(re.compile(r"ctx$"))
            box.fill("/context"); send.click()
            expect(pg.locator("article .userbody").last).to_have_text("/context", timeout=12000)
            expect(meter.locator(".contextBadge")).to_have_text(re.compile(r"%$"), timeout=12000)
            meter.locator(".contextBadge").hover()
            expect(meter.get_by_role("tooltip")).to_contain_text("上限 400,000 tokens")
            expect(send).to_have_attribute("data-terminal-ready", "true", timeout=15000)
            btn(pg, "结束终端连接").click()
            expect(btn(pg, "发送")).to_be_visible(timeout=15000)
            box.fill("RECALL_MARKER"); btn(pg, "发送").click()
            expect(pg.get_by_text("记得：PINE-27。", exact=True)).to_be_visible(timeout=15000)
            assert lab.api(f"chats/{cid}/identity")["id"] == native and not errors
            emit(pg, "terminal-bridge-rejoin.png")
        finally:
            gate.set()
            br.close()


def test_terminal_attachment_skill_and_background_meter(lab):
    from test_skills import fixture_skill

    cwd = lab.data / "workspace"
    (lab.cfg / ".claude.json").write_text(json.dumps({"hasCompletedOnboarding": True,
        "projects": {cwd.as_posix(): {"hasTrustDialogAccepted": True}}}), "utf-8")
    settings = lab.cfg / "settings.json"
    settings.write_text(json.dumps({**json.loads(settings.read_bytes()), "permissions": {"allow": ["Agent"]}}), "utf-8")
    fixture_skill(lab.cfg, "terminal-skill-qa")
    cid = new(lab, "终端附件和后台")
    prior = run(lab, cid, "PINE-27")["meta"]["reportedTotals"]
    conversations = f"chats/{cid}"
    gate = lab.mock.background_continue = threading.Event()
    with sync_playwright() as pw:
        br = browser(pw)
        pg, errors = window(br, lab)
        try:
            btn(pg, "终端附件和后台").click()
            pg.get_by_label("工具权限").select_option("acceptEdits")
            btn(pg, "会话详情").click()
            pg.get_by_role("tab", name="原生终端").click()
            btn(pg, "打开原生终端").click()
            send = btn(pg, "发送到原生终端")
            box = pg.get_by_role("textbox", name="消息", exact=True)
            meter = pg.get_by_label("会话用量")
            ready = lambda: expect(send).to_have_attribute("data-terminal-ready", "true", timeout=15000)
            ready()
            box.fill("ATTACH_WIRE_QA")
            pg.locator("input[type=file]").set_input_files({"name": "项目 验收 data.txt", "mimeType": "text/plain",
                "buffer": b"NATIVE-ONLY-ATTACH-FIXTURE"})
            expect(box).to_have_value("ATTACH_WIRE_QA")
            expect(btn(pg, "移除 项目 验收 data.txt")).to_be_visible()
            send.click()
            expect(pg.locator("article").last.get_by_text("已收到原生附件验收请求。", exact=True)).to_be_visible(timeout=15000)
            wire = next(c for c in reversed(lab.mock.calls) if "attachment_native_read" in c)
            assert wire["attachment_native_read"] and not wire["attachment_app_instruction"]
            visible_input = lab.api(conversations)["messages"][-2]["text"]
            assert re.fullmatch(r'^ATTACH_WIRE_QA\n@".+/项目 验收 data\.txt"$', visible_input)
            ready()
            box.fill("/terminal-sk")
            pg.get_by_role("option", name=re.compile("terminal-skill-qa")).click(timeout=15000)
            expect(box).to_have_value("/terminal-skill-qa ")
            box.fill("/terminal-skill-qa ARG_VALUE_17"); send.click()
            expect(pg.locator("article").last.get_by_text("原生技能验收：已加载技能。", exact=True)).to_be_visible(timeout=15000)
            assert lab.mock.calls[-1]["skill_argument"] and lab.mock.calls[-1]["native_skill_expanded"]
            skill_rows = lab.api(conversations)["messages"]
            assert skill_rows[-2]["text"] == "/terminal-skill-qa ARG_VALUE_17"
            assert skill_rows[-1]["meta"]["replyTo"] == skill_rows[-2]["id"]
            assert skill_rows[-1]["text"] == "原生技能验收：已加载技能。"
            ready()
            box.fill("INK_BG_AGENT_QA"); send.click()
            expect(pg.locator("article").last.get_by_text("主回复已产生，后台任务仍在执行。", exact=True)).to_be_visible(timeout=18000)
            expect(pg.get_by_role("region", name="原生终端")).to_contain_text("后台任务运行中")
            expect(meter).to_contain_text("API ≈$")
            meta = lab.api(conversations)["messages"][-1]["meta"]
            assert meta["activity"]["backgroundTasks"] == 1 and meta["output"] == 36
            gate.set()
            expect(pg.locator("article").last.get_by_text("主会话收到原生后台任务通知。", exact=True)).to_be_visible(timeout=18000)
            ready()
            rows = lab.api(conversations)["messages"]
            bg, notice = rows[-2:]
            assert bg["meta"]["replyTo"] == rows[-3]["id"] and not notice["meta"].get("replyTo")
            assert bg["meta"]["output"] == 54 and notice["meta"]["output"] == 18
            assert bg["meta"]["activity"]["backgroundTasks"] == 0
            assert any("BLUE-19" in event.get("preview", "") for event in bg["meta"]["activity"]["events"])
            assert bg["meta"]["costLedger"]["pending"] > notice["meta"]["costLedger"]["pending"] > 0
            box.fill("/cost"); send.click()
            screen = pg.get_by_role("region", name="原生终端").locator(".xterm-rows")
            native_cost = re.compile(r"(?:Total|Estimated) cost:\s*(<\s*)?\$\s*([\d.]+)", re.I)
            expect(screen).to_contain_text(native_cost, timeout=12000)
            pretty = native_cost.search(screen.inner_text())
            assert pretty, screen.inner_text()
            lease = lab.api(f"{conversations}/terminal")["lease"]
            lab.api(f"{conversations}/terminal/{lease}/input", "POST", {"text": "\x1b"})
            ready()
            btn(pg, "结束终端连接").click()
            expect(btn(pg, "发送")).to_be_visible(timeout=15000)
            metas = [r["meta"] for r in lab.api(conversations)["messages"] if r["role"] == "assistant"]
            after = next(m["reportedTotals"] for m in reversed(metas) if m.get("costLedger", {}).get("checkpoint"))
            assert after["output"] == prior["output"] + 108
            displayed = float(pretty[2]); precision = len(pretty[2].partition(".")[2])
            assert (0 <= after["costUsd"] <= displayed if pretty[1] else abs(after["costUsd"] - displayed) <= 10**-precision + 1e-9)
            expect(meter).not_to_contain_text("API ≈$")
            assert not errors
        finally:
            gate.set()
            br.close()


def test_print_accepts_multiple_verbatim_supplements_in_same_native_run(lab):
    from test_turn_recovery import wait_for

    cid = new(lab, "打印期间补充")
    chat = f"chats/{cid}"
    gate = lab.mock.meter_continue = threading.Event()
    try:
        rid = lab.turn(cid, "LIVE_METER_QA PINE-27")
        wait_for(lambda: (r := lab.api(f"runs/{rid}"))["text"] and r["state"] == "running", 12)
        second = "  RECALL_MARKER native supplemental\n中文  第二行  "
        third = " THIRD-QUEUE "
        assert lab.turn(cid, second) == rid
        assert lab.turn(cid, third) == rid
        rows = lab.api(chat)["messages"]
        assert [(m["text"], m["state"]) for m in rows[-2:]] == [(second, "queued"), (third, "queued")]
        assert len(lab.api("runs")["runs"]) == 1
        assert not any("THIRD-QUEUE" in c["prompt"] for c in lab.mock.calls)
        gate.set()
        done, _ = lab.finish(rid)
        assert done["state"] == "done" and done["meta"]["nativeResults"] == 2
        rows = lab.api(chat)["messages"]
        assert [m["role"] for m in rows] == ["user", "assistant", "user", "user", "assistant"]
        assert [m["text"] for m in rows[2:4]] == [second, third] and all(m["state"] == "done" for m in rows)
        assert "第一段实时计量" in rows[1]["text"] and rows[-1]["text"] == "记得：PINE-27。"
        wire = next(c for c in lab.mock.calls if "THIRD-QUEUE" in c["prompt"])
        assert second in wire["prompt"] and third in wire["prompt"] and "CC Frontstage 定位信息" not in wire["prompt"]
        sid = lab.api(f"{chat}/identity")["id"]
        assert rows[1]["meta"]["nativeSession"] == rows[-1]["meta"]["nativeSession"] == sid
    finally:
        gate.set()


def test_terminal_hidden_send_busy_queue_and_native_prompts(lab):
    cwd = lab.data / "workspace"
    (lab.cfg / ".claude.json").write_text(json.dumps({"hasCompletedOnboarding": True,
        "projects": {cwd.as_posix(): {"hasTrustDialogAccepted": True}}}), "utf-8")
    gate = lab.mock.meter_continue = threading.Event()
    cid = new(lab, "终端原生排队")
    chat = f"chats/{cid}"
    term = chat + "/terminal"
    with sync_playwright() as pw:
        br = browser(pw)
        pg, errors = window(br, lab)
        try:
            btn(pg, "终端原生排队").click()
            btn(pg, "会话详情").click()
            tab = pg.get_by_role("tab", name="原生终端")
            tab.click(); btn(pg, "打开原生终端").click()
            send = btn(pg, "发送到原生终端")
            box = pg.get_by_role("textbox", name="消息", exact=True)
            panel = pg.get_by_role("region", name="原生终端")
            def ready(value="true"):
                expect(send).to_have_attribute("data-terminal-ready", value, timeout=15000)
            ready()
            lease = lab.api(term)["lease"]
            endpoint = f"{term}/{lease}"
            box.fill("LIVE_METER_QA PINE-27"); send.click()
            expect(btn(pg, "停止")).to_be_visible(timeout=15000)
            pg.get_by_role("tab", name="详情", exact=True).click()
            expect(panel).to_have_count(0)
            queued = "RECALL_MARKER 提前发送\n中文第二行"
            box.fill(queued)
            send.click()
            expect(tab).to_have_attribute("aria-selected", "false")
            expect(box).to_have_value("")
            tab.click()
            expect(panel.locator(".xterm-rows")).to_contain_text("Queued", timeout=10000)
            assert not lab.api("runs")["runs"] and lab.api(term)["lease"] == lease
            gate.set()
            expect(pg.locator("article").last.get_by_text("记得：PINE-27。", exact=True)).to_be_visible(timeout=15000)
            assert lab.api(chat)["messages"][-2]["text"] == queued
            ready()
            box.fill("/model"); send.click()
            expect(panel.locator(".xterm-rows")).to_contain_text(re.compile("enter to save", re.I), timeout=10000)
            ready("false")
            box.fill("DO NOT SELECT MODEL"); send.click()
            expect(box).to_have_value("DO NOT SELECT MODEL")
            expect(pg.locator(".toast")).to_contain_text(re.compile("终端在等你确认|先处理右侧终端"))
            lab.api(endpoint + "/input", "POST", {"text": "\x1b"})
            ready()
            box.fill("PERMISSION_QA_WRITE=not-approved.txt"); send.click()
            expect(panel.locator(".xterm-rows")).to_contain_text("Do you want to create", timeout=12500)
            ready("false")
            box.fill("DO NOT APPROVE FILE"); send.click()
            expect(box).to_have_value("DO NOT APPROVE FILE")
            expect(pg.locator(".toast")).to_contain_text(re.compile("终端在等你确认|先处理右侧终端"))
            assert not (cwd / "not-approved.txt").exists()
            assert not any("DO NOT" in c["prompt"] for c in lab.mock.calls)
            lab.api(endpoint + "/input", "POST", {"text": "\x1b"})
            ready()
            btn(pg, "结束终端连接").click()
            expect(btn(pg, "发送")).to_be_visible(timeout=15000)
            assert not errors
        finally:
            gate.set()
            # Release only this fixture's isolated terminal if an assertion failed.
            info = lab.api(term)
            if info.get("lease"):
                lab.api(f"{term}/{info['lease']}/close", "POST", {})
            br.close()


def test_print_browser_can_send_during_foreground_then_stop_only_background_task(lab):
    settings = lab.cfg / "settings.json"
    settings.write_text(json.dumps({**json.loads(settings.read_bytes()), "permissions": {"allow": ["Agent"]}}), "utf-8")
    cid = new(lab, "前后台独立")
    chat = f"chats/{cid}"
    gate = lab.mock.background_continue = threading.Event()
    foreground_gate = lab.mock.meter_continue = threading.Event()
    with sync_playwright() as pw:
        br = browser(pw)
        pg, errors = window(br, lab)
        try:
            btn(pg, "前后台独立").click()
            box = pg.get_by_role("textbox", name="消息", exact=True)
            send = btn(pg, "发送")
            box.fill("INK_BG_AGENT_QA PINE-27"); send.click()
            badge = pg.locator(".backgroundStatus summary")
            expect(badge).to_have_text("后台任务 1 项运行中", timeout=15000)
            expect(pg.locator("article .typing")).to_have_count(0)
            expect(btn(pg, "停止")).to_have_count(0)
            original = lab.api("runs")["runs"][0]["id"]
            box.fill("LIVE_METER_QA next main"); send.click()
            expect(pg.locator("article .typing")).to_have_count(1, timeout=15000)
            expect(btn(pg, "停止")).to_be_visible()
            box.fill("RECALL_MARKER after background stop"); send.click()
            expect(pg.get_by_text("已送至 CLI · 排队中", exact=True)).to_be_visible()
            assert lab.api("runs")["runs"][0]["id"] == original
            badge.click()
            pg.get_by_role("button", name=re.compile("^停止后台任务：")).click()
            expect(badge).to_have_count(0, timeout=12000)
            expect(btn(pg, "停止")).to_be_visible()  # Do not interrupt the blocked foreground fixture.
            foreground_gate.set()
            final, _ = lab.finish(original)
            assert final["state"] == "done"
            assert len(lab.api(chat)["messages"]) >= 6
            expect(pg.get_by_text("第一段实时计量。第二段实时计量。", exact=True)).to_be_visible(timeout=15000)
            # CLI owns scheduling the notification relative to the queued user message.
            replies = [m for m in lab.api(chat)["messages"] if m["role"] == "assistant"]
            assert all(m["state"] == "done" for m in replies)
            assert any(e.get("status") == "已停止" for e in replies[0]["meta"]["activity"]["events"])
            assert any("after background stop" in c["prompt"] for c in lab.mock.calls) and not errors
        finally:
            foreground_gate.set(); gate.set()
            br.close()


def test_image_lightbox_and_sent_thumbnails_survive_restart(lab):
    from test_attachments import PNG
    import base64
    from urllib.error import HTTPError
    from urllib.request import Request, urlopen
    import pytest

    cid = new(lab, "图片区验收")
    unused = new(lab, "没有这张图片")
    binary = base64.b64decode(PNG)
    with sync_playwright() as pw:
        br = browser(pw)
        pg, errors = window(br, lab)
        btn(pg, "图片区验收").click()
        box = pg.get_by_role("textbox", name="消息", exact=True)
        expect(box).to_be_enabled()  # Wait for the selected chat before dispatching a synthetic paste.
        box.evaluate('''(el, b64) => {
          const type = 'image/png', bytes = Uint8Array.from(atob(b64), c => c.charCodeAt(0));
          const clipboardData = new DataTransfer(); clipboardData.items.add(new File([bytes], '粘贴 图.png', {type}));
          el.dispatchEvent(new ClipboardEvent('paste', {clipboardData, bubbles:true, cancelable:true}));
        }''', PNG)
        expect(btn(pg, "预览图片：粘贴 图.png").locator("img")).to_be_visible()
        box.evaluate('''(el, b64) => {
          const type = 'image/png', bytes = Uint8Array.from(atob(b64), c => c.charCodeAt(0));
          const dataTransfer = new DataTransfer(); dataTransfer.items.add(new File([bytes], '拖入 图.png', {type}));
          el.dispatchEvent(new DragEvent('drop', {dataTransfer, bubbles:true, cancelable:true}));
        }''', PNG)
        expect(btn(pg, "预览图片：拖入 图.png").locator("img")).to_be_visible()
        pg.get_by_label("选择图片或文件").set_input_files([
            {"name": "选中图.png", "mimeType": "image/png", "buffer": binary},
            {"name": "普通材料.txt", "mimeType": "text/plain", "buffer": b"preview fixture"},
        ])
        expect(btn(pg, "移除 普通材料.txt")).to_be_visible()
        btn(pg, "预览图片：粘贴 图.png").click()
        viewer = pg.get_by_role("dialog", name="大图预览")
        expect(viewer.get_by_role("img", name="粘贴 图.png")).to_be_visible()
        expect(viewer).to_contain_text("1 / 3")
        pg.keyboard.press("ArrowRight")
        expect(viewer.get_by_role("img", name="拖入 图.png")).to_be_visible()
        btn(viewer, "放大图片").click(); expect(btn(viewer, "重置缩放")).to_have_text("125%")
        pg.keyboard.press("Escape"); expect(viewer).to_have_count(0)
        box.fill("ATTACH_WIRE_QA image history")
        btn(pg, "发送").click()
        expect(pg.get_by_text("已收到原生附件验收请求。", exact=True)).to_be_visible(timeout=17000)
        first = pg.locator("article.fromUser").last
        expect(first.locator(".messageImages button")).to_have_count(3)
        expect(first.get_by_role("button", name="预览图片：选中图.png").locator("img")).to_have_attribute("src", re.compile("^blob:"))
        d = lab.api(f"chats/{cid}")["messages"][0]["meta"]["images"]
        assert len(d) == 3 and len({im["id"] for im in d}) == 1 and "base64" not in repr(d)
        path = f"api/chats/{cid}/images/{d[0]['id']}"
        with pytest.raises(HTTPError) as unauth:
            urlopen(lab.origin + "/" + path, timeout=5)
        assert unauth.value.code == 401
        def get(path):
            return urlopen(Request(lab.origin + "/" + path, headers={"Authorization": "Bearer " + lab.key}), timeout=6)
        with get(path) as got:
            assert got.headers["Content-Type"] == "image/png" and got.read() == binary
        # No bearer in the media URL, and ordinary files are not served by the image endpoint.
        private = lab.data / "workspace" / "not-an-image.txt"
        private.write_text("local non-image fixture", "utf-8")
        with pytest.raises(HTTPError) as wrong_type:
            get(f"api/chats/{cid}/images/local?src=not-an-image.txt")
        assert wrong_type.value.code == 404
        with pytest.raises(HTTPError) as other:
            get(path.replace(cid, unused))
        assert other.value.code == 404
        # Restart the isolated app; neither the staged files nor browser files are needed.
        from test_turn_recovery import wait_for
        wait_for(lambda: not lab.api("runs")["runs"], 12)
        lab.halt(); lab.start()
        pg, second_errors = window(br, lab)
        btn(pg, "图片区验收").click()
        first = pg.locator("article.fromUser").last
        first.get_by_role("button", name="预览图片：拖入 图.png").click()
        viewer = pg.get_by_role("dialog", name="大图预览")
        expect(viewer.get_by_role("img", name="拖入 图.png")).to_be_visible()
        pg.keyboard.press("ArrowLeft")
        expect(viewer.get_by_role("img", name="粘贴 图.png")).to_be_visible()
        assert not list(lab.data.glob("turn-files-*")) and not errors and not second_errors
        br.close()


def test_reply_and_native_read_image_previews_use_same_viewer(lab):
    from test_attachments import PNG
    import base64

    folder = lab.root / "项目 图片测试"; folder.mkdir()
    png = lab.mock.preview_image = base64.b64decode(PNG)
    lab.mock.preview_folder = folder
    (folder / "相对图.png").write_bytes(png)
    (lab.root / "external.png").write_bytes(png)
    settings = lab.cfg / "settings.json"
    settings.write_text(json.dumps({**json.loads(settings.read_bytes()), "permissions": {"allow": ["Bash", "Read"]}}), "utf-8")
    project = lab.api("projects", "POST", {"path": str(folder)})["project"]["id"]
    cid = new(lab, "回复图片验收", project)
    run(lab, cid, "IMAGE_OUTPUT_QA")
    run(lab, cid, "IMAGE_READ_QA")
    content = lab.api(f"chats/{cid}")["messages"]
    assert lab.mock.image_read_on_wire
    assert any(x.get("images") for x in content[-1]["meta"]["activity"]["events"])
    with sync_playwright() as pw:
        br = browser(pw)
        pg, errors = window(br, lab)
        btn(pg, "回复图片验收").click()
        images = pg.locator("article.fromClaude").first
        for name in ("相对路径", "绝对路径", "远程图片", "绝对项目外", "生成图 像.png"):
            thumb = btn(images, "预览图片：" + name)
            thumb.scroll_into_view_if_needed()
            img = thumb.locator("img")
            expect(img).to_be_visible(timeout=12000)
            assert img.evaluate("el => el.complete && el.naturalWidth > 0") or img.evaluate("e => e.decode().then(() => true)")
        remote = btn(images, "预览图片：远程图片").locator("img").get_attribute("src")
        assert remote.startswith("http://127.0.0.1:") and "authorization" not in lab.mock.preview_headers and "referer" not in lab.mock.preview_headers
        btn(images, "预览图片：远程图片").click()
        expect(pg.get_by_role("dialog", name="大图预览").get_by_role("img", name="远程图片")).to_be_visible()
        assert len(pg.context.pages) == 1
        pg.keyboard.press("Escape")
        btn(images, "预览图片：绝对项目外").scroll_into_view_if_needed()
        missing = images.locator(".pathLabel").filter(has_text="越界相对路径")
        expect(missing).to_contain_text("../external.png")
        btn(missing, "复制路径：../external.png").click()
        expect(btn(missing, "复制路径：../external.png")).to_have_attribute("title", "已复制")
        assert pg.evaluate("navigator.clipboard.readText()") == "../external.png"
        btn(images, "预览图片：生成图 像.png").click()
        viewer = pg.get_by_role("dialog", name="大图预览")
        expect(viewer).to_contain_text("生成图 像.png")
        btn(viewer, "关闭图片预览").click()
        read = pg.locator("article.fromClaude").last
        read.locator("details.turnActivity > summary").click()
        btn(read, "预览图片：工具图片").click()
        expect(viewer.get_by_role("img", name="工具图片")).to_be_visible()
        assert not errors
        br.close()


def test_active_print_options_attachments_and_same_resident_worker(lab):
    from test_turn_recovery import wait_for
    from test_attachments import PNG
    import base64

    settings = lab.cfg / "settings.json"
    settings.write_text(json.dumps({**json.loads(settings.read_bytes()), "permissions": {"allow": ["Agent"]}}), "utf-8")
    cid = new(lab, "常驻后台设置")
    chat = f"chats/{cid}"
    child_gate = lab.mock.background_continue = threading.Event()
    text_gate = lab.mock.meter_continue = threading.Event()
    with sync_playwright() as pw:
        br = browser(pw); pg, errors = window(br, lab)
        try:
            btn(pg, "常驻后台设置").click()
            box = pg.get_by_role("textbox", name="消息", exact=True)
            box.fill("INK_BG_AGENT_QA PINE-27"); btn(pg, "发送").click()
            badge = pg.locator(".backgroundStatus summary")
            expect(badge).to_have_text("后台任务 1 项运行中", timeout=16000)
            rid, = [r["id"] for r in lab.api("runs")["runs"] if r["chat"] == cid]
            # On purpose stay in the background phase for longer than the idle EOF interval.
            assert not child_gate.wait(4.1)
            assert lab.api(f"runs/{rid}")["phase"] == "background"
            expect(pg.get_by_label("模型", exact=True)).to_be_enabled()
            expect(pg.get_by_label("思考深度", exact=True)).to_be_enabled()
            expect(pg.get_by_label("工具权限", exact=True)).to_be_enabled()
            pg.get_by_label("模型", exact=True).select_option("sonnet")
            expect(pg.locator(".composerOptionNote")).to_contain_text("模型将在下一次模型请求生效")
            pg.get_by_label("思考深度", exact=True).select_option("max")
            expect(pg.locator(".composerOptionNote")).to_contain_text("思考深度将在下一次模型请求生效")
            pg.get_by_label("工具权限", exact=True).select_option("plan")
            expect(pg.locator(".composerOptionNote")).to_contain_text("已将权限交给当前 CLI")
            assert lab.api(chat)["access"] == "plan"
            box.fill("LIVE_METER_QA next model"); btn(pg, "发送").click()
            live_reply = pg.locator("article.fromClaude").filter(has_text="第一段实时计量。")
            expect(live_reply).to_be_visible(timeout=14000)
            uid = pg.locator("article.fromUser").last.get_attribute("data-message-id")
            assert uid
            expect(live_reply).to_have_attribute("data-reply-for", uid)
            expect(live_reply.locator("xpath=preceding-sibling::article[1]")).to_have_attribute("data-message-id", uid)
            expect(live_reply.locator(".typing")).to_have_text("正在生成")
            expect(live_reply.get_by_role("group", name="此回复用量")).to_contain_text("API ≈$")
            assert lab.api(f"runs/{rid}")["meta"]["replyTo"] == uid
            model_wire = next(c for c in lab.mock.calls if "next model" in c["prompt"])
            assert "sonnet" in model_wire["model"] and model_wire["effort"] == "max"
            assert "model" not in json.loads(settings.read_bytes())  # stream-json: session only
            assert lab.api(f"runs/{rid}")["meta"]["access"] == "plan"
            expect(btn(pg, "添加材料")).to_be_enabled()
            pg.get_by_label("选择图片或文件").set_input_files({"name":"运行期间.png", "mimeType":"image/png", "buffer":base64.b64decode(PNG)})
            box.fill("ATTACH_WIRE_QA queued with image"); btn(pg, "发送").click()
            expect(pg.get_by_text("已送至 CLI · 排队中", exact=True)).to_be_visible()
            assert lab.api(f"runs/{rid}")["id"] == rid
            text_gate.set()
            expect(pg.get_by_text("已收到原生附件验收请求。", exact=True)).to_be_visible(timeout=16000)
            assert any(c.get("attachment_types") == ["image/png"] for c in lab.mock.calls)
            expect(pg.locator("article.fromUser").last.get_by_role("button", name="预览图片：运行期间.png")).to_be_visible()
            assert len(lab.api("runs")["runs"]) == 1 and lab.api(f"runs/{rid}")["phase"] == "background"
            child_gate.set()
            result,_ = lab.finish(rid)
            assert result["state"] == "done" and result["meta"]["nativeResults"] >= 3
            saved = lab.api(chat)["messages"]
            pos = next(i for i, row in enumerate(saved) if row["id"] == uid)
            assert saved[pos + 1]["meta"]["replyTo"] == uid
            assert "第二段实时计量。" in saved[pos + 1]["text"]
            pg.reload()
            expect(live_reply).to_have_attribute("data-reply-for", uid)
            assert not errors
        finally:
            child_gate.set(); text_gate.set(); br.close()


def test_terminal_live_controls_and_saved_attachment_preview(lab):
    from test_attachments import PNG
    import base64

    cwd = lab.data / "workspace"
    lab.mock.fixture_root = lab.data
    (lab.cfg / ".claude.json").write_text(json.dumps({"hasCompletedOnboarding": True,
        "projects": {cwd.as_posix(): {"hasTrustDialogAccepted": True}}}), "utf-8")
    settings = lab.cfg / "settings.json"
    original = settings.read_bytes()
    gate = lab.mock.meter_continue = threading.Event()
    cid = new(lab, "终端选项和图片")
    term = f"chats/{cid}/terminal"
    with sync_playwright() as pw:
        br = browser(pw); pg, errors = window(br, lab)
        try:
            btn(pg, "终端选项和图片").click(); btn(pg, "会话详情").click()
            pg.get_by_role("tab", name="原生终端").click(); btn(pg, "打开原生终端").click()
            send = btn(pg, "发送到原生终端")
            box = pg.get_by_role("textbox", name="消息", exact=True)
            expect(send).to_have_attribute("data-terminal-ready", "true", timeout=16000)
            lease = lab.api(term)["lease"]
            box.fill("LIVE_METER_QA PINE-27"); send.click()
            expect(btn(pg, "停止")).to_be_visible(timeout=12000)
            from test_turn_recovery import wait_for
            wait_for(lambda: any("LIVE_METER_QA" in call["prompt"] for call in lab.mock.calls), 12)
            pg.get_by_label("模型", exact=True).select_option("sonnet")
            expect(pg.locator(".composerOptionNote")).to_contain_text("本轮结束后生效")
            pg.get_by_label("思考深度", exact=True).select_option("max")
            pg.get_by_label("工具权限", exact=True).select_option("acceptEdits")
            pg.get_by_label("选择图片或文件").set_input_files({"name": "终端 队列图.png", "mimeType": "image/png", "buffer": base64.b64decode(PNG)})
            box.fill("ATTACH_WIRE_QA terminal native image"); send.click()
            expect(pg.get_by_text("终端重连后发送这条消息。",exact=False)).to_be_visible()
            expect(box).to_have_value("ATTACH_WIRE_QA terminal native image")
            assert lab.api(term)["lease"] == lease and not lab.api("runs")["runs"]
            assert not any("terminal native image" in c["prompt"] for c in lab.mock.calls)
            gate.set()
            expect(pg.locator("article.fromClaude").last.get_by_text("已收到原生附件验收请求。", exact=True)).to_be_visible(timeout=17000)
            thumb = btn(pg.locator("article.fromUser").last, "预览图片：终端 队列图.png")
            thumb.click()
            viewer = pg.get_by_role("dialog", name="大图预览")
            expect(viewer.get_by_role("img", name="终端 队列图.png")).to_be_visible()
            pg.keyboard.press("Escape")
            queued = next(c for c in lab.mock.calls if "terminal native image" in c["prompt"] and c.get("attachment_types") == ["image/png"])
            assert "sonnet" in queued["model"] and queued["effort"] == "max"
            expect(box).to_have_value("")
            assert lab.api(term)["lease"] != lease and settings.read_bytes() == original
            assert sum(c.get("attachment_types") == ["image/png"] for c in lab.mock.calls if "terminal native image" in c["prompt"]) == 1
            box.fill("PERMISSION_QA_WRITE=next-permission.txt"); send.click()
            wait_for(lambda: (cwd / "next-permission.txt").exists(), 15)
            expect(pg.get_by_text("终端在等你确认", exact=False)).to_have_count(0)
            wait_for(lambda: lab.api(term)["status"] == "idle", 12)
            box.fill("RECALL_MARKER after idle"); send.click()
            expect(pg.locator("article.fromClaude").last).to_contain_text("记得：PINE-27。", timeout=15000)
            fresh = next(c for c in lab.mock.calls if c["prompt"].endswith("RECALL_MARKER after idle") and c["tools"])
            assert "sonnet" in fresh["model"] and fresh["effort"] == "max"
            assert settings.read_bytes() == original
            wait_for(lambda: lab.api(term)["status"] == "idle", 12)
            expect(btn(pg, "停止")).to_have_count(0)
            btn(pg, "结束终端连接").click()
            expect(btn(pg, "发送")).to_be_visible(timeout=15000)
            btn(pg, "预览图片：终端 队列图.png").click()
            expect(viewer.get_by_role("img", name="终端 队列图.png")).to_be_visible()
            assert not errors
        finally:
            gate.set()
            info = lab.api(term)
            if info.get("lease"):
                lab.api(f"{term}/{info['lease']}/close", "POST", {})
            br.close()


import pytest


@pytest.mark.parametrize("count", [1, 2])
def test_print_supplement_moves_live_reply_below_its_last_native_input(lab, count):
    from test_turn_recovery import wait_for

    cid = new(lab, "补充实时反馈")
    chat = f"chats/{cid}"
    first_gate = lab.mock.meter_continue = threading.Event()
    next_gate = lab.mock.followup_continue = threading.Event()
    with sync_playwright() as pw:
        br = browser(pw); pg, errors = window(br, lab)
        try:
            btn(pg, "补充实时反馈").click()
            box = pg.get_by_role("textbox", name="消息", exact=True)
            box.fill("LIVE_METER_QA PINE-27")
            btn(pg, "发送").click()
            user_rows = pg.locator("article.fromUser")
            replies = pg.locator("article.fromClaude")
            expect(replies.first).to_contain_text("第一段实时计量。", timeout=17000)
            rid = lab.api("runs")["runs"][0]["id"]
            messages = ["LIVE_FEEDBACK_QA 属于补充回复", "同一个原生回合的第二条  " ][:count]
            for i, prompt in enumerate(messages):
                box.fill(prompt); btn(pg, "发送").click()
                expect(user_rows).to_have_count(i + 2)
                expect(user_rows.last).to_contain_text("已送至 CLI · 排队中")
            expect(replies).to_have_count(1)
            first_gate.set()
            expect(replies).to_have_count(2, timeout=12000)
            last = replies.last
            expect(last).to_contain_text("这是补充轮实时正文。", timeout=12000)
            expect(last.locator(".typing")).to_have_text("正在生成")
            expect(last.locator(".turnActivity summary")).to_contain_text("CLI 活动")
            expect(replies.first.locator(".typing")).to_have_count(0)
            last_user_id = user_rows.last.get_attribute("data-message-id")
            assert last_user_id
            expect(last).to_have_attribute("data-reply-for", last_user_id)
            expect(last.locator("xpath=preceding-sibling::article[1]")).to_have_attribute("data-message-id", last_user_id)
            assert lab.api(f"runs/{rid}")["meta"]["replyTo"] == last_user_id
            expect(pg.get_by_label("会话用量")).to_contain_text("API ≈$")
            receipt = last.get_by_role("group", name="此回复用量")
            expect(receipt).to_contain_text("API ≈$")
            expect(receipt).to_contain_text("tok/s")
            expect(receipt).to_contain_text("缓存命中")
            first_meta = lab.api(chat)["messages"][1]["meta"]
            expect(replies.first.get_by_role("group", name="此回复用量")).to_contain_text(f"API ${first_meta['replyCostUsd']:g}")
            if count == 2:
                expect(user_rows.nth(1)).to_contain_text("已合并到下一轮")
            next_gate.set()
            final, _ = lab.finish(rid)
            assert final["state"] == "done"
            original = lab.api(chat)["messages"]
            assert [m["role"] for m in original] == ["user", "assistant", *(["user"] * count), "assistant"]
            assert [m["text"] for m in original[2:-1]] == messages
            assert original[-1]["meta"]["replyTo"] == original[-2]["id"] and original[-1]["text"] == "这是补充轮实时正文。补充轮已完成。"
            if count == 2:
                assert original[2]["meta"]["mergedInto"] == original[3]["id"]
            pg.reload()
            expect(replies.last).to_have_attribute("data-reply-for", last_user_id)
            expect(replies.last).to_contain_text("补充轮已完成。")
            last_meta = original[-1]["meta"]
            total = last_meta["reportedTotals"]["costUsd"]
            assert last_meta["replyCostUsd"] == round(total - first_meta["reportedTotals"]["costUsd"], 9)
            expect(receipt).to_contain_text(f"API ${last_meta['replyCostUsd']:g}")
            expect(pg.get_by_label("会话用量")).to_contain_text(f"API ${total:g}")
            assert [m["id"] for m in lab.api(chat)["messages"]] == [m["id"] for m in original] and not errors
        finally:
            first_gate.set(); next_gate.set(); br.close()


def test_terminal_native_queue_keeps_two_user_messages_and_one_group_reply(lab):
    cwd = lab.data / "workspace"
    (lab.cfg / ".claude.json").write_text(json.dumps({"hasCompletedOnboarding": True,
        "projects": {cwd.as_posix(): {"hasTrustDialogAccepted": True}}}), "utf-8")
    cid = new(lab, "原生队列归属")
    chat = f"chats/{cid}"
    term = chat + "/terminal"
    gate = lab.mock.meter_continue = threading.Event()
    with sync_playwright() as pw:
        br = browser(pw); pg, errors = window(br, lab)
        try:
            btn(pg, "原生队列归属").click(); btn(pg, "会话详情").click()
            pg.get_by_role("tab", name="原生终端").click(); btn(pg, "打开原生终端").click()
            send = btn(pg, "发送到原生终端")
            expect(send).to_have_attribute("data-terminal-ready", "true", timeout=15000)
            box = pg.get_by_role("textbox", name="消息", exact=True)
            users = pg.locator("article.fromUser")
            replies = pg.locator("article.fromClaude")
            box.fill("LIVE_METER_QA PINE-27"); send.click()
            expect(btn(pg, "停止")).to_be_visible(timeout=14000)
            # The Stop button can appear before the CLI has consumed the first paste.
            # Exercise the native *working* queue, not a second write to an unready editor.
            from test_turn_recovery import wait_for
            wait_for(lambda: any(c["tools"] and "LIVE_METER_QA" in c["prompt"] for c in lab.mock.calls), 12)
            for i, text in enumerate(("RECALL_MARKER 补充甲", "同一组的补充乙")):
                box.fill(text); send.click()
                expect(users).to_have_count(i + 2, timeout=12000)
                expect(users.last).to_contain_text("已送至 CLI · 排队中")
            last = users.last.get_attribute("data-message-id")
            assert last
            expect(replies).to_have_count(1)
            gate.set()
            expect(replies).to_have_count(2, timeout=17000)
            expect(replies.last.locator(".md")).to_contain_text("记得：PINE-27。", timeout=14000)
            expect(users.nth(1)).to_contain_text("已合并到下一轮")
            expect(users.last).to_have_attribute("data-message-id", last)
            expect(replies.last).to_have_attribute("data-reply-for", last)
            expect(replies.last.locator("xpath=preceding-sibling::article[1]")).to_have_attribute("data-message-id", last)
            expect(replies.last.locator(".typing")).to_have_count(0)
            expect(replies.last.get_by_role("group", name="此回复用量")).to_contain_text("API ≈$")
            rows = lab.api(chat)["messages"]
            assert [m["role"] for m in rows] == ["user", "assistant", "user", "user", "assistant"]
            assert rows[2]["meta"]["mergedInto"] == rows[3]["id"] and rows[3]["id"] == rows[-1]["meta"]["replyTo"]
            btn(pg, "结束终端连接").click()
            expect(btn(pg, "发送")).to_be_visible(timeout=15000)
            pg.reload()
            expect(replies.last).to_have_attribute("data-reply-for", last)
            last_meta = lab.api(chat)["messages"][-1]["meta"]
            # Closing publishes a session-wide terminal cost-state, not a
            # single reply cost. The receipts remain individual estimates.
            assert last_meta["replyCostUsd"] is None
            expect(replies.last.get_by_role("group", name="此回复用量")).to_contain_text(f"API ≈${last_meta['replyEstimatedCostUsd']:g}")
            expect(pg.get_by_label("会话用量")).to_contain_text(f"API ${last_meta['reportedTotals']['costUsd']:g}")
            expect(replies.first.get_by_role("group", name="此回复用量")).to_contain_text("API ≈$")
            assert not errors
        finally:
            gate.set()
            info = lab.api(term)
            if info.get("lease"):
                lab.api(f"{term}/{info['lease']}/close", "POST", {})
            br.close()
