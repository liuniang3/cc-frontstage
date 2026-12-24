"""Reply receipts and native AskUserQuestion, using an isolated official CLI."""
import json
import os
import re
import sqlite3
import threading
import time

import pytest
from playwright.sync_api import expect, sync_playwright
from metrics import CostLedger, Meter, ReplyLedger, historical_reply_costs, totals
from native_history import records, transcript_paths
from offline_lab import NATIVE_QUESTIONS, QUESTIONS_PROMPT
from test_dsh_browser import browser, btn, emit, window
from test_dsh_sessions import lab, new, reject, run
from test_permissions import await_approval
from test_turn_recovery import wait_for


def test_checkpoint_deltas_and_unknown_baseline():
    frame = lambda n: {"total_cost_usd": n}
    first = ReplyLedger()
    assert first.result(frame(.125)) == .125
    assert first.result(frame(.375)) == .25
    assert first.result(frame(.375)) == 0
    assert ReplyLedger().result(frame(.2)) == .2
    assert ReplyLedger(.375).result(frame(.485)) == .11
    unknown = ReplyLedger(None)
    assert unknown.result(frame(50)) is None
    assert unknown.result(frame(50.05)) == .05
    assert unknown.result({**frame(51), "hasUnknownModelCost": True}) is None
    assert unknown.result(frame(52)) is None
    assert ReplyLedger(.9).result(frame(.001)) is None


def test_ledger_keeps_gap_and_late_agent_estimates_with_their_owner():
    ledger = CostLedger("native-process", .2)
    a, b, c = Meter(), Meter(), Meter()
    for meter in (a, b, c):
        ledger.add(meter)

    def request(meter, ident, model, *, parent=None, search=0):
        meter.observe({"type": "assistant", "parent_tool_use_id": parent, "message": {"id": ident, "model": model,
            "usage": {"input_tokens": 10_000, "output_tokens": 100, "server_tool_use": {"web_search_requests": search}}}})

    request(a, "a-main", "claude-sonnet-5-5")
    request(a, "a-front", "claude-haiku-5-5", parent="agent1")
    assert a.snapshot()["costLedger"]["pending"] == .02205
    ledger.checkpoint(a, .4)  # includes unobserved WebFetch/compaction/auxiliary cost
    assert a.snapshot()["costLedger"]["exact"] == .2
    request(a, "a-background", "claude-haiku-5-5", parent="agent2", search=1)
    request(a, "a-background", "claude-haiku-5-5", parent="agent2", search=1)  # disk and stream duplicate
    request(b, "b-stopped", "claude-sonnet-5-5")
    request(c, "c-next", "claude-sonnet-5-5", search=2)
    assert a.snapshot()["costLedger"]["pending"] == .01105
    assert b.snapshot()["costLedger"]["pending"] == .021
    assert totals({"main": {"costUSD": .5}, "auxiliary": {"costUSD": .36}}, None)["costUsd"] == .86
    ledger.checkpoint(c, .86)
    assert [t.snapshot()["costLedger"]["allocatedEstimate"] for t in (a, b, c)] == [.01105, .021, .041]
    assert [t.snapshot()["costLedger"]["pending"] for t in (a, b, c)] == [None] * 3
    assert c.snapshot()["costLedger"]["unassigned"] == .38695
    assert c.snapshot()["costLedger"]["checkpoint"]["total"] == .86
    assert c.snapshot()["costLedger"]["exact"] is None  # Never say the entire gap is reply C.


def test_ledger_retains_in_flight_background_usage_until_a_later_receipt():
    ledger = CostLedger("job")
    meter = Meter(); ledger.add(meter)
    child = {"type": "stream_event", "parent_tool_use_id": "agent1"}
    meter.observe({**child, "event": {"type": "message_start", "message": {
        "id": "x", "model": "claude-haiku-5-5", "usage": {"input_tokens": 10_000}}}})
    ledger.checkpoint(meter, .01)
    assert meter.snapshot()["costLedger"]["pending"] == .001
    meter.observe({**child, "event": {"type": "message_stop"}})
    ledger.checkpoint(meter, .03)
    bill = meter.snapshot()["costLedger"]
    assert bill["pending"] is None and bill["exact"] == .03


