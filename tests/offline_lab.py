"""A loopback-only provider fixture for testing the actual Claude Code binary. No real credentials."""

import contextlib, json, os, pathlib, sqlite3, threading, time, uuid, subprocess, sys
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib import request, error

ROOT = pathlib.Path(__file__).resolve().parents[1]
SKILL_MULTILINE_ARGUMENT = "ARG_VALUE_17 多行参数\n\n  保留这行的缩进。\n/clear 这一行是参数，不是第二条命令。"
INLINE_SLASH_DRAFT = "保留前文 /skills C:/tail/path\nINK_INLINE_SLASH_QA"
LITERAL_SKILL_DRAFT = "  /personal-skill-qa\nINK_LITERAL_SKILL_171\n\n  保留缩进与结尾。  \n"
MARKDOWN_STREAM_PREFIX = "## 流式预览\n\n完整行内公式 $x^2$。\n\n$$\n\\frac{1"
MARKDOWN_STREAM_END = "}{2}\n$$\n\n排版完成。"
MARKDOWN_STREAM_PROMPT = "MARKDOWN_STREAM_QA"

QUESTIONS_PROMPT = "NATIVE_QUESTIONS_QA"
NATIVE_QUESTIONS = [
    {"header": "工作方式", "question": "你想采用哪种工作方式？", "multiSelect": False, "options": [
        {"label": "快速验证", "description": "先完成最小可运行版本，再通过测试逐步完善。", "preview": "draft -> check -> iterate\nfast: true"},
        {"label": "完整审查", "description": "先通读需求，再逐项验证实现和边界情况。"},
        {"label": "根据需要", "description": "按具体任务调整工作节奏。"},
    ]},
    {"header": "交付内容", "question": "需要保留哪些交付内容？", "multiSelect": True, "options": [
        {"label": "测试结果", "description": "列明通过的测试和还需要关注的场景。"},
        {"label": "变更说明", "description": "简要概括用户可见的变化。"},
    ]},
    {"header": "展示风格", "question": "你喜欢哪种展示风格？", "multiSelect": False, "options": [
        {"label": "简洁", "description": "只保留关键结论。"},
        {"label": "详尽", "description": "补充背景和使用示例。"},
    ]},
]


