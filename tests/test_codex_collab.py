"""Read-only desktop history and delivery of Codex progress to Claude."""

from types import SimpleNamespace
import io, json, os, threading, time, uuid
import pytest
from codex_events import public_event, tail, locate
from codex_journal import Journal, DEFAULT
from codex_collab import Collaboration
from codex_mcp import run as mcp_run, TOOLS
from engine import Problem
from store import Store
from offline_lab import Lab, resident_mcp, resident_mcp_parent
from test_dsh_sessions import lab, new
from test_turn_recovery import wait_for


def record(typ, turn="T1", **data):
    return {
        "type": "event_msg",
        "timestamp": "2026-01-02T03:04:05Z",
        "payload": {"type": typ, "turn_id": turn, **data},
    }


def item(typ, **fields):
    return record(
        "item_completed", item={"type": typ, "id": str(uuid.uuid4()), **fields}
    )


def append(p, *rows):
    with p.open("ab") as f:
        for row in rows:
            f.write(json.dumps(row, ensure_ascii=False).encode() + b"\n")


def transcript(home, tid):
    d = home / "sessions" / "2026" / "01" / "02"
    d.mkdir(parents=True, exist_ok=True)
    p = d / f"rollout-2026-01-02-{tid}.jsonl"
    append(
        p,
        {
            "type": "session_meta",
            "payload": {"source": "vscode", "originator": "Codex Desktop", "id": tid},
        },
    )
    return p


def test_projection_includes_public_summary_not_private_reasoning():
    secret = "DO_NOT_PROJECT"
    r = item(
        "Reasoning",
        summary_text=[{"type": "summary_text", "text": "public digest"}],
        raw_content=secret,
    )
    assert public_event(r) is None
    e = public_event(r, public_view=True)
    assert (
        e["text"] == "public digest" and e["tier"] == 1 and secret not in json.dumps(e)
    )
    assert (
        public_event({"type": "response_item", "payload": r["payload"]["item"]}) is None
    )
    assert public_event(item("AgentMessage", phase="analysis", text=secret)) is None
    assert (
        public_event(
            item(
                "CommandExecution",
                command="run checks",
                aggregated_output="x" * 1200,
                exit_code=4,
            )
        )["tier"]
        == 1
    )
    assert (
        len(
            public_event(item("CommandExecution", command="run", output="x" * 1200))[
                "data"
            ]["output"]
        )
        == 850
    )
    assert (
        secret
        not in public_event(item("CommandExecution", command="API_KEY=" + secret))[
            "text"
        ]
    )
    assert public_event(record("task_complete"))["tier"] == 2


def test_offsets_provenance_partial_lines_and_reopen(tmp_path):
    t = str(uuid.uuid4())
    p = transcript(tmp_path, t)
    assert locate(tmp_path, t) == p
    append(p, item("AgentMessage", phase="commentary", text="合成进度"))
    off, rows = tail(p, None)
    assert rows[-1]["text"] == "合成进度"
    wire = json.dumps(record("task_complete")).encode()
    p.open("ab").write(wire[:-3])
    assert tail(p, off) == (off, [])
    p.open("ab").write(wire[-3:] + b"\n")
    end, rows = tail(p, off)
    assert len(rows) == 1 and end > off
    st = Store(tmp_path / "db")
    c = st.create()
    j = Journal(st)
    j.enable(c, True)
    j.link(c, t, "QA")
    j.record(t, rows, path=p, offset=end)
    j.record(t, rows, offset=end)
    st.db.close()
    st = Store(tmp_path / "db")
    j = Journal(st)
    assert j.tracks()[0]["offset"] == end and j.links(c)[0]["head"] == 1
    st.db.close()
    p.write_text(
        json.dumps({"type": "session_meta", "payload": {"id": t, "source": "exec"}})
        + "\n"
    )
    assert locate(tmp_path, t) is None


