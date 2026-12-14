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
    turn_completed="本轮结束",
    turn_failed="出错",
    turn_interrupted="已中止",
    stalled="暂时无进展",
)
BOUNDARIES = {
    "task_started": "turn_started",
    "turn_started": "turn_started",
    "task_complete": "turn_completed",
    "turn_completed": "turn_completed",
    "turn_aborted": "turn_interrupted",
    "turn_failed": "turn_failed",
    "error": "turn_failed",
    "request_user_input": "needs_attention",
    "exec_approval_request": "needs_attention",
    "apply_patch_approval_request": "needs_attention",
}
STATES = {
    "turn_started": "running", "turn_completed": "completed", "turn_failed": "failed",
    "turn_interrupted": "interrupted", "stalled": "stalled", "needs_attention": "waiting",
}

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
    if k == "turn_context" or (k == "event_msg" and t == "thread_settings_applied"):
        kind = "context"
        settings = p if k == "turn_context" else p.get("thread_settings") or {}
        d = {"model": tidy(settings.get("model"), 96),
             "effort": tidy(settings.get("reasoning_effort") or settings.get("effort"), 96)}
        if not any(d.values()):
            return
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
            if isinstance(content, list):
                content = "".join(
                    b["text"] for b in content if isinstance(b, dict)
                    and b.get("type") in ("Text", "text", "output_text")
                    and isinstance(b.get("text"), str)
                )
            # These are public replies, not tool previews. Keep Markdown intact.
            text = tidy(item.get("text") or content, None)
            if not text:
                return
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
        names = {"input_tokens": "inputTokens", "output_tokens": "outputTokens",
                 "cached_input_tokens": "cachedInputTokens", "total_tokens": "totalTokens",
                 "reasoning_output_tokens": "reasoningOutputTokens"}
        for part in ("last", "total"):
            raw = info.get(part + "_token_usage") or {}
            d[part] = {dst: raw[src] for src, dst in names.items() if type(raw.get(src)) is int}
        if not d["last"]:
            return  # A rate-limit-only notification must not clear the last real sample.
        if type(info.get("model_context_window")) is int:
            d["modelContextWindow"] = info["model_context_window"]
    else:
        kind = BOUNDARIES.get(t)
        if not kind:
            return
        duration = p.get("duration_ms", p.get("durationMs"))
        if kind == "turn_completed" and type(duration) is int:
            d["durationMs"] = duration
        if kind == "turn_completed":
            text = tidy(p.get("last_agent_message"), None)
        elif kind == "turn_failed":
            text = tidy(p.get("message"))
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


def reverse_lines(path, end=None, block=64 * 1024):
    """Complete JSONL records, newest first. Skip a partial EOF and oversized opaque rows."""
    with path.open("rb") as f:
        pos = path.stat().st_size if end is None else end
        carry = None  # No terminating newline yet.
        while pos:
            n = min(pos, block)
            pos -= n
            f.seek(pos)
            parts = f.read(n).split(b"\n")
            for i in range(len(parts) - 1, -1, -1):
                if carry is not None:
                    carry = parts[i] + carry if len(parts[i]) + len(carry) <= 1024 * 1024 else None
                if i or not pos:
                    if carry:
                        yield carry
                    carry = b""


def status_fields(event):
    d = event["data"]
    if event["kind"] == "context":
        return {k: v for k, v in d.items() if v}
    if event["kind"] == "token_usage":
        return {"usage": json.dumps(d), "tokens": d["total"].get("totalTokens", 0)}
    return {}


ROW_TYPES = re.compile(rb'"type"\s*:\s*"(\w+)"')
STATUS_FIELDS = {"turn_context": "model", "thread_settings_applied": "model", "token_count": "usage",
                 **dict.fromkeys(BOUNDARIES, "state")}


def desktop_snapshot(path, end):
    """Backfill status only. Each field uses its newest record, not the last 512 KiB."""
    fields = {}
    for line in reverse_lines(path, end):
        # Skip response_item, message and tool bodies before decoding JSON.
        types = ROW_TYPES.findall(line[:256])
        if not types or types[0] not in (b"turn_context", b"event_msg"):
            continue
        kind = types[1] if types[0] == b"event_msg" and len(types) > 1 else types[0]
        field = STATUS_FIELDS.get(kind.decode("ascii"))
        if not field or field in fields:
            continue
        try:
            e = public_event(json.loads(line))
        except (ValueError, TypeError, AttributeError):
            continue
        if not e:
            continue
        if e["kind"] in STATES:
            fields.update(state=STATES[e["kind"]], turn=e["turn"])
        else:
            fields.update(status_fields(e))
        if "model" in fields and "state" in fields and "usage" in fields:
            break
    return fields


def rollout_event(line):
    # Never decode response_item (private reasoning, tools, attachments).
    types = ROW_TYPES.findall(line[:256])
    if types and types[0] in (b"event_msg", b"turn_context"):
        try:
            return public_event(json.loads(line))
        except (ValueError, TypeError, AttributeError):
            pass


def turn_prefix(path, start, rows):
    """A large tool result may push the start of the current turn out of the initial tail."""
    if not start or any(e["kind"] == "turn_started" for e in rows):
        return []
    turn = next((e["turn"] for e in rows if e["turn"]), "")
    prefix = []
    for line in reverse_lines(path, start):
        types = ROW_TYPES.findall(line[:256])
        if not types or types[0] != b"event_msg" or len(types) < 2:
            continue
        if types[1] != b"item_completed" and types[1].decode("ascii") not in BOUNDARIES:
            continue
        e = rollout_event(line)
        if not e:
            continue
        if turn and e["turn"] and e["turn"] != turn:
            break
        if e["kind"] in ("turn_completed", "turn_interrupted", "turn_failed") and (prefix or turn):
            break
        turn = turn or e["turn"]
        prefix.append(e)
        if e["kind"] == "turn_started":
            break
    return prefix[::-1]


def tail(path, offset, initial=512 * 1024, budget=1024 * 1024):
    """Commit only complete lines. Skip giant opaque lines without decoding/storing their bodies."""
    rows = []
    end = path.stat().st_size
    first = offset is None or offset > end
    with path.open("rb") as f:
        if first:
            n = max(0, end - initial)
            f.seek(max(0, n - 1))
            if n:  # start on a line boundary without materializing a huge partial line
                while (part := f.readline(65536)) and not part.endswith(b"\n"):
                    pass
            offset = f.tell()
        start = offset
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
            if e := rollout_event(line):
                rows.append(e)
    if first:
        rows = turn_prefix(path, start, rows) + rows
    return offset, rows
