import json
import pathlib
import os
import sys
import threading
import time

import psutil
import pytest

from engine import cli_args
from service import Desk, Job
from store import Store
from test_dsh_sessions import lab


@pytest.fixture
def root(tmp_path, monkeypatch):
    monkeypatch.setenv('CLAUDE_CONFIG_DIR', str(tmp_path / 'cfg'))
    monkeypatch.setenv('PYTHONUTF8', '1')
    monkeypatch.setenv('PYTHONPATH', str(pathlib.Path(__file__).resolve().parents[1]))
    return tmp_path


def fake_turn(root, text, cid=None, store=None):
    desk = Desk.__new__(Desk)
    desk.lock = threading.RLock()
    desk.active = {}
    desk.completed = []
    desk.on_task_finished = lambda: desk.completed.append(True)
    desk.store = store or Store(root / 'history.sqlite3')
    cid = cid or desk.store.create()
    mid, sid, resumed = desk.store.begin(cid, text, [], 'default')
    job = Job(cid, mid, 'plan')
    job.model_selection = 'default'
    job.native = sid
    chat = desk.store.chat(cid)
    fork = (chat['fork_native'], chat['fork_anchor']) if chat['fork_native'] else None
    args = cli_args([sys.executable, str(pathlib.Path(__file__).with_name('offline_lab.py')), '--fake-cli'],
                    sid, resumed, 'default', access='plan', native_access='plan', fork=fork)
    threading.Thread(target=desk._run, args=(job, args, text, sid, root), daemon=True).start()
    return desk, job, sid, args


def wait_for(predicate, seconds=6):
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        if value := predicate():
            return value
        time.sleep(.03)
    raise AssertionError("fixture never reached expected state")


@pytest.mark.parametrize('trigger', ['ERROR_LINGER', 'SUCCESS_LINGER'])
def test_result_does_not_kill_background_or_discard_followup(root, trigger):
    desk, job, sid, _ = fake_turn(root, trigger)
    try:
        wait_for(lambda: job.phase == 'background' and desk.completed)
        assert len(desk.completed) == 1
        child = int((root / 'fixture-child.pid').read_text())
        assert not job.done.wait(2.2) and psutil.pid_exists(child)
        assert job.text == '已生成的正文' and job.meta['nativeResults'] == 1
        assert desk.store.chat(job.chat)['native'] == sid
        (root / 'release-fixture-child').touch()
        assert job.done.wait(7), job.snapshot()
        assert len(desk.completed) == (1 if trigger == 'ERROR_LINGER' else 2)
        replies = [r for r in desk.store.detail(job.chat)['messages'] if r['role'] == 'assistant']
        assert any(e.get('preview') == 'Fixture child completed' for e in replies[0]['meta']['activity']['events'])
        assert job.meta['input'] == 123 and job.meta['output'] == 45
        assert job.meta['reportedTotals']['costUsd'] == .25
        assert desk.store.detail(job.chat)['messages'][-1]['text'] == job.text
        if trigger == 'ERROR_LINGER':
            assert job.state == 'error' and '上游限流' in job.note
            assert 'Request rejected (429)' in job.note and 'fixture stderr' in job.note
            assert '[已过滤]' in job.note and 'fixture-secret' not in job.note
        else:
            assert job.state == 'done' and job.meta['nativeResults'] == 2
            assert [r['text'] for r in replies] == ['已生成的正文', '已收到后台结果']
            assert all(r['state'] == 'done' for r in replies)
    finally:
        job.stop('user')


def test_explicit_stop_after_result_terminates_only_owned_tree(root):
    desk, job, sid, _ = fake_turn(root, 'SUCCESS_LINGER')
    wait_for(lambda: job.phase == 'background')
    child = int((root / 'fixture-child.pid').read_text())
    job.stop('user')
    assert job.done.wait(5) and job.state == 'stopped'
    wait_for(lambda: not psutil.pid_exists(child))
    assert desk.store.chat(job.chat)['native'] == sid and job.text == '已生成的正文'
    assert any('用户停止' in e.get('status', '') for e in job.meta['activity']['events'])


@pytest.mark.parametrize(('trigger', 'total'), [('COST_ABORT_STATE', .6), ('COST_LATE_STATE', .53)])
def test_print_cost_state_reconciles_missing_result_or_late_background(root, trigger, total):
    desk, job, _, _ = fake_turn(root, trigger)
    assert job.done.wait(7)
    (reply,) = [m["meta"] for m in desk.store.detail(job.chat)["messages"] if m["role"] == "assistant"]
    bill = reply["costLedger"]
    assert reply["reportedTotals"]["costUsd"] == bill["checkpoint"]["total"] == total
    assert bill["exact"] == total and bill["pending"] is None
    assert reply["steps"] == (2 if trigger == 'COST_LATE_STATE' else 1)


