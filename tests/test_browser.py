import os, pathlib, sys, time
import pytest
from playwright.sync_api import sync_playwright, expect
from offline_lab import Lab

ROOT = pathlib.Path(__file__).resolve().parents[1]


def test_browser_workflows(tmp_path):
    lab = Lab(tmp_path, os.getenv("INKHARBOR_TEST_EXE"))
    try:
        with sync_playwright() as pw:
            browser = pw.chromium.launch(
                channel="msedge" if os.name == "nt" else "chromium",
                headless=True,
                args=["--disable-background-networking", "--no-first-run"],
            )
            ct = browser.new_context(
                viewport={"width": 1366, "height": 844},
                locale="zh-CN",
                accept_downloads=True,
                permissions=["clipboard-read", "clipboard-write"],
            )
            pg = ct.new_page()
            errors = []
            pg.on("pageerror", lambda ex: errors.append(str(ex)))
            origin = lab.origin
            requests = []
            pg.on("request", lambda r: requests.append(r.url))
            url = origin + "/#key=" + lab.key
            pg.goto(url)
            expect(
                pg.get_by_role("heading", name="今天，想从哪里开始？")
            ).to_be_visible()
            expect(pg.get_by_role("button", name="CLI 已就绪")).to_be_visible()
            route_hint = pg.get_by_role("button", name="查看当前 CLI 连接", exact=True)
            expect(route_hint).to_contain_text("示例供应商")
            route_hint.click()
            expect(pg.get_by_role("dialog", name="连接与设置")).to_be_visible()
            pg.get_by_role("button", name="关闭弹窗").click()
            assert "#key=" not in pg.url
            screenshots = os.getenv("INKHARBOR_QA_DIR")
            if screenshots:
                pg.screenshot(path=str(pathlib.Path(screenshots) / "home.png"))
            pg.get_by_role("button", name="帮我写一段文字", exact=False).click()
            box = pg.get_by_role("textbox", name="消息", exact=True)
            expect(box).to_have_value("请帮我起草一段文字。用途是：")
            box.fill("请记住 PINE-27")
            box.press("Enter")
            expect(
                pg.get_by_text("收到。这里是本机验收回复，不消耗线上额度。", exact=True)
            ).to_be_visible(timeout=25000)
            expect(pg.get_by_role("button", name="复制回答")).to_be_visible()
            pg.get_by_role("button", name="复制回答").click()
            assert "本机验收回复" in pg.evaluate("navigator.clipboard.readText()")
            box.fill("RECALL_MARKER")
            pg.get_by_role("button", name="发送", exact=True).click()
            expect(pg.get_by_text("记得：PINE-27。")).to_be_visible(timeout=18000)
            expect(pg.get_by_role("button", name="停止", exact=True)).to_have_count(
                0, timeout=15000
            )
            pg.get_by_role("button", name="对话选项").click()
            pg.get_by_role("menuitem", name="重命名", exact=True).click()
            pg.get_by_role("textbox", name="对话标题").fill("样本验收")
            pg.get_by_role("button", name="保存标题").click()
            expect(pg.locator(".crumb b")).to_have_text("样本验收")
            pg.get_by_role("button", name="对话选项").click()
            with pg.expect_download() as d:
                pg.get_by_role("menuitem", name="导出 Markdown").click()
            assert d.value.suggested_filename == "样本验收.md"
            q = tmp_path / "export.md"
            d.value.save_as(q)
            assert "记得：PINE-27。" in q.read_text("utf-8-sig")
            pg.reload()
            expect(pg.locator(".crumb b")).to_have_text("样本验收")
            expect(pg.get_by_text("记得：PINE-27。")).to_be_visible()
            pg.get_by_role("button", name="新建对话", exact=True).click()
            pg.get_by_role("textbox", name="搜索对话").fill("别的词")
            expect(pg.get_by_text("没有匹配的对话")).to_be_visible()
            pg.get_by_role("textbox", name="搜索对话").fill("")
            pg.get_by_label("选择图片或文件").set_input_files(
                {
                    "name": "资料.md",
                    "mimeType": "text/markdown",
                    "buffer": "南山样本".encode(),
                }
            )
            expect(pg.get_by_role("button", name="移除 资料.md")).to_be_visible()
            expect(pg.get_by_role("button", name="发送", exact=True)).to_be_disabled()
            expect(box).to_have_accessible_description(
                "请先输入消息；附件不会单独发送。"
            )
            before_upload = len(lab.mock.calls)
            chats_before = len(lab.api("chats")["chats"])
            box.fill("　 ")
            box.press("Enter")
            expect(pg.get_by_role("status")).to_have_text(
                "请先输入消息；附件不会单独发送。"
            )
            assert len(lab.mock.calls) == before_upload
            assert len(lab.api("chats")["chats"]) == chats_before
            expect(pg.get_by_role("button", name="移除 资料.md")).to_be_visible()
            pg.get_by_label("模型", exact=True).select_option("sonnet")
            box.fill("FILE_MARKER")
            box.press("Enter")
            expect(pg.get_by_text("材料摘要：南山样本。")).to_be_visible(timeout=18000)
            expect(pg.get_by_role("button", name="停止", exact=True)).to_have_count(
                0, timeout=18000
            )
            box.fill("SLOW_REQUEST")
            box.press("Enter")
            expect(pg.get_by_text("正在生成", exact=True)).to_be_visible(timeout=20000)
            pg.reload()
            expect(pg.get_by_role("button", name="停止", exact=True)).to_be_visible(
                timeout=14000
            )
            pg.get_by_role("button", name="停止", exact=True).click()
            expect(pg.get_by_text("已停止，已收到的回复已保留。")).to_be_visible(
                timeout=15000
            )
            if screenshots:
                pg.screenshot(path=str(pathlib.Path(screenshots) / "chat.png"))
            pg.get_by_role("button", name="对话选项").click()
            pg.get_by_role("menuitem", name="删除本机记录").click()
            pg.get_by_role("button", name="确认删除").click()
            expect(pg.locator(".crumb b")).to_have_text("样本验收")
            lab.setroute(False)
            pg.get_by_role("button", name="连接与设置").click()
            pg.get_by_role("button", name="重新检测").click()
            expect(pg.get_by_text("未确认", exact=True)).to_be_visible()
            pg.get_by_role("button", name="关闭弹窗").click()
            pg.get_by_role("button", name="新建对话", exact=True).click()
            box.fill("")
            pg.set_viewport_size({"width": 390, "height": 844})
            expect(pg.get_by_role("button", name="打开侧栏")).to_be_visible()
            assert pg.evaluate("document.documentElement.scrollWidth <= innerWidth")
            expect(pg.locator("aside.side")).not_to_be_in_viewport()
            expect(pg.locator(".toast")).to_have_count(0, timeout=6500)
            if screenshots:
                pg.screenshot(path=str(pathlib.Path(screenshots) / "mobile.png"))
            pg.get_by_role("button", name="打开侧栏").click()
            pg.get_by_role("navigation", name="对话记录").get_by_role(
                "button", name="样本验收", exact=True
            ).click()
            expect(pg.locator(".crumb b")).to_have_text("样本验收")
            pg.get_by_role("button", name="连接待设置").click()
            pg.get_by_role("button", name="退出工作台", exact=True).click()
            pg.get_by_role("button", name="确认退出").click()
            expect(pg.get_by_role("heading", name="工作台已退出")).to_be_visible()
            assert not errors, errors
            assert all(
                s.startswith(origin + "/") or s.startswith("blob:" + origin)
                for s in requests
            ), requests
            ct.close()
            browser.close()
    finally:
        lab.close()


