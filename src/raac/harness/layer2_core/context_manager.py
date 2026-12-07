"""Deterministic KV-cache-friendly context management (v2: Append-only + Threshold Observation Masking).

Design:
1. Ingestion-time / per-message deterministic compaction:
   - `compact_test_messages` and `compact_command_messages` clip verbose `run_tests` / `run_command` outputs
     identically across turns while preserving `observation_ref` for `read_tool_result`.
2. Append-only below threshold:
   - While total serialized size <= `policy.trigger_chars`, prior messages are never rewritten,
     maximizing Prefix KV-Cache hits (including across Coder session continuations).
3. Batch Observation Masking above threshold:
   - When total size exceeds `policy.trigger_chars`, older tool results (outside `policy.recent_tool_turns`)
     and old write-tool payloads are replaced in-place with compact, recoverable placeholders (`masked: true`),
     preserving the exact OpenAI `assistant` <-> `tool` protocol, assistant reasoning, and user feedback messages.
"""

from copy import deepcopy
import hashlib
import json

from pydantic import BaseModel, ConfigDict, Field


class RoleContextPolicy(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    enabled: bool = True
    command_output_filter: bool = False
    concise_output: bool = False
    trigger_chars: int = Field(default=60000, ge=0, le=500000)
    recent_tool_turns: int = Field(default=4, ge=0, le=12)
    max_tool_output_chars: int = Field(default=8000, ge=512, le=65536)
    max_old_tool_output_chars: int = Field(default=1200, ge=256, le=8192)
    # Retained for backward compatibility with existing configs/experiments.
    max_file_context_chars: int = Field(default=12000, ge=0, le=65536)
    max_checkpoint_tokens: int = Field(default=2000, ge=256, le=32000)


def _json(value):
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"), sort_keys=True)


def compact_schema(schema):
    """Remove annotation titles without deleting a property literally named title."""
    if isinstance(schema, list):
        return [compact_schema(item) for item in schema]
    if not isinstance(schema, dict):
        return schema
    result = {}
    for key, value in schema.items():
        if key == "title":
            continue
        if key in {"properties", "$defs", "definitions", "patternProperties", "dependentSchemas"}:
            result[key] = {name: compact_schema(item) for name, item in value.items()}
        elif key in {"default", "const", "enum", "examples"}:
            result[key] = deepcopy(value)  # These are user values, not nested schemas.
        else:
            result[key] = compact_schema(value)
    return result


def compact_request(request):
    """Deduplicate a prepared request and compact schema annotations; preserve its role view."""
    result = deepcopy(request)
    incoming = result.get("incoming_message")
    artifacts = result.get("artifacts", {})
    if isinstance(incoming, dict):
        for key, value in list(incoming.items()):
            if key == "from":
                continue
            reference = None
            if key in result and key != "incoming_message" and value == result[key]:
                reference = key
            elif isinstance(artifacts, dict):
                reference = next(("artifacts." + name for name, item in artifacts.items()
                                  if value == item), None)
            if reference is not None:
                del incoming[key]
                incoming[key + "_ref"] = reference
    if "output_schema" in result:
        result["output_schema"] = compact_schema(result["output_schema"])
    return result


def compact_tools(tools):
    result = deepcopy(tools)
    for tool in result:
        function = tool.get("function", {})
        if "parameters" in function:
            function["parameters"] = compact_schema(function["parameters"])
    return result


def _clip(text, limit):
    if not isinstance(text, str) or len(text) <= limit:
        return text
    marker = "\n[Context shortened; beginning/end retained. Re-read file ranges if needed.]\n"
    available = max(0, limit - len(marker))
    head = available * 2 // 3
    tail = available - head
    return text[:head] + marker + (text[-tail:] if tail else "")


def _arguments(call):
    function = call.get("function", {})
    try:
        args = json.loads(function.get("arguments", "{}"))
    except (ValueError, TypeError):
        return {"invalid_arguments": True}
    if not isinstance(args, dict):
        return {"invalid_arguments": True}
    if function.get("name") in {"edit_file", "apply_patch", "replace_text"}:
        for key in ("content", "patch", "old_text", "new_text"):
            if isinstance(args.get(key), str):
                text = args.pop(key)
                args[key + "_chars"] = len(text)
                args[key + "_sha256"] = hashlib.sha256(text.encode()).hexdigest()
        if isinstance(args.get("edits"), list):
            edits = args.pop("edits")
            args["edits_count"] = len(edits)
            args["edits_chars"] = sum(
                len(str(item.get("old_text", ""))) + len(str(item.get("new_text", "")))
                for item in edits if isinstance(item, dict)
            )
        args["context_note"] = "Write payload omitted; use the observation to see whether it succeeded."
    if isinstance(args.get("command"), list):
        args["command"] = [_clip(item, 512) for item in args["command"]]
    return args


def _observation(value, limit, tool_name):
    """Shorten copies only; original observations and execution stay unchanged."""
    result = deepcopy(value)
    if not isinstance(result, dict):
        return _clip(result, limit)
    data = result.get("result")
    if not isinstance(data, dict):
        return result
    if tool_name == "run_tests":
        from .command_output import compact_test_observation

        compacted = compact_test_observation(result, max(512, limit))
        if isinstance(compacted, dict) and isinstance(compacted.get("result"), dict):
            result = compacted
            data = result["result"]
    for key in ("content", "summary", "stdout", "stderr"):
        if isinstance(data.get(key), str) and len(data[key]) > limit:
            data[key] = _clip(data[key], limit)
            data["context_shortened"] = True
    execution = data.get("execution")
    if isinstance(execution, dict) and isinstance(execution.get("stderr"), str):
        execution["stderr"] = _clip(execution["stderr"], limit)
    if tool_name != "run_tests" and isinstance(data.get("test_cases"), list) and len(data["test_cases"]) > 20:
        data["test_cases_omitted"] = len(data["test_cases"]) - 20
        data["test_cases"] = data["test_cases"][:20]
    for key in ("files", "matches"):
        if isinstance(data.get(key), list) and len(_json(data[key])) > limit:
            original_count = len(data[key])
            while len(data[key]) > 1 and len(_json(data[key])) > limit:
                data[key] = data[key][:max(1, len(data[key]) // 2)]
            data[key + "_omitted"] = original_count - len(data[key])
            data["context_shortened"] = True
    if tool_name == "run_command" and isinstance(data.get("command"), list):
        data["command"] = [_clip(item, 512) for item in data["command"]]
    return result


def compact_transcript_message(message, *, tool_name="unknown", limit=1200):
    """Shorten one recorded transcript message before re-injecting it via previous_attempt."""
    copy = deepcopy(message)
    if not isinstance(copy, dict):
        return copy
    role = copy.get("role")
    content = copy.get("content")
    if role == "assistant":
        if isinstance(content, str) and len(content) > limit:
            copy["content"] = _clip(content, limit)
        if isinstance(copy.get("tool_calls"), list):
            for call in copy["tool_calls"]:
                function = call.get("function") if isinstance(call, dict) else None
                if isinstance(function, dict) and function.get("name") in {"edit_file", "apply_patch", "replace_text"}:
                    function["arguments"] = _json(_arguments(call))
    elif role == "tool" and isinstance(content, str):
        try:
            observation = json.loads(content)
        except (ValueError, TypeError):
            observation = None
        if isinstance(observation, dict):
            copy["content"] = _json(_observation(observation, limit, tool_name))
        elif len(content) > limit:
            copy["content"] = _clip(content, limit)
    return copy


def _mask_tool_observation(observation: dict, tool_name: str, args: dict | None, limit: int) -> tuple[dict, bool]:
    """Replace heavy older tool output with a compact, recoverable placeholder."""
    if not isinstance(observation, dict) or observation.get("masked"):
        return observation, False
    # Keep concise errors visible so the model does not repeat the same mistake.
    if not observation.get("ok"):
        raw = _json(observation)
        if len(raw) <= limit:
            return observation, False
        clipped = deepcopy(observation)
        for key in ("error", "detail"):
            if isinstance(clipped.get(key), str) and len(clipped[key]) > limit:
                clipped[key] = _clip(clipped[key], limit)
        clipped["masked"] = True
        return clipped, True

    data = observation.get("result")
    if not isinstance(data, dict):
        return observation, False

    if tool_name == "read_file":
        content = data.get("content")
        if not isinstance(content, str) or len(content) <= 240:
            return observation, False
        digest = hashlib.sha256(content.encode("utf-8")).hexdigest()
        placeholder = {
            "path": data.get("path") or (args or {}).get("path"),
            "start_line": data.get("start_line", (args or {}).get("start_line", 1)),
            "end_line": data.get("end_line", (args or {}).get("end_line")),
            "total_lines": data.get("total_lines"),
            "chars": len(content),
            "sha256": digest,
            "note": "Content omitted to save context; call read_file to inspect again if needed.",
        }
        return {"ok": True, "masked": True, "result": {k: v for k, v in placeholder.items() if v is not None}}, True

    if tool_name in {"run_command", "run_tests"}:
        raw_len = len(_json(data))
        if raw_len <= 400:
            return observation, False
        kept = {
            key: data[key]
            for key in ("status", "exit_code", "cwd", "tests_run", "passed", "failed", "skipped", "observation_ref")
            if key in data
        }
        if isinstance(data.get("command"), list):
            kept["command"] = [_clip(str(part), 160) for part in data["command"][:12]]
        if isinstance(data.get("stderr"), str) and data["stderr"].strip() and data.get("exit_code") not in (None, 0):
            kept["stderr_preview"] = _clip(data["stderr"], min(400, limit // 2))
        kept["note"] = (
            "Detailed output omitted; call read_tool_result(observation_ref) if needed."
            if kept.get("observation_ref")
            else "Detailed output omitted to save context."
        )
        return {"ok": True, "masked": True, "result": kept}, True

    if tool_name == "list_files":
        files = data.get("files")
        if not isinstance(files, list) or len(_json(files)) <= 320:
            return observation, False
        return {
            "ok": True,
            "masked": True,
            "result": {
                "path": data.get("path") or (args or {}).get("path", "."),
                "count": len(files),
                "truncated": data.get("truncated", False),
                "note": "File listing omitted; call list_files again if needed.",
            },
        }, True

    if tool_name == "search_repo":
        matches = data.get("matches")
        if not isinstance(matches, list) or len(_json(matches)) <= 320:
            return observation, False
        return {
            "ok": True,
            "masked": True,
            "result": {
                "query": data.get("query") or (args or {}).get("query"),
                "match_count": len(matches),
                "truncated": data.get("truncated", False),
                "note": "Search matches omitted; call search_repo again if needed.",
            },
        }, True

    if len(_json(observation)) <= limit:
        return observation, False
    shortened = _observation(observation, limit, tool_name)
    if isinstance(shortened, dict):
        shortened["masked"] = True
    return shortened, True


def _mask_write_call_arguments(call: dict) -> tuple[dict, bool]:
    function = call.get("function")
    if not isinstance(function, dict):
        return call, False
    if function.get("name") not in {"edit_file", "apply_patch", "replace_text"}:
        return call, False
    raw_args = function.get("arguments")
    if not isinstance(raw_args, str) or len(raw_args) <= 240:
        return call, False
    try:
        parsed = json.loads(raw_args)
    except (ValueError, TypeError):
        return call, False
    if not isinstance(parsed, dict) or parsed.get("context_note"):
        return call, False
    compact = _arguments(call)
    updated = deepcopy(call)
    updated["function"]["arguments"] = _json(compact)
    return updated, True


def mask_old_observations(messages: list[dict], policy: RoleContextPolicy) -> tuple[list[dict], dict]:
    """Append-only below `policy.trigger_chars`; batch-mask older tool turns when above threshold.

    Preserves `messages[0..1]`, every assistant message (reasoning + handoffs), every user feedback message
    (including Coder session continuation), and the most recent `policy.recent_tool_turns` tool turns.
    """
    before = len(_json(messages))
    if not policy.enabled or len(messages) <= 2 or before <= policy.trigger_chars:
        return deepcopy(messages), {"before_chars": before, "after_chars": before, "compacted_turns": 0, "masked_tool_messages": 0}

    tool_turn_indices = [
        idx for idx in range(2, len(messages))
        if messages[idx].get("role") == "assistant" and messages[idx].get("tool_calls")
    ]
    cutoff = len(tool_turn_indices) - policy.recent_tool_turns
    if cutoff <= 0:
        return deepcopy(messages), {"before_chars": before, "after_chars": before, "compacted_turns": 0, "masked_tool_messages": 0}

    old_turn_set = set(tool_turn_indices[:cutoff])
    old_calls_by_id: dict[str, tuple[str, dict | None]] = {}
    output = deepcopy(messages)
    touched_turns: set[int] = set()
    masked_messages = 0

    for idx in old_turn_set:
        msg = output[idx]
        turn_changed = False
        new_calls = []
        for call in msg.get("tool_calls") or []:
            if not isinstance(call, dict):
                new_calls.append(call)
                continue
            fn = call.get("function") if isinstance(call.get("function"), dict) else {}
            name = str(fn.get("name") or "unknown")
            try:
                parsed_args = json.loads(fn.get("arguments") or "{}")
            except (ValueError, TypeError):
                parsed_args = None
            if call.get("id"):
                old_calls_by_id[str(call["id"])] = (name, parsed_args if isinstance(parsed_args, dict) else None)
            masked_call, call_changed = _mask_write_call_arguments(call)
            if call_changed:
                turn_changed = True
            new_calls.append(masked_call)
        msg["tool_calls"] = new_calls
        if turn_changed:
            touched_turns.add(idx)

    # Map tool_call_id -> owning assistant turn index for accurate compacted_turns count.
    call_owner: dict[str, int] = {
        str(call["id"]): idx
        for idx in old_turn_set
        for call in (output[idx].get("tool_calls") or [])
        if isinstance(call, dict) and call.get("id")
    }
    for idx in range(2, len(output)):
        msg = output[idx]
        if msg.get("role") != "tool":
            continue
        cid = str(msg.get("tool_call_id") or "")
        if cid not in old_calls_by_id:
            continue
        tool_name, parsed_args = old_calls_by_id[cid]
        content = msg.get("content")
        if not isinstance(content, str):
            continue
        try:
            observation = json.loads(content)
        except (ValueError, TypeError):
            continue
        masked_obs, changed = _mask_tool_observation(observation, tool_name, parsed_args, policy.max_old_tool_output_chars)
        if changed:
            msg["content"] = _json(masked_obs)
            masked_messages += 1
            if cid in call_owner:
                touched_turns.add(call_owner[cid])

    compacted_turns = len(touched_turns)
    after = len(_json(output))
    if after >= before:
        return deepcopy(messages), {"before_chars": before, "after_chars": before, "compacted_turns": 0, "masked_tool_messages": 0}
    return output, {
        "before_chars": before,
        "after_chars": after,
        "compacted_turns": compacted_turns,
        "masked_tool_messages": masked_messages,
    }


def find_active_read_in_messages(
    messages: list[dict],
    path: str,
    start_line: int,
    end_line: int | None,
    content_sha256: str,
) -> bool:
    """Return True iff an unmasked `read_file` observation with the exact same path/range/sha256 is already in `messages`."""
    read_requests: dict[str, tuple[str, int, int | None]] = {}
    for msg in messages[2:]:
        role = msg.get("role")
        if role == "assistant":
            for call in msg.get("tool_calls") or []:
                if not isinstance(call, dict):
                    continue
                fn = call.get("function") if isinstance(call.get("function"), dict) else {}
                if fn.get("name") != "read_file" or not call.get("id"):
                    continue
                try:
                    args = json.loads(fn.get("arguments") or "{}")
                except (ValueError, TypeError):
                    continue
                if isinstance(args, dict) and isinstance(args.get("path"), str):
                    read_requests[str(call["id"])] = (
                        args["path"],
                        int(args.get("start_line") or 1),
                        args.get("end_line"),
                    )
        elif role == "tool":
            cid = str(msg.get("tool_call_id") or "")
            req = read_requests.get(cid)
            if req != (path, start_line, end_line):
                continue
            content = msg.get("content")
            if not isinstance(content, str):
                continue
            try:
                obs = json.loads(content)
            except (ValueError, TypeError):
                continue
            if not isinstance(obs, dict) or not obs.get("ok") or obs.get("masked"):
                continue
            data = obs.get("result")
            if isinstance(data, dict) and isinstance(data.get("content"), str):
                if hashlib.sha256(data["content"].encode("utf-8")).hexdigest() == content_sha256:
                    return True
    return False


CONCISE_VERSION = "concise-v1"
CONCISE_GUIDANCE = (
    "\nBe concise: omit repetition and introductory prose. Preserve every required field, "
    "JSON key, acceptance criterion, constraint, API signature, code/diff and exact error string."
)

TEST_LOG_HEAD = 400  # ký tự đầu của log test giữ lại (lệnh, cấu hình)
TEST_LOG_TAIL = 2400  # ký tự cuối: kết quả, test fail, BUILD SUCCESS/FAILURE


def _tail_text(text, head=TEST_LOG_HEAD, tail=TEST_LOG_TAIL):
    if not isinstance(text, str) or len(text) <= head + tail + 80:
        return text
    return (text[:head] + f"\n[... {len(text) - head - tail} ký tự giữa log đã lược; bản đầy đủ trong run audit ...]\n"
            + text[-tail:])


def compact_test_messages(messages, limit):
    """Nén tin nhắn kết quả `run_tests` cho model kể cả khi context compaction tắt:
    giữ đủ count + mọi ca failed/error, rút gọn danh sách ca passed & lọc log Spring Boot/Maven/Mockito,
    bỏ `execution.stdout` trùng lặp. Bản đầy đủ vẫn giữ nguyên trong `observation_ref`."""
    from .command_output import compact_test_observation

    names = {}
    output = []
    for message in messages:
        if message.get("role") == "assistant":
            for call in message.get("tool_calls") or []:
                names[call.get("id")] = call.get("function", {}).get("name")
        if message.get("role") == "tool" and names.get(message.get("tool_call_id")) == "run_tests":
            try:
                observation = json.loads(message["content"])
            except (ValueError, TypeError, KeyError):
                output.append(message)
                continue
            if isinstance(observation, dict) and observation.get("masked"):
                output.append(message)
                continue
            compacted = compact_test_observation(observation, limit)
            if compacted is not observation:
                message = {**message, "content": _json(compacted)}
        output.append(message)
    return output


def compact_command_messages(messages, limit):
    """Cắt cứng stdout/stderr dài của run_command cho model kể cả khi context compaction tắt.

    Chạy tất định trên mọi tin nhắn tool thuộc run_command để bảo toàn KV-cache append-only;
    nội dung đầy đủ vẫn được lưu trong observation_ref cho read_tool_result và audit log.
    """
    from .command_output import compact_command_observation

    names = {}
    output = []
    for message in messages:
        if message.get("role") == "assistant":
            for call in message.get("tool_calls") or []:
                names[call.get("id")] = call.get("function", {}).get("name")
        tool_name = names.get(message.get("tool_call_id"))
        if message.get("role") == "tool" and tool_name == "run_command":
            try:
                observation = json.loads(message["content"])
            except (ValueError, TypeError, KeyError):
                output.append(message)
                continue
            if isinstance(observation, dict) and observation.get("masked"):
                output.append(message)
                continue
            compacted = compact_command_observation(observation, tool_name, limit)
            if compacted is not observation:
                message = {**message, "content": _json(compacted)}
        output.append(message)
    return output


def prepare_messages(messages, policy: RoleContextPolicy, *, file_validator=None):
    from .command_output import filter_messages
    from .prompt_hydrator import serialize_task_message

    before = len(_json(messages))
    source = filter_messages(messages) if policy.command_output_filter else deepcopy(messages)
    source = compact_test_messages(source, policy.max_tool_output_chars)
    source = compact_command_messages(source, policy.max_tool_output_chars)
    if policy.enabled and len(source) > 1:
        try:
            task = json.loads(source[1]["content"])
        except (ValueError, TypeError):
            task = None
        if isinstance(task, dict):
            compacted_task = compact_request(task)
            if compacted_task != task:
                source[1]["content"] = serialize_task_message(compacted_task, compact=False)
    if policy.concise_output and source and CONCISE_GUIDANCE not in source[0]["content"]:
        source[0]["content"] += CONCISE_GUIDANCE
    after = len(_json(source))
    return source, {
        "before_chars": before,
        "after_chars": after,
        "compacted_turns": 0,
        "masked_tool_messages": 0,
    }
