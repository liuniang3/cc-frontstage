"""Counters, privacy, scope and synchronization using synthetic data only."""

import json
import os
import re
import subprocess
import time
import uuid
from datetime import datetime, timezone
from pathlib import Path
from urllib.error import HTTPError
import pytest
from engine import Problem, official_cli, cli_args
from metrics import Meter
from native_history import long_path, records
from quota import Quota, plans, SUBS, RENEW, NoRedirect
from test_dsh_sessions import lab, new, run, reject


def test_counters_idempotent_main_context_cumulative_cost():
    meter = Meter()
    usage = {
        "input_tokens": 30,
        "output_tokens": 4,
        "cache_read_input_tokens": 60,
        "cache_creation_input_tokens": 10,
    }
    for name in ["a", "b"]:
        msg = {"id": name, "model": "main", "usage": usage}
        meter.observe(
            {"type": "stream_event", "event": {"type": "message_start", "message": msg}}
        )
        meter.observe(
            {
                "type": "stream_event",
                "event": {"type": "message_delta", "usage": {"output_tokens": 9}},
            }
        )
        meter.observe({"type": "stream_event", "event": {"type": "message_stop"}})
        meter.observe({"type": "assistant", "message": msg})
        meter.observe({"type": "assistant", "message": msg})
    meter.observe(
        {
            "type": "assistant",
            "parent_tool_use_id": "child",
            "message": {"id": "sub", "model": "small", "usage": {"input_tokens": 8000}},
        }
    )
    assert (
        meter.snapshot()["steps"] == 3
        and meter.snapshot()["input"] == 8060
        and meter.snapshot()["output"] == 18
        and meter.snapshot()["contextUsed"] == 100
    )
    meter.observe(
        {
            "type": "result",
            "duration_ms": 990,
            "duration_api_ms": 3100,
            "total_cost_usd": 0.012,
            "modelUsage": {
                "main": {"contextWindow": 1000},
                "small": {"contextWindow": 10},
            },
            "usage": {"output_tokens": 82},
        }
    )
    data = meter.snapshot()
    assert (
        data["output"] == 82
        and data["contextWindow"] == 1000
        and data["reportedTotals"]["costUsd"] == 0.012
    )
    meter.final = {
        "modelUsage": {"small": {"contextWindow": 10}},
        "usage": {"output_tokens": -1},
        "total_cost_usd": float("nan"),
    }
    assert (
        "contextWindow" not in meter.snapshot()
        and "reportedTotals" not in meter.snapshot()
    )


def fake_plans():
    p = {
        "status": "active",
        "starts_at": "2020-01-01T00:00:00Z",
        "expires_at": "2099-12-30T00:00:00Z",
        "group": {
            "name": "合成 A",
            "platform": "anthropic",
            "daily_limit_usd": 10,
            "weekly_limit_usd": "50",
            "monthly_limit_usd": 200,
        },
        "daily_usage_usd": 3.2,
        "daily_window_start": "2026-12-07T03:40:00Z",
        "account_email": "NOT-FOR-UI",
    }
    return [
        p,
        {**p, "group": {**p["group"], "name": "合成 B", "platform": "claude"}},
        {**p, "group": {"platform": "gpt"}},
        {**p, "status": "archived"},
        {**p, "expires_at": "2021-01-01T00:00:00Z"},
    ]


def test_quota_per_user_windows_allowlist():
    now = 1796616000
    out = plans(fake_plans(), now)
    assert len(out) == 2 and "NOT-FOR-UI" not in json.dumps(out)
    daily = out[0]["windows"][0]
    assert (
        daily["used"] == 3.2
        and daily["limit"] == 10
        and daily["resetAt"] == 1796701200000
    )
    assert (
        out[0]["windows"][1]["used"] is None and out[0]["windows"][1]["resetAt"] is None
    )
    assert NoRedirect().redirect_request(None, None, None, None, None, None) is None


def test_quota_weekly_reset_is_independent_of_package_expiration():
    reset = datetime(2026, 12, 13, 16, 30, tzinfo=timezone.utc).timestamp()
    expiry = datetime(2026, 12, 20, 4, 15, 16, tzinfo=timezone.utc).timestamp()
    p = {
        **fake_plans()[0],
        "weekly_window_start": "2026-12-06T18:30:00+02:00",
        "expires_at": "2026-12-20T05:15:16+01:00",
    }
    now = reset - 3600

    def weekly(plan):
        return next(w for w in plan["windows"] if w["scope"] == "weekly")

    active = plans([p], now)[0]
    assert weekly(active)["resetAt"] == int(reset * 1000)
    assert active["expiresAt"] == int(expiry * 1000)
    assert weekly(plans([p], reset)[0])["resetAt"] is None
    ends_first = {**p, "expires_at": "2026-12-13T16:30:00Z"}
    last_window = plans([ends_first], now)[0]
    assert weekly(last_window)["resetAt"] is None
    assert last_window["expiresAt"] == int(reset * 1000)
    assert plans([ends_first], reset) == []