class Mock(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def sendjson(self, code, v):
        b = json.dumps(v).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(b)))
        self.end_headers()
        self.wfile.write(b)

    def do_POST(self):
        data = json.loads(
            self.rfile.read(int(self.headers.get("Content-Length", 0))) or "{}"
        )
        if "count_tokens" in self.path:
            self.server.token_counts += 1
            return self.sendjson(200, {"input_tokens": 10})
        if not self.path.split("?")[0].endswith("/messages"):
            return self.sendjson(404, {"error": {"message": "not found"}})
        messages = data.get("messages", [])
        user = [
            json.dumps(m["content"], ensure_ascii=False)
            for m in messages
            if m.get("role") == "user"
        ]
        last = user[-1] if user else ""
        followup_stream = "LIVE_FEEDBACK_QA" in last
        live_meter = followup_stream or "LIVE_METER_QA" in last
        tail = next((m["content"] for m in reversed(messages) if m.get("role") == "user"), [])
        permission_result = next((b for b in tail if isinstance(b, dict) and b.get("type") == "tool_result"), None) if isinstance(tail, list) else None
        prior_input = user[-2] if permission_result and len(user) >= 2 else ""
        self.server.calls.append(
            {
                "prompt": "\n".join(b['text'] for value in user for b in (
                    json.loads(value) if value.startswith('[') else [{'text': json.loads(value)}]
                ) if isinstance(b, dict) and isinstance(b.get('text'), str)),
                "prior_marker": any("PINE-27" in m for m in user[:-1]),
                "model": data.get("model"),
                "tools": [x.get("name") for x in data.get("tools", [])],
                "stream": data.get("stream"),
                "effort": (data.get("output_config") or {}).get("effort"),
            }
        )
        if "MOCK_BAD_EFFORT" in last:
            return self.sendjson(
                400,
                {
                    "type": "error",
                    "error": {
                        "type": "invalid_request_error",
                        "message": "output_config.effort not supported by this model",
                    },
                },
            )
        if "MOCK_401" in last:
            return self.sendjson(
                401,
                {
                    "type": "error",
                    "error": {
                        "type": "authentication_error",
                        "message": "offline authentication error",
                    },
                },
            )
        if "MOCK_403" in last:
            blocked = "MOCK_403_CLIENT" in last
            return self.sendjson(403, {"type":"error", "error": {
                "type":"permission_error",
                "code":"claude_client_not_allowed" if blocked else "permission_denied",
                "message":"This group only allows authorized Claude Code clients." if blocked else "This provider forbids that model.",
            }})
        finalize_retry = "RETRY_FINAL_QA" in prior_input
        if "RETRY_TRANSIENT_QA" in last or finalize_retry:
            transient = not finalize_retry
            n = getattr(self.server, "retry_counts", {}).get(transient, 0) + 1
            if not hasattr(self.server, "retry_counts"):
                self.server.retry_counts = {}
            self.server.retry_counts[transient] = n
            self.server.retry_times = getattr(self.server, "retry_times", []) + [(transient, time.monotonic())]
            if not transient or n == 1:
                b = json.dumps({"type": "error", "error": {"type": "rate_limit_error", "message": "offline retry quota"}}).encode()
                self.send_response(429)
                self.send_header("Retry-After", "1")
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(b)))
                self.end_headers()
                self.wfile.write(b)
                return
        if "MOCK_429" in last:
            return self.sendjson(
                429,
                {
                    "type": "error",
                    "error": {"type": "rate_limit_error", "message": "offline quota"},
                },
            )
        project_tool = None
        marker = next((m for m in reversed(user) if "NATIVE_READ_TARGET=" in m), None)
        approval_marker = last if "PERMISSION_QA_" in last else prior_input if "PERMISSION_QA_" in prior_input else None
        child_run = "INK_BG_CHILD_QA" in last
        background = "INK_BG_AGENT_QA" in last or "INK_BG_COMMAND_QA" in last
        notification = any("INK_BG_AGENT_QA" in m or "INK_BG_COMMAND_QA" in m for m in user) and (
            "<task-notification>" in last or "<task-notification>" in prior_input
        )
        # CLI may coalesce a previous local command and the next user block. A
        # prior command's arguments are context, not another requested write.
        prelude = ""
        if hasattr(self.server, 'frontstage_create') and "FRONTSTAGE_CREATE_QA" in last and not permission_result:
            project_tool = {"id": "toolu_" + uuid.uuid4().hex, "name": "mcp__frontstage-codex__codex_create",
                            "input": {"title": "委派验收 · 导出检查", "project": self.server.frontstage_create,
                                      "effort": "low", "requestId": "fixture-create"}}
            txt = ""
        elif hasattr(self.server, 'frontstage_create') and permission_result and "FRONTSTAGE_CREATE_QA" in prior_input:
            txt = "已申请新建，等待用户确认。"
        elif hasattr(self.server, 'frontstage_create') and 'Codex 会话已创建' in last and not permission_result:
            import re
            tid = re.search(r'· ([0-9a-f-]{36}) · #', last).group(1)
            self.server.frontstage_target = tid
            project_tool = {"id": "toolu_" + uuid.uuid4().hex, "name": "mcp__frontstage-codex__codex_send",
                            "input": {"thread": tid, "message": "开始合成任务", "requestId": "initial"}}
            txt = ""
        elif hasattr(self.server,'frontstage_target') and ('FRONTSTAGE_DELEGATE_QA' in last or 'CX_FINISHED_QA' in last) and not permission_result:
            correcting='CX_FINISHED_QA' in last
            project_tool={'id':'toolu_'+uuid.uuid4().hex,'name':'mcp__frontstage-codex__codex_send','input':{'thread':self.server.frontstage_target,'message':'请核对第二项' if correcting else getattr(self.server,'frontstage_initial','开始合成任务'),'requestId':'correction' if correcting else 'initial'}}
            txt=''
        elif hasattr(self.server,'frontstage_target') and permission_result:
            txt='收到协作回执。'
        elif "RETRY_FINAL_QA" in last and not permission_result:
            prelude = "429 之前已收到的正文。"
            project_tool = {"id": "toolu_" + uuid.uuid4().hex, "name": "Read", "input": {
                "file_path": str(self.server.retry_source)}}
            txt = ""
        elif child_run:
            gate = getattr(self.server, "background_continue", None)
            if gate is not None:
                gate.wait(30)
            txt = "子代理结果：BLUE-19。"
        elif notification:
            if getattr(self.server, "background_approval", False) and not permission_result:
                project_tool = {"id": "toolu_" + uuid.uuid4().hex, "name": "Write", "input": {
                    "file_path": str(self.server.fixture_root / "after-child.txt"), "content": "from the native notification turn"}}
            txt = "主会话收到原生后台任务通知。"
        elif background and not permission_result:
            agent = "INK_BG_AGENT_QA" in last
            project_tool = {"id": "toolu_" + uuid.uuid4().hex, "name": "Agent" if agent else "Bash", "input": (
                {"description": "验收后台子代理", "subagent_type": "general-purpose", "prompt": "INK_BG_CHILD_QA", "run_in_background": True} if agent else
                {"description": "验收后台命令",
                 "command": getattr(self.server, "background_command", "sleep 3; printf BG-SHELL-19"),
                 "run_in_background": True}
            )}
            txt = ""
        elif permission_result and "INK_BG_" in prior_input:
            txt = "主回复已产生，后台任务仍在执行。"
        elif "IMAGE_READ_QA" in last or "IMAGE_READ_QA" in prior_input:
            if permission_result:
                self.server.image_read_on_wire = any(isinstance(b, dict) and b.get("type") == "image" for b in permission_result.get("content", []) if isinstance(permission_result.get("content"), list))
                txt = "已用原生 Read 读取图片。"
            else:
                project_tool = {"id": "toolu_" + uuid.uuid4().hex, "name": "Read", "input": {
                    "file_path": str(self.server.preview_folder / "相对图.png")}}
                txt = ""
        elif "IMAGE_OUTPUT_QA" in last or "IMAGE_OUTPUT_QA" in prior_input:
            if permission_result:
                name = (self.server.preview_folder / "相对图.png").as_posix()
                outside = (self.server.preview_folder.parent / "external.png").as_posix()
                txt = ("![相对路径](<./相对图.png>)\n\n" + f"![绝对路径](<{name}>)\n\n"
                       + f"[![远程图片](http://127.0.0.1:{self.server.server_port}/public-image.png)](https://example.invalid/details)\n\n"
                       + f"![绝对项目外](<{outside}>)\n\n![越界相对路径](../external.png)\n\n[产出的图片](<生成图 像.png>)")
            else:
                project_tool = {"id": "toolu_" + uuid.uuid4().hex, "name": "Bash", "input": {
                    "command": "cp './相对图.png' './生成图 像.png'"}}
                txt = ""
        elif QUESTIONS_PROMPT in (prior_input if permission_result else last):
            if permission_result:
                self.server.calls[-1]["question_result"] = permission_result
                txt = "已收到你的选择。" if not permission_result.get("is_error") else "已跳过提问。"
            else:
                project_tool = {"id": "toolu_" + uuid.uuid4().hex, "name": "AskUserQuestion",
                                "input": {"questions": getattr(self.server, "questions", NATIVE_QUESTIONS)}}
                txt = ""
        elif "LINK_READ_QA" in last or "LINK_READ_QA" in prior_input:
            if permission_result:
                txt = "已原生读取链接目标记录。" if "SYNTHETIC_LINK_FILE_BLUE_19" in json.dumps(permission_result) else "未找到链接目标记录。"
            else:
                import re
                files = re.search(r'CC Frontstage 定位信息：(.*?)〕', "\n".join(b.get('text', '') for b in tail if isinstance(b, dict) and b.get('type') == 'text'))
                locator = json.loads(files[1]) if files else {}
                sessions = locator.get("Claude Code 原生会话", [])
                paths = [p for session in sessions for p in session.get("jsonl", [])]
                if paths:
                    project_tool = {"id": "toolu_" + uuid.uuid4().hex, "name": "Read", "input": {"file_path": paths[0]}}
                txt = "缺少可用路径。"
        elif isinstance(tail, list) and tail and isinstance(tail[-1], dict) and tail[-1].get("text") in ("ordinary continuation", "continue after a forked Skill"):
            txt = "收到。这里是本机验收回复，不消耗线上额度。"
        elif "OUTPUT_SHELL_QA" in last or "OUTPUT_SHELL_QA" in prior_input:
            if permission_result:
                txt = "已生成 [工作成果](<qa artifact.txt>)；旧文件 [不打开](./preexisting.txt)。"
            else:
                project_tool = {"id": "toolu_" + uuid.uuid4().hex, "name": "Bash",
                                "input": {"command": "printf 'output fixture' > './qa artifact.txt'"}}
                txt = ""
        elif "ATTACH_WIRE_QA" in last:
            blocks = tail if isinstance(tail, list) else [{"type": "text", "text": tail}]
            self.server.calls[-1]["attachment_types"] = [b["source"]["media_type"] for b in blocks if b.get("type") in ("image", "document")]
            self.server.calls[-1]["attachment_text_exact"] = any(b.get("text") == "  ATTACH_WIRE_QA\n" for b in blocks)
            self.server.calls[-1]["attachment_native_read"] = any("NATIVE-ONLY-ATTACH-FIXTURE" in b.get("text", "") for b in blocks)
            self.server.calls[-1]["attachment_app_instruction"] = any("--- 材料" in b.get("text", "") for b in blocks)
            txt = "已收到原生附件验收请求。"
        elif approval_marker:
            import re

            target = re.search(r"PERMISSION_QA_(WRITE|READ|BASH)=([A-Za-z0-9_.-]+)", approval_marker)
            result = permission_result
            if result:
                txt = "权限验收：CLI 未执行。" if result.get("is_error") else "权限验收：CLI 已执行。"
            elif target and "PERMISSION_QA_" in last:
                tool = {"WRITE": "Write", "READ": "Read", "BASH": "Bash"}[target[1]]
                args = {"command": "echo inkharbor_permission_fixture"} if tool == "Bash" else {
                    "file_path": str(self.server.fixture_root / "workspace" / target[2]),
                    **({"content": "permission test marker\n"} if tool == "Write" else {}),
                }
                project_tool = {"id": "toolu_" + uuid.uuid4().hex, "name": tool, "input": args}
                txt = ""
            else:
                txt = "收到。这里是本机验收回复，不消耗线上额度。"
        elif marker:
            import re

            target = re.search(r"NATIVE_READ_TARGET=([A-Za-z0-9_.-]+)", marker)[1]
            turn = tail
            result = (
                next(
                    (
                        b
                        for b in turn
                        if isinstance(b, dict) and b.get("type") == "tool_result"
                    ),
                    None,
                )
                if isinstance(turn, list)
                else None
            )
            if result:
                body = json.dumps(result.get("content"), ensure_ascii=False)
                key = re.search("CONTENT-(PINE|BIRCH)-[a-z0-9]{12}", body)
                txt = "原生读取：" + key[0] if key else "原生读取未找到标记"
                self.server.calls[-1]["file_result"] = bool(key)
            else:
                project_tool = {
                    "id": "toolu_" + uuid.uuid4().hex,
                    "name": "Read",
                    "input": {"file_path": target},
                }
                txt = ""
        elif "INK_NATIVE_SKILL_QA" in last:
            self.server.calls[-1]["native_skill_expanded"] = "SKILL_BODY_QA" in last and "<command-name>" in last
            self.server.calls[-1]["skill_argument"] = "ARG_VALUE_17" in last
            self.server.calls[-1]["skill_multiline_argument"] = any(
                isinstance(b, dict) and SKILL_MULTILINE_ARGUMENT in b.get("text", "")
                for b in tail
            ) if isinstance(tail, list) else False
            self.server.calls[-1]["skill_shell_disabled"] = "shell command execution disabled" in last.lower()
            self.server.calls[-1]["unrelated_project_prompt"] = "UNRELATED_PROJECT_QA" in json.dumps(data, ensure_ascii=False)
            txt = "原生技能验收：" + ("已加载技能。" if self.server.calls[-1]["native_skill_expanded"] else "未加载技能。")
        elif "Detailed description of error" in last:
            self.server.calls[-1]["native_summary"] = True
            txt = "<summary>COMPACT-SUMMARY-PINE-27</summary>"
        elif "CHECK_COMPACT_RESUME" in last:
            txt = "已接回压缩后的上下文。" if any("COMPACT-SUMMARY-PINE-27" in m for m in user[:-1]) else "未找到压缩摘要。"
        elif "INK_INLINE_SLASH_QA" in last:
            texts = [b.get("text", "") for b in tail if isinstance(b, dict)] if isinstance(tail, list) else [tail]
            self.server.calls[-1]["inline_slash_exact"] = INLINE_SLASH_DRAFT in texts
            txt = "行内斜杠验收：正文原样收到。" if self.server.calls[-1]["inline_slash_exact"] else "行内斜杠验收：正文发生变化。"
        elif "INK_LITERAL_SKILL_171" in last:
            texts = [b.get("text", "") for b in tail if isinstance(b, dict)] if isinstance(tail, list) else [tail]
            self.server.calls[-1]["literal_skill_exact"] = LITERAL_SKILL_DRAFT in texts
            txt = "字面 Skill 验收：仅按原文发送。" if self.server.calls[-1]["literal_skill_exact"] else "字面正文发生变化。"
        elif "SLASH_LITERAL_QA" in last:
            texts = [b.get("text", "") for b in tail if isinstance(b, dict)] if isinstance(tail, list) else [tail]
            txt = "收到字面斜杠。" if " /compact SLASH_LITERAL_QA" in texts else "字面斜杠已改变。"
        elif followup_stream:
            txt = "这是补充轮实时正文。补充轮已完成。"
        elif "RECALL_MARKER" in last:
            txt = (
                "记得：PINE-27。"
                if self.server.calls[-1]["prior_marker"]
                else "没有见过这个标记。"
            )
        elif "CHECK_LOCAL_REFERENCE" in last:
            if "NEVER_INCLUDE_" in last or not (any(scheme in last for scheme in ("ccfrontstage://", "inkharbor://")) and "CC Frontstage 定位信息" in last):
                txt = "引用验收：发送了不应发送的内容。"
            elif "唯一允许的引文" in last:
                txt = "引用验收：仅收到选定原文。"
            else:
                txt = "引用验收：只有定位标记。"
        elif "FILE_MARKER" in last:
            txt = "材料摘要：南山样本。" if "南山样本" in last else "未收到材料。"
        elif "LIVE_METER_QA" in last:
            txt = "第一段实时计量。第二段实时计量。"
        elif MARKDOWN_STREAM_PROMPT in last:
            txt = MARKDOWN_STREAM_PREFIX + MARKDOWN_STREAM_END
        elif "SLOW_REQUEST" in last:
            txt = "正在逐步生成这一段较长的示例内容。" * 10
        else:
            txt = "收到。这里是本机验收回复，不消耗线上额度。"
        mid = "msg_" + uuid.uuid4().hex
        model = data.get("model", "claude-sonnet-4-6")
        usage = {
            "input_tokens": 34,
            "output_tokens": 0,
            "cache_read_input_tokens": 0,
            "cache_creation_input_tokens": 0,
        }
        rate_probe = getattr(self.server, 'rate_probe', None) if 'PRICE_PROBE_QA' in last else None
        output_tokens = 50 if live_meter else 18
        if rate_probe is not None:
            usage.update(input_tokens=0)
            if rate_probe != 'output_tokens':
                usage[rate_probe] = 1000
            output_tokens = 1000 if rate_probe == 'output_tokens' else 0
        if live_meter:
            usage.update(input_tokens=30000, cache_read_input_tokens=90000, cache_creation_input_tokens=10000,
                         cache_creation={"ephemeral_1h_input_tokens": 4000, "ephemeral_5m_input_tokens": 6000})
        msg = {
            "id": mid,
            "type": "message",
            "role": "assistant",
            "model": model,
            "content": [],
            "stop_reason": None,
            "stop_sequence": None,
            "usage": usage,
        }
        if not data.get("stream"):
            return self.sendjson(
                200,
                {
                    **msg,
                    "content": [{"type": "text", "text": txt}],
                    "stop_reason": "end_turn",
                    "usage": {**usage, "output_tokens": output_tokens},
                },
            )
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream")
        self.end_headers()

        def emit(tag, **parts):
            obj = {"type": tag, **parts}
            self.wfile.write(
                (
                    "event: "
                    + tag
                    + "\ndata: "
                    + json.dumps(obj, ensure_ascii=False)
                    + "\n\n"
                ).encode()
            )
            self.wfile.flush()

        try:
            emit("message_start", message=msg)
            index = 0
            if project_tool:
                if prelude:
                    emit("content_block_start", index=0, content_block={"type": "text", "text": ""})
                    emit("content_block_delta", index=0, delta={"type": "text_delta", "text": prelude})
                    emit("content_block_stop", index=0)
                    index = 1
                emit(
                    "content_block_start",
                    index=index,
                    content_block={
                        "type": "tool_use",
                        "id": project_tool["id"],
                        "name": project_tool["name"],
                        "input": {},
                    },
                )
                emit(
                    "content_block_delta",
                    index=index,
                    delta={
                        "type": "input_json_delta",
                        "partial_json": json.dumps(project_tool["input"]),
                    },
                )
            else:
                emit(
                    "content_block_start",
                    index=0,
                    content_block={"type": "text", "text": ""},
                )
                if live_meter:
                    emit("content_block_delta", index=0, delta={"type": "text_delta", "text": "这是补充轮实时正文。" if followup_stream else "第一段实时计量。"})
                    emit("message_delta", delta={"stop_reason": None, "stop_sequence": None}, usage={"output_tokens": 30})
                    if gate := getattr(self.server, "followup_continue" if followup_stream else "meter_continue", None):
                        gate.wait(30)
                    emit("content_block_delta", index=0, delta={"type": "text_delta", "text": "补充轮已完成。" if followup_stream else "第二段实时计量。"})
                elif MARKDOWN_STREAM_PROMPT in last:
                    # Exercise the service's real snapshot throttle, not one burst
                    # that might be coalesced with the CLI initialize event.
                    for i in range(0, len(MARKDOWN_STREAM_PREFIX), 9):
                        emit("content_block_delta", index=0, delta={"type": "text_delta", "text": MARKDOWN_STREAM_PREFIX[i : i + 9]})
                        time.sleep(0.15)
                    if gate := getattr(self.server, "markdown_continue", None):
                        gate.wait(45)
                    emit("content_block_delta", index=0, delta={"type": "text_delta", "text": MARKDOWN_STREAM_END})
                else:
                    for i in range(0, len(txt), 3):
                        emit(
                            "content_block_delta",
                            index=0,
                            delta={"type": "text_delta", "text": txt[i : i + 3]},
                        )
                        time.sleep(0.33 if "SLOW_REQUEST" in last else 0.10)
            emit("content_block_stop", index=index)
            emit(
                "message_delta",
                delta={
                    "stop_reason": "tool_use" if project_tool else "end_turn",
                    "stop_sequence": None,
                },
                usage={"output_tokens": output_tokens},
            )
            emit("message_stop")
        except (BrokenPipeError, ConnectionError, OSError):
            pass

    def do_GET(self):
        if self.path == "/public-image.png" and (data := getattr(self.server, "preview_image", None)):
            self.server.preview_headers = {k.lower(): v for k, v in self.headers.items()}
            self.send_response(200)
            self.send_header("Content-Type", "image/png")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)
            return
        self.sendjson(404, {"type": "not_found"})


