"""Opt-in Claude/Codex coordination and delivery of public progress summaries."""

import hmac
import json
import os
import secrets
import sys
import threading
import time
from pathlib import Path
from uuid import uuid4

from codex_app_events import event
from codex_app_server import Disconnected
from codex_desktop import desktop_index, desktop_title, open_desktop, watch_directory, DesktopPresence
from codex_events import desktop_snapshot, ident, locate, tail, tidy, LABELS, SENSITIVE
from codex_journal import Journal, policy
from codex_release import ReleaseSettings
from codex_workspace import Workspace, options
from codex_mcp import TOOLS as MCP_TOOLS
from engine import Problem

TOOLS = {t['name'] for t in MCP_TOOLS}
MANAGEMENT = {
    'codex_create': '新建会话', 'codex_link': '关联会话', 'codex_unlink': '取消关联',
    'codex_settings': '修改设置', 'codex_takeover': '接管写入', 'codex_force_takeover': '强制接管',
    'codex_handoff': '交回桌面端', 'codex_open': '打开 Codex 桌面端', 'codex_watch': '修改关注策略',
}


def writer_command(flag, path):
    return [
        sys.executable,
        *(
            []
            if getattr(sys, "frozen", False)
            else [str(Path(__file__).with_name("inkharbor.py"))]
        ),
        flag,
        str(path),
    ]