@pytest.mark.parametrize('trigger, expected', [('RESULT_NO_JOURNAL', 'done'),
    ('RESULT_NO_UUID', 'done'), ('ERROR_NO_JOURNAL', 'error'), ('RESULT_WRONG_ID', 'error')])
def test_init_and_result_bind_without_transcript_scan(root, monkeypatch, trigger, expected):
    def unexpected(*args):
        pytest.fail("must not scan when a result was received")
    monkeypatch.setattr('service.confirmed_turn', unexpected)
    desk, job, sid, _ = fake_turn(root, trigger)
    assert job.done.wait(5) and job.state == expected
    binds = trigger != 'RESULT_WRONG_ID'
    assert desk.store.chat(job.chat)['native'] == (sid if binds else None)
    _, follow, other, args = fake_turn(root, 'CONTINUE', job.chat, desk.store)
    assert follow.done.wait(5) and follow.state == 'done'
    assert ('--resume' in args) == binds and (other == sid) == binds


@pytest.mark.parametrize('trigger, binds', [('STOP', True), ('NO_JOURNAL', False), ('BAD_INIT', False), ('STOP_LARGE_JOURNAL', True)])
def test_stop_requires_init_and_persisted_user_record(root, trigger, binds):
    desk, job, sid, _ = fake_turn(root, trigger)
    end = time.monotonic() + 5
    while not job.snapshot()['text'] and time.monotonic() < end:
        time.sleep(.02)
    assert job.snapshot()['text'] == '已生成的正文'
    job.stop('user')
    assert job.done.wait(5) and job.state == 'stopped' and job.text == '已生成的正文'
    assert desk.store.chat(job.chat)['native'] == (sid if binds else None)
    assert not desk.completed
    _, resumed, next_sid, args = fake_turn(root, 'CONTINUE', job.chat, desk.store)
    assert resumed.done.wait(5) and resumed.state == 'done'
    assert ('--resume' in args) == binds and (next_sid == sid) == binds


def test_quiet_cli_waits_for_user_stop(root):
    desk, idle, sid, _ = fake_turn(root, 'IDLE')
    wait_for(lambda: idle.text)
    assert not idle.done.wait(0.65)
    idle.stop('user')
    assert idle.done.wait(5) and idle.state == 'stopped'
    assert desk.store.chat(idle.chat)['native'] == sid


def test_activity_projection_is_bounded_nested_and_redacted(root):
    desk, job, _, _ = fake_turn(root, 'ACTIVITY')
    assert job.done.wait(5) and job.state == 'done'
    row = desk.store.detail(job.chat)['messages'][-1]
    assert row['text'] == '已生成的正文'
    activity = row['meta']['activity']; events = activity['events']
    agent = next(e for e in events if e['kind'] == 'agent')
    bash = next(e for e in events if e['label'] == 'Bash')
    assert bash['parent'] == agent['id'] and bash['status'] == '失败' and bash['output'].endswith('…')
    assert next(e for e in events if e['kind'] == 'task')['status'] == '已完成'
    assert any(e.get('todos') and e['todos'][0]['text'] == '写合成夹具' for e in events)
    assert any(e['kind'] == 'thinking' and '进行比较' in e['preview'] for e in events)
    assert any(e.get('input', {}).get('error_status') == 503 for e in events)
    serialized = json.dumps(activity, ensure_ascii=False)
    assert 'fixture-secret' not in serialized and len(serialized.encode('utf8')) < 38_000
    from activity import Activity
    capped = Activity()
    for i in range(200):
        capped.add(None, 'tool', str(i), detail={'preview': '测' * 640})
    assert capped.snapshot()['truncated'] and len(capped.snapshot()['events']) < 100


