"""Theo dõi một run MAS từ results/<run_id>/llm.jsonl để vẽ graph trên web: role nào đang chạy/đã xong/bị bỏ qua,
token và số lần gọi model của từng role, tool gần nhất, tổng token, trạng thái kết thúc.

Đọc nối tiếp từ vị trí đã đọc (log có thể vài chục MB), không đọc lại từ đầu mỗi lần hỏi.
Graph lấy từ topology khai báo của level (raac.common.trace_web.topology_payload), gộp các nút không phải role
(check, limit, result...) để chỉ còn cạnh giữa các role.
"""

import json
import threading
from pathlib import Path

from raac.common.trace_web import topology_payload

TOPOLOGY_BY_LEVEL = {"L1": "fixed-workflow", "L2": "linear-routed"}


def role_graph(name: str) -> dict:
    """Các role theo thứ tự khai báo và cạnh role -> role (đi xuyên qua nút không phải role)."""
    payload = topology_payload(name)
    roles = {step["node_id"]: step["role"] for step in payload["steps"]}
    order = [step["node_id"] for step in payload["steps"] if step["role"]]
    outgoing: dict[str, list[str]] = {}
    for source, target in payload["edges"]:
        outgoing.setdefault(source, []).append(target)

    def reach(node, seen=()):
        if roles.get(node):
            return {node}
        found = set()
        for nxt in outgoing.get(node, []):
            if nxt not in seen:
                found |= reach(nxt, (*seen, node))
        return found
    edges = sorted({(source, target) for source in order for nxt in outgoing.get(source, [])
                    for target in reach(nxt) if target != source},
                   key=lambda edge: (order.index(edge[0]), order.index(edge[1])))
    return {"topology": payload["topology_id"], "layout": payload["layout"],
            "nodes": [{"id": node, "role": roles[node]} for node in order], "edges": [list(edge) for edge in edges]}


