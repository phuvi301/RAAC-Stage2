"""Read-only, loopback web viewer for existing JSONL traces; no model calls."""

import json
import re
import threading
import webbrowser
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

from raac.collaboration.topologies import get_topology
from raac.llm.usage import cached_tokens

from .memory_viewer import MemoryFeed
from .trace_viewer import _mapping, _summary, _text
from .tracing import JSONLTrace

ASSETS = Path(__file__).with_name("trace_assets")
MAX_LINE_BYTES = 16 * 1024 * 1024
STOP_REASONS = {
    "budget_exceeded": "Vượt ngân sách token",
    "agent_call_limit": "Chạm giới hạn gọi LLM của role",
    "tests_and_review_passed": "Test đạt và Reviewer chấp thuận",
    "reviewer_approved": "Reviewer chấp thuận",
    "environment_setup_failed": "Môi trường chưa sẵn sàng; xem báo cáo Environment",
    "max_rounds_reached": "Đã đạt số vòng tối đa",
    "timeout": "Hết thời gian chạy",
    "invalid_tool_call_format": "Model trả tool-call sai định dạng",
    "invalid_output": "Kết quả không đúng schema",
    "empty_completion": "Model trả response rỗng",
    "truncated_completion": "Response bị cắt bởi giới hạn đầu ra",
}


def topology_payload(name):
    """Declared layout only (nodes and edges); progress is derived client-side from the log."""
    from raac.collaboration.levels.l1_fixed import L1_FIXED_WORKFLOW
    from raac.collaboration.levels.l2_routing import L2_ROUTED_LINEAR

    # "linear" is kept so traces recorded before L1 became a fixed workflow still render.
    topology = {"fixed-workflow": L1_FIXED_WORKFLOW, "linear": L1_FIXED_WORKFLOW,
                "linear-routed": L2_ROUTED_LINEAR}.get(name)
    if topology is None:
        topology = get_topology(name)
    return {"topology_id": topology.topology_id, "version": topology.version,
            "entry_node": topology.entry_node, "exit_node": topology.exit_node, "layout": topology.layout,
            "steps": [{"node_id": step.node_id, "role": step.role} for step in topology.steps],
            "edges": [list(edge) for edge in topology.edges]}