@pytest.mark.skipif(os.name != "nt", reason="Windows account encryption")
def test_quota_dpapi_renew_and_revoke(tmp_path):
    calls = []
    a = uuid.uuid4().hex
    b = uuid.uuid4().hex
    next_a = uuid.uuid4().hex
    next_b = uuid.uuid4().hex
    expired = False

    def transport(path, credential):
        calls.append(path)
        if path == RENEW:
            assert credential == b
            return {"access_token": next_a, "refresh_token": next_b}
        assert path == SUBS
        if expired and credential == a:
            raise Problem("expired", 401)
        assert credential in (a, next_a)
        return fake_plans()

    q = Quota(tmp_path, transport)
    assert not q.status()["bound"] and not calls
    with pytest.raises(Problem):
        q.bind({"access": "sk-" + a})
    obj = q.bind({"access": a, "refresh": b})
    assert obj["bound"] and len(obj["plans"]) == 2
    assert all(x.encode() not in q.path.read_bytes() for x in (a, b))
    assert a not in json.dumps(obj) and b not in json.dumps(obj)
    expired = True
    q = Quota(tmp_path, transport)
    assert q.status()["bound"] and calls == [SUBS, SUBS, RENEW, SUBS]
    q.status()
    assert len(calls) == 4
    q.transport = lambda *x: (_ for _ in ()).throw(Problem("offline", 502))
    q.last = 0
    stale = q.status()
    assert stale["at"] and stale["note"] and len(stale["plans"]) == 2
    with pytest.raises(Problem):
        q.bind({"access": uuid.uuid4().hex})
    q.forget()
    assert not q.path.exists() and q.status() == {
        "bound": False,
        "note": "",
        "plans": [],
        "at": None,
    }


def seed(cfg, folder, *, alias=None, archived=False, child=False):
    sid = str(uuid.uuid4())
    d = long_path(cfg / "projects") / re.sub("[^a-zA-Z0-9]", "-", str(alias or folder))
    d.mkdir(parents=True, exist_ok=True)
    a, b, c = [str(uuid.uuid4()) for _ in range(3)]
    shared = {
        "sessionId": sid,
        "cwd": str(folder),
        "timestamp": "2026-01-30T00:00:00Z",
        "isSidechain": child,
    }
    rows = [
        dict(shared, type="api-request-route", env="DO-NOT-IMPORT"),
        dict(
            shared,
            uuid=a,
            parentUuid=None,
            type="user",
            message={"role": "user", "content": "测试原生记录"},
        ),
        dict(
            shared, type="attachment", uuid=b, parentUuid=a, attachment="DO-NOT-IMPORT"
        ),
        dict(
            shared,
            uuid=c,
            parentUuid=b,
            type="assistant",
            message={
                "role": "assistant",
                "id": "msg",
                "model": "test",
                "content": [
                    {"type": "thinking", "thinking": "DO-NOT-IMPORT"},
                    {"type": "tool_use", "input": {"text": "DO-NOT-IMPORT"}},
                    {"type": "text", "text": "可见答复"},
                ],
            },
        ),
        dict(shared, type="custom-title", customTitle="原生记录"),
    ]
    if archived:
        rows.append(dict(shared, type="archived"))
    (d / (sid + ".jsonl")).write_text("\n".join(map(json.dumps, rows)) + "\n", "utf-8")
    return sid


def test_exact_project_discovery_archive_delete_and_refresh(lab):
    folder = lab.root / "A 研究"
    folder.mkdir()
    child = folder / "nested"
    child.mkdir()
    other = lab.root / "A!研究"
    other.mkdir()
    a = seed(lab.cfg, folder)
    seed(lab.cfg, other, alias=folder)
    seed(lab.cfg, child)
    seed(lab.cfg, folder, child=True)
    seed(lab.cfg, folder, archived=True)
    hidden = seed(lab.cfg, folder)
    idx = (
        next(long_path(lab.cfg / "projects").glob("*/" + hidden + ".jsonl")).parent
        / "sessions-index.json"
    )
    idx.write_text(
        json.dumps({"entries": [{"sessionId": hidden, "isArchived": True}]}), "utf8"
    )
    result = lab.api("projects", "POST", {"path": str(folder)})
    p = result["project"]
    assert result["scan"]["added"] == 1
    path = f"projects/{p['id']}/refresh"
    chats = lab.api("chats")["chats"]
    assert len(chats) == 1
    cid = chats[0]["id"]
    d = lab.api("chats/" + cid)
    assert (
        d["routeChanged"]
        and [m["text"] for m in d["messages"]] == ["测试原生记录", "可见答复"]
        and "DO-NOT-IMPORT" not in json.dumps(d)
    )
    lab.api("chats/" + cid, "PATCH", {"title": "保留的标题"})
    lab.api("sidebar/chats/" + cid, "PATCH", {"pinned": True})
    assert lab.api(path, "POST", {})["added"] == 0
    assert lab.api("chats/" + cid)["title"] == "保留的标题"
    assert lab.api("chats/" + cid + "/identity")["id"] == a
    lab.api("chats/" + cid, "PATCH", {"archived": True})
    assert lab.api(path, "POST", {})["added"] == 0
    assert lab.api("chats/" + cid)["archived"]
    lab.api("chats/" + cid, "DELETE", {})
    seed(lab.cfg, folder)
    assert (
        lab.api(path, "POST", {})["added"] == 1 and len(lab.api("chats")["chats"]) == 1
    )
    reject(400, lambda: lab.api(path, "POST", {"path": str(other)}))
    assert not lab.mock.calls


def native_turn(lab, folder):
    sid = str(uuid.uuid4())
    args = [*official_cli(), "--print", "--session-id", sid]
    p = subprocess.run(
        args, cwd=folder, env=lab.env, input=b"PINE-27", capture_output=True, timeout=30
    )
    assert p.returncode == 0
    return sid


def test_detect_real_cli_and_resume_in_place(lab):
    folder = lab.root / "direct"
    folder.mkdir()
    sid = native_turn(lab, folder)
    result = lab.api("projects", "POST", {"path": str(folder)})
    p = result["project"]
    assert result["scan"]["added"] == 1
    c = lab.api("chats")["chats"][0]["id"]
    assert lab.api("chats/" + c + "/identity")["id"] == sid
    route = lab.api("health")["routeId"]
    r = lab.api(
        "chats/" + c + "/turn",
        "POST",
        {"text": "RECALL_MARKER", "confirmLegacyRoute": route},
    )["run"]
    done, frames = lab.finish(r)
    assert (
        done["state"] == "done"
        and "PINE-27" in done["text"]
        and done["meta"]["steps"] >= 1
    )
    assert (
        lab.api("chats/" + c + "/identity")["id"] == sid
        and not lab.api("chats/" + c)["routeChanged"]
    )
    lab.api("projects/" + p["id"] + "/refresh", "POST", {})
    assert len(lab.api("chats/" + c)["messages"]) == 4