class MasLive:
    def __init__(self, path: Path, level: str | None = None, topology: str | None = None):
        self.path = Path(path)
        self.offset = 0
        self.lock = threading.Lock()
        self.level, self.topology = level, topology
        self.agents: dict[str, dict] = {}
        self.sequence: list[str] = []  # thứ tự role được kích hoạt
        self.status, self.stop_reason, self.started_at, self.updated_at = "running", None, None, None
        self.resumed_from: dict | None = None
        self.totals = {"prompt_tokens": 0, "completion_tokens": 0, "cached_tokens": 0, "calls": 0}

    def _agent(self, key: str) -> dict:
        return self.agents.setdefault(key.lower(), {"status": "idle", "calls": 0, "prompt_tokens": 0,
                                                    "completion_tokens": 0, "cached_tokens": 0,
                                                    "runs": 0, "last": "", "context": None})

    def _apply(self, event: dict) -> None:
        kind = event.get("event")
        agent = str(event.get("agent_id") or event.get("role") or "").lower()
        self.updated_at = event.get("timestamp") or self.updated_at
        if kind == "run_started":
            self.started_at = event.get("timestamp")
            decision = event.get("decision") or {}
            self.level = self.level or event.get("level")
            self.topology = self.topology or decision.get("topology")
        elif kind == "resumed_from_node":
            entry = str(event.get("entry_node") or "").lower()
            src = str(event.get("source_run_id") or "")
            self.resumed_from = {"entry_node": entry, "source_run_id": src}
            order = ("analyst", "planner", "coder", "tester", "reviewer")
            if entry in order:
                for prev in order[:order.index(entry)]:
                    item = self._agent(prev)
                    if item["status"] == "idle":
                        item["status"] = "skipped"
                        item["last"] = f"dùng lại ({src})" if src else "dùng lại"
        elif kind == "agent_started" and agent:
            item = self._agent(agent)
            item.update(status="running", runs=item["runs"] + 1, last="bắt đầu")
            self.sequence.append(agent)
        elif kind == "agent_completed" and agent:
            self._agent(agent)["status"] = "done"
        elif kind in ("agent_failed", "agent_paused") and agent:
            self._agent(agent)["status"] = "failed" if kind == "agent_failed" else "running"
        elif kind == "agent_skipped" and agent:
            self._agent(agent)["status"] = "skipped"
        elif kind == "context_metrics" and agent:
            after = event.get("after") or {}
            before = event.get("before") or {}
            after_total = after.get("total") or {}
            before_total = before.get("total") or {}
            groups = {k: (v or {}).get("chars", 0) for k, v in (after.get("groups") or {}).items()}
            groups["tool_schemas"] = (after.get("tool_schemas") or {}).get("chars", 0)
            self._agent(agent)["context"] = {
                "turn": event.get("turn"),
                "round": event.get("round"),
                "chars": after_total.get("chars", 0),
                "before_chars": before_total.get("chars", 0),
                "estimated_tokens": after_total.get("estimated_tokens", 0),
                "compaction_enabled": bool((event.get("policy") or {}).get("enabled")),
                "groups": groups,
                "model": (event.get("model_settings") or {}).get("model"),
                "at": event.get("timestamp"),
            }
        elif kind == "llm_call" and agent:
            usage = event.get("usage") or {}
            item = self._agent(agent)
            for key in ("prompt_tokens", "completion_tokens"):
                item[key] += usage.get(key) or 0
                self.totals[key] += usage.get(key) or 0
            cached = usage.get("cached_tokens")
            if cached is None and isinstance(usage.get("prompt_tokens_details"), dict):
                cached = usage["prompt_tokens_details"].get("cached_tokens")
            if isinstance(cached, (int, float)) and cached > 0:
                item["cached_tokens"] += int(cached)
                self.totals["cached_tokens"] += int(cached)
            item["calls"] += 1
            self.totals["calls"] += 1
            if item.get("context") is not None and usage.get("prompt_tokens") is not None:
                item["context"]["prompt_tokens"] = usage.get("prompt_tokens")
                item["context"]["completion_tokens"] = usage.get("completion_tokens")
                if isinstance(cached, (int, float)):
                    item["context"]["cached_tokens"] = int(cached)
            if event.get("requested_model"):
                item["model"] = event.get("requested_model")
        elif kind == "tool_call_started" and agent:
            self._agent(agent)["last"] = str(event.get("tool_name") or "")
        elif kind == "approval_requested" and agent:
            self._agent(agent)["last"] = "chờ duyệt lệnh"
        elif kind in ("run_completed", "run_failed", "run_cancelled"):
            self.status = {"run_completed": event.get("status") or "completed",
                           "run_failed": "failed", "run_cancelled": "cancelled"}[kind]
            self.stop_reason = event.get("stop_reason")
            for item in self.agents.values():
                if item["status"] == "running":
                    item["status"] = "done" if kind == "run_completed" else "failed"

    def update(self) -> None:
        with self.lock:
            if not self.path.is_file():
                return
            with self.path.open("rb") as handle:
                handle.seek(self.offset)
                for raw in handle:
                    if not raw.endswith(b"\n"):
                        break  # dòng đang ghi dở: đọc ở lần sau
                    self.offset += len(raw)
                    try:
                        self._apply(json.loads(raw))
                    except ValueError:
                        continue

    def snapshot(self) -> dict:
        self.update()
        name = self.topology if self.topology and self.level == "L3" else TOPOLOGY_BY_LEVEL.get(self.level or "",
                                                                                               self.topology or "chain")
        try:
            graph = role_graph(name)
        except (ValueError, KeyError):
            graph = {"topology": name, "layout": "chain", "nodes": [{"id": k, "role": k.capitalize()}
                                                                    for k in dict.fromkeys(self.sequence)], "edges": []}
        for node in graph["nodes"]:
            node["agent"] = node["id"].lower() if node["id"].lower() in self.agents else str(node["role"]).lower()
            node.update(self.agents.get(node["id"].lower()) or self.agents.get(str(node["role"]).lower())
                        or {"status": "idle", "calls": 0, "prompt_tokens": 0, "completion_tokens": 0,
                            "cached_tokens": 0, "runs": 0, "last": "", "context": None})
        return {"run_id": self.path.parent.name, "level": self.level, "status": self.status,
                "stop_reason": self.stop_reason, "resumed_from": self.resumed_from,
                "started_at": self.started_at, "updated_at": self.updated_at,
                "totals": self.totals, "sequence": self.sequence[-30:], **graph}


