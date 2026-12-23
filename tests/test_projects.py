import json, os, pathlib, sqlite3, sys, time, uuid
import pytest
from urllib import error

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1]))
from offline_lab import Lab
from engine import Problem, cli_args
from folders import local_folder
from store import Store


@pytest.fixture(scope="module")
def lab(tmp_path_factory):
    x = Lab(tmp_path_factory.mktemp("project-lab"), os.getenv("INKHARBOR_TEST_EXE"))
    yield x
    x.close()


def project(lab, name):
    p = lab.root / name
    p.mkdir()
    return p, lab.api("projects", "POST", {"path": str(p)})["project"]


def send(lab, cid, text, **options):
    r = lab.api("chats/" + cid + "/turn", "POST", {"text": text, **options})
    return lab.finish(r["run"])[0]


def native_cwds(lab, sid):
    logs = list((lab.cfg / "projects").rglob(sid + ".jsonl"))
    assert len(logs) == 1, logs
    rows = [json.loads(l) for l in logs[0].read_text("utf-8").splitlines() if l]
    return {
        pathlib.Path(r["cwd"]).resolve()
        for r in rows
        if r.get("cwd") and r.get("type") in ("user", "assistant")
    }


def test_project_real_files_cwd_isolation_resume_after_restart(lab):
    a, ap = project(lab, "甲 项目")
    b, bp = project(lab, "乙 项目")
    assert (
        lab.api("projects", "POST", {"path": str(a) + os.sep})["project"]["id"]
        == ap["id"]
    )
    assert ap["id"] != bp["id"]
    assert len(lab.api("projects")["projects"]) == 2
    codes = [
        "CONTENT-PINE-" + uuid.uuid4().hex[:12],
        "CONTENT-BIRCH-" + uuid.uuid4().hex[:12],
    ]
    pairs = []
    for folder, entry, tag in ((a, ap, codes[0]), (b, bp, codes[1])):
        (folder / "note.txt").write_text(tag, "utf-8")
        cid = lab.api("chats", "POST", {"project": entry["id"]})["id"]
        pairs.append(cid)
        s = send(
            lab,
            cid,
            "NATIVE_READ_TARGET=note.txt",
            effort="high",
            model="opus",
            project=entry["id"],
        )
        assert s["state"] == "done" and s["text"] == "原生读取：" + tag, s
        assert "Bash" in lab.mock.calls[-1]["tools"] and lab.mock.calls[-1].get("file_result")
        assert lab.mock.calls[-1]["effort"] == "high", lab.mock.calls[-1]
        assert lab.api("chats/" + cid)["project"] == entry["id"]
        with sqlite3.connect(lab.data / "history.sqlite3") as db:
            sid = db.execute("select native from chats where id=?", (cid,)).fetchone()[
                0
            ]
        assert native_cwds(lab, sid) == {folder.resolve()}
    c = pairs[0]
    lab.halt()
    lab.start()
    assert lab.api("chats/" + c)["effort"] == "high"
    assert lab.api("chats/" + c)["project"] == ap["id"]
    s = send(lab, c, "继续用新深度回答", effort="low", model="opus")
    assert s["state"] == "done"
    assert lab.mock.calls[-1]["effort"] == "low"
    assert len(lab.api("chats/" + c)["messages"]) == 4
    assert lab.api("chats/" + pairs[1])["effort"] == "high"
    assert set(p["id"] for p in lab.api("projects")["projects"]) == {ap["id"], bp["id"]}


def test_project_mismatch_and_missing_folder_never_fall_back(lab):
    folder, p = project(lab, "消失的文件夹")
    cid = lab.api("chats", "POST", {"project": p["id"]})["id"]
    with pytest.raises(error.HTTPError) as e:
        lab.api("chats/" + cid, "PATCH", {"project": None})
    assert e.value.code == 409
    rid = lab.api("chats/" + cid + "/turn", "POST", {"text": "use existing cwd", "project": None})["run"]
    assert lab.finish(rid)[0]["state"] == "done"
    old = lab.api("chats/" + cid)["messages"]
    n = len(lab.mock.calls)
    folder.rename(folder.with_name("已改名的目录"))
    with pytest.raises(error.HTTPError) as e:
        lab.api("chats/" + cid + "/turn", "POST", {"text": "refuse"})
    assert (
        e.value.code == 409
        and len(lab.mock.calls) == n
        and lab.api("chats/" + cid)["messages"] == old
    )


