import contextlib, json, os, pathlib, subprocess, sys, time, urllib.request, urllib.error
import pytest

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1]))
from engine import user_turn, Problem, Transcript, cli_args, explain_error
from offline_lab import Lab


@pytest.fixture(scope="module")
def lab(tmp_path_factory):
    root = tmp_path_factory.mktemp("lab")
    x = Lab(root, os.getenv("INKHARBOR_TEST_EXE"))
    yield x
    x.close()


def test_loopback_allocator_uses_browser_safe_ports_and_retries(monkeypatch):
    import errno
    import inkharbor
    offsets = iter((0, 1))
    calls = []
    monkeypatch.setattr(inkharbor.secrets, "randbelow", lambda count: next(offsets))

    def bind(address, handler):
        calls.append(address)
        if len(calls) == 1:
            raise OSError(errno.EADDRINUSE, "already in use")
        return address, handler

    assert inkharbor.open_local_server(bind, inkharbor.Handler) == (("127.0.0.1", 49153), inkharbor.Handler)
    assert calls == [("127.0.0.1", 49152), ("127.0.0.1", 49153)]


def test_native_version_and_free_check(lab):
    assert 49152 <= int(lab.origin.rsplit(":", 1)[1]) <= 65535
    before = len(lab.mock.calls)
    h = lab.api("check", "POST", {})
    assert h["cli"] and h["ready"] and h["route"] == "CC Switch → 示例供应商"
    assert len(lab.mock.calls) == before


def test_route_warning_does_not_block_cli(lab):
    cid = lab.api("chats", "POST", {})["id"]
    lab.setroute(False)
    try:
        assert not lab.api("health")["ready"]
        # Effective process route may still be inherited from the synthetic env.
        snap, _ = lab.finish(lab.turn(cid, "route warning fixture"))
        assert snap["state"] in ("done", "error") and lab.api(f"chats/{cid}")["messages"]
    finally:
        lab.setroute(True)


def test_native_stream_resume_isolation(lab):
    cid = lab.api("chats", "POST", {})["id"]
    s, frames = lab.finish(lab.turn(cid, "Remember PINE-27"))
    assert s["state"] == "done" and len({x["text"] for x in frames if x["text"]}) >= 2
    s, _ = lab.finish(lab.turn(cid, "RECALL_MARKER"))
    assert "PINE-27" in s["text"]
    assert lab.mock.calls[-1]["prior_marker"]
    other = lab.api("chats", "POST", {})["id"]
    s, _ = lab.finish(lab.turn(other, "RECALL_MARKER"))
    assert "没有见过" in s["text"]
    assert not lab.mock.calls[-1]["prior_marker"]
    assert all("Bash" in v["tools"] for v in lab.mock.calls)


def test_utf8_file_model_and_title(lab):
    cid = lab.api("chats", "POST", {})["id"]
    s, _ = lab.finish(
        lab.turn(
            cid, "FILE_MARKER", [{"name": "草稿.md", "text": "南山样本"}], "sonnet"
        )
    )
    assert s["state"] == "done" and "南山样本" in s["text"]
    assert "sonnet" in lab.mock.calls[-1]["model"]
    lab.api("chats/" + cid, "PATCH", {"title": "资料整理"})
    d = lab.api("chats/" + cid)
    assert (
        d["title"] == "资料整理"
        and d["messages"][0]["files"] == ["草稿.md"]
        and d["model"] == "sonnet"
    )


