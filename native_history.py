"""Read only direct native JSONL transcripts for one registered working directory."""

import json
import os
import re
import stat
from bisect import bisect_right
from datetime import datetime
from functools import lru_cache
from pathlib import Path
from activity import ident, question_receipt
from attachments import MAX_TURN_BODY
from metrics import Meter, totals, model_id, number

UUID = re.compile(r"[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}", re.I)
LINE_LIMIT = 2 * 1024**2
MAX_FILE = 256 * 1024**2
MAX_VISIBLE = 12 * 1024**2
# A persisted user row can include inline attachments. This budget is separate
# from the small rows shown by native-history import.
RECOVERY_LINE_LIMIT = MAX_TURN_BODY + 2 * 1024**2
INTERNAL = (
    "<local-command-",
    "<command-name>",
    "<command-message>",
    "<system-reminder>",
    "<task-notification>",
    "<bash-input>",
    "<bash-stdout>",
)


def local_entry(p, mode):
    try:
        st = p.lstat()
        return mode(st.st_mode) and not (
            getattr(st, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT
        )
    except OSError:
        return False


def agent_paths(main):
    directory = main.with_suffix("") / "subagents"
    if local_entry(directory, stat.S_ISDIR):
        yield from (p for p in directory.glob("agent-*.jsonl") if local_entry(p, stat.S_ISREG))


def archived_agent_usage(path, sid, starts):
    """An imported branch keeps only meter samples, not child transcripts."""
    children = {}
    times = [start[0] for start in starts]
    for agent in agent_paths(path):
        first = 0
        try:
            with agent.open("rb") as f:
                while line := f.readline(LINE_LIMIT + 1):
                    if len(line) > LINE_LIMIT:
                        while line and not line.endswith(b"\n"):
                            line = f.readline(LINE_LIMIT)
                        continue
                    if not re.search(rb'"type"\s*:\s*"(?:assistant|user)"', line) or b'"api-request' in line:
                        continue
                    try:
                        row = json.loads(line)
                    except (ValueError, RecursionError):
                        continue
                    if not isinstance(row, dict) or row.get("sessionId") != sid:
                        continue
                    first = first or stamp(row.get("timestamp"))
                    i = bisect_right(times, first) - 1
                    if i < 0 or row.get("type") != "assistant" or row.get("isApiErrorMessage"):
                        continue
                    message = row.get("message")
                    if isinstance(message, dict):
                        children.setdefault(starts[i][1], []).append({k: message[k] for k in ("id", "model", "usage") if k in message})
        except OSError:
            continue
    return children


def config_home():
    return Path(os.environ.get("CLAUDE_CONFIG_DIR") or Path.home() / ".claude")


def long_path(p):
    # CLI/Bun writes extended-length paths even when Win32 long paths are disabled for Python.
    path = os.path.abspath(p)
    if os.name == "nt" and not path.startswith("\\\\?\\"):
        path = (
            ("\\\\?\\UNC\\" + path[2:]) if path.startswith("\\\\") else "\\\\?\\" + path
        )
    return Path(path)


def buckets(folder):
    root = long_path(config_home() / "projects")
    if not local_entry(root, stat.S_ISDIR):
        return []
    # JS non-unicode regexp replaces each UTF-16 code unit separately.
    key = re.sub(
        r"[^a-zA-Z0-9]",
        "-",
        str(folder).encode("utf-16-le").decode("utf-16-le", "surrogatepass"),
    )
    wide = "".join(
        "--" if ord(c) > 0xFFFF else c if c.isascii() and c.isalnum() else "-"
        for c in str(folder)
    )
    out = []
    for k in dict.fromkeys([key, wide]):
        if len(k) <= 200:
            candidates = [root / k]
        else:
            candidates = root.glob(
                k[:200] + "-*"
            )  # Bun/Node hash suffix differs, cwd is still verified.
        for p in candidates:
            if p not in out and local_entry(p, stat.S_ISDIR):
                out.append(p)
    return out


def stamp(value):
    try:
        dt = datetime.fromisoformat(value.replace("Z", "+00:00"))
        return int(dt.timestamp() * 1000) if dt.tzinfo else 0
    except (TypeError, AttributeError, ValueError, OverflowError, OSError):
        return 0


def visible(content):
    if isinstance(content, str):
        parts = [content]
    elif isinstance(content, list):
        parts = [
            b.get("text")
            for b in content
            if isinstance(b, dict) and b.get("type") == "text"
        ]
    else:
        return ""
    return "\n\n".join(
        x
        for x in parts
        if isinstance(x, str) and x.strip() and not x.lstrip().startswith(INTERNAL)
    )


def records(path, folder):
    """Return the latest main branch, with only the redacted question receipts from tool I/O."""
    sid = path.stem.lower()
    title = ""
    ledger = {}
    ledger_anchor = None
    windows = {}
    nodes = {}
    last = None
    chars = 0
    key = os.path.normcase(os.path.normpath(str(folder)))
    if path.stat().st_size > MAX_FILE:
        raise ValueError("oversize")
    with path.open("rb") as f:
        while line := f.readline(LINE_LIMIT + 1):
            if len(line) > LINE_LIMIT:
                # Large API debug blobs and base64 attachments are not UI messages.
                while line and not line.endswith(b"\n"):
                    line = f.readline(LINE_LIMIT)
                continue
            try:
                r = json.loads(line)
            except (ValueError, UnicodeError, RecursionError):
                if not line.endswith(b"\n"):
                    break  # concurrent writer
                raise ValueError("invalid record") from None
            if not isinstance(r, dict) or r.get("sessionId") != sid:
                continue
            typ = r.get("type")
            if (
                r.get("archived")
                or r.get("isArchived")
                or typ in ("archive", "archived")
            ):
                return None
            if typ == "cost-state":
                # A tool receipt can be the last parent, but the accounting
                # checkpoint is projected onto its assistant row.
                ledger_anchor = last
                parent, row = nodes.get(ledger_anchor, (None, None))
                if row and row[0] == "question" and parent in nodes:
                    ledger_anchor = parent
                models = r.get("modelUsage")
                windows = {k: v["contextWindow"] for k, v in models.items() if model_id(k) and isinstance(v, dict) and number(v.get("contextWindow"))} if isinstance(models, dict) and len(models) <= 128 else {}

                ledger = totals(
                    r.get("modelUsage"),
                    r.get("totalCostUSD"),
                    r.get("hasUnknownModelCost") is True,
                )
            if typ in ("custom-title", "ai-title"):
                v = r.get("customTitle") or (not title and r.get("aiTitle"))
                if isinstance(v, str):
                    title = " ".join(v.split())[:60]
            if r.get("isSidechain") or r.get("teamName") or r.get("parent_tool_use_id"):
                continue
            uid = r.get("uuid")
            parent = r.get("parentUuid")
            cwd = r.get("cwd")
            msg = r.get("message")
            if not isinstance(uid, str) or not UUID.fullmatch(uid):
                continue
            if parent is not None and (
                not isinstance(parent, str) or not UUID.fullmatch(parent)
            ):
                continue
            # Transparent nodes connect visible messages across tools/attachments/system entries.
            row = None
            if (
                typ in ("user", "assistant")
                and isinstance(msg, dict)
                and msg.get("role") == typ
            ):
                if (
                    not isinstance(cwd, str)
                    or not os.path.isabs(cwd)
                    or os.path.normcase(os.path.normpath(cwd)) != key
                ):
                    return None
                if not (
                    r.get("isMeta")
                    or r.get("isCompactSummary")
                    or r.get("isApiErrorMessage")
                    or r.get("isVisibleInTranscriptOnly")
                ):
                    text = visible(msg.get("content"))
                    if text:
                        chars += len(text)
                        if chars > MAX_VISIBLE:
                            raise ValueError("oversize text")
                    # Keep structured AskUserQuestion receipts, not raw tool results.
                    questions = question_receipt(r.get("toolUseResult")) if typ == "user" else []
                    if questions and any("answer" in q for q in questions):
                        row = ("question", "", uid, stamp(r.get("timestamp")), questions)
                    elif text or typ == "assistant":
                        # Tool-only assistant requests still contribute to the visible response.
                        row = (typ, text, uid, stamp(r.get("timestamp")),
                               {k: msg[k] for k in ("id", "model", "usage") if k in msg})
                    if text or row and row[0] == "question":
                        last = uid
            nodes[uid] = (parent, row)
            if len(nodes) > 100_000:
                raise ValueError("oversize branch")
    if not last:
        return None
    branch = []
    seen = set()
    while last in nodes and last not in seen:
        seen.add(last)
        last, row = nodes[last]
        if row:
            branch.append(row)
    branch.reverse()
    starts = sorted((when, uid) for role, _, uid, when, _ in branch if role == "user" and when)
    child_usage = archived_agent_usage(path, sid, starts) if starts else {}
    rows = []
    meter = Meter()
    answer, questions = [], []
    turn_start = None
    last_assistant = None

    def flush():
        if answer or questions and last_assistant:
            _, _, anchor, when, _ = answer[-1] if answer else last_assistant
            meta = meter.snapshot()
            meta["source"] = "native"
            if questions:
                meta["questionHistory"] = questions.copy()
            if turn_start and when and 0 < when - turn_start <= 86400000:
                meta["durationMs"] = when - turn_start  # recorded user -> main assistant wall time
            if meta.get("contextModel"):
                meta["model"] = meta["contextModel"]
            rows.append(
                (anchor, "assistant", "\n\n".join(r[1] for r in answer), when, meta)
            )
            answer.clear()
        questions.clear()

    for item in branch:
        role, text, uid, when, msg = item
        if role == "user":
            flush()
            meter = Meter()
            for sample in child_usage.get(uid, ()):
                meter.observe({"type": "assistant", "message": sample, "isSidechain": True})
            turn_start = when
            last_assistant = None
            rows.append((uid, role, text, when, {"source": "native"}))
        elif role == "question":
            questions.append({"id": uid, "questions": msg, "questionState": "answered"})
        else:
            last_assistant = item
            meter.observe({"type": "assistant", "message": msg})
            if text:
                answer.append(item)
    flush()
    if ledger:
        for row in reversed(rows):
            if row[1] == "assistant" and row[0] == ledger_anchor:
                row[4]["reportedTotals"] = ledger
                row[4].pop("unsettledUsage", None)
                if "costUsd" in ledger:
                    row[4].pop("estimatedCostUsd", None)
                    row[4].pop("estimateIncomplete", None)
                # Ledger is a latest-session snapshot, not evidence about earlier turns.
                model = row[4].get("contextModel")
                if model in windows and not any(key != model and key.removesuffix("[1m]") == model for key in windows):
                    row[4].update(contextWindow=windows[model], contextSource="cost-state")
                break
    if not any(r[1] == "user" for r in rows):
        return None
    title = (
        title
        or next((" ".join(r[2].split())[:48] for r in rows if r[1] == "user"), "")
        or "CLI 会话"
    )
    return title, rows


def archived_index(directory):
    path = directory / "sessions-index.json"
    if not local_entry(path, stat.S_ISREG):
        return set()
    if path.stat().st_size > 8 * 1024**2:
        raise ValueError("oversize session index")
    idx = json.loads(path.read_bytes())
    if not isinstance(idx, dict) or not isinstance(idx.get("entries", []), list):
        raise ValueError("invalid session index")
    return {
        r["sessionId"]
        for r in idx.get("entries", [])
        if isinstance(r, dict)
        and isinstance(r.get("sessionId"), str)
        and (r.get("archived") or r.get("isArchived") or r.get("archivedAt"))
    }


def discover(store, project, folder, *, skip=(), only=None, merge=None):
    report = {"added": 0, "updated": 0, "skipped": 0}
    for d in buckets(folder):
        try:
            archived = archived_index(d)
        except (OSError, ValueError, RecursionError):
            report["skipped"] += 1
            continue
        for p in [d / (only + ".jsonl")] if only else d.glob("*.jsonl"):
            sid = p.stem.lower()
            if (
                not UUID.fullmatch(sid)
                or sid in skip
                or sid in archived
                or not local_entry(p, stat.S_ISREG)
            ):
                continue
            try:
                st = p.stat()
                mark = f"{st.st_size}:{st.st_mtime_ns}"
                if not store.native_needed(project, sid, mark):
                    continue
                value = records(p, folder)
                if value:
                    key = (merge or store.merge_native)(project, sid, mark, *value)
                    if key:
                        report[key] += 1
            except (OSError, ValueError, OverflowError, UnicodeError, RecursionError):
                report["skipped"] += 1
    return report


def transcript_paths(folder, sid):
    """Existing, direct JSONL paths only; do not guess long bucket hashes."""
    if not isinstance(sid, str) or not UUID.fullmatch(sid):
        return []
    return [p for b in buckets(folder) if local_entry(p := b / (sid.lower() + '.jsonl'), stat.S_ISREG)]


@lru_cache(maxsize=24)
def _legacy_question_receipts(path, mark, wanted):
    result = {}
    with path.open("rb") as f:
        while len(result) < len(wanted) and (line := f.readline(LINE_LIMIT + 1)):
            if len(line) > LINE_LIMIT:
                while line and not line.endswith(b"\n"):
                    line = f.readline(LINE_LIMIT)
                continue
            if b'"toolUseResult"' not in line or b'"answers"' not in line:
                continue
            try:
                row = json.loads(line)
            except (ValueError, RecursionError):
                continue
            if not isinstance(row, dict) or (row.get("type"), row.get("sessionId")) != ("user", path.stem):
                continue
            message = row.get("message")
            blocks = message.get("content") if isinstance(message, dict) else None
            if not isinstance(blocks, list):
                continue
            for block in blocks:
                if not isinstance(block, dict) or block.get("type") != "tool_result" or block.get("is_error"):
                    continue
                key = "tool:" + ident(block.get("tool_use_id"))
                if key in wanted and (questions := question_receipt(row.get("toolUseResult"))) and any("answer" in q for q in questions):
                    result[key] = {"id": key, "questions": questions, "questionState": "answered"}
    return result


def restore_question_receipts(messages, folder, sid):
    # Older builds kept only the flattened tool result. Recover the structured
    # native receipt by its tool ID, without parsing its ambiguous display text.
    pending = [(row, tuple(e["id"] for e in row["meta"]["activity"].get("events", [])
                           if e.get("label") == "AskUserQuestion" and e.get("status") == "成功" and not e.get("questionState")))
               for row in messages if row.get("meta", {}).get("activity")]
    wanted = frozenset(key for _, keys in pending for key in keys)
    if not wanted:
        return
    receipts = {}
    for path in transcript_paths(folder, sid):
        try:
            st = path.stat()
            receipts.update(_legacy_question_receipts(path, (st.st_size, st.st_mtime_ns), wanted))
        except OSError:
            continue
    for row, keys in pending:
        items = [receipts[key] for key in keys if key in receipts]
        if items:
            m = row["meta"]
            row["meta"] = {**m, "questionHistory": [*m["activity"].get("questionHistory", []), *items]}


def saved_cost_state(folder, sid):
    # CLI 2.1.337 restores the last native cost-state even in a fresh --resume
    # process. This is read before launching it, not from another writer.
    for path in transcript_paths(folder, sid):
        try:
            with path.open("rb") as f:
                # CLI writes cost-state near the tail on shutdown. No baseline
                # in this small tail means estimate, not a guessed zero.
                offset = max(0, path.stat().st_size - LINE_LIMIT)
                if offset:
                    f.seek(offset - 1)
                    if f.read(1) != b"\n":
                        f.readline()
                found = None
                for line in f:
                    if b'"cost-state"' not in line or not line.endswith(b"\n"):
                        continue
                    try:
                        r = json.loads(line)
                    except (ValueError, RecursionError):
                        continue
                    if isinstance(r, dict) and (r.get("type"), r.get("sessionId")) == ("cost-state", sid):
                        found = r
                if found:
                    return {k: found[k] for k in ("uuid", "timestamp", "modelUsage", "totalCostUSD", "hasUnknownModelCost") if k in found}
        except OSError:
            continue
    return None


def saved_cost(folder, sid):
    state = saved_cost_state(folder, sid) or {}
    return totals(state.get("modelUsage"), state.get("totalCostUSD"), state.get("hasUnknownModelCost") is True).get("costUsd")


def display_path(path):
    value = str(path)
    if value.startswith('\\\\?\\UNC\\'):
        return '\\\\' + value[8:]
    return value[4:] if value.startswith('\\\\?\\') else value


def confirmed_turn(folder, sid, user_id):
    """Fallback for a stream without result; verify the exact persisted user UUID."""
    needle = user_id.encode('ascii')
    for path in transcript_paths(folder, sid):
        try:
            with path.open('rb') as f:
                while line := f.readline(RECOVERY_LINE_LIMIT + 1):
                    if not line.endswith(b'\n'):
                        while line and not line.endswith(b'\n'):
                            line = f.readline(LINE_LIMIT)
                        continue
                    if len(line) > RECOVERY_LINE_LIMIT or needle not in line:
                        continue
                    try:
                        r = json.loads(line)
                    except (ValueError, RecursionError):
                        continue
                    if (isinstance(r, dict) and r.get('type') == 'user' and r.get('uuid') == user_id
                            and r.get('sessionId') == sid and not r.get('isSidechain') and not r.get('isMeta')
                            and isinstance(r.get('message'), dict) and r['message'].get('role') == 'user'):
                        return True
        except OSError:
            continue
    return False
