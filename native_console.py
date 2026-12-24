"""User-owned, in-memory Windows ConPTY. No shell, terminal log, or model API."""

import ctypes
import os
import json
import re
import stat
import subprocess
import threading
import time
from collections import deque
from ctypes import wintypes
from engine import HIDDEN, Problem, cli_env
from native_history import UUID, config_home, local_entry
from native_models import is_reader
from store import uid

INPUT_STATUS = {"idle", "busy", "running", "working"}
WAIT_STATUS = {"waiting", "waiting_for_input", "needs_attention", "blocked"}
ACTIVE_STATUS = (INPUT_STATUS - {'idle'}) | WAIT_STATUS
TERMINAL_EXIT_SECONDS = 6
# Some startup and login pickers appear before Claude writes a registration.
ANSI = re.compile(r"\x1b\[[0-?]*[ -/]*[@-~]")
INPUT_SIGNAL = re.compile(r"\x1b(?:\[\?2004([hl])|\][02];([^\x07\x1b]))")
TERMINAL_REPORT = re.compile(r"(?:\x1b\[(?:\d+;\d+R|[IO]|[?>]?[\d;]*c))+")
TERMINAL_MOUSE = re.compile(r"(?:\x1b\[<\d+;\d+;\d+[Mm])+")
EDITOR_ERASE = re.compile(r"(?:[\x04\x08\x0b\x15\x17\x7f]|\x1b\[3(?:;\d+)?~)+")
EDITOR_MOVE = re.compile(r"(?:[\x01\x02\x05\x06]|\x1b(?:\[(?:Z|\d*(?:;\d+)?[CDFH]|[1456]~)|O[FH])?)+")
EDITOR_APPEND = re.compile(r"[ A-Za-z0-9\u4e00-\u9fff]+")
EMPTY_EDITOR_HINT = re.compile(r"^[ \t]*[\r\n]\s*(?:─+\s+[^\r\n?]*?)?(?:·\s*)?\?\s+for\s+shortcuts\b")
STARTUP_PICKER = re.compile(r"(?:trust this (?:repository|folder)|is this a project you|"
                    r"select login method|choose how to log in|log in to claude|login method|"
                    r"select (?:a |your )?(?:terminal style|theme)|running in bypass permissions mode)", re.I)
PICKER = re.compile(r"(?:switch model\?|enter to (?:confirm|save|select)|"
                    r"(?:approve|accept) this plan|would you like to proceed)", re.I)
STATUS = {
    "idle",
    "busy",
    "running",
    "working",
    "waiting",
    "waiting_for_input",
    "needs_attention",
    "starting",
    "blocked",
    "completed",
}
SHELLS = {"bash.exe", "sh.exe", "cmd.exe", "pwsh.exe", "powershell.exe"}


def alive(pid):
    if os.name != "nt":
        try:
            os.kill(pid, 0)
            return True
        except OSError:
            return False
    k = ctypes.WinDLL("kernel32", use_last_error=True)
    k.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
    k.OpenProcess.restype = wintypes.HANDLE
    h = k.OpenProcess(0x1000, False, pid)
    if not h:
        return ctypes.get_last_error() == 5
    try:
        code = wintypes.DWORD()
        return bool(
            k.GetExitCodeProcess(wintypes.HANDLE(h), ctypes.byref(code))
            and code.value == 259
        )
    finally:
        k.CloseHandle(wintypes.HANDLE(h))


def shell_child_running(pid):
    """A terminal can have a native shell task before it appears in JSONL."""
    class Entry(ctypes.Structure):
        _fields_ = [("size", wintypes.DWORD), ("usage", wintypes.DWORD), ("pid", wintypes.DWORD),
                    ("heap", ctypes.c_size_t), ("module", wintypes.DWORD), ("threads", wintypes.DWORD),
                    ("parent", wintypes.DWORD), ("priority", wintypes.LONG), ("flags", wintypes.DWORD),
                    ("name", wintypes.WCHAR * 260)]

    k = ctypes.WinDLL("kernel32", use_last_error=True)
    k.CreateToolhelp32Snapshot.argtypes = [wintypes.DWORD, wintypes.DWORD]
    k.CreateToolhelp32Snapshot.restype = wintypes.HANDLE
    snapshot = k.CreateToolhelp32Snapshot(2, 0)  # TH32CS_SNAPPROCESS
    if snapshot == wintypes.HANDLE(-1).value:
        return True
    try:
        first, next_entry = k.Process32FirstW, k.Process32NextW
        for call in (first, next_entry):
            call.argtypes = [wintypes.HANDLE, ctypes.POINTER(Entry)]
            call.restype = wintypes.BOOL
        row = Entry(size=ctypes.sizeof(Entry))
        found = first(snapshot, ctypes.byref(row))
        while found:
            if row.parent == pid and row.name.lower() in SHELLS and alive(row.pid):
                return True
            found = next_entry(snapshot, ctypes.byref(row))
        return ctypes.get_last_error() != 18  # ERROR_NO_MORE_FILES
    finally:
        k.CloseHandle(wintypes.HANDLE(snapshot))


