"""Isolated Chromium/official CLI layout checks for the shell and both dock states."""
import json
import os
import re
import sqlite3
import uuid
from pathlib import Path

import pytest
from playwright.sync_api import expect, sync_playwright
from test_dsh_browser import browser, btn
from test_dsh_sessions import lab, new


CASES = [
    (1920, 1080, 1, 1, False, "", "full"),
    (1366, 800, 1, 1, False, "open", "full|short"),
    (1100, 800, 1, 1, False, "open", "short"),
    (900, 600, 1, 1, False, "", "short"),
    (720, 600, 1, 1, True, "", "full"),
    (1366, 1080, 1.25, 1.25, True, "open", "icons"),
    (1100, 800, 1.5, 1.1, False, "full", "short|icons"),
    (900, 600, 2, 1.25, False, "", "more"),
    (720, 600, 2, 1.25, True, "", "more"),
]


def fit(locator):
    rect = locator.bounding_box()
    w, h = locator.page.evaluate("[innerWidth, innerHeight]")
    assert rect and rect['width'] > 0 and rect['height'] > 0
    assert -1 <= rect['x'] and rect['x'] + rect['width'] <= w + 1, (rect, w, h)
    assert -1 <= rect['y'] and rect['y'] + rect['height'] <= h + 1, (rect, w, h)
    return rect


def seed_layout(lab, cid):
    text = ("正文不会挤出聊天区。\n\n```text\n" + "sample_column " * 30 + "\n```\n\n"
            + "|" + " 宽表格标题 |" * 18 + "\n|" + " --- |" * 18 + "\n|" + " 内容 |" * 18)
    usage = {'input': 130000, 'output': 63, 'cacheRead': 110000, 'liveMs': 1141, 'durationMs': 1141,
             'contextModel': 'claude-opus-5-5', 'contextUsed': 240000, 'contextWindow': 1000000,
             'estimatedCostUsd': 2.34, 'activity': {'events': [{'id': 'offline-only', 'kind': 'tool', 'label': '读取验收材料'}]}}
    with sqlite3.connect(lab.data / "history.sqlite3") as db:
        for index in range(12):
            for role, body in [("user", f"验收轮次 {index}"), ("assistant", text)]:
                db.execute("insert into messages(id,chat,role,text,files,state,note,created,meta) values(?,?,?,?,?,?,?,?,?)",
                           (str(uuid.uuid4()), cid, role, body, '[]', 'done', '', 1796852340000 + index, json.dumps(usage if role == 'assistant' else {})))