def resident_mcp(root):
    """A stdio MCP started through cmd.exe, with a ready marker from the handshake."""
    marker = root / "resident-mcp.pid"
    script = root / "resident-mcp.py"
    script.write_text(
        """import json, os, sys
from pathlib import Path

for line in sys.stdin:
    request = json.loads(line)
    method = request.get("method")
    if method == "notifications/initialized":
        Path(sys.argv[1]).write_text(str(os.getpid()), encoding="ascii")
    if "id" not in request:
        continue
    if method == "initialize":
        result = {"protocolVersion": request["params"]["protocolVersion"], "capabilities": {"tools": {}},
                  "serverInfo": {"name": "resident-fixture", "version": "1.0"}}
    else:
        result = {"tools": []}
    print(json.dumps({"jsonrpc": "2.0", "id": request["id"], "result": result}), flush=True)
""",
        "utf-8",
    )
    launcher = root / "resident-mcp.cmd"
    launcher.write_text(f'@"{sys.executable}" "{script}" "{marker}"\n', "utf-8")
    return {"type": "stdio", "command": os.environ["ComSpec"],
            "args": ["/d", "/c", "call", str(launcher)]}, marker


def resident_mcp_parent(marker, writer_pid):
    import psutil

    # A Windows Python virtual environment can introduce a launcher process.
    return next(p for p in psutil.Process(int(marker.read_text("ascii"))).parents()
                if p.name().lower() == "cmd.exe" and p.ppid() == writer_pid)