def test_stop_while_streaming_and_release(lab):
    cid = lab.api("chats", "POST", {})["id"]
    r = lab.turn(cid, "SLOW_REQUEST")
    rev = -1
    for _ in range(30):
        s = lab.api(f"runs/{r}?after={rev}")
        rev = s["rev"]
        if s["text"]:
            break
    assert s["state"] == "running" and s["text"]
    for path, method, d in [
        ("quit", "POST", {}),
        ("chats/" + cid, "DELETE", {}),
    ]:
        with pytest.raises(urllib.error.HTTPError) as ex:
            lab.api(path, method, d)
        assert ex.value.code == 409
    assert lab.turn(cid, "queued before explicit stop") == r
    assert lab.api("chats/" + cid)["messages"][-1]["state"] == "queued"
    lab.api("runs/" + r + "/stop", "POST", {})
    s, _ = lab.finish(r)
    assert s["state"] == "stopped" and "停止" in s["note"]
    s, _ = lab.finish(lab.turn(cid, "try again"))
    assert s["state"] == "done"


def test_authentication_failure_not_answer(lab):
    cid = lab.api("chats", "POST", {})["id"]
    s, _ = lab.finish(lab.turn(cid, "MOCK_401"))
    assert s["state"] == "error" and "认证" in s["note"] and not s["text"]
    assert not lab.api("health")["busy"]


def test_direct_call_403_distinguishes_interactive_only_provider(lab):
    for prompt, note in [('MOCK_403_CLIENT', '请使用原生终端方式'), ('MOCK_403_GENERIC', '拒绝了这次请求')]:
        cid = lab.api('chats', 'POST', {})['id']
        status, _ = lab.finish(lab.turn(cid, prompt))
        assert status['state'] == 'error' and note in status['note'] and '认证没有通过' not in status['note']
        # The official CLI can make more than one request while processing a
        # single turn. The workbench must not start a terminal or a second turn.
        assert len(lab.api(f'chats/{cid}')['messages']) == 2
        assert lab.api(f'chats/{cid}/terminal')['kind'] != 'owned'


def test_native_default_opus_and_sonnet_rates(lab):
    from metrics import FIELDS, estimate

    measured = []
    for alias in ('opus', 'sonnet'):
        for field in ('input', 'output', 'cacheRead'):
            lab.mock.rate_probe = FIELDS[field]
            cid = lab.api('chats', 'POST', {})['id']
            turn, _ = lab.finish(lab.turn(cid, 'PRICE_PROBE_QA', model=alias))
            model = lab.mock.calls[-1]['model']
            assert turn['state'] == 'done' and turn['meta']['reportedTotals'][field] == 1000
            amount = turn['meta']['reportedTotals']['costUsd']
            measured.append((model, field, amount, estimate(model, {field:1000})))
    assert all(expected == pytest.approx(actual) for _, _, actual, expected in measured), measured


def test_restart_and_delete(lab):
    cid = lab.api("chats", "POST", {})["id"]
    s, _ = lab.finish(lab.turn(cid, "remember PINE-27"))
    assert s["state"] == "done"
    old = lab.key
    lab.halt()
    lab.start()
    assert old != lab.key
    assert len(lab.api("chats/" + cid)["messages"]) == 2
    assert "PINE-27" in lab.finish(lab.turn(cid, "RECALL_MARKER"))[0]["text"]
    lab.api("chats/" + cid, "DELETE", {})
    assert cid not in {x["id"] for x in lab.api("chats")["chats"]}


def test_web_access_boundaries(lab):
    def fail(path, headers, method="GET", body=None):
        with pytest.raises(urllib.error.HTTPError) as ex:
            urllib.request.urlopen(
                urllib.request.Request(
                    lab.origin + path, data=body, headers=headers, method=method
                ),
                timeout=3,
            )
        return ex.value.code

    auth = {"Authorization": "Bearer " + lab.key}
    assert fail("/api/chats", {}) == 401
    assert fail("/api/chats", {**auth, "Origin": "https://external.invalid"}) == 403
    assert fail("/", {"Host": "external.invalid"}) == 403
    assert fail("/api/chats", auth, "POST", b"{}") == 403
    assert fail("/../engine.py", {}) == 404
    h = urllib.request.urlopen(lab.origin + "/").headers
    assert "frame-ancestors 'none'" in h["Content-Security-Policy"]
    assert h["Referrer-Policy"] == "no-referrer"