def registration(pid):
    p = config_home() / "sessions" / f"{pid}.json"
    if not local_entry(p, stat.S_ISREG):
        return None
    try:
        r = json.loads(p.read_bytes())
        sid = r.get("sessionId")
        if r.get("pid") != pid or not isinstance(sid, str) or not UUID.fullmatch(sid):
            return None
        return {"native": sid, "pid": pid, "cwd": r.get("cwd"),
                "kind": "background" if r.get("kind") in ("bg", "background") else "external",
                "status": r["status"] if isinstance(r.get("status"), str) and r["status"] else "starting",
                "statusAt": r.get("statusUpdatedAt")}
    except (ValueError, OSError, AttributeError, TypeError, RecursionError):
        return None


def native_status(sid, folder=None):
    if not sid:
        return None
    d = config_home() / "sessions"
    if not local_entry(d, stat.S_ISDIR):
        return None
    target = os.path.normcase(os.path.normpath(str(folder))) if folder is not None else None
    for p in d.glob("*.json"):
        if not p.stem.isascii() or not p.stem.isdecimal():
            continue
        pid = int(p.stem)
        if is_reader(pid) or not (r := registration(pid)) or r["native"] != sid:
            continue
        if target is not None and (not isinstance(r["cwd"], str) or os.path.normcase(os.path.normpath(r["cwd"])) != target):
            continue
        if alive(pid):
            if r["status"] not in STATUS:
                r["status"] = "busy"
            return r
    return None


def attach_target(cmd, sid, folder):
    # `claude attach` takes the *job* ID, not the native session UUID. Never guess its prefix.
    try:
        result = subprocess.run(
            [*cmd, "agents", "--json", "--cwd", str(folder)],
            cwd=folder,
            env=cli_env(),
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            creationflags=HIDDEN,
            timeout=8,
            check=True,
        )
        if len(result.stdout) > 1_000_000:
            raise ValueError()
        agents = json.loads(result.stdout)
        key = os.path.normcase(os.path.normpath(str(folder)))
        matches = [
            a.get("id")
            for a in agents
            if isinstance(a, dict)
            and a.get("sessionId") == sid
            and a.get("kind") == "background"
            and isinstance(a.get("cwd"), str)
            and os.path.normcase(os.path.normpath(a["cwd"])) == key
        ]
        if (
            len(matches) == 1
            and isinstance(matches[0], str)
            and re.fullmatch(r"[0-9a-f]{8,32}", matches[0])
            and sum(isinstance(a, dict) and a.get("id") == matches[0] for a in agents)
            == 1
        ):
            return matches[0]
    except (ValueError, OSError, TypeError, subprocess.SubprocessError):
        pass
    raise Problem("CLI 未确认此目录和会话的后台任务编号，不会打开另一个终端。", 409)


def dimensions(data):
    w, h = data.get("cols", 80), data.get("rows", 24)
    if type(w) != int or type(h) != int or not 12 <= w <= 420 or not 4 <= h <= 160:
        raise Problem("终端窗口大小无效。")
    return w, h


