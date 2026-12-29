"""Own Codex subscriptions, project notifications and expose native user decisions."""

import json
import secrets
import threading
import time
from collections import defaultdict
from dataclasses import dataclass
from pathlib import Path

from codex_app_events import (COMMAND, FILE, QUESTION, diff_event, event, item_event,
                              plan_event, request_details, turn_event)
from codex_app_server import AppServer, Disconnected, RpcError
from codex_desktop import close_desktop, open_desktop
from codex_events import locate, tidy, SENSITIVE
from codex_release import DELAY
from engine import Problem

SANDBOXES = ('read-only', 'workspace-write', 'danger-full-access')
POLICIES = ('untrusted', 'on-request', 'never')
SETTINGS = ('model', 'effort', 'sandbox', 'approval', 'mode')
FULL = '首次使用完全访问，请先在工作区确认。'
BUSY = 'Codex 桌面端仍在使用这个会话 · 只读。'
RELEASE_TIMEOUT = DELAY + 15
DESKTOP_WORKING = ('running', 'waiting', 'stalled')
FORCE_STATES = ('active', 'releasing', 'timedout')
FORCE_TIMEOUT = 10
FORCE_DONE = '已接管写入。之后可手动打开 Codex；要交回此会话，请点「在 Codex 中接手」。'


@dataclass
class Takeover:
    chat: str
    state: str = 'releasing'
    deadline: float | None = None
    next_try: float = 0
    confirmation: tuple[str, float, bool] | None = None
    by_claude: bool = False


class TakeoverCancelled(Exception):
    pass


def options(data):
    result = {}
    for k in SETTINGS:
        v = data.get(k)
        if v in (None, '', 'default'):
            continue
        if not isinstance(v, str) or (k == 'sandbox' and v not in SANDBOXES or
                                      k == 'approval' and v not in POLICIES or
                                      k == 'mode' and v != 'plan'):
            raise Problem('Codex 会话设置无效。')
        result[k] = v.strip()
    return result


def overrides(opts):
    out = {'approvalsReviewer': 'user'}
    out.update({k: opts[k] for k in ('model', 'sandbox') if k in opts})
    if 'approval' in opts:
        out['approvalPolicy'] = opts['approval']
    if 'effort' in opts:
        out['config'] = {'model_reasoning_effort': opts['effort']}
    return out


