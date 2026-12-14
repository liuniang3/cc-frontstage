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
    tool("codex_create", "请求新建 Codex 会话，用户在工作区确认后才创建。创建成功后工作区会发送回报，也可用 codex_status 查会话 ID；同一意图复用 requestId。",
         {k: STR for k in ("title", "project", "model", "effort", "requestId")}),
    tool("codex_link", "申请关联已有 Codex 会话，用户确认后关联；默认只读。",
         {"thread": STR, "title": STR}, ["thread"]),
    tool("codex_send", "给已关联且由工作区持有写入权的会话发送原文；空闲开启新回合，运行中补充到现有回合。同一意图复用 requestId；queued/unknown 不等于已送达，不要自动重发。",
         {"thread": STR, "message": STR, "requestId": STR}, ["thread", "message"]),
    tool("codex_interrupt", "中断工作区正在运行的已关联 Codex 会话。",
         {"thread": STR, "requestId": STR}, ["thread"]),
    tool("codex_read", "按 seq 游标增量取公开摘要，full 含面板历史；命令输出默认省略。",
         {"thread": STR, "since": INT, "level": {"enum": ["digest", "full"]}, "includeOutputs": BOOL}, ["thread"]),
    tool("codex_watch", "设置 final / manual / checkpoint:20m / watch:关键词。",
         {"thread": STR, "policy": STR}, ["thread", "policy"]),
    tool("codex_open", "使用公开会话链接在 Codex 桌面端打开，不转移写入权。", {"thread": STR}),
    tool("codex_status", "查看当前会话关联、等待用户的事项及回执；不阻塞、不代用户批准或答题。", {}),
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
