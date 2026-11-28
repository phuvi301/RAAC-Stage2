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
        self.totals = {"prompt_tokens": 0, "completion_tokens": 0, "calls": 0}

    def _agent(self, key: str) -> dict:
        return self.agents.setdefault(key.lower(), {"status": "idle", "calls": 0, "prompt_tokens": 0,
                                                    "completion_tokens": 0, "runs": 0, "last": ""})

    def _apply(self, event: dict) -> None:
        kind = event.get("event")
        agent = str(event.get("agent_id") or event.get("role") or "").lower()
        self.updated_at = event.get("timestamp") or self.updated_at
        if kind == "run_started":
            self.started_at = event.get("timestamp")
            decision = event.get("decision") or {}
            self.level = self.level or event.get("level")
            self.topology = self.topology or decision.get("topology")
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
        elif kind == "llm_call" and agent:
            usage = event.get("usage") or {}
            item = self._agent(agent)
            for key in ("prompt_tokens", "completion_tokens"):
                item[key] += usage.get(key) or 0
                self.totals[key] += usage.get(key) or 0
            item["calls"] += 1
            self.totals["calls"] += 1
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
                        or {"status": "idle", "calls": 0, "prompt_tokens": 0, "completion_tokens": 0, "runs": 0,
                            "last": ""})
        return {"run_id": self.path.parent.name, "level": self.level, "status": self.status,
                "stop_reason": self.stop_reason, "started_at": self.started_at, "updated_at": self.updated_at,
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