class Collaboration:
    def __init__(self, desk, *, home=None, clock=time.time, workspace=Workspace):
        self.desk = desk
        self.db = Journal(desk.store)
        self.home = Path(home or os.getenv("CODEX_HOME") or Path.home() / ".codex")
        self.home_root = desk.root / "codex-collaboration"
        self.clock = clock
        self.stop = threading.Event()
        self.ready = threading.Event()
        self.actions = threading.Event()
        self.workers = []
        self.locks = {}
        self.guard = threading.RLock()
        self.tokens = {}
        self.endpoint = None
        self.last_clean = 0
        self.last_search = {}
        self.snapshots = {}
        self.title_checks = {}
        self.holds = {}
        self.pending_state = {}
        self.force_notice = None
        self.presence = DesktopPresence()
        self.release_settings = ReleaseSettings(self.home, desk.store)
        self.work = workspace(self)

    def bind(self, port):
        self.endpoint = f"http://127.0.0.1:{port}"
        if self.db.get("select 1 from cx_chats where enabled limit 1"):
            self.start()

    def start(self):
        with self.guard:
            if self.workers:
                self.ready.set()
                return
            for fn in (self.loop, self.work_loop, self.action_loop,
                       lambda: watch_directory(self.home / "sessions", self.stop, self.ready)):
                t = threading.Thread(target=fn, daemon=True)
                self.workers.append(t)
                t.start()

    def lock(self, cid):
        with self.guard:
            return self.locks.setdefault(cid, threading.RLock())

    def shutdown(self):
        self.stop.set()
        self.ready.set()
        self.actions.set()
        self.work.app.close()
        for t in self.workers:
            if t is not threading.current_thread():
                t.join(2)

    def config(self, cid):
        if not self.endpoint or not self.db.enabled(cid):
            return []
        return ["--mcp-config", str(self.config_file(cid))]

    def config_file(self, cid):
        cid = ident(cid)
        self.home_root.mkdir(exist_ok=True, mode=0o700)
        with self.guard:
            token = self.tokens.setdefault(cid, secrets.token_urlsafe(32))
            path = self.home_root / (cid + ".json")
            command = writer_command(
                "--frontstage-codex-mcp", self.home_root / (cid + ".rpc")
            )
            self.put_file(
                self.home_root / (cid + ".rpc"),
                {"url": self.endpoint + "/frontstage/codex/" + cid, "cap": token},
            )
            self.put_file(
                path,
                {
                    "mcpServers": {
                        "frontstage-codex": {
                            "type": "stdio",
                            "command": command[0],
                            "args": command[1:],
                        }
                    }
                },
            )
            return path

    def put_file(self, path, obj):
        raw = json.dumps(obj, ensure_ascii=False).encode("utf8")
        self.home_root.mkdir(exist_ok=True, mode=0o700)
        if path.is_file() and path.read_bytes() == raw:
            return
        tmp = path.with_suffix("." + uuid4().hex + ".tmp")
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(fd, "wb") as f:
            f.write(raw)
        os.replace(tmp, path)

    def authorized(self, cid, provided):
        expected = self.tokens.get(cid)
        return bool(expected and hmac.compare_digest(provided.encode(), ("Bearer " + expected).encode()))

    def list_threads(self, cid, query=""):
        linked = {r['id']: r for r in self.work.present(self.db.links(cid))}
        rows = [r for r in linked.values() if query.casefold() in (r['title'] + ' ' + r['id']).casefold()]
        rows += [{**r, 'origin': 'desktop', 'ownership': 'desktop'} for r in desktop_index(self.home, query)
                 if r['id'] not in linked and not self.db.get("select 1 from cx_threads where id=? and origin='frontstage'", (r['id'],))]
        return rows

    def decorate(self, cid, messages):
        targets = [
            m
            for m in messages
            if m.get("role") == "user"
            and "【Codex 回报】" in m.get("text", "")
            and not m.get("meta", {}).get("codexReport")
        ]
        if not targets:
            return
        batches = self.db.get(
            "select body from cx_batches where chat=? and state='delivered' order by at desc",
            (cid,),
        )
        for m in targets:
            hit = next((b["body"] for b in batches if b["body"] in m["text"]), None)
            if hit:
                m.setdefault("meta", {})["codexReport"] = hit

    def pending_counts(self):
        return {
            r["chat"]: r["n"]
            for r in self.db.get(
                "select l.chat,count(*) as n from cx_links l join cx_chats c on c.chat=l.chat join cx_events e on e.thread=l.thread and e.seq>l.seen where c.enabled and e.tier>=1 group by l.chat"
            )
        }

    def panel(self, cid):
        enabled = self.db.enabled(cid)
        links = self.work.present(self.db.links(cid), chat=cid) if enabled else []
        flags = self.db.get("select focus from cx_chats where chat=?", (cid,))
        actions = self.db.get("select id,kind,thread,args,state,error from cx_actions where chat=? and state in ('confirm','queued','claimed','unknown','failed') order by at", (cid,)) if enabled else []
        return {
            'enabled': enabled, 'permissions': self.db.permissions(cid), 'focus': flags[0]['focus'] if flags else 0, 'links': links,
            'actions': [{**r, 'args': json.loads(r['args'])} for r in actions],
            'requests': self.work.pending({r['id'] for r in links}),
            'cli': self.work.app.info(), 'desktopRunning': self.presence.get(),
            'fullAccessConfirmed': bool(self.desk.store.preference('fullAccessConfirmed')),
            'project': self.project(cid),
            'unknown': self.db.get("select id from cx_batches where chat=? and state='unknown'", (cid,)),
            'receipts': self.db.get("select id,state,kind,thread,error from cx_actions where chat=? order by at desc limit 20", (cid,)),
            'pending': self.pending_counts().get(cid, 0),
        }

    def project(self, cid):
        store = self.desk.store
        project = store.project(store.chat(cid)['project']) or {}
        return str(project.get('path') or getattr(self.desk, 'workspace', self.desk.root))

    def create_request(self, cid, args, *, human=False, direct=False):
        raw_title, raw_project = args.get('title') or 'Codex 会话', args.get('project') or self.project(cid)
        title, project = tidy(raw_title, 160), tidy(raw_project, 4000)
        if not human and (not args.get('project') or not Path(project).is_absolute() or not Path(project).is_dir()):
            raise Problem('project 必须是已存在的绝对目录。')
        opts = options({**args, 'effort': args.get('effort') or args.get('thinking')})
        if not human:
            opts = {k: v for k, v in opts.items() if k in ('model', 'effort')}
        elif opts.get('sandbox') == 'danger-full-access':
            self.work.confirm_full(args.get('confirmFullAccess') is True)
        payload = {'title': title, 'project': project, **opts}
        if not human:
            payload['notify'] = True
        r = self.db.action(cid, 'create', '', payload, args.get('requestId') or (uuid4().hex if human else None),
                           not (human or direct), direct=direct)
        if direct:
            if r.pop('claimed'):
                return self.execute_action(cid, '', 'create', r['id'], payload)
            return r
        self.actions.set()
        return r

    def tool(self, cid, name, a):
        if not self.db.enabled(cid) or name not in TOOLS:
            raise Problem('此会话未启用 Codex 协作。', 403)
        self.db.focus(cid)
        self.desk.index_changed()
        tid = a.get('thread') or a.get('threadId')
        if name == 'codex_threads':
            return {'threads': self.list_threads(cid, str(a.get('query') or ''))}
        if name == 'codex_status':
            # Do not expose approval contents or user answers to Claude.
            status = self.panel(cid)
            status['requests'] = [{k: q[k] for k in ('thread', 'kind', 'title')} for q in status['requests']]
            status['permissions']['changeSandbox'] = status.pop('fullAccessConfirmed') and status['permissions']['manage']
            return status
        if name in MANAGEMENT:
            try:
                result, note = self.manage(cid, name, tid, a)
            except Problem as exc:
                self.receipt(cid, tid or '', f'{MANAGEMENT[name]}失败 · {exc}')
                raise
            self.receipt(cid, result.get('thread') or tid or '', note, force=name == 'codex_force_takeover')
            return result
        tid = self.db.linked(cid, tid)
        if name in ('codex_send', 'codex_interrupt'):
            args = {}
            if name == 'codex_send':
                msg = a.get('message')
                if not isinstance(msg, str) or not msg.strip():
                    raise Problem('消息不能为空。')
                if SENSITIVE.search(msg):
                    raise Problem('不能转发含敏感字段的消息。')
                args['message'] = msg
            r = self.db.action(cid, 'send' if name == 'codex_send' else 'interrupt', tid, args, a.get('requestId'))
            self.actions.set()
            return r
        if name == 'codex_read':
            return self.db.read(cid, tid, a.get('since', 0), a.get('level') == 'full', a.get('includeOutputs') is True)

    def receipt(self, cid, tid, note, *, force=False):
        body = tidy('Claude · ' + note, 1200)
        rid = self.db.log(cid, tidy(tid, 100), body)
        if force:
            self.force_notice = {'id': rid, 'body': body}
        self.desk.index_changed()

    def manage(self, cid, name, tid, a):
        rights = self.db.permissions(cid)
        if name == 'codex_create':
            result = self.create_request(cid, a, direct=rights['manage'])
            status = {'confirm': '申请新建', 'done': '已新建并关联', 'failed': '新建失败'}.get(result['state'], '已提交新建请求')
            return result, f"{status} · {a.get('title') or 'Codex 会话'} · {a.get('project')}"
        if name == 'codex_link':
            tid = ident(tid)
            title = tidy(a.get('title'), 160) or tid
            if not any(l['id'] == tid for l in self.db.links(cid)):
                if not rights['manage']:
                    return self.db.action(cid, 'link', tid, {'title': title}, confirm=True), '申请关联会话'
                self.link_thread(cid, tid, title)
                with self.db.lock, self.db.db:
                    self.db.db.execute("update cx_actions set state='done' where chat=? and thread=? and kind='link' and state='confirm'", (cid, tid))
                self.ready.set()
            return {'state': 'linked', 'thread': tid}, '已关联会话'
        if name == 'codex_open':
            return open_desktop(self.db.linked(cid, tid) if tid else None), '已请求打开 Codex 桌面端'
        if name == 'codex_watch':
            result = self.set_policy(cid, self.db.linked(cid, tid), a.get('policy'))
            return result, '关注策略 · ' + result['policy']
        if not rights['manage']:
            raise Problem('请在当前聊天的 Codex 面板开启「允许 Claude 自主管理 Codex 会话」。', 403)
        tid = self.db.linked(cid, tid)
        if name == 'codex_unlink':
            self.unlink(cid, tid)
            return {'state': 'unlinked'}, '已取消关联'
        if name == 'codex_settings':
            changes = {k: a[k] for k in ('model', 'effort', 'mode', 'sandbox', 'approval') if k in a}
            with self.work.gates[tid]:
                opts = json.loads(self.db.thread(tid)['options'])
                if 'confirmFullAccess' in a or (not self.desk.store.preference('fullAccessConfirmed') and
                        any(k in changes and changes[k] != opts.get(k) for k in ('sandbox', 'approval'))):
                    raise Problem('更改沙箱或审批权限前，请由用户在工作区确认完全访问。', 403)
                result = self.work.settings(tid, {**opts, **changes})
            return result, '已修改下轮设置 · ' + ' / '.join(f'{k}={v}' for k, v in changes.items())
        if name == 'codex_handoff':
            return self.work.handoff(tid), '已请求交回 Codex 桌面端'
        if name == 'codex_force_takeover':
            if not rights['force']:
                raise Problem('请在当前聊天的 Codex 面板开启「允许 Claude 强制接管」。', 403)
            reason = tidy(a.get('reason'), 600).strip()
            if not reason:
                raise Problem('强制接管必须说明原因。')
            self.work.force_takeover(cid, tid, autonomous=True)
            return {'state': 'waiting'}, '已发起强制接管，已请求关闭整个 Codex 桌面端 · 理由：' + reason
        if name == 'codex_takeover':
            if a.get('cancel') is True:
                self.work.cancel_takeover(cid, tid)
                return {'state': 'cancelled'}, '已取消等待接管'
            self.work.request_takeover(cid, tid, by_claude=True)
            with self.work.changed:
                pending = self.work.waiting.get(tid)
                state = 'acquired' if not pending else 'active' if pending.state == 'active' else 'waiting'
            return {'state': state}, {'acquired': '已接管写入', 'active': '等待桌面回合结束', 'waiting': '等待释放写入权'}[state]

    def set_policy(self, cid, tid, value):
        mode = policy(value)
        with self.db.lock, self.db.db:
            self.db.db.execute('update cx_links set policy=? where chat=? and thread=?', (mode, cid, tid))
        return {'policy': mode}

    def ui(self, cid, op, a):
        self.desk.store.chat(cid)
        if op == 'state':
            return self.panel(cid)
        if op == 'log':
            return {'rows': self.db.get('select id,at,thread,body from cx_log where chat=? and id>? order by id', (cid, a.get('after', 0)))}
        if op == 'enable':
            self.db.enable(cid, a.get('enabled') is True)
            self.start()
            self.desk.index_changed()
            return self.panel(cid)
        if not self.db.enabled(cid):
            raise Problem('请先启用 Codex 协作。', 409)
        if op == 'permissions':
            self.db.permissions_set(cid, a.get('manage') is True, a.get('force') is True)
            return self.panel(cid)
        if op == 'models':
            return {'models': self.work.catalogue(), 'cli': self.work.app.info()}
        if op == 'list':
            return {'threads': self.list_threads(cid, str(a.get('query') or ''))}
        if op == 'open' and not a.get('thread'):
            return open_desktop()
        if op == 'create':
            return self.create_request(cid, a, human=True)
        if op == 'link':
            tid = ident(a.get('thread'))
            self.link_thread(cid, tid, tidy(a.get('title'), 160) or tid)
            self.ready.set()
            return self.panel(cid)
        if op == 'action':
            return self.approve(cid, a)
        if op == 'resolve':
            with self.db.lock, self.db.db:
                item = self.db.get("select * from cx_batches where id=? and chat=? and state='unknown'", (a.get('id'), cid))
                if item:
                    self.db.db.execute("update cx_batches set state='writing' where id=?", (item[0]['id'],))
                    self.db.settle({**item[0], 'ranges': json.loads(item[0]['ranges'])},
                                   'delivered' if a.get('delivered') is True else 'failed')
            return self.panel(cid)
        tid = self.db.linked(cid, a.get('thread'))
        if op == 'read':
            return {**self.db.read(cid, tid, a.get('since', 0), True, True), 'live': self.work.streaming(tid)}
        if op == 'watch':
            return self.set_policy(cid, tid, a.get('policy'))
        if op == 'settings':
            return self.work.settings(tid, a)
        if op == 'confirmfull':
            self.work.confirm_full(a.get('confirmFullAccess') is True)
            return {'confirmed': True}
        if op == 'send':
            return self.work.send(tid, a.get('message'), human=True)
        if op == 'interrupt':
            return self.work.interrupt(tid)
        if op == 'respond':
            return self.work.respond(cid, a)
        if op == 'handoff':
            return self.work.handoff(tid)
        if op == 'takeover':
            waiting = self.work.request_takeover(cid, tid)
            return {**self.panel(cid), 'offerReleaseSettings': waiting and self.release_settings.offer()}
        if op == 'canceltakeover':
            self.work.cancel_takeover(cid, tid)
            return self.panel(cid)
        if op == 'forceprepare':
            return self.work.prepare_force(cid, tid)
        if op == 'forcecancel':
            self.work.cancel_force(cid, tid, a.get('token'))
            return {'cancelled': True}
        if op == 'forceconfirm':
            self.work.force_takeover(cid, tid, a.get('token'))
            return self.panel(cid)
        if op == 'open':
            return open_desktop(tid)
        if op == 'unlink':
            self.unlink(cid, tid)
            return self.panel(cid)
        if op == 'forward':
            seq = int(a.get('seq', 0))
            if not self.db.get('select 1 from cx_visible where thread=? and seq=?', (tid, seq)):
                raise Problem('这条事件已过期。', 404)
            with self.db.lock, self.db.db:
                self.db.db.execute('update cx_links set force_seq=? where chat=? and thread=?', (seq, cid, tid))
            self.ready.set()
            return {'queued': True}
        raise Problem('未知协作操作。', 404)

    def unlink(self, cid, tid):
        self.work.cancel_takeover(cid, tid)
        with self.lock(cid), self.db.lock, self.db.db:
            self.db.db.execute('delete from cx_links where chat=? and thread=?', (cid, tid))
            self.db.db.execute("update cx_actions set state='dismissed' where chat=? and thread=? and state in ('queued','confirm')", (cid, tid))

    def approve(self, cid, a):
        with self.lock(cid):
            rows = self.db.get('select * from cx_actions where chat=? and id=?', (cid, a.get('id')))
            if not rows:
                raise Problem('请求不存在。', 404)
            r = rows[0]
            want = a.get('decision')
            if want == 'dismiss' and r['state'] in ('confirm', 'queued', 'unknown', 'failed'):
                new = 'dismissed'
            elif want == 'approve' and r['state'] == 'confirm':
                if r['kind'] == 'link':
                    self.link_thread(cid, r['thread'], json.loads(r['args']).get('title'))
                    new = 'done'
                else:
                    new = 'queued'
            else:
                return self.panel(cid)
            with self.db.lock, self.db.db:
                self.db.db.execute('update cx_actions set state=?,at=? where id=? and state=?',
                                   (new, time.time(), r['id'], r['state']))
            self.actions.set()
            self.ready.set()
        return self.panel(cid)

    def link_thread(self, cid, tid, title):
        known = self.db.get('select * from cx_threads where id=?', (tid,))
        if not known and not locate(self.home, tid):
            raise Problem('找不到对应的桌面会话记录；请在 Codex 中打开会话后重试。', 404)
        self.db.link(cid, tid, title)
        with self.work.gates[tid]:
            row = self.db.thread(tid)
            if row['owner'] == 'desktop':
                self.refresh(row)

    def work_loop(self):
        while not self.stop.is_set():
            self.work.restore()
            self.stop.wait(0.5)

    def action_cycle(self):
        rows = self.db.get("select a.* from cx_actions a join cx_chats c on c.chat=a.chat where a.state='queued' and c.enabled order by a.at")
        for r in rows:
            if self.stop.is_set():
                break
            cid, tid, kind, aid = (r[k] for k in ('chat', 'thread', 'kind', 'id'))
            args = json.loads(r['args'])
            gate = self.work.gates[tid] if tid else threading.RLock()
            if not gate.acquire(blocking=False):
                continue
            try:
                if self.work.humans.get(tid, 0):
                    continue
                with self.db.lock, self.db.db:
                    changed = self.db.db.execute("update cx_actions set state='claimed',at=? where id=? and state='queued'",
                                                  (time.time(), aid)).rowcount
                if not changed:
                    continue
                result = self.execute_action(cid, tid, kind, aid, args)
                if result['state'] == 'done' and kind == 'create' and args.get('notify'):
                    thread = result['thread']
                    self.db.record(thread, [event('thread_ready', '', aid, '用户已确认，可向这个会话发送委派任务。')])
                    self.ready.set()
            finally:
                gate.release()

    def execute_action(self, cid, tid, kind, aid, args):
        result, error, state = {}, '', 'done'
        try:
            if kind == 'create':
                result = self.work.create(cid, args)
            else:
                self.db.linked(cid, tid)
                result = self.work.send(tid, args['message']) if kind == 'send' else self.work.interrupt(tid)
        except (Problem, OSError) as exc:
            state = 'unknown' if isinstance(exc, Disconnected) and exc.uncertain else 'failed'
            error = str(exc) if isinstance(exc, Problem) else '无法访问项目文件夹。'
        with self.db.lock, self.db.db:
            self.db.db.execute("update cx_actions set thread=?,state=?,error=?,result=? where id=? and state='claimed'",
                               (result.get('thread', tid), state, error, json.dumps(result), aid))
        return {'id': aid, 'thread': tid, 'state': state, 'error': error, **result}

    def action_loop(self):
        while not self.stop.is_set():
            self.action_cycle()
            self.actions.wait(0.5)
            self.actions.clear()

    def refresh(self, l):
        tid = l['id']
        with self.work.gates[tid]:
            l = self.db.thread(tid)
            if l['owner'] != 'desktop':
                return
            path = Path(l['path']) if l['path'] else None
            now = self.clock()
            if not l['title'] or l['title'] == tid:
                index = self.home / 'session_index.jsonl'
                if index.is_file() and self.title_checks.get(tid) != (stamp := index.stat().st_mtime_ns):
                    if title := desktop_title(self.home, tid):
                        self.db.update_thread(tid, title=title)
                    self.title_checks[tid] = stamp
            first = path is None
            if path is None or not path.is_file():
                if now - self.last_search.get(tid, -3600) < 20:
                    return
                self.last_search[tid] = now
                path = locate(self.home, tid, managed=l['origin'] == 'frontstage')
            if not path:
                return
            size = path.stat().st_size
            offset = l['offset']
            backfill = self.snapshots.get(tid) != path or (offset or 0) > size
            if not backfill and size == offset:
                return
            offset, rows = tail(path, offset)
            snapshot = desktop_snapshot(path, offset) if backfill else {}
            self.db.record(tid, rows, path=path, offset=offset, baseline=first and l['offset'] is None,
                           now=now, snapshot=snapshot)
            self.snapshots[tid] = path

    def pending_mode(self, cid):
        d = self.desk
        with d.lock:
            chat = d.store.chat(cid)
            owner = d.writer(cid, chat["native"])
            archived = bool(chat.get("archived"))
            if owner and owner.chat != cid:
                return "busy"
            if archived or d.closing:
                return "busy"
            if owner is None:
                return (
                    "resume"
                    if chat["native"]
                    else "new"
                    if self.db.get(
                        "select 1 from cx_links where chat=? and force_seq>0", (cid,)
                    )
                    else "busy"
                )
            if owner is d.terminals.get(cid):
                return (
                    "terminal"
                    if owner.view.get("status") == "idle" and owner.view.get("inputReady")
                    and not owner.finished
                    and not owner.retiring
                    and not owner.restart
                    and not owner.active()
                    else "busy"
                )
            if (
                not owner.input_ready.is_set()
                or not owner.input_open
                or owner.read_only
                or owner.pending
            ):
                return "busy"
            return "working" if owner.phase == "generating" else "stream"

    def wake(self, cid):
        if self.stop.is_set():
            return
        with self.lock(cid):
            if self.holds.get(cid, 0) > time.monotonic():
                return
            mode = self.pending_mode(cid)
            if mode == "busy":
                return
            batch = self.db.prepare(cid, working=mode == "working", now=self.clock())
            if not batch:
                return
            if self.holds.get(cid, 0) > time.monotonic():
                self.db.settle(batch, "failed")
                return
            self.send_batch(cid, mode, batch)

    def send_batch(self, cid, mode, batch):
        try:
            if mode == "terminal":
                t = self.desk.terminals[cid]
                if self.desk.terminal_restart(t, self.desk.store.chat(cid), check_route=True):
                    self.db.settle(batch, "failed")
                    return
                with t.lock:
                    if t.view.get("status") != "idle":
                        self.db.settle(batch, "failed")
                        return
                    self.desk.terminal_send(
                        t, {"text": batch["body"]}, report=batch, idle_only=True
                    )
            else:
                chat = self.desk.store.chat(cid)
                self.desk.conversation_turn(
                    cid,
                    {
                        "text": batch["body"],
                        "model": chat["model"],
                        "effort": chat["effort"],
                        "supplement": True,
                    },
                    report=batch,
                )
        except (Problem, OSError, ValueError, KeyError):
            self.db.settle(batch, "failed")

    def loop(self):
        while not self.stop.is_set():
            try:
                now = self.clock()
                tracks = self.db.tracks()
                for l in tracks:
                    try:
                        if l["owner"] == "desktop":
                            self.refresh(l)
                    except OSError:
                        continue
                    if l["state"] == "running" and now - l["activity"] >= 30 * 60:
                        current = self.db.get(
                            "select activity,state from cx_threads where id=?",
                            (l["id"],),
                        )[0]
                        if (
                            current["activity"] == l["activity"]
                            and current["state"] == "running"
                        ):
                            self.db.record(
                                l["id"],
                                [
                                    {
                                        "key": "stalled:" + str(l["head"]),
                                        "turn": l["turn"],
                                        "ts": "",
                                        "kind": "stalled",
                                        "tier": 2,
                                        "title": LABELS["stalled"],
                                        "text": "30 分钟未收到进展",
                                        "data": {},
                                    }
                                ],
                                now=now,
                            )
                for row in self.db.get("select chat from cx_chats where enabled"):
                    self.wake(row["chat"])
                counts = self.pending_counts()
                if counts != self.pending_state:
                    self.pending_state = counts
                    self.desk.index_changed()
                if now - self.last_clean > 86400:
                    self.db.cleanup(now)
                    self.last_clean = now
            except (Problem, OSError, ValueError):
                pass
            self.ready.wait(2)
            self.ready.clear()
            self.stop.wait(0.18)
