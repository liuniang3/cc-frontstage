"""Read new records from the owned terminal's Claude Code journals, never PTY text."""
import json
import re
import time

from activity import Activity
from diagnostics import clean
from uuid import uuid4
from metrics import CostLedger, Meter, model_id, totals
from output_files import OutputTracker, snapshot as file_snapshot
from native_history import UUID, agent_paths, saved_cost, stamp, transcript_paths, visible

# Skip transport/auth/config records without decoding them. Native output is
# projected to the same text, usage and activity fields as the print channel.
_RECORD = re.compile(rb'"type"\s*:\s*"(?:user|assistant|system|cost-state|queue-operation)"')
_IGNORE = re.compile(rb'"type"\s*:\s*"api-request[^" ]*"')
_COMMAND = re.compile(r"<command-name>([^<]+)</command-name>.*?(?:<command-args>(.*?)</command-args>)?$", re.S)
_CONTEXT = re.compile(r"\*\*Model:\*\*\s*(\S+).*?\*\*Tokens:\*\*\s*([\d.,]+[kKmM]?)\s*/\s*([\d.,]+[kKmM]?)", re.S)
_MANUAL_SHELL_TASK = re.compile(r"<bash-stdout>Command was manually backgrounded by user with ID: ([a-z0-9]+)\.")


def quantity(text):
    suffix = text[-1].lower()
    scale = {"k": 1000, "m": 1000000}.get(suffix, 1)
    return round(float((text[:-1] if scale > 1 else text).replace(",", "")) * scale)


def tag(body, name):
    match = re.search(rf"<{name}>(.*?)</{name}>", body, re.S)
    return match[1] if match else ""


class Tail:
    def __init__(self, path, existing):
        self.path = path
        self.offset = 0
        self.partial = bytearray()
        self.skip_line = False
        if existing:
            try:
                with path.open("rb") as src:
                    self.offset = src.seek(0, 2)
                    if self.offset:
                        src.seek(-1, 2)
                        self.skip_line = src.read(1) != b"\n"
            except OSError:
                pass

    def read(self, drain=False):
        try:
            size = self.path.stat().st_size
            if size < self.offset:
                # A rewritten journal can replay earlier UUIDs. The projector deduplicates them.
                self.offset = 0
                self.partial.clear()
                self.skip_line = False
            if size == self.offset:
                return
            with self.path.open("rb") as src:
                src.seek(self.offset)
                while data := src.read(min(512 * 1024, size - self.offset)):
                    self.offset += len(data)
                    lines = data.split(b"\n")
                    for line in lines[:-1]:
                        if self.skip_line:
                            self.skip_line = False
                        else:
                            self.partial.extend(line)
                            item = self.record(self.partial)
                            if item is not None:
                                yield item
                        self.partial.clear()
                    if not self.skip_line:
                        self.partial.extend(lines[-1])
                    if not drain:
                        break  # Bound work per tick, not the size of a user's message.
        except OSError:
            return

    @staticmethod
    def record(line):
        if _RECORD.search(line) and not _IGNORE.search(line):
            try:
                item = json.loads(line)
            except (ValueError, RecursionError):
                return None
            if isinstance(item, dict) and item.get("type") in ("user", "assistant", "system", "cost-state", "queue-operation"):
                return item


class AgentJournals:
    """Track request IDs in child journals, including writes after the main result."""

    def __init__(self, folder, sid, *, existing=True):
        self.folder, self.sid = folder, sid
        self.main = None
        self.tails = {}
        self.locate(existing)

    def locate(self, existing=False):
        if not self.main:
            paths = transcript_paths(self.folder, self.sid)
            if paths:
                self.main = paths[0]
        if self.main:
            for path in agent_paths(self.main):
                if path not in self.tails:
                    self.tails[path] = Tail(path, existing)

    def read(self, drain=False):
        for path, tail in self.tails.items():
            for row in tail.read(drain=drain):
                if row.get("sessionId") == self.sid:
                    yield path.stem, row