def test_composer_modes_are_reachable_and_non_overlapping_at_dpi_equivalents(lab):
    cwd = lab.root / '超长项目名称用于窄栏布局测试'; cwd.mkdir()
    pid = lab.api('projects', 'POST', {'path': str(cwd)})['project']['id']
    cid = new(lab, '会话标题用于检查缩放后显示位置', pid)
    seed_layout(lab, cid)
    with sync_playwright() as pw:
        br = browser(pw)
        try:
            for w, h, dpi, zoom, collapsed, details, expected in CASES:
                vp = {'width': round(w / dpi / zoom), 'height': round(h / dpi / zoom)}
                ctx = br.new_context(viewport=vp, device_scale_factor=dpi * zoom, locale='zh-CN', reduced_motion='reduce')
                pg = ctx.new_page(); errors = []
                pg.on('pageerror', lambda e: errors.append(str(e)))
                items = {'inkharbor-chat': cid, 'inkharbor-project': pid, 'inkharbor-dsh-rail': json.dumps(collapsed),
                         'inkharbor-dsh-views': json.dumps({cid: {'details': details}})}
                pg.add_init_script('for(const [k,v] of Object.entries(' + json.dumps(items) + '))sessionStorage.setItem(k,v);')
                pg.route('**/api/models', lambda r: r.fulfill(json={'models': {'default': 'claude-opus-5-5', 'opus': 'claude-opus-5-5', 'sonnet': 'claude-sonnet-5-5'}}))
                pg.goto(lab.origin + '/#key=' + lab.key)
                expect(pg.locator('.crumb b')).to_have_text('会话标题用于检查缩放后显示位置')
                assert pg.evaluate('document.documentElement.scrollWidth === innerWidth')
                fit(pg.locator('.righthead'))
                if details:
                    panel = pg.get_by_label('会话详情面板')
                    expect(panel).to_be_visible()
                    fit(panel); fit(panel.get_by_role('tab', name='原生终端'))
                    assert panel.evaluate("""(el) => {const r = el.getBoundingClientRect();
                      return el.contains(document.elementFromPoint(r.left + 9, r.top + 65));}""")
                    if details == 'full':
                        btn(panel, '退出全屏详情').click(); expect(btn(panel, '全屏查看详情')).to_be_visible()
                    if details == 'full' or not pg.locator('.dshDetailsResize').is_visible():
                        btn(panel, '关闭会话详情').click()
                tools = pg.locator('.composetools'); expect(tools).to_be_visible()
                pg.get_by_role('textbox', name='消息', exact=True).fill('保留这段草稿')
                expect(tools).to_have_attribute('data-layout', re.compile('^(?:'+expected+')$'))
                touchables = tools.locator('.toolsleft > :is(button,label), .composerSendActions button')
                bounds = [fit(item) for item in touchables.all()]
                assert all(a['x'] + a['width'] <= b['x'] + 1 for a, b in zip(bounds, bounds[1:])), (vp, bounds)
                assert all(abs(a['y'] + a['height']/2 - b['y'] - b['height']/2) < 3 for a, b in zip(bounds, bounds[1:])), bounds
                with pg.expect_file_chooser() as chosen:
                    btn(pg, '添加材料').click()
                chosen.value.set_files({'name': '尺寸验收.txt', 'mimeType': 'text/plain', 'buffer': b'isolated'})
                expect(btn(pg, '移除 尺寸验收.txt')).to_be_visible()
                btn(pg, '移除 尺寸验收.txt').click()
                more = btn(pg, '更多输入选项')
                overflow = more.is_visible()
                if overflow:
                    more.click(); fit(pg.get_by_role('dialog', name='更多输入选项'))
                paste = btn(pg, '粘贴剪贴板中的文件')
                if paste.is_visible():
                    pg.route('**/api/attachments/paste', lambda r: r.fulfill(json={'files': []}))
                    with pg.expect_request(lambda r: r.url.endswith('/api/attachments/paste')):
                        paste.click()
                    if overflow:
                        more.click()
                for selector, value in [('模型', 'opus'), ('思考深度', 'high'), ('工具权限', 'plan')]:
                    field = pg.get_by_role('combobox', name=selector, exact=True)
                    expect(field).to_be_enabled(); fit(field)
                    field.select_option(value); expect(field).to_have_value(value)
                if overflow:
                    pg.keyboard.press('Escape'); expect(more).to_be_focused()
                meter = pg.get_by_label('会话用量'); fit(meter)
                btn(meter, '用量明细').click()
                usage = pg.get_by_label('用量明细面板'); expect(usage).to_contain_text('缓存命中'); fit(usage)
                btn(meter, '用量明细').click()
                pg.get_by_role('textbox', name='消息', exact=True).fill('/')
                menu = pg.get_by_role('listbox', name='斜杠命令'); expect(menu).to_be_visible(); fit(menu)
                pg.keyboard.press('Escape'); expect(menu).to_have_count(0)
                assert not errors, (vp, errors)
                ctx.close()
        finally:
            br.close()