def test_historical_receipts_never_show_raw_cumulative_cost():
    own = dict(input=34, output=18, cacheRead=0, cacheWrite=0)
    def assistant(session="native-id", *, own_usage=own, cost=.125, **extra):
        return {"role": "assistant", "meta": {**own_usage, "nativeSession": session,
            "reportedTotals": {**own, "costUsd": cost}, **extra}}
    first = assistant()
    second = assistant(cost=.25, reportedTotals={**own, "costUsd": .25, "input": 68, "output": 36})
    no_first = assistant("unseen", reportedTotals={**own, "input": 80, "costUsd": 55},
                         steps=1, contextModel="claude-opus-5-5")
    imported = assistant(source="native", replyEstimatedCostUsd=.001)
    terminal = assistant(source="terminal", replyEstimatedCostUsd=.002)
    ambiguous = assistant("known-unknown", reportedTotals={"costUsd": 99}, replyCostUsd=None)
    ordered = historical_reply_costs([first, second, no_first, imported, terminal, ambiguous])
    assert [r["meta"].get("replyCostUsd") for r in ordered] == [.125, .125, None, None, None, None]
    assert ordered[2]["meta"]["replyEstimatedCostUsd"] == .000496
    assert ordered[1]["meta"]["reportedTotals"]["costUsd"] == .25
    assert ordered[-1]["meta"].get("replyEstimatedCostUsd") is None
    unknown = assistant(own_usage={"output": 10}, reportedTotals={})
    stop_gap = assistant(cost=.4, reportedTotals={**own, "costUsd": .4, "output": 70})
    historical_reply_costs([first, unknown, stop_gap]); assert stop_gap["meta"]["replyCostUsd"] is None


def test_meter_retains_per_reply_estimate_at_session_checkpoint():
    meter = Meter()
    meter.observe({"type": "assistant", "message": {"id": "fixture", "model": "claude-opus-5-5",
                   "usage": {"input_tokens": 34, "output_tokens": 18}}})
    live = meter.snapshot()
    assert live["estimatedCostUsd"] == live["replyEstimatedCostUsd"] == .000496
    meter.observe({"type": "result", "total_cost_usd": 4.0})
    settled = meter.snapshot()
    assert settled["reportedTotals"]["costUsd"] == 4 and settled["replyCostUsd"] is None
    assert settled["replyEstimatedCostUsd"] == .000496 and "estimatedCostUsd" not in settled


def test_cost_ui_keeps_late_background_outside_later_checkpoint(lab):
    from uuid import uuid4
    from test_reference_browser import add_rows

    cid = new(lab, "后台子代理费用对照")
    sid = str(uuid4())
    rows = [(str(uuid4()), role, text) for role, text in [
        ("user", "请委派后台子代理整理材料。"), ("assistant", "已委派整理。随后收到后台子代理的结果。"),
        ("user", "检查另一份材料。"), ("assistant", "已核对另一份材料。"),
    ]]
    add_rows(lab, cid, rows)
    first = {"nativeSession": sid, "input": 10_000, "output": 100, "replyCostUsd": .2,
             "estimatedCostUsd": .01105, "reportedTotals": {"costUsd": .2}}
    second = {"nativeSession": sid, "input": 34, "output": 18, "replyCostUsd": .2,
              "reportedTotals": {"costUsd": .4}}

    def store(meta):
        with sqlite3.connect(lab.data / "history.sqlite3") as db:
            for i, value in zip((1, 3), meta):
                db.execute("update messages set meta=? where id=?", (json.dumps(value), rows[i][0]))

    store([first, second])
    with sync_playwright() as pw:
        br = browser(pw); pg, errors = window(br, lab)
        btn(pg, "后台子代理费用对照").click()
        usage = pg.get_by_role("group", name="此回复用量")
        meter = pg.get_by_label("会话用量")
        expect(meter).to_contain_text("API $0.4")
        emit(pg, "子代理费用-旧口径.png")
        base = {"epoch": "fixture", "base": 0}
        first["costLedger"] = {"exact": .2, "pending": .01105, "checkpoint": {**base, "at": 1, "total": .2}}
        second["costLedger"] = {"exact": .2, "checkpoint": {**base, "at": 2, "total": .4}}
        store([first, second]); pg.reload(); btn(pg, "后台子代理费用对照").click()
        expect(usage.first).to_contain_text("API ≈$0.21105")
        expect(usage.last).to_contain_text("API $0.2")
        expect(meter).to_contain_text("API ≈$0.41105")
        emit(pg, "子代理费用-保留迟到费用.png")
        first["costLedger"]["pending"] = None
        first["costLedger"]["allocatedEstimate"] = .01105
        second["costLedger"].update(unassigned=.28895, checkpoint={**base, "at": 3, "total": .7})
        store([first, second]); pg.reload(); btn(pg, "后台子代理费用对照").click()
        expect(meter).to_contain_text("API $0.7")
        btn(meter, "用量明细").click()
        expect(meter).to_contain_text("其中 $0.28895 为未分配的 CLI 费用")
        expect(usage.last).to_contain_text("API $0.2")
        emit(pg, "子代理费用-核对CLI累计账.png")
        assert not errors and not lab.mock.calls
        br.close()