def present_event(event, identifier):
    """Describe observed protocol traffic, without inventing agent reasoning."""
    kind = event.get("event")
    if not isinstance(kind, str):
        return None
    agent = str(event.get("agent_id") or event.get("role") or "MAS")
    role = agent.capitalize() if agent.lower() != "mas" else "MAS"
    row = {"id": str(identifier), "event": kind, "agent": agent.lower(),
           "timestamp": event.get("timestamp"), "round": event.get("round"), "turn": event.get("turn"),
           "source": "Hệ thống", "target": role, "title": kind, "summary": "",
           "tone": "info", "technical": False, "payloads": []}
    for name in ("run_id", "level", "agent_call_id", "llm_call_id", "tool_call_id", "tool_name", "origin", "parent_tool_call_id", "batch_index", "batch_size", "attempt", "selected_roles", "skipped"):
        if event.get(name) is not None:
            row[name] = event[name]

    def payload(label, data):
        if data is not None:
            row["payloads"].append({"label": label, "data": data})

    effective = _mapping(_mapping(event.get("provenance")).get("effective_config"))
    if type(effective.get("token_limit")) is int:
        row["token_limit"] = effective["token_limit"]
    if kind == "run_started":
        decision = _mapping(event.get("decision"))
        review = decision.get("max_review_rounds")
        feedback_target = "Coder/Planner" if decision.get("topology") == "chain_review_loop" else "Hub"
        row.update(source="Người dùng", target="MAS", title="Bắt đầu run", topology=decision.get("topology"),
                   max_rounds=decision.get("max_rounds"), max_review_rounds=review,
                   summary=f"Topology {decision.get('topology', '?')} · tối đa {decision.get('max_rounds', '?')} vòng"
                           + (f" · phản hồi Reviewer → {feedback_target} tối đa {review} vòng" if review is not None else ""))
        payload("Quyết định điều phối", decision)
        payload("Workspace", event.get("workspace"))
    elif kind == "command_output":
        row.update(source=role, target="Docker", title="Output " + str(event.get("stream", "")),
                   summary=_text(event.get("content", f"{event.get('bytes', 0)} bytes"), 280))
        payload("Output", event.get("content"))
    elif kind in {"workspace_changed", "candidate_exported", "benchmark_phase_started", "benchmark_phase_completed", "benchmark_phase_failed", "container_started", "container_removed"}:
        row.update(title=kind, summary=_text(event.get("phase") or event.get("paths") or event.get("patch_sha256") or event.get("container_id", ""), 280))
        payload("Chi tiết", {key: event[key] for key in ("phase", "paths", "patch_sha256", "container_id") if key in event})
    elif kind == "agent_skipped":
        row.update(title="Role được bỏ qua", tone="info", summary=_text(event.get("reason", "Router không chọn role này")))
        payload("Lý do bỏ qua", event.get("reason"))
    elif kind in {"routing_decided", "routing_fallback"}:
        row.update(source="Router", target="MAS", title="Fallback về L1" if kind == "routing_fallback" else "Quyết định routing",
                   tone="warning" if kind == "routing_fallback" else "info",
                   summary=_text(event.get("reason") or event.get("fallback_reason") or ", ".join(event.get("selected_roles", []))))
        payload("Routing", {key: event.get(key) for key in ("selected_roles", "skipped", "reason", "fallback_reason")})
    elif kind == "agent_started":
        request = _mapping(event.get("request"))
        sender = _mapping(request.get("incoming_message")).get("from", "Hệ thống")
        if str(sender).lower() in {"caller", "user"}:
            sender = "Người dùng"
        row.update(source=str(sender), title="Nhận nhiệm vụ", summary=_text(request.get("requirement", "Nhận dữ liệu bàn giao"), 280))
        payload("Nhiệm vụ và dữ liệu agent nhận", request)
    elif kind == "agent_completed":
        row.update(source=role, target="Hệ thống", title="Bàn giao kết quả", tone="success",
                   summary=_summary(event.get("output", {})))
        payload("Kết quả bàn giao", event.get("output"))
        output = _mapping(event.get("output"))
        if event.get("agent_id") == "analyst" and isinstance(output.get("assumptions"), list):
            chosen = [{"question": str(item.get("question", "")), "assumption": str(item.get("assumption", "")),
                       "affects_behavior": item.get("affects_behavior", True) is not False}
                      for item in output["assumptions"] if isinstance(item, dict)]
            if chosen:
                row["assumptions"] = chosen
                payload("Giả định đã chọn", chosen)
        if event.get("agent_id") == "reviewer" and isinstance(output.get("comments"), list):
            checks = [str(item.get("message", "")) for item in output["comments"]
                      if isinstance(item, dict) and str(item.get("message", "")).startswith("ASSUMPTION:")]
            if checks:
                row["assumption_checks"] = checks
        if agent.lower() == "router":
            output = _mapping(event.get("output"))
            for name in ("selected_roles", "skipped"):
                if name in output:
                    row[name] = output[name]
        if event.get("agent_id") == "environment":
            blocked = _mapping(event.get("output")).get("status") == "blocked"
            row.update(title="Môi trường chưa sẵn sàng" if blocked else "Môi trường đã xác minh",
                       tone="error" if blocked else "success")
            payload("Cấu hình và kiểm tra thực tế", event.get("runtime"))
    elif kind in {"output_invalid", "output_recovery_started", "output_recovery_failed"}:
        titles = {"output_invalid": "Output sai định dạng", "output_recovery_started": "Yêu cầu model sửa output một lần",
                  "output_recovery_failed": "Không thể phục hồi output"}
        row.update(title=titles[kind], tone="error" if kind == "output_recovery_failed" else "warning",
                   summary=STOP_REASONS.get(event.get("code"), event.get("code", "")))
        payload("Lỗi định dạng", event.get("detail"))
    elif kind == "agent_failed":
        code = event.get("code") or event.get("error_kind")
        row.update(title="Agent dừng", tone="error", summary=STOP_REASONS.get(code, str(code or "Không rõ lỗi")))
        payload("Lỗi", {name: event[name] for name in ("code", "error_kind", "stack") if name in event})
    elif kind == "agent_final_call":
        row.update(title="Yêu cầu kết thúc lượt role", tone="warning",
                   summary=("Bàn giao ngay, dành lượt cuối để sửa output nếu cần; không gọi thêm tool"
                            if event.get("repair_call_reserved") else
                            "Lượt LLM cuối: trả báo cáo bàn giao, không gọi thêm tool"))
    elif kind == "coder_patch_rebased":
        row.update(title="Chuẩn hóa đường dẫn patch", summary="Dùng Git worktree từ lệnh diff đã chạy để đưa đường dẫn về repo/.")
    elif kind == "coder_patch_rebuilt":
        row.update(title="Sinh lại patch từ file đã lưu", technical=False,
                   summary=("Diff mô tả code đã lưu; đã dùng patch chuẩn theo baseline run."
                            if event.get("reason") == "already_applied_diff" else
                            "Lượt này Coder không lưu thay đổi mới; patch lấy từ các file đã lưu trước đó."
                            if event.get("reason") == "no_new_edits" else
                            "Diff LLM sai định dạng; framework đã sinh và kiểm tra patch từ workspace."))
        payload("Nguồn patch", {key: event.get(key) for key in ("source", "reason", "patch_hash", "model_patch_chars", "patch_chars")})
    elif kind in {"memory_saved", "memory_loaded", "memory_compacted"}:
        titles = {"memory_saved": "Lưu memory Coder", "memory_loaded": "Nạp lại memory Coder",
                  "memory_compacted": "Compact memory đã lưu"}
        row.update(source="Hệ thống", target="Memory Coder", title=titles[kind], technical=kind == "memory_saved")
        if kind == "memory_compacted":
            row["summary"] = (f"{event.get('before_estimated_tokens', '?')} → {event.get('after_estimated_tokens', '?')} "
                              f"token ước lượng · revision {event.get('revision', '?')}")
        else:
            entry = _mapping(event.get("entry"))
            row["summary"] = f"Revision {event.get('revision', '?')}"
            if entry:
                row["summary"] += " · " + str(entry.get("tool") or entry.get("kind", ""))
            if event.get("after_estimated_tokens") is not None:
                row["summary"] += f" · ~{event['after_estimated_tokens']} token"
        payload("Thông tin memory", {key: event[key] for key in ("path", "revision", "compactions", "stored_entries") if key in event})
        payload("Hành động được ghi vào memory", event.get("entry"))
        payload("Memory được nạp" if kind == "memory_loaded" else "Memory sau compact", event.get("memory"))
    elif kind == "llm_request":
        request = _mapping(event.get("request"))
        row.update(title="Gửi context tới LLM", technical=True,
                   summary=f"{len(request.get('messages') or [])} message · {len(request.get('tools') or [])} tool khả dụng")
        payload("Request thực tế gửi LLM", request)
    elif kind == "llm_response":
        response = _mapping(event.get("message"))
        content = response.get("content")
        is_report = False
        if isinstance(content, str):
            try:
                is_report = isinstance(json.loads(content), (dict, list))
            except (ValueError, RecursionError):
                pass
        row.update(source=role, target="Hệ thống", title="Phản hồi LLM", technical=not bool(content) or is_report,
                   summary=_summary(response.get("content") or "Yêu cầu gọi tool"))
        if event.get("error"):
            code = event.get("response_error") or event["error"]
            row.update(tone="error", technical=False, summary=STOP_REASONS.get(code, str(code)))
            row["llm_error"] = True
        payload("Message LLM trả về", response)
    elif kind == "llm_attempt_started":
        row.update(title="Bắt đầu gọi LLM", technical=True, summary=f"HTTP attempt {event.get('attempt', 1)}")
    elif kind == "llm_call":
        usage = _mapping(event.get("usage"))
        row.update(title="Chi phí và thời gian LLM", technical=True, usage=usage,
                   summary=f"HTTP {event.get('status')} · {event.get('latency_ms', '?')} ms · token vào/ra {usage.get('prompt_tokens', '?')}/{usage.get('completion_tokens', '?')}")
        cached = cached_tokens(usage)
        row["summary"] += " · cache " + (f"{cached:,}" if cached is not None else "chưa có số liệu")
        if event.get("error"):
            code = event.get("response_error") or event["error"]
            title = {"truncated_completion": "Output bị cắt", "empty_completion": "Output rỗng",
                     "invalid_response": "Response không hợp lệ", "InvalidResponse": "Response không hợp lệ",
                     "Cancelled": "Yêu cầu LLM bị hủy"}.get(code, "Lỗi HTTP/kết nối LLM")
            row.update(title=title, tone="error", technical=False, llm_error=True)
            row["summary"] += " · " + STOP_REASONS.get(code, str(code))
        if event.get("retry_blocked_reason") == "usage_unavailable":
            row["summary"] += " · Không gọi lại: usage của request chưa xác định"
        payload("HTTP và usage", {key: event[key] for key in ("status", "attempt", "latency_ms", "requested_model", "served_model", "usage", "error", "response_error", "finish_reason", "retry_scheduled", "retry_blocked_reason") if key in event})
    elif kind == "context_compacted":
        row.update(title="Rút gọn context", technical=True,
                   summary=f"{event.get('before_chars', '?')} → {event.get('after_chars', '?')} ký tự")
        payload("Thông số rút gọn", {key: value for key, value in event.items()
                if key.startswith("checkpoint_") or key in {"history_backend", "before_chars", "after_chars", "compacted_turns"}})
    elif kind == "tool_call_started":
        arguments = _mapping(event.get("arguments"))
        hints = []
        if "path" in arguments:
            hints.append(str(arguments["path"]))
        if "command" in arguments:
            hints.append(_text(arguments["command"], 200))
        if "query" in arguments:
            hints.append(_text(arguments["query"], 160))
        for key in ("files", "commands"):
            if isinstance(arguments.get(key), list):
                hints.append(f"{len(arguments[key])} {'file/vùng' if key == 'files' else 'command'}")
        if "start_line" in arguments or "end_line" in arguments:
            hints.append(f"dòng {arguments.get('start_line', 1)}–{arguments.get('end_line') or 'cuối file'}")
        row.update(source=role, target="Hệ thống", title="Gọi tool · " + str(event.get("tool_name", "?")), summary=" · ".join(hints))
        if event.get("origin") == "adapter_validation":
            row.update(source="Hệ thống", target="Tool", title="Tự kiểm chứng · " + str(event.get("tool_name", "?")))
        payload("Tham số gọi tool", arguments)
    elif kind == "tool_call_completed":
        observation = _mapping(event.get("observation"))
        result = _mapping(observation.get("result"))
        execution = _mapping(result.get("execution"))
        failed = (not observation.get("ok") or result.get("status") in {"failed", "error", "timeout", "timed_out", "output_limit", "output_limit_exceeded"}
                  or bool(result.get("failed")) or result.get("exit_code", 0) not in (None, 0)
                  or execution.get("exit_code", 0) not in (None, 0))
        row.update(title="Kết quả · " + str(event.get("tool_name", "?")), tone="error" if failed else "success",
                   summary=_summary(result) if observation.get("ok") else _text(observation.get("error") or observation.get("error_kind", "Tool lỗi")))
        if observation.get("error_kind") == "WorkspaceIntegrityError":
            row.update(title="Vi phạm integrity workspace", summary=str(observation.get("path", "")) + " · " + row["summary"])
        elif observation.get("error_kind") == "ValidationError":
            row["title"] = "Tham số tool không hợp lệ"
        elif observation.get("ok") and result.get("status") == "failed" and event.get("tool_name") == "run_tests":
            row["title"] = "Test không đạt"
        row["latency_ms"] = event.get("latency_ms")
        payload("Kết quả hệ thống trả cho agent", observation)
    elif kind in {"tool_call_failed", "tool_arguments_invalid"}:
        row.update(title="Tool gặp lỗi · " + str(event.get("tool_name", "?")), tone="error",
                   summary=str(event.get("error_kind") or "Tham số JSON không hợp lệ"))
        payload("Lỗi tool", event.get("observation"))
    elif kind == "run_completed":
        reason = event.get("stop_reason")
        row.update(target="Người dùng", title="Kết thúc run", status=event.get("status"),
                   stop_reason=reason, usage=_mapping(event.get("usage")),
                   tone="success" if event.get("status") == "completed" else "error",
                   summary=f"{event.get('status', '?')} · {STOP_REASONS.get(reason, str(reason or 'Không có lý do dừng'))}")
        payload("Kết quả cuối run", {key: event.get(key) for key in ("status", "stop_reason", "usage", "error", "upstream_error")})
        cause = _mapping(event.get("upstream_error"))
        if cause:
            row["summary"] += f" | upstream HTTP {cause.get('status')} / {cause.get('role') or cause.get('agent_id')} / turn {cause.get('turn')}"

    else:
        row.update(technical=True, title="Sự kiện · " + kind)
        payload("Dữ liệu sự kiện", {key: value for key, value in event.items() if key != "provenance"})
    return row