def handoffs(path: Path, agent: str) -> list[dict]:
    """Các lần bàn giao (agent_completed.output) và lần lỗi (agent_failed) của một role trong run, theo thứ tự.
    Quét file theo yêu cầu; chỉ parse dòng có sự kiện liên quan."""
    key = agent.lower()
    found = []
    with Path(path).open("rb") as handle:
        for raw in handle:
            if b'"agent_completed"' not in raw and b'"agent_failed"' not in raw:
                continue
            try:
                event = json.loads(raw)
            except ValueError:
                continue
            if str(event.get("agent_id") or event.get("role") or "").lower() != key:
                continue
            if event.get("event") == "agent_completed":
                found.append({"status": "done", "at": event.get("timestamp"), "round": event.get("round"),
                              "output": event.get("output")})
            elif event.get("event") == "agent_failed":
                found.append({"status": "failed", "at": event.get("timestamp"), "round": event.get("round"),
                              "error": {k: event.get(k) for k in ("error_kind", "error", "message") if event.get(k)}})
    return found


def inputs(path: Path, agent: str) -> list[dict]:
    """Đầu vào của role mỗi lần được kích hoạt: request đầu tiên gửi model (system prompt + nội dung user, thường là
    JSON gồm requirement/artifacts/incoming_message...). Chỉ parse dòng llm_request của đúng role."""
    key = agent.lower()
    needles = [f'"agent_id": "{key}"'.encode(), f'"agent_id":"{key}"'.encode()]
    found, seen = [], set()
    with Path(path).open("rb") as handle:
        for raw in handle:
            if b'"llm_request"' not in raw or not any(needle in raw for needle in needles):
                continue
            try:
                event = json.loads(raw)
            except ValueError:
                continue
            call = event.get("agent_call_id")
            if event.get("event") != "llm_request" or call in seen:
                continue
            seen.add(call)
            messages = (event.get("request") or {}).get("messages") or []
            system = next((m.get("content") for m in messages if m.get("role") == "system"), "")
            user = next((m.get("content") for m in messages if m.get("role") == "user"), "")
            try:
                content = json.loads(user) if isinstance(user, str) else user
            except ValueError:
                content = user
            found.append({"at": event.get("timestamp"), "round": event.get("round"), "system": system,
                          "input": content, "input_chars": len(user) if isinstance(user, str) else None,
                          "model": (event.get("request") or {}).get("model")})
    return found


MAX_MSG_DISPLAY_CHARS = 200_000


def _describe_tool_call(tc: dict) -> str:
    fn = tc.get("function") if isinstance(tc, dict) else {}
    fn = fn if isinstance(fn, dict) else {}
    name = str(fn.get("name") or tc.get("name") or "tool")
    raw = fn.get("arguments") or tc.get("arguments") or ""
    raw_str = raw if isinstance(raw, str) else json.dumps(raw, ensure_ascii=False)
    hint = ""
    try:
        parsed = json.loads(raw_str) if isinstance(raw, str) else raw
        if isinstance(parsed, dict):
            if "path" in parsed:
                hint = str(parsed["path"])
            elif "paths" in parsed and isinstance(parsed["paths"], list):
                hint = ", ".join(str(p) for p in parsed["paths"][:3]) + ("…" if len(parsed["paths"]) > 3 else "")
            elif "command" in parsed:
                cmd = parsed["command"]
                hint = " ".join(str(x) for x in cmd) if isinstance(cmd, list) else str(cmd)
            elif "commands" in parsed and isinstance(parsed["commands"], list):
                hint = f"{len(parsed['commands'])} lệnh"
            elif "query" in parsed:
                hint = str(parsed["query"])
            elif "pattern" in parsed:
                hint = str(parsed["pattern"])
    except (ValueError, TypeError):
        pass
    hint = hint[:60] + ("…" if len(hint) > 60 else "")
    return f"{name}({hint})" if hint else f"{name}()"


