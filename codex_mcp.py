"""Stdio MCP facade. The config is a per-chat Frontstage capability, not a provider credential."""

import ctypes
import json
import os
import sys
from pathlib import Path
from urllib import request
from urllib.parse import urlsplit

from app_version import VERSION

STR = {"type": "string"}
INT = {"type": "integer"}
BOOL = {"type": "boolean"}


def tool(name, description, properties, required=()):
    return {
        "name": name,
        "description": description,
        "inputSchema": {
            "type": "object",
            "properties": properties,
            "required": list(required),
        },
    }


TOOLS = [
    tool("codex_threads", "查找已关联会话和 Codex 桌面会话标题。", {"query": STR}),
    tool("codex_create", "在已存在的绝对项目目录新建并关联 Codex 会话。自主管理开启时直接返回 thread，否则等待用户确认。相同意图复用 requestId。",
         {k: STR for k in ("title", "project", "model", "effort", "requestId")}, ["project"]),
    tool("codex_link", "用 codex://threads/<id> 或 ID 关联会话，默认只读。未开启自主管理时等待用户确认。",
         {"thread": STR, "title": STR}, ["thread"]),
    tool("codex_unlink", "取消本聊天与 Codex 会话的关联，保留原生历史。", {"thread": STR}, ["thread"]),
    tool("codex_settings", "修改关联会话下一轮的模型、思考深度或模式。default 恢复默认。仅在用户已确认完全访问时可更改沙箱和审批策略，不能代批。",
         {"thread": STR, "model": STR, "effort": STR, "mode": {"enum": ["default", "plan"]},
          "sandbox": {"enum": ["default", "read-only", "workspace-write", "danger-full-access"]},
          "approval": {"enum": ["default", "untrusted", "on-request", "never"]}}, ["thread"]),
    tool("codex_takeover", "尝试取得桌面会话写入权。active 表示桌面正忙，waiting 表示等待释放，acquired 表示接管完成。cancel=true 取消等待。",
         {"thread": STR, "cancel": BOOL}, ["thread"]),
    tool("codex_force_takeover", "仅在用户单独授权且普通接管仍在等待时使用。关闭整个 Codex 桌面端，中断所有桌面任务，可能丢失草稿。必须说明原因。",
         {"thread": STR, "reason": STR}, ["thread", "reason"]),
    tool("codex_handoff", "等本轮结束后释放写入权，在 Codex 桌面端打开会话，工作台转为只读。", {"thread": STR}, ["thread"]),
    tool("codex_send", "给已关联且由工作区持有写入权的会话发送原文；空闲开启新回合，运行中补充到现有回合。同一意图复用 requestId；queued/unknown 不等于已送达，不要自动重发。",
         {"thread": STR, "message": STR, "requestId": STR}, ["thread", "message"]),
    tool("codex_interrupt", "中断工作区正在运行的已关联 Codex 会话。",
         {"thread": STR, "requestId": STR}, ["thread"]),
    tool("codex_read", "按 seq 游标增量取公开摘要，full 含面板历史；命令输出默认省略。",
         {"thread": STR, "since": INT, "level": {"enum": ["digest", "full"]}, "includeOutputs": BOOL}, ["thread"]),
    tool("codex_watch", "设置 final / manual / checkpoint:20m / watch:关键词。",
         {"thread": STR, "policy": STR}, ["thread", "policy"]),
    tool("codex_open", "通过公开链接启动 Codex 桌面端或打开已关联会话，不转移写入权。", {"thread": STR}),
    tool("codex_status", "查看当前聊天的自主管理与强制接管授权、会话关联、等待用户的事项及回执；不阻塞、不代用户批准或答题。", {}),
]


def streams():
    if sys.stdin and sys.stdout:
        return sys.stdin.buffer, sys.stdout.buffer
    import msvcrt
    from ctypes import wintypes as w

    dll = ctypes.WinDLL("kernel32", use_last_error=True)
    dll.GetStdHandle.argtypes = [w.DWORD]
    dll.GetStdHandle.restype = w.HANDLE
    return tuple(
        os.fdopen(
            msvcrt.open_osfhandle(dll.GetStdHandle(num), os.O_BINARY | mode),
            way,
            buffering=0,
        )
        for num, mode, way in ((-10, os.O_RDONLY, "rb"), (-11, os.O_WRONLY, "wb"))
    )


def serve(path):
    cfg = json.loads(Path(path).read_bytes())
    url = cfg["url"]
    u = urlsplit(url)
    if (
        u.scheme != "http"
        or u.hostname != "127.0.0.1"
        or not u.port
        or not u.path.startswith("/frontstage/codex/")
    ):
        return 2

    def call(name, args):
        req = request.Request(
            url,
            data=json.dumps(
                {"name": name, "arguments": args}, ensure_ascii=False
            ).encode(),
            headers={
                "Authorization": "Bearer " + cfg["cap"],
                "Content-Type": "application/json",
            },
        )
        # No redirects or system proxy for this process-local capability.
        import http.client

        c = http.client.HTTPConnection("127.0.0.1", u.port, timeout=25)
        try:
            c.request("POST", u.path, req.data, dict(req.header_items()))
            r = c.getresponse()
            result = json.load(r)
            if r.status != 200:
                raise ValueError(result.get("error", "工作台未连接。"))
            return result
        finally:
            c.close()

    return run(*streams(), call, TOOLS)


def run(stdin, stdout, call, tools):
    names = {t["name"] for t in tools}

    def emit(rid, **body):
        raw = json.dumps({"jsonrpc": "2.0", "id": rid, **body}, ensure_ascii=False)
        stdout.write((raw + "\n").encode())
        stdout.flush()

    for line in stdin:
        try:
            item = json.loads(line)
            rid, method, params = item.get("id"), item.get("method"), item.get("params") or {}
        except (ValueError, AttributeError):
            continue
        if rid is None:
            continue
        if method == "initialize":
            supported = ("2024-11-05", "2025-03-26", "2025-06-18", "2025-11-25")
            version = params.get("protocolVersion")
            emit(rid, result={"protocolVersion": version if version in supported else supported[-1],
                              "capabilities": {"tools": {}},
                              "serverInfo": {"name": "frontstage-codex", "version": VERSION}})
        elif method == "ping":
            emit(rid, result={})
        elif method == "tools/list":
            emit(rid, result={"tools": tools})
        elif method == "tools/call" and params.get("name") in names:
            try:
                value = call(params["name"], params.get("arguments") or {})
                reply = {"content": [{"type": "text", "text": json.dumps(value, ensure_ascii=False)}]}
            except (ValueError, OSError) as exc:
                message = str(exc) if isinstance(exc, ValueError) else "工作台未连接。"
                reply = {"isError": True, "content": [{"type": "text", "text": message}]}
            emit(rid, result=reply)
        else:
            emit(rid, error={"code": -32601, "message": "Method not found"})
    return 0