def test_verified_stop_binds_branch_not_source(root):
    store = Store(root / 'branch.sqlite3')
    source = store.create()
    assistant, source_native, _ = store.begin(source, 'source', [], 'default')
    import uuid
    anchor = str(uuid.uuid4())
    store.save(source, assistant, 'branch point', 'done', '', source_native, anchor)
    branch = store.fork(source, assistant)
    desk, job, branch_native, args = fake_turn(root, 'STOP', branch, store)
    assert '--fork-session' in args and source_native in args and branch_native != source_native
    end = time.monotonic() + 5
    while not job.snapshot()['text'] and time.monotonic() < end:
        time.sleep(.02)
    assert job.snapshot()['text']
    job.stop('user')
    assert job.done.wait(5) and job.state == 'stopped'
    assert store.chat(branch)['native'] == branch_native and not store.chat(branch)['fork_native']
    assert store.chat(source)['native'] == source_native
    _, resumed, sid, args = fake_turn(root, 'CONTINUE', branch, store)
    assert resumed.done.wait(5) and resumed.state == 'done'
    assert '--resume' in args and '--fork-session' not in args and sid == branch_native


def test_cli_env_does_not_override_native_behaviour(monkeypatch):
    import os
    from engine import cli_env

    for key in ("CLAUDE_CODE_MAX_RETRIES", "CLAUDE_CODE_RETRY_WATCHDOG",
                "CLAUDE_CODE_RESUME_INTERRUPTED_TURN", "CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC"):
        monkeypatch.delenv(key, raising=False)
        assert key not in cli_env()
        monkeypatch.setenv(key, "fixture-user-value")
        assert cli_env()[key] == os.environ[key]
    assert cli_env() == dict(os.environ)


def test_real_cli_owns_retry_and_surfaces_final_rate_limit(tmp_path):
    from offline_lab import Lab

    lab = Lab(tmp_path, os.getenv('INKHARBOR_TEST_EXE'), retries=1)
    try:
        lab.mock.retry_source = lab.data / "workspace" / "read-before-429.txt"
        lab.mock.retry_source.write_text("Synthetic read before a rate-limit failure", encoding="utf-8")
        for marker, transient in [("RETRY_TRANSIENT_QA", True), ("RETRY_FINAL_QA", False)]:
            cid = lab.api("chats", "POST", {})["id"]
            r, _ = lab.finish(lab.turn(cid, marker))
            assert lab.mock.retry_counts[transient] == 2, r
            times = [t for source, t in lab.mock.retry_times if source == transient]
            assert times[1] - times[0] >= .75  # Retry-After is sent by the provider to CLI.
            activity = json.dumps(r["meta"]["activity"], ensure_ascii=False)
            assert "CLI 报告 API 重试" in activity and "429" in activity, r
            if transient:
                assert r["state"] == "done" and r["text"]
            else:
                assert r["state"] == "error" and "offline retry quota" in r["note"] and "上游限流" in r["note"]
                assert r["text"] == "429 之前已收到的正文。"
                saved = lab.api(f"chats/{cid}")["messages"]
                assert saved[0]["text"] == marker and saved[1]["text"] == r["text"]
    finally:
        lab.close()


def test_parallel_jobs_keep_session_writer_exclusive(lab):
    from test_dsh_sessions import new, reject
    from test_permissions import await_approval

    import sqlite3

    a, b = new(lab, "并行甲"), new(lab, "并行乙")
    lab.finish(lab.turn(a, "初始化同一原生记录的别名测试"))
    native = lab.api(f"chats/{a}/identity")["id"]
    alias = new(lab, "同一条原生记录的别名")
    with sqlite3.connect(lab.data / "history.sqlite3") as db:
        db.execute("update chats set native=? where id=?", (native, alias))
    first = lab.turn(a, "PERMISSION_QA_WRITE=hold-a.txt")
    second = lab.turn(b, "PERMISSION_QA_WRITE=hold-b.txt")
    one, two = await_approval(lab, first), await_approval(lab, second)
    index = lab.api("runs")
    assert {r["chat"]: r["id"] for r in index["runs"]} == {a: first, b: second}
    assert {item["id"] for r in index["runs"] for item in r["approvals"]} == {one["id"], two["id"]}
    assert lab.turn(a, "queued in the owned process") == first
    reject(409, lambda: lab.turn(alias, "ALIAS_NOT_SENT"))
    assert lab.api(f"chats/{alias}/terminal")["kind"] == "print"
    reject(409, lambda: lab.api("quit", "POST", {}))
    reject(409, lambda: lab.api(f"runs/{first}/approval/{two['id']}", "POST", {"decision": "allow"}))
    lab.api(f"runs/{first}/stop", "POST", {})
    assert lab.finish(first)[0]["state"] == "stopped"
    assert lab.api("runs")["runs"][0]["id"] == second
    lab.api(f"runs/{second}/approval/{two['id']}", "POST", {"decision": "allow"})
    assert lab.finish(second)[0]["state"] == "done"
    assert (lab.root / 'workspace' / 'hold-b.txt').is_file()
    assert not (lab.root / 'workspace' / 'hold-a.txt').exists()
    assert lab.api(f"chats/{a}/identity")["id"] != lab.api(f"chats/{b}/identity")["id"]