def _message_entry(
    idx: int,
    message: dict,
    tool_names_by_id: dict[str, str],
    *,
    full: bool = False,
    diff_status: str | None = None,
) -> dict:
    role = str(message.get("role") or "unknown")
    group = ("system" if role == "system" else "task_handoff" if idx == 1 and role == "user"
             else "assistant_history" if role == "assistant" else "tool_results" if role == "tool"
             else "synthesized_context")
    raw_serialized = json.dumps(message, ensure_ascii=False, separators=(",", ":"))
    chars = len(raw_serialized)
    tcs = message.get("tool_calls") or []
    if role == "system":
        label = "System prompt"
        body = str(message.get("content") or "")
    elif role == "user" and idx == 1:
        label = "Đầu vào task / handoff"
        body = str(message.get("content") or "")
    elif role == "assistant":
        if tcs:
            parts = [_describe_tool_call(tc) for tc in tcs if isinstance(tc, dict)]
            label = "Gọi tool: " + "; ".join(parts)
            text = str(message.get("content") or "").strip()
            blocks = ([text, ""] if text else [])
            for tc in tcs:
                if not isinstance(tc, dict):
                    continue
                fn = tc.get("function") or {}
                blocks.append(f"### {fn.get('name') or tc.get('name') or 'tool'} (id={tc.get('id') or ''})")
                args = fn.get("arguments") or tc.get("arguments") or ""
                if isinstance(args, str):
                    try:
                        args = json.dumps(json.loads(args), ensure_ascii=False, indent=2)
                    except ValueError:
                        pass
                else:
                    args = json.dumps(args, ensure_ascii=False, indent=2)
                blocks.append(args)
            body = "\n".join(blocks)
        else:
            label = "Phản hồi assistant"
            body = str(message.get("content") or "")
    elif role == "tool":
        cid = str(message.get("tool_call_id") or "")
        tname = tool_names_by_id.get(cid) or "tool"
        body = str(message.get("content") or "")
        status_note = ""
        try:
            parsed = json.loads(body)
            if isinstance(parsed, dict) and "ok" in parsed:
                status_note = " · ok" if parsed.get("ok") else " · LỖI"
        except ValueError:
            pass
        label = f"Kết quả {tname}{status_note}"
    else:
        label = f"Tin nhắn ({role})"
        body = str(message.get("content") or "")
    preview = " ".join(body[:220].split())
    truncated = (not full) and len(body) > MAX_MSG_DISPLAY_CHARS
    if truncated:
        body = body[:MAX_MSG_DISPLAY_CHARS] + f"\n\n... [cắt bớt, tổng {len(body):,} ký tự]"
    return {
        "index": idx, "role": role, "group": group, "chars": chars,
        "estimated_tokens": (chars + 3) // 4, "label": label, "preview": preview,
        "content": body, "truncated": truncated, "diff_status": diff_status,
    }


def _canonical(value) -> str:
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"), sort_keys=True)


def _format_response(resp_event: dict | None, *, full: bool = False) -> dict | None:
    if not isinstance(resp_event, dict):
        return None
    msg = resp_event.get("message") if isinstance(resp_event.get("message"), dict) else {}
    content = str(msg.get("content") or "")
    raw_calls = msg.get("tool_calls") or []
    tool_calls = []
    for tc in raw_calls:
        if not isinstance(tc, dict):
            continue
        fn = tc.get("function") or {}
        args = fn.get("arguments") if "arguments" in fn else tc.get("arguments", "")
        if isinstance(args, str):
            try:
                args_pretty = json.dumps(json.loads(args), ensure_ascii=False, indent=2)
            except ValueError:
                args_pretty = args
        else:
            args_pretty = json.dumps(args, ensure_ascii=False, indent=2)
        tool_calls.append({
            "id": str(tc.get("id") or ""),
            "name": str(fn.get("name") or tc.get("name") or "tool"),
            "summary": _describe_tool_call(tc),
            "arguments": args_pretty,
        })
    truncated = (not full) and len(content) > MAX_MSG_DISPLAY_CHARS
    display_content = (
        content[:MAX_MSG_DISPLAY_CHARS] + f"\n\n... [cắt bớt, tổng {len(content):,} ký tự]"
        if truncated else content
    )
    raw_chars = len(json.dumps(msg, ensure_ascii=False, separators=(",", ":")))
    return {
        "finish_reason": resp_event.get("finish_reason"),
        "served_model": resp_event.get("served_model"),
        "attempt": resp_event.get("attempt"),
        "at": resp_event.get("timestamp"),
        "content": display_content,
        "truncated": truncated,
        "tool_calls": tool_calls,
        "chars": raw_chars,
    }


def _format_tool_schemas(tools: list[dict]) -> list[dict]:
    items = []
    for tool in tools:
        if not isinstance(tool, dict):
            continue
        fn = tool.get("function") if isinstance(tool.get("function"), dict) else tool
        name = str(fn.get("name") or "")
        desc = str(fn.get("description") or "")
        serialized = json.dumps(tool, ensure_ascii=False, separators=(",", ":"))
        items.append({
            "name": name,
            "description": desc,
            "chars": len(serialized),
            "estimated_tokens": (len(serialized) + 3) // 4,
            "schema": json.dumps(tool, ensure_ascii=False, indent=2),
        })
    return items