class Lab:
    def __init__(self, root, exe=None, *, retries=0, conversation='print'):
        self.root = pathlib.Path(root)
        # Keep native project discovery inside the synthetic checkout, even under a real user's TEMP.
        subprocess.run(["git", "init", "-q", str(self.root)], check=True, stdin=subprocess.DEVNULL)
        self.exe = exe
        self.proc = None
        from inkharbor import open_local_server
        self.mock = open_local_server(ThreadingHTTPServer, Mock)
        self.mock.calls = []
        self.mock.fixture_root = self.root
        self.mock.token_counts = 0
        self.mock.daemon_threads = True
        threading.Thread(target=self.mock.serve_forever, daemon=True).start()
        self.home = self.root / "isolated-home"
        self.cfg = self.home / ".claude"
        self.cc = self.home / ".cc-switch"
        self.cc.mkdir(parents=True)
        self.cfg.mkdir()
        self.base_data = self.root / "desk"
        self.port = self.mock.server_port
        (self.cc / "settings.json").write_text(
            json.dumps({"currentProviderClaude": "fixture"})
        )
        c = sqlite3.connect(self.cc / "cc-switch.db")
        c.executescript(
            "create table providers(id,app_type,name,settings_config,is_current,website_url,meta);"
            "create table proxy_config(app_type,listen_address,listen_port,auto_failover_enabled,enabled,proxy_enabled);"
            "create table provider_endpoints(provider_id,app_type,url);"
        )
        c.execute(
            "insert into providers(id,app_type,name,settings_config,is_current) values(?,?,?,?,1)",
            (
                "fixture",
                "claude",
                "示例供应商",
                json.dumps(
                    {"env": {"ANTHROPIC_BASE_URL": "https://example.invalid/anthropic"}}
                ),
            ),
        )
        c.execute(
            "insert into proxy_config values('claude','127.0.0.1',?,0,1,1)",
            (self.port,),
        )
        c.commit()
        c.close()
        self.setroute(True)
        self.env = {
            k: v
            for k, v in os.environ.items()
            if not any(
                w in k.upper()
                for w in (
                    "ANTHROPIC",
                    "CLAUDE",
                    "TOKEN",
                    "SECRET",
                    "API_KEY",
                    "AWS_",
                    "AZURE",
                    "PROXY",
                )
            )
        }
        url = f"http://127.0.0.1:{self.port}"
        self.env.update(
            {
                "ANTHROPIC_BASE_URL": url,
                "USERPROFILE": str(self.home),
                "HOME": str(self.home),
                "LOCALAPPDATA": str(self.home / "local-appdata"),
                "APPDATA": str(self.home / "roaming-appdata"),
                "CLAUDE_CONFIG_DIR": str(self.cfg),
                "GH_CONFIG_DIR": str(self.home / "offline-gh"),
                "CODEX_HOME": os.environ.get("CCFRONTSTAGE_QA_CODEX_HOME") or str(self.home / "offline-codex"),
                "CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC": "1",
                "CLAUDE_CODE_DISABLE_POLICY_SKILLS": "1",  # Never read host-provisioned Skills in fixtures.
                "DISABLE_AUTOUPDATER": "1",
                "DISABLE_ERROR_REPORTING": "1",
                "DISABLE_TELEMETRY": "1",
                "DO_NOT_TRACK": "1",
                "ANTHROPIC_AUTH_TOKEN": "offline-invalid-fixture",
                "CLAUDE_CODE_MAX_RETRIES": str(retries),
                "HTTP_PROXY": "http://127.0.0.1:1",
                "HTTPS_PROXY": "http://127.0.0.1:1",
                "ALL_PROXY": "http://127.0.0.1:1",
                "NO_PROXY": "localhost,127.0.0.1,::1",
                "PYTHONUTF8": "1",
            }
        )
        self.start()
        if conversation != 'terminal':
            self.api('preferences', 'PATCH', {'conversationMode':conversation})

    def setroute(self, good):
        tui = {"tui": "fullscreen"} if os.getenv("CCFRONTSTAGE_QA_TUI") == "fullscreen" else {}
        (self.cfg / "settings.json").write_text(
            json.dumps(
                {
                    **tui,
                    "env": {
                        "ANTHROPIC_BASE_URL": (
                            f"http://127.0.0.1:{self.port}"
                            if good
                            else "http://other.invalid"
                        ),
                        "ANTHROPIC_AUTH_TOKEN": "offline-invalid-fixture",
                    }
                }
            ),
            "utf-8",
        )

    @property
    def data(self):
        return self.base_data

    def start(self):
        args = (
            [str(self.exe)]
            if self.exe
            else [sys.executable, str(ROOT / "inkharbor.py")]
        ) + [*getattr(self, "launch_flags", ("--no-browser",)), "--data-dir", str(self.base_data)]
        self.proc = subprocess.Popen(
            args,
            env=self.env,
            cwd=self.root,
            creationflags=(subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0),
        )
        mark = self.data / "instance.json"
        end = time.monotonic() + 40
        # A forced fixture shutdown can leave an old instance marker behind. Wait
        # for this particular launch; never attach a new browser to the stale port.
        previous = getattr(self, "key", None)
        while time.monotonic() < end:
            if self.proc.poll() is not None:
                raise RuntimeError("launcher exited")
            try:
                info = json.loads(mark.read_text())
                if info.get("key") and info["key"] != previous:
                    break
            except (OSError, ValueError):
                pass
            time.sleep(0.1)
        else:
            raise RuntimeError("fresh fixture instance did not become ready")
        self.origin = "http://127.0.0.1:" + str(info["port"])
        self.key = info["key"]

    def api(self, path, method="GET", d=None):
        req = request.Request(
            self.origin + "/api/" + path,
            data=None if d is None else json.dumps(d).encode(),
            headers={
                "Authorization": "Bearer " + self.key,
                "Origin": self.origin,
                "Content-Type": "application/json",
            },
            method=method,
        )
        try:
            with request.build_opener(request.ProxyHandler({})).open(req, timeout=20) as r:
                return json.load(r)
        except error.HTTPError as exc:
            # Report the fixture's actual rejection when a test didn't expect it.
            preview = exc.peek(2048) if hasattr(exc, 'peek') else b''
            if preview:
                exc.add_note(preview.decode('utf8', 'replace'))
            raise

    def turn(self, cid, text, files=None, model="default"):
        return self.api(
            "chats/" + cid + "/turn",
            "POST",
            {"text": text, "files": files or [], "model": model},
        )["run"]

    def finish(self, rid):
        rev = -1
        frames = []
        end = time.monotonic() + 65
        while time.monotonic() < end:
            s = self.api(f"runs/{rid}?after={rev}")
            rev = s["rev"]
            frames.append(s)
            if s["state"] != "running":
                return s, frames
        raise RuntimeError("timeout waiting for CLI")

    def halt(self):
        if self.proc and self.proc.poll() is None:
            try:
                # This is our private fixture, including any still-settling MCP or CLI child.
                self.api("quit", "POST", {"stop": True})
                self.proc.wait(timeout=18)
            except Exception:
                self.proc.kill()
                self.proc.wait()

    def close(self):
        self.halt()
        self.mock.shutdown()
        self.mock.server_close()


