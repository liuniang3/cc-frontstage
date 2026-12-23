"""Local UI history. CLI alone owns the native conversation transcript."""

import os
import json, sqlite3, threading, time, uuid
from engine import Problem
from references import LINKS


PERSONAL_COLLAPSED = "sidebar.personalCollapsed"
VIEWS = {
    "group": ("workspace", "tree", "flat"),
    "order": ("manual", "updated"),
    "archive": ("hide", "all", "only"),
}
# The initial ordering agrees with dsh; newly created entries sit before the
# manually ordered region and recency never changes a saved manual order.
MANUAL = "manual_rank is null desc, manual_rank, rowid desc"


def uid():
    return str(uuid.uuid4())


def now():
    return int(time.time() * 1000)


def order_messages(rows):
    """Keep user send order, inserting each native reply below its acknowledged input."""
    users = {row["id"] for row in rows if row["role"] == "user"}
    replies = {}
    base = []
    for row in rows:
        target = row.get("meta", {}).get("replyTo") if row["role"] == "assistant" else None
        if isinstance(target, str) and target in users:
            replies.setdefault(target, []).append(row)
        else:
            base.append(row)
    # CLI can flush a queue receipt before it writes the already-started typed
    # prompt. Use native timestamps within each terminal run of rows, keeping
    # print/history boundaries and insertion order for equal timestamps.
    start = 0
    while start < len(base):
        if base[start].get("meta", {}).get("source") != "terminal":
            start += 1
            continue
        end = start + 1
        while end < len(base) and base[end].get("meta", {}).get("source") == "terminal":
            end += 1
        base[start:end] = sorted(base[start:end], key=lambda row: row["created"])
        start = end
    return [item for row in base for item in (row, *replies.get(row["id"], ()))]