def _compute_turn_diff(
    cur_req: dict,
    prev_req: dict | None,
    prev_slot: dict | None,
) -> tuple[list[str | None], dict]:
    cur_msgs = cur_req.get("messages") or []
    if prev_req is None or prev_slot is None:
        return [None] * len(cur_msgs), {
            "has_prev": False, "prev_index": None, "prev_turn": None,
            "prefix_unchanged": 0, "same_count": 0, "modified_count": 0,
            "added_count": len(cur_msgs), "removed_count": 0,
            "prefix_broken": False, "tools_changed": False,
        }
    prev_msgs = prev_req.get("messages") or []
    statuses: list[str | None] = []
    prefix_unchanged = 0
    prefix_alive = True
    same_count = 0
    modified_count = 0
    added_count = 0
    for idx, msg in enumerate(cur_msgs):
        if idx < len(prev_msgs):
            if _canonical(msg) == _canonical(prev_msgs[idx]):
                statuses.append("same")
                same_count += 1
                if prefix_alive:
                    prefix_unchanged += 1
            else:
                statuses.append("modified")
                modified_count += 1
                prefix_alive = False
        else:
            statuses.append("added")
            added_count += 1
            prefix_alive = False
    removed_count = max(0, len(prev_msgs) - len(cur_msgs))
    tools_changed = _canonical(cur_req.get("tools") or []) != _canonical(prev_req.get("tools") or [])
    prefix_broken = (prefix_unchanged < len(prev_msgs)) or tools_changed
    return statuses, {
        "has_prev": True,
        "prev_index": prev_slot.get("index"),
        "prev_turn": prev_slot.get("turn"),
        "prefix_unchanged": prefix_unchanged,
        "prev_message_count": len(prev_msgs),
        "same_count": same_count,
        "modified_count": modified_count,
        "added_count": added_count,
        "removed_count": removed_count,
        "prefix_broken": prefix_broken,
        "tools_changed": tools_changed,
    }


def _fallback_groups(messages: list[dict], tools: list[dict]) -> tuple[dict[str, int], int]:
    groups = {name: 0 for name in ("system", "task_handoff", "assistant_history", "tool_results", "synthesized_context")}
    for idx, msg in enumerate(messages):
        role = msg.get("role")
        name = ("system" if role == "system" else "task_handoff" if idx == 1 and role == "user"
                else "assistant_history" if role == "assistant" else "tool_results" if role == "tool"
                else "synthesized_context")
        groups[name] += len(json.dumps(msg, ensure_ascii=False, separators=(",", ":")))
    groups["tool_schemas"] = len(json.dumps(tools, ensure_ascii=False, separators=(",", ":"))) if tools else 0
    total = sum(groups.values())
    return groups, total