def test_terminal_print_exclusion_and_real_native_ui(lab):
    folder = lab.root / "project"
    folder.mkdir()
    p = lab.api("projects", "POST", {"path": str(folder)})["project"]["id"]
    c = new(lab, "PTY", p)
    path = "chats/" + c + "/terminal"
    confirm = {"confirmNative": True, "expectedRoute": lab.api("health")["routeId"]}
    assert lab.api(path)["kind"] == "empty"
    rid = lab.turn(c, "SLOW_REQUEST")
    assert lab.api(path)["kind"] == "print"
    reject(409, lambda: lab.api(path, "POST", confirm))
    lab.api("runs/" + rid + "/stop", "POST", {})
    lab.finish(rid)
    # Native onboarding is independent of directory trust. Skip theme selection only in this isolated test profile.
    (lab.cfg / ".claude.json").write_text(
        json.dumps({"hasCompletedOnboarding": True}), encoding="utf-8"
    )
    run(lab, c, "PINE-27")
    sid = lab.api("chats/" + c + "/identity")["id"]
    other = new(lab, "与终端并行的会话", p)
    other_run = lab.turn(other, "SLOW_REQUEST")
    r = lab.api(path, "POST", {})  # A different live print session does not block a terminal.
    term = path + "/" + r["lease"]
    assert r["mode"] == "resume"
    try:
        assert lab.api("health")["terminalChats"] == [c]
        assert {entry["id"] for entry in lab.api("runs")["runs"]} == {other_run}
        lab.api(f"runs/{other_run}/stop", "POST", {})
        assert lab.finish(other_run)[0]["state"] == "stopped"
        assert lab.finish(lab.turn(other, "并行终端测试"))[0]["state"] == "done"
        assert lab.api(path)["kind"] == "owned"
        reject(409, lambda: lab.turn(c, "NEVER_SENT"))
        reject(400, lambda: lab.api(term + "/input", "POST", {"cols": 1, "rows": 9}))
        lab.api(term + "/input", "POST", {"cols": 100, "rows": 27})
        rev = 0
        raw = ""
        accepted = False
        end = time.monotonic() + 22
        while time.monotonic() < end:
            chunk = lab.api(term + "/poll", "POST", {"after": rev})
            rev = chunk["rev"]
            raw += chunk["data"]
            time.sleep(0.1)
            if not accepted and "trust" in raw.lower():
                # Trust ONLY the freshly created synthetic test directory in the real CLI dialog.
                lab.api(term + "/input", "POST", {"text": "\x1b[B"})
                time.sleep(0.25)
                lab.api(term + "/input", "POST", {"text": "\r"})
                accepted = True
            if "PINE-27" in raw:
                break
        assert "\x1b[" in raw and "PINE-27" in raw
        assert (
            lab.api(path)["kind"] == "owned"
            and lab.api("chats/" + c + "/identity")["id"] == sid
        )
        # Type into the real CLI, not the GUI: check the on-disk turn before closing it.
        time.sleep(0.7)
        lab.api(term + "/input", "POST", {"text": "RECALL_MARKER_FROM_TUI"})
        time.sleep(0.3)
        lab.api(term + "/input", "POST", {"text": "\r"})
        logfile = next(long_path(lab.cfg / "projects").glob("*/" + sid + ".jsonl"))
        end = time.monotonic() + 18
        while time.monotonic() < end:
            rows = records(logfile, folder)[1]
            if (
                any(r[2] == "RECALL_MARKER_FROM_TUI" for r in rows)
                and rows[-1][1] == "assistant"
                and "PINE-27" in rows[-1][2]
            ):
                break
            time.sleep(0.2)
        else:
            pytest.fail("native round did not settle")
    finally:
        lab.api(term + "/close", "POST", {})
    assert not lab.api("health")["terminalChat"]
    assert lab.api(path)["kind"] == "idle"
    assert len(lab.api("chats/" + c)["messages"]) == 6
    assert lab.api("chats/" + c)["messages"][-2]["text"] == "RECALL_MARKER_FROM_TUI"