@pytest.mark.parametrize("path", ["", "relative_dir", r"\\server\share\project"])
def test_project_path_guard(path):
    with pytest.raises(Problem):
        local_folder(path)


def test_v1_history_migration(tmp_path):
    dbfile = tmp_path / "history.sqlite3"
    s = sqlite3.connect(dbfile)
    s.execute(
        "create table chats(id text primary key,title text not null,updated integer not null,native text,model text not null default 'default')"
    )
    s.execute("insert into chats values('old','老会话',1,'native-old','opus')")
    s.commit()
    s.close()
    db = Store(dbfile)
    m = db.chat("old")
    assert (m["native"], m["project"], m["effort"], m["model"]) == (
        "native-old",
        None,
        "auto",
        "opus",
    )
    db.db.close()
    db = Store(dbfile)
    assert len(db.rows()) == 1
    db.db.close()


@pytest.mark.parametrize("effort", ["low", "medium", "high", "xhigh", "max"])
def test_advertised_effort_reaches_native_wire(lab, effort):
    assert effort in lab.api("health")["efforts"]
    cid = lab.api("chats", "POST", {})["id"]
    s = send(lab, cid, "检查深度", effort=effort, model="opus")
    assert s["state"] == "done", s
    assert lab.mock.calls[-1]["effort"] == effort, (effort, lab.mock.calls[-1])
    assert "Bash" in lab.mock.calls[-1]["tools"]


def test_effort_invalid_fails_no_call_and_errors_actionable(lab):
    cid = lab.api("chats", "POST", {})["id"]
    n = len(lab.mock.calls)
    with pytest.raises(error.HTTPError) as e:
        lab.api(
            "chats/" + cid + "/turn", "POST", {"text": "no", "effort": "--not-a-flag"}
        )
    assert e.value.code == 400 and len(lab.mock.calls) == n
    args = cli_args(["claude"], str(uuid.uuid4()), False, "default", "auto")
    assert "--effort" not in args
    s = send(lab, cid, "MOCK_BAD_EFFORT", effort="high", model="opus")
    assert s["state"] == "error" and "深度" in s["note"], s


def test_new_chat_defaults_and_last_project_persist_across_processes(lab):
    p, pr = project(lab, "默认设置项目")
    old = lab.api("chats", "POST", {})["id"]
    lab.api(
        "preferences", "PATCH", {"defaultEffort": "medium", "lastProject": pr["id"]}
    )
    c = lab.api("chats", "POST", {"project": pr["id"]})["id"]
    assert lab.api("chats/" + old)["effort"] == "auto"
    assert lab.api("chats/" + c)["effort"] == "medium"
    s = send(lab, c, "使用默认设置", model="opus")
    assert s["state"] == "done" and lab.mock.calls[-1]["effort"] == "medium"
    lab.halt()
    lab.start()
    assert lab.api("preferences") == {
        "defaultEffort": "medium",
        "lastProject": pr["id"],
        "fullAccessConfirmed": False,
        "conversationMode": "print",
    }
    with pytest.raises(error.HTTPError):
        lab.api("preferences", "PATCH", {"defaultEffort": "invalid"})
    with pytest.raises(error.HTTPError):
        lab.api("preferences", "PATCH", {"lastProject": "unknown_project"})
    assert lab.api(
        "preferences", "PATCH", {"defaultEffort": "auto", "lastProject": None}
    ) == {"defaultEffort": "auto", "lastProject": None, "fullAccessConfirmed": False, "conversationMode": "print"}