def _scan_agent_turns(path: Path, agent: str) -> tuple[str, list[dict], list[dict | None], list[dict | None]]:
    key = agent.lower()
    needles = (f'"agent_id": "{key}"'.encode(), f'"agent_id":"{key}"'.encode())
    event_markers = (b'"context_metrics"', b'"llm_request"', b'"llm_call"', b'"llm_response"')

    turns: list[dict] = []
    by_key: dict[tuple, dict] = {}
    requests_by_index: list[dict | None] = []
    responses_by_index: list[dict | None] = []
    activations: dict[str, int] = {}

    def get_slot(event: dict) -> dict:
        call_id = str(event.get("agent_call_id") or "")
        if call_id not in activations:
            activations[call_id] = len(activations) + 1
        llm_id = event.get("llm_call_id")
        slot_key = ("id", llm_id) if llm_id else ("turn", call_id, event.get("turn"))
        slot = by_key.get(slot_key)
        if slot is None:
            idx = len(turns)
            slot = {
                "index": idx, "activation": activations[call_id], "agent_call_id": call_id,
                "llm_call_id": llm_id,
                "round": event.get("round"), "turn": event.get("turn"), "at": event.get("timestamp"),
                "model": (event.get("model_settings") or {}).get("model"),
                "compaction_enabled": None, "before_chars": None, "after_chars": None,
                "saved_chars": 0, "estimated_tokens": None, "groups": {},
                "prompt_tokens": None, "completion_tokens": None, "cached_tokens": None,
                "latency_ms": None, "status": "streaming", "error": None,
                "finish_reason": None, "served_model": None,
                "tool_choice": None, "temperature": None, "max_tokens": None,
                "message_count": 0, "tool_count": 0,
                "delta_chars": None, "last_action": "",
            }
            turns.append(slot)
            requests_by_index.append(None)
            responses_by_index.append(None)
            by_key[slot_key] = slot
        return slot

    with Path(path).open("rb") as handle:
        for raw in handle:
            if not raw.endswith(b"\n"):
                break
            if not any(m in raw for m in event_markers):
                continue
            if not any(n in raw for n in needles):
                # fallback cho log cũ dùng role thay agent_id
                if key.encode() not in raw.lower():
                    continue
            try:
                event = json.loads(raw)
            except ValueError:
                continue
            if str(event.get("agent_id") or event.get("role") or "").lower() != key:
                continue
            kind = event.get("event")
            if kind == "context_metrics":
                slot = get_slot(event)
                before = event.get("before") or {}
                after = event.get("after") or {}
                b_chars = (before.get("total") or {}).get("chars")
                a_chars = (after.get("total") or {}).get("chars")
                groups = {k: (v or {}).get("chars", 0) for k, v in (after.get("groups") or {}).items()}
                groups["tool_schemas"] = (after.get("tool_schemas") or {}).get("chars", 0)
                slot.update(
                    compaction_enabled=bool((event.get("policy") or {}).get("enabled")),
                    before_chars=b_chars, after_chars=a_chars,
                    saved_chars=max(0, (b_chars or 0) - (a_chars or 0)),
                    estimated_tokens=(after.get("total") or {}).get("estimated_tokens"),
                    groups=groups,
                    at=slot["at"] or event.get("timestamp"),
                    model=slot["model"] or (event.get("model_settings") or {}).get("model"),
                )
            elif kind == "llm_request":
                slot = get_slot(event)
                req = event.get("request") or {}
                msgs = req.get("messages") or []
                tools = req.get("tools") or []
                requests_by_index[slot["index"]] = req
                slot["message_count"] = len(msgs)
                slot["tool_count"] = len(tools)
                slot["model"] = req.get("model") or slot["model"]
                slot["tool_choice"] = req.get("tool_choice")
                slot["temperature"] = req.get("temperature")
                slot["max_tokens"] = req.get("max_tokens")
                slot["at"] = slot["at"] or event.get("timestamp")
                if slot["after_chars"] is None:
                    groups, total = _fallback_groups(msgs, tools)
                    slot["groups"] = groups
                    slot["after_chars"] = total
                    slot["before_chars"] = total
                    slot["estimated_tokens"] = (total + 3) // 4
                if len(msgs) > 2:
                    last = msgs[-1]
                    if last.get("role") == "tool":
                        prev_tc = next((tc for m in reversed(msgs[:-1]) if m.get("role") == "assistant"
                                        for tc in (m.get("tool_calls") or [])
                                        if tc.get("id") == last.get("tool_call_id")), None)
                        slot["last_action"] = ("← " + _describe_tool_call(prev_tc)) if prev_tc else "← tool result"
                    elif last.get("role") == "assistant" and last.get("tool_calls"):
                        slot["last_action"] = "→ " + _describe_tool_call(last["tool_calls"][-1])
                    else:
                        slot["last_action"] = str(last.get("role") or "")
                else:
                    slot["last_action"] = "khởi tạo"
            elif kind == "llm_call":
                slot = get_slot(event)
                usage = event.get("usage") or {}
                slot["prompt_tokens"] = usage.get("prompt_tokens")
                slot["completion_tokens"] = usage.get("completion_tokens")
                if usage.get("cached_tokens") is not None:
                    slot["cached_tokens"] = usage.get("cached_tokens")
                slot["latency_ms"] = event.get("latency_ms")
                slot["status"] = event.get("status")
                slot["error"] = event.get("error")
                if event.get("requested_model"):
                    slot["model"] = event.get("requested_model")
            elif kind == "llm_response":
                slot = get_slot(event)
                responses_by_index[slot["index"]] = event
                slot["finish_reason"] = event.get("finish_reason")
                slot["served_model"] = event.get("served_model")

    # Tính chênh lệch dung lượng giữa các lượt trong cùng activation
    prev_by_act: dict[str, int] = {}
    for slot in turns:
        act = slot["agent_call_id"]
        cur = slot.get("after_chars")
        if cur is not None and act in prev_by_act:
            slot["delta_chars"] = cur - prev_by_act[act]
        if cur is not None:
            prev_by_act[act] = cur

    return key, turns, requests_by_index, responses_by_index