def test_attach_existing_background_without_stopping_worker(lab):
    folder = lab.root / "background"
    folder.mkdir()
    (lab.cfg / ".claude.json").write_text(
        json.dumps(
            {
                "hasCompletedOnboarding": True,
                "projects": {folder.as_posix(): {"hasTrustDialogAccepted": True}},
            }
        ),
        "utf-8",
    )
    cmd = official_cli()
    opts = {"cwd": folder, "env": lab.env, "capture_output": True, "timeout": 18}
    r = subprocess.run([*cmd, "--bg", "PINE-27"], **opts)
    assert r.returncode == 0
    short = (
        re.search(rb"(?<![0-9a-f])[0-9a-f]{8}(?![0-9a-f])", r.stdout).group().decode()
    )
    term = None
    try:
        end = time.monotonic() + 16
        while time.monotonic() < end:
            arr = json.loads(
                subprocess.run(
                    [*cmd, "agents", "--json", "--cwd", str(folder)], **opts
                ).stdout
            )
            matches = [
                x
                for x in arr
                if x.get("id") == short
                and x.get("kind") == "background"
                and x.get("status") == "idle"
            ]
            # CLI can report idle before its first JSONL flush. Wait for the
            # record so this checks discovery rather than writer timing.
            if matches:
                logs = list(long_path(lab.cfg / "projects").glob("*/" + matches[0]["sessionId"] + ".jsonl"))
                if logs and records(logs[0], folder):
                    break
            time.sleep(0.25)
        else:
            pytest.fail("fixture background session not ready")
        sid = matches[0]["sessionId"]
        result = lab.api("projects", "POST", {"path": str(folder)})
        p = result["project"]
        assert result["scan"]["added"] == 1
        c = lab.api("chats")["chats"][0]["id"]
        path = "chats/" + c + "/terminal"
        assert lab.api(path)["kind"] == "background"
        reject(409, lambda: lab.turn(c, "NOT_SENT"))
        route = lab.api("health")["routeId"]
        r = lab.api(
            path,
            "POST",
            {
                "confirmNative": True,
                "expectedRoute": route,
                "confirmLegacyRoute": route,
            },
        )
        term = path + "/" + r["lease"]
        assert r["mode"] == "attach"
        raw = ""
        rev = 0
        end = time.monotonic() + 14
        while time.monotonic() < end:
            chunk = lab.api(term + "/poll", "POST", {"after": rev})
            rev = chunk["rev"]
            raw += chunk["data"]
            time.sleep(0.15)
            if "PINE-27" in raw:
                break
        assert "\x1b[" in raw and "PINE-27" in raw
        lab.api(term + "/close", "POST", {})
        term = None
        assert lab.api(path)["kind"] == "background"
        assert lab.api("chats/" + c + "/identity")["id"] == sid
    finally:
        if term:
            lab.api(term + "/close", "POST", {})
        subprocess.run([*cmd, "stop", short], **opts)


def test_existing_project_refresh_on_startup_and_missing_folder(lab):
    live = lab.root / "existing"
    live.mkdir()
    gone = lab.root / "disconnected"
    gone.mkdir()
    for folder in (live, gone):
        lab.api("projects", "POST", {"path": str(folder)})
    gone.rmdir()
    sid = seed(lab.cfg, live)
    lab.halt()
    lab.start()
    res = lab.api("projects/refresh-known", "POST", {})
    assert res["added"] == 1 and res["skipped"] == 1
    cid = lab.api("chats")["chats"][0]["id"]
    assert lab.api("chats/" + cid + "/identity")["id"] == sid
    assert lab.api("projects/refresh-known", "POST", {}) == {
        "added": 0,
        "updated": 0,
        "skipped": 0,
    }


def test_meter_unsettled_child_events_and_authoritative_results(monkeypatch):
    times = iter([1.0, 1.1, 1.4, 1.5, 2.2])
    monkeypatch.setattr("metrics.time.monotonic", lambda: next(times))
    meter = Meter()

    def frame(typ, parent=None, **fields):
        meter.observe({"type": "stream_event", "parent_tool_use_id": parent, "event": {"type": typ, **fields}})

    main = {"id": "main", "model": "claude-opus-5-5", "usage": {"input_tokens": 100_000, "output_tokens": 0}}
    child = {"id": "bg", "model": "claude-haiku-5-5", "usage": {"input_tokens": 20_000,
             "cache_read_input_tokens": 40_000, "cache_creation_input_tokens": 8000,
             "cache_creation": {"ephemeral_1h_input_tokens": 5000}}}
    frame("message_start", message=main)
    frame("message_start", "agent-1", message=child)
    frame("message_delta", usage={"output_tokens": 2000})
    frame("message_stop")
    meter.observe({"type": "assistant", "message": main})  # replay with zero output
    snapshot = meter.snapshot()
    assert snapshot["contextUsed"] == 100000 and snapshot["output"] == 2000
    assert snapshot["cacheRead"] == 40000 and snapshot["steps"] == 2
    assert snapshot["estimatedCostUsd"] == pytest.approx(.443775)
    meter.observe({"type": "result", "total_cost_usd": .7,
                   "modelUsage": {main["model"]: {"inputTokens": 100000, "outputTokens": 2000,
                       "cacheReadInputTokens": 0, "cacheCreationInputTokens": 0, "contextWindow": 1000000}}})
    frame("message_delta", "agent-1", usage={"output_tokens": 4000})
    extra = meter.snapshot()
    assert extra["reportedTotals"]["costUsd"] == .7
    assert extra["unsettledUsage"]["output"] == 4000 and extra["unsettledUsage"]["input"] == 20000
    assert extra["estimatedCostUsd"] == pytest.approx(.005775)
    assert extra["contextWindow"] == 1000000 and extra["contextModel"] == main["model"]
    frame("message_stop", "agent-1")
    meter.observe({"type": "result", "total_cost_usd": .745, "modelUsage": {}})
    assert meter.snapshot()["reportedTotals"]["costUsd"] == .745
    assert "unsettledUsage" not in meter.snapshot()


