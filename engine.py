"""Local CLI adapter. No model HTTP client, credentials store, or shell execution."""

import json, os, re, shutil, signal, sqlite3, subprocess, sys, threading, uuid
from collections import OrderedDict
from pathlib import Path
from routes import RouteGuard, route_status
from metrics import Meter, model_id
from diagnostics import clean, rate_limited
from activity import Activity
from attachments import AttachmentError, decode_attachments
from cli_control import TOOL_NAME, discover_permissions

WIN = os.name == "nt"
HIDDEN = subprocess.CREATE_NO_WINDOW if WIN else 0
EFFORTS = ("low", "medium", "high", "xhigh", "max")
# These are the built-in commands verified with safe-mode, --print and a
# structured user message. Never infer a safe allowlist from CLI init/skills.
NATIVE_SLASH = {
    "context": {"description": "查看当前会话的上下文占用", "hint": "可能向当前供应商请求 token 计数。"},
    "compact": {"description": "压缩当前会话的上下文", "hint": "可选：在命令后写要保留的重点。压缩会调用当前供应商，不删除墨港历史。"},
}
_SLASH_TOKEN = re.compile(r"^/([a-zA-Z0-9_:-]+)(?=$|\s)")


class Problem(Exception):
    def __init__(self, message, status=400):
        super().__init__(message)
        self.status = status


def jread(path):
    return json.loads(path.read_text("utf-8-sig"))


def official_cli():
    # Never run a .cmd/.ps1 or look up an executable in the working directory.
    folders = [
        Path(x.strip('"'))
        for x in os.get_exec_path()
        if x and Path(x.strip('"')).is_absolute()
    ]
    folders += [Path.home() / ".local" / "bin"]
    if WIN and os.getenv("APPDATA"):
        folders += [Path(os.environ["APPDATA"]) / "npm"]
    for d in folders:
        native = d / ("claude.exe" if WIN else "claude")
        if native.is_file() and os.access(native, os.X_OK):
            return [str(native)]
        if not WIN:
            continue
        pkg = d / "node_modules" / "@anthropic-ai" / "claude-code"
        try:
            meta = jread(pkg / "package.json")
            if meta.get("name") != "@anthropic-ai/claude-code":
                continue
        except (OSError, ValueError):
            continue
        native = pkg / "bin" / "claude.exe"
        if native.is_file():
            return [str(native)]
        entry = meta.get("bin", {})
        entry = entry.get("claude") if isinstance(entry, dict) else entry
        if not isinstance(entry, str):
            continue
        js = (pkg / entry).resolve()
        if (
            js.is_relative_to(pkg.resolve())
            and js.is_file()
            and js.suffix in {".js", ".cjs", ".mjs"}
        ):
            node = next(
                (x / "node.exe" for x in folders if (x / "node.exe").is_file()), None
            )
            if node:
                return [str(node), str(js)]
    return None


def cc_switch_exe():
    if not WIN:
        return None
    roots = [
        (os.getenv("LOCALAPPDATA"), "Programs"),
        (os.getenv("ProgramFiles"), ""),
        (os.getenv("ProgramFiles(x86)"), ""),
    ]
    for base, sub in roots:
        if not base or not Path(base).is_absolute():
            continue
        for name in ("cc-switch.exe", "CC Switch.exe"):
            app = Path(base) / sub / "CC Switch" / name
            if app.is_file():
                return app
    return None


def open_switch():
    app = cc_switch_exe()
    if not app:
        raise Problem("没有找到 CC Switch。请从 Windows 开始菜单打开。", 404)
    # User-initiated convenience only. No deep link, profile arguments, or access to credentials.
    try:
        subprocess.Popen(
            [str(app)],
            cwd=app.parent,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            creationflags=HIDDEN,
        )
    except OSError:
        raise Problem("Windows 未能启动 CC Switch，请从开始菜单打开。")