@pytest.mark.parametrize('theme', ['light', 'dark'])
def test_native_scroll_thumb_and_turn_rail_are_drag_targets_not_overlays(lab, theme):
    cid = new(lab, '长正文和可拖动滚动条')
    seed_layout(lab, cid)
    for i in range(32): new(lab, f'列表验收 {i}')
    with sync_playwright() as pw:
        # Playwright supplies --hide-scrollbars in some headless builds; native drag needs real chrome.
        br = pw.chromium.launch(channel='msedge' if os.name == 'nt' else 'chromium', headless=True,
                               ignore_default_args=['--hide-scrollbars'])
        ctx = br.new_context(viewport={'width': 1366, 'height': 800}, color_scheme=theme)
        pg = ctx.new_page(); pg.goto(lab.origin + '/#key=' + lab.key)
        btn(pg, '长正文和可拖动滚动条').click()
        stream = pg.locator('.stream'); stream.evaluate('(el) => el.scrollTop = 0'); pg.wait_for_timeout(80)
        box = fit(stream)
        bars = stream.evaluate('''(el) => { const thumb = getComputedStyle(el, '::-webkit-scrollbar-thumb');
            return [getComputedStyle(el, '::-webkit-scrollbar').width, thumb.minHeight, thumb.backgroundColor, el.offsetWidth - el.clientWidth]; }''')
        assert bars[:2] == ['11px', '40px'] and bars[3] >= 11, bars
        x, y = box['x'] + box['width'] - 5, box['y'] + 14
        pg.mouse.move(x, y); pg.mouse.down(); pg.mouse.move(x, y + 96, steps=8); pg.mouse.up()
        assert stream.evaluate('(el) => el.scrollTop') > 100
        assert pg.evaluate("document.body.hasAttribute('data-ds-dark-theme')") == (theme == 'dark')
        rail = pg.locator('.dshTurnRail'); first = rail.get_by_role('button').first
        assert first.bounding_box()['height'] >= 23 and first.bounding_box()['width'] >= 26
        assert first.bounding_box()['x'] + first.bounding_box()['width'] <= pg.locator('.messagegroup').bounding_box()['x']
        first.click(); expect(rail.get_by_role('button').first).to_have_attribute('aria-current', 'location')
        for scroller in pg.locator('.fromClaude .mdTableScroll, .fromClaude .md pre').all()[:2]:
            assert scroller.evaluate('(el) => el.scrollWidth > el.clientWidth')
            scroller.evaluate('(el) => el.scrollLeft = 92')
            assert scroller.evaluate('(el) => el.scrollLeft') > 0
        expect(pg.locator('.dshHistory')).to_be_visible()
        assert pg.locator('.dshHistory').evaluate("(el) => getComputedStyle(el, '::-webkit-scrollbar').width") == '11px'
        pg.get_by_role('tab', name='轨迹', exact=True).click()
        assert pg.locator('.dshTrajectory').evaluate("(el) => getComputedStyle(el, '::-webkit-scrollbar').width") == '11px'
        br.close()


def test_turn_rail_follows_a_200_turn_transcript_and_reaches_both_ends(lab):
    from test_reference_browser import add_rows

    cid = new(lab, "200 轮项目排查")
    rows = [(str(uuid.uuid4()), role, text) for i in range(1, 201) for role, text in [
        ("user", f"问题 {i:03d}：请核对这一项的处理结果。"),
        ("assistant", f"已核对第 {i:03d} 项。\n\n保留原始数据，继续检查下一项。"),
    ]]
    add_rows(lab, cid, rows)
    with sync_playwright() as pw:
        br = pw.chromium.launch(channel="msedge" if os.name == "nt" else "chromium", headless=True,
                               ignore_default_args=["--hide-scrollbars"])
        pg = br.new_page(viewport={"width": 1200, "height": 800}, reduced_motion="reduce")
        pg.goto(lab.origin + "/#key=" + lab.key)
        btn(pg, "200 轮项目排查").click()
        nav = pg.get_by_role("navigation", name="回合导航")
        rail = nav.locator("[data-more-before]")
        marks = nav.get_by_role("button")
        expect(marks).to_have_count(200)
        stream = pg.locator(".stream")

        def visible(index):
            mark = marks.nth(index)
            expect(mark).to_have_attribute("aria-current", "location")
            expect(mark).to_be_in_viewport(ratio=.95)
            return mark

        def shot(name):
            if folder := os.getenv("INKHARBOR_DSH_SHOTS"):
                pg.screenshot(path=str(Path(folder) / f"回合导航-200轮-{name}.png"))

        visible(199)
        expect(rail).to_have_attribute("data-more-after", "false")
        expect(rail).to_have_attribute("data-more-before", "true")
        shot("底部")
        stream.evaluate("el => el.scrollTop = 0")
        visible(0)
        expect(rail).to_have_attribute("data-more-before", "false")
        expect(rail).to_have_attribute("data-more-after", "true")
        shot("顶部")
        stream.evaluate("(el, id) => {const row = el.querySelector(`[data-message-id='${id}']`); el.scrollTop += row.getBoundingClientRect().top - el.getBoundingClientRect().top - 12;}", rows[198][0])
        middle = visible(99)
        expect(rail).to_have_attribute("data-more-before", "true")
        expect(rail).to_have_attribute("data-more-after", "true")
        middle.hover()
        expect(nav).to_contain_text("已核对第 100 项")
        shot("中部")
        middle.focus()
        middle.press("End")
        expect(marks.last).to_be_focused()
        marks.last.press("Enter")
        visible(199)
        marks.last.focus()
        marks.last.press("Home")
        expect(marks.first).to_be_focused()
        marks.first.press("Enter")
        visible(0)
        # The rail can also browse without moving the transcript.
        rail.evaluate("el => el.scrollTop = 174 * 24")
        marks.nth(178).click()
        visible(178)
        pg.set_viewport_size({"width": 430, "height": 780})
        visible(178)
        assert not lab.mock.calls
        br.close()