def test_journal_reads_only_appended_complete_native_rows(tmp_path, monkeypatch):
    from terminal_journal import TerminalJournal
    from uuid import uuid4

    sid = str(uuid4())
    journal_path = tmp_path / (sid + ".jsonl")
    agents = journal_path.with_suffix("") / "subagents"
    agents.mkdir(parents=True)
    monkeypatch.setattr("terminal_journal.transcript_paths", lambda folder, native: [journal_path])
    make = lambda typ, **extra: {"type": typ, "sessionId": sid, "uuid":str(uuid4()),
                                  "timestamp": "2026-12-10T08:00:00Z", **extra}
    journal_path.write_text(json.dumps(make("user", message={"content":"old"})) + "\n", "utf-8")
    view = TerminalJournal(tmp_path, sid, "route-fixture")
    fresh = make("user", message={"content":"new"})
    with journal_path.open("a", encoding="utf-8") as out:
        out.write(json.dumps(fresh))
    assert view.poll("busy") == []
    with journal_path.open("a", encoding="utf-8") as out:
        out.write("\n")
        out.write(json.dumps(make("api-request-route", credential="DO-NOT-EXPOSE")) + "\n")
    got = view.poll("busy")
    assert len(got)==1 and got[0][1]=="new" and got[0][5]=="running"
    child = make("assistant", isSidechain=True, message={"model":"claude-haiku-5-5", "id":"child",
                      "content":[{"type":"text", "text":"子代理内容"}], "usage":{"input_tokens":50,"output_tokens":8}})
    (agents/"agent-a.jsonl").write_text(json.dumps(child)+"\n",'utf-8')
    with journal_path.open("a", encoding="utf-8") as out:
        for value in (make("assistant", message={"model":"claude-opus-5-5", "id":"main",
                              "content":[{"type":"text","text":"主回答"}],"usage":{"input_tokens":200,"output_tokens":12}}),
                      make("system", subtype="turn_duration", durationMs=1000)):
            out.write(json.dumps(value)+"\n")
    got = view.poll("idle")
    assert len(got) == 1 and got[0][3] == "主回答" and got[0][5] == "done"
    meta=got[0][7]
    assert meta["input"] == 250 and meta["output"] == 20 and meta["contextUsed"] == 200
    assert any(x.get("preview") == "子代理内容" for x in meta["activity"]["events"])
    assert "DO-NOT-EXPOSE" not in str(got) and view.poll("idle") == []


def test_terminal_journal_partial_records_and_transport_stay_private(tmp_path, monkeypatch):
    from terminal_journal import TerminalJournal

    sid = str(uuid.uuid4())
    p = tmp_path / f"{sid}.jsonl"
    monkeypatch.setattr("terminal_journal.transcript_paths", lambda folder, native: [p] if p.exists() else [])
    journal = TerminalJournal(tmp_path, sid, "fixture")

    def entry(kind, content):
        return {"type": kind, "uuid": str(uuid.uuid4()), "sessionId": sid, "message": {"content": content,
                "id": "msg-synthetic", "model": "claude-opus-5-5", "usage": {"input_tokens": 34, "output_tokens": 18}}}

    def ndjson(row):
        return (json.dumps(row, ensure_ascii=False) + "\n").encode()

    user = entry("user", "真正文")
    answer = entry("assistant", "真实回复")
    payload = ndjson(answer)
    p.write_bytes(ndjson(user) + b'{bad json}\n' + ndjson({**entry("api-request-route", "RAW_TRANSPORT_FIXTURE"),
        "credential": {"secret": "NEVER_PROJECT_THIS"}}) + payload[:15])
    (pending,) = journal.poll("busy")
    assert pending[1] == user["message"]["content"] and pending[3] == ""
    with p.open("ab") as f:
        f.write(payload[15:])
    (finished,) = journal.poll("idle", closing=True)
    assert finished[3] == answer["message"]["content"]
    assert finished[-1]["unreportedTerminal"] and finished[-1]["estimatedCostUsd"] > 0
    assert "NEVER_PROJECT_THIS" not in repr(finished) and "RAW_TRANSPORT_FIXTURE" not in repr(finished)
    # A checkpoint can still arrive during a final drain. Its value is authoritative.
    with p.open("ab") as f:
        f.write(ndjson({"type": "cost-state", "totalCostUSD": .27}))
    (settled,) = journal.poll("idle", closing=True)
    assert settled[-1]["reportedTotals"]["costUsd"] == .27
    assert "estimatedCostUsd" not in settled[-1] and "unreportedTerminal" not in settled[-1]


def test_terminal_cost_retains_late_child_when_new_turn_has_started(tmp_path, monkeypatch):
    from terminal_journal import TerminalJournal

    sid = str(uuid.uuid4())
    main = tmp_path / f"{sid}.jsonl"
    agent_dir = main.with_suffix("") / "subagents"
    agent_dir.mkdir(parents=True)
    child = agent_dir / "agent-first.jsonl"
    monkeypatch.setattr("terminal_journal.transcript_paths", lambda *_: [main] if main.exists() else [])

    def put(path, kind, second, **fields):
        with path.open("a", encoding="utf8") as f:
            f.write(json.dumps({"type": kind, "sessionId": sid, "uuid": str(uuid.uuid4()),
                "timestamp": f"2026-12-17T09:00:{second:02d}Z", **fields}) + "\n")

    def reply(path, mid, second, model="claude-sonnet-5-5", search=0):
        put(path, "assistant", second, message={"id": mid, "model": model, "content": "fixture",
            "usage": {"input_tokens": 10_000, "output_tokens": 100, "server_tool_use": {"web_search_requests": search}}})

    journal = TerminalJournal(tmp_path, sid, "test")
    put(main, "user", 1, message={"content": "first"})
    reply(main, "first", 2)
    put(main, "user", 3, message={"content": [{"type": "tool_result", "tool_use_id": "agent-tool"}]},
        toolUseResult={"agentId": "first", "isAsync": True})
    (first,) = journal.poll("busy")
    assert first[-1]["costLedger"]["pending"] == .021
    put(main, "user", 4, message={"content": "second"})
    reply(main, "second", 5)
    reply(child, "late", 6, "claude-haiku-5-5", search=1)
    reply(child, "late", 7, "claude-haiku-5-5", search=1)
    late, second = journal.poll("busy")
    assert late[1] == "first" and late[-1]["costLedger"]["pending"] == .03205
    assert second[1] == "second" and second[-1]["costLedger"]["pending"] == .021
    put(main, "cost-state", 8, totalCostUSD=.8)
    late, second = journal.poll("idle", closing=True)
    assert late[-1]["costLedger"]["allocatedEstimate"] == .03205
    assert second[-1]["costLedger"]["checkpoint"]["total"] == .8
    assert second[-1]["costLedger"]["unassigned"] == .74695
    assert second[-1]["costLedger"]["pending"] is None