def cli_info(workspace, efforts=None, features=None, permissions=None):
    if efforts is not None:
        efforts.clear()
    if features is not None:
        features.clear()
    if permissions is not None:
        permissions.clear()
    cmd = official_cli()
    if not cmd:
        return None, "未找到 Claude Code；请先安装官方 CLI。"
    try:

        def call(flag):
            return subprocess.run(
                [*cmd, flag],
                cwd=workspace,
                stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE,
                stderr=subprocess.DEVNULL,
                creationflags=HIDDEN,
                timeout=12,
                check=True,
            ).stdout.decode("utf-8", "replace")

        version = re.search(r"\b\d+\.\d+\.\d+\b", call("--version"))
        helptext = call("--help")
        if not version or any(
            f not in helptext
            for f in (
                "--session-id",
                "--resume",
                "--include-partial-messages",
                "--settings",
                "--disable-slash-commands",
            )
        ):
            return None, "此 Claude Code 版本缺少所需选项，请先更新官方 CLI。"
        if efforts is not None:
            found = re.search(r"--effort\s+<[^>]+>[^\n]*\n?\s*\(([^)]+)\)", helptext)
            if found:
                efforts.extend(
                    x for x in EFFORTS if re.search(r"\b" + x + r"\b", found.group(1))
                )
        if features is not None:
            features.update(flag for flag in ("--forward-subagent-text", "--include-hook-events", "--replay-user-messages") if flag in helptext)
        # The checkpoint switch is not listed in --help. Gate on the first
        # hermetically tested build as well as the public fork switch.
        if features is not None and tuple(map(int, version.group(0).split("."))) >= (2, 1, 185):
            if "--fork-session" in helptext:
                features.add("fork")
            if all(flag in helptext for flag in ("--input-format", "stream-json", "--no-session-persistence")):
                features.add("slash")
            if all(flag in helptext for flag in ("--input-format", "stream-json", "--settings", "--no-session-persistence")):
                features.add("skills")
        if features is not None and tuple(map(int, version.group(0).split("."))) >= (2, 1, 337):
            features.add("live-options")
        if permissions is not None and all(flag in helptext for flag in ("--permission-prompt-tool", "--input-format", "stream-json")):
            permissions.update(discover_permissions(helptext))
        return cmd, version.group(0)
    except (OSError, subprocess.SubprocessError):
        return None, "Claude Code 没有正常启动，请检查安装后重新检测。"


def user_turn(data):
    text = data.get("text", "")
    files = data.get("files", [])
    model = data.get("model", "default")
    if not model_id(model):
        raise Problem("模型选项无效。")
    if not isinstance(text, str):
        raise Problem("输入须为文本。")
    try:
        attachments = decode_attachments(files)
        text.encode("utf-8")
    except AttachmentError as exc:
        raise Problem(str(exc)) from None
    except UnicodeError:
        raise Problem("输入文本编码无效。") from None
    # Reject an empty/whitespace-only turn without changing ordinary text.
    if not text.strip():
        raise Problem("请先输入消息；附件不会单独发送。" if attachments else "请先输入消息。")
    return text, attachments, text, model


def parse_native_slash(text, skill=None):
    # A leading-space literal stays literal unless the user explicitly chose Skill execution.
    line = text.lstrip(" \t\r\n\u00a0\u3000") if skill else text
    match = _SLASH_TOKEN.match(line)
    return (match[1].lower(), line) if match else None


def cli_stdin(prompt, slash=None, blocks=(), user_id=None):
    if slash is None and not blocks:
        return prompt.encode("utf-8")
    # On resume, text input (or a JSON string content field) can be joined to
    # pending local-command output before the CLI looks for the leading slash.
    # A native text block keeps the new command separate even after /compact.
    return (json.dumps({
        "type": "user", "session_id": "", "parent_tool_use_id": None,
        **({"uuid": user_id} if user_id else {}),
        "message": {"role": "user", "content": [{"type": "text", "text": prompt}, *blocks]},
    }, ensure_ascii=False) + "\n").encode("utf-8")