@pytest.mark.parametrize("theme", ["light", "dark"])
def test_desktop_titlebar_reserves_caption_and_keeps_actions_reachable(lab, theme):
    with sync_playwright() as pw:
        browser = pw.chromium.launch(channel="msedge", headless=True)
        pg = browser.new_page(color_scheme=theme, locale="zh-CN")
        def desktop_health(route):
            response = route.fetch(); body = response.json(); body["desktop"] = True
            route.fulfill(response=response, json=body)
        pg.route("**/api/health", desktop_health)
        pg.add_init_script("""let receive;
          window.chrome ??= {};
          window.chrome.webview = {
            addEventListener: (_, fn) => receive = fn,
            removeEventListener: () => {}, postMessage: msg => {
                if (msg === 'ready') receive({data:'frame:1:0:1'});
                else window.lastFrameCommand=msg;
            }
          };
          window.frameQA = (z,a) => receive({data:`frame:${z}:0:${a}`});
        """)
        pg.goto(lab.origin + "/#key=" + lab.key)
        bar = pg.get_by_role("banner",name="CC Frontstage 标题栏")
        expect(bar).to_be_visible()
        for width, height, dpi, zoom in [(720,600,1,1),(900,600,1.25,1),(1100,800,1.5,1.25),
                (1366,800,1,1),(1920,1080,2,1),(720,600,1,2),(900,600,1,1.5)]:
            pg.set_viewport_size({"width": int(width/(dpi*zoom)),"height":int(height/(dpi*zoom))})
            pg.evaluate("z=>window.frameQA(z,0)",zoom)
            expect(bar).to_have_attribute("data-active","false")
            expect(pg.locator(".desktopFrame .brand")).to_have_count(0)  # one brand, one title row
            assert bar.evaluate("""(bar)=>{
              const row=bar.getBoundingClientRect(), w=parseFloat(getComputedStyle(bar).paddingRight);
              const buttons=[...bar.querySelectorAll(':scope .crumb button,:scope .righthead button')].map(n=>n.getBoundingClientRect()).filter(r=>r.width&&r.height);
              return buttons.every((b,i)=>b.left>=row.left&&b.right<=row.right-w+1&&
                  b.top>=row.top-1&&b.bottom<=row.bottom+1&&buttons.slice(i+1).every(c=>b.right<=c.left+.5));
            }"""), (width,height,dpi,zoom)
            projects = bar.get_by_role("button",name="切换项目")
            projects.click()
            expect(pg.get_by_role("dialog", name="项目文件夹")).to_be_visible()
            pg.get_by_role("button",name="关闭弹窗").click()
            bar.get_by_role("button",name="打开侧栏").click()
            bar.get_by_role("button",name="打开侧栏").click()
        bar.get_by_role("button",name="最大化窗口").focus()
        pg.keyboard.press("Enter")
        assert pg.evaluate("window.lastFrameCommand") == "frame:toggle"
        browser.close()
