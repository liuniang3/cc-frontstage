"""Public desktop transcript projection. Never retain raw rollout records or model reasoning."""

import hashlib
import json
import re
from uuid import UUID

from engine import Problem

KINDS = {
    "turn_started": 0,
    "commentary": 1,
    "reasoning_summary": 1,
    "plan": 1,
    "command": 0,
    "file_change": 0,
    "web_search": 0,
    "token_usage": 0,
    "context": 0,
    "needs_attention": 2,
    "final_answer": 1,
    "turn_completed": 2,
    "turn_failed": 2,
    "turn_interrupted": 2,
    "stalled": 2,
}
LABELS = dict(
    turn_started="已开始",
    commentary="阶段说明",
    reasoning_summary="公开摘要",
    plan="计划",
    command="命令",
    file_change="文件变更",
    web_search="搜索",
    token_usage="用量",
    context="运行设置",
    needs_attention="需要处理",
    final_answer="最终回复",
    turn_completed="已完成",
    turn_failed="出错",
    turn_interrupted="已中止",
    stalled="暂时无进展",
)
# Only display public summaries and short previews. Never show secret-bearing shell input or output.
SENSITIVE = re.compile(
    r"(?i)-----BEGIN [A-Z ]*PRIVATE KEY-----|\b(?:Bearer|Basic)\s+\S+|\b(?:gh[pousr]_|github_pat_|sk-[\w-]{8}|AKIA[0-9A-Z]{12})|(?:[?&]|\b)(?:[^\s=:]{0,40}(?:token|password|api[_-]?key|secret)|authorization|cookie)\s*[=:]|(?:\.credentials(?:\.json)?|[/\\]auth\.json)\b|https?://[^\s/]+:[^\s/@]+@"
)


def tidy(value, limit=1400):
    if not isinstance(value, str):
        return ""
    if SENSITIVE.search(value):
        return "［含敏感字段，已省略］"
    return "".join(ch for ch in value if ch in "\n\t" or ord(ch) >= 32)[:limit]


def ident(value):
    try:
        return str(
            UUID(str(value).strip().removeprefix("codex://threads/").rstrip("/"))
        )
    except (ValueError, TypeError):
        raise Problem("请输入 Codex 会话链接或 ID。") from None


def summary(value):
    if isinstance(value, str):
        return tidy(value)
    if not isinstance(value, list):
        return ""
    return tidy(
        "\n".join(
            tidy(x if isinstance(x, str) else x.get("text"))
            for x in value
            if isinstance(x, str)
            or isinstance(x, dict)
            and x.get("type", "summary_text") == "summary_text"
        )
    )