class Workspace:
    def __init__(self, cx, *, connection=AppServer):
        self.cx, self.db = cx, cx.db
        self.changed = threading.Condition(threading.RLock())
        self.gates = defaultdict(threading.RLock)
        self.sessions = {}
        self.closed = {}
        self.taking = {}                 # stop writes immediately; drain the current turn
        self.waiting = {}                # desktop -> workbench, pending user intent
        self.errors = {}
        self.notices = {}
        self.desktop_close = threading.Lock()
        self.needs_full = set()
        self.questions = {}
        self.humans = defaultdict(int)
        self.models = None
        self.app = connection(cx.home, getattr(cx.desk, 'workspace', cx.desk.root), self.message, self.exited)

    def catalogue(self):
        gen = self.app.ensure()
        with self.changed:
            if self.models and self.models[0] == gen:
                return self.models[1]
        cursor = None
        rows = []
        while True:
            page = self.app.call(gen, 'model/list', {'limit': 80, **({'cursor': cursor} if cursor else {})})
            for m in page.get('data', []):
                if m.get('hidden'):
                    continue
                rows.append({'id': m['model'], 'label': m.get('displayName') or m['model'],
                             'defaultEffort': m.get('defaultReasoningEffort'),
                             'efforts': [e['reasoningEffort'] for e in m.get('supportedReasoningEfforts', [])]})
            cursor = page.get('nextCursor')
            if not cursor:
                break
        with self.changed:
            self.models = (gen, rows)
        return rows

    def present(self, rows, *, chat=None):
        with self.changed:
            for row in rows:
                tid = row['id']
                live = self.sessions.get(tid)
                row['options'] = json.loads(row['options'])
                row['usage'] = json.loads(row['usage'])
                row['turnId'] = live['turn'] if live else ''
                row['ownership'] = ('releasing' if tid in self.taking else
                                    ('workbench' if live and live['ready'] else 'restoring')
                                    if row['owner'] == 'workbench' else 'desktop')
                row['problem'] = self.errors.get(tid, '')
                row['notice'] = self.notices.get(tid, '')
                pending = self.waiting.get(tid)
                row['takeover'] = pending.state if pending else ''
                row['canForce'] = bool(pending and pending.chat == chat and pending.state in FORCE_STATES)
                row['requiresFullAccess'] = tid in self.needs_full
                row['settingsPending'] = bool(live and row['options'] != live['options'])
                if live and live['turn']:
                    row['state'] = 'waiting' if any(q['thread'] == tid for q in self.questions.values()) else 'running'
            return rows

    def pending(self, tids):
        with self.changed:
            return [q.copy() for q in self.questions.values() if q['thread'] in tids]

    def streaming(self, tid):
        with self.changed:
            live = self.sessions.get(tid)
            if not live:
                return []
            rows = []
            for item, e in live['items'].items():
                text = tidy(e['text'], None)
                rows.append(event(e['kind'], e['turn'], item, text, {**e['data'], 'item': item}) | {'live': True})
            return rows

    def check_full(self, tid, effective):
        danger = (effective.get('sandbox') or {}).get('type') == 'dangerFullAccess'
        with self.changed:
            self.needs_full.discard(tid)
            if danger and not self.cx.desk.store.preference('fullAccessConfirmed'):
                self.needs_full.add(tid)
                raise Problem(FULL, 409)

    def settings(self, tid, data):
        desired = options(data)
        if desired.get('sandbox') == 'danger-full-access':
            self.confirm_full(data.get('confirmFullAccess') is True)
        with self.gates[tid]:
            self.db.update_thread(tid, options=json.dumps(desired, ensure_ascii=False))
            with self.changed:
                self.needs_full.discard(tid)
        return {'options': desired}

    def confirm_full(self, confirm):
        store = self.cx.desk.store
        if not store.preference('fullAccessConfirmed'):
            if not confirm:
                raise Problem(FULL, 409)
            store.set_prefs({'fullAccessConfirmed': '1'})
        with self.changed:
            self.needs_full.clear()

    def session(self, tid, gen, result, opts, *, claim=True):
        def safe(t):
            return tidy(t, 500)
        t = result['thread']
        with self.changed:
            prev = self.sessions.get(tid, {})
            self.sessions[tid] = {'gen': gen, 'options': opts, 'effective': {
                'model': result.get('model'), 'effort': result.get('reasoningEffort'),
                'sandbox': result.get('sandbox')}, 'ready': False,
                'turn': prev.get('turn', ''), 'finished': prev.get('finished', set()),
                'items': prev.get('items', {})}
        self.db.update_thread(tid, model=safe(result.get('model')), effort=safe(result.get('reasoningEffort')),
                              project=safe(t.get('cwd') or result.get('cwd')), **({'owner': 'workbench'} if claim else {}))

    def create(self, cid, args):
        opts = options(args)
        if opts.get('sandbox') == 'danger-full-access' and not self.cx.desk.store.preference('fullAccessConfirmed'):
            raise Problem(FULL, 409)
        cwd = Path(args['project'])
        if not cwd.is_absolute() or not cwd.is_dir():
            raise Problem('请选择存在的项目文件夹。')
        gen = self.app.ensure()
        result = self.app.call(gen, 'thread/start', {'cwd': str(cwd), **overrides(opts)})
        tid = result['thread']['id']
        self.db.link(cid, tid, args['title'], fresh=True)
        self.db.update_thread(tid, origin='frontstage', options=json.dumps(opts), state='idle')
        self.session(tid, gen, result, opts)
        with self.changed:
            self.sessions[tid]['ready'] = True
        warning = ''
        try:
            self.app.call(gen, 'thread/name/set', {'threadId': tid, 'name': args['title']})
        except (RpcError, Disconnected) as exc:
            warning = str(exc)  # the ID still exists; never create a second thread to fix the title
        try:
            self.check_full(tid, self.sessions[tid]['effective'])
        except Problem:
            pass  # create is not a model turn; before the first turn ask for confirmation
        return {'thread': tid, 'warning': warning}

    def history(self, tid, gen, previous_owner, *, recovering=False):
        # Backfill via official history RPC, not a rollout file. Page backwards to the last
        # completed turn we observed. A first takeover shows just the most recent page.
        last = self.db.get("select turn from cx_events where thread=? and kind in ('turn_completed','turn_interrupted','turn_failed') order by seq desc limit 1", (tid,))
        anchor = last[0]['turn'] if last else None
        cursor = None
        turns = []
        while True:
            page = self.app.call(gen, 'thread/turns/list', {'threadId': tid, 'limit': 10,
                      'itemsView': 'full', 'sortDirection': 'desc', **({'cursor': cursor} if cursor else {})})
            values = page.get('data', [])
            if not values:
                break
            stop = False
            for t in values:
                if t['id'] == anchor:
                    if previous_owner == 'desktop':
                        # The desktop projection omits the originating user message.
                        turns.append({**t, 'items': [i for i in t.get('items', []) if i.get('type') == 'userMessage']})
                    stop = True
                    break
                turns.append(t)
            cursor = page.get('nextCursor')
            if stop or not anchor or not cursor:
                break
        for t in reversed(turns):
            tid2 = t['id']
            events = [x for i in t.get('items', []) if (x := item_event(i, tid2))]
            end = turn_event(t)
            if t.get('status') == 'inProgress':
                if recovering:
                    events.append(event('turn_interrupted', tid2, text='Codex 进程已重启，未自动重发。'))
            elif end:
                events.append(end)
            # Historical rows remain visible and manually forwardable, but never
            # wake Claude or move the delivery cursor past a concurrent live event.
            if t.get('status') != 'inProgress':
                for e in events:
                    e['tier'] = 0
            self.db.record(tid, events)

    def acquire(self, tid, *, recover=False, intent=None):
        with self.gates[tid]:
            row = self.db.thread(tid)
            opts = json.loads(row['options'])
            with self.changed:
                live = self.sessions.get(tid)
                if live and live['ready'] and self.app.online():
                    return live['gen']
            gen = self.app.ensure()
            subscribed = False
            try:
                result = self.app.call(gen, 'thread/resume', {'threadId': tid, 'excludeTurns': True, **({'cwd': row['project']} if row['project'] else {}), **overrides(opts)})
                self.session(tid, gen, result, opts, claim=False)
                subscribed = True
                self.history(tid, gen, row['owner'], recovering=recover)
            except (Problem, OSError) as exc:
                if subscribed and row['owner'] == 'desktop':
                    self.unload(tid, gen)
                if isinstance(exc, RpcError) and exc.writer:
                    self.db.update_thread(tid, owner='desktop')
                with self.changed:
                    self.errors[tid] = str(exc)
                raise
            with self.changed:
                live = self.sessions.get(tid)
                if not live or live['gen'] != gen or not self.app.online():
                    raise Disconnected()
                cancelled = intent is not None and (self.waiting.get(tid) is not intent or self.cx.stop.is_set())
                if not cancelled:
                    self.db.update_thread(tid, owner='workbench')
                    live['ready'] = True
                    self.errors.pop(tid, None)
                    if intent is not None:
                        self.waiting.pop(tid, None)
            if cancelled:
                self.unload(tid, gen)
                raise TakeoverCancelled()
            try:
                self.check_full(tid, live['effective'])
            except Problem:
                pass
            return gen

    def desktop_active(self, tid):
        row = self.db.thread(tid)
        if row['owner'] != 'desktop':
            return False
        self.cx.refresh(row)
        # App Server's thread/read in a different process can report a live
        # foreign turn as interrupted. Follow the actual desktop journal; the
        # native writer lock remains the final authority in all races.
        return self.db.thread(tid)['state'] in DESKTOP_WORKING

    def request_takeover(self, cid, tid, *, by_claude=False):
        with self.gates[tid]:
            with self.changed:
                if (pending := self.waiting.get(tid)) and pending.state != 'timedout':
                    return False
                self.waiting.pop(tid, None)
                self.notices.pop(tid, None)
            active = self.desktop_active(tid)
            if not active:
                try:
                    self.acquire(tid)
                    return False
                except RpcError as exc:
                    if not exc.writer:
                        raise
            with self.changed:
                now = time.monotonic()
                self.waiting[tid] = Takeover(cid, 'active' if active else 'releasing',
                                             None if active else now + RELEASE_TIMEOUT, now + 1, by_claude=by_claude)
                self.errors.pop(tid, None)
        return True

    def cancel_takeover(self, cid, tid):
        with self.changed:
            if (intent := self.waiting.get(tid)) and intent.chat == cid and intent.state != 'closing':
                self.waiting.pop(tid)
                self.errors.pop(tid, None)

    def prepare_force(self, cid, tid):
        with self.gates[tid]:
            active = self.desktop_active(tid)
            with self.changed:
                intent = self.force_intent(cid, tid)
                token = secrets.token_urlsafe(24)
                intent.confirmation = token, time.monotonic() + 120, active
        return {'token': token, 'active': active}

    def force_intent(self, cid, tid):
        intent = self.waiting.get(tid)
        if (not intent or intent.chat != cid or intent.state not in FORCE_STATES or
                self.db.thread(tid)['owner'] != 'desktop' or self.cx.stop.is_set()):
            raise Problem('会话接管状态已变化，请重新检查。', 409)
        return intent

    def cancel_force(self, cid, tid, token):
        with self.changed:
            intent = self.waiting.get(tid)
            if intent and intent.chat == cid and intent.confirmation and intent.confirmation[0] == token:
                intent.confirmation = None

    def force_takeover(self, cid, tid, token=None, *, autonomous=False):
        if not self.desktop_close.acquire(blocking=False):
            raise Problem('另一次强制接管正在关闭 Codex 桌面端。', 409)
        try:
            with self.gates[tid]:
                active = self.desktop_active(tid)
                with self.changed:
                    intent = self.force_intent(cid, tid)
                    confirm = intent.confirmation
                    if autonomous:
                        if not self.db.permissions(cid)['force']:
                            raise Problem('请在 Codex 面板开启「允许 Claude 强制接管」。', 403)
                    else:
                        if not confirm or confirm[0] != token:
                            raise Problem('请重新确认强制接管。', 409)
                        if time.monotonic() > confirm[1] or (active and not confirm[2]):
                            intent.confirmation = None
                            raise Problem('会话状态已变化，请重新确认强制接管。', 409)
                    intent.confirmation = None
                    intent.by_claude = autonomous
                    intent.state = 'closing'
                    self.errors.pop(tid, None)
                try:
                    own = self.app.process
                    close_desktop({own.pid} if own and own.poll() is None else set())
                except (Problem, OSError) as exc:
                    with self.changed:
                        intent.state = 'timedout'
                        self.errors[tid] = str(exc) if isinstance(exc, Problem) else '无法关闭 Codex 桌面端。'
                    if autonomous:
                        raise Problem(self.errors[tid], 409) from exc
                    return
                with self.changed:
                    intent.state = 'forced'
                    intent.next_try = time.monotonic()
                    intent.deadline = intent.next_try + FORCE_TIMEOUT
        finally:
            self.desktop_close.release()
            self.cx.ready.set()

    def advance_takeover(self, tid, now):
        with self.gates[tid]:
            with self.changed:
                intent = self.waiting.get(tid)
                if not intent or intent.state in ('closing', 'timedout') or now < intent.next_try:
                    return
                intent.next_try = now + 1
                forced = intent.state == 'forced'
            try:
                if not self.db.enabled(intent.chat):
                    self.cancel_takeover(intent.chat, tid)
                    return
                self.db.linked(intent.chat, tid)
                if not forced:
                    active = self.desktop_active(tid)
                    with self.changed:
                        if self.waiting.get(tid) is not intent:
                            return
                        if active:
                            intent.state, intent.deadline = 'active', None
                            return
                        intent.state = 'releasing'
                        if intent.deadline is None:
                            intent.deadline = now + RELEASE_TIMEOUT
                self.acquire(tid, intent=intent, recover=forced)
                if forced:
                    with self.changed:
                        self.notices[tid] = FORCE_DONE
                if intent.by_claude:
                    self.cx.receipt(intent.chat, tid, '强制接管成功' if forced else '已接管写入')
            except TakeoverCancelled:
                return
            except (Problem, OSError) as exc:
                with self.changed:
                    if self.waiting.get(tid) is not intent:
                        return
                    if isinstance(exc, RpcError) and exc.writer:
                        self.errors.pop(tid, None)
                        if now < intent.deadline:
                            return
                        self.errors[tid] = ('强制接管超时：会话仍被另一个 Codex 进程占用。' if forced else
                            '等待超时：Codex 仍持有写入权。请在桌面端切走此会话；如果刚设置了释放延迟，请先手动重启 Codex，再试一次。')
                        intent.state = 'timedout'
                    else:
                        self.errors[tid] = str(exc) if isinstance(exc, Problem) else '无法读取 Codex 会话状态。'
                        self.waiting.pop(tid, None)
                    error = self.errors[tid]
                if intent.by_claude:
                    self.cx.receipt(intent.chat, tid, '接管未完成 · ' + error)

    def unload(self, tid, gen):
        with self.changed:
            self.closed.pop(tid, None)
        r = self.app.call(gen, 'thread/unsubscribe', {'threadId': tid})
        if r.get('status') != 'notLoaded':
            with self.changed:
                if not self.changed.wait_for(lambda: self.closed.get(tid) == gen or not self.app.online(), 8):
                    raise Problem('尚未确认 Codex 已释放写入权；请重试。', 409)
                if self.closed.get(tid) != gen:
                    raise Disconnected('Codex 连接已断开，未确认交接。')
        with self.changed:
            self.sessions.pop(tid, None)

    def handoff(self, tid):
        with self.gates[tid]:
            row = self.db.thread(tid)
            if row['owner'] != 'workbench':
                return open_desktop(tid)
            with self.changed:
                self.taking[tid] = True
                self.errors.pop(tid, None)
                self.notices.pop(tid, None)
        self.cx.ready.set()
        return {'pending': True}

    def advance_handoff(self, tid):
        with self.gates[tid]:
            with self.changed:
                if tid not in self.taking:
                    return
                live = self.sessions.get(tid)
                if live and live['turn']:
                    return
                # No user requests can be left unanswered in a completed turn.
                if any(q['thread'] == tid for q in self.questions.values()):
                    return
            try:
                gen = live['gen'] if live else self.acquire(tid, recover=True)
                self.unload(tid, gen)
                row = self.db.thread(tid)
                path = locate(self.cx.home, tid, managed=row['origin'] == 'frontstage')
                if path:
                    self.db.update_thread(tid, path=str(path), offset=path.stat().st_size)
                self.db.update_thread(tid, owner='desktop')
                open_desktop(tid)
            except (OSError, Problem) as exc:
                with self.changed:
                    self.errors[tid] = str(exc) if isinstance(exc, Problem) else '无法完成桌面接手。'
            finally:
                with self.changed:
                    self.taking.pop(tid, None)
                self.cx.ready.set()

    def restore(self):
        tracks = self.db.tracks()
        for row in tracks:
            if self.cx.stop.is_set():
                break
            tid = row['id']
            try:
                with self.changed:
                    waiting = tid in self.taking
                    acquiring = tid in self.waiting
                if waiting:
                    self.advance_handoff(tid)
                elif acquiring:
                    self.advance_takeover(tid, time.monotonic())
                elif row['owner'] == 'workbench' and not self.loaded(tid):
                    self.acquire(tid, recover=True)
            except (Problem, OSError) as exc:
                with self.changed:
                    self.errors[tid] = str(exc) if isinstance(exc, Problem) else '无法读取 Codex 会话。'
        with self.changed:
            orphans = self.waiting.keys() - {row['id'] for row in tracks}
        for tid in orphans:
            self.advance_takeover(tid, time.monotonic())

    def busy(self):
        with self.changed:
            return bool(self.questions or any(s["turn"] for s in self.sessions.values()))

    def loaded(self, tid):
        with self.changed:
            live = self.sessions.get(tid)
            return bool(live and live['ready'] and self.app.online())

    def send(self, tid, text, *, human=False):
        if not isinstance(text, str) or not text.strip():
            raise Problem('消息不能为空。')
        if SENSITIVE.search(text):
            raise Problem('不能转发含敏感字段的消息。')
        with self.changed:
            if human:
                self.humans[tid] += 1
        try:
            with self.gates[tid]:
                return self.write_turn(tid, text)
        finally:
            if human:
                with self.changed:
                    self.humans[tid] -= 1

    def write_turn(self, tid, text):
        row = self.db.thread(tid)
        with self.changed:
            if tid in self.taking or row['owner'] != 'workbench':
                raise Problem('这个 Codex 会话目前只读。请先在工作区取得写入权。', 409)
        gen = self.acquire(tid)
        with self.changed:
            live = self.sessions[tid]
            turn = live['turn']
        user = [{'type': 'text', 'text': text, 'text_elements': []}]
        if turn:
            result = self.app.call(gen, 'turn/steer', {'threadId': tid, 'expectedTurnId': turn, 'input': user})
            return {'turn': result['turnId'], 'dispatch': 'steer'}
        opts = json.loads(row['options'])
        if live['options'] != opts:
            self.unload(tid, gen)
            gen = self.acquire(tid)
            with self.changed:
                live = self.sessions[tid]
        effective = live['effective']
        self.check_full(tid, effective)
        params = {'threadId': tid, 'input': user}
        if opts.get('mode') == 'plan':
            params['collaborationMode'] = {'mode': 'plan', 'settings': {'model': effective['model'],
                'reasoning_effort': opts.get('effort') or effective['effort'], 'developer_instructions': None}}
        result = self.app.call(gen, 'turn/start', params)
        turn = result['turn']['id']
        with self.changed:
            # A very short turn can complete before its start acknowledgement reaches us.
            if turn not in live['finished']:
                live['turn'] = turn
        return {'turn': turn, 'dispatch': 'start'}

    def interrupt(self, tid):
        with self.gates[tid]:
            with self.changed:
                live = self.sessions.get(tid)
                if not live or not live['ready'] or not self.app.online():
                    raise Problem('这个 Codex 会话目前只读。', 409)
                turn, gen = live['turn'], live['gen']
            if turn:
                self.app.call(gen, 'turn/interrupt', {'threadId': tid, 'turnId': turn})
            return {'interrupted': bool(turn), 'turn': turn}

    def respond(self, cid, args):
        tid = self.db.linked(cid, args.get('thread'))
        key = args.get('id')
        with self.changed:
            q = self.questions.get(key)
            if not q or q['thread'] != tid or q.get('sending'):
                raise Problem('这个 Codex 请求已经结束。', 409)
            if q['kind'] == 'question':
                answers = args.get('answers') or {}
                if args.get('decision') == 'deny':
                    result = {'answers': {}}
                else:
                    ids = [i['id'] for i in q['questions']]
                    if not all(isinstance(answers.get(i), str) and answers[i].strip() for i in ids):
                        raise Problem('请回答所有问题。')
                    result = {'answers': {i: {'answers': [answers[i]]} for i in ids}}
            else:
                if args.get('decision') not in q['decisions']:
                    raise Problem('请选择一个可用的操作。')
                result = {'decision': args['decision']}
            q['sending'] = True
        try:
            self.app.reply(q['gen'], q['requestId'], result=result)
        except Disconnected as exc:
            with self.changed:
                if not self.app.online():
                    self.questions.pop(key, None)
                elif not exc.uncertain:
                    q['sending'] = False
            raise
        return {'submitted': True}

    def exited(self, gen):
        with self.changed:
            for tid in [t for t, l in self.sessions.items() if l['gen'] == gen]:
                self.sessions.pop(tid)
            self.questions = {k: q for k, q in self.questions.items() if q['gen'] != gen}
            self.changed.notify_all()
        self.cx.ready.set()

    def message(self, gen, msg):
        m, p = msg.get('method'), msg.get('params') or {}
        tid = p.get('threadId')
        if 'id' in msg:
            self.on_request(gen, msg['id'], m, p)
            return
        if not tid:
            return
        rows = []
        usage = None
        completed = False
        with self.changed:
            live = self.sessions.get(tid)
            if not live or live['gen'] != gen:
                return
            if m == 'thread/closed':
                self.closed[tid] = gen
                live['ready'] = False
                self.changed.notify_all()
                return
            if m == 'serverRequest/resolved':
                self.questions.pop(self.request_key(gen, p['requestId']), None)
                self.cx.ready.set()
                return
            if m == 'turn/started':
                live['turn'] = p['turn']['id']
                rows.append(event('turn_started', live['turn']))
            elif m == 'turn/completed':
                t = p['turn']
                completed = t['id'] not in live['finished'] and t.get('status') in ('completed', 'failed')
                live['finished'].add(t['id'])
                if len(live['finished']) > 50:
                    live['finished'] = {t['id']}
                if t['id'] == live['turn']:
                    live['turn'] = ''
                live['items'] = {k: e for k, e in live['items'].items() if e['turn'] != t['id']}
                self.questions = {k: q for k, q in self.questions.items() if (q['thread'], q['turn']) != (tid, t['id'])}
                if e := turn_event(t):
                    rows.append(e)
            elif m in ('item/started', 'item/completed'):
                item, turn = p['item'], p['turnId']
                iid = item.get('id')
                if m == 'item/started':
                    e = item_event(item, turn)
                    if e and e['kind'] in ('commentary', 'final_answer', 'file_change', 'command', 'plan', 'web_search'):
                        live['items'][iid] = e
                else:
                    live['items'].pop(iid, None)
                    if e := item_event(item, turn):
                        rows.append(e)
            elif m in ('item/agentMessage/delta', 'item/reasoning/summaryTextDelta', 'item/plan/delta'):
                iid = p['itemId']
                kinds = {'item/agentMessage/delta': 'final_answer', 'item/reasoning/summaryTextDelta': 'reasoning_summary', 'item/plan/delta': 'plan'}
                e = live['items'].setdefault(iid, event(kinds[m], p['turnId'], iid))
                if m == 'item/reasoning/summaryTextDelta' and p['summaryIndex'] != e['data'].get('summaryIndex', 0):
                    e['data']['summaryIndex'] = p['summaryIndex']
                    e['text'] += '\n\n'
                e['text'] += p['delta']
                if e['kind'] not in ('commentary', 'final_answer'):
                    e['text'] = e['text'][:120000]
            elif m == 'item/commandExecution/outputDelta':
                if e := live['items'].get(p['itemId']):
                    d = e['data']
                    d['output'] = tidy(d.get('output', '') + p['delta'], 4000)
            elif m == 'turn/plan/updated':
                rows.append(plan_event(p))
            elif m == 'turn/diff/updated':
                rows.append(diff_event(p))
            elif m == 'thread/tokenUsage/updated':
                raw = p['tokenUsage']
                usage = {'modelContextWindow': raw.get('modelContextWindow'),
                         **{k: {n: v for n, v in (raw.get(k) or {}).items() if isinstance(v, int)} for k in ('last', 'total')}}
        if rows:
            self.db.record(tid, rows)
            self.cx.ready.set()
        if completed:
            self.cx.desk.on_task_finished()
        if usage is not None:
            self.db.update_thread(tid, usage=json.dumps(usage), tokens=usage['total'].get('totalTokens', 0))

    @staticmethod
    def request_key(gen, rid):
        return f'{gen}:' + json.dumps(rid, ensure_ascii=False, separators=(',', ':'))

    def on_request(self, gen, rid, method, params):
        tid = params.get('threadId')
        detail = request_details(method, params)
        with self.changed:
            live = self.sessions.get(tid)
            supported = detail and live and live['gen'] == gen
            if supported:
                key = self.request_key(gen, rid)
                turn = params['turnId']
                item = params['itemId']
                if method == FILE:
                    detail['files'] = (live['items'].get(item) or {}).get('data', {}).get('files', [])
                self.questions[key] = {**detail, 'id': key, 'gen': gen, 'requestId': rid, 'thread': tid, 'turn': turn}
        if not supported:
            self.app.reply(gen, rid, error={'code': -32601, 'message': 'This server request is not supported by CC Frontstage.'})
            return
        text = 'Codex 在等用户回答，请不要代答。' if method == QUESTION else 'Codex 在等用户审批，请不要代批。'
        label = '等待用户输入' if method == QUESTION else '等待用户审批'
        self.db.record(tid, [event('needs_attention', turn, f'{item}:{key}', text, title=label)])
        self.cx.ready.set()
        for cid in self.db.get("select chat from cx_links where thread=?", (tid,)):
            self.db.focus(cid["chat"])
        self.cx.desk.index_changed()