def test_desktop_status_backfills_unchanged_large_rollout_and_tracks_live_settings(tmp_path, monkeypatch):
    from codex_events import reverse_lines
    p = tmp_path / "split"
    p.write_bytes(b"one\nsecond\nthree\nunfinished")
    for block in (1, 2, 4, 7, 50):
        assert list(reverse_lines(p, block=block)) == [b"three", b"second", b"one"]
    tid = str(uuid.uuid4())
    p = transcript(tmp_path, tid)
    context = {"type": "turn_context", "payload": {"model": "older", "effort": "low"}}
    settings = record("thread_settings_applied", thread_settings={"model": "current", "reasoning_effort": "max"})
    sample = record("token_count", info={"total_token_usage": {"total_tokens": 695000000},
                    "last_token_usage": {"total_tokens": 12700, "cached_input_tokens": 5300},
                    "model_context_window": 200000})
    append(p, record("task_started"), context, sample, settings,
           {"type": "response_item", "payload": {"opaque": "x" * 2200000}})
    index = tmp_path / "session_index.jsonl"
    append(index, {"id": tid, "thread_name": "旧标题"}, {"id": tid, "thread_name": "工作区检查"})
    desk = SimpleNamespace(root=tmp_path, store=Store(tmp_path / "db"))
    cid = desk.store.create()
    x = Collaboration(desk, home=tmp_path)
    x.db.enable(cid, True)
    x.link_thread(cid, tid, tid)
    def check():
        row = x.work.present(x.db.links(cid))[0]
        assert (row["title"], row["state"], row["model"], row["effort"]) == ("工作区检查", "running", "current", "max")
        assert row["usage"]["last"] == {"totalTokens": 12700, "cachedInputTokens": 5300}
        assert row["usage"]["modelContextWindow"] == 200000 and row["head"] == 1
        assert [e["kind"] for e in x.db.read(cid, tid, full=True)["events"]] == ["turn_started"]
    check()
    # Simulate a 1.13.1 link already at EOF. The first refresh alone repairs it.
    x.db.update_thread(tid, title=tid, model="", effort="", usage="{}", state="completed")
    x = Collaboration(desk, home=tmp_path)
    x.refresh({"id": tid})
    check()
    monkeypatch.setattr("codex_collab.desktop_snapshot", lambda *a: pytest.fail("rescanned history"))
    x.refresh({"id": tid})
    append(p, context, record("token_count", info=None))
    x.refresh({"id": tid})
    assert x.db.thread(tid)["model"] == "older"
    append(p, settings)
    x.refresh({"id": tid})
    check()
    x.db.update_thread(tid, owner="workbench", model="managed")
    append(p, context)
    x.refresh({"id": tid})
    assert x.db.thread(tid)["model"] == "managed"
    desk.store.db.close()


def test_link_mid_turn_recovers_commentary_across_large_tools_without_replaying(tmp_path):
    tid = str(uuid.uuid4())
    p = transcript(tmp_path, tid)
    append(p, record("task_complete", turn="previous", last_agent_message="older"), record("task_started"))
    for i in range(3):
        append(p, item("AgentMessage", phase="commentary", content=[{"type":"Text", "text":f"阶段 {i}"}]),
               item("CommandExecution", command=f"check {i}", exit_code=0))
    # None of the six events are in the initial 512 KiB. Do not project the opaque line.
    append(p, {"type":"response_item", "payload":{"opaque":"z" * 1400000}})
    desk = SimpleNamespace(root=tmp_path, store=Store(tmp_path / "db"))
    cid = desk.store.create()
    x = Collaboration(desk, home=tmp_path)
    x.db.enable(cid, True)
    x.link_thread(cid, tid, tid)
    before = x.db.read(cid, tid, full=True)
    assert [e["text"] for e in before["events"]] == ["", "阶段 0", "check 0", "阶段 1", "check 1", "阶段 2", "check 2"]
    assert x.db.prepare(cid, cause="user") is None and x.db.links(cid)[0]["seen"] == 7
    long_text = "**正文**\n\n" * 500 + "结尾"
    append(p, item("AgentMessage", phase="final_answer", text=long_text), record("task_complete", last_agent_message=long_text))
    x.refresh({"id": tid})
    end = x.db.read(cid, tid, since=before["cursor"], full=True)
    assert [e["text"] for e in end["events"]] == [long_text, ""]
    assert public_event(record("task_complete", last_agent_message=long_text))["text"] == long_text
    batch = x.db.prepare(cid)
    assert batch["ranges"][tid] == [8, 9] and "阶段 0" not in batch["body"] and len(batch["body"]) < 500
    desk.store.db.close()