def test_reply_meter_stream_resume_and_history(lab):
    cid = new(lab, "单条回复用量")
    chat = f"chats/{cid}"
    gate = lab.mock.meter_continue = threading.Event()
    with sync_playwright() as pw:
        br = browser(pw)
        pg, errors = window(br, lab)
        try:
            btn(pg, "单条回复用量").click()
            r = lab.turn(cid, "LIVE_METER_QA")
            wait_for(lambda: lab.api(f"runs/{r}")["meta"].get("replyEstimatedCostUsd"), 18)
            usage = pg.get_by_role("group", name="此回复用量")
            expect(usage.last).to_contain_text("API ≈$", timeout=15000)
            expect(usage.last).to_contain_text("缓存命中 69.2%")
            expect(usage.last).to_contain_text(re.compile(r"[0-9.]+ tok/s"))
            assert usage.last.locator(".contextBadge, svg").count() == 0
            assert "上下文" not in usage.last.inner_text()
            expect(pg.get_by_label("会话用量").locator(".contextBadge svg")).to_be_visible()
            emit(pg, "回复用量-实时估算.png")
            assert lab.turn(cid, "FOLLOWUP_COST_QA") == r
            gate.set()
            lab.finish(r)
            first, second = [m["meta"] for m in lab.api(chat)["messages"] if m["role"] == "assistant"]
            assert first["replyCostUsd"] == round(first["reportedTotals"]["costUsd"], 9)
            assert second["reportedTotals"]["costUsd"] > first["reportedTotals"]["costUsd"]
            assert second["replyCostUsd"] == round(second["reportedTotals"]["costUsd"] - first["reportedTotals"]["costUsd"], 9)
            assert second["output"] == 18 and second["input"] == 34
            expect(usage.last).to_contain_text(f"API ${second['replyCostUsd']:g}")
            expect(pg.get_by_label("会话用量")).to_contain_text(f"API ${second['reportedTotals']['costUsd']:g}")
            expect(pg.get_by_label("会话用量").locator(".contextBadge")).to_contain_text("%")
            emit(pg, "回复用量-单条费用与会话累计.png")
            r2 = lab.turn(cid, "RESUMED_COST_QA")
            assert r2 != r
            third, _ = lab.finish(r2)
            third = third["meta"]
            assert third["reportedTotals"]["costUsd"] > second["reportedTotals"]["costUsd"]
            assert third["replyCostUsd"] == second["replyCostUsd"]
            # Emulate older stored rows and reopen the session. A migration of
            # the database is not necessary to project these receipts correctly.
            with sqlite3.connect(lab.data / "history.sqlite3") as db:
                for mid, data in db.execute("select id,meta from messages where chat=? and role='assistant'", (cid,)).fetchall():
                    meta = json.loads(data)
                    meta.pop("replyCostUsd", None)
                    meta.pop("replyEstimatedCostUsd", None)
                    db.execute("update messages set meta=? where id=?", (json.dumps(meta), mid))
            pg.reload(); btn(pg, "单条回复用量").click()
            expect(usage.last).to_contain_text(f"API ${second['replyCostUsd']:g}")
            assert [m['meta']['replyCostUsd'] for m in lab.api(chat)['messages'] if m['role']=='assistant'] == [first['replyCostUsd'], second['replyCostUsd'], third['replyCostUsd']]
            assert not errors
        finally:
            gate.set()
            br.close()