def test_about_brand_art_is_decoded_and_disclaimer_visible(tmp_path):
    from offline_lab import Lab
    from playwright.sync_api import sync_playwright, expect
    import os

    lab = Lab(tmp_path, os.getenv("INKHARBOR_TEST_EXE"))
    try:
        with sync_playwright() as pw:
            browser = pw.chromium.launch(channel="msedge" if os.name == "nt" else "chromium", headless=True)
            pg = browser.new_page(color_scheme="dark", locale="zh-CN")
            pg.goto(lab.origin + "/#key=" + lab.key)
            expect(pg).to_have_title("CC Frontstage · 本地 CLI 工作台")
            expect(pg.locator('link[rel="icon"]')).to_have_attribute("href", "/mark.svg")
            pg.wait_for_function("document.querySelector('img.mark[src=\"/mark.svg\"]')?.naturalWidth > 0")
            mark = pg.request.get(lab.origin + "/mark.svg")
            assert mark.ok and mark.headers["content-type"] == "image/svg+xml"
            assert mark.body() == (ROOT / "web/mark.svg").read_bytes()
            pg.get_by_role("button", name="连接与设置", exact=True).click()
            pg.get_by_text("关于 CC Frontstage", exact=True).click()
            expect(pg.get_by_text("非官方第三方工具，与 Anthropic 无关联。", exact=False)).to_be_visible()
            pg.wait_for_function("document.querySelector('.appAbout img')?.naturalWidth === 768")
            image = pg.request.get(lab.origin + "/frontstage.png")
            assert image.ok and image.headers["content-type"] == "image/png"
            assert image.body() == (ROOT / "web/frontstage.png").read_bytes()
            browser.close()
    finally:
        lab.close()