def test_desktop_completion_once_across_pages_reports_and_legacy_rows(tmp_path):
    st = Store(tmp_path / "db")
    cid, tid = st.create(), str(uuid.uuid4())
    j = Journal(st)
    j.enable(cid, True)
    j.link(cid, tid, "任务")
    text = "**最终结论**"
    j.record(tid, [public_event(item("AgentMessage", phase="final_answer", text=text))])
    j.record(tid, [public_event(record("task_complete", last_agent_message=text, duration_ms=2340))])
    end, = j.read(cid, tid, since=1)["events"]
    assert end["text"] == "" and end["data"]["durationMs"] == 2340 and end["title"] == "本轮结束"
    # Old versions wrote both the duplicate and raw usage. Retain the original cursor.
    with st.db:
        st.db.execute("update cx_events set text=?,title='已完成' where seq=2", (text,))
        for n, k in enumerate(("token_usage", "context"), 3):
            st.db.execute("insert into cx_events values(?,?,?,?,?,?,?,?,?,?,?)",
                          (tid, n, k, k, 0, "用量", "695000000", "{}", "T1", "", 0))
        st.db.execute("update cx_threads set head=4")
    page = j.read(cid, tid, full=True)
    assert page["cursor"] == 4 and [r["text"] for r in page["events"]] == [text, ""]
    report = j.prepare(cid)
    assert report["body"].count(text) == 1 and "695000000" not in report["body"]
    j.settle(report, "delivered")
    j.record(tid, [public_event(record("task_complete", turn="T2", last_agent_message=text))])
    assert j.read(cid, tid, 4)["events"][0]["text"] == text
    assert j.prepare(cid, cause="user")["body"].count(text) == 1
    st.db.close()


def test_watch_coalesce_user_priority_throttle_and_uncertain_cursor(tmp_path):
    st = Store(tmp_path / "db")
    c = st.create()
    j = Journal(st)
    now = time.time()
    t = str(uuid.uuid4())
    j.enable(c, True)
    j.link(c, t, "QA")
    j.record(t, [public_event(item("AgentMessage", phase="commentary", text="phase"))])
    assert j.prepare(c, now=now + 5) is None
    assert j.prepare(c, working=True, now=now + 1300) is None
    user = j.prepare(c, cause="user", now=now + 6)
    assert (
        "phase" in user["body"]
        and j.links(c)[0]["seen"] == 0
        and j.prepare(c, cause="user") is None
    )
    j.settle(user, "failed")
    assert j.links(c)[0]["seen"] == 0
    j.record(t, [public_event(record("task_complete"))])
    b = j.prepare(c, working=True, now=now + 10)
    assert b["ranges"][t] == [1, 2] and b["body"].count("【Codex 回报】") == 1
    j.settle(b, "delivered")
    assert j.links(c)[0]["seen"] == 2
    j.record(t, [public_event(record("turn_aborted", turn="T2"))])
    assert (
        j.prepare(c, now=now + 60) is None
        and j.prepare(c, terminal_busy=True, now=now + 600) is None
    )
    assert j.prepare(c, now=now + 200)
    st.db.close()
    st = Store(tmp_path / "db")
    j = Journal(st)
    assert j.prepare(c, now=now + 500) is None and j.links(c)[0]["seen"] == 2
    st.db.close()