def assert_fitted(pg, dlg, submit):
    bounds = dlg.bounding_box()
    assert bounds["x"] >= 0 and bounds["y"] >= 0
    assert bounds["x"] + bounds["width"] <= pg.viewport_size["width"]
    assert bounds["y"] + bounds["height"] <= pg.viewport_size["height"]
    expect(submit).to_be_in_viewport(ratio=1)
    assert dlg.evaluate("d => d.scrollWidth <= d.clientWidth + 2")
    assert dlg.locator(".questionScroll").evaluate("d => d.scrollWidth <= d.clientWidth + 1")


def test_native_question_dialog_wire_history_and_layout(lab):
    title = "提问验收 · 发布演示"
    cid = new(lab, title)
    with sync_playwright() as pw:
        br = browser(pw)
        pg, errors = window(br, lab, {"width": 1366, "height": 840})
        try:
            btn(pg, title).click()
            box = pg.get_by_role("textbox", name="消息", exact=True)
            box.fill(QUESTIONS_PROMPT); box.press("Enter")
            dlg = pg.get_by_role("dialog", name="Claude Code 有问题想确认")
            expect(dlg).to_be_visible(timeout=15000)
            expect(dlg.get_by_text(NATIVE_QUESTIONS[0]["options"][0]["description"], exact=True)).to_be_visible()
            expect(dlg.get_by_label("快速验证 预览")).to_contain_text("fast: true")
            expect(btn(dlg, "快速验证")).to_be_focused()
            submit = btn(dlg, "提交回答")
            expect(submit).to_be_disabled()
            pg.keyboard.press("ArrowDown")
            expect(btn(dlg, "完整审查")).to_be_focused()
            pg.keyboard.press("2")
            expect(btn(dlg, "完整审查")).to_have_attribute("aria-pressed", "true")
            expect(btn(dlg, "快速验证")).to_have_attribute("aria-pressed", "false")
            skip = btn(dlg, "跳过")
            for color in ("light", "dark"):
                pg.emulate_media(color_scheme=color)
                if color == "dark":
                    expect(skip).to_have_css("background-color", "rgb(44, 44, 46)")
                    expect(skip).to_have_css("color", dlg.evaluate("el => getComputedStyle(el).color"))
                    skip.hover()
                    expect(skip).to_have_css("background-color", "rgb(53, 54, 56)")
                    pg.mouse.move(1, 1)
                else:
                    expect(skip).to_have_css("background-color", "rgb(237, 241, 233)")
                for width, height, screen in [(1366, 840, "宽"), (412, 530, "窄")]:
                    pg.set_viewport_size({"width": width, "height": height})
                    assert_fitted(pg, dlg, submit)
                    emit(pg, f"原生提问-{screen}窗口-{color}.png")
            # CSS viewport as at high Windows/WebView scaling; footer does not move
            # with the body, even if the last card is below the fold.
            pg.set_viewport_size({"width": 360, "height": 370})
            assert_fitted(pg, dlg, submit)
            scroll = dlg.locator(".questionScroll")
            assert scroll.evaluate("d => d.scrollHeight > d.clientHeight")
            scroll.evaluate("d => d.scrollTop = d.scrollHeight")
            expect(submit).to_be_in_viewport(ratio=1)
            pg.keyboard.press("Tab")
            expect(dlg.get_by_role("tab", name=re.compile("第 2 题"))).to_have_attribute("aria-selected", "true")
            expect(btn(dlg,"测试结果")).to_be_focused()
            # Native multiSelect preserves choice order, not display order.
            pg.keyboard.press("ArrowDown"); pg.keyboard.press("Enter")
            expect(btn(dlg, "变更说明")).to_have_attribute("aria-pressed", "true")
            pg.keyboard.press("ArrowUp"); pg.keyboard.press("Enter")
            expect(btn(dlg, "测试结果")).to_have_attribute("aria-pressed", "true")
            pg.keyboard.press("Tab")
            expect(dlg.get_by_role("tab", name=re.compile("第 3 题"))).to_have_attribute("aria-selected", "true")
            pg.keyboard.press("3")
            custom = dlg.get_by_role("textbox", name="自定义答案")
            expect(custom).to_be_focused()
            expect(submit).to_be_disabled()
            custom.fill("自定义风格：只保留可操作建议")
            expect(submit).to_be_enabled()
            expect(dlg.get_by_text("已答 3 / 3")).to_be_visible()
            btn(dlg, "稍后处理").click()
            expect(dlg).to_have_count(0)
            pg.set_viewport_size({"width": 1366, "height": 840})
            btn(pg, "待审批 1").click()
            expect(custom).to_have_value("自定义风格：只保留可操作建议")
            expect(dlg.get_by_text("已答 3 / 3")).to_be_visible()
            custom.press("Enter")
            expect(dlg).to_have_count(0)
            history = pg.get_by_role("group", name="Claude Code 提问记录")
            expect(history).to_be_visible(timeout=15000)
            expect(history).to_contain_text("变更说明, 测试结果")
            expect(history).to_contain_text("自定义风格：只保留可操作建议")
            expect(pg.get_by_text("已收到你的选择。", exact=True)).to_be_visible(timeout=15000)
            tool = next(x["question_result"] for x in lab.mock.calls if "question_result" in x)
            for q, a in zip(NATIVE_QUESTIONS, ["完整审查", "变更说明, 测试结果", "自定义风格：只保留可操作建议"]):
                assert f'"{q["question"]}"="{a}"' in tool["content"]
            pg.set_viewport_size({"width": 1366, "height": 840}); pg.emulate_media(color_scheme="light")
            emit(pg, "会话-只读提问和答案.png")
            pg.reload(); btn(pg,title).click()
            expect(history).to_contain_text("完整审查")
            expect(history).to_contain_text("自定义风格：只保留可操作建议")
            # v1.11.0 only retained flattened CLI tool output. The native
            # journal is the authority for those old answers after upgrade.
            with sqlite3.connect(lab.data / "history.sqlite3") as db:
                mid, meta = db.execute("select id,meta from messages where chat=? and role='assistant'", (cid,)).fetchone()
                meta = json.loads(meta)
                meta["activity"].pop("questionHistory", None)
                event = next(e for e in meta["activity"]["events"] if e.get("questionState"))
                event.pop("questions"); event.pop("questionState")
                event.update(output=tool["content"], status="成功")
                db.execute("update messages set meta=? where id=?", (json.dumps(meta), mid))
            pg.reload(); btn(pg,title).click()
            expect(history).to_contain_text("变更说明, 测试结果")
            expect(history).to_contain_text("自定义风格：只保留可操作建议")
            assert not errors
        finally:
            br.close()