def public_event(row, *, public_view=False):
    """Explicit projection, never fall back to serializing unknown payloads, tools or response_items."""
    if not isinstance(row, dict) or not isinstance(p := row.get("payload"), dict):
        return
    k = row.get("type")
    t = p.get("type")
    turn = tidy(p.get("turn_id") or p.get("turnId"), 120)
    d = {}
    text = ""
    item = {}
    tier = None
    if k == "turn_context":
        kind = "context"
        d = {
            a: tidy(p.get(b), 96) for a, b in [("model", "model"), ("effort", "effort")]
        }
        text = " · ".join(filter(None, d.values()))
    elif k != "event_msg":
        return
    elif t == "item_completed":
        item = p.get("item") or {}
        typ = item.get("type") if isinstance(item, dict) else None
        if typ in ("AgentMessage", "agentMessage"):
            phase = item.get("phase")
            kind = {"commentary": "commentary", "final_answer": "final_answer"}.get(
                phase
            )
            if not kind:
                return
            content = item.get("content")
            text = tidy(item.get("text")) or (
                tidy(
                    "".join(
                        tidy(b.get("text"))
                        for b in content
                        if isinstance(b, dict)
                        and b.get("type") in ("Text", "text", "output_text")
                    )
                )
                if isinstance(content, list)
                else ""
            )
        elif typ in ("Reasoning", "reasoning"):
            # A raw model trace is not a user-facing summary. Accept only summaries that
            # the desktop UI explicitly exposes (or marks public); never infer visibility.
            if not public_view and item.get("visibility") not in (
                "public",
                "user_visible",
            ):
                return
            kind = "reasoning_summary"
            text = summary(item.get("summary_text"))
            if not text:
                return
        elif typ in ("CommandExecution", "commandExecution"):
            kind = "command"
            command = item.get("command")
            command = (
                " ".join(map(str, command)) if isinstance(command, list) else command
            )
            text = tidy(command, 450)
            code = item.get("exit_code", item.get("exitCode"))
            duration = item.get("duration_ms", item.get("durationMs"))
            duration = (
                duration
                if duration is not None
                else (
                    item["duration"].get("secs", 0) * 1000
                    + item["duration"].get("nanos", 0) // 10**6
                    if isinstance(item.get("duration"), dict)
                    else None
                )
            )
            d = {
                k: v
                for k, v in [("exit", code), ("durationMs", duration)]
                if type(v) in (int, float)
            }
            d["output"] = tidy(
                item.get("aggregated_output")
                or item.get("aggregatedOutput")
                or item.get("output"),
                850,
            )
            tier = 1 if type(code) == int and code != 0 else 0
        elif typ in ("Plan", "plan"):
            kind = "plan"
            text = (
                tidy(item.get("text"))
                or "\n".join(
                    tidy(x.get("step"), 200)
                    for x in (item.get("plan") or [])
                    if isinstance(x, dict)
                )[:1400]
            )
        elif typ in ("FileChange", "fileChange"):
            kind = "file_change"
            text = ", ".join(
                tidy(x.get("path"), 240)
                for x in (item.get("changes") or [])
                if isinstance(x, dict)
            )[:700]
        elif typ in ("WebSearch", "webSearch"):
            kind = "web_search"
            text = tidy(item.get("query"), 350)
        else:
            return
    elif t == "token_count":
        kind = "token_usage"
        info = p.get("info") or {}
        u = info.get("total_token_usage") or {}
        d = {
            k: v
            for k, v in u.items()
            if k
            in ("input_tokens", "output_tokens", "cached_input_tokens", "total_tokens")
            and type(v) == int
        }
        text = str(d.get("total_tokens", ""))
    else:
        kind = {
            "task_started": "turn_started",
            "task_complete": "turn_completed",
            "turn_aborted": "turn_interrupted",
            "turn_failed": "turn_failed",
            "error": "turn_failed",
            "request_user_input": "needs_attention",
            "exec_approval_request": "needs_attention",
            "apply_patch_approval_request": "needs_attention",
        }.get(t)
        if not kind:
            return
        text = tidy(
            p.get("last_agent_message")
            if kind == "turn_completed"
            else p.get("message")
            if kind == "turn_failed"
            else ""
        )
    event = {
        "kind": kind,
        "tier": KINDS[kind] if tier is None else tier,
        "title": LABELS[kind],
        "text": text,
        "data": d,
        "turn": turn,
        "ts": tidy(row.get("timestamp"), 60),
    }
    key = (
        (kind, turn)
        if turn
        and kind
        in ("turn_started", "turn_completed", "turn_interrupted", "turn_failed")
        else [kind, turn, item.get("id") or (event["ts"], text, d)]
    )
    event["key"] = hashlib.sha256(
        json.dumps(key, ensure_ascii=False, sort_keys=True).encode()
    ).hexdigest()
    return event


def desktop_meta(path, tid, *, managed=False):
    try:
        with path.open("rb") as f:
            first = json.loads(f.readline(256 * 1024))
        p = first.get("payload", {})
        return (
            first.get("type") == "session_meta"
            and p.get("id") == tid
            and (p.get("originator") == "Codex Desktop" and p.get("source") == "vscode"
                 or managed and p.get("originator") == "cc_frontstage")
        )
    except (OSError, ValueError, AttributeError):
        return False


def locate(home, tid, *, managed=False):
    tid = ident(tid)
    root = home / "sessions"
    for p in root.glob(f"*/*/*/rollout-*-{tid}.jsonl"):
        if (
            p.is_file()
            and p.resolve().is_relative_to(root.resolve())
            and desktop_meta(p, tid, managed=managed)
        ):
            return p


def tail(path, offset, initial=512 * 1024, budget=1024 * 1024):
    """Commit only complete lines. Skip giant opaque lines without decoding/storing their bodies."""
    rows = []
    end = path.stat().st_size
    with path.open("rb") as f:
        if offset is None or offset > end:
            n = max(0, end - initial)
            f.seek(n)
            if n:  # start on a line boundary without materializing a huge partial line
                while (part := f.readline(65536)) and not part.endswith(b"\n"):
                    pass
            offset = f.tell()
        f.seek(offset)
        stop = min(end, offset + budget)
        while f.tell() < stop:
            line = f.readline(1024 * 1024)
            partial = not line.endswith(b"\n")
            if partial and len(line) == 1024 * 1024:
                while (chunk := f.readline(65536)) and not chunk.endswith(b"\n"):
                    pass
                if chunk.endswith(b"\n"):
                    offset = f.tell()
                    continue
            if partial:
                break
            offset = f.tell()
            # response_item may contain private reasoning, tools, or attachments; never parse it.
            if not re.search(rb'"type"\s*:\s*"(?:event_msg|turn_context)"', line[:192]):
                continue
            try:
                e = public_event(json.loads(line))
            except (ValueError, TypeError, AttributeError):
                continue
            if e:
                rows.append(e)
    return offset, rows