@pytest.mark.parametrize(
    "bad",
    [
        {},
        {"text": "a", "model": "--bad"},
        {"text": "\ud800"},
        {"text": "x", "files": [{"name": "../note.md", "text": "a"}]},
        {"text": "x", "files": [{"name": "CON.txt", "text": "abc"}]},
        {"text": "x", "files": [{"name": "n.txt", "data": "%%%"}]},
        {"files": [{"name": "a.md", "text": "\0"}]},
        {"files": [{}] * 5},
    ],
)
def test_validation(bad):
    with pytest.raises(Problem):
        user_turn(bad)


@pytest.mark.parametrize("message", ["", " \t\n", "　"])
def test_attachments_require_user_text(message):
    with pytest.raises(Problem, match="附件不会单独发送"):
        user_turn(
            {"text": message, "files": [{"name": "笔记.txt", "text": "附件内容"}]}
        )


def test_long_prompt_keeps_exact_text():
    text = "保持原文\n" * 6500
    assert len(text) > 24_000 and user_turn({"text": text})[2] == text


def test_native_attachment_stdin_has_no_inserted_instruction():
    body = "  只提取第二项。\n"
    assert user_turn({"text": body})[0] == user_turn({"text": body})[2] == body
    assert user_turn(
        {"text": body, "files": [{"name": "笔记.txt", "text": "附件内容"}]}
    )[2] == body


def test_native_arguments_and_separation():
    args = cli_args(["claude"], "uuid", False, "default")
    assert not set(args) & {"--tools", "--disallowedTools", "--safe-mode", "--strict-mcp-config", "--setting-sources", "--settings", "--disable-slash-commands"}
    assert args[args.index("--permission-mode") + 1] == "manual"
    assert "--dangerously-skip-permissions" not in args
    assert "--resume" not in args
    assert "--model" not in args
    assert "--session-id" in args
    assert "--resume" in cli_args(["claude"], "uuid", True, "opus")


def test_stream_normalization_no_duplicate_or_thinking():
    t = Transcript()
    t.feed(
        {
            "type": "stream_event",
            "event": {"type": "message_start", "message": {"id": "m1"}},
        }
    )
    t.feed(
        {
            "type": "stream_event",
            "event": {
                "type": "content_block_delta",
                "index": 0,
                "delta": {"type": "text_delta", "text": "abc"},
            },
        }
    )
    t.feed(
        {
            "type": "assistant",
            "message": {
                "id": "m1",
                "content": [
                    {"type": "text", "text": "abc"},
                    {"type": "thinking", "thinking": "private"},
                ],
            },
        }
    )
    t.feed({"type": "result", "subtype": "success", "result": "abc"})
    assert t.text == "abc"


def test_friendly_failures():
    for raw, expected in [
        ("rate_limit_error", "限流"),
        ("402", "额度"),
        ("ECONNRESET", "网络"),
        ("model not found", "模型"),
        ("no conversation found", "会话记录"),
    ]:
        assert expected in explain_error(raw)
    assert "super-secret" not in explain_error("unhandled super-secret")


def test_fixture_rate_limit_no_retry_loop(lab):
    cid = lab.api("chats", "POST", {})["id"]
    before = len(lab.mock.calls)
    s, _ = lab.finish(lab.turn(cid, "MOCK_429"))
    assert s["state"] == "error" and "限流" in s["note"]
    assert len(lab.mock.calls) == before + 1