class TraceFeed:
    """Read complete appended records with a byte cursor, without modifying files."""

    def metadata(self):
        try:
            path = self.path.parent / "record.json"
            if path.is_symlink() or path.stat().st_size > MAX_LINE_BYTES:
                return {}
            record = json.loads(path.read_text(encoding="utf-8-sig"))
            if not isinstance(record, dict):
                return {}
            routing = _mapping(record.get("provenance")).get("routing")
            routing = ({key: routing[key] for key in ("selected_roles", "skipped", "reason", "fallback_reason") if key in routing}
                       if isinstance(routing, dict) else None)
            return self.redactor.redact({"level": record.get("level"), "routing": routing})
        except (OSError, ValueError):
            return {}

    def __init__(self, path):
        self.path = Path(path)
        self.redactor = JSONLTrace(self.path)

    def read(self, cursor=0):
        if type(cursor) is not int or cursor < 0:
            raise ValueError("Invalid cursor")
        size = self.path.stat().st_size
        reset = cursor > size
        cursor = 0 if reset else cursor
        events, warnings = [], []
        with self.path.open("rb") as stream:
            stream.seek(cursor)
            for _ in range(50):
                start = stream.tell()
                line = stream.readline(MAX_LINE_BYTES + 1)
                if not line:
                    break
                if len(line) > MAX_LINE_BYTES:
                    while line and not line.endswith(b"\n"):
                        line = stream.readline(MAX_LINE_BYTES)
                    warnings.append("Bỏ qua một dòng log quá 16 MiB; xem log gốc nếu cần.")
                    cursor = stream.tell()
                    continue
                if not line.strip():
                    cursor = stream.tell()
                    continue
                try:
                    event = json.loads(line.decode("utf-8-sig", errors="replace"))
                    if not isinstance(event, dict):
                        raise ValueError
                except (ValueError, RecursionError):
                    if not line.endswith(b"\n"):
                        break  # The writer may still be appending this record.
                    warnings.append(f"Bỏ qua dòng JSON không hợp lệ tại byte {start}.")
                else:
                    row = present_event(self.redactor.redact(event), start)
                    if row is not None:
                        events.append(row)
                cursor = stream.tell()
        return {"events": events, "cursor": cursor, "has_more": cursor < size and bool(line and line.endswith(b"\n")),
                "reset": reset, "warnings": warnings}


