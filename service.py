"""Run native CLI turns independently, with one writer per native session."""
from codex_collab import Collaboration

import json, os, queue, re, subprocess, threading, time, traceback
from pathlib import Path
from diagnostics import clean
from activity import ident
from collections import deque
from types import SimpleNamespace
from app_version import VERSION
from attachments import AttachmentError, MAX_TOTAL_BYTES, StagedAttachments, clipboard_attachments, decode_attachments
from cli_control import (
    CONTROL_ID, PERMISSION_NAME, approval_preview, init_payload, canonical_access,
    initialize, permission_reply, send_json,
)
from engine import (
    HIDDEN,
    EFFORTS,
    NATIVE_SLASH,
    WIN,
    Problem,
    ProcessTree,
    Transcript,
    cc_switch_exe,
    cli_args,
    cli_info,
    cli_stdin, cli_env,
    explain_error,
    kill_owned,
    parse_native_slash,
    RouteGuard,
    user_turn,
)
from native_models import model_catalogue, session_context
from metrics import CostLedger, historical_reply_costs, model_id, totals
from image_preview import ImageVault, project_image
from native_history import confirmed_turn, discover, restore_question_receipts, saved_cost_state, stamp
from native_console import ACTIVE_STATUS, Console, INPUT_STATUS, WAIT_STATUS, native_status, attach_target, registration
from terminal_journal import AgentJournals, TerminalJournal
from quota import Quota
from folders import local_folder, choose_folder
from skills_catalog import skill_profile, native_skill_entries
from store import Store, order_messages, uid
from references import compose_with_report
from output_files import OPEN_TYPES, OutputTracker, checked_file, reveal_file, snapshot as file_snapshot


# A streaming input connection belongs to the CLI for the life of its work.
# Retire a genuinely idle worker with EOF, not a process kill.
PRINT_IDLE_SECONDS = 3
TERMINAL_IDLE_SECONDS = 300
TERMINAL_IDLE_POOL = 4
TERMINAL_VIEW_GRACE = 30
TERMINAL_SHUTDOWN_SECONDS = 9