class Turn:
    def __init__(self, uid, body, when, access, *, slash=None, capture_images=None, tracker=None, images=()):
        self.uid, self.body, self.when, self.access = uid, body, when, access
        self.slash = slash
        self.meter = Meter()
        self.activity = Activity(capture_images)
        self.images, self.tracker = images, tracker
        self.outputs = []
        self.inputs = []
        self.queue_group = None
        self.notice = False
        self.has_main_frame = False
        self.notified = False
        self.text = {}
        self.anchor = None
        self.last = None
        self.duration = None
        self.end_time = None
        self.state = "running"
        self.note = ""
        self.unreported = False
        self.context = None

    def frame(self, row, child=None):
        msg = row["message"]
        error = row.get("error") or row.get("isApiErrorMessage")
        event = {"type": row["type"], "message": msg, "parent_tool_use_id": child, "error": error,
                 "tool_use_result": row.get("toolUseResult"), "meterTime": stamp(row.get("timestamp"))}
        self.meter.observe(event)
        self.activity.feed(event)
        if self.tracker:
            self.tracker.feed({**event, "tool_use_result": row.get("toolUseResult")})
        if row["type"] != "assistant":
            return
        if not child:
            self.has_main_frame = True
        if error and not child:
            self.state = "error"
            self.note = clean(visible(msg.get("content")), 1200) or "Claude Code 返回错误。"
        elif not child and (text := visible(msg.get("content"))):
            key = row["uuid"]
            self.text[key] = text
            self.anchor = key
        self.last = max(self.last or 0, stamp(row.get("timestamp")))

    def finish(self, state="done"):
        if self.state == "running":
            self.state = state
        if self.activity.finished is None:
            self.activity.finish(stopped=self.state == "stopped")
        if self.state == "done" and self.tracker and not self.outputs:
            self.outputs = self.tracker.finish("\n\n".join(self.text.values()))

    def projection(self, sid, route, context):
        metric = self.meter.snapshot()
        if metric.get("contextSource") == "result.modelUsage":
            metric["contextSource"] = "terminal.cost-state"
        if self.unreported:
            metric["unreportedTerminal"] = True
        end = max(self.end_time or 0, self.last or 0)
        if self.duration is not None or end > self.when:
            metric["durationMs"] = max(self.duration or 0, end - self.when)
        if self.context:
            metric.update(self.context)
        elif context and metric.get("contextModel") == context["contextModel"] and "contextWindow" not in metric:
            metric.update(contextWindow=context["contextWindow"], contextSource="terminal.context")
        activity = self.activity.snapshot()
        if self.activity.tasks:
            activity["phase"] = "background"
        meta = {**metric, "activity": activity, "source": "terminal", "nativeSession": sid,
                "metricRoute": route, **({"slash": self.slash} if self.slash else {}),
                **({"access": self.access} if isinstance(self.access, str) else {}),
                **({"outputs": self.outputs} if self.outputs else {})}
        record = (self.uid, self.body, self.when, "\n\n".join(self.text.values()), self.anchor, self.state, self.note, meta)
        # Plain legacy-shaped turns remain readable; an input group carries the
        # separate rows needed for real native coalescing and queue receipts.
        if self.notice or len(self.inputs) > 1 or self.inputs and self.inputs[0]["id"] != self.inputs[0]["native"]:
            return (*record, self.images, self.inputs, self.notice)
        return (*record, self.images) if self.images else record