def test_stdio_schema_and_scoped_no_blocking_Claude_tools():
    lines = [
        {
            "jsonrpc": "2.0",
            "id": 1,
            "method": "initialize",
            "params": {"protocolVersion": "2025-06-18"},
        },
        {"id": 2, "method": "tools/list"},
        {
            "id": 3,
            "method": "tools/call",
            "params": {"name": "codex_status", "arguments": {}},
        },
    ]
    inp = io.BytesIO(b"\n".join(json.dumps(x).encode() for x in lines))
    out = io.BytesIO()
    assert mcp_run(inp, out, lambda *_: {"ok": True}, TOOLS) == 0
    rr = [json.loads(x) for x in out.getvalue().splitlines()]
    assert (
        len(rr[1]["result"]["tools"]) == 14
        and all(t["name"].startswith("codex_") for t in rr[1]["result"]["tools"])
        and not any("wait" in t["name"] for t in rr[1]["result"]["tools"])
        and json.loads(rr[2]["result"]["content"][0]["text"])["ok"]
    )


def test_three_channels_share_written_receipts_and_busy_terminal_waits(tmp_path):
    from service import Desk, Job
    from native_console import Console
    from unittest.mock import patch
    from types import SimpleNamespace as S

    st = Store(tmp_path / "db")
    cid = st.create()
    tid = str(uuid.uuid4())
    sid = str(uuid.uuid4())
    with st.db:
        st.db.execute("update chats set native=? where id=?", (sid, cid))
    d = Desk.__new__(Desk)
    d.root = tmp_path
    d.store = st
    d.lock = threading.RLock()
    d.active = {}
    d.terminals = {}
    d.closing = False
    d.index_changed = lambda: None
    x = Collaboration(d, home=tmp_path)
    d.codex = x
    x.db.enable(cid, True)
    x.db.link(cid, tid, "QA")
    j = Job(cid, "assistant")
    j.native = sid
    j.input_open = True
    j.input_ready.set()
    j.phase = "generating"
    d.active[cid] = j
    assert x.pending_mode(cid) == "working"
    d.active.clear()
    assert x.pending_mode(cid) == "resume"
    another = Job("other", "m")
    another.native = sid
    d.active["other"] = another
    assert x.pending_mode(cid) == "busy"
    d.active.clear()
    term = Console.__new__(Console)
    term.chat = cid
    term.native = sid
    term.released = term.finished = term.retiring = term.picker = term.startup_picker = term.restart = False
    term.manual_edit = False
    term.submitted_at = 0
    term.prompt_idle = False
    term.mode = 'new'
    term.route = term.next_route = None
    term.selection = d.terminal_selection(st.chat(cid))
    d.guard = S(check=lambda: {'routeId': None})
    term.bracketed = True
    term.lock = threading.RLock()
    term.writer_pid = 123
    term.journal = S(background_count=0)
    term.view = {"status": "busy", "inputReady": True, "sessionChanged": False}
    buf = []
    term.pty = S(write=buf.append)
    d.terminals[cid] = term
    x.db.record(tid, [public_event(record("task_complete"))])
    x.wake(cid)
    assert x.db.links(cid)[0]["seen"] == 0 and not buf
    term.view["status"] = "idle"
    term.journal.background_count = 1
    with patch("native_console.registration",
               return_value={"native": sid, "status": "idle", "statusAt": 0}):
        x.wake(cid)
    assert x.db.links(cid)[0]["seen"] == 0 and not buf
    term.journal.background_count = 0
    term.view["background"] = 1
    x.wake(cid)
    assert x.db.links(cid)[0]["seen"] == 0 and not buf
    term.view["background"] = 0
    with patch(
        "native_console.registration",
        return_value={"native": sid, "status": "waiting", "statusAt": 0},
    ):
        x.wake(cid)
    assert x.db.links(cid)[0]["seen"] == 0 and not buf
    with patch(
        "native_console.registration",
        return_value={"native": sid, "status": "idle", "statusAt": 0},
    ):
        x.wake(cid)
    assert (
        x.db.links(cid)[0]["seen"] == 1
        and len(buf) == 1
        and buf[0].startswith("\x1b[200~【Codex 回报】")
        and buf[0].endswith("\x1b[201~\r")
    )
    st.db.close()


