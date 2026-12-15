"""Assistant display only: Markdown, offline math and safe link handling in Edge."""
import os
import sqlite3
import threading
import uuid
from pathlib import Path
from urllib.error import HTTPError
from urllib.request import urlopen

import pytest
from playwright.sync_api import expect, sync_playwright
from offline_lab import MARKDOWN_STREAM_END, MARKDOWN_STREAM_PREFIX, MARKDOWN_STREAM_PROMPT
from test_dsh_browser import browser, btn, window
from test_dsh_sessions import lab, new
from test_reference_browser import add_rows


def part(pg, mid):
    return pg.locator(f'[data-message-id="{mid}"]')


def tex(pg, selector):
    return pg.locator(f"{selector} .katex-mathml annotation").all_text_contents()


def test_assistant_markdown_math_and_raw_history(lab, tmp_path):
    title = "公式与 Markdown 验收"
    cid = new(lab, title)
    visitor, answer, invalid, stopped = (str(uuid.uuid4()) for _ in range(4))
    ref = f"inkharbor://chat/{cid}/message/{visitor}"
    user_text = r"用户正文：**不排版** $z^3$ \(x\)"
    content = "\n\n".join([
        "# 渲染检查",
        r"**加粗**、*强调*、~~删除~~。行内：$E=mc^2$ 和 \(\alpha+\frac{1}{2}\)。",
        "> 这是引用",
        "- [x] 已完成\n- [ ] 未完成",
        "| 项目 | 值 |\n| --- | ---: |\n| 常量 | $x^2$ |",
        r"$$\frac{2}{3}$$",
        "$$\n" + r"\int_0^1 x\,dx=\frac{1}{2}" + "\n$$",
        r"\[\sqrt{2}\]",
        "\\[\n" + r"\begin{aligned} x+y &= 2 \\ x-y &= 0\end{aligned}" + "\n\\]",
        "```math\n" + r"\sum_{i=1}^{3} i = 6" + "\n```",
        r"金额 $5 和 $10，转义 \$20；有数字的公式 $2 + 3$。",
        r"行内代码：`$code$ \(x\) \[y\]`",
        "```text\n" + r"$$literal$$ \(x\) \[y\]" + "\n```",
        f"[定位这里]({ref})；[普通链接](https://example.invalid/safe)。",
        "[离线文档](<file:///D:/资料/测试 文件.pdf>) [本地脚本](<C:\\项目\\工具.ps1>)",
        "![不会加载](https://example.invalid/image.png) [不安全](javascript:blocked)",
        '<img src="https://example.invalid/raw.png" onerror="window.rawExecuted=true">',
        r"$\href{https://example.invalid/tex}{拒绝链接}$ 和 $\includegraphics{https://example.invalid/tex.png}$。",
        "$$\n" + r"\underbrace{" + "+".join(f"x_{{{i}}}" for i in range(45)) + r"}_{\text{wide}}" + "\n$$",
    ])
    add_rows(lab, cid, [
        (visitor, "user", user_text), (answer, "assistant", content),
        (invalid, "assistant", r"坏公式 $\frac{1$ 不影响后文。"),
        (stopped, "assistant", "$$\n\\frac{2\n\n### 后续标题仍保留"),
    ])
    with sqlite3.connect(lab.data / "history.sqlite3") as db:
        db.execute("update messages set state='stopped' where id=?", (stopped,))
    with sync_playwright() as pw:
        br = browser(pw)
        ctx = br.new_context(
            locale="zh-CN", viewport={"width": 1300, "height": 900},
            permissions=["clipboard-read", "clipboard-write"], reduced_motion="reduce",
        )
        ctx.route("**/*", lambda r: r.continue_() if r.request.url.startswith(lab.origin + "/") else r.abort())
        pg = ctx.new_page()
        errors, requests, fonts = [], [], []
        pg.on("pageerror", lambda e: errors.append(str(e)))
        pg.on("request", lambda r: requests.append(r.url))
        pg.route("https://example.invalid/image.png", lambda r: r.abort())
        pg.on("response", lambda r: fonts.append(r) if r.request.resource_type == "font" else None)
        pg.goto(lab.origin + "/#key=" + lab.key)
        btn(pg, title).click()
        body = part(pg, answer).locator(".md")
        expect(body.get_by_role("heading", name="渲染检查")).to_be_visible()
        expect(body.locator("strong")).to_have_text("加粗")
        expect(body.locator("em")).to_have_text("强调")
        expect(body.locator("del")).to_have_text("删除")
        expect(body.locator("blockquote")).to_have_text("这是引用")
        expect(body.locator("input[type=checkbox]").first).to_be_checked()
        expect(body.locator("input[type=checkbox]").first).to_be_disabled()
        expect(body.get_by_role("table")).to_be_visible()
        expect(body.get_by_role("cell", name="常量")).to_be_visible()
        expect(body.locator(".katex-display")).to_have_count(6)
        assert tex(pg, f'[data-message-id="{answer}"]')[:9] == [
            "E=mc^2", r"\alpha+\frac{1}{2}", "x^2", r"\frac{2}{3}",
            r"\int_0^1 x\,dx=\frac{1}{2}", r"\sqrt{2}",
            r"\begin{aligned} x+y &= 2 \\ x-y &= 0\end{aligned}", r"\sum_{i=1}^{3} i = 6" + "\n", "2 + 3",
        ]
        assert pg.evaluate("(() => { const m = document.querySelector('.katex math'); return m.namespaceURI })()") == "http://www.w3.org/1998/Math/MathML"
        expect(body.get_by_text("金额 $5 和 $10，转义 $20；有数字的公式", exact=False)).to_be_visible()
        expect(body.locator("code").first).to_have_text(r"$code$ \(x\) \[y\]")
        expect(body.locator("pre code")).to_have_text(r"$$literal$$ \(x\) \[y\]")
        expect(body.get_by_role("button", name="预览图片：不会加载")).to_be_visible()
        expect(body.locator('img[src$="/raw.png"], img[src$="/tex.png"], script, [onerror]')).to_have_count(0)
        expect(body.get_by_role("link")).to_have_count(1)
        expect(body.get_by_role("link")).to_have_attribute("href", "https://example.invalid/safe")
        for label, path in [("离线文档", "D:/资料/测试 文件.pdf"), ("本地脚本", r"C:\项目\工具.ps1")]:
            item = body.locator(".pathLabel").filter(has_text=label)
            expect(item.locator(".pathText")).to_have_text(path)
            expect(item.locator(".pathText")).to_have_css("user-select", "text")
            expect(item.locator("a, .dshOutputLink, [aria-haspopup]")).to_have_count(0)
            btn(item, "复制路径：" + path).click()
            expect(btn(item, "复制路径：" + path)).to_have_attribute("title", "已复制")
            assert pg.evaluate("navigator.clipboard.readText()") == path
        expect(part(pg, invalid).locator(".katex-error")).to_contain_text(r"\frac{1")
        expect(part(pg, invalid)).to_contain_text("不影响后文")
        expect(part(pg, stopped).get_by_role("heading", name="后续标题仍保留")).to_be_visible()
        expect(part(pg, stopped).locator(".katex")).to_have_count(0)
        expect(part(pg, visitor).locator(".userbody")).to_have_text(user_text)
        expect(part(pg, visitor).locator(".katex")).to_have_count(0)

        pg.evaluate("document.fonts.ready.then(() => [...document.fonts].map(f => f.status))")
        assert fonts and all(r.status == 200 and r.url.startswith(lab.origin + "/fonts/KaTeX_")
                             and r.headers["content-type"] == "font/woff2" for r in fonts)
        assert pg.evaluate("[...document.fonts].some(f => f.family.startsWith('KaTeX_') && f.status === 'loaded')")
        with urlopen(lab.origin + "/") as response:
            assert "font-src 'self'" in response.headers["Content-Security-Policy"]
        for path in ("/fonts/KaTeX_Unknown-Regular.woff2", "/fonts/KaTeX_Main-Regular.ttf", "/fonts/../app.js", "/fonts/%2e%2e/app.js"):
            with pytest.raises(HTTPError) as rejection:
                urlopen(lab.origin + path)
            assert rejection.value.code == 404

        btn(pg, "定位这里").click()
        expect(part(pg, visitor)).to_be_focused()
        part(pg, answer).get_by_role("button", name="复制回答", exact=True).click()
        assert pg.evaluate("navigator.clipboard.readText()").replace("\r\n", "\n") == content
        btn(pg, "对话选项").click()
        with pg.expect_download() as download:
            pg.get_by_role("menuitem", name="导出 Markdown", exact=True).click()
        exported = tmp_path / "exported-math.md"
        download.value.save_as(exported)
        assert content in exported.read_text("utf-8-sig")
        assert not lab.mock.calls  # rendering, navigating, copying and exporting are local

        if shots := os.getenv("INKHARBOR_MARKDOWN_SHOTS"):
            body.get_by_role("heading", name="渲染检查").scroll_into_view_if_needed()
            pg.screenshot(path=str(Path(shots) / "math-conversation.png"))
        pg.set_viewport_size({"width": 400, "height": 860})
        wide = body.locator(".katex-display").last
        wide.scroll_into_view_if_needed()
        assert wide.evaluate("e => e.scrollWidth > e.clientWidth && e.getBoundingClientRect().right <= innerWidth")
        assert wide.evaluate("e => { e.scrollLeft = e.scrollWidth; return e.scrollLeft > 0; }")
        assert pg.evaluate("document.documentElement.scrollWidth <= innerWidth")
        pg.reload()
        expect(body.locator(".katex-display")).to_have_count(6)
        assert all(u.startswith(lab.origin + "/") or u == "https://example.invalid/image.png" for u in requests)
        assert not errors
        br.close()