def cli_env():
    # Honor the user's CLI environment, including its own retry and resume defaults.
    return os.environ.copy()


def cli_args(cmd, native_id, resumed, model, effort="auto", project=False, fork=None, *, slash=None, access="manual", native_access="manual", literal_slash=False, attachment_dir=None, stream_features=()):
    # CLI --fork-session is paired with a fixed assistant UUID from its own
    # stdout. Never resume a branch from a moving source or fall back to text.
    source, anchor = fork if fork else (native_id, None)
    return (
        [
            *cmd,
            "--print",
            "--verbose",
            "--input-format",
            "stream-json", "--output-format", "stream-json", "--include-partial-messages",
            "--permission-mode", native_access, "--permission-prompt-tool", "stdio",
            "--resume" if resumed or fork else "--session-id",
            source,
        ]
        + [flag for flag in ("--forward-subagent-text", "--include-hook-events", "--replay-user-messages") if flag in stream_features]
        + (["--add-dir", str(attachment_dir)] if attachment_dir else [])
        # An explicitly escaped command must reach the model as literal text, never execute as a command.
        + (["--disable-slash-commands"] if literal_slash else [])
        + (["--no-session-persistence"] if slash == "context" else [])
        + (["--fork-session", "--session-id", native_id, "--resume-session-at", anchor] if fork else [])
        + ([] if model == "default" else ["--model", model])
        + ([] if effort == "auto" else ["--effort", effort])
    )