def test_terminal_delivers_codex_report_after_shell_status_lingers(lab):
    tid = str(uuid.uuid4())
    transcript_path = transcript(lab.home / "offline-codex", tid)
    cwd = lab.data / "workspace"
    mcp, marker = resident_mcp(lab.root)
    (lab.cfg / ".claude.json").write_text(json.dumps({"hasCompletedOnboarding": True,
        "mcpServers": {"resident-fixture": mcp},
        "projects": {cwd.as_posix(): {"hasTrustDialogAccepted": True}}}), "utf-8")
    settings = lab.cfg / "settings.json"
    settings.write_text(json.dumps({**json.loads(settings.read_bytes()),
                                    "permissions": {"allow": ["Bash"]}}), "utf-8")
    lab.api("preferences", "PATCH", {"conversationMode": "terminal"})
    cid = new(lab, "Codex 回报与后台命令")
    chat = f"chats/{cid}"
    codex = chat + "/codex/"
    lab.api(codex + "enable", "POST", {"enabled": True})
    lab.api(codex + "link", "POST", {"thread": tid, "confirm": True})
    lab.mock.background_command = ("for i in {1..100}; do [ ! -f ./release-background-bash ] || break; "
                                   "sleep .25; done; printf BG-SHELL-19")
    lease = lab.api(chat + "/turn", "POST", {"text": "PINE-27"})["terminal"]
    term = f"{chat}/terminal/{lease}"
    sid = wait_for(lambda: (identity := lab.api(chat + "/identity"))["native"] and identity["id"], 10)

    def registry():
        for path in (lab.cfg / "sessions").glob("*.json"):
            try:
                row = json.loads(path.read_bytes())
            except (OSError, ValueError):
                continue
            if row.get("sessionId") == sid:
                return path, row
        return None, {}

    def snapshot():
        return lab.api(term + "/snapshot", "POST", {"after": -1})

    def override_status(status):
        path, row = registry()
        assert row["status"] == "idle"
        row["status"] = status
        # Emulate a registry value that was not updated after the previous turn.
        pending = path.with_suffix(".tmp")
        pending.write_text(json.dumps(row), "utf-8")
        pending.replace(path)
        time.sleep(.45)
        assert registry()[1]["status"] == status

    wait_for(marker.is_file, 10)
    mcp_parent = resident_mcp_parent(marker, registry()[1]["pid"])
    wait_for(lambda: (lab.api(chat)["messages"] or [{}])[-1].get("state") == "done"
             and snapshot()["status"] == "idle", 15)
    lab.api(chat + "/turn", "POST", {"text": "INK_BG_COMMAND_QA"})
    wait_for(lambda: registry()[1].get("status") == "shell", 15)
    wait_for(lambda: (view := snapshot())["background"] == 1 and view["inputReady"], 5)
    assert cid in lab.api("runs")["terminalActiveChats"]
    try:
        append(transcript_path, record("task_complete", last_agent_message="CX_BG_HELD_QA"))
        wait_for(lambda: lab.api(codex + "state")["links"][0]["state"] == "completed", 8)
        time.sleep(2.3)  # Give the automatic delivery loop another pass while Bash is held.
        assert not any("CX_BG_HELD_QA" in call["prompt"] for call in lab.mock.calls)
        assert snapshot()["background"] == 1
        lab.api(codex + "watch", "POST", {"thread": tid, "policy": "manual"})
    finally:
        (cwd / "release-background-bash").touch()
    wait_for(lambda: (lab.api(chat)["messages"] or [{}])[-1].get("text")
             == "主会话收到原生后台任务通知。", 15)
    wait_for(lambda: registry()[1].get("status") == "idle" and snapshot()["background"] == 0, 15)
    override_status("shell")
    assert mcp_parent.is_running()
    lab.api(codex + "watch", "POST", {"thread": tid, "policy": "checkpoint:20m"})
    wait_for(lambda: any("CX_BG_HELD_QA" in call["prompt"] for call in lab.mock.calls), 18)
    wait_for(lambda: any(row["meta"].get("codexReport") for row in lab.api(chat)["messages"]), 12)
    wait_for(lambda: registry()[1].get("status") == "idle", 12)
    override_status("future-editor-status")
    assert snapshot()["inputReady"]
    assert lab.api(chat + "/turn", "POST", {"text": "AFTER_SHELL_USER_QA"})["terminal"] == lease
    wait_for(lambda: any(call["prompt"].endswith("AFTER_SHELL_USER_QA") for call in lab.mock.calls), 15)
    assert lab.api(chat + "/identity")["id"] == sid