class Console:
    def __init__(self, chat, route, argv, folder, mode, data):
        try:
            from winpty import PTY, Backend
        except ImportError:
            raise Problem(
                "缺少 Windows 原生终端组件。请安装完整版或按源码说明安装 pywinpty。",
                412,
            ) from None
        self.chat = chat
        self.route = route
        self.id = uid()
        self.mode = mode
        self.lock = threading.RLock()
        self.stop_lock = threading.Lock()
        self.finish_lock = threading.Lock()
        self.view_cond = threading.Condition()
        self.view_rev = 0
        self.view = {"status": "starting", "sessionChanged": False, "inputReady": False, "done": False}
        self.view_rows = {}
        self.monitor_end = threading.Event()
        self.staged = []
        self.interrupted = False
        self.submitted_at = 0
        self.submitted_status = None
        cols, rows = dimensions(data)
        self.dims = {"cols": cols, "rows": rows}
        self.control_tail = ""
        self.screen_tail = ""
        self.picker = False
        self.startup_picker = False
        self.bracketed = False
        self.prompt_idle = False
        self.last_use = self.last_view = time.monotonic()
        self.manual_edit = False
        self.draft_shape = ""
        self.erase_at = 0
        self.erase_redraw = ""
        self.retiring = False
        self.restart = False
        self.restart_after = 0
        self.relaunch = False
        self.closed = threading.Event()
        self.buffer = deque()
        self.rev = self.size = 0
        self.finished = False
        self.released = False
        try:
            self.pty = PTY(cols, rows, backend=Backend.ConPTY)
            env = {**cli_env(), "TERM": "xterm-256color"}
            self.pty.spawn(
                argv[0],
                cmdline=" " + subprocess.list2cmdline(argv[1:]),
                cwd=str(folder),
                env="\0".join(k + "=" + v for k, v in sorted(env.items())) + "\0",
            )
            self.pid = self.pty.pid
        except (RuntimeError, OSError):
            raise Problem(
                "无法在该目录启动原生终端。请检查 Windows 和 CLI 安装。", 412
            ) from None

    def pump(self, on_end):
        try:
            while True:
                with self.lock:
                    if self.finished:
                        break
                    data = self.pty.read()
                    running = self.pty.isalive()
                    if data:
                        self.observe_input_signal(data)
                        starting = self.view['status'] == 'starting' or self.startup_picker
                        if not self.bracketed or starting:
                            # ConPTY advances to the next word using CHA (CSI G)
                            # instead of emitting the spaces seen on screen.
                            words = self.screen_tail + ANSI.sub(lambda m: ' ' if m[0].endswith('G') else '', data)
                            self.screen_tail = words[-1024:]
                            if starting and STARTUP_PICKER.search(words):
                                self.startup_picker = True
                        if self.bracketed:
                            self.picker = False
                            if not starting:
                                self.screen_tail = ""
                        else:
                            self.picker = self.picker or bool(PICKER.search(self.screen_tail))
                        data = data[-131072:]
                        self.rev += 1
                        self.buffer.append((self.rev, data))
                        self.size += len(data)
                        while self.size > 524288:
                            _, old = self.buffer.popleft()
                            self.size -= len(old)
                        if self.erase_at:
                            self.observe_erasure(data)
                if not running and not data:
                    break
                time.sleep(0.015 if data else 0.045)
        except (OSError, RuntimeError, EOFError):
            pass
        finally:
            try:
                if not self.stop():
                    return
            except (Problem, OSError, subprocess.SubprocessError):
                return  # Preserve ownership when the process has not exited.
            on_end(self)
            with self.lock:
                self.pty = None

    def active(self):
        with self.lock:
            return not (self.finished or self.retiring) and self._active()

    def _active(self):
        return (self.manual_edit or self.picker or self.startup_picker or self.view.get('background', 0)
                or self.view['status'] in ACTIVE_STATUS or time.monotonic() - self.submitted_at < .75)

    def observe_input_signal(self, data):
        protocol = self.control_tail + data
        for match in INPUT_SIGNAL.finditer(protocol):
            if match.end() <= len(self.control_tail):
                continue
            if match[1]:
                self.bracketed = match[1] == "h"
                if not self.bracketed:
                    self.prompt_idle = False
            else:
                # Both native TUIs announce the idle editor with a ✳ title.
                self.prompt_idle = match[2] == "✳"
        self.control_tail = protocol[-8:]

    def input_state(self, reg):
        status = reg["status"] if reg else "starting"
        known_editor = status in INPUT_STATUS
        if known_editor or self.prompt_idle:
            self.startup_picker = False
        if status in WAIT_STATUS or self.picker or self.startup_picker:
            return status if status in WAIT_STATUS else "waiting", False, 0
        if status in STATUS:
            return status, self.bracketed and known_editor, 0
        # 'shell' is emitted while a background command runs. The same value
        # can outlive the command. Require a current editor signal before
        # accepting input, and keep retirement blocked while any shell lives.
        ready = self.bracketed and self.prompt_idle
        shell = status == "shell" and (not ready or self.journal.background_count
                                       or shell_child_running(self.writer_pid))
        return ("idle" if ready else "busy"), ready, int(bool(shell))

    def stop(self, *, graceful=False, force=True, restart=False):
        with self.stop_lock:
            if graceful and force and self.mode != 'attach':
                # Explicit close can follow a just-completed slash command
                # before the journal monitor has observed the idle prompt.
                until = time.monotonic() + .9
                while time.monotonic() < until:
                    with self.lock:
                        if (self.finished or self.manual_edit or self.picker or self.startup_picker or self.view.get('background') or
                                self.view['status'] in WAIT_STATUS or not self._active()):
                            break
                    time.sleep(.05)
            with self.lock:
                if self.finished:
                    return True
                if not alive(self.pid):
                    self.finished = True
                    return True
                reg = registration(self.writer_pid) if graceful else None
                state = self.input_state(reg) if reg else None
                idle = (self.mode != 'attach' and self.bracketed and not self._active() and
                        reg and reg["native"] == self.native and state == ("idle", True, 0))
                if not idle and not force:
                    return False
                self.retiring = True
                self.relaunch = restart
            try:
                if idle:
                    # Native Ctrl+D twice on a clean prompt flushes journals and cost-state.
                    for _ in range(2):
                        with self.lock:
                            if not self.pty.isalive():
                                break
                            current = registration(self.writer_pid)
                            if current and (current["native"] != self.native or
                                            self.input_state(current) != ("idle", True, 0)):
                                break
                            self.pty.write("\x04")
                        time.sleep(.3)
                    deadline = time.monotonic() + TERMINAL_EXIT_SECONDS
                    while alive(self.pid) and time.monotonic() < deadline:
                        time.sleep(.05)
                elif force:
                    exe = os.path.join(os.environ["SystemRoot"], "System32", "taskkill.exe")
                    # An attached client is a viewer. Never terminate its external worker.
                    subprocess.run([exe, "/PID", str(self.pid), *(["/T"] if self.mode != "attach" else []), "/F"],
                                   creationflags=HIDDEN, capture_output=True, timeout=5)
                    deadline = time.monotonic() + 2
                    while alive(self.pid) and time.monotonic() < deadline:
                        time.sleep(.05)
                with self.lock:
                    self.finished = not alive(self.pid)
                    return self.finished
            finally:
                with self.lock:
                    if not self.finished:
                        self.retiring = self.relaunch = False
                        self.last_use = time.monotonic()

    def update_view(self, changes=(), **state):
        with self.view_cond:
            view = {**self.view, **state}
            if view != self.view or changes:
                self.view_rev += 1
                self.view = view
                for msg in changes:
                    self.view_rows[msg["id"]] = (self.view_rev, msg)
                self.view_cond.notify_all()

    def snapshot(self, after):
        with self.lock:
            self.last_view = time.monotonic()
        with self.view_cond:
            if self.view_rev == after and not self.view["done"]:
                self.view_cond.wait_for(lambda: self.view_rev != after, 10)
            return {**self.view, "rev": self.view_rev,
                    "messages": [msg for v, msg in self.view_rows.values() if v > after]}

    def wait_for_input(self):
        with self.view_cond:
            self.view_cond.wait_for(lambda: self.view["inputReady"] or self.view["done"] or
                                   self.view["status"] in WAIT_STATUS or self.view["sessionChanged"], 12)
            if self.view["inputReady"] and not self.view["done"]:
                return
            if self.view["status"] in WAIT_STATUS:
                raise Problem("终端在等你确认。处理后可发送，草稿已保留。", 409)
            if self.view["done"] or self.view["sessionChanged"]:
                raise Problem("原生终端已退出或切换会话。", 409)
            if self.view["status"] == "starting":
                raise Problem("原生终端仍在启动，草稿已保留。", 409)
            raise Problem("终端尚未回到输入区，草稿已保留。", 409)

    def try_idle_exit(self, now, idle_for=0, view_for=0, *, restart=False):
        with self.lock:
            if (self.retiring or now - self.last_use < idle_for or now - self.last_view < view_for):
                return False
        return self.stop(graceful=True, force=False, restart=restart)

    def _paste(self, text, reg):
        self.pty.write("\x1b[200~" + text + "\x1b[201~\r")
        self.submitted_at = time.monotonic()
        self.last_use = self.submitted_at
        self.submitted_status = reg["statusAt"]
        self.interrupted = False
        self.prompt_idle = False

    def submit(self, text, *, idle_only=False):
        if not isinstance(text, str) or not text.strip():
            raise Problem("请先输入消息。")
        try:
            text.encode("utf-8")
        except UnicodeError:
            raise Problem("输入文本编码无效。") from None
        if re.search(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f-\x9f]", text):
            raise Problem("这段文字包含终端控制键。")
        with self.lock:
            r = registration(self.writer_pid)
            if self.finished or self.retiring or not r or r["native"] != self.native:
                raise Problem("终端已退出或切换会话。", 409)
            status, ready, shell = self.input_state(r)
            if idle_only and (status != "idle" or shell or self._active()):
                raise Problem("Codex 回报等终端空闲后送入。", 409)
            if self.manual_edit:
                raise Problem("请先处理终端里的草稿。若输入框已空，可在空闲的终端里按一次 Ctrl+C 解除。", 409)
            if not ready:
                raise Problem("终端正在启动。" if status == "starting" else "请先处理右侧终端的提示。", 409)
            # Bracketed paste preserves the entered Unicode and newlines. A
            # terminal Enter submits it; no command, prefix or prompt is added.
            self._paste(text, r)

    def interrupt(self):
        with self.lock:
            if not self.finished and not self.retiring:
                self.last_use = time.monotonic()
                self.interrupted = True
                self.pty.write("\x1b")

    def observe_erasure(self, data):
        if time.monotonic() - self.erase_at > 1 or self.picker or not self.bracketed:
            self.erase_at = 0
            self.erase_redraw = ""
            return
        redraw = self.erase_redraw + data
        # A blank cursor alone can also be at the end of a draft. Look for
        # Claude's empty editor footer before later repaints replace it.
        for after in redraw.split("\x1b[7m")[1:]:
            if after.startswith(" "):
                words = ANSI.sub(lambda m: " " if m[0].endswith("G") else "", after[1:2048])
                if EMPTY_EDITOR_HINT.match(words):
                    self.clear_draft()
                    return
        self.erase_redraw = redraw[-2048:]

    def clear_draft(self):
        self.manual_edit = False
        self.draft_shape = ""
        self.erase_at = 0
        self.erase_redraw = ""

    def poll(self, after):
        with self.lock:
            lost = bool(self.buffer and after < self.buffer[0][0] - 1)
            packets = []
            size = 0
            rev = after
            for n, text in self.buffer:
                if n > after:
                    packets.append(text)
                    size += len(text)
                    rev = n
                    if size >= 65536:
                        break
            return {
                "data": "".join(packets),
                "rev": rev,
                "lost": lost,
                "done": self.finished and self.released and rev >= self.rev,
            }

    def input(self, data):
        with self.lock:
            if self.finished or self.retiring:
                raise Problem("终端已退出。", 409)
            if (
                set(data) == {"text"}
                and isinstance(data["text"], str)
                and 0 < len(data["text"]) <= 16384
            ):
                text = data["text"]
                self.pty.write(text)
                # xterm terminal reports are not keystrokes or drafts.
                if TERMINAL_MOUSE.fullmatch(text):
                    # Mouse clicks can move the cursor within the native line.
                    if self.manual_edit:
                        self.draft_shape = None
                        self.erase_at = 0
                        self.erase_redraw = ""
                elif not TERMINAL_REPORT.fullmatch(text):
                    self.last_use = time.monotonic()
                    self.track_editor_input(text)
            elif set(data) == {"cols", "rows"}:
                self.pty.set_size(*dimensions(data))
                self.dims = dict(data)
            else:
                raise Problem("终端输入无效。")

    def track_editor_input(self, text):
        self.erase_at = 0
        self.erase_redraw = ""
        if not (self.view["inputReady"] and self.bracketed and not self.picker):
            return
        if text in ("\r", "\x03"):
            if text == "\r" and self.manual_edit:
                self.prompt_idle = False
            self.clear_draft()
            self.submitted_at = self.last_use
        elif EDITOR_ERASE.fullmatch(text):
            if self.manual_edit:
                if self.draft_shape is not None:
                    if all(c in "\x08\x7f" for c in text):
                        self.draft_shape = self.draft_shape[:-len(text)]
                    elif text == "\x15":
                        self.draft_shape = ""
                    elif text == "\x17":
                        self.draft_shape = self.draft_shape.rstrip().rstrip("x")
                    else:
                        self.draft_shape = None
                if self.draft_shape == "":
                    self.clear_draft()
                else:
                    self.erase_at = self.last_use
        elif EDITOR_APPEND.fullmatch(text) and self.draft_shape is not None:
            self.manual_edit = True
            self.draft_shape += re.sub(r"[^ ]", "x", text)
        elif not EDITOR_MOVE.fullmatch(text):
            # History, completion and editing shortcuts can put text back
            # without a printable keystroke. Unknown keys leave protection on.
            self.manual_edit, self.draft_shape = True, None
            if text in ("\x1b[B", "\x0e"):  # Down / next history can restore an empty draft.
                self.erase_at = self.last_use
        elif self.manual_edit:
            self.draft_shape = None