class Transcript:
    def __init__(self, access="manual", capture_images=None):
        self.access = access
        self.meter = Meter()
        self.activity = Activity(capture_images)
        self.parts = OrderedDict()
        self.child_parts = OrderedDict()
        self.current = "_"
        self.result = None
        self.error = ""
        self.model = ""
        self.sid = None
        self.init_sid = None
        self.anchor = None
        self.tools = {}
        self.native_commands = set()
        self.manual_compact = False
        self.result_count = 0

    def feed(self, item):
        if not isinstance(item, dict):
            return
        self.activity.feed(item)
        self.meter.observe(item)
        typ = item.get("type")
        event = item.get("event") if isinstance(item.get("event"), dict) else {}
        msg = item.get("message") if isinstance(item.get("message"), dict) else {}
        if typ == "system" and item.get("subtype") == "init":
            self.init_sid = item.get("session_id")
            self.model = str(item.get("model", ""))[:100]
            available = item.get("slash_commands")
            if isinstance(available, list):
                self.native_commands.update(n for n in available if isinstance(n, str) and n in NATIVE_SLASH)
        elif typ == "system" and item.get("subtype") == "compact_boundary":
            meta = item.get("compact_metadata")
            if isinstance(meta, dict) and meta.get("trigger") == "manual":
                self.manual_compact = True
        elif typ == "stream_event":
            if item.get("parent_tool_use_id") is not None:
                return  # Child progress belongs to the activity timeline.
            e = event.get("type")
            i = event.get("index", 0)
            if e == "message_start":
                self.current = event.get("message", {}).get("id") or "_"
            if (
                e == "content_block_start"
                and event.get("content_block", {}).get("type") == "text"
            ):
                self.parts.setdefault(self.current, {})[i] = event["content_block"].get(
                    "text", ""
                )
            if (
                e == "content_block_delta"
                and event.get("delta", {}).get("type") == "text_delta"
            ):
                b = self.parts.setdefault(self.current, {})
                b[i] = b.get(i, "") + event["delta"].get("text", "")
        elif typ == "assistant":
            if item.get("error"):
                if item.get("parent_tool_use_id") is not None:
                    return
                details = [b.get("text", "") for b in msg.get("content") or []
                           if isinstance(b, dict) and isinstance(b.get("text"), str)]
                self.error = clean("\n".join([str(item["error"]), *details]), 2400)
                return
            key = msg.get("id") or self.current
            if item.get("parent_tool_use_id") is None:
                actual_model = msg.get("model")
                if isinstance(actual_model, str) and model_id(actual_model):
                    self.model = actual_model
                names = [b.get("name") for b in (msg.get("content") or []) if isinstance(b, dict) and b.get("type") == "tool_use"]
                self.tools[key] = [n for n in names if isinstance(n, str) and
                                   TOOL_NAME.fullmatch(n)]
            blocks = {
                i: b["text"]
                for i, b in enumerate(msg.get("content") or [])
                if isinstance(b, dict) and b.get("type") == "text" and isinstance(b.get("text"), str)
            }
            if blocks:
                if item.get("parent_tool_use_id") is not None:
                    self.child_parts[key] = blocks
                    return
                self.parts[key] = blocks
                anchor = item.get("uuid")
                if item.get("parent_tool_use_id") is None and isinstance(anchor, str) and re.fullmatch(
                    r"[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}", anchor, re.I
                ):
                    self.anchor = anchor.lower()
        elif typ == "result":
            self.result_count += 1
            self.result = item
            self.sid = item.get("session_id")
            if item.get("is_error") or item.get("subtype") != "success":
                why = str(
                    item.get("result")
                    or item.get("errors")
                    or (item.get("subtype") if item.get("subtype") != "success" else "")
                    or "error"
                )
                self.error = clean("\n".join(dict.fromkeys(filter(None, [self.error, why]))), 3000)
            elif not self.text and isinstance(item.get("result"), str):
                self.parts["_"] = {0: item["result"]}

    def forked_skill(self):
        return bool(self.child_parts and self.result and self.result.get("num_turns") == 0)

    def skill_text(self):
        return "\n\n".join(text for blocks in self.child_parts.values() for text in blocks.values() if text)

    def slash_result(self, name):
        """Interpret only confirmed CLI output, never a regular model reply."""
        result = self.result or {}
        value = result.get("result")
        # A CLI can exit 0 with "Unknown command" or even send a normal prompt
        # when dispatch fails. Never present that as a succeeded command.
        if name not in self.native_commands or result.get("num_turns") != 0:
            return "", "Claude Code 未确认执行此命令。"
        if name == "context" and isinstance(value, str) and value.startswith("## Context Usage\n"):
            return value.rstrip(), ""
        if name == "compact":
            if self.manual_compact:
                return "Claude Code 已压缩当前会话的上下文。墨港中的历史记录未删除。", ""
            if "not enough messages to compact" in self.text.lower() or "no messages to compact" in self.text.lower():
                return "", "当前上下文太短，Claude Code 没有压缩。继续对话后可再试。"
            return "", "Claude Code 没有确认压缩完成。"
        return "", "Claude Code 没有返回上下文报告。"

    @property
    def metadata(self):
        # Never persist raw frames or executable HTML; the timeline is redacted and bounded.
        out = self.meter.snapshot()
        out["activity"] = self.activity.snapshot()
        if model_id(self.model):
            out["model"] = self.model
        if self.meter.init_model:
            out["cliModel"] = self.meter.init_model
        tools = [n for names in self.tools.values() for n in names][:120]
        if tools:
            out["tools"] = tools
        return out

    @property
    def text(self):
        return "\n\n".join(
            x for b in self.parts.values() for _, x in sorted(b.items()) if x
        )