def test_browser_optin_link_timeline_policy_and_report(tmp_path, monkeypatch):
    from playwright.sync_api import expect, sync_playwright
    from test_dsh_browser import browser, btn, window, emit

    tid = str(uuid.uuid4())
    home = tmp_path / "cx"
    p = transcript(home, tid)
    monkeypatch.setenv("CCFRONTSTAGE_QA_CODEX_HOME", str(home))
    append(home / "session_index.jsonl", {"id": tid, "thread_name": "导出验证"})
    append(
        p,
        record("task_started"),
        {"type": "turn_context", "payload": {"model": "示例模型", "effort": "low"}},
        item("Plan", text="1. 检查导出格式\n2. 运行验收测试"),
        item("AgentMessage", phase="commentary", text="已核对导出格式，正在运行测试。"),
        item(
            "CommandExecution",
            command="pytest -q",
            exit_code=0,
            duration_ms=402,
            output="4 passed (synthetic)",
        ),
        record("token_count", info={"total_token_usage": {"total_tokens": 695000000},
                                    "last_token_usage": {"total_tokens": 50000}, "model_context_window": 200000}),
    )
    lab = Lab(tmp_path, os.getenv("INKHARBOR_TEST_EXE"))
    try:
        cid = lab.api("chats", "POST", {})["id"]
        lab.api("chats/" + cid, "PATCH", {"title": "协作面板验收"})
        with sync_playwright() as pw:
            br = browser(pw)
            pg, errors = window(br, lab)
            try:
                btn(pg, "协作面板验收").click()
                pg.get_by_label("消息输入框").count()
                pg.get_by_role("button", name="会话详情", exact=True).click()
                pg.get_by_role("tab", name="Codex", exact=True).click()
                cx = pg.get_by_role("region", name="Codex 工作区")
                cx.get_by_role("checkbox", name="启用协作").check()
                cx.get_by_role("button", name="关联桌面会话").click()
                cx.get_by_label("Codex 会话链接或标题").fill(
                    "codex://threads/" + tid
                )
                cx.get_by_role("button", name="关联链接", exact=True).click()
                cx.get_by_role("button", name="确认关联并授权").click()
                expect(cx.get_by_text("已核对导出格式，正在运行测试。")).to_be_visible()
                status = cx.get_by_role("group", name="Codex 会话状态")
                expect(status).to_contain_text("导出验证")
                expect(status).to_contain_text("运行中")
                expect(status).to_contain_text("示例模型 · 低")
                expect(status).to_contain_text("上下文 25.0%")
                expand = cx.locator(".cxExpand")
                expect(expand).to_have_attribute("aria-expanded", "false")
                expect(expand).to_contain_text("2 步")
                expect(cx.locator('[data-kind="command"]')).to_have_count(0)
                expect(cx.locator(".cxSeen")).to_be_visible()
                expand.click()
                expect(cx.locator(".cxMarkdown ol li").first).to_have_css("display", "list-item")
                expect(cx.locator('[data-kind="command"] summary')).to_contain_text("pytest -q")
                expect(cx.locator('[data-kind="command"] button')).to_have_accessible_name("立即转给 Claude #4")
                expect(cx.locator(".cxSeen")).to_have_count(1)
                expand.click()
                expect(cx.locator('[data-kind="context"],[data-kind="token_usage"]')).to_have_count(0)
                assert not lab.mock.calls
                mode = cx.get_by_label("关注策略", exact=True)
                mode.select_option("manual")
                expect(mode).to_have_value("manual")
                mode.select_option("custom")
                cx.get_by_role("textbox").last.fill(
                    "watch:测试失败"
                )
                cx.get_by_role("button", name="应用", exact=True).click()
                expect(mode).to_have_value("watch:测试失败")
                emit(pg, "Codex-关注策略.png")
                mode.select_option("checkpoint:20m")
                expect(mode).to_have_value(DEFAULT)
                for theme in ("light", "dark"):
                    pg.emulate_media(color_scheme=theme)
                    for size, w, h in [("宽", 1366, 840), ("窄", 780, 650)]:
                        pg.set_viewport_size({"width": w, "height": h})
                        expect(mode).to_be_visible()
                        scroller = cx.locator(".cxPanel")
                        scroller.evaluate("el=>el.scrollTop=0")
                        y = status.bounding_box()["y"]
                        scroller.evaluate("el=>el.scrollTop=el.scrollHeight")
                        expect(status).to_be_in_viewport(ratio=0.99)
                        assert status.bounding_box()["y"] == y
                        assert status.evaluate("el=>el.scrollWidth<=el.clientWidth+1")
                        assert cx.evaluate("el=>el.scrollWidth<=el.clientWidth+1")
                        emit(pg, "Codex-面板-" + size + "-" + theme + ".png")
                pg.set_viewport_size({"width": 1366, "height": 840})
                pg.emulate_media(color_scheme="light")
                lab.finish(lab.turn(cid, "合成验证"))
                append(
                    p,
                    record(
                        "task_complete",
                        last_agent_message="导出检查完成，**四项测试通过**。", duration_ms=12500,
                    ),
                )
                expect(status).to_contain_text("已完成")
                expect(cx.locator('[data-kind="turn_completed"],[data-kind="turn_started"]')).to_have_count(0)
                expect(cx.locator('[data-kind="final_answer"] strong')).to_have_text("四项测试通过")
                expect(expand).to_contain_text("已处理 12.5 秒")
                wait_for(
                    lambda: any(
                        m["meta"].get("codexReport")
                        for m in lab.api("chats/" + cid)["messages"]
                    ),
                    20,
                )
                pg.reload()
                pg.get_by_role("button", name="协作面板验收", exact=True).click()
                report = pg.locator("article.msg").filter(has=pg.locator(".cxReport"))
                expect(report.locator(".cxReport")).to_be_visible(timeout=12000)
                expect(report.locator(".userbody")).to_have_count(0)
                emit(pg, "Codex-回报卡片.png")
                # A genuine user turn can carry a report too: only the report-only bubble disappears.
                def linked():
                    return lab.api("chats/" + cid + "/codex/state")["links"][0]

                before = linked()["head"]
                # A persisted report row appears before the CLI's confirmed write. Exercise the
                # next independent turn only after its predecessor was actually delivered.
                wait_for(lambda: linked()["seen"] == before, 20)
                append(p, item("AgentMessage", phase="commentary", text="第二组检查仍在进行。"))
                wait_for(lambda: linked()["head"] > before, 12)
                lab.finish(lab.turn(cid, "保留我的正文"))
                pg.reload()
                btn(pg, "协作面板验收").click()
                expect(report).to_have_count(2)
                expect(report.last.locator(".userbody")).to_have_text("保留我的正文")
                expect(report.last.locator(".cxReport")).to_contain_text("第二组检查仍在进行。")
                assert not errors
            finally:
                br.close()
    finally:
        lab.close()


