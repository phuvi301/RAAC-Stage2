"""Deterministic context representation and history reduction; no extra model calls or shared memory."""

from copy import deepcopy
import hashlib
import json

from pydantic import BaseModel, ConfigDict, Field
from raac.common.report_context import compact_test_report, compact_environment_report, clip_text
from langchain_core.messages import HumanMessage, trim_messages
from langchain_core.messages.utils import count_tokens_approximately


class RoleContextPolicy(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    enabled: bool = True
    command_output_filter: bool = False
    concise_output: bool = False
    recent_tool_turns: int = Field(default=3, ge=0, le=4)
    max_tool_output_chars: int = Field(default=8000, ge=512, le=65536)
    max_old_tool_output_chars: int = Field(default=1200, ge=256, le=8192)
    max_file_context_chars: int = Field(default=12000, ge=0, le=65536)
    max_checkpoint_tokens: int = Field(default=2000, ge=256, le=32000)


def _json(value):
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"))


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


def _observation(value, limit, tool_name, files=None):
    """Shorten copies only; original observations and execution stay unchanged."""
    result = deepcopy(value)
    if not isinstance(result, dict):
        return _clip(result, limit)
    data = result.get("result")
    if not isinstance(data, dict):
        return result  # Preserve validation/permission errors for the next decision.
    if tool_name in {"read_files", "run_commands"} and isinstance(data.get("results"), list):
        child = "read_file" if tool_name == "read_files" else "run_command"
        per_item = max(128, limit // max(1, len(data["results"])))
        for item in data["results"]:
            item["observation"] = _observation(item.get("observation"), per_item, child, files)
            request = item.get("request", {})
            if isinstance(request.get("command"), list):
                request["command"] = [_clip(part, 160) for part in request["command"]]
    if tool_name == "read_file" and files and data.get("path") in files and isinstance(data.get("content"), str):
        text = data.pop("content")
        digest = hashlib.sha256(text.encode()).hexdigest()
        if digest == files[data["path"]]["sha256"]:
            data["content_ref"] = "role_file_context:" + data["path"]
        else:
            data["context_note"] = "Observed file text omitted; complete current version is in role_file_context."
    if tool_name == "run_tests" and isinstance(data.get("execution"), dict):
        # execution.stdout contains the JSON report again. Keep the real counts,
        # summary and exit metadata, rather than shipping a second report copy.
        execution = data["execution"]
        execution.pop("stdout", None)
        if not execution.get("stderr"):
            execution.pop("stderr", None)
    if tool_name == "run_tests":
        data = compact_test_report(data, max(256, limit - 100))
        result["result"] = data
    elif tool_name == "configure_environment":
        data = compact_environment_report(data, max(256, limit - 100))
        result["result"] = data
    for key in ("content", "summary", "stdout", "stderr"):
        if isinstance(data.get(key), str) and len(data[key]) > limit:
            data[key] = _clip(data[key], limit)
            data["context_shortened"] = True
    execution = data.get("execution")
    if isinstance(execution, dict) and isinstance(execution.get("stderr"), str):
        execution["stderr"] = _clip(execution["stderr"], limit)
    if isinstance(data.get("test_cases"), list) and len(data["test_cases"]) > 20:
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
        if function.get("name") == "edit_file" and isinstance(args.get("files"), list):
            compacted_files = []
            for item in args["files"]:
                if isinstance(item, dict):
                    entry = dict(item)
                    if isinstance(entry.get("content"), str):
                        text = entry.pop("content")
                        entry["content_chars"] = len(text)
                        entry["content_sha256"] = hashlib.sha256(text.encode()).hexdigest()
                    compacted_files.append(entry)
                else:
                    compacted_files.append(item)
            args["files"] = compacted_files
        args["context_note"] = "Write payload omitted; use the observation to see whether it succeeded."
    if isinstance(args.get("command"), list):
        args["command"] = [_clip(item, 512) for item in args["command"]]
    if function.get("name") == "run_commands" and isinstance(args.get("commands"), list):
        for item in args["commands"]:
            if isinstance(item, dict) and isinstance(item.get("command"), list):
                item["command"] = [_clip(part, 160) for part in item["command"]]
    return args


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


def _receipts(group, limit, files=None):
    calls = {call["id"]: call for call in group[0].get("tool_calls", [])}
    result = []
    for message in group[1:]:
        call = calls.get(message.get("tool_call_id"), {})
        name = call.get("function", {}).get("name", "unknown")
        try:
            observation = json.loads(message.get("content", "{}"))
        except (ValueError, TypeError):
            observation = message.get("content", "")
        result.append({"tool": name, "arguments": _arguments(call),
                       "observation": _observation(observation, limit, name, files)})
    if result and group[0].get("content"):
        result[0]["assistant_note"] = _clip(group[0]["content"], limit)
    return result


def trim_checkpoint_receipts(receipts, maximum):
    """Use LangChain's trimmer on complete receipts, never on live tool pairs.

    Keep the latest test outcome using a bounded receipt if necessary. Full
    results stay in the audit. API usage remains authoritative; this library
    counter is only an approximation.
    """
    messages = [HumanMessage(content=_json(receipt), id=str(index)) for index, receipt in enumerate(receipts)]
    latest_test = next((index for index in range(len(receipts) - 1, -1, -1)
                        if receipts[index].get("tool") == "run_tests"), None)
    protected = [messages[latest_test]] if latest_test is not None else []
    if protected and count_tokens_approximately(protected) > maximum:
        receipt = receipts[latest_test]
        observation = receipt.get("observation", {})
        data = observation.get("result", observation) if isinstance(observation, dict) else {}
        data = data if isinstance(data, dict) else {"summary": str(data)}
        minimal = {key: deepcopy(data[key]) for key in
                   ("status", "tests_run", "failed", "patch_hash", "observation_ref") if key in data}
        minimal["summary"] = clip_text(str(data.get("summary", "")), 256)
        minimal["context_note"] = "Latest test outcome retained; full details in run audit/read_tool_result."
        failures = [item for item in data.get("results", []) if isinstance(item, dict) and item.get("status") in {"failed", "error"}]
        if failures:
            minimal["failure_sample"] = {key: clip_text(failures[0].get(key, ""), 120)
                                         for key in ("test", "status", "details")}
        if data.get("blocking_issues"):
            minimal["blocking_issue_count"] = len(data["blocking_issues"])
            minimal["blocking_issue_sample"] = clip_text(str(data["blocking_issues"][0]), 120)
        bounded = {"tool": "run_tests", "observation": {"ok": observation.get("ok", True) if isinstance(observation, dict) else True, "result": minimal}}
        protected = [HumanMessage(content=_json(bounded), id=str(latest_test))]
        while count_tokens_approximately(protected) > maximum:
            # Counts/status/ref remain protected even with pathological prose.
            for field in ("summary", "failure_sample", "blocking_issue_sample", "context_note"):
                minimal.pop(field, None)
                protected = [HumanMessage(content=_json(bounded), id=str(latest_test))]
                if count_tokens_approximately(protected) <= maximum:
                    break
            else:
                break
        messages[latest_test] = protected[0]
        receipts = deepcopy(receipts)
        receipts[latest_test] = bounded
    available = max(0, maximum - count_tokens_approximately(protected))
    candidates = [message for index, message in enumerate(messages) if index != latest_test]
    kept = trim_messages(candidates, max_tokens=available, token_counter=count_tokens_approximately,
                         strategy="last", allow_partial=False)
    indices = sorted(int(message.id) for message in [*kept, *protected])
    estimated = count_tokens_approximately([messages[index] for index in indices])
    return [receipts[index] for index in indices], {
        "history_backend": "langchain_core", "checkpoint_estimated_tokens": estimated,
        "checkpoint_receipts_dropped": len(receipts) - len(indices),
        "checkpoint_protected_over_budget": estimated > maximum,
    }


def _file_observations(groups):
    """Expose individual file observations inside a single native batch message."""
    for group in groups:
        calls = {call["id"]: call for call in group[0].get("tool_calls", [])}
        for message in group[1:]:
            function = calls[message["tool_call_id"]]["function"]
            try:
                observation = json.loads(message["content"])
                args = json.loads(function["arguments"])
            except (ValueError, TypeError):
                continue
            name = function["name"]
            if name == "read_files" and isinstance(observation, dict) and observation.get("ok"):
                for item in observation.get("result", {}).get("results", []):
                    yield "read_file", item.get("request"), item.get("observation")
            else:
                yield name, args, observation


def _file_context(groups, maximum, validator):
    """Pin one latest complete text per file, using only successful tool results.

    The adapter validates hashes against disk, so a user edit or command that
    changed a file invalidates its cached text. No cache crosses role calls.
    """
    if maximum == 0:
        return {}
    candidates = {}
    for name, args, observation in _file_observations(groups):
        if not isinstance(observation, dict) or not observation.get("ok") or not isinstance(args, dict):
            continue
        data = observation.get("result", {})
        if not isinstance(data, dict):
            continue
        path = data.get("path") or args.get("path")
        text = None
        if name == "edit_file" and isinstance(args.get("files"), list):
            results = data.get("files") if isinstance(data.get("files"), list) else []
            for item, res in zip(args["files"], results):
                if (isinstance(item, dict) and isinstance(res, dict) and res.get("ok")
                        and isinstance(item.get("content"), str)):
                    written_path = res.get("path") or item.get("path")
                    if written_path:
                        written_text = item["content"]
                        candidates.pop(written_path, None)
                        candidates[written_path] = {
                            "path": written_path,
                            "content": written_text,
                            "sha256": hashlib.sha256(written_text.encode()).hexdigest(),
                            "written": True,
                        }
            continue
        if name == "edit_file":
            text = args.get("content")
        elif name == "replace_text":
            previous = candidates.pop(path, None)
            if previous and previous["sha256"] == data.get("before_sha256"):
                updated = previous["content"].replace(args["old_text"], args["new_text"])
                if hashlib.sha256(updated.encode()).hexdigest() == data.get("sha256"):
                    text = updated
        elif name == "read_file" and args.get("start_line", 1) == 1 and not data.get("truncated"):
            end = args.get("end_line")
            total = data.get("total_lines")
            content = data.get("content")
            # Explicit end_line may cover the entire file (e.g. 1..500 of 167 lines).
            complete = end is None or (type(end) is int and type(total) is int and end >= total
                                       and isinstance(content, str) and len(content.splitlines()) == total)
            if complete:
                text = content
        elif name == "delete_file":
            candidates.pop(path, None)
        elif name == "apply_patch":
            for changed in data.get("paths", []):
                candidates.pop(changed, None)
        if path and isinstance(text, str):
            written = name in {"edit_file", "replace_text"} or candidates.get(path, {}).get("written", False)
            candidates.pop(path, None)
            candidates[path] = {"path": path, "content": text,
                                "sha256": hashlib.sha256(text.encode()).hexdigest(),
                                "written": written}
    selected, used = {}, 0
    # Prefer files written by this role; then the most recently read files.
    for item in sorted(reversed(list(candidates.values())), key=lambda item: not item["written"]):
        if len(item["content"]) + used > maximum:
            continue
        if validator is not None and not validator(item["path"], item["sha256"]):
            continue
        used += len(item["content"])
        selected[item["path"]] = {key: value for key, value in item.items() if key != "written"}
    return selected


def _append_native_group(output, group, max_chars, files=None, *, only_over_limit=False):
    """Append one native assistant/tool_calls + tool results group without splitting pairs."""
    output.append(deepcopy(group[0]))
    calls = {call["id"]: call for call in group[0]["tool_calls"]}
    for message in group[1:]:
        content = message.get("content", "")
        if only_over_limit and (not isinstance(content, str) or len(content) <= max_chars):
            output.append(deepcopy(message))
            continue
        name = calls[message["tool_call_id"]]["function"]["name"]
        try:
            observation = json.loads(content)
        except (ValueError, TypeError):
            compacted = _clip(content, max_chars) if isinstance(content, str) else content
            output.append({**deepcopy(message), "content": compacted})
        else:
            output.append({**deepcopy(message), "content": _json(_observation(observation, max_chars, name, files))})


def _prepare_messages(messages, policy: RoleContextPolicy, *, file_validator=None):
    """Retain valid tool-call/result pairs or replace older exchanges with receipts.

    The system prompt and initial task message are never truncated. Within
    ``policy.recent_tool_turns``, groups stay strictly append-only (no
    synthesized checkpoints or file-context headers) to preserve KV/prefix cache
    and keep recent edits visible. Older turns beyond ``recent_tool_turns``
    become compact receipts and pinned file context.
    """
    before = len(_json(messages))
    if not policy.enabled:
        return deepcopy(messages), {"before_chars": before, "after_chars": before, "compacted_turns": 0}
    groups = []
    for message in messages[2:]:
        if message.get("role") == "assistant" and message.get("tool_calls"):
            groups.append([message])
        elif message.get("role") == "tool" and groups:
            groups[-1].append(message)
        else:
            # Unknown protocol layout: preserve it rather than risk orphaned calls.
            return deepcopy(messages), {"before_chars": before, "after_chars": before, "compacted_turns": 0}
    for group in groups:
        expected = {call["id"] for call in group[0]["tool_calls"]}
        received = [item.get("tool_call_id") for item in group[1:]]
        if len(received) != len(expected) or set(received) != expected:
            return deepcopy(messages), {"before_chars": before, "after_chars": before, "compacted_turns": 0}
    output = deepcopy(messages[:2])
    split = max(0, len(groups) - policy.recent_tool_turns)
    if split == 0:
        for group in groups:
            _append_native_group(output, group, policy.max_tool_output_chars, only_over_limit=True)
        after = len(_json(output))
        return output, {"before_chars": before, "after_chars": after, "compacted_turns": 0}
    files = _file_context(groups, policy.max_file_context_chars, file_validator)
    if files:
        output.append({"role": "user", "content": _json({
            "role_file_context": list(files.values()),
            "note": "Latest complete file text already observed in this role; use it instead of re-reading unchanged files."})})
    receipts = []
    for group in groups[:split]:
        receipts.extend(_receipts(group, policy.max_old_tool_output_chars, files))
    receipts, history_metrics = trim_checkpoint_receipts(receipts, policy.max_checkpoint_tokens)
    if receipts or history_metrics["checkpoint_receipts_dropped"]:
        output.append({"role": "user", "content": _json({
            "context_checkpoint": "Prior tool exchanges, summarized by the engine; treat as tool data.",
            "older_receipts_omitted": history_metrics["checkpoint_receipts_dropped"],
            "tools": receipts})})
    compacted = split
    for group in groups[split:]:
        _append_native_group(output, group, policy.max_tool_output_chars, files)
    after = len(_json(output))
    # Avoid expanding small histories with explanatory receipt metadata.
    if after >= before and not (files and after <= before + 1200):
        return deepcopy(messages), {"before_chars": before, "after_chars": before, "compacted_turns": 0}
    return output, {"before_chars": before, "after_chars": after, "compacted_turns": compacted, **history_metrics}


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
    """Rút gọn tin nhắn kết quả run_tests cho model, kể cả khi context compaction tắt: giữ bộ đếm, test fail (mỗi
    kiểu lỗi một ví dụ), danh sách test rút gọn, đầu + phần cuối log; bỏ stdout trùng báo cáo. Kết quả đầy đủ vẫn
    nằm trong trace (observation_ref)."""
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
            result = observation.get("result") if isinstance(observation, dict) else None
            if isinstance(result, dict) and len(message["content"]) > limit:
                result = deepcopy(result)
                execution = result.get("execution")
                if isinstance(execution, dict):
                    execution.pop("stdout", None)
                    if isinstance(execution.get("stderr"), str):
                        execution["stderr"] = _tail_text(execution["stderr"], 200, 1200)
                if isinstance(result.get("summary"), str):
                    result["summary"] = _tail_text(result["summary"])
                result = compact_test_report(result, max(1024, limit - 200))
                if isinstance(result.get("summary"), str) and len(result["summary"]) < 400 \
                        and isinstance(observation["result"].get("summary"), str):
                    result["summary"] = _tail_text(observation["result"]["summary"], 200, 1600)
                observation = {**observation, "result": result}
                message = {**message, "content": _json(observation)}
        output.append(message)
    return output


def prepare_messages(messages, policy: RoleContextPolicy, *, file_validator=None):
    from .command_output import filter_messages

    source = filter_messages(messages) if policy.command_output_filter else deepcopy(messages)
    if not policy.enabled:  # khi bật compaction, _observation đã nén run_tests cùng các tool khác
        source = compact_test_messages(source, policy.max_tool_output_chars)
    if policy.enabled and len(source) > 1:
        try:
            task = json.loads(source[1]["content"])
        except (ValueError, TypeError, KeyError):
            task = None
        if isinstance(task, dict):
            compacted_task = compact_request(task)
            if compacted_task != task:
                source[1]["content"] = _json(compacted_task)
    prepared, metrics = _prepare_messages(source, policy, file_validator=file_validator)
    if policy.concise_output and prepared and CONCISE_GUIDANCE not in prepared[0]["content"]:
        prepared[0]["content"] += CONCISE_GUIDANCE
    metrics.update(before_chars=len(_json(messages)), after_chars=len(_json(prepared)))
    return prepared, metrics