def test_terminal_completion_notified_once_without_historical_or_interrupted_turns(tmp_path, monkeypatch):
    from terminal_journal import TerminalJournal

    sid = str(uuid.uuid4())
    path = tmp_path / f"{sid}.jsonl"
    monkeypatch.setattr("terminal_journal.transcript_paths", lambda folder, native: [path])

    def append(kind, content="", **extra):
        row = {"type": kind, "uuid": str(uuid.uuid4()), "sessionId": sid, "message": {"content": content}, **extra}
        with path.open("a", encoding="utf-8") as f:
            f.write(json.dumps(row) + "\n")

    append("user", "Imported history")
    append("assistant", "Old answer")
    append("system", subtype="turn_duration", durationMs=15)
    journal = TerminalJournal(tmp_path, sid, "fixture")
    assert not journal.poll("idle") and journal.completed == 0

    append("user", "New prompt")
    append("assistant", "Live answer")
    journal.poll("busy")
    assert journal.completed == 0
    append("system", subtype="turn_duration", durationMs=15)
    journal.poll("idle")
    assert journal.completed == 1
    append("system", subtype="turn_duration", durationMs=15)
    journal.poll("idle")
    assert journal.completed == 0

    append("user", "Cancelled prompt")
    append("assistant", "Partial answer")
    append("user", "[Request interrupted by user]")
    journal.poll("idle", interrupted=True)
    assert journal.completed == 0


def test_terminal_restart_retains_native_draft_and_uses_launch_options(lab):
    from test_turn_recovery import wait_for

    cwd = lab.data / "workspace"
    (lab.cfg / ".claude.json").write_text(json.dumps({"hasCompletedOnboarding": True,
        "projects": {cwd.as_posix(): {"hasTrustDialogAccepted": True}}}), "utf-8")
    settings = lab.cfg / "settings.json"
    original = settings.read_bytes()
    chat = "chats/" + new(lab, "终端草稿与选项")
    endpoint = chat + "/terminal"
    first = lab.api(endpoint, "POST", {})["lease"]
    term = f"{endpoint}/{first}"
    send = lambda op, body: lab.api(f"{term}/{op}", "POST", body)
    wait_for(lambda: send("snapshot", {"after":-1})["inputReady"], 15)
    send("send", {"text":"PINE-27"})
    wait_for(lambda: len(lab.api(chat)["messages"]) >= 2 and lab.api(endpoint)["status"] == "idle", 16)
    native = lab.api(chat + "/identity")["id"]
    send("input", {"text":"manual native draft"})
    wait_for(lambda: chat.split("/")[-1] in lab.api("runs")["terminalActiveChats"], 4)
    for key, value in (("model","sonnet"), ("effort","max")):
        assert lab.api(chat + "/options", "POST", {"key":key, "value":value})["applied"] == "pending"
    wait_for(lambda: send("snapshot", {"after":-1})["pendingOptions"], 4)
    assert lab.api(endpoint)["lease"] == first
    assert lab.api(chat + "/turn", "POST", {"text":"RECALL_MARKER"})["awaitingRestart"]
    send("input", {"text":"\x15"})
    second = wait_for(lambda: (lease := lab.api(endpoint).get("lease")) and lease != first and lease, 15)
    path = f"{endpoint}/{second}"
    wait_for(lambda: lab.api(path + "/snapshot", "POST", {"after":-1})["inputReady"], 15)
    lab.api(chat + "/turn", "POST", {"text":"RECALL_MARKER"})
    fresh = wait_for(lambda: next((c for c in lab.mock.calls if c["tools"] and c["prompt"].endswith("RECALL_MARKER")), None), 15)
    assert "sonnet" in fresh["model"] and fresh["effort"] == "max"
    wait_for(lambda: lab.api(chat)["messages"][-1]["text"] == "记得：PINE-27。", 12)
    assert lab.api(chat + "/identity")["id"] == native
    assert "manual native draft" not in fresh["prompt"] and settings.read_bytes() == original
    lab.api(path + "/close", "POST", {})


def test_terminal_draft_erasure_during_continuous_repaints(monkeypatch):
    from native_console import Console

    now = 10.0
    monkeypatch.setattr("native_console.time.monotonic", lambda: now)
    term = Console.__new__(Console)
    term.bracketed, term.picker = True, False
    term.view = {"inputReady": True}
    term.clear_draft()

    def key(text):
        term.last_use = now
        term.track_editor_input(text)

    logo = "\x1b[H\r\x1b[2C\x1b[1B\x1b[38;2;215;119;87m▐▛███▜▌\x1b[39m\x1b[24;1H\x1b[22;3H"
    key("甲乙")
    key("\x7f")
    assert term.manual_edit
    term.observe_erasure(logo)
    key("\x7f")
    assert not term.manual_edit   # no PTY quiet interval or redraw needed
    key("one two")
    key("\x15")
    assert not term.manual_edit

    key("\x1b[A")
    key("\x1b[D")
    key("\x15")
    term.observe_erasure("\x1b[H\x1b[7m7\x1b[27m\x1b[K" + logo)
    assert term.manual_edit
    key("\x1b[3~")
    for _ in range(8):
        now += .05
        term.observe_erasure(logo * 40)
    assert term.manual_edit
    # The empty editor redraw arrives split during a burst of unrelated
    # repaints, including a later inverse-video cursor from another region.
    term.observe_erasure(logo + "\x1b[H\r\x1b[2C\x1b[21B\x1b[")
    now += .02
    term.observe_erasure("7m \x1b[27m\x1b[K\r\x1b[18C\x1b[2B · ? for")
    now += .02
    term.observe_erasure(" shortcuts · ← for agents" + logo * 60 + "\x1b[7m ")
    assert not term.manual_edit

    key("\x1b[A")
    key("\x1b[3~")
    term.observe_erasure("\x1b[7m \x1b[27m? for shortcuts")  # literal draft text
    assert term.manual_edit
    term.observe_erasure("\x1b[7m \x1b[27m\x1b[K" + logo * 50)
    assert term.manual_edit  # a blank cursor without the footer proves nothing
    now += 1.01
    term.observe_erasure("\x1b[7m \x1b[27m\x1b[K · ? for shortcuts")
    assert term.manual_edit
    key("\x03")
    assert not term.manual_edit