def explain_error(s, code=None):
    s = s.lower()
    if "claude_client_not_allowed" in s or "only allows authorized claude code clients" in s:
        return "当前供应商分组只允许交互式 Claude Code，直接调用方式被拒；请使用原生终端方式。"
    if rate_limited(s):
        return "上游限流，请稍后手动重试。"
    if ("bypasspermissions" in s or "--dangerously-skip-permissions" in s) and any(
        marker in s for marker in ("cannot", "not allowed", "disabled", "not permitted", "sudo", "root")
    ):
        return "Claude Code 未允许完全访问。请切到「手动审批」重试。"
    if "403" in s or "forbidden" in s:
        return "当前供应商拒绝了这次请求。请查看 CLI 返回的具体原因。"
    if any(
        x in s
        for x in (
            "401",
            "authentication",
            "invalid api key",
            "unauthorized",
            "not logged in",
        )
    ):
        return "认证没有通过。请在 Claude Code 中检查当前账号或供应商配置，再重新发送。"
    if any(
        x in s
        for x in (
            "429",
            "rate_limit",
            "overloaded",
            "quota",
            "credit",
            "balance",
            "insufficient",
            "concurren",
            "402",
        )
    ):
        return "服务商提示限流、并发或额度不足。请查看当前服务商的用量与余额。"
    if "no conversation found" in s or "session not found" in s:
        return (
            "CLI 找不到原生会话记录（可能已清理）。请新建对话；工作台内的历史仍可导出。"
        )
    if "effort" in s or "adaptive thinking" in s:
        return "模型或服务商未接受所选思考深度。请改为「自动」或更换模型。"
    if "model" in s and (
        "not found" in s or "not support" in s or "unavailable" in s or "404" in s
    ):
        return "当前订阅可能不支持这个模型，请切回「跟随 CLI」重试。"
    if any(x in s for x in ("invalid_request", "bad request", "api error: 400", "status code 400")):
        return "服务商拒绝了本轮请求。请检查当前模型与工具权限是否受供应商支持。"
    if any(
        x in s
        for x in (
            "connect",
            "timed out",
            "timeout",
            "econn",
            "network",
            "502",
            "503",
            "504",
        )
    ):
        return "CLI 无法连接服务商。请检查网络、本机代理或 CC Switch 后再试。"
    return "Claude Code 没有完成本轮。请重新检测连接。" + (
        f"（退出码 {code}）" if code not in (0, None) else ""
    )


def kill_owned(p):
    if p is None or p.poll() is not None:
        return
    try:
        if WIN:
            path = (
                Path(os.getenv("SystemRoot", r"C:\Windows"))
                / "System32"
                / "taskkill.exe"
            )
            subprocess.run(
                [str(path), "/PID", str(p.pid), "/T", "/F"],
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                timeout=5,
                creationflags=HIDDEN,
            )
        else:
            os.killpg(p.pid, signal.SIGKILL)
    except (OSError, subprocess.SubprocessError):
        pass
    if p.poll() is None:
        try:
            p.kill()
        except OSError:
            pass


class ProcessTree:
    """Manage only the process started for this turn, including background agents."""
    def __init__(self, proc):
        self.proc = proc
        self.lock = threading.Lock()
        self.job = None
        if WIN:
            import ctypes
            from ctypes import wintypes
            kernel = ctypes.WinDLL('kernel32', use_last_error=True)
            kernel.CreateJobObjectW.argtypes = [ctypes.c_void_p, wintypes.LPCWSTR]
            kernel.CreateJobObjectW.restype = wintypes.HANDLE
            kernel.AssignProcessToJobObject.argtypes = [wintypes.HANDLE, wintypes.HANDLE]
            kernel.TerminateJobObject.argtypes = [wintypes.HANDLE, wintypes.UINT]
            kernel.CloseHandle.argtypes = [wintypes.HANDLE]
            handle = kernel.CreateJobObjectW(None, None)
            if handle:
                if kernel.AssignProcessToJobObject(handle, int(proc._handle)):
                    self.job = handle
                    self.kernel = kernel
                else:
                    kernel.CloseHandle(handle)

    def terminate(self):
        with self.lock:
            if self.job and self.kernel.TerminateJobObject(self.job, 1):
                return
            if not WIN:
                try:
                    os.killpg(self.proc.pid, signal.SIGKILL)
                    return
                except OSError:
                    pass
            kill_owned(self.proc)

    def close(self):
        with self.lock:
            if self.job:
                self.kernel.CloseHandle(self.job)
                self.job = None