def test_route_config_edges(tmp_path, monkeypatch):
    import engine, sqlite3, json

    cfg = tmp_path / "cfg"
    cfg.mkdir()
    cc = tmp_path / ".cc-switch"
    cc.mkdir()
    (cc / "settings.json").write_text('{"currentProviderClaude":"chosen"}')
    monkeypatch.setattr(pathlib.Path, "home", classmethod(lambda cls: tmp_path))
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(cfg))
    for k in (
        "ANTHROPIC_BASE_URL",
        "CLAUDE_CODE_USE_BEDROCK",
        "CLAUDE_CODE_USE_VERTEX",
        "CLAUDE_CODE_USE_FOUNDRY",
        "CLAUDE_CODE_USE_MANTLE",
    ):
        monkeypatch.delenv(k, raising=False)

    def cfgurl(s):
        (cfg / "settings.json").write_text(
            json.dumps({"env": {"ANTHROPIC_BASE_URL": s}})
        )

    cfgurl("https://api.pingcodes.cc")
    assert engine.route_status()["ready"]
    monkeypatch.setenv("ANTHROPIC_BASE_URL", "https://other.invalid")
    assert not engine.route_status()["ready"]
    monkeypatch.delenv("ANTHROPIC_BASE_URL")
    monkeypatch.setenv("CLAUDE_CODE_USE_BEDROCK", "1")
    assert not engine.route_status()["ready"]
    monkeypatch.delenv("CLAUDE_CODE_USE_BEDROCK")
    cfgurl("http://127.0.0.1:12345")
    c = sqlite3.connect(cc / "cc-switch.db")
    c.executescript(
        "CREATE TABLE providers(id,app_type,settings_config,is_current);CREATE TABLE proxy_config(app_type,listen_address,listen_port,auto_failover_enabled);"
    )
    c.execute(
        "insert into providers values(?,?,?,?)",
        (
            "chosen",
            "claude",
            json.dumps({"env": {"ANTHROPIC_BASE_URL": "https://api.pingcodes.cc"}}),
            1,
        ),
    )
    c.execute("insert into proxy_config values('claude','127.0.0.1',12345,1)")
    c.commit()
    assert not engine.route_status()["ready"]
    c.execute("update proxy_config set auto_failover_enabled=0")
    c.commit()
    assert engine.route_status()["ready"]
    (cc / "settings.json").write_text('{"currentProviderClaude":"different"}')
    assert not engine.route_status()["ready"]
    c.close()
    (cfg / "settings.json").write_text("{ broken")
    assert not engine.route_status()["ready"]


def test_missing_cli_and_incompatible_cli(tmp_path, monkeypatch):
    import engine

    monkeypatch.setattr(engine, "official_cli", lambda: None)
    assert not engine.cli_info(tmp_path)[0]
    monkeypatch.setattr(engine, "official_cli", lambda: [sys.executable])
    assert not engine.cli_info(tmp_path)[0]


def test_crash_recovery_visible_partial(tmp_path):
    from store import Store

    s = Store(tmp_path / "history.sqlite3")
    cid = s.create()
    mid, native, r = s.begin(cid, "run", [], "default")
    s.save(cid, mid, "部分内容", "running", "")
    s.db.close()
    s = Store(tmp_path / "history.sqlite3")
    msg = s.detail(cid)["messages"][-1]
    assert (
        msg["state"] == "stopped"
        and msg["text"] == "部分内容"
        and "未自动重发" in msg["note"]
    )
    s.db.close()


def test_switch_launcher_fixed_path_no_profile_mutation(tmp_path, monkeypatch):
    import engine

    monkeypatch.setattr(engine, "WIN", True)
    for var in ("ProgramFiles", "ProgramFiles(x86)"):
        monkeypatch.delenv(var, raising=False)
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path))
    assert engine.cc_switch_exe() is None
    with pytest.raises(Problem):
        engine.open_switch()
    exe = tmp_path / "Programs" / "CC Switch" / "cc-switch.exe"
    exe.parent.mkdir(parents=True)
    exe.touch()
    seen = []
    monkeypatch.setattr(
        engine.subprocess, "Popen", lambda argv, **kw: seen.append(argv)
    )
    engine.open_switch()
    assert seen == [[str(exe)]]