class Job:
    def __init__(self, chat, mid, access="manual", route=None, index_changed=None):
        self.id = uid()
        self.chat = chat
        self.mid = mid
        self.rev = 0
        self.state = "running"
        self.phase = "generating"
        self.index_changed = index_changed or (lambda: None)
        self.text = ""
        self.note = ""
        self.model = ""
        self.meta = {}
        self.proc = None
        self.tree = None
        self.access = access
        self.route = route
        self.pending = {}
        self.accepting = True
        self.input_lock = threading.Lock()
        self.input_ready = threading.Event()
        self.input_open = True
        self.replay = self.read_only = self.live_options = self.literal_one = False
        self.selection = {}
        self.next_options = {}
        self.option_requests = {}
        self.input_activity = time.monotonic()
        self.deliveries = {}  # Receipt metadata only: user frames go straight to CLI stdin.
        self.updates = {}
        self.background = {}
        self.control_tasks = {}
        self.background_note = ""
        self.stop_reason = None
        self.cond = threading.Condition()
        self.done = threading.Event()

    def snapshot(self, after=-1):
        with self.cond:
            if after == self.rev and self.state == "running":
                self.cond.wait_for(
                    lambda: self.rev != after or self.state != "running", 12
                )
            return dict(
                id=self.id,
                chat=self.chat,
                message=self.mid,
                rev=self.rev,
                state=self.state, phase=self.phase,
                text=self.text,
                note=self.note,
                model=self.model, meta=self.meta,
                access=self.access, background=list(self.background.values()), backgroundNote=self.background_note,
                messages=[row for rev, row in self.updates.values() if rev > after],
                approvals=[entry[0] for entry in self.pending.values()],
            )

    def index(self):
        with self.cond:
            return {"id": self.id, "chat": self.chat, "phase": self.phase, "backgroundCount": len(self.background),
                    "approvals": [entry[0] for entry in self.pending.values()]}

    def approval_changed(self):
        self.publish()
        self.index_changed()

    def publish(self, row=None, **changes):
        with self.cond:
            moved = "phase" in changes and changes["phase"] != self.phase
            for k, v in changes.items():
                setattr(self, k, v)
            self.rev += 1
            if row:
                old = self.updates.get(row["id"])
                self.updates[row["id"]] = (self.rev, {**(old[1] if old else {}), **row})
            self.cond.notify_all()
            if moved:
                self.index_changed()

    def write(self, frame):
        with self.input_lock:
            send_json(self.proc.stdin, frame)

    def close_input(self):
        with self.cond, self.input_lock:
            self.input_open = False
            if self.proc and self.proc.stdin:
                self.proc.stdin.close()

    def submit(self, store, text, files, staged, slash, skill, images=(), compose=None, report=None, journal=None):
        with self.cond:
            if not self.input_open or not self.accepting or self.stop_reason:
                return False
            # Reference receipts and the explicit indented Skill action belong
            # to the normal (not verbatim supplement) composer.
            prompt, quotes, additions = compose() if self.phase == "finishing" and compose else (text, (), ())
            row = store.stream_row(self.chat, "user", text, state="queued", files=files, quotes=quotes,
                                   meta={**({"images": images} if images else {}),
                                         **({"sendAdditions": additions} if additions else {}),
                                         **({"codexReport": report["body"]} if report else {})})
            mid = row["id"]
            self.deliveries[mid] = (staged, slash, skill)
            try:
                with self.input_lock:
                    self.proc.stdin.write(cli_stdin(prompt, True, staged.blocks, user_id=mid))
                    self.proc.stdin.flush()
            except (OSError, ValueError):
                if report: journal.settle(report,"unknown")
                self.deliveries.pop(mid, None)
                store.stream_input_state(mid, "error", "未能写入 Claude Code。")
                self.publish(row={**row, "state": "error", "note": "未能写入 Claude Code。"})
                raise Problem("未能写入 Claude Code。", 409) from None
            self.input_activity = time.monotonic()
            self.publish(row=row)
            return True

    def change_option(self, key, value, native_mode):
        def next_worker():
            with self.cond:
                self.next_options[key] = value
            return "next"

        if not self.live_options or self.read_only or not self.input_ready.wait(8):
            return next_worker()
        request = {
            "model": lambda: {"subtype": "set_model", "model": None if value == "default" else value},
            "effort": lambda: {"subtype": "apply_flag_settings", "settings": {"effortLevel": None if value == "auto" else value}},
            "access": lambda: {"subtype": "set_permission_mode", "mode": native_mode},
        }[key]()
        rid = uid()
        with self.cond:
            if not self.input_open or not self.accepting or self.stop_reason:
                return next_worker()
            if self.selection.get(key) == value:
                self.next_options.pop(key, None)
                return "live"
            receipt = self.option_requests[rid] = {"key": key, "value": value, "accepted": None}
            self.input_activity = time.monotonic()
            try:
                self.write({"type": "control_request", "request_id": rid, "request": request})
                self.cond.wait_for(lambda: receipt["accepted"] is not None or not self.accepting, 4)
            except (OSError, ValueError):
                return next_worker()
            finally:
                self.option_requests.pop(rid, None)
            if receipt["accepted"]:
                self.next_options.pop(key, None)
                return "live"
            return next_worker()

    def option_result(self, reply):
        with self.cond:
            key = reply.get("request_id") if isinstance(reply, dict) else None
            receipt = self.option_requests.get(key) if isinstance(key, str) else None
            if receipt:
                receipt["accepted"] = reply.get("subtype") == "success"
                if receipt["accepted"]:
                    self.selection[receipt["key"]] = receipt["value"]
                    if receipt["key"] == "access":
                        self.access = receipt["value"]
                self.cond.notify_all()

    def task_event(self, event):
        kind = event.get("subtype")
        with self.cond:
            old = self.background.copy()
            if kind == "background_tasks_changed" and isinstance(event.get("tasks"), list):
                tasks = event["tasks"]
                self.background = {}
            elif kind == "task_notification":
                task = event.get("task_id")
                if isinstance(task, str):
                    self.background.pop(task, None)
                tasks = ()
            elif kind in ("task_started", "task_progress") or kind == "task_updated" and isinstance(event.get("task_id"), str) and event["task_id"] in old:
                tasks = (event,)
            else:
                tasks = ()
            for item in tasks:
                task = item.get("task_id") if isinstance(item, dict) else None
                if isinstance(task, str) and CONTROL_ID.fullmatch(task):
                    self.background[task] = {"id": task,
                        "label": clean(item.get("description"), 130) or old.get(task, {}).get("label") or "后台任务"}
            if self.background != old:
                self.publish()
                self.index_changed()

    def stop_task(self, task):
        with self.cond:
            if not isinstance(task, str) or task not in self.background or not self.input_open:
                raise Problem("后台任务已结束。", 409)
            rid = uid()
            self.control_tasks[rid] = task
            self.background_note = ""
            try:
                self.write({"type": "control_request", "request_id": rid,
                            "request": {"subtype": "stop_task", "task_id": task}})
            except (OSError, ValueError):
                self.control_tasks.pop(rid, None)
                raise Problem("后台任务已结束。", 409) from None

    def task_control_result(self, reply):
        with self.cond:
            key = reply.get("request_id") if isinstance(reply, dict) else None
            if not isinstance(key, str) or not self.control_tasks.pop(key, None):
                return
            if reply.get("subtype") != "success":
                self.background_note = clean(reply.get("error"), 200) or "CLI 未能停止此后台任务。"
                self.publish()

    def retire(self):
        with self.cond:
            self.accepting = False
            self.cond.notify_all()
            if self.pending:
                self.pending.clear()
                self.approval_changed()

    def control(self, event):
        request_id = event.get("request_id")
        if not isinstance(request_id, str) or not CONTROL_ID.fullmatch(request_id):
            return
        if event.get("type") == "control_cancel_request":
            with self.cond:
                for key, (_, rid, _) in tuple(self.pending.items()):
                    if rid == request_id:
                        self.pending.pop(key)
                        self.approval_changed()
                        break
            return
        req = event.get("request")
        if not isinstance(req, dict) or req.get("subtype") != "can_use_tool":
            self.write({"type": "control_response", "response": {
                "request_id": request_id, "subtype": "error", "error": "Unsupported control request",
            }})
            return
        tool, args = req.get("tool_name"), req.get("input")
        preview = approval_preview(tool, args)
        with self.cond:
            if any(item[1] == request_id for item in self.pending.values()):
                return
            if preview is not None and self.accepting and not self.stop_reason:
                key = uid()
                self.pending[key] = ({"id": key, "tool": tool, "input": preview,
                                      "at": time.time_ns() // 1_000_000}, request_id, args)
                self.approval_changed()
                return
        self.write(permission_reply(request_id, reason="工作台无法安全展示或授权此请求，已拒绝。", interrupt=True))

    def decide(self, key, decision, *, answers=None):
        if not isinstance(decision, str) or decision not in ("allow", "deny"):
            raise Problem("请选择仅允许此次或拒绝。")
        with self.cond:
            if not self.accepting or self.stop_reason or key not in self.pending:
                raise Problem("此授权请求已结束。", 409)
            item, rid, args = self.pending[key]
            if item["tool"] == "AskUserQuestion" and decision == "allow":
                questions = args.get("questions")
                names = [q.get("question") for q in questions if isinstance(q, dict)] if isinstance(questions, list) else []
                if not names or not isinstance(answers, dict) or not all(isinstance(n, str) and isinstance(answers.get(n), str) and answers[n].strip() for n in names):
                    raise Problem("请先回答每个问题。")
                args = {**args, "answers": {name: answers[name] for name in names}}
            elif answers is not None:
                raise Problem("此请求不接受附加答复。")
            self.pending.pop(key)
            self.approval_changed()
            try:
                self.write(permission_reply(rid, args if decision == "allow" else None))
            except (OSError, ValueError):
                raise Problem("此授权请求已结束。", 409) from None

    def stop(self, reason):
        with self.cond:
            if self.state != "running":
                return
            self.stop_reason = self.stop_reason or reason
            self.retire()
            tree = self.tree
        if tree:
            tree.terminate()


class Desk:
    def __init__(self, root, *, workspace=None):
        self.guard = RouteGuard()
        self.root = root
        self.images = ImageVault(root)
        self.workspace = workspace or root / "workspace"
        self.workspace.mkdir(parents=True, exist_ok=True)
        self.store = Store(root / "history.sqlite3")
        self.lock = threading.RLock()
        self.jobs = {}
        self.active = {}  # chat -> running Job
        self.terminals = {}  # chat -> most recent owned lease
        self.index_cond = threading.Condition()
        self.index_rev = 0
        self.scanned_known = False
        self.quota = Quota(root)
        self.closing = False
        self.efforts, self.features, self.permissions = [], set(), {}
        self.codex = Collaboration(self)
        self.folder_lock = threading.Lock()
        self.clipboard_lock = threading.Lock()
        self.cmd, self.version = cli_info(self.workspace, self.efforts, self.features, self.permissions)

    def on_task_finished(self):
        """The desktop binds this hook; a headless instance has no OS alerts."""

    def index_changed(self):
        # This condition is separate: a Job may signal while holding its lock.
        with self.index_cond:
            self.index_rev += 1
            self.index_cond.notify_all()

    def run_index(self, after=-1):
        with self.index_cond:
            self.index_cond.wait_for(lambda: self.closing or after != self.index_rev, 12)
            rev = self.index_rev
        with self.lock:
            # Stopping the last job wakes long polls during database teardown.
            if self.closing:
                return {"rev": rev, "codexPending": {}, "codexFocus": {}, "runs": [], "terminalChats": []}
            return {"rev": rev, "codexPending":self.codex.pending_counts(), "codexFocus":{r["chat"]:r["focus"] for r in self.codex.db.get("select chat,focus from cx_chats where enabled and focus>0")}, "runs": [j.index() for j in self.active.values()],
                    "terminalActiveChats": [t.chat for t in self.terminals.values() if not t.released and t.active()],
                    "terminalRunningChats": [t.chat for t in self.terminals.values() if not t.released and not t.view['sessionChanged'] and t.view['status'] in ACTIVE_STATUS],
                    "terminalChats": [t.chat for t in self.terminals.values() if not t.released]}

    def has_activity(self):
        with self.lock:
            return bool(self.active or any(not t.released and t.active() for t in self.terminals.values()) or self.codex.work.busy())

    def writer(self, cid, native):
        # Call under the desk lock, including the check/reservation at launch.
        for j in self.active.values():
            if j.chat == cid or native and j.native == native:
                return j
        for t in self.terminals.values():
            if not t.released and (t.chat == cid or native and t.native == native):
                return t
        return None

    def health(self, refresh=False):
        if refresh:
            efforts, features, permissions = [], set(), {}
            cmd, version = cli_info(self.workspace, efforts, features, permissions)
            with self.lock:
                self.cmd, self.version, self.efforts, self.features, self.permissions = cmd, version, efforts, features, permissions
        route = self.guard.check()
        index = self.run_index()
        first = next(iter(index["runs"]), {})
        return {
            **route,
            "ready": bool(self.cmd) and route["ready"],
            "cli": bool(self.cmd),
            "ccSwitch": bool(cc_switch_exe()),
            "version": self.version,
            "appVersion": VERSION,
            "profileFallback": getattr(self, "profile_fallback", False),
            "efforts": list(self.efforts),
            "fork": "fork" in self.features,
            "permissionModes": list(self.permissions),
            "nativePermissionModes": dict(self.permissions),
            "fileClipboard": WIN,
            "skillsAvailable": "skills" in self.features,
            "activeRuns": [{k: j[k] for k in ("id", "chat", "phase")} for j in index["runs"]],
            "terminalChats": index["terminalChats"],
            # Legacy clients display one run. Current UI uses the run index.
            "activeRun": first.get("id"),
            "slashCommands": [
                {"name": n, **config, "available": "slash" in self.features}
                for n, config in NATIVE_SLASH.items()
            ],
            "terminalChat": next(iter(index["terminalChats"]), None),
            "busy": first.get("chat"),
        }

    def paste_files(self, data):
        remaining = data.get("remaining")
        if set(data) - {"count", "remaining"} or type(remaining) is not int or not 0 <= remaining <= MAX_TOTAL_BYTES:
            raise Problem("附件请求无效。")
        if not self.clipboard_lock.acquire(False):
            raise Problem("正在读取剪贴板。", 409)
        try:
            return {"files": clipboard_attachments(remaining)}
        except AttachmentError as exc:
            raise Problem(str(exc)) from None
        finally:
            self.clipboard_lock.release()

    def checked_access(self, value, *, confirm=False):
        if not isinstance(value, str) or not PERMISSION_NAME.fullmatch(value):
            raise Problem("权限选项无效。")
        access = canonical_access(value)
        if access == "bypassPermissions" and not self.store.preference("fullAccessConfirmed"):
            if not confirm:
                raise Problem("首次启用完全访问须确认。", 409)
            self.store.set_prefs({"fullAccessConfirmed": "1"})
        return access

    def prefs(self, data):
        if not data or set(data) - {"defaultEffort", "lastProject", "fullAccessConfirmed", "detailsWidth", "defaultAccess", "conversationMode"}:
            raise Problem("设置字段无效。")
        if "conversationMode" in data and data["conversationMode"] not in ("terminal", "print"):
            raise Problem("对话方式无效。")
        if "defaultEffort" in data and (
            not isinstance(data["defaultEffort"], str)
            or data["defaultEffort"] not in ("auto", *EFFORTS)
        ):
            raise Problem("当前 CLI 不支持此默认思考深度。")
        if "detailsWidth" in data and (type(data["detailsWidth"]) is not int or not 0 <= data["detailsWidth"] <= 1100):
            raise Problem("详情面板宽度无效。")
        if "fullAccessConfirmed" in data:
            if data["fullAccessConfirmed"] is not True:
                raise Problem("无效的完全访问确认。")
            data = {**data, "fullAccessConfirmed": "1"}
        if "defaultAccess" in data:
            data["defaultAccess"] = self.checked_access(data["defaultAccess"], confirm="fullAccessConfirmed" in data)
        return self.store.set_prefs(data)

    def add_project(self, path):
        project = self.store.add_project(local_folder(path))
        return {"project": project, "scan": self.refresh_project(project["id"])}

    def refresh_project(self, pid):
        project = self.store.project(pid, listed=True)
        folder = local_folder(project["path"], bound=True)
        with self.lock:
            skip = {j.native for j in self.active.values()}
            skip.update(t.native for t in self.terminals.values() if not t.released)

        def merge(project, sid, mark, title, rows):
            with self.lock:
                # Reading a large transcript must not block polling/stopping a live CLI.
                if self.closing or self.writer(None, sid):
                    return None
                return self.store.merge_native(project, sid, mark, title, rows)

        return discover(self.store, pid, folder, skip=skip, merge=merge)

    def refresh_known_projects(self):
        """Once per launch, after the first view is ready. Offline folders do not block the UI."""
        counts = {"added": 0, "updated": 0, "skipped": 0}
        with self.lock:
            if self.scanned_known:
                return counts
            self.scanned_known = True
            projects = self.store.projects()
        for project in projects:
            if self.closing:
                break
            try:
                result = self.refresh_project(project["id"])
                for key in counts:
                    counts[key] += result[key]
            except (OSError, Problem):
                counts["skipped"] += 1
        return counts

    def terminal_state(self, cid):
        with self.lock:
            chat, _ = self.context(cid)
            owner = self.writer(cid, chat["native"])
            if isinstance(owner, Job):
                return {"kind": "print", "status": "waiting" if owner.index()["approvals"] else owner.phase}
            if owner:
                return {"kind": "owned", "status": owner.view["status"], "sessionChanged": owner.view["sessionChanged"],
                        **({"lease": owner.id, **owner.dims} if owner.chat == cid else {})}
            ext = native_status(chat["native"])
            if ext:
                return {k: ext[k] for k in ("kind", "status")}
            return {"kind": "idle" if chat["native"] else "empty", "status": "idle"}

    def start_terminal(self, cid, data):
        with self.lock:
            if self.closing:
                raise Problem("工作台正在退出。", 409)
            chat, folder = self.context(cid)
            if self.writer(cid, chat["native"]):
                raise Problem("请先等待或停止当前回合。", 409)
            if not WIN or not self.cmd:
                raise Problem("需要 Windows 和 Claude Code。", 412)
            if chat["fork_native"] and not chat["native"]:
                raise Problem("请先用「直接调用」发送一条消息以建立原生分叉。", 409)
            ext = native_status(chat["native"])
            if ext and ext["kind"] != "background":
                raise Problem("同一会话正在外部终端使用。", 409)
            mode = "attach" if ext else "resume" if chat["native"] else "new"
            native = chat["native"] or uid()
            route = self.guard.check()["routeId"]
            model = data.get("model", chat["model"])
            effort = data.get("effort", chat["effort"])
            if not model_id(model) or not isinstance(effort, str) or effort not in ("auto", *EFFORTS):
                raise Problem("无效的 CLI 启动选项。")
            access = self.checked_access(data.get("access", chat["access"] or "manual"))
            args = ["attach", attach_target(self.cmd, native, folder)] if ext else [
                "--resume" if chat["native"] else "--session-id", native,
                "--permission-mode", self.permissions.get(access, "default" if access == "manual" else access),
                *([] if model == "default" else ["--model", model]), *([] if effort == "auto" else ["--effort", effort]),
            ]
            if not ext: args += self.codex.config(cid)
            journal = TerminalJournal(folder, native, route, capture_images=lambda blocks: self.images.blocks(cid, blocks),
                                      track_outputs=access != "plan")
            term = Console(cid, route, [*self.cmd, *args], folder, mode, data)
            term.native, term.journal = native, journal
            term.selection = (model, effort, access)
            term.next_route = route
            term.writer_pid = ext["pid"] if ext else term.pid
            self.terminals[cid] = term
            self.index_changed()
            term.monitor = threading.Thread(target=self._watch_terminal, args=(term,), daemon=True)
            term.monitor.start()
            threading.Thread(target=term.pump, args=(self._terminal_done,), daemon=True).start()
            return {"lease": term.id, "mode": mode}

    def _terminal_tick(self, t, closing=False):
        reg = registration(t.writer_pid)
        switched = bool(reg and reg["native"] != t.native)
        status = reg["status"] if reg else "starting"
        if status in INPUT_STATUS:
            t.startup_picker = False
        if (t.picker or (t.startup_picker and status == 'starting')) and not switched and status not in WAIT_STATUS:
            status = "waiting"
        if status == "idle" and (reg["statusAt"] == t.submitted_status
                    and time.monotonic() - t.submitted_at < .75):
            status = "busy"
        # Drain the original file even on /clear; don't mislabel the new session
        # (or /resume selection) as a turn in this chat.
        turns = t.journal.poll(status, closing=closing or switched, interrupted=t.interrupted)
        changes = self.store.save_terminal(t.chat, t.native, t.route, turns) if turns else ()
        if changes: self.codex.decorate(t.chat,changes)
        t.update_view(changes, status=status, sessionChanged=switched, pendingOptions=t.restart,
                      manualDraft=t.manual_edit and status == 'idle',
                      inputReady=not switched and not t.retiring and t.bracketed and status in INPUT_STATUS,
                      background=t.journal.background_count, done=closing)
        active = not closing and t.active()
        if active != getattr(t, 'reported_active', False):
            t.reported_active = active
            self.index_changed()
        if changes:
            for _ in range(t.journal.completed):
                self.on_task_finished()

    def _watch_terminal(self, t):
        while not t.monitor_end.wait(.2):
            self._terminal_tick(t)
            if t.view['status'] != 'idle':
                continue
            now = time.monotonic()
            if t.restart:
                if now >= t.restart_after:
                    t.try_idle_exit(now, restart=True)
                    t.restart_after = max(t.restart_after, time.monotonic() + .5)
                continue
            if now - t.last_view < TERMINAL_VIEW_GRACE or now - t.last_use < TERMINAL_VIEW_GRACE:
                continue
            with self.lock:
                hidden_idle = sorted((term.last_use, term.id) for term in self.terminals.values()
                    if not term.finished and not term.retiring and term.mode != 'attach' and not term.manual_edit and
                    term.view['status'] == 'idle' and term.view['inputReady'] and not term.view['background'] and
                    now - max(term.last_view, term.last_use) >= TERMINAL_VIEW_GRACE)
            overflow = (t.last_use, t.id) in hidden_idle[:max(0, len(hidden_idle) - TERMINAL_IDLE_POOL)]
            t.try_idle_exit(now, TERMINAL_VIEW_GRACE if overflow else TERMINAL_IDLE_SECONDS, TERMINAL_VIEW_GRACE)

    def _terminal_done(self, t):
        with t.finish_lock:
            if t.released:
                return
            t.monitor_end.set()
            t.monitor.join()
            self._terminal_tick(t, closing=True)
            with t.lock:
                for item in t.staged:
                    item.close()
                t.staged.clear()
            with self.lock:
                t.released = True
                try:
                    if t.relaunch and t.restart and not self.closing and not self.store.chat(t.chat)['archived']:
                        self.start_terminal(t.chat, t.dims)
                except Problem as exc:
                    t.update_view(restartError=str(exc))
                finally:
                    t.closed.set()
                    self.index_changed()

    def close_terminal(self, t, *, force=False):
        t.restart = False
        if not t.stop(graceful=True, force=force or t.mode == 'attach'):
            raise Problem("原生终端尚未正常退出，请在终端里处理后重试。", 409)
        if not t.closed.wait(4):
            raise Problem("原生终端已退出，正在同步会话，请稍后重试。", 409)

    @staticmethod
    def terminal_selection(chat):
        return chat['model'], chat['effort'], chat['access'] or 'manual'

    def terminal_restart(self, t, chat, *, check_route=False):
        if t.mode == 'attach' or t.view['sessionChanged']:
            return False
        if check_route:
            t.next_route = self.guard.check()['routeId']
        pending = t.selection != self.terminal_selection(chat) or t.next_route != t.route
        with t.lock:
            if not pending and not t.retiring:
                t.restart = False
            elif pending and not t.restart:
                t.restart = True
                t.restart_after = time.monotonic() + .3  # Coalesce adjacent toolbar changes.
        return t.restart or t.retiring

    def _stage_terminal(self, t, data):
        try:
            materials = decode_attachments(data.get("files", []))
            local = StagedAttachments(self.root, materials, paths_only=True)
        except AttachmentError as exc:
            raise Problem(str(exc)) from None
        paths = [b["text"] for b in local.blocks]
        images = {path: image for path, f in zip(paths, materials) if (image := self.images.save(t.chat, f.name, f.data))}
        return local, paths, images

    def terminal_material(self, t, data):
        with t.lock:
            local, paths, images = self._stage_terminal(t, data)
            t.staged.append(local)
            t.journal.uploads.update(images)
            return {"paths": paths}

    def terminal_send(self, t, data, report=None, idle_only=False):
        if report is None and self.codex.db.enabled(t.chat):
            self.codex.holds[t.chat]=time.monotonic()+1
            with self.codex.lock(t.chat):
                if t.view.get('status') == 'idle' and str(data.get('text', '')).strip() and not str(data['text']).lstrip().startswith('/'):
                    report=self.codex.db.prepare(t.chat,cause='user')
                data={**data,'text':data['text']+'\n\n'+report['body']} if report else data
                return self._terminal_send(t,data,report,idle_only)
        return self._terminal_send(t,data,report,idle_only)

    def _terminal_send(self, t, data, report, idle_only):
        text = data.get("text", "")
        if not isinstance(text, str):
            raise Problem("输入须为文本。")
        local = None
        with t.lock:
            try:
                if data.get("files"):
                    local, paths, images = self._stage_terminal(t, data)
                    t.journal.uploads.update(images)
                    text += ("\n" if text else "") + "\n".join(paths)
                if idle_only: t.submit(text,idle_only=True)
                else: t.submit(text)
                if report: self.codex.db.settle(report,"delivered")
            except Exception as exc:
                if report: self.codex.db.settle(report,'failed' if isinstance(exc,Problem) else 'unknown')
                if local:
                    local.close()
                    for path in paths:
                        t.journal.uploads.pop(path, None)
                raise
            if local:
                t.staged.append(local)
        return {"text": text}

    def preview_path(self, cid, *, digest=None, source=None, mid=None, output=None):
        if digest:
            self.store.chat(cid)
            return self.images.blob(cid, digest)
        _, folder = self.context(cid)
        if output:
            source = self.store.output(cid, mid, output)
        return project_image(folder, source)

    def terminal_lease(self, cid, lease):
        with self.lock:
            t = self.terminals.get(cid)
            if not t or t.id != lease:
                raise Problem("此终端连接已结束。", 404)
            return t

    def pick_project(self, pid=None):
        if not self.folder_lock.acquire(False):
            raise Problem("已有一个文件夹选择窗口。", 409)
        try:
            project = self.store.project(pid)
            path = choose_folder(project["path"] if project else None)
            return self.add_project(path) if path else {"project": None}
        finally:
            self.folder_lock.release()

    def show_project(self, pid):
        project = self.store.project(pid)
        if not project or not WIN:
            raise Problem("仅支持在 Windows 中打开已绑定的项目文件夹。", 409)
        folder = local_folder(project["path"], bound=True)
        try:
            os.startfile(str(folder), "explore")
        except OSError:
            raise Problem("Windows 未能打开项目文件夹。", 409)

    def open_output(self, cid, mid, oid, action, confirm=False):
        if not WIN:
            raise Problem("此操作需要 Windows。", 409)
        relative = self.store.output(cid, mid, oid)
        _, folder = self.context(cid)
        checked = checked_file(folder, relative)
        if not checked:
            raise Problem("文件已移动、删除或不再位于当前项目的安全路径中。", 404)
        path, _ = checked
        suffix = path.suffix.lower() or "(none)"
        if action == "open" and suffix not in OPEN_TYPES and not self.store.preference("openType:" + suffix):
            if not confirm:
                raise Problem("确认后可用 Windows 默认程序打开此类型文件。", 409)
            self.store.set_prefs({"openType:" + suffix: "1"})
        try:
            if action == "open":
                os.startfile(str(path), "open")
            else:
                reveal_file(path)
        except OSError:
            raise Problem("Windows 未能完成操作，可能未安装此文件类型的默认应用。", 409) from None

    def fork(self, cid, data):
        if set(data) - {"message"} or ("message" in data and not (
            isinstance(data["message"], str) and re.fullmatch(r"[0-9a-f-]{36}", data["message"])
        )):
            raise Problem("无效的分叉位置。")
        with self.lock:
            if self.uses_terminal():
                raise Problem("分叉和编辑重发需先在「连接与设置」选择「直接调用」。", 409)
            if "fork" not in self.features:
                raise Problem("当前 Claude Code 不支持原生分叉。请更新 CLI。", 412)
            return self.store.fork(cid, data.get("message"))

    def update_chat(self, cid, data):
        if "project" in data:
            raise Problem("已有对话不能迁移到其他项目。", 409)
        stop_active = data.pop("stopActive", False)
        if type(stop_active) is not bool or (stop_active and data.get("archived") is not True):
            raise Problem("无效的归档确认。")
        if data.get("archived") is not True:
            self.store.update_chat(cid, data)
            return
        with self.codex.lock(cid):
            with self.lock:
                self.store.chat(cid)
                job = self.active.get(cid)
                term = self.terminals.get(cid)
                if term and term.released:
                    term = None
                if not stop_active and (job or term and term.active()):
                    raise Problem("这段会话仍有任务或终端输入，请确认停止并归档。", 409)
                if job:
                    job.stop("archive")
                if term:
                    term.restart = False
            if term:
                self.close_terminal(term, force=stop_active)
            with self.lock:
                self.store.update_chat(cid, data)
            if job:
                job.done.wait(7)

    def context(self, cid):
        chat = self.store.chat(cid)
        project = self.store.project(chat["project"])
        return chat, (
            local_folder(project["path"], bound=True) if project else self.workspace
        )

    def uses_terminal(self):
        return self.store.preference('conversationMode') != 'print'

    def conversation_turn(self, cid, data, *, report=None):
        with self.codex.lock(cid):
            return self._conversation_turn(cid, data, report=report)

    def _conversation_turn(self, cid, data, *, report):
        text = data.get('text', '')
        started = False
        with self.lock:
            if self.closing:
                raise Problem("工作台正在退出。", 409)
            chat = self.store.chat(cid)
            owner = self.writer(cid, chat['native'])
            use_print = isinstance(owner, Job) or (not owner and not self.uses_terminal())
            if not use_print:
                if owner and owner.chat != cid:
                    raise Problem('此原生会话正在使用。', 409)
                if not isinstance(text, str) or not (text.strip() or data.get('files')):
                    raise Problem('请先输入消息或添加材料。')
                if not owner:
                    self.start_terminal(cid, {k: data[k] for k in ('model', 'effort', 'access') if k in data})
                    owner = self.terminals[cid]
                    started = True
                    if owner.mode != 'attach':
                        for key in ('model', 'effort'):
                            if key in data:
                                self.store.save_model_option(cid, key, data[key])
                else:
                    if self.terminal_restart(owner, chat, check_route=True) or owner.retiring:
                        if report:
                            raise Problem("原生终端正在等待更新连接。", 409)
                        with owner.lock:
                            # Sending can race with retirement of a hidden idle
                            # connection. Keep the relay alive for the draft.
                            if owner.retiring:
                                owner.restart = owner.relaunch = True
                        return {'terminal': owner.id, 'awaitingRestart': True}
                with owner.lock:
                    owner.last_use = time.monotonic()
        if use_print:
            return {'run': self._submit(cid, data, report) if report else self.submit(cid, data)}
        try:
            owner.wait_for_input()
        except Problem:
            if started and not report and owner.view['status'] in WAIT_STATUS:
                return {'terminal': owner.id, 'awaitingInput': True}
            raise
        sent = self.terminal_send(owner, data, report=report, idle_only=bool(report))
        if chat['archived']:
            self.store.update_chat(cid, {'archived':False})
        return {'terminal': owner.id, **sent}

    def detail(self, cid):
        with self.lock:
            r = self.store.detail(cid)
            route = self.guard.check()["routeId"]
            r["routeChanged"] = bool(r["nativeReady"] and (not r["lastRoute"] or r["lastRoute"] != route))
            if r["nativeReady"]:
                folder = r["workspace"]["path"] if r["workspace"] else str(self.workspace)
                quoted = "'" + folder.replace("'", "''") + "'"
                r["resumeCommand"] = f"Set-Location -LiteralPath {quoted} -ErrorAction Stop; claude --resume {r['nativeId']}"

            j = self.active.get(cid)
            terminal = self.terminals.get(cid)
            r["terminalLease"] = terminal.id if terminal and not terminal.released else None
            r["active"] = j.id if j else None
            r["activeAccess"] = j.access if j else None
            r["activePhase"] = j.phase if j else None
            if j:
                snap = j.snapshot()
                updates = {m["id"]: m for m in snap["messages"]}
                for row in r["messages"]:
                    row.update(updates.get(row["id"], {}))
                r["messages"] = order_messages(r["messages"])
            self.codex.decorate(cid,r['messages'])
            historical_reply_costs(r["messages"])
        if r["nativeReady"]:
            restore_question_receipts(r["messages"], Path(folder), r["nativeId"])
        return r

    def model_names(self, folder):
        return model_catalogue(self.cmd, folder)

    def models(self, data):
        if "project" not in data:
            raise Problem("模型目录请求无效。")
        project = self.store.project(data["project"])
        folder = local_folder(project["path"], bound=True) if project else self.workspace
        return {"models": self.model_names(folder)}

    def context_usage(self, cid, data):
        if set(data) - {"expectedRoute", "model", "confirmLegacyRoute"}:
            raise Problem("上下文请求无效。")
        chat, folder = self.context(cid)
        selection = data.get("model", chat["model"])
        if not model_id(selection):
            raise Problem("模型编号无效。")
        if not chat["native"]:
            raise Problem("此会话还没有原生记录。", 409)
        # This control query uses --no-session-persistence and submits no user turn.
        return session_context(self.cmd, folder, chat["native"], selection)

    def _discover_skills(self, folder, project):
        if "skills" not in self.features or not self.cmd:
            raise Problem("当前 Claude Code 不支持 Skills 列表，请更新 CLI。", 412)
        profile = skill_profile(folder, project)
        args = cli_args(self.cmd, uid(), False, "default", native_access=self.permissions.get("manual", "manual")) + [
            "--no-session-persistence", "--setting-sources", profile.sources,
            "--strict-mcp-config", "--mcp-config", '{"mcpServers":{}}', "--settings", json.dumps(profile.settings),
            *([] if profile.local else ["--safe-mode"])]
        try:
            proc = subprocess.run(args, cwd=folder, env=cli_env(),
                                  input=(json.dumps(initialize()) + "\n").encode("utf-8"),
                                  stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                                  creationflags=HIDDEN, timeout=14)
            if proc.returncode != 0:
                raise ValueError()
            for row in proc.stdout.splitlines():
                try:
                    event = json.loads(row)
                except (ValueError, UnicodeError):
                    continue
                result = init_payload(event) if isinstance(event, dict) else None
                if result is not None and isinstance(result.get("commands"), list):
                    return profile, native_skill_entries(result, profile)
        except (OSError, ValueError, TypeError, subprocess.SubprocessError):
            pass
        raise Problem("未能读取 Claude Code 的原生 Skills 列表，请重新检测 CLI。", 502)

    def skills_catalog(self, data):
        if "project" not in data or (data["project"] is not None and not isinstance(data["project"], str)):
            raise Problem("无效的 Skills 目录请求。")
        project = self.store.project(data["project"])
        folder = local_folder(project["path"], bound=True) if project else self.workspace
        profile, rows = self._discover_skills(folder, bool(project))
        return {"skills": list(rows.values()), "note": profile.note}

    def live_option(self, cid, data):
        key, value = data.get("key"), data.get("value")
        if key == "model" and not model_id(value) or key == "effort" and value not in ("auto", *EFFORTS):
            raise Problem("CLI 设置无效。")
        native_mode, saved = None, {}
        if key == "access":
            value = self.checked_access(value)
            native_mode = self.permissions.get(value, "default" if value == "manual" else value)
        elif key not in ("model", "effort"):
            raise Problem("未知设置。")
        with self.lock:
            chat = self.store.chat(cid)
            owner = self.writer(cid, chat["native"])
            if key == "access":
                migrate = data.get("migrate") is True
                saved["access"] = self.store.save_access(cid, value, migrate=migrate)
                if migrate:
                    return saved
            else:
                self.store.save_model_option(cid, key, value)
            if not owner or owner.chat != cid:
                return {"applied": "next", **saved}
            if isinstance(owner, Console):
                if owner.mode == 'attach' or owner.view['sessionChanged']:
                    return {"applied": "reconnect", **saved}
                pending = self.terminal_restart(owner, self.store.chat(cid))
                return {"applied": "pending" if pending else "current", **saved}
        return {"applied": owner.change_option(key, value, native_mode), **saved}

    def submit(self, cid, data):
        if not self.codex.db.enabled(cid): return self._submit(cid,data)
        self.codex.holds[cid]=time.monotonic()+1
        with self.codex.lock(cid):
            text=data.get('text'); report=None
            if isinstance(text,str) and text.strip() and not text.lstrip().startswith('/'):
                report=self.codex.db.prepare(cid,cause='user')
            try: return self._submit(cid,{**data,'text':text+'\n\n'+report['body']} if report else data,report)
            except Exception:
                self.codex.db.settle(report,'failed'); raise

    def _submit(self, cid, data, report=None):
        text, files, prompt, model = user_turn(data)
        names = [item.name for item in files]
        if "access" in data and not isinstance(data["access"], str):
            raise Problem("工具权限选项无效。")
        skill = data.get("skill")
        invocation = parse_native_slash(text, skill)
        slash = invocation[0] if invocation and invocation[0] in NATIVE_SLASH and skill is None else None
        if invocation:
            prompt = invocation[1]
        while True:
            with self.lock:
                if self.closing:
                    raise Problem("工作台正在退出。", 409)
                chat, folder = self.context(cid)
                owner = self.writer(cid, chat["native"])
                if not owner:
                    if native_status(chat["native"]):
                        raise Problem("此原生会话正在使用。", 409)
                    access = self.checked_access(data.get("access", chat["access"] or "manual"),
                                                 confirm=data.get("confirmFullAccess") is True)
                    return self._start_print(cid, data, chat, folder, text, prompt, names, files, model, access, skill, slash, invocation, report)
                if not isinstance(owner, Job) or owner.chat != cid:
                    raise Problem("此原生会话正在使用。", 409)
            if not owner.input_ready.wait(12):
                raise Problem("Claude Code 尚未打开输入。", 409)
            with owner.cond:
                startup_only = (not data.get("supplement") and
                                (slash == "context" or (not invocation and prompt.lstrip().startswith("/"))))
                if (startup_only or owner.next_options) and owner.phase == "finishing" and not owner.background and not owner.deliveries:
                    # Some controls (notably bypassPermissions from a manual
                    # process) require a launch option. Reuse the native session
                    # with the new options once the previous writer is idle.
                    owner.close_input()
            if owner.replay and not owner.read_only:
                try:
                    staged = StagedAttachments(self.root, files)
                except AttachmentError as exc:
                    raise Problem(str(exc)) from None
                keep = False
                try:
                    compose = None if data.get("supplement") else lambda: compose_with_report(self.store, text, prompt, data, self.workspace,report)
                    keep = owner.submit(self.store, text, names, staged, slash, skill, self.images.attachments(cid, files), compose, report, self.codex.db)
                    if keep:
                        if report: self.codex.db.settle(report,"delivered")
                        return owner.id
                finally:
                    if not keep:
                        staged.close()
            if not owner.done.wait(2):
                raise Problem("Claude Code 尚未开放后续输入。", 409)

    def _start_print(self, cid, data, chat, folder, text, prompt, names, files, model, access, skill, slash, invocation, report=None):
        effort = data.get("effort", chat["effort"])
        if not isinstance(effort, str) or effort not in ("auto", *EFFORTS):
            raise Problem("思考深度无效。")
        if not self.cmd:
            raise Problem(self.version, 412)
        cx_config = self.codex.config(cid)
        route = self.guard.check()["routeId"]
        prompt, quotes, additions = ((text, (), []) if data.get("supplement") else
                                    compose_with_report(self.store, text, prompt, data, self.workspace,report))
        fork = None
        if not chat["native"] and chat.get("fork_native"):
            fork = (chat["fork_native"], chat["fork_anchor"])
        try:
            staged = StagedAttachments(self.root, files)
        except AttachmentError as exc:
            raise Problem(str(exc)) from None
        if staged.folder:
            additions += [b['text'] for b in staged.blocks if b.get('type') == 'text' and
                          b.get('text', '').startswith('@"' + staged.folder.as_posix() + '/')]
        try:
            mid, native, resume = self.store.begin(
                cid, text, names, model, effort, route, quotes, slash=slash,
                skill=skill, access=access, additions=additions, images=self.images.attachments(cid, files), codex_report=report["body"] if report else None
            )
        except Exception:
            staged.close()
            raise
        j = Job(cid, mid, access, route, self.index_changed)
        j.native = native
        j.codex_report = report
        j.model_selection = model
        j.selection = {"model": model, "effort": effort, "access": access}
        j.live_options = "live-options" in self.features
        j.replay = "--replay-user-messages" in self.features
        j.read_only = slash == "context"
        # This capability is a launch flag. End a settled literal run promptly;
        # while running, supplements still use that CLI's existing policy.
        j.literal_one = not invocation and prompt.lstrip().startswith("/")
        self.jobs[j.id] = j
        self.active[cid] = j
        # Keep recent completed runs for clients already polling them, never evict a live run.
        completed = [rid for rid, old in self.jobs.items() if old.done.is_set()]
        for rid in completed[:-32]:
            self.jobs.pop(rid)
        self.index_changed()
        args = cli_args(
            self.cmd,
            native,
            resume,
            model,
            effort,
            project=chat["project"] is not None,
            fork=fork,
            slash=slash,
            access=j.access, native_access=self.permissions.get(j.access, "default" if j.access == "manual" else j.access), literal_slash=not invocation and prompt.lstrip().startswith("/"),
            attachment_dir=staged.folder, stream_features=self.features,
        )
        args += cx_config
        threading.Thread(
            target=self._run, args=(j, args, prompt, native, folder, slash, skill, staged), daemon=True
        ).start()
        return j.id

    def job(self, rid):
        with self.lock:
            if rid not in self.jobs:
                raise Problem("任务已结束，请刷新对话历史。", 404)
            return self.jobs[rid]

    def approval(self, rid, key, decision, answers=None):
        j = self.job(rid)
        j.decide(key, decision, answers=answers)

    def remove(self, cid, *, force=False):
        with self.codex.lock(cid):
            with self.lock:
                owner = self.writer(cid, self.store.chat(cid)["native"])
                if owner and (owner.chat != cid or not force and (isinstance(owner, Job) or owner.active())):
                    raise Problem("请先停止此会话的任务或终端。", 409)
                if isinstance(owner, Console):
                    owner.restart = False
            if isinstance(owner, Job):
                owner.stop("user")
                if not owner.done.wait(7):
                    raise Problem("会话仍在停止，请稍后重试。", 409)
            elif owner:
                self.close_terminal(owner, force=force)
            with self.lock:
                self.store.remove(cid)
                self.terminals.pop(cid, None)

    def shutdown(self):
        with self.lock:
            self.closing = True
            self.index_changed()
            jobs = list(self.active.values())
            terms = [t for t in self.terminals.values() if not t.released]
            for t in terms:
                t.restart = False
        self.codex.shutdown()
        for j in jobs:
            j.stop("exit")

        def close(term):
            try:
                self.close_terminal(term, force=True)
            except (Problem, OSError, subprocess.SubprocessError):
                pass

        deadline = time.monotonic() + TERMINAL_SHUTDOWN_SECONDS
        workers = [threading.Thread(target=close, args=(t,), daemon=True) for t in terms]
        for worker in workers:
            worker.start()
        for worker in workers:
            worker.join(max(0, deadline - time.monotonic()))
        for j in jobs:
            j.done.wait(max(0, deadline - time.monotonic()))

    def _run(self, j, args, prompt, native, folder, slash=None, skill=None, staged=None):
        proc = tree = stderr_thread = drain = None
        err = deque(maxlen=20)
        reader_done = threading.Event()
        frames = queue.Queue(256)
        replies, foreground, ownership, staged_inputs = [], None, {}, []
        total_results = 0
        last_init = None
        last_save = last_emit = 0
        goodnative = None
        phase = "generating"
        initialized = False
        report=getattr(j,"codex_report",None); writing_report=False
        native_foreground = False
        user_id = None
        previous_cost_state = saved_cost_state(folder, native) if "--resume" in args and "--fork-session" not in args else None
        def state_total(state):
            state = state or {}
            return totals(state.get("modelUsage"), state.get("totalCostUSD"), state.get("hasUnknownModelCost") is True).get("costUsd")

        costs = CostLedger(j.id, state_total(previous_cost_state) if "--resume" in args else 0)
        agents = AgentJournals(folder, native)
        request_owners = {}
        last_agents = 0

        def reply(mid, slash=None, skill=None):
            images = getattr(self, "images", None)
            capture = (lambda blocks: images.blocks(j.chat, blocks)) if images else None
            turn = SimpleNamespace(mid=mid, out=Transcript(j.access, capture), slash=slash, skill=skill,
                state="running", note="", users=[], outputs=[], changed=True, started=False, selection=j.selection.copy(),
                tracker=OutputTracker(folder, WIN), notified=False, opened=int(time.time() * 1000))
            if last_init:
                turn.out.feed(last_init)
            replies.append(turn)
            costs.add(turn.out.meter)
            return turn

        def read_agents(force=False):
            nonlocal last_agents
            if not force and time.monotonic() - last_agents < .5:
                return False
            last_agents = time.monotonic()
            agents.locate()
            changed = False
            for agent, row in agents.read(drain=force):
                if agent not in ownership and (when := stamp(row.get("timestamp"))):
                    ownership[agent] = next((t for t in reversed(replies) if t.opened <= when), replies[0])
                msg = row.get("message")
                if row.get("type") != "assistant" or not isinstance(msg, dict) or not isinstance(msg.get("id"), str):
                    continue
                owner = request_owners.setdefault(msg["id"], ownership.get(agent, foreground))
                owner.out.meter.observe({"type": "assistant", "message": msg, "isSidechain": True, "error": row.get("isApiErrorMessage")})
                changed = owner.changed = True
            return changed

        def checkpoint(turn, total):
            for sample in costs.checkpoint(turn.out.meter, total, background=(
                    t.out.meter for t in replies if t is not turn and t.out.activity.tasks)):
                sample.settle()
            for t in replies:
                # A checkpoint can reprice a previous reply without changing its text.
                t.changed = True

        def open_reply(slash=None, skill=None, user=None):
            row = self.store.stream_row(j.chat, "assistant", meta={"replyTo": user} if user else None)
            turn = reply(row["id"], slash, skill)
            # Subsequent turns may not have a usable before-snapshot for shell
            # inference. Write/Edit cards still come from exact native tool results.
            j.publish(row=row, mid=turn.mid, phase="generating")
            return turn

        def answer(turn):
            out = turn.out
            if not turn.slash:
                return out.text or (out.skill_text() if out.forked_skill() else "")
            if out.result:
                return out.slash_result(turn.slash)[0] or out.text
            return ""

        def run_metadata(turn):
            out = turn.out
            meta = {**out.metadata, "access": turn.selection.get("access", j.access),
                    "modelSelection": turn.selection.get("model", getattr(j, "model_selection", "default")), "metricRoute": j.route}
            if turn.users and turn.users[-1]:
                meta["replyTo"] = turn.users[-1]
            for key in ("slash", "skill", "outputs"):
                if value := getattr(turn, key):
                    meta[key] = value
            if total_results and turn is foreground:
                meta["nativeResults"] = total_results
            if goodnative and turn.slash != "context":
                meta["nativeSession"] = goodnative
            return meta

        def emit_frame(force=False):
            nonlocal last_save, last_emit
            t = time.monotonic()
            if not force and t - last_emit < .12:
                return False
            for turn in replies:
                if not turn.changed:
                    continue
                out = turn.out
                text, meta = answer(turn), run_metadata(turn)
                anchor = out.anchor if goodnative and not out.forked_skill() else None
                row = dict(id=turn.mid, text=text, state=turn.state, note=turn.note, meta=meta, canFork=bool(anchor))
                if force or t - last_save >= 1:
                    self.store.save(j.chat, turn.mid, text, turn.state, turn.note,
                                    goodnative, anchor if turn.state != "running" else None, meta)
                changes = dict(mid=turn.mid, text=text, note=turn.note, model=out.model, meta=meta, phase=phase) if turn is foreground else {}
                j.publish(row=row, **changes)
                turn.changed = False
            last_emit = t
            if force or t - last_save >= 1:
                last_save = t
            return True

        def stderr_tail():
            return clean("\n".join(list(err)[-5:]), 1600)

        def details(turn, summary, code=None):
            diagnostic = turn.out.error or stderr_tail()
            if diagnostic and diagnostic not in summary:
                summary += "\n" + diagnostic
            if turn.out.error and (tail := stderr_tail()) and tail not in summary:
                summary += "\nstderr：" + tail
            if code and f"退出码 {code}" not in summary:
                summary += f"（退出码 {code}）"
            return summary

        def stderr_read():
            try:
                for b in proc.stderr:
                    err.append(clean(b.decode("utf-8", "replace"), 1600))
            except (ValueError, OSError):
                pass

        def eof_input():
            try:
                j.close_input()
            except (OSError, ValueError):
                pass

        def has_background():
            return j.background or any(turn.out.activity.tasks for turn in replies)

        def drain_input(delay):
            nonlocal drain
            with j.cond:
                if drain:
                    drain.cancel()
                    drain = None
                def idle():
                    return (foreground.state != "running" and not native_foreground and not has_background()
                            and not j.deliveries and not j.pending and not j.stop_reason and j.input_open)
                if delay is not None and idle():
                    def quiet_eof():
                        with j.cond:
                            if drain is not timer or not idle():
                                return
                            since = time.monotonic() - j.input_activity
                            if j.option_requests or since < delay:
                                drain_input(delay)
                            else:
                                eof_input()
                    timer = threading.Timer(delay, quiet_eof)
                    timer.daemon = True
                    drain = timer
                    timer.start()

        def read_frames():
            def put(line):
                while not reader_done.is_set():
                    try:
                        frames.put(line, timeout=.25)
                        return True
                    except queue.Full:
                        pass
                return False
            try:
                for line in proc.stdout:
                    if not put(line):
                        return
            finally:
                put(None)

        def settle(turn):
            out = turn.out
            if out.error:
                turn.state = "error"
                turn.note = details(turn, explain_error(out.error))
            elif out.sid != native or out.init_sid != native:
                turn.state, turn.note = "error", "CLI 返回的会话编号不匹配。"
            elif turn.slash:
                _, turn.note = out.slash_result(turn.slash)
                turn.state = "error" if turn.note else "done"
            else:
                turn.state = "done"
                if turn.tracker.can_write:
                    turn.outputs = turn.tracker.finish(answer(turn))
            if not out.activity.tasks:
                out.activity.finish()
            turn.changed = True

        def notify_finished(turn):
            if not turn.notified and not j.stop_reason and turn.slash != "context" and turn.state in ("done", "error"):
                turn.notified = True
                self.on_task_finished()

        def update_inputs(turn):
            if not turn.users or not turn.users[-1]:
                return
            last = turn.users[-1]
            for mid in turn.users:
                row = self.store.stream_input_state(mid, "done", native=goodnative, anchor=last,
                                                    merged=last if mid != last else None)
                j.publish(row=row)

        foreground = reply(j.mid, slash, skill)
        try:
            user_id = self.store.turn_user(j.chat, j.mid)
            foreground.users.append(user_id)
            emit_frame()
            if foreground.tracker.can_write:
                foreground.tracker.baseline = file_snapshot(folder)
            proc = subprocess.Popen(args, cwd=folder, env=cli_env(), stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                    stderr=subprocess.PIPE, creationflags=HIDDEN, start_new_session=not WIN)
            tree = ProcessTree(proc)
            with j.cond:
                j.tree, j.proc = tree, proc
                stopped = j.stop_reason
            if stopped:
                tree.terminate()
            stderr_thread = threading.Thread(target=stderr_read, daemon=True)
            stderr_thread.start()
            j.write(initialize())
            threading.Thread(target=read_frames, daemon=True).start()
            dirty = False
            while True:
                try:
                    line = frames.get(timeout=.12 if dirty else .5)
                except queue.Empty:
                    read_agents()
                    dirty = not emit_frame()
                    continue
                if line is None:
                    break
                try:
                    ev = json.loads(line)
                except (ValueError, UnicodeError):
                    continue
                if not isinstance(ev, dict):
                    continue
                init = init_payload(ev)
                if init is not None and not initialized:
                    if j.stop_reason:
                        break
                    with j.cond, j.input_lock:
                        writing_report=True
                        proc.stdin.write(cli_stdin(prompt, True, staged.blocks if staged else (), user_id=user_id))
                        proc.stdin.flush()
                        initialized = True
                        if report: self.codex.db.settle(report,"delivered")
                        j.input_ready.set()
                    continue
                typ, subtype = ev.get("type"), ev.get("subtype")
                child = ev.get("parent_tool_use_id")
                if typ == "system" and subtype == "init" and not child:
                    last_init = ev
                command_started = ev.get("command_uuid") if typ == "command_lifecycle" and ev.get("state") == "started" else None
                if command_started:
                    native_foreground = True
                    drain_input(None)
                with j.cond:
                    # command_uuid is the UUID we supplied. Replay can come
                    # before or after 'started'; accept each UUID only once.
                    replay = ev.get("uuid") if typ == "user" and ev.get("isReplay") and not child else None
                    delivered = command_started or replay
                    delivery = j.deliveries.pop(delivered, None) if isinstance(delivered, str) else None
                    followup = not child and (typ in ("assistant", "stream_event") or typ == "system" and subtype == "init")
                    if delivery and foreground.started and foreground.state == "running" and delivered not in foreground.users:
                        # Some native inputs can be picked up at a tool boundary
                        # rather than after result. Future frames belong to them.
                        foreground.state = "done"
                        # Preserve this owner even if only the CLI ledger saw
                        # the interrupted/merged interval's auxiliary work.
                        costs.touch(foreground.out.meter)
                        if not foreground.out.activity.tasks:
                            foreground.out.activity.finish()
                        foreground.changed = True
                    if foreground.state != "running" and (delivery or followup):
                        drain_input(None)
                        foreground = open_reply(*(delivery[1:] if delivery else ()), user=delivered if delivery else None)
                    if delivery:
                        staged_inputs.append(delivery[0])
                        if not foreground.users:
                            foreground.slash, foreground.skill = delivery[1:]
                        foreground.users.append(delivered)
                        update_inputs(foreground)
                    if not child and (typ == "assistant" or typ == "stream_event" and isinstance(ev.get("event"), dict) and ev["event"].get("type") == "message_start"):
                        foreground.started = True
                if typ == "system" and subtype == "init" and not child and isinstance(ev.get("permissionMode"), str):
                    foreground.selection["access"] = canonical_access(ev["permissionMode"])
                prev_tasks = bool(has_background())
                dest = foreground
                if typ == "system":
                    task, tool = ev.get("task_id"), ev.get("tool_use_id")
                    if isinstance(task, str):
                        if subtype == "task_started":
                            ownership[task] = foreground
                            ownership["agent-" + task.removeprefix("agent-")] = foreground
                        if isinstance(tool, str) and subtype == "task_started":
                            ownership[tool] = foreground
                        if subtype in ("task_notification", "task_progress", "task_updated"):
                            dest = ownership.get(task, foreground)
                            if subtype == "task_notification":
                                costs.touch(dest.out.meter)
                    j.task_event(ev)
                    if subtype == "background_tasks_changed" and isinstance(ev.get("tasks"), list):
                        reported = {ident(task) for task in j.background}
                        for turn in replies:
                            if turn is foreground:
                                continue
                            # Snapshots can report an empty task set without a final
                            # per-task frame (for example across a CLI reset).
                            obsolete = turn.out.activity.tasks - reported
                            if obsolete:
                                turn.out.activity.tasks.difference_update(obsolete)
                                turn.changed = True
                if isinstance(child, str) and (owner := ownership.get(child)) is not None and owner is not foreground:
                    dest = owner
                    dest.out.activity.feed(ev)
                    dest.out.meter.observe(ev)
                else:
                    dest.out.feed(ev)
                    dest.tracker.feed(ev)
                frame = ev.get("event") if typ == "stream_event" else ev
                msg = frame.get("message") if isinstance(frame, dict) else None
                if isinstance(msg, dict):
                    if isinstance(msg.get("id"), str):
                        request_owners[msg["id"]] = dest
                    for block in msg.get("content") if isinstance(msg.get("content"), list) else ():
                        if isinstance(block, dict) and block.get("type") == "tool_use" and block.get("name") in ("Agent", "Task") and isinstance(block.get("id"), str):
                            ownership.setdefault(block["id"], dest)
                        if isinstance(block, dict) and block.get("type") == "tool_result":
                            receipt = ev.get("tool_use_result") or ev.get("toolUseResult")
                            if isinstance(receipt, dict) and isinstance(receipt.get("agentId"), str):
                                ownership["agent-" + receipt["agentId"]] = ownership.get(block.get("tool_use_id"), dest)
                dest.changed = foreground.changed = True
                if dest is not foreground and dest.state != "running" and not dest.out.activity.tasks:
                    dest.out.activity.finish()
                if typ in ("control_request", "control_cancel_request"):
                    j.control(ev)
                elif typ == "control_response":
                    j.task_control_result(ev.get("response"))
                    j.option_result(ev.get("response"))
                if typ == "result":
                    total_results += 1
                    native_foreground = False
                    out = foreground.out
                    if out.init_sid == out.sid == native:
                        read_agents(force=True)
                        checkpoint(foreground, totals(ev.get("modelUsage"), ev.get("total_cost_usd"),
                                                     ev.get("hasUnknownModelCost") is True).get("costUsd"))
                        if foreground.slash != "context":
                            goodnative = native
                    update_inputs(foreground)
                    settle(foreground)
                    drain_input(PRINT_IDLE_SECONDS if j.replay and not (j.read_only or j.literal_one) else .25)
                elif prev_tasks and not has_background() and foreground.state != "running":
                    read_agents(force=True)
                    drain_input(PRINT_IDLE_SECONDS)
                else:
                    read_agents()
                phase = ("generating" if foreground.state == "running" else
                         "background" if j.background else "finishing")
                dirty = not emit_frame(force=typ == "result" or subtype == "task_notification")
                if typ == "result" and not child:
                    notify_finished(foreground)
            eof_input()
            code = proc.wait()
            stderr_thread.join(.3)
            if foreground.state == "running":
                diagnostics = foreground.out.error + " " + stderr_tail()
                summary = explain_error(diagnostics, code)
                if "--fork-session" in args and any(p in diagnostics.lower() for p in
                        ("no message found", "unknown option", "no conversation found", "session not found")):
                    summary = "Claude Code 找不到这个分叉位置。"
                foreground.note = details(foreground, summary, code)
                foreground.state = "error"
        except Exception as exc:
            frame = traceback.extract_tb(exc.__traceback__)[-1]
            where = f"{Path(frame.filename).name}:{frame.lineno} {frame.name}"
            if foreground.state == "running":
                foreground.state = "error"
                foreground.note = details(foreground, f"CLI 处理异常（{type(exc).__name__}，{where}）。", proc.poll() if proc else None)
        finally:
            reader_done.set()
            drain_input(None)
            j.retire()
            j.input_ready.set()
            if proc and proc.poll() is None:
                if tree:
                    tree.terminate()
                else:
                    kill_owned(proc)
                proc.wait()
            if tree:
                tree.close()
            if proc:
                eof_input()
                proc.stdout.close()
                if stderr_thread is None or not stderr_thread.is_alive():
                    proc.stderr.close()
                read_agents(force=True)
                if initialized and last_init and last_init.get("session_id") == native and (state := saved_cost_state(folder, native)) and state != previous_cost_state:
                    total = state_total(state)
                    if total is not None and (costs.baseline is None or total > costs.baseline):
                        # CLI persists post-result charges on orderly exit. This
                        # may cover a stopped reply or work owned by an older turn.
                        foreground.out.meter.observe({"type": "result", "modelUsage": state.get("modelUsage"), "total_cost_usd": total})
                        checkpoint(foreground, total)
            if report and not initialized: self.codex.db.settle(report,"unknown" if writing_report else "failed")
            out = foreground.out
            if foreground.slash != "context" and out.result is None and initialized and out.init_sid == native:
                if any(mid and confirmed_turn(folder, native, mid) for mid in foreground.users):
                    goodnative = native
            for mid, delivery in j.deliveries.items():
                staged_inputs.append(delivery[0])
                status = "stopped" if j.stop_reason else "error"
                note = "CLI 未确认接收；正文已保留。"
                j.publish(row=self.store.stream_input_state(mid, status, note))
            for item in [staged, *staged_inputs]:
                if item:
                    item.close()
            with self.lock:
                if j.stop_reason and (foreground.state != "done" or not j.background):
                    foreground.state = "stopped"
                    summary = {"archive": "已停止并归档。", "exit": "已停止并退出工作台。"}.get(j.stop_reason, "已停止，已收到的回复已保留。")
                    foreground.note = details(foreground, summary)
                if foreground.slash != "context" and foreground.state != "done":
                    if goodnative:
                        foreground.note += "\n下条消息将接续原生会话。"
                    elif "--fork-session" in args:
                        foreground.note += "\n下条消息将从原位置分叉。"
                    elif "--session-id" in args:
                        foreground.note += "\n未确认原生记录；下条消息将开启新上下文。"
                for turn in replies:
                    if turn.out.activity.finished is None or turn.out.activity.tasks:
                        turn.out.activity.finish(stopped=bool(j.stop_reason))
                    turn.changed = True  # Persist metering emitted between saves, including older owners.
                try:
                    update_inputs(foreground)
                    emit_frame(force=True)
                    notify_finished(foreground)
                finally:
                    if self.active.get(j.chat) is j:
                        del self.active[j.chat]
                        self.index_changed()
                    with j.cond:
                        j.background.clear()
                        j.publish(state="stopped" if j.stop_reason else foreground.state)
                    j.done.set()