def test_native_question_dismissal_keeps_draft_and_only_skip_denies(lab):
    cid = new(lab, "稍后回答问题")
    with sync_playwright() as pw:
        br = browser(pw)
        pg, errors = window(br, lab)
        try:
            btn(pg, "稍后回答问题").click()
            rid = lab.turn(cid, QUESTIONS_PROMPT)
            approval = await_approval(lab, rid)
            endpoint = f"runs/{rid}/approval/{approval['id']}"
            reject(400, lambda: lab.api(endpoint, "POST", {"decision":"allow","answers":{NATIVE_QUESTIONS[0]["question"]:" "}}))
            requests = []
            pg.on("request", lambda req: requests.append(req.post_data_json["decision"])
                  if req.method == "POST" and req.url.endswith(endpoint) else None)
            dlg = pg.get_by_role("dialog", name="Claude Code 有问题想确认")
            expect(btn(dlg, "跳过")).to_be_visible(timeout=15000)
            btn(dlg, "完整审查").click()
            dlg.get_by_role("tab", name=re.compile("第 2 题")).click()
            btn(dlg, "测试结果").click()
            btn(dlg, "其他…").click()
            custom = dlg.get_by_role("textbox", name="自定义答案")
            custom.fill("稍后补充的内容")

            # Chromium retargets a click outside a modal to the dialog itself.
            assert dlg.bounding_box()["x"] > 10
            pg.mouse.click(8, 8)
            expect(dlg).to_be_visible()
            expect(custom).to_have_value("稍后补充的内容")
            expect(dlg.get_by_text("已答 2 / 3")).to_be_visible()
            assert not requests

            def reopen():
                expect(dlg).to_have_count(0)
                assert await_approval(lab, rid)["id"] == approval["id"]
                assert not requests
                btn(pg, "待审批 1").click()
                expect(dlg.get_by_role("tab", name=re.compile("第 2 题"))).to_have_attribute("aria-selected", "true")
                expect(btn(dlg, "测试结果")).to_have_attribute("aria-pressed", "true")
                expect(btn(dlg, "其他…")).to_have_attribute("aria-pressed", "true")
                expect(custom).to_have_value("稍后补充的内容")
                expect(dlg.get_by_text("已答 2 / 3")).to_be_visible()

            custom.press("Escape")
            reopen()
            btn(dlg, "关闭弹窗").click()
            reopen()
            dlg.get_by_role("tab", name=re.compile("第 1 题")).click()
            expect(btn(dlg, "完整审查")).to_have_attribute("aria-pressed", "true")
            btn(dlg, "跳过").click()
            assert lab.finish(rid)[0]["text"] == "已跳过提问。"
            expect(dlg).to_have_count(0)
            assert requests == ["deny"]
            assert lab.mock.calls[-1]["question_result"].get("is_error") is True
            expect(pg.get_by_role("group", name="Claude Code 提问记录")).to_contain_text("未作答")
            assert not errors
        finally:
            br.close()


