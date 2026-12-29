"""Durable cursors, idempotent actions and wake reservations. All state belongs to Frontstage."""

import hashlib
import json
import re
import time
import uuid
from codex_events import LABELS, STATES, ident, status_fields, tidy
from engine import Problem

DEFAULT = "checkpoint:20m"


def policy(value):
    if (
        value in ("final", "manual")
        or isinstance(value, str)
        and (
            re.fullmatch(r"checkpoint:[1-9][0-9]*m", value)
            or value.startswith("watch:")
            and value[6:].strip()
        )
    ):
        return value
    raise Problem("策略可用 final、manual、checkpoint:20m 或 watch:关键词。")


def decoded(row):
    x = dict(row)
    x["data"] = json.loads(x["data"])
    return x


class Journal:
    def __init__(self, store):
        self.db = store.db
        self.lock = store.lock
        with self.lock, self.db:
            self.db.executescript("""
            CREATE TABLE IF NOT EXISTS cx_chats(chat TEXT PRIMARY KEY REFERENCES chats(id) ON DELETE CASCADE,enabled INTEGER DEFAULT 0,focus INTEGER DEFAULT 0,lastwake REAL DEFAULT 0);
            CREATE TABLE IF NOT EXISTS cx_threads(id TEXT PRIMARY KEY, title TEXT, path TEXT, offset INTEGER,head INTEGER DEFAULT 0,state TEXT DEFAULT 'unknown', model TEXT DEFAULT '',effort TEXT DEFAULT '',tokens INTEGER DEFAULT 0,activity REAL DEFAULT 0,turn TEXT DEFAULT '', item_cursor TEXT DEFAULT '', wait_cursor TEXT DEFAULT '');
            CREATE TABLE IF NOT EXISTS cx_links(chat TEXT REFERENCES cx_chats(chat) ON DELETE CASCADE,thread TEXT REFERENCES cx_threads(id),policy TEXT,seen INTEGER DEFAULT 0, force_seq INTEGER DEFAULT 0,linked_at REAL DEFAULT 0,PRIMARY KEY(chat,thread));
            CREATE TABLE IF NOT EXISTS cx_events(thread TEXT,seq INTEGER,key TEXT,kind TEXT,tier INTEGER,title TEXT,text TEXT,data TEXT,turn TEXT,ts TEXT,at REAL,PRIMARY KEY(thread,seq), UNIQUE(thread,key));
            CREATE TABLE IF NOT EXISTS cx_actions(id TEXT PRIMARY KEY,chat TEXT REFERENCES cx_chats(chat) ON DELETE CASCADE,kind TEXT,thread TEXT,args TEXT,state TEXT,at REAL);
            CREATE TABLE IF NOT EXISTS cx_log(id INTEGER PRIMARY KEY AUTOINCREMENT,chat TEXT REFERENCES cx_chats(chat) ON DELETE CASCADE,at REAL,thread TEXT,body TEXT);
            CREATE INDEX IF NOT EXISTS cx_log_chat ON cx_log(chat,id);
            CREATE TABLE IF NOT EXISTS cx_batches(id TEXT PRIMARY KEY,chat TEXT REFERENCES cx_chats(chat) ON DELETE CASCADE,ranges TEXT,body TEXT,state TEXT,at REAL);
            """)
            for table, additions in {
                "cx_chats": {"manage": "integer default 0", "force": "integer default 0"},
                "cx_threads": {"owner": "text default 'desktop'", "origin": "text default 'desktop'",
                               "project": "text default ''", "options": "text default '{}'",
                               "usage": "text default '{}'"},
                "cx_actions": {"error": "text default ''", "result": "text default '{}'"},
            }.items():
                columns = {r[1] for r in self.db.execute(f"pragma table_info({table})")}
                for name, spec in additions.items():
                    if name not in columns:
                        self.db.execute(f"alter table {table} add column {name} {spec}")
            # Keep original sequence numbers and delivery cursors even across 1.13.1 histories.
            self.db.execute("""create temp view if not exists cx_visible as
                select * from cx_events where kind not in ('context','token_usage')""")
            # Old desktop draft/provider actions must never be replayed using the new transport.
            if not self.db.execute("select 1 from prefs where key='codexAppServerMigrated'").fetchone():
                self.db.execute("update cx_actions set state='dismissed' where state in ('queued','draft')")
                self.db.execute("insert into prefs(key,val) values('codexAppServerMigrated','1')")
            # An interrupted flush or desktop mutation is indeterminate; never replay by guessing.
            self.db.execute(
                "update cx_batches set state='unknown' where state='writing'"
            )
            self.db.execute(
                "update cx_actions set state='unknown' where state='claimed'"
            )

    def get(self, sql, args=()):
        with self.lock:
            return [dict(row) for row in self.db.execute(sql, args)]

    def enabled(self, cid):
        return bool(
            self.get("select 1 from cx_chats where chat=? and enabled=1", (cid,))
        )

    def enable(self, cid, on):
        with self.lock, self.db:
            self.db.execute(
                "insert into cx_chats(chat,enabled) values(?,?) on conflict(chat) do update set enabled=excluded.enabled",
                (cid, int(on)),
            )

    def permissions(self, cid):
        rows = self.get("select manage,force from cx_chats where chat=? and enabled", (cid,))
        manage = bool(rows and rows[0]["manage"])
        return {"manage": manage, "force": manage and bool(rows[0]["force"])}

    def permissions_set(self, cid, manage, force):
        with self.lock, self.db:
            self.db.execute("update cx_chats set manage=?,force=? where chat=?", (manage, manage and force, cid))

    def log(self, cid, tid, body):
        with self.lock, self.db:
            return self.db.execute("insert into cx_log(chat,at,thread,body) values(?,?,?,?)",
                                   (cid, time.time(), tid, tidy(body, 1200))).lastrowid

    def focus(self, cid):
        with self.lock, self.db:
            self.db.execute("update cx_chats set focus=focus+1 where chat=?", (cid,))

    def link(self, cid, tid, title, mode=DEFAULT, *, fresh=False):
        tid = ident(tid)
        mode = policy(mode)
        with self.lock, self.db:
            self.db.execute(
                "insert into cx_threads(id,title,offset) values(?,?,?) on conflict(id) do nothing",
                (tid, tidy(title, 160) or tid, 0 if fresh else None),
            )
            self.db.execute(
                "insert or ignore into cx_links(chat,thread,policy,seen,linked_at) select ?,id,?,head,? from cx_threads where id=?",
                (cid, mode, time.time(), tid),
            )

    def linked(self, cid, tid):
        tid = ident(tid)
        if not self.get("select 1 from cx_links where chat=? and thread=?", (cid, tid)):
            raise Problem("请先关联这个 Codex 会话。", 409)
        return tid

    def links(self, cid):
        return self.get(
            "select t.id,t.title,t.head,t.state,t.model,t.effort,t.tokens,t.owner,t.origin,t.project,t.options,t.usage,l.policy,l.seen,l.force_seq,l.linked_at from cx_links l join cx_threads t on t.id=l.thread where l.chat=? order by l.rowid",
            (cid,),
        )

    def thread(self, tid):
        return self.get("select * from cx_threads where id=?", (tid,))[0]

    def _update_thread(self, tid, fields):
        self.db.execute("update cx_threads set " + ",".join(k+"=?" for k in fields) +
                        " where id=?", (*fields.values(), tid))

    def update_thread(self, tid, **fields):
        with self.lock, self.db:
            self._update_thread(tid, fields)

    def tracks(self):
        return self.get(
            "select distinct t.* from cx_links l join cx_threads t on t.id=l.thread join cx_chats c on c.chat=l.chat where c.enabled"
        )

    def completion(self, tid, seq, row):
        # Also project legacy rows. A final may precede this page or the last wake cursor.
        if row["kind"] != "turn_completed":
            return row
        row = {**row, "title": LABELS["turn_completed"]}
        if row["text"]:
            prev = self.get("""select kind,turn from cx_events where thread=? and seq<?
                and kind in ('turn_started','turn_completed','turn_interrupted','turn_failed','final_answer')
                order by seq desc limit 1""", (tid, seq))
            if prev and prev[0]["kind"] == "final_answer" and (
                not prev[0]["turn"] or not row["turn"] or prev[0]["turn"] == row["turn"]
            ):
                row["text"] = ""
        return row

    def record(
        self,
        tid,
        events,
        *,
        path=None,
        offset=None,
        baseline=False,
        item_cursor=None,
        wait_cursor=None,
        snapshot=None,
        now=None,
    ):
        at = time.time() if now is None else now
        with self.lock, self.db:
            head = self.db.execute(
                "select head from cx_threads where id=?", (tid,)
            ).fetchone()[0]
            # Never move past a live event concurrently received from the other source.
            baseline = baseline and head == 0
            fields = {}
            for e in events:
                if e["kind"] in ("context", "token_usage"):
                    fields.update(status_fields(e), activity=at)
                    continue
                e = self.completion(tid, head + 1, e)
                d = e["data"]
                cur = self.db.execute(
                    "insert or ignore into cx_events values(?,?,?,?,?,?,?,?,?,?,?)",
                    (
                        tid,
                        head + 1,
                        e["key"],
                        e["kind"],
                        e["tier"],
                        e["title"],
                        e["text"],
                        json.dumps(d, ensure_ascii=False),
                        e["turn"],
                        e["ts"],
                        at,
                    ),
                )
                if not cur.rowcount:
                    continue
                head += 1
                fields.update(head=head, activity=at)
                if e["turn"]:
                    fields["turn"] = e["turn"]
                if e["kind"] in STATES:
                    fields["state"] = STATES[e["kind"]]
            if snapshot:
                fields.update(snapshot)
                if fields.get("state") == "running":
                    fields["activity"] = at
            if fields:
                self._update_thread(tid, fields)
            self.db.execute(
                "update cx_threads set path=coalesce(?,path),offset=coalesce(?,offset),item_cursor=coalesce(?,item_cursor), wait_cursor=coalesce(?,wait_cursor) where id=?",
                (str(path) if path else None, offset, item_cursor, wait_cursor, tid),
            )
            if baseline:
                self.db.execute(
                    "update cx_links set seen=max(seen,?) where thread=?", (head, tid)
                )

    def read(self, cid, tid, since=0, full=False, outputs=False):
        tid = self.linked(cid, tid)
        # Snapshot the cursor first: an event appended during a read belongs to the next page.
        head = self.get("select head from cx_threads where id=?", (tid,))[0]["head"]
        extra = ",at" if outputs else ""
        rows = self.get(
            f"select seq,kind,title,tier,text,data,turn,ts{extra} from cx_visible "
            "where thread=? and seq>? and seq<=? and tier>=? order by seq limit 150",
            (tid, int(since), head, 0 if full else 1),
        )
        rows = [self.completion(tid, r["seq"], decoded(r)) for r in rows]
        last = rows[-1]["seq"] if rows else int(since)
        if not outputs:
            for r in rows:
                r["data"].pop("output", None)
        return {
            "events": rows,
            "cursor": last if len(rows) == 150 else head,
            "hasMore": len(rows) == 150 and last < head,
        }

    def action(self, cid, kind, tid, args, request=None, confirm=False, *, direct=False):
        raw = json.dumps(
            [cid, kind, tid, request if request else args],
            sort_keys=True,
            ensure_ascii=False,
        )
        aid = hashlib.sha256(raw.encode()).hexdigest()[:32]
        state = "claimed" if direct else "confirm" if confirm else "queued"
        body = json.dumps(args, ensure_ascii=False)
        with self.lock, self.db:
            inserted = self.db.execute(
                "insert or ignore into cx_actions(id,chat,kind,thread,args,state,at) values(?,?,?,?,?,?,?)",
                (aid, cid, kind, tid, body, state, time.time()),
            )
            claimed = bool(inserted.rowcount)
            if direct and not claimed:
                claimed = bool(self.db.execute(
                    "update cx_actions set state='claimed',at=? where id=? and state='confirm' and args=?",
                    (time.time(), aid, body)).rowcount)
            row = self.get(
                "select id,state,args,thread,error,result from cx_actions where id=? and chat=?", (aid, cid)
            )[0]
            if row["args"] != body:
                raise Problem("相同回执 ID 已用于不同内容。", 409)
            result = {k: row[k] for k in ("id", "state", "thread", "error")} | json.loads(row["result"])
            if direct:
                result["claimed"] = claimed
            return result

    def prepare(
        self, cid, *, cause="timer", working=False, terminal_busy=False, now=None
    ):
        at = time.time() if now is None else now
        with self.lock, self.db:
            chat = self.get(
                "select lastwake from cx_chats where chat=? and enabled", (cid,)
            )
            if (
                not chat
                or terminal_busy
                or self.get(
                    "select 1 from cx_batches where chat=? and state in ('writing','unknown')",
                    (cid,),
                )
            ):
                return
            groups = []
            trigger = False
            for l in self.links(cid):
                force = l["force_seq"]
                mode = l["policy"]
                tid = l["id"]
                if mode == "manual" and not force:
                    continue
                rows = self.get(
                    "select seq,tier,kind,title,text,turn from cx_visible where thread=? and seq>? and tier>=1 order by seq",
                    (tid, l["seen"]),
                )
                if force and (
                    target := self.get(
                        "select seq,tier,kind,title,text,turn from cx_visible where thread=? and seq=?",
                        (tid, force),
                    )
                ):
                    rows = [r for r in rows if r["seq"] <= force]
                    rows = (
                        rows if any(r["seq"] == force for r in rows) else rows + target
                    )
                if not rows:
                    continue
                rows = [self.completion(tid, r["seq"], r) for r in rows]
                due = any(r["tier"] == 2 for r in rows) or (
                    not working
                    and (
                        mode.startswith("checkpoint:")
                        and at - max(l["linked_at"], chat[0]["lastwake"])
                        >= int(mode[11:-1]) * 60
                        or mode.startswith("watch:")
                        and any(
                            mode[6:].casefold()
                            in (r["title"] + " " + r["text"]).casefold()
                            for r in rows
                        )
                    )
                )
                trigger |= (
                    bool(force)
                    or cause == "user"
                    or due
                    and at - chat[0]["lastwake"] >= 120
                )
                groups.append((tid, l["title"], rows))
            if not trigger or not groups:
                return
            ranges = {tid: [rows[0]["seq"], rows[-1]["seq"]] for tid, _, rows in groups}
            lines = ["【Codex 回报】"]
            for tid, title, rows in groups:
                lo, hi = ranges[tid]
                lines.append(
                    f"{title if title != tid else '桌面会话'} · {tid} · #{lo}–#{hi}"
                )
                tail = rows if len(rows) <= 5 else [rows[0], *rows[-4:]]
                if len(tail) < len(rows):
                    lines.append(f"共 {len(rows)} 项，以下为摘要。")
                lines.extend(
                    f"• {e['title']}" + (f"：{e['text'][:320]}" if e["text"] else "")
                    for e in tail
                )
            batch = {
                "id": uuid.uuid4().hex,
                "chat": cid,
                "ranges": ranges,
                "body": "\n".join(lines),
            }
            self.db.execute(
                "insert into cx_batches values(?,?,?,?,?,?)",
                (batch["id"], cid, json.dumps(ranges), batch["body"], "writing", at),
            )
            return batch

    def settle(self, b, state):
        if not b:
            return
        with self.lock, self.db:
            cur = self.db.execute(
                "update cx_batches set state=? where id=? and state='writing'",
                (state, b["id"]),
            )
            if cur.rowcount and state == "delivered":
                for tid, (_, end) in b["ranges"].items():
                    self.db.execute(
                        "update cx_links set seen=max(seen,?),force_seq=case when force_seq<=? then 0 else force_seq end where chat=? and thread=?",
                        (end, end, b["chat"], tid),
                    )
                self.db.execute(
                    "update cx_chats set lastwake=? where chat=?",
                    (time.time(), b["chat"]),
                )

    def cleanup(self, at):
        with self.lock, self.db:
            self.db.execute(
                "update cx_actions set state='unknown' where state='claimed' and at<?",
                (at - 600,),
            )
            # Retain pending events even if the app was closed for a long time.
            self.db.execute(
                "delete from cx_events where at<? and (not exists(select 1 from cx_links where thread=cx_events.thread) or seq<=(select min(seen) from cx_links where thread=cx_events.thread))",
                (at - 30 * 86400,),
            )