def test_terminal_editor_erase_unlocks_only_empty_drafts(lab):
    from test_turn_recovery import wait_for

    cwd = lab.data / "workspace"
    (lab.cfg / ".claude.json").write_text(json.dumps({"hasCompletedOnboarding": True,
        "projects": {cwd.as_posix(): {"hasTrustDialogAccepted": True}}}), "utf-8")
    cid = new(lab, "终端草稿编辑")
    chat = f"chats/{cid}"
    endpoint = chat + "/terminal"
    lease = lab.api(endpoint, "POST", {})["lease"]
    term = f"{endpoint}/{lease}"

    def input_(key):
        lab.api(term + "/input", "POST", {"text":key})

    def expect_draft(present):
        try:
            wait_for(lambda: (cid in lab.api("runs")["terminalActiveChats"]) == present, 6)
        except AssertionError:
            raise AssertionError(repr(lab.api(term + "/poll","POST",{"after":0})["data"][-1800:])) from None

    def send(text):
        return lab.api(chat + "/turn", "POST", {"text":text})

    wait_for(lambda: lab.api(term + "/snapshot", "POST", {"after":-1})["inputReady"], 15)
    # Edit immediately in the welcome screen, before the first model turn.
    input_("甲乙")
    expect_draft(True)
    input_("\x7f")
    expect_draft(True)
    reject(409, lambda: send("MUST_NOT_REACH_CLI"))
    assert not lab.mock.calls and not lab.api(chat)["messages"]
    input_("\x7f")
    expect_draft(False)
    send("PINE-27")
    wait_for(lambda: len(lab.api(chat)["messages"]) == 2 and lab.api(endpoint)["status"] == "idle", 15)
    assert lab.api(chat)["messages"][0]["text"] == "PINE-27"

    lab.api(term + "/input", "POST", {"cols":45,"rows":20})
    after_resize = lab.api(term + "/poll", "POST", {"after":0})["rev"]
    input_("one two")
    wait_for(lambda: "one" in lab.api(term+"/poll", "POST", {"after":after_resize})["data"], 4)
    expect_draft(True)
    input_("\x17")
    reject(409, lambda: send("MUST_NOT_REACH_CLI"))
    input_("\x15")
    expect_draft(False)

    before_history = lab.api(term + "/poll", "POST", {"after":0})["rev"]
    input_("\x1b[A")  # Recall PINE-27.
    wait_for(lambda: "History 1/1" in lab.api(term+"/poll", "POST", {"after":before_history})["data"], 4)
    expect_draft(True)
    reject(409, lambda: send("MUST_NOT_REACH_CLI"))
    input_("\x1b[D")
    input_("\x15")     # Kill only the prefix, leaving the final digit.
    reject(409, lambda: send("MUST_NOT_REACH_CLI"))
    input_("\x1b[3~")  # Forward Delete removes the final digit.
    expect_draft(False)
    assert lab.api(endpoint)["lease"] == lease
    assert not any("MUST_NOT_REACH_CLI" in c["prompt"] for c in lab.mock.calls)
    assert lab.api("quit", "POST", {})["ok"]
    assert lab.proc.wait(timeout=9) == 0


def test_manual_background_shell_keeps_terminal_active_until_native_notification(lab):
    from native_console import ANSI
    from test_turn_recovery import wait_for

    cwd = lab.data / "workspace"
    (lab.cfg / ".claude.json").write_text(json.dumps({"hasCompletedOnboarding": True,
        "projects": {cwd.as_posix(): {"hasTrustDialogAccepted": True}}}), "utf-8")
    lab.api("preferences", "PATCH", {"conversationMode": "terminal"})
    cid = new(lab, "手动后台命令")
    chat = f"chats/{cid}"
    lease = lab.api(chat + "/turn", "POST", {"text": "PINE-27"})["terminal"]
    term = f"{chat}/terminal/{lease}"
    snap = lambda: lab.api(term + "/snapshot", "POST", {"after": -1})
    key = lambda text: lab.api(term + "/input", "POST", {"text": text})
    wait_for(lambda: (lab.api(chat)["messages"] or [{}])[-1].get("state") == "done"
             and snap()["status"] == "idle", 15)
    try:
        key("!")
        time.sleep(.25)
        key("for i in {1..120}; do [ ! -f ./release-manual-bash ] || break; sleep .25; done")
        time.sleep(.25)
        key("\r")
        wait_for(lambda: "ctrl+b to run in background" in ANSI.sub(
            lambda m: " " if m[0].endswith("G") else "",
            lab.api(term + "/poll", "POST", {"after": 0})["data"]), 10)
        key("\x02")
        wait_for(lambda: (view := snap())["status"] == "idle" and view["background"] == 1, 10)
        assert cid in lab.api("runs")["terminalActiveChats"]
        reject(409, lambda: lab.api("quit", "POST", {}))
    finally:
        (cwd / "release-manual-bash").touch()
    wait_for(lambda: snap()["status"] == "idle" and snap()["background"] == 0, 15)
    assert lab.api(chat + "/turn", "POST", {"text": "RECALL_MARKER"})["terminal"] == lease
    wait_for(lambda: lab.api(chat)["messages"][-1]["text"] == "记得：PINE-27。", 15)