@pytest.mark.skipif(os.name != "nt", reason="native ConPTY")
def test_terminal_question_native_multiselect_has_no_second_popup(lab, monkeypatch):
    cwd = lab.data / "workspace"
    (lab.cfg / ".claude.json").write_text(json.dumps({"hasCompletedOnboarding": True,
        "projects": {cwd.as_posix(): {"hasTrustDialogAccepted": True}}}), "utf-8")
    lab.mock.questions = [{"header":"Pick", "question":"Select several?", "multiSelect":True,
                           "options":[{"label":"First","description":"first"},{"label":"Second","description":"second"}]}]
    title = "原生终端提问"
    cid = new(lab, title)
    channel = f"chats/{cid}/terminal"
    with sync_playwright() as pw:
        br = browser(pw)
        pg, errors = window(br, lab)
        route = None
        try:
            btn(pg,title).click()
            lease = lab.api(channel,"POST",{"cols":100,"rows":36})["lease"]
            route = f"{channel}/{lease}"
            post = lambda op, args: lab.api(f"{route}/{op}", "POST", args)
            wait_for(lambda: post("snapshot",{"after":-1}).get("inputReady"),18)
            post("send", {"text": QUESTIONS_PROMPT})
            def raw_has_text(text):
                return text in re.sub(r"\x1b\[[0-?]*[ -/]*[@-~]", "", post("poll",{"after":0})["data"]).replace(" ", "")
            wait_for(lambda: raw_has_text("Selectseveral?"),18)
            expect(btn(pg,"终端在等你确认 · 去原生终端处理")).to_be_visible(timeout=12000)
            expect(pg.get_by_role("dialog", name="Claude Code 有问题想确认")).to_have_count(0)
            assert not lab.api("runs")["runs"]
            for key in ("\x1b[B", "\r", "\x1b[A", "\r", "\t"):
                post("input",{"text":key}); time.sleep(.24)
            # Native CLI versions may render the submit page as incremental screen
            # updates without reprinting the selected labels contiguously. Verify
            # the real submitted answers below instead of requiring that echo.
            post("input",{"text":"\r"})
            result = wait_for(lambda: next((c['question_result'] for c in lab.mock.calls if 'question_result' in c), None), 18)
            assert '"Select several?"="Second, First"' in result['content']
            expect(pg.get_by_role("group", name="Claude Code 提问记录")).to_contain_text("Second, First", timeout=15000)
            expect(pg.get_by_role("tabpanel", name="对话").get_by_text(
                "已收到你的选择。", exact=True)).to_be_visible(timeout=15000)
            assert not errors
        finally:
            if route:
                try: lab.api(route+"/close","POST",{})
                except OSError: pass
            br.close()
    sid = lab.api(f"chats/{cid}/identity")["id"]
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(lab.cfg))
    paths = transcript_paths(cwd,sid)
    assert paths
    _, imported = records(paths[0],cwd)
    assert any(q["answer"] == "Second, First" for *_, meta in imported for ev in meta.get("questionHistory", []) for q in ev["questions"])