class TerminalJournal:
    def __init__(self, folder, sid, route, *, capture_images=None, track_outputs=False):
        self.folder, self.sid, self.route = folder, sid, route
        self.capture_images = capture_images
        self.uploads = {}
        self.waiting_inputs = []
        self.input_changes = {}
        self.next_notice = None
        self.track_outputs = track_outputs
        self.baseline = file_snapshot(folder) if track_outputs else None
        self.main = None
        self.agents = AgentJournals(folder, sid)
        self.costs = CostLedger(str(uuid4()), saved_cost(folder, sid) if self.agents.main else 0)
        self.agent_turns = {}
        self.agent_tools = {}
        self.tasks = {}
        self.manual_shell_tasks = set()
        self.turns_by_id = {}
        self.turn = None
        self.context = None
        self.changed = set()
        self.last_busy = False
        self.completed = 0
        self.seen = set()
        self._locate(existing=True)

    def _locate(self, existing=False):
        self.agents.locate(existing)
        if not self.main and self.agents.main:
            self.main = Tail(self.agents.main, existing)

    def picture_refs(self, blocks, text):
        uploaded = [v for k, v in self.uploads.copy().items() if k in text]
        stored = self.capture_images(blocks) if self.capture_images else []
        return list({i["id"]: i for i in [*stored, *uploaded]}.values())

    def queue_record(self, row):
        if row.get("sessionId") != self.sid:
            return
        body = row.get("content")
        text = visible(body)
        op = row.get("operation")
        if op == "enqueue":
            images = self.picture_refs(body, text)
            if not text and not images:
                return
            item = {"id": str(uuid4()), "native": None, "state": "queued", "text": text, "images": images,
                    "when": stamp(row.get("timestamp")) or int(time.time() * 1000)}
            self.waiting_inputs.append(item)
            self.input_changes[item["id"]] = item
        elif op in ("remove", "clear", "removeAll"):
            for item in self.waiting_inputs[:]:
                if op != "remove" or item["text"] == text:
                    self.waiting_inputs.remove(item)
                    self.input_changes[item["id"]] = {**item, "state": "stopped", "note": "已从原生队列移除。"}
                    if op == "remove":
                        break

    def new(self, row, text, slash=None, images=(), notice=False):
        if not notice:
            self.next_notice = None
        when = stamp(row.get("timestamp")) or int(time.time() * 1000)
        candidate = None
        group = None
        if row.get("promptSource") == "queued" and not notice:
            position = row.get("turnPosition")
            if isinstance(position, dict) and all(type(position.get(k)) is int for k in ("turnIndex", "promptIndex")):
                group = (position["turnIndex"], position["promptIndex"])
            candidate = next((item for item in self.waiting_inputs if item["text"].strip() == text.strip()), None)
            if candidate:
                self.waiting_inputs.remove(candidate)
        item = {"id": candidate["id"] if candidate else row["uuid"], "native": row["uuid"], "state": "done",
                "text": candidate["text"] if candidate else text, "when": candidate["when"] if candidate else when,
                "images": (images or candidate["images"]) if candidate else images}
        if group and self.turn and group == self.turn.queue_group and not self.turn.has_main_frame:
            self.turn.inputs.append(item)
            self.changed.add(self.turn)
            return self.turn
        if self.turn and not self.turn.activity.tasks:
            self.turn.finish()
            self.changed.add(self.turn)
        tracker = OutputTracker(self.folder, True, baseline=self.baseline) if self.track_outputs else None
        turn = self.turns_by_id[row["uuid"]] = Turn(item["id"], item["text"], item["when"], row.get("permissionMode"), slash=slash,
                                                    capture_images=self.capture_images, tracker=tracker, images=item["images"])
        self.costs.add(turn.meter)
        turn.queue_group = group
        turn.notice = notice
        if not notice:
            turn.inputs.append(item)
        self.changed.add(turn)
        self.turn = turn
        return turn

    def settle(self, row, turns):
        models = row.get("modelUsage")
        cost = row.get("totalCostUSD")
        unknown = row.get("hasUnknownModelCost") is True
        ledger = totals(models, cost, unknown)
        if not ledger:
            return
        # A native cost-state covers all preceding turns in this session,
        # including requests logged to subagent journals rather than the main file.
        metered = [t for t in turns if not t.slash or t.meter.requests]
        if not metered:
            return
        for t in metered:
            t.meter.settle()
            t.unreported = False
        metered[-1].meter.observe({"type": "result", "modelUsage": models, "total_cost_usd": cost,
                                  "hasUnknownModelCost": unknown})
        self.costs.checkpoint(metered[-1].meter, ledger.get("costUsd"), cutoff=stamp(row.get("timestamp")))
        self.changed.update(metered)

    @property
    def background_count(self):
        return len(self.manual_shell_tasks) + len({task for t in self.turns_by_id.values() for task in t.activity.tasks})

    def take(self, row, child=None):
        typ = row.get("type")
        turn = self.turn
        if row.get("sessionId") != self.sid or (not child and row.get("isSidechain")):
            return
        if typ == "queue-operation":
            if not child:
                self.queue_record(row)
            return
        uid = row.get("uuid")
        if not isinstance(uid, str) or not UUID.fullmatch(uid) or uid in self.seen:
            return
        self.seen.add(uid)
        msg = row.get("message")
        blocks = msg.get("content") if isinstance(msg, dict) else None
        subtype = row.get("subtype")
        if child is None and typ == "system" and subtype == "local_command":
            text = row.get("content")
            if isinstance(text, str):
                match = _COMMAND.search(text)
                if match:
                    name, args = match.groups()
                    command = name + (" " + args if args else "")
                    turn = self.new(row, command, name.lstrip("/"))
                    turn.finish()
                elif turn and turn.slash and isinstance(row.get("commandRun"), dict):
                    body = clean(re.sub(r"</?local-command-[a-z-]+>", "", text), 10000)
                    if body:
                        turn.text[uid] = body
                        self.changed.add(turn)
            return
        if child is None and typ == "user" and row.get("isMeta") and isinstance(blocks, str) and blocks.startswith("## Context Usage\n"):
            match = _CONTEXT.search(blocks)
            if match and model_id(match[1]):
                try:
                    self.context = {"contextModel": match[1], "contextUsed": quantity(match[2]),
                                    "contextWindow": quantity(match[3]), "contextSource": "terminal.context"}
                except (ValueError, OverflowError):
                    return
                if turn and turn.slash == "context":
                    turn.context = self.context
                    turn.text.clear()
                    turn.text[uid] = blocks
                    self.changed.add(turn)
            return
        if child is None and typ == "user" and isinstance(msg, dict):
            if row.get("rowSource") == "local" and isinstance(blocks, str):
                if task := _MANUAL_SHELL_TASK.match(blocks):
                    self.manual_shell_tasks.add(task[1])
                    return
            if isinstance(blocks, str) and blocks.lstrip().startswith("<task-notification>"):
                task = tag(blocks, "task-id")
                self.manual_shell_tasks.discard(task)
                turn = self.tasks.get(task) or turn
                if turn and task:
                    self.costs.touch(turn.meter)
                    turn.activity.feed({"type":"system", "subtype":"task_notification", "task_id": task,
                        "tool_use_id": tag(blocks, "tool-use-id"), "summary": tag(blocks, "result") or tag(blocks, "summary"),
                        "status": tag(blocks, "status")})
                    if not turn.activity.tasks and (turn is not self.turn or turn.state != "running"):
                        turn.finish()
                    self.changed.add(turn)
                if self.turn and self.turn.state != "running":
                    self.next_notice = row
                return
            result = row.get("toolUseResult")
            if turn and isinstance(result, dict) and isinstance(result.get("agentId"), str):
                agent = "agent-" + result["agentId"]
                self.agent_turns.setdefault(agent, turn)
                self.agent_tools[agent] = next((b.get("tool_use_id") for b in blocks if isinstance(b, dict) and b.get("type") == "tool_result"), None) if isinstance(blocks, list) else None
            task = None
            if isinstance(result, dict):
                task = result.get("backgroundTaskId")
                if not task and result.get("isAsync"):
                    task = result.get("agentId") or result.get("taskId")
            if turn and isinstance(task, str) and task:
                tool_id = next((b.get("tool_use_id") for b in blocks if isinstance(b, dict) and b.get("type") == "tool_result"), None) if isinstance(blocks, list) else None
                self.tasks[task] = turn
                if result.get("agentId"):
                    self.agent_turns["agent-" + task] = turn
                    self.agent_tools["agent-" + task] = tool_id
                turn.activity.feed({"type":"system", "subtype":"task_started", "task_id": task,
                         "tool_use_id": tool_id, "description": result.get("description")})
        if child is None and typ == "user" and not any(row.get(k) for k in
                ("isMeta", "isCompactSummary", "isVisibleInTranscriptOnly")) and isinstance(msg, dict):
            is_result = isinstance(blocks, list) and any(isinstance(b, dict) and b.get("type") == "tool_result" for b in blocks)
            if not is_result:
                text = visible(blocks)
                # An interactive Skill is journaled as a visible user prompt
                # wrapped in native command tags, not as a local_command event.
                slash = None
                if isinstance(blocks, str) and blocks.startswith("<command-message>") and row.get("turnPosition"):
                    if match := _COMMAND.search(blocks):
                        name, args = match.groups()
                        text, slash = name + (" " + args if args else ""), name.lstrip("/")
                images = self.picture_refs(blocks, text)
                if not text and not images:
                    return
                if turn and text in ("[Request interrupted by user]", "[Request interrupted by user for tool use]"):
                    turn.finish("stopped")
                    self.changed.add(turn)
                    return
                self.new(row, text, slash=slash, images=images)
                return
        if not child and typ == "assistant" and self.next_notice:
            notice, self.next_notice = self.next_notice, None
            turn = self.new(notice, "", notice=True)
        if child is None and typ == "system" and subtype == "task_notification":
            task = row.get("task_id")
            if isinstance(task, str):
                self.manual_shell_tasks.discard(task)
        if not turn:
            return
        if child:
            if child not in self.agent_turns:
                when = stamp(row.get("timestamp"))
                self.agent_turns[child] = max((t for t in self.turns_by_id.values() if t.when <= when), key=lambda t: t.when, default=turn)
            turn = self.agent_turns[child]
            group = self.agent_tools.get(child)
            if not group:
                group = self.agent_tools[child] = "cli-" + child
                turn.activity.tool({"id": group, "name": "Agent", "input": {"description": "Claude Code 子代理"}}, "")
            if typ == "assistant" and isinstance(msg, dict):
                turn.frame(row, group)
            elif typ == "user" and isinstance(msg, dict):
                turn.activity.feed({"type": "user", "message": msg, "parent_tool_use_id": group,
                                    "tool_use_result": row.get("toolUseResult")})
            else:
                return
        elif typ in ("user", "assistant") and isinstance(msg, dict):
            turn.frame(row)
        elif typ == "system" and subtype == "turn_duration":
            turn.duration = row.get("durationMs") if type(row.get("durationMs")) is int else None
            turn.end_time = stamp(row.get("timestamp"))
            if turn.activity.tasks:
                if turn.state == "running":
                    turn.state = "done"  # The foreground reply ended; keep its task timeline open.
            else:
                turn.finish()
        elif typ == "system" and subtype in ("task_started", "task_progress", "task_notification", "compact_boundary"):
            fields = ("task_id", "tool_use_id", "status", "description", "summary", "last_tool_name")
            turn.activity.feed({"type": typ, "subtype": subtype, **{k: row[k] for k in fields if isinstance(row.get(k), str)}})
        else:
            return
        self.changed.add(turn)

    def poll(self, status=None, *, closing=False, interrupted=False):
        self._locate()
        checkpoint = None
        if self.main:
            for row in self.main.read(drain=closing):
                if row["type"] == "cost-state":
                    if row.get("sessionId") in (None, self.sid):
                        checkpoint = row, tuple(self.turns_by_id.values())
                else:
                    self.take(row)
            for child, row in self.agents.read(drain=closing):
                self.take(row, child)
        if checkpoint:
            self.settle(*checkpoint)
        busy = status in ("busy", "running", "working", "waiting", "waiting_for_input", "needs_attention", "blocked")
        if closing:
            self.manual_shell_tasks.clear()
            for item in self.waiting_inputs:
                self.input_changes[item["id"]] = {**item, "state": "stopped", "note": "CLI 未开始处理；正文已保留。"}
            self.waiting_inputs.clear()
            for turn in self.turns_by_id.values():
                if turn.state == "running" or turn.activity.tasks:
                    turn.finish("stopped")
                    self.changed.add(turn)
                if not turn.unreported and turn.meter.snapshot().get("unsettledUsage"):
                    # A force-close may never produce a cost-state. Preserve that
                    # observed usage when the next CLI resume reports a total without it.
                    turn.unreported = True
                    self.changed.add(turn)
        elif self.turn and self.turn.state == "running" and not self.turn.activity.tasks and status == "idle" and (self.last_busy or interrupted):
            self.turn.finish("stopped" if interrupted else "done")
            self.changed.add(self.turn)
        self.last_busy = busy
        # Queue receipts alone contain no reply. If a receipt and its native
        # user row arrived in the same poll, the later turn projection upserts it.
        result = [*self.input_changes.values(), *(t.projection(self.sid, self.route, self.context)
                    for t in sorted(self.changed, key=lambda t:t.when))]
        result.sort(key=lambda row: row["when"] if isinstance(row, dict) else row[2])
        self.completed = 0
        for turn in self.changed:
            if (not turn.notified and turn.state in ("done", "error") and turn.has_main_frame
                    and not (interrupted and turn is self.turn)):
                turn.notified = True
                self.completed += 1
        self.input_changes.clear()
        self.changed.clear()
        return result