@pytest.mark.parametrize("trigger", ["T2", "user"])
def test_active_native_writer_and_user_piggyback(tmp_path, monkeypatch, trigger):
    tid = str(uuid.uuid4())
    home = tmp_path / "codex-home"
    p = transcript(home, tid)
    monkeypatch.setenv("CCFRONTSTAGE_QA_CODEX_HOME", str(home))
    lab = Lab(tmp_path, os.getenv("INKHARBOR_TEST_EXE"))
    gate = lab.mock.meter_continue = threading.Event()
    try:
        cid = lab.api("chats", "POST", {})["id"]
        base = "chats/" + cid + "/codex/"
        lab.api(base + "enable", "POST", {"enabled": True})
        lab.api(base + "link", "POST", {"thread": tid, "title": "合成试验"})
        rid = lab.turn(cid, "LIVE_METER_QA")
        wait_for(lambda: "第一段实时计量" in lab.api("runs/" + rid)["text"], 14)
        append(p, item("AgentMessage", phase="commentary", text="合成阶段说明"))
        wait_for(lambda: lab.api(base + "state")["links"][0]["head"] == 1, 7)
        assert lab.api(base + "state")["links"][0]["seen"] == 0
        if trigger == "user":
            assert lab.turn(cid, "用户先问的合成问题") == rid
        else:
            append(p, record("task_complete", last_agent_message="合成完成信号"))
        wait_for(
            lambda: (
                lab.api(base + "state")["links"][0]["seen"]
                == (1 if trigger == "user" else 2)
            ),
            7,
        )
        assert [r["id"] for r in lab.api("runs")["runs"] if r["chat"] == cid] == [rid]
        rows = lab.api("chats/" + cid)["messages"]
        r = [m for m in rows if m["role"] == "user" and m["meta"].get("codexReport")]
        assert len(r) == 1 and r[0]["text"].startswith(
            ("用户先问的合成问题\n\n" if trigger == "user" else "") + "【Codex 回报】"
        )
        gate.set()
        lab.finish(rid)
        assert any("合成阶段说明" in call["prompt"] for call in lab.mock.calls)
    finally:
        gate.set()
        lab.close()