def test_shutdown_wakes_pending_index_before_database_close(root):
    from concurrent.futures import ThreadPoolExecutor

    desk = Desk(root)
    rev = desk.run_index()["rev"]
    with ThreadPoolExecutor(max_workers=4) as pool:
        pending = [pool.submit(desk.run_index, rev) for _ in range(4)]
        desk.shutdown()
        desk.store.close()
        for result in pending:
            assert not result.result(timeout=2)["runs"]
        # A late request must not access an already closed SQLite statement cache.
        assert desk.run_index(desk.index_rev)["codexPending"] == {}


def test_confirmed_exit_stops_every_owned_run_and_commits_reply(lab):
    from test_dsh_sessions import new

    jobs = [(new(lab, f"退出验收 {label}"), f"SLOW_REQUEST {label}") for label in ("A", "B")]
    runs = [lab.turn(chat, text) for chat, text in jobs]
    for run in runs:
        wait_for(lambda: lab.api(f"runs/{run}")["text"], 12)
    lab.api("quit", "POST", {"stop": True})
    assert lab.proc.wait(timeout=16) == 0
    lab.start()
    for chat, _ in jobs:
        reply = lab.api(f"chats/{chat}")["messages"][-1]
        assert reply["state"] == "stopped" and reply["text"] and "退出工作台" in reply["note"]
    assert lab.api("runs")["runs"] == []


def test_session_locator_reaches_native_read_tool(lab):
    from test_dsh_sessions import new
    from native_history import display_path

    marker = "SYNTHETIC_LINK_FILE_BLUE_19"
    a, b = new(lab, "原生文件来源"), new(lab, "读取定位路径")
    lab.finish(lab.turn(a, marker))
    sid = lab.api(f"chats/{a}/identity")["id"]
    target = next((lab.cfg / "projects").glob(f"*/{sid}.jsonl"))
    reference = "inkharbor://session/" + a
    run = lab.turn(b, "LINK_READ_QA " + reference)
    initial = wait_for(lambda: next((c for c in lab.mock.calls if "LINK_READ_QA" in c["prompt"]), None))
    assert marker not in initial["prompt"] and reference in initial["prompt"]
    snapshot = lab.api(f"runs/{run}")
    if snapshot["state"] == "running" and not any("LINK_READ_QA" in c["prompt"] and marker in c["prompt"] for c in lab.mock.calls):
        # Read outside the cwd can need real native permission. Poll a finished
        # run as well: native allow rules may make the prompt unnecessary.
        rev = -1
        while True:
            state = lab.api(f"runs/{run}?after={rev}")
            if state['approvals']:
                item = state['approvals'][0]
                assert item['tool'] == 'Read' and pathlib.Path(json.loads(item['input'])['file_path']).samefile(target)
                lab.api(f"runs/{run}/approval/{item['id']}", "POST", {"decision": "allow"})
                break
            if state['state'] != 'running':
                break
            rev = state['rev']
    done, _ = lab.finish(run)
    assert done["state"] == "done" and done["text"] == "已原生读取链接目标记录。"
    assert any(e.get('input',{}).get('file_path') == display_path(target) for e in done['meta']['activity']['events'])


def test_real_background_command_drains_its_native_followup(lab):
    from test_dsh_sessions import new

    cid = new(lab, 'CLI 后台命令')
    rid = lab.api(f'chats/{cid}/turn', 'POST', {'text': 'INK_BG_COMMAND_QA', 'access': 'bypassPermissions',
                                                     'confirmFullAccess': True})['run']
    assert wait_for(lambda: any(row['id'] == rid and row['phase'] == 'background'
                                for row in lab.api('runs')['runs']), 12)
    snap, _ = lab.finish(rid)
    assert snap['state'] == 'done' and snap['meta']['nativeResults'] == 2
    assert '主会话收到原生后台任务通知' in snap['text']
    rows = lab.api(f'chats/{cid}')['messages']
    assert rows[1]['state'] == 'done' and rows[-1]['id'] != rows[1]['id']
    assert any(e.get('status') == '已完成' and 'exit code 0' in e.get('preview', '')
               for e in rows[1]['meta']['activity']['events'])