class Store:
    def __init__(self, path):
        self.lock = threading.RLock()
        self.db = sqlite3.connect(path, check_same_thread=False)
        self.db.row_factory = sqlite3.Row
        with self.db:
            self.db.executescript("""PRAGMA journal_mode=WAL; PRAGMA foreign_keys=ON;
            CREATE TABLE IF NOT EXISTS chats(id TEXT PRIMARY KEY,title TEXT NOT NULL,updated INTEGER NOT NULL,native TEXT,model TEXT NOT NULL DEFAULT 'default');
            CREATE TABLE IF NOT EXISTS messages(seq INTEGER PRIMARY KEY,id TEXT UNIQUE NOT NULL,chat TEXT NOT NULL REFERENCES chats(id) ON DELETE CASCADE,role TEXT NOT NULL,text TEXT NOT NULL,files TEXT NOT NULL,state TEXT NOT NULL,note TEXT NOT NULL,created INTEGER NOT NULL);
            CREATE INDEX IF NOT EXISTS by_chat ON messages(chat,seq);""")
            self.db.execute(
                "CREATE TABLE IF NOT EXISTS projects(id TEXT PRIMARY KEY,name TEXT NOT NULL,path TEXT NOT NULL,pathkey TEXT NOT NULL UNIQUE,updated INTEGER NOT NULL)"
            )
            self.db.execute(
                "create table if not exists prefs (key text primary key, val text)"
            )
            self.db.executescript("""
                CREATE TABLE IF NOT EXISTS sidebar_projects(
                    project TEXT PRIMARY KEY NOT NULL REFERENCES projects(id) ON DELETE CASCADE,
                    pinned_at INTEGER,
                    collapsed INTEGER NOT NULL CHECK (collapsed IN (0,1))
                );
                CREATE TABLE IF NOT EXISTS sidebar_chats(
                    chat TEXT PRIMARY KEY NOT NULL REFERENCES chats(id) ON DELETE CASCADE,
                    pinned_at INTEGER NOT NULL
                );
            """)
            self.db.executescript("""
                CREATE TABLE IF NOT EXISTS native_scans(scope TEXT NOT NULL, native TEXT NOT NULL, mark TEXT,
                    removed INTEGER NOT NULL DEFAULT 0, PRIMARY KEY(scope,native));
                CREATE INDEX IF NOT EXISTS by_native ON chats(native);
            """)
            if "quotes" not in {r[1] for r in self.db.execute("pragma table_info(messages)")}:
                self.db.execute("ALTER TABLE messages ADD COLUMN quotes TEXT NOT NULL DEFAULT '[]'")
            columns = {r[1] for r in self.db.execute("pragma table_info(chats)")}
            if "route_key" not in columns:
                self.db.execute("ALTER TABLE chats ADD COLUMN route_key TEXT")
            if "project" not in columns:
                self.db.execute(
                    "ALTER TABLE chats ADD COLUMN project TEXT REFERENCES projects(id)"
                )
            if "effort" not in columns:
                self.db.execute(
                    "ALTER TABLE chats ADD COLUMN effort TEXT NOT NULL DEFAULT 'auto'"
                )
            for name, sql in {
                "created": "INTEGER", "archived": "INTEGER", "unread": "INTEGER NOT NULL DEFAULT 0",
                "access": "TEXT",
                "manual_rank": "INTEGER", "fork_source": "TEXT", "fork_native": "TEXT", "fork_anchor": "TEXT",
            }.items():
                if name not in columns:
                    self.db.execute(f"ALTER TABLE chats ADD COLUMN {name} {sql}")
            msg_cols = {r[1] for r in self.db.execute("pragma table_info(messages)")}
            for name, sql in {"native_anchor": "TEXT", "meta": "TEXT NOT NULL DEFAULT '{}'"}.items():
                if name not in msg_cols:
                    self.db.execute(f"ALTER TABLE messages ADD COLUMN {name} {sql}")
            project_cols = {r[1] for r in self.db.execute("pragma table_info(projects)")}
            for name, sql in {"manual_rank": "INTEGER", "listed": "INTEGER NOT NULL DEFAULT 1"}.items():
                if name not in project_cols:
                    self.db.execute(f"ALTER TABLE projects ADD COLUMN {name} {sql}")
            self.db.execute("UPDATE chats SET created=COALESCE((SELECT min(created) FROM messages WHERE chat=chats.id),updated) WHERE created IS NULL")
            self.db.execute(
                "UPDATE messages SET state='stopped',note='工作台上次退出，未自动重发本轮。' WHERE state='running'"
            )

    def close(self):
        # A final HTTP poll may still be executing sqlite3 on this connection.
        with self.lock:
            self.db.close()

    def rows(self):
        with self.lock:
            return [
                dict(r)
                for r in self.db.execute(
                    "select id,title,updated,model,project,effort,created,archived,unread,manual_rank as manualRank, "
                    "(select name from projects where id=project) as workspaceName, "
                    "(native is not null and exists(select 1 from messages where chat=chats.id and native_anchor is not null)) as canFork "
                    "from chats order by updated desc,rowid desc"
                )
            ]

    def prefs(self):
        with self.lock:
            return {
                "defaultEffort": "auto",
                "lastProject": None,
                "fullAccessConfirmed": False,
                "conversationMode": "terminal",
                **dict(self.db.execute(
                    "select key,val from prefs where key in ('defaultEffort', 'lastProject', 'fullAccessConfirmed', 'detailsWidth', 'defaultAccess', 'conversationMode')"
                ).fetchall()),
            }

    def preference(self, key):
        with self.lock:
            row = self.db.execute("select val from prefs where key=?", (key,)).fetchone()
            return row[0] if row else None

    def set_prefs(self, data):
        with self.lock, self.db:
            if "lastProject" in data:
                self.project(data["lastProject"], listed=True)
            self.db.executemany(
                "insert into prefs(key,val) values(?,?) on conflict(key) do update set val=excluded.val",
                data.items(),
            )
            return self.prefs()

    def sidebar(self):
        # Kept separate from history so polling and chat order do not overwrite sidebar state.
        with self.lock:
            return {
                "projects": {
                    pid: {"pinnedAt": pinned_at, "collapsed": bool(collapsed)}
                    for pid, pinned_at, collapsed in self.db.execute(
                        "select project,pinned_at,collapsed from sidebar_projects"
                    )
                },
                "chats": dict(self.db.execute("select chat,pinned_at from sidebar_chats").fetchall()),
                "personalCollapsed": self.db.execute(
                    "select 1 from prefs where key=? and val='1'", (PERSONAL_COLLAPSED,)
                ).fetchone() is not None,
            }

    def update_sidebar(self, group, ident, data):
        allowed = {
            "projects": {"pinned", "collapsed"},
            "chats": {"pinned"},
            "personal": {"collapsed"},
        }[group]
        if not data or set(data) - allowed or any(type(v) is not bool for v in data.values()):
            raise Problem("侧边栏设置无效。")
        with self.lock, self.db:
            if group == "personal":
                collapsed = data["collapsed"]
                if collapsed:
                    self.db.execute("insert or replace into prefs(key,val) values(?, '1')", (PERSONAL_COLLAPSED,))
                else:
                    self.db.execute("delete from prefs where key=?", (PERSONAL_COLLAPSED,))
                return {"collapsed": collapsed}
            if group == "chats":
                self.chat(ident)
                if not data["pinned"]:
                    self.db.execute("delete from sidebar_chats where chat=?", (ident,))
                    return {"pinnedAt": None}
                self.db.execute(
                    "insert into sidebar_chats(chat,pinned_at) values(?,?) on conflict(chat) do nothing",
                    (ident, now()),
                )
                stamp = self.db.execute("select pinned_at from sidebar_chats where chat=?", (ident,)).fetchone()[0]
                return {"pinnedAt": stamp}

            self.project(ident, listed=True)
            row = self.db.execute("select pinned_at,collapsed from sidebar_projects where project=?", (ident,)).fetchone()
            pinned_at, collapsed = row if row else (None, False)
            if "pinned" in data:
                pinned_at = (pinned_at if pinned_at is not None else now()) if data["pinned"] else None
            collapsed = data.get("collapsed", bool(collapsed))
            if pinned_at is None and not collapsed:
                self.db.execute("delete from sidebar_projects where project=?", (ident,))
            else:
                self.db.execute(
                    "insert into sidebar_projects(project,pinned_at,collapsed) values(?,?,?) "
                    "on conflict(project) do update set pinned_at=excluded.pinned_at,collapsed=excluded.collapsed",
                    (ident, pinned_at, int(collapsed)),
                )
            return {"pinnedAt": pinned_at, "collapsed": collapsed}

    def view(self):
        with self.lock:
            return {**{k: choices[0] for k, choices in VIEWS.items()}, **dict(self.db.execute(
                "select substr(key,14),val from prefs where key in ('sidebar.view.group','sidebar.view.order','sidebar.view.archive')"
            ))}

    def set_view(self, data):
        if not data or any(key not in VIEWS or value not in VIEWS[key] for key, value in data.items()):
            raise Problem("无效的会话列表设置。")
        with self.lock, self.db:
            self.db.executemany(
                "insert or replace into prefs(key,val) values(?,?)",
                [(f"sidebar.view.{k}", v) for k, v in data.items()],
            )
            return self.view()

    def reorder(self, group, data):
        if set(data) != {"id", "target", "placement"} or data["placement"] not in ("before", "after") or not all(
            isinstance(data[k], str) for k in ("id", "target")
        ):
            raise Problem("无效的排序操作。")
        ident, target, placement = data["id"], data["target"], data["placement"]
        with self.lock, self.db:
            view = self.view()
            if view["order"] != "manual":
                raise Problem("请先切换到手动排序。", 409)
            if group == "chats":
                source, anchor = self.chat(ident), self.chat(target)
                if view["group"] != "flat" and source["project"] != anchor["project"]:
                    raise Problem("已绑定的会话不能换到其他项目。", 409)
                pins = self.sidebar()["chats"]
                if (ident in pins) != (target in pins):
                    raise Problem("请在相同置顶分组内调整顺序。", 409)
                limit = ""
            else:
                self.project(ident, listed=True)
                self.project(target, listed=True)
                pins = self.sidebar()["projects"]
                if bool(pins.get(ident, {}).get("pinnedAt")) != bool(pins.get(target, {}).get("pinnedAt")):
                    raise Problem("请在相同置顶分组内调整顺序。", 409)
                limit = "where listed=1"
            if ident != target:
                # group is supplied by a fixed route, never a user-entered SQL identifier.
                order = [r[0] for r in self.db.execute(f"select id from {group} {limit} order by {MANUAL}")]
                order.remove(ident)
                order.insert(order.index(target) + (placement == "after"), ident)
                self.db.executemany(f"update {group} set manual_rank=? where id=?", enumerate(order))

    def search(self, q):
        q = q.strip().casefold()
        if not q or len(q) > 180:
            return {}
        with self.lock:
            self.db.create_function("folded", 1, str.casefold, deterministic=True)
            rows = self.db.execute(
                "select chat, text from messages where chat in (select id from chats) "
                "and instr(folded(text), ?) > 0 order by seq desc", (q,)
            )
            results = {}
            for cid, text in rows:
                if cid in results:
                    continue
                i = text.casefold().find(q)
                start, end = max(0, i - 33), min(len(text), i + len(q) + 44)
                results[cid] = ("…" if start else "") + " ".join(text[start:end].split()) + ("…" if end < len(text) else "")
                if len(results) >= 180:
                    break
            return results

    def projects(self):
        with self.lock:
            return [dict(r) for r in self.db.execute(
                "select id,name,path,updated,manual_rank as manualRank from projects where listed=1 order by updated desc,rowid desc"
            )]

    def add_project(self, path):
        key, ident = os.path.normcase(str(path)), uid()
        with self.lock, self.db:
            self.db.execute(
                "insert into projects(id,name,path,pathkey,updated) values(?,?,?,?,?) "
                "on conflict(pathkey) do update set updated=case when projects.listed=0 then excluded.updated else projects.updated end, listed=1",
                (ident, path.name or str(path), str(path), key, now()),
            )
            return dict(self.db.execute(
                "select id,name,path,updated,manual_rank as manualRank from projects where pathkey=?", (key,)
            ).fetchone())

    def project(self, pid, *, listed=False):
        if pid is None:
            return None
        if not isinstance(pid, str):
            raise Problem("项目编号无效。")
        with self.lock:
            row = self.db.execute(
                "select id,name,path,listed from projects where id=?", (pid,)
            ).fetchone()
            if not row or (listed and not row["listed"]):
                raise Problem("没有这个项目，请重新选择文件夹。", 404)
            return dict(row)

    def rename_project(self, pid, name):
        name = self.valid_name(name, "项目名称")
        with self.lock, self.db:
            self.project(pid, listed=True)
            self.db.execute("update projects set name=? where id=?", (name, pid))

    def remove_project(self, pid):
        # Removing a sidebar registration must never relocate a CLI session or touch its files.
        with self.lock, self.db:
            self.project(pid, listed=True)
            self.db.execute("update projects set listed=0,manual_rank=null where id=?", (pid,))
            self.db.execute("delete from sidebar_projects where project=?", (pid,))
            self.db.execute("delete from prefs where key='lastProject' and val=?", (pid,))

    def create(self, project=None):
        cid, stamp = uid(), now()
        with self.lock, self.db:
            self.project(project, listed=True)
            self.db.execute(
                "insert into chats(id,title,updated,project,effort,created,access) values(?,?,?,?,?,?,?)",
                (cid, "新对话", stamp, project, self.prefs()["defaultEffort"], stamp,
                 self.preference("defaultAccess") or "manual"),
            )
        return cid

    def fork(self, cid, message=None):
        new, stamp = uid(), now()
        with self.lock, self.db:
            source = self.chat(cid)
            if not source["native"]:
                raise Problem("这个会话还没有原生记录。", 409)
            tail = self.db.execute(
                "select seq,native_anchor from messages where chat=? and native_anchor is not null "
                "and (? is null or id=?) order by seq desc limit 1", (cid, message, message)
            ).fetchone()
            if not tail:
                raise Problem("没有可分叉的已完成回合。旧记录请先完成一次新回复。", 409)
            self.db.execute(
                "insert into chats(id,title,updated,created,model,project,effort,route_key,fork_source,fork_native,fork_anchor,access) "
                "values(?,?,?,?,?,?,?,?,?,?,?,?)",
                (new, (source["title"][:55] + "（分叉）"), stamp, stamp, source["model"], source["project"],
                 source["effort"], source["route_key"], cid, source["native"], tail["native_anchor"],
                 self.preference("defaultAccess") or "manual"),
            )
            self.db.executemany(
                "insert into messages(id,chat,role,text,files,state,note,created,quotes,meta) values(?,?,?,?,?,?,?,?,?,?)",
                [(uid(), new, *r) for r in self.db.execute(
                    "select role,text,files,state,note,created,quotes,meta from messages where chat=? and seq<=? order by seq",
                    (cid, tail["seq"]),
                )],
            )
        return new

    def identity(self, cid):
        chat = self.chat(cid)
        return {"id": chat["native"] or cid, "native": bool(chat["native"])}

    def chat(self, cid):
        with self.lock:
            r = self.db.execute("select * from chats where id=?", (cid,)).fetchone()
        if not r:
            raise Problem("这段对话不存在。", 404)
        return dict(r)

    def detail(self, cid):
        with self.lock:
            r = self.chat(cid)
            native = r.pop("native")
            r["lastRoute"] = r.pop("route_key", None)
            r["nativeId"] = native
            r["nativeReady"] = bool(native)
            r["pendingFork"] = bool(r.pop("fork_native")) and not native
            r.pop("fork_anchor", None)
            r.pop("manual_rank", None)
            r["workspace"] = self.project(r["project"])
            r["messages"] = []
            for m in self.db.execute(
                "select id,role,text,files,state,note,created,quotes,meta,(native_anchor is not null) as canFork from messages where chat=? order by seq",
                (cid,),
            ):
                d = dict(m)
                d["files"] = json.loads(d["files"])
                d["quotes"] = json.loads(d["quotes"])
                d["meta"] = json.loads(d["meta"])
                r["messages"].append(d)
            r["messages"] = order_messages(r["messages"])
            return r

    def save_terminal(self, cid, sid, route, turns):
        """Upsert native input receipts and replies without replacing any earlier GUI row."""
        projected = {}
        chat_uuid = uuid.UUID(cid)

        def user_id(anchor):
            return str(uuid.uuid5(chat_uuid, anchor))

        def persist(mid, role, text, when, state, note, meta, anchor=None):
            self.db.execute("""insert into messages(id,chat,role,text,files,state,note,created,native_anchor,quotes,meta)
                values(?,?,?,?,'[]',?,?,?,?,'[]',?) on conflict(id) do update set
                text=excluded.text,state=excluded.state,note=excluded.note,native_anchor=excluded.native_anchor,meta=excluded.meta""",
                (mid, cid, role, text, state, note, when, anchor, json.dumps(meta)))
            projected[mid] = {"id": mid, "role": role, "text": text, "state": state, "note": note, "created": when,
                              "files": [], "quotes": [], "meta": meta, "canFork": bool(anchor)}

        def input_row(item, merged=None):
            nonlocal title, latest
            text, when = item["text"], item["when"]
            latest = max(latest, when)
            if title == "新对话" and text:
                title = " ".join(LINKS.sub(lambda m: "会话链接" if m["session"] else "引用消息", text).split())[:28] or title
            meta = {"source": "terminal", "nativeSession": sid,
                    **({"nativeUser": item["native"]} if item["native"] else {}),
                    **({"images": item["images"]} if item["images"] else {}),
                    **({"mergedInto": merged} if merged else {})}
            persist(user_id(item["id"]), "user", text, when, item["state"], item.get("note", ""), meta)

        with self.lock, self.db:
            chat = self.chat(cid)
            if chat["native"] not in (None, sid):
                return []
            title, latest = chat["title"], 0
            for entry in turns:
                if isinstance(entry, dict):
                    input_row(entry)
                    continue
                anchor, prompt, when, text, last, state, note, meta = entry[:8]
                images = entry[8] if len(entry) > 8 else ()
                group = entry[9] if len(entry) > 9 else [{"id": anchor, "native": anchor, "text": prompt,
                         "when": when, "images": images, "state": "done"}]
                target = user_id(group[-1]["id"]) if group else None
                for item in group:
                    input_row(item, target if item != group[-1] else None)
                meta = {**meta, **({"replyTo": target} if target else {})}
                mid = str(uuid.uuid5(chat_uuid, anchor + ":terminal"))
                persist(mid, "assistant", text, when, state, note, meta, last)
                latest = max(latest, when)
            if projected:
                self.db.execute("update chats set native=?,title=?,updated=max(updated,?),route_key=? where id=?",
                                (sid, title, latest, route, cid))
        return list(projected.values())

    def stream_row(self, cid, role, text="", *, mid=None, state="running", files=(), meta=None, quotes=()):
        row = dict(id=mid or uid(), role=role, text=text, state=state, note="", created=now(),
                   files=list(files), quotes=list(quotes), meta=meta or {}, canFork=False)
        with self.lock, self.db:
            self.db.execute("""insert into messages(id,chat,role,text,files,state,note,created,quotes,meta)
                values(?,?,?,?,?,?,'',?,?,?)""", (row['id'], cid, role, text, json.dumps(row['files']),
                state, row['created'], json.dumps(row['quotes']), json.dumps(row['meta'])))
        return row

    def save_model_option(self, cid, key, value):
        column = {"model": "model", "effort": "effort"}[key]
        with self.lock, self.db:
            self.db.execute(f"update chats set {column}=? where id=?", (value, cid))

    def save_access(self, cid, access, *, migrate=False):
        with self.lock, self.db:
            if migrate and (saved := self.chat(cid)["access"]) is not None:
                return saved
            self.db.execute("update chats set access=? where id=?", (access, cid))
            if not migrate:
                self.db.execute("insert into prefs(key,val) values('defaultAccess',?) "
                                "on conflict(key) do update set val=excluded.val", (access,))
        return access

    def stream_input_state(self, mid, state, note="", *, native=None, merged=None, anchor=None):
        with self.lock, self.db:
            self.db.execute("update messages set state=?,note=? where id=?", (state, note, mid))
            if native:
                self.mark_user_native(mid, native, anchor=anchor)
            if merged:
                self.db.execute("update messages set meta=json_set(meta,'$.mergedInto',?) where id=?", (merged, mid))
            row = self.db.execute("select meta from messages where id=?", (mid,)).fetchone()
            return {"id": mid, "state": state, "note": note, "meta": json.loads(row["meta"])} if row else None

    def output(self, cid, mid, oid):
        with self.lock:
            row = self.db.execute("select meta from messages where chat=? and id=? and role='assistant' and state='done'",
                                  (cid, mid)).fetchone()
            if row:
                for entry in json.loads(row["meta"]).get("outputs", []):
                    if entry.get("id") == oid:
                        return entry["relative"]
        raise Problem("找不到这个输出文件。", 404)

    def reference(self, cid, mid):
        with self.lock:
            r = self.db.execute(
                "select m.id,m.role,m.text,m.state,c.title from messages m join chats c on c.id=m.chat where m.chat=? and m.id=?",
                (cid, mid),
            ).fetchone()
            if not r:
                raise Problem("找不到引用的消息。原会话可能已删除，或不在这份本机历史中。", 404)
            if r["state"] == "running" or not r["text"].strip():
                raise Problem("这条消息还没有可以引用的稳定正文。", 409)
            return {"id": r["id"], "title": r["title"], "role": r["role"],
                    "text": r["text"].replace("\r\n", "\n").replace("\r", "\n")}

    def reference_location(self, cid, mid=None):
        # Select only address metadata; locating a reference never reads message bodies.
        with self.lock:
            chat = self.db.execute("""select c.title,c.native,p.path from chats c
                left join projects p on p.id=c.project where c.id=?""", (cid,)).fetchone()
            if not chat:
                return None
            if mid is None:
                native_ids = [row[0] for row in self.db.execute("""select distinct json_extract(meta,'$.nativeSession')
                    from messages where chat=? and json_type(meta,'$.nativeSession')='text'""", (cid,))]
                return {**dict(chat), "sessions": list(dict.fromkeys(filter(None, [chat['native'], *native_ids])))}
            msg = self.db.execute("""select native_anchor,json_extract(meta,'$.nativeUser') as native_user,
                json_extract(meta,'$.nativeSession') as native_session from messages where chat=? and id=?""",
                (cid, mid)).fetchone()
            if not msg:
                return None
            anchor = msg['native_anchor'] or msg['native_user']
            # Old successful/imported messages have an anchor but no per-turn session;
            # a pre-1.10.3 unbound failure cannot safely inherit a newer session ID.
            native = msg['native_session'] or (chat['native'] if anchor else None)
            return {**dict(chat), "sessions": [native] if native else [], "anchor": anchor}

    def begin(self, cid, text, names, model, effort="auto", route=None, quotes=(), *, slash=None, skill=None, access="manual", additions=(), images=(), codex_report=None):
        mid = uid()
        stamp = now()
        meta = {**({"slash": slash} if slash else {}), **({"skill": skill} if skill else {}),
                "access": access}
        with self.lock, self.db:
            chat = self.chat(cid)
            native = chat["native"]
            session = native or uid()
            if not native:
                # A stopped/failed first run can leave a valid-looking JSONL. Do not resurrect it
                # as an unrelated chat on discovery. A successful bind releases this reservation.
                self.db.execute("insert or replace into native_scans(scope,native,removed) values(?,?,1)",
                                (chat['project'] or '', session))
            title = chat["title"]
            if (
                not self.db.execute(
                    "select 1 from messages where chat=? limit 1", (cid,)
                ).fetchone()
                and title == "新对话"
            ):
                title = " ".join(
                    LINKS.sub(lambda m: "会话链接" if m["session"] else "引用消息", text).split()
                )[:28]
            self.db.execute(
                "update chats set updated=?,title=?,model=?,effort=?,route_key=?,archived=NULL where id=?",
                (stamp, title, model, effort, route, cid),
            )
            self.db.executemany(
                "insert into messages(id,chat,role,text,files,state,note,created,quotes,meta) values(?,?,?,?,?,?,?,?,?,?)",
                [
                    (
                        uid(),
                        cid,
                        "user",
                        text,
                        json.dumps(names, ensure_ascii=False),
                        "done",
                        "",
                        stamp,
                        json.dumps(quotes),
                        json.dumps({**({"codexReport": codex_report} if codex_report else {}), **({"sendAdditions": additions} if additions else {}),
                                    **({"images": images} if images else {})}, ensure_ascii=False),
                    ),
                    (mid, cid, "assistant", "", "[]", "running", "", stamp, "[]", json.dumps(meta)),
                ],
            )
        return mid, session, bool(native)

    def turn_user(self, cid, assistant):
        with self.lock:
            row = self.db.execute("""select id from messages where chat=? and role='user' and
                seq < (select seq from messages where chat=? and id=?) order by seq desc limit 1""",
                (cid, cid, assistant)).fetchone()
            return row["id"] if row else None

    def mark_user_native(self, mid, native, *, anchor=None):
        with self.lock, self.db:
            self.db.execute("update messages set meta=json_set(meta,'$.nativeSession',?,'$.nativeUser',?) where id=?",
                            (native, anchor or mid, mid))

    def save(self, cid, mid, text, state, note, native=None, anchor=None, meta=None):
        with self.lock, self.db:
            self.db.execute(
                "update messages set text=?,state=?,note=?,native_anchor=?,meta=? where id=?",
                (text, state, note, anchor, json.dumps(meta or {}), mid),
            )
            if native:
                self.db.execute("delete from native_scans where native=? and removed=1 and scope=coalesce((select project from chats where id=?),'')", (native,cid))
                self.db.execute("update chats set native=?, fork_native=null, fork_anchor=null where id=?", (native, cid))
            if state != "running":
                self.db.execute("update chats set unread=1,updated=? where id=?", (now(), cid))

    @staticmethod
    def valid_name(value, label):
        if not isinstance(value, str) or not 1 <= len(value.strip()) <= 60 or any(ord(c) < 32 for c in value.strip()):
            raise Problem(f"{label}须为 1–60 个字符，且不能包含换行。")
        return value.strip()

    def update_chat(self, cid, data):
        setters = {"title": lambda v: self.valid_name(v, "标题"), "unread": int, "archived": lambda v: now() if v else None}
        if not data or set(data) - setters.keys() or any(type(data[k]) is not bool for k in ("unread", "archived") if k in data):
            raise Problem("会话设置无效。")
        with self.lock, self.db:
            self.chat(cid)
            for key, val in data.items():
                self.db.execute(f"update chats set {key}=? where id=?", (setters[key](val), cid))

    def rename(self, cid, title):
        self.update_chat(cid, {"title": title})

    def remove(self, cid):
        with self.lock, self.db:
            chat = self.chat(cid)
            if chat["native"]:
                self.db.execute(
                    "insert or replace into native_scans(scope,native,removed) values(?,?,1)",
                    (chat["project"] or "", chat["native"]),
                )
            self.db.execute("delete from chats where id=?", (cid,))

    def native_needed(self, project, native, mark):
        with self.lock:
            scan = self.db.execute(
                "select mark,removed from native_scans where scope=? and native=?",
                (project or "", native),
            ).fetchone()
            chat = self.db.execute(
                "select archived,project from chats where native=?", (native,)
            ).fetchone()
            return not (
                scan
                and (scan["removed"] or scan["mark"] == mark)
                or chat
                and (chat["archived"] or chat["project"] != project)
            )

    def merge_native(self, project, native, mark, title, rows):
        with self.lock, self.db:
            if not self.native_needed(project, native, mark):
                return None
            self.project(project, listed=True) if project is not None else None
            chat = self.db.execute(
                "select * from chats where native=?", (native,)
            ).fetchone()
            if not chat:
                cid = uid()
                self.db.execute(
                    "insert into chats(id,title,updated,created,project,native) values(?,?,?,?,?,?)",
                    (
                        cid,
                        title,
                        rows[-1][3] or now(),
                        rows[0][3] or now(),
                        project,
                        native,
                    ),
                )
                tail = rows
            else:
                cid = chat["id"]
                existing = list(
                    self.db.execute(
                        "select id,native_anchor,created,json_extract(meta,'$.nativeUser') as native_user from messages where chat=? order by seq",
                        (cid,),
                    )
                )
                # Existing GUI turns use local user IDs and native assistant anchors. Do not re-import them.
                seen = {
                    v
                    for r in existing
                    for v in (r["id"], r["native_anchor"], r["native_user"])
                    if v
                }
                pos = max((i for i, r in enumerate(rows) if r[0] in seen), default=-1)
                tail = (
                    rows[pos + 1 :]
                    if pos >= 0 or not existing
                    else [r for r in rows if r[3] > existing[-1]["created"]]
                )
            for anchor, role, text, created, meta in tail:
                # Separate local IDs even if two CLI forks share some source message UUIDs.
                mid = str(uuid.uuid5(uuid.UUID(cid), anchor))
                self.db.execute(
                    "insert or ignore into messages(id,chat,role,text,files,state,note,created,native_anchor,meta) values(?,?,?,?,'[]','done','',?,?,?)",
                    (
                        mid,
                        cid,
                        role,
                        text,
                        created or now(),
                        anchor if role == "assistant" else None,
                        json.dumps(
                            dict(meta, nativeSession=native, **({"nativeUser": anchor} if role == "user" else {}))
                        ),
                    ),
                )
            if chat and tail:
                self.db.execute(
                    "update chats set updated=max(updated,?) where id=?",
                    (rows[-1][3], cid),
                )
            self.db.execute(
                "insert or replace into native_scans(scope,native,mark) values(?,?,?)",
                (project or "", native, mark),
            )
            return "added" if not chat else "updated" if tail else None