class TraceRuns:
    """Only runner-registered traces are selectable by the browser."""

    def __init__(self):
        self.paths = {}
        self.active = None
        self.lock = threading.Lock()

    def register(self, path):
        path = Path(path).resolve(strict=True)
        # Benchmark runs and local MAS runs (run-chain) share the results/ layout.
        if path.name != "llm.jsonl" or not re.fullmatch(r"(?:benchmark|chain)-[0-9a-f]{32}", path.parent.name):
            raise ValueError("Invalid run trace")
        with self.lock:
            if self.paths and path.parent.parent != next(iter(self.paths.values())).parent.parent:
                raise ValueError("Trace outside run results")
            self.paths[path.parent.name] = path
            self.active = path.parent.name

    def select(self, run_id=None):
        with self.lock:
            return self.paths[run_id or self.active]

    def listing(self):
        with self.lock:
            return {"runs": list(self.paths), "active": self.active}


def create_trace_server(path, *, port=0, agent=None, runs=None):
    feed = TraceFeed(path)
    memory_feed = MemoryFeed(path)
    with feed.path.open("rb"):
        pass  # Fail before opening the browser if the log is unavailable.

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *_):
            pass

        def respond(self, status, body, content_type):
            self.send_response(status)
            self.send_header("Content-Type", content_type)
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.send_header("X-Content-Type-Options", "nosniff")
            self.send_header("Content-Security-Policy", "default-src 'self'; script-src 'self'; style-src 'self'; connect-src 'self'; object-src 'none'; frame-ancestors 'none'; base-uri 'none'")
            self.end_headers()
            self.wfile.write(body)

        def do_GET(self):
            port_number = self.server.server_address[1]
            hosts = {f"127.0.0.1:{port_number}", f"localhost:{port_number}"}
            if self.headers.get("Host") not in hosts:
                self.respond(403, b"Forbidden host", "text/plain")
                return
            request = urlsplit(self.path)
            assets = {"/": ("index.html", "text/html; charset=utf-8"),
                      "/viewer.css": ("viewer.css", "text/css; charset=utf-8"),
                      "/usage.mjs": ("usage.mjs", "text/javascript; charset=utf-8"),
                      "/memory.mjs": ("memory.mjs", "text/javascript; charset=utf-8"),
                      "/graph.mjs": ("graph.mjs", "text/javascript; charset=utf-8"),
                      "/viewer.js": ("viewer.js", "text/javascript; charset=utf-8")}
            try:
                selected_feed, selected_memory = feed, memory_feed
                if runs is not None:
                    if request.path == "/api/runs":
                        self.respond(200, json.dumps(runs.listing()).encode(), "application/json; charset=utf-8")
                        return
                    try:
                        selected = runs.select(parse_qs(request.query).get("run", [None])[0])
                    except KeyError:
                        self.respond(404, b"Unknown registered run", "text/plain")
                        return
                    selected_feed, selected_memory = TraceFeed(selected), MemoryFeed(selected)
                elif request.path == "/api/runs":
                    self.respond(200, b'{"runs":[],"active":null}', "application/json; charset=utf-8")
                    return
                if request.path in assets:
                    name, kind = assets[request.path]
                    self.respond(200, (ASSETS / name).read_bytes(), kind)
                elif request.path in {"/api/memory/history", "/api/memory/change"}:
                    query = parse_qs(request.query)
                    identifier = query.get("id", [None])[0]
                    result = (selected_memory.history(identifier, int(query.get("cursor", ["0"])[0]))
                              if request.path.endswith("history") else
                              selected_memory.change(identifier, int(query.get("revision", ["0"])[0])))
                    self.respond(200, json.dumps(result, ensure_ascii=False).encode(), "application/json; charset=utf-8")
                elif request.path == "/api/memory":
                    query = parse_qs(request.query)
                    identifier = query.get("id", [None])[0]
                    result = (selected_memory.journal(identifier, int(query.get("cursor", ["0"])[0]))
                              if identifier else selected_memory.snapshots())
                    self.respond(200, json.dumps(result, ensure_ascii=False).encode(), "application/json; charset=utf-8")
                elif request.path == "/api/topology":
                    name = parse_qs(request.query).get("name", ["chain"])[0]
                    try:
                        body = json.dumps(topology_payload(name), ensure_ascii=False).encode()
                    except ValueError:
                        self.respond(404, b"Unknown topology", "text/plain")
                    else:
                        self.respond(200, body, "application/json; charset=utf-8")
                elif request.path == "/api/events":
                    cursor = int(parse_qs(request.query).get("cursor", ["0"])[0])
                    result = selected_feed.read(cursor)
                    result.update(selected_feed.metadata())
                    result.update(log_name=selected_feed.path.parent.name + "/" + selected_feed.path.name, initial_agent=agent)
                    self.respond(200, json.dumps(result, ensure_ascii=False).encode(), "application/json; charset=utf-8")
                else:
                    self.respond(404, b"Not found", "text/plain")
            except ValueError:
                self.respond(400, b"Invalid cursor", "text/plain")
            except OSError:
                self.respond(503, b"Log is unavailable", "text/plain")

    return ThreadingHTTPServer(("127.0.0.1", port), Handler)


def serve_trace(path, *, port=8765, agent=None, open_browser=True, emit=print):
    with create_trace_server(path, port=port, agent=agent) as server:
        url = f"http://127.0.0.1:{server.server_address[1]}/"
        emit(f"RAAC · Luồng trao đổi: {url}")
        emit("Chỉ đọc log, tự cập nhật. Ctrl+C để dừng trình xem.")
        if open_browser:
            webbrowser.open(url)
        try:
            server.serve_forever(poll_interval=0.25)
        except KeyboardInterrupt:
            pass