def fake_cli():
    """Deterministic stdio fixture; invoked directly by tests, never by production discovery."""
    from cli_control import initialize
    sys.stdout.reconfigure(encoding="utf-8")
    args = sys.argv[2:]
    sid = args[args.index('--session-id') + 1] if '--session-id' in args else args[args.index('--resume') + 1]
    folder = pathlib.Path.cwd()
    key = ''.join('--' if ord(c) > 0xFFFF else c if c.isascii() and c.isalnum() else '-' for c in str(folder))
    path = pathlib.Path(os.environ['CLAUDE_CONFIG_DIR']) / 'projects' / key / (sid + '.jsonl')
    path.parent.mkdir(parents=True, exist_ok=True)

    def emit(event):
        print(json.dumps(event, ensure_ascii=False), flush=True)

    assert json.loads(sys.stdin.readline()) == initialize()
    emit({'type': 'control_response', 'response': {'subtype': 'success', 'request_id': initialize()['request_id'], 'response': {'current_permission_mode': 'plan'}}})
    user = json.loads(sys.stdin.readline())
    text = user['message']['content'][0]['text']
    emit({'type': 'system', 'subtype': 'init', 'session_id': sid if text != 'BAD_INIT' else str(uuid.uuid4()), 'permissionMode': 'plan'})
    if text not in ('NO_JOURNAL', 'RESULT_NO_JOURNAL', 'ERROR_NO_JOURNAL'):
        with path.open('a', encoding='utf8') as f:
            row = {'type': 'user', 'sessionId': sid, 'cwd': str(folder),
                   'uuid': user.get('uuid', str(uuid.uuid4())), 'message': user['message']}
            if text == 'RESULT_NO_UUID':
                row.pop('uuid')
                row['cwd'] += '/different-spelling'
            if text == 'STOP_LARGE_JOURNAL':
                row['message']['content'].append({'type': 'image', 'source': {'data': 'a' * (3 * 1024**2)}})
            f.write(json.dumps(row) + '\n')
            if text == 'STOP_LARGE_JOURNAL':
                f.write((' ' * (512 * 1024) + '\n') * 34)
    emit({'type': 'assistant', 'message': {'id': 'fixture', 'content': [{'type': 'text', 'text': '已生成的正文'}]}})
    if text in ('COST_ABORT_STATE', 'COST_LATE_STATE'):
        def cost_frame(mid, model, parent=None):
            return {'type': 'assistant', 'parent_tool_use_id': parent, 'message': {'id': mid,
                'model': model, 'usage': {'input_tokens': 10_000, 'output_tokens': 100}, 'content': []}}
        def cost_state(total):
            with path.open('a', encoding='utf8') as f:
                f.write(json.dumps({'type': 'cost-state', 'uuid': str(uuid.uuid4()),
                    'sessionId': sid, 'totalCostUSD': total}) + '\n')
        emit(cost_frame('cmd-main', 'claude-sonnet-5-5'))
        if text == 'COST_ABORT_STATE':
            cost_state(.6)  # Hidden tool/auxiliary charges despite a missing result.
            return
        emit({'type': 'system', 'subtype': 'task_started', 'task_id': 'bg-cost', 'tool_use_id': 'tool-cost'})
        emit({'type': 'result', 'session_id': sid, 'total_cost_usd': .25})
        emit(cost_frame('cmd-haiku', 'claude-haiku-5-5', parent='tool-cost'))
        emit({'type': 'system', 'subtype': 'task_notification', 'task_id': 'bg-cost', 'status': 'completed'})
        cost_state(.53)  # No second result on stdout; native exit flush carries the rest.
        return
    if text in ('STOP', 'NO_JOURNAL', 'BAD_INIT', 'STOP_LARGE_JOURNAL'):
        time.sleep(30)
        return
    if text == 'HEARTBEAT':
        for _ in range(6):
            time.sleep(0.11)
            emit({'type': 'system', 'subtype': 'task_progress', 'task_id': 'fixture', 'description': 'still running'})
    if text == 'ACTIVITY':
        def assistant(mid, *content, parent=None):
            emit({'type': 'assistant', 'parent_tool_use_id': parent,
                  'message': {'id': mid, 'content': content}})
        def system(subtype, **fields):
            emit({'type': 'system', 'subtype': subtype, **fields})
        def tool(tid, name, **input):
            return {'type': 'tool_use', 'id': tid, 'name': name, 'input': input}
        assistant('first', {'type': 'thinking', 'thinking': '进行比较；TOKEN=fixture-secret'},
                  tool('agent1', 'Agent', description='合成代理', run_in_background=True))
        system('task_started', tool_use_id='agent1', task_id='bg1', description='合成代理')
        assistant('child', tool('bash1', 'Bash', command='echo password=fixture-secret', description='验收'), parent='agent1')
        emit({'type': 'user', 'parent_tool_use_id': 'agent1', 'message': {'content': [
            {'type': 'tool_result', 'tool_use_id': 'bash1', 'is_error': True, 'content': 'Bearer sk-ant-fixture-secret ' + '测'*3000}]}})
        system('task_progress', task_id='bg1', description='合成进度')
        system('task_notification', task_id='bg1', status='completed', summary='合成任务结束')
        assistant('todo', tool('todo1', 'TodoWrite', todos=[{'content': '写合成夹具', 'status': 'in_progress'}]))
        system('api_retry', attempt=1, max_attempts=1, retry_delay_ms=20, error_status=503)
        system('compact_boundary', compact_metadata={'trigger': 'auto'})
        system('hook_response', hook_name='FixtureHook', outcome='success', output='key=not-personal')
    if text == 'IDLE':
        time.sleep(30)
    has_error = text in ('ERROR_LINGER', 'ERROR_NO_JOURNAL')
    if has_error:
        print('fixture stderr Authorization: Bearer sk-ant-fixture-secret', file=sys.stderr, flush=True)
        emit({'type': 'assistant', 'error': 'rate_limit', 'message': {'id': 'error', 'content': [
            {'type': 'text', 'text': 'API Error: Request rejected (429) · Upstream rate limit exceeded, please retry later'}]}})
    linger = text in ('ERROR_LINGER', 'SUCCESS_LINGER')
    if linger:
        child = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(30)'])
        (folder / 'fixture-child.pid').write_text(str(child.pid))
        emit({'type': 'system', 'subtype': 'task_started', 'task_id': 'linger', 'description': 'Background fixture'})
    emit({'type': 'result', 'subtype': 'error_during_execution' if has_error else 'success',
          'session_id': str(uuid.uuid4()) if text == 'RESULT_WRONG_ID' else sid, 'is_error': has_error,
          'usage': {'input_tokens': 123, 'output_tokens': 45}, 'total_cost_usd': 0.25})
    if linger:
        until = time.monotonic() + 16
        while not (folder / 'release-fixture-child').exists() and time.monotonic() < until:
            time.sleep(.03)
        child.terminate()
        child.wait(5)
        emit({'type': 'system', 'subtype': 'task_notification', 'task_id': 'linger',
              'status': 'completed', 'summary': 'Fixture child completed'})
        if not has_error:
            emit({'type': 'system', 'subtype': 'init', 'session_id': sid})
            emit({'type': 'assistant', 'message': {'id': 'follow', 'content': [{'type': 'text', 'text': '已收到后台结果'}]}})
            emit({'type': 'result', 'subtype': 'success', 'session_id': sid, 'is_error': False,
                  'usage': {'input_tokens': 123, 'output_tokens': 45}, 'total_cost_usd': 0.25})


if __name__ == '__main__' and sys.argv[1:2] == ['--fake-cli']:
    fake_cli()