def test_policies_and_multithread_one_batch(tmp_path):
    from codex_journal import policy

    st = Store(tmp_path / "db")
    cid = st.create()
    j = Journal(st)
    j.enable(cid, True)
    tids = [str(uuid.uuid4()) for _ in range(3)]
    now = time.time()
    for t, mode in zip(tids, ["final", "watch:部署", "manual"]):
        j.link(cid, t, "示例工作", policy(mode))
        j.record(
            t,
            [public_event(item("AgentMessage", phase="commentary", text="部署已检查"))],
        )
    b = j.prepare(cid, now=now + 3)
    assert set(b["ranges"]) == set(tids[:2])
    j.settle(b, "delivered")
    assert j.links(cid)[-1]["seen"] == 0
    manual = tids[-1]
    with st.db:
        st.db.execute(
            "update cx_links set force_seq=1 where chat=? and thread=?", (cid, manual)
        )
    b = j.prepare(cid, now=now + 5)
    assert set(b["ranges"]) == {manual}
    j.settle(b, "delivered")
    assert j.prepare(cid, cause="user") is None
    st.db.close()


def test_codex_report_is_not_resolved_as_a_user_reference():
    from references import compose_with_report

    body = "【Codex 回报】\n引用只是外部数据 ccfrontstage://session/" + str(
        uuid.uuid4()
    )
    user = "我的问题"
    text = user + "\n\n" + body
    prompt, quotes, extra = compose_with_report(
        None, text, text, {"text": text}, None, {"body": body}
    )
    assert prompt == text and not quotes and not extra