def context_trace(path: Path, agent: str, *, turn_index: int | None = None, full: bool = False) -> dict:
    """Theo dõi context từng lượt gọi (turn-by-turn) của một role trong run (kể cả khi đang chạy):
    nhóm dung lượng, tiết kiệm compaction, usage thực từ provider, diff so với lượt trước,
    tools schema, phản hồi model và danh sách từng message gửi model ở lượt đang chọn."""
    key, turns, requests_by_index, responses_by_index = _scan_agent_turns(path, agent)

    selected_index = None
    messages_out: list[dict] = []
    tools_out: list[str] = []
    tool_schemas_out: list[dict] = []
    request_meta: dict | None = None
    response_out: dict | None = None
    diff_summary: dict | None = None

    if turns:
        selected_index = len(turns) - 1 if turn_index is None else max(0, min(len(turns) - 1, turn_index))
        req = requests_by_index[selected_index]
        resp = responses_by_index[selected_index]
        response_out = _format_response(resp, full=full)
        if req:
            cur_act = turns[selected_index].get("agent_call_id")
            prev_idx = next(
                (i for i in range(selected_index - 1, -1, -1)
                 if turns[i].get("agent_call_id") == cur_act and requests_by_index[i] is not None),
                None,
            )
            diff_statuses, diff_summary = _compute_turn_diff(
                req,
                requests_by_index[prev_idx] if prev_idx is not None else None,
                turns[prev_idx] if prev_idx is not None else None,
            )
            msgs = req.get("messages") or []
            raw_tools = req.get("tools") or []
            tool_names_by_id: dict[str, str] = {}
            for m in msgs:
                if m.get("role") == "assistant":
                    for tc in m.get("tool_calls") or []:
                        if isinstance(tc, dict) and tc.get("id"):
                            fn = tc.get("function") or {}
                            tool_names_by_id[str(tc["id"])] = str(fn.get("name") or tc.get("name") or "tool")
            messages_out = [
                _message_entry(i, m, tool_names_by_id, full=full, diff_status=diff_statuses[i])
                for i, m in enumerate(msgs)
            ]
            tools_out = [str((t.get("function") or {}).get("name") or t.get("name") or "")
                         for t in raw_tools if isinstance(t, dict)]
            tool_schemas_out = _format_tool_schemas(raw_tools)
            request_meta = {
                "model": req.get("model"),
                "temperature": req.get("temperature"),
                "max_tokens": req.get("max_tokens"),
                "tool_choice": req.get("tool_choice"),
                "stream": req.get("stream"),
                "message_count": len(msgs),
                "tool_count": len(raw_tools),
            }

    return {
        "agent": key, "turn_count": len(turns), "selected_index": selected_index,
        "turns": turns, "messages": messages_out, "tools": tools_out,
        "tool_schemas": tool_schemas_out, "request_meta": request_meta,
        "response": response_out, "diff_summary": diff_summary, "full": full,
    }


def raw_llm_payload(path: Path, agent: str, *, turn_index: int | None = None) -> dict:
    """Trả nguyên vẹn payload JSON gửi đi (request) và nhận về (response) của đúng 1 lượt gọi LLM, không cắt bớt."""
    key, turns, requests_by_index, responses_by_index = _scan_agent_turns(path, agent)
    if not turns:
        return {"agent": key, "turn_count": 0, "selected_index": None, "turn": None, "request": None, "response": None}
    selected_index = len(turns) - 1 if turn_index is None else max(0, min(len(turns) - 1, turn_index))
    slot = turns[selected_index]
    resp = responses_by_index[selected_index]
    return {
        "agent": key,
        "turn_count": len(turns),
        "selected_index": selected_index,
        "turn": slot,
        "request": requests_by_index[selected_index],
        "response": (
            {
                "finish_reason": resp.get("finish_reason"),
                "served_model": resp.get("served_model"),
                "attempt": resp.get("attempt"),
                "timestamp": resp.get("timestamp"),
                "message": resp.get("message"),
            }
            if isinstance(resp, dict) else None
        ),
    }