def test_parallel_terminal_shutdown_waits_for_all_idle_writers():
    from threading import Barrier, Event, RLock
    from types import SimpleNamespace
    from service import Desk

    desk = Desk.__new__(Desk)
    desk.lock = RLock()
    desk.index_changed = lambda: None
    desk.codex = SimpleNamespace(shutdown=lambda: None)
    desk.active = {}
    ready = Barrier(4)
    terminals = {}
    for i in range(4):
        term = terminals[i] = SimpleNamespace(released=False, closed=Event(), mode='new')
        def stop(*, graceful, force, terminal=term):
            assert graceful
            ready.wait(2)
            terminal.closed.set()
            return True
        term.stop = stop
    desk.terminals = terminals
    desk.shutdown()
    assert all(t.closed.is_set() for t in terminals.values())


def test_terminal_stop_resume_and_native_clear(lab):
    import threading

    def wait(check, timeout=17):
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            if result := check():
                return result
            time.sleep(.12)
        pytest.fail("The isolated native CLI did not reach the expected state")

    cwd = lab.data / "workspace"
    (lab.cfg / ".claude.json").write_text(json.dumps({"hasCompletedOnboarding": True,
        "projects": {cwd.as_posix(): {"hasTrustDialogAccepted": True}}}), "utf-8")
    gate = lab.mock.meter_continue = threading.Event()
    cid = new(lab, "独立终端停止和切换")
    chat = f"chats/{cid}"
    endpoint = chat + "/terminal"
    r = lab.api(endpoint, "POST", {})
    assert r["mode"] == "new"
    term = endpoint + "/" + r["lease"]
    try:
        wait(lambda: lab.api(endpoint)["status"] == "idle" and "\x1b[?2004h" in lab.api(term + "/poll", "POST", {"after": 0})["data"])
        lab.api(term + "/send", "POST", {"text": "LIVE_METER_QA PINE-27"})
        wait(lambda: any("LIVE_METER_QA PINE-27" in call["prompt"] for call in lab.mock.calls))
        wait(lambda: lab.api(chat)["messages"] and lab.api(endpoint)["status"] != "idle")
        lab.api(term + "/interrupt", "POST", {})
        wait(lambda: lab.api(endpoint)["status"] == "idle")
        wait(lambda: lab.api(chat)["messages"][-1]["state"] == "stopped")
        gate.set()
        native = lab.api(chat + "/identity")["id"]
        lab.api(term + "/send", "POST", {"text": "RECALL_MARKER"})
        wait(lambda: "记得：PINE-27。" in lab.api(chat)["messages"][-1]["text"])
        wait(lambda: lab.api(endpoint)["status"] == "idle")
        size = len(lab.api(chat)["messages"])
        lab.api(term + "/send", "POST", {"text": "/clear"})
        wait(lambda: lab.api(endpoint)["sessionChanged"])
        reject(409, lambda: lab.api(term + "/send", "POST", {"text": "MUST_NOT_REACH_NEW_SESSION"}))
        reject(409, lambda: lab.turn(cid, "MUST_NOT_START_SECOND_WRITER"))
        assert lab.api(chat + "/identity")["id"] == native
        assert len(lab.api(chat)["messages"]) in (size, size + 2)  # /clear itself may be recorded in the old journal.
        assert not any("MUST_NOT" in c["prompt"] for c in lab.mock.calls)
    finally:
        gate.set()
        lab.api(term + "/close", "POST", {})
    assert run(lab, cid, "RECALL_MARKER")["text"] == "记得：PINE-27。"


def test_terminal_queued_receipt_can_arrive_before_older_typed_prompt(tmp_path, monkeypatch):
    from store import Store
    from terminal_journal import TerminalJournal

    sid = str(uuid.uuid4())
    p = tmp_path / (sid + '.jsonl')
    monkeypatch.setattr('terminal_journal.transcript_paths', lambda *_: [p] if p.exists() else [])
    local = Store(tmp_path / 'history.sqlite3')
    cid = local.create()
    journal = TerminalJournal(tmp_path, sid, 'fixture')

    def ingest(*items):
        with p.open('a', encoding='utf-8') as out:
            for item in items:
                out.write(json.dumps({'sessionId': sid, 'uuid': str(uuid.uuid4()), **item}) + '\n')
        local.save_terminal(cid, sid, 'fixture', journal.poll('busy'))
        return local.detail(cid)['messages']

    prefix = '2026-12-10T12:00:11.'
    rows = ingest(dict(type='queue-operation', operation='enqueue', content='Q', timestamp=prefix+'269Z'))
    queued = rows[0]['id']
    assert rows[0]['state'] == 'queued'
    rows = ingest(dict(type='user', message={'content':'A'}, promptSource='typed', timestamp=prefix+'018Z'),
                  dict(type='assistant', message={'content':'A answer'}, timestamp=prefix+'293Z'),
                  dict(type='system', subtype='turn_duration', timestamp=prefix+'307Z'),
                  dict(type='user', message={'content':'Q'}, promptSource='queued', timestamp=prefix+'479Z'),
                  dict(type='assistant', message={'content':'Q answer'}, timestamp=prefix+'907Z'))
    assert [m['text'] for m in rows] == ['A', 'A answer', 'Q', 'Q answer']
    assert rows[1]['meta']['replyTo'] == rows[0]['id']
    assert rows[2]['id'] == rows[3]['meta']['replyTo'] == queued