def test_streaming_markdown_settles_to_math_via_original_cli(lab):
    lab.mock.markdown_continue = threading.Event()
    title = "流式 Markdown"
    cid = new(lab, title)
    try:
        with sync_playwright() as pw:
            br = browser(pw)
            pg, errors = window(br, lab)
            btn(pg, title).click()
            box = pg.get_by_role("textbox", name="消息", exact=True)
            box.fill(MARKDOWN_STREAM_PROMPT)
            box.press("Enter")
            area = pg.locator(".fromClaude .md")
            expect(area.get_by_role("heading", name="流式预览")).to_be_visible(timeout=30000)
            expect(area).to_contain_text(r"\frac{1")
            expect(area).to_contain_text("$x^2$")
            expect(area.locator(".katex,.katex-error")).to_have_count(0)
            expect(pg.get_by_text("正在生成", exact=True)).to_be_visible()
            lab.mock.markdown_continue.set()
            expect(area.get_by_text("排版完成。", exact=True)).to_be_visible(timeout=30000)
            expect(area.locator(".katex-display")).to_have_count(1)
            assert tex(pg, ".fromClaude .md") == ["x^2", r"\frac{1}{2}"]
            saved = lab.api(f"chats/{cid}")["messages"]
            assert [m["text"] for m in saved] == [MARKDOWN_STREAM_PROMPT, MARKDOWN_STREAM_PREFIX + MARKDOWN_STREAM_END]
            assert len(lab.mock.calls) == 1 and lab.mock.calls[0]["stream"] is True
            assert not errors
            br.close()
    finally:
        lab.mock.markdown_continue.set()
