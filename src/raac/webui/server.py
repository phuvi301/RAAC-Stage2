"""Web UI cục bộ cho cả chuỗi: pre_executor (clarify, business_analyst, solution_architect, project_manager) ->
Requirement Analyzer (raac.ra) -> chạy task qua MAS (raac.orchestration).

Chỉ nghe 127.0.0.1, kiểm Host như trace viewer của MAS. Không thêm dependency: http.server + HTML/JS tĩnh trong
assets/. Mọi việc gọi model chạy nền qua JobRunner (mỗi lúc một việc); trình duyệt hỏi trạng thái định kỳ.
"""

import json
import threading
import webbrowser
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

from raac.orchestration import config as orch_cfg
from raac.orchestration import runner as orch_runner
from raac.orchestration.context import build_micro_prompt, snapshot_repo
from raac.orchestration.controller import LevelDecision, decide
from raac.orchestration.store import OrchestrationArtifacts, OrchestrationStateError
from raac.pre_executor import cli as pe_cli
from raac.pre_executor import gate
from raac.pre_executor.artifacts import FLOWS, Artifacts
from raac.pre_executor.flows import clarify
from raac.pre_executor.render import CATEGORY_LABELS
from raac.ra import analyze as ra_analyze
from raac.ra import cli as ra_cli
from raac.ra.contracts import AXES

from raac.orchestration import envvars


def harness_context_enabled() -> bool:
    """Giá trị mặc định `context.enabled` trong configs/harness.yaml (ô "Cắt bớt context" trên web bắt đầu từ đây)."""
    import yaml

    from raac.pre_executor.runtime import PROJECT

    try:
        data = yaml.safe_load((PROJECT / "configs/harness.yaml").read_text(encoding="utf-8-sig")) or {}
    except (OSError, ValueError):
        return False
    return bool((data.get("context") or {}).get("enabled", True))
from .jobs import JobBusy, JobRunner
from .mas_live import MasLive, handoffs, inputs

LEVELS = ("auto", "L1", "L2", "L3")
TOPOLOGIES = ("chain", "chain_review_loop", "star")  # topology khi chạy L3
RESULTS = Path(__file__).resolve().parents[3] / "results"

ASSETS = Path(__file__).with_name("assets")
ASSET_TYPES = {"/": ("index.html", "text/html; charset=utf-8"),
               "/app.css": ("app.css", "text/css; charset=utf-8"),
               "/app.js": ("app.js", "text/javascript; charset=utf-8")}
DOC_FILES = {"business_analyst": "ba_spec.md", "solution_architect": "solution_architecture.md",
             "project_manager": "tasks.md"}
MAX_BODY = 1024 * 1024


class ApiError(ValueError):
    def __init__(self, message: str, status: int = 400):
        super().__init__(message)
        self.status = status


def _orch_usage(state) -> dict:
    """Token của các lần chạy MAS (mỗi task một hoặc nhiều run), tách khỏi token tầng Macro."""
    total = {"prompt_tokens": 0, "completion_tokens": 0, "calls": 0}
    if not state:
        return total
    for rec in state.tasks.values():
        for attempt in rec.attempts:
            for key in total:
                total[key] += (attempt.usage or {}).get(key) or 0
    return total


def _attempt_view(attempt, changed_files: list[str]) -> dict:
    gate_dict = attempt.gate_result or {}
    skipped = gate_dict.get("summary") if gate_dict.get("status") == "skipped" else None
    cmd = gate_dict.get("command")
    return {
        "level": (attempt.decision or {}).get("level") or "?",
        "verdict": attempt.mas_verdict or attempt.mas_status or "?",
        "run_id": attempt.mas_run_id,
        "started_at": attempt.started_at,
        "finished_at": attempt.finished_at or "",
        "files_changed": changed_files,
        "gate": {
            "command": " ".join(cmd) if isinstance(cmd, list) else (cmd or ""),
            "exit_code": gate_dict.get("exit_code"),
            "passed": bool(gate_dict.get("passed", True)),
            "skipped": skipped or (None if gate_dict else "no_gate"),
            "output_tail": gate_dict.get("output_tail") or "",
        },
    }


def _record_view(rec, handoff) -> dict | None:
    if rec is None:
        return None
    changed = list(handoff.changed_files) if handoff else []
    return {
        "status": rec.status,
        "level": (rec.decision or {}).get("level"),
        "run_id": rec.mas_run_id,
        "attempts": [_attempt_view(a, changed if a.mas_run_id == rec.mas_run_id else []) for a in rec.attempts],
    }


class WebState:
    """Workspace đang mở + việc nền + các trace viewer đã mở cho run MAS."""

    def __init__(self, workspace: Path | None, *, mas=None, open_runtime=None, run_ra=None):
        self.workspace = Path(workspace).resolve() if workspace else None
        self.jobs = JobRunner()
        self.mas = mas  # thay MAS thật trong test
        self.open_runtime = open_runtime  # thay runtime thật trong test
        self.run_ra = run_ra  # thay RA thật trong test
        self.trace_servers: dict[str, str] = {}
        self.live: dict[str, MasLive] = {}

    def artifacts(self) -> Artifacts:
        if self.workspace is None:
            raise ApiError("Chưa chọn workspace")
        return Artifacts(self.workspace)

    # ------------------------------------------------------------------ đọc
    def overview(self) -> dict:
        if self.workspace is None:
            return {"workspace": None}
        artifacts = self.artifacts()
        usage = artifacts.usage_by_flow()
        flows = {flow: {"state": gate.state(artifacts, flow), "usage": usage.get(flow),
                        "feedback": len(artifacts.feedback_history(flow))} for flow in FLOWS}
        profiles = (ra_cli.RaArtifacts(self.workspace).read_json("requirement_profile.json") or {}).get("profiles", {})
        state = OrchestrationArtifacts(self.workspace).load_state()
        job = self.jobs.current.snapshot(10 ** 9) if self.jobs.current else None
        passed = sum(1 for r in state.tasks.values() if r.status == "passed") if state else 0
        return {"workspace": str(self.workspace), "request": artifacts.request(), "run_id": artifacts.run_id(),
                "flows": flows, "usage_total": artifacts.usage_total(),
                "ra_usage": ra_cli.RaArtifacts(self.workspace).usage_total(), "micro_usage": _orch_usage(state),
                "profiles_count": len(profiles), "micro_passed": passed,
                "task_count": len((artifacts.read_json("tasks.json") or {}).get("tasks", [])), "job": job}

    def clarify_view(self) -> dict:
        artifacts = self.artifacts()
        history = clarify.rounds(artifacts)
        answers = {item["id"]: item["answer"] for item in clarify.clarification(artifacts)}
        return {"rounds": history, "answers": answers, "state": gate.state(artifacts, "clarify"),
                "coverage": artifacts.read_json("coverage.json"), "categories": CATEGORY_LABELS}

    def document(self, flow: str) -> dict:
        if flow not in DOC_FILES:
            raise ApiError(f"Không có tài liệu cho {flow}")
        artifacts = self.artifacts()
        return {"flow": flow, "state": gate.state(artifacts, flow), "markdown": artifacts.read_text(DOC_FILES[flow]),
                "feedback": artifacts.feedback_history(flow), "runnable": gate.can_run(artifacts, flow)}

    def tasks(self) -> dict:
        artifacts = self.artifacts()
        plan = artifacts.read_json("tasks.json") or {}
        profiles = (ra_cli.RaArtifacts(self.workspace).read_json("requirement_profile.json") or {}).get("profiles", {})
        state = OrchestrationArtifacts(self.workspace).load_state()
        items = []
        by_id = {task["id"]: task for task in plan.get("tasks", [])}
        for task_id in plan.get("execution_order") or list(by_id):
            task = by_id.get(task_id, {})
            entry = profiles.get(task_id)
            rec = state.tasks.get(task_id) if state else None
            last = rec.attempts[-1] if rec and rec.attempts else None
            micro_row = {"status": rec.status, "level": (rec.decision or {}).get("level"),
                         "run_id": rec.mas_run_id, "error": rec.error,
                         # MAS PASS nhưng Task Gate fail: chạy lại riêng gate, không cần chạy lại MAS
                         "gate_retry": bool(rec.status == "failed" and last and last.mas_verdict == "PASS"
                                            and last.mas_status == "completed")} if rec and rec.status != "pending" else None
            items.append({"id": task_id, "title": task.get("title", ""), "kind": task.get("kind", ""),
                          "depends_on": task.get("depends_on", []),
                          "profile": entry and entry["profile"],
                          "stale": bool(entry) and ra_analyze.stale(artifacts, entry, task_id),
                          "micro": micro_row})
        return {"state": gate.state(artifacts, "project_manager"), "tasks": items, "levels": list(LEVELS),
                "summary": plan.get("summary", ""), "test_command": (plan.get("global_runtime_contract") or {}).get(
                    "test_command", ""), "context_compaction": harness_context_enabled()}

    def task_detail(self, task_id: str) -> dict:
        artifacts = self.artifacts()
        plan = artifacts.read_json("tasks.json") or {}
        task = next((item for item in plan.get("tasks", []) if item.get("id") == task_id), None)
        if task is None:
            raise ApiError(f"Không có task {task_id}", 404)
        profile = ((ra_cli.RaArtifacts(self.workspace).read_json("requirement_profile.json") or {})
                   .get("profiles", {}).get(task_id))
        store = OrchestrationArtifacts(self.workspace)
        state = store.load_state()
        rec = state.tasks.get(task_id) if state else None
        handoff = store.load_handoffs([task_id])
        progress = _record_view(rec, handoff[0] if handoff else None)
        cfg = orch_cfg.load_config()
        if rec and rec.decision:
            decision = LevelDecision.model_validate(rec.decision)
        elif profile and profile.get("profile"):
            decision = decide(profile["profile"], cfg.controller)
        else:
            decision = LevelDecision(level="L2", profile=[2, 2, 2, 2], profile_max=2, profile_sum=8,
                                     rule_matched="preview", rationale="Xem trước (chưa chấm RA)",
                                     controller_version=cfg.controller.version)
        snap = snapshot_repo(self.workspace, task.get("target_paths") or [],
                             max_tree_entries=cfg.snapshot.max_tree_entries,
                             max_target_files=cfg.snapshot.max_target_files)
        dep_handoffs = store.load_handoffs(task.get("depends_on") or [])
        from raac import toolchains

        sent = store.read_text(f"prompts/{task_id}.md")  # prompt runner đã gửi MAS ở lần chạy gần nhất
        preview = sent or build_micro_prompt(
            task, plan, repo_snapshot=snap, dependency_handoffs=dep_handoffs, decision=decision, profile_entry=profile,
            toolchain=toolchains.resolve(plan.get("global_runtime_contract"), toolchains.detect_all(max_age=60)),
            env_check=envvars.check(self.workspace))
        return {"task": {k: v for k, v in task.items() if k != "context_slice"}, "profile": profile,
                "axes": list(AXES), "progress": progress, "requirement": preview,
                "requirement_sent": bool(sent)}

    # ------------------------------------------------------------------ ghi / chạy
    def set_workspace(self, path: str) -> dict:
        folder = Path(path).expanduser()
        if not folder.is_dir():
            raise ApiError(f"Thư mục không tồn tại: {folder}")
        if self.jobs.current and self.jobs.current.status == "running":
            raise ApiError("Đang chạy việc nền, chờ xong rồi đổi workspace")
        self.workspace = folder.resolve()
        return self.overview()

    def save_request(self, text: str) -> dict:
        artifacts = self.artifacts()
        if not text.strip():
            raise ApiError("Yêu cầu trống")
        if artifacts.request():
            raise ApiError("Workspace đã có yêu cầu; dùng workspace khác để bắt đầu dự án mới")
        artifacts.save_request(text)
        return self.overview()

    def save_answers(self, answers: dict) -> dict:
        artifacts = self.artifacts()
        clean = {str(k): str(v).strip() for k, v in answers.items() if str(v).strip()}
        clarify.save_answers(artifacts, clean)
        return self.clarify_view()

    def approve(self, flow: str) -> dict:
        artifacts = self.artifacts()
        pe_cli._approve(flow, artifacts, write=lambda _text: None)
        return self.overview()

    def start_flow(self, flow: str, note: str | None, auto_assume: bool = False) -> dict:
        artifacts = self.artifacts()
        if flow not in FLOWS:
            raise ApiError(f"Flow không hợp lệ: {flow}")
        if not artifacts.request():
            raise ApiError("Chưa có yêu cầu: nhập yêu cầu trước")
        if note is not None and len(note.strip()) < 3:
            raise ApiError("Góp ý quá ngắn")

        async def work(job):
            job.log(f"▶ {flow}" + (f" · góp ý: {note}" if note else ""))
            result = await pe_cli._run_flow(flow, artifacts, note=note, write=job.log, event_handler=job.on_trace,
                                            open_runtime=self.open_runtime, auto_assume=auto_assume)
            return {k: v for k, v in result.items() if isinstance(v, (str, int, float, bool, list, dict, type(None)))}
        return self.jobs.start("flow", f"{flow}{' (góp ý)' if note else ''}", work).snapshot()

    def start_analyze(self, task_id: str) -> dict:
        workspace = self.workspace or self.artifacts().workspace

        async def work(job):
            job.log(f"▶ Requirement Analyzer · {task_id}")
            return await ra_cli.run_analyze(workspace, task_id, observe="none", write=job.log,
                                            event_handler=job.on_trace, open_runtime=self.open_runtime)
        return self.jobs.start("analyze", f"Chấm {task_id}", work).snapshot()

    def start_task(self, task_id: str | None, level: str, approve: str, force: bool, gate_enabled: bool,
                   topology: str | None = None, context_compaction: bool | None = None) -> dict:
        """Một task (task_id) hoặc cả chuỗi (task_id=None) qua raac.orchestration (auto hoặc ép L1/L2/L3).
        topology: topology khi task chạy L3 (chain | chain_review_loop | star); None = theo configs/orchestration.yaml.
        context_compaction: bật/tắt cắt bớt context của harness cho lần chạy này; None = theo configs/harness.yaml."""
        workspace = self.workspace or self.artifacts().workspace
        if topology not in (None, *TOPOLOGIES):
            raise ApiError(f"Topology phải là một trong {', '.join(TOPOLOGIES)}")
        if level not in LEVELS:
            raise ApiError(f"Level phải là một trong {', '.join(LEVELS)}")
        missing = envvars.check(workspace)["missing"]
        if missing:  # báo ngay, người dùng điền ở khối "Biến môi trường bắt buộc" rồi chạy lại
            raise ApiError(f"Thiếu biến môi trường bắt buộc: {', '.join(missing)}. Điền ở khối Biến môi trường "
                           "bắt buộc (trang task) rồi chạy lại.")
        label = f"Orchestration {level} · {task_id or 'cả chuỗi'}"
        force_level = None if level == "auto" else level

        async def work(job):
            job.log(f"▶ {label}" + (" · tự duyệt mọi lệnh" if approve == "all" else "")
                    + ("" if context_compaction is None else
                       f" · cắt bớt context: {'bật' if context_compaction else 'tắt'}"))
            cfg = orch_cfg.load_config()
            cfg.task_gate.run_test_command = gate_enabled
            mas = self.mas or self._mas_runner(job, approve)

            def on_event(event: dict) -> None:
                kind, tid = event.get("event"), event.get("task_id", "")
                if kind == "task_ra_started":
                    job.log(f"[{tid}] Đang chấm Requirement Profile (C,T,S,A)...")
                elif kind == "task_decided":
                    dec = event["decision"]
                    topo = f" ({dec['topology']})" if dec.get("topology") else ""
                    job.log(f"[{tid}] Controller → {dec['level']}{topo}: {dec['rationale']}")
                elif kind == "task_mas_started":
                    job.log(f"[{tid}] Đang chạy MAS...")
                elif kind == "task_gate_started":
                    job.log(f"[{tid}] Đang chạy Task Gate...")
                elif kind == "task_passed":
                    job.log(f"✔ PASSED {tid} ở {event.get('level')} · run {event.get('mas_run_id')}")
                elif kind == "task_failed":
                    job.log(f"✖ FAILED {tid}: {event.get('error')}")

            with envvars.exported(workspace):
                if task_id is None:
                    res = await orch_runner.run_pipeline(
                        workspace, config=cfg, force_level=force_level, topology=topology, retry_failed=True,
                        auto_approve=(approve == "all"),
                        approval_handler=None if approve == "all" else job.approve,
                        event_handler=job.on_trace, on_task_event=on_event,
                        run_ra=self.run_ra, run_mas=mas, context_compaction=context_compaction,
                    )
                    return {"tasks": res["completed_tasks"], "passed": res["status"] == "completed", **res}

                if not force:
                    plan = self.artifacts().read_json("tasks.json") or {}
                    task_obj = next((t for t in plan.get("tasks", []) if t.get("id") == task_id), None)
                    state = OrchestrationArtifacts(workspace).load_state()
                    for dep in (task_obj or {}).get("depends_on") or []:
                        if not state or dep not in state.tasks or state.tasks[dep].status != "passed":
                            raise ValueError(f"{task_id} phụ thuộc {dep} chưa passed (bật 'Cho chạy khi task phụ thuộc chưa passed' để bỏ qua)")

                return await orch_runner.run_single_task(
                    workspace, task_id, config=cfg, force_level=force_level, topology=topology,
                    auto_approve=(approve == "all"),
                    approval_handler=None if approve == "all" else job.approve,
                    event_handler=job.on_trace, on_task_event=on_event,
                    run_ra=self.run_ra, run_mas=mas, context_compaction=context_compaction,
                )
        return self.jobs.start("task", label, work).snapshot()

    def _mas_runner(self, job, approve: str):
        from raac import mas_cli

        async def approve_all(request):
            from raac.harness.layer1_lifecycle import ApprovalDecision
            job.log(f"✓ Tự duyệt: {request.get('tool')} {str(request.get('arguments'))[:160]}")
            return ApprovalDecision(**{k: request[k] for k in ("invocation_id", "revision", "operation_id",
                                                               "arguments_hash")}, approve=True)

        async def run(workspace, requirement, topology="chain", approval_handler=None, *, level="L3", stream=True,
                      event_handler=None, model=None, hub=None, test_spec=None, context_enabled=None, **_kwargs):
            def started(info):  # MAS báo run_id/log/topology ngay khi bắt đầu: web vẽ graph trực tiếp
                job.meta["run"] = {key: info.get(key) for key in ("run_id", "level", "topology")}
            return await mas_cli.run_local(
                workspace, requirement, topology=topology,
                approval_handler=approve_all if approve == "all" else (approval_handler or job.approve),
                level=level, stream=True, event_handler=event_handler or job.on_trace,
                run_handler=started, model=model, hub=hub, test_spec=test_spec, context_enabled=context_enabled,
            )
        return run

    def start_gate(self, task_id: str, approve: str) -> dict:
        """Chạy lại riêng Task Gate cho task mà MAS đã PASS (vd. gate lỗi lệnh/môi trường), không chạy lại MAS."""
        workspace = self.workspace or self.artifacts().workspace

        async def work(job):
            job.log(f"▶ Task Gate · {task_id}")
            outcome = await orch_runner.rerun_gate(workspace, task_id, auto_approve=(approve == "all"),
                                                   approval_handler=None if approve == "all" else job.approve)
            gate_info = outcome["gate"]
            job.log(f"{'✔' if outcome['status'] == 'passed' else '✖'} {task_id}: {gate_info.get('summary')}")
            if gate_info.get("stdout_tail"):
                job.log(gate_info["stdout_tail"][-3000:])
            return outcome
        return self.jobs.start("gate", f"Task Gate · {task_id}", work).snapshot()

    def mas_handoffs(self, run_id: str, agent: str) -> dict:
        """Bản bàn giao của một role trong run MAS (bấm vào role trên graph)."""
        if not agent or not agent.replace("_", "").isalnum():
            raise ApiError("Tên role không hợp lệ")
        path = self._run_log(run_id)
        return {"run_id": run_id, "agent": agent, "handoffs": handoffs(path, agent), "inputs": inputs(path, agent)}

    def env_status(self) -> dict:
        """Biến môi trường bắt buộc của dự án: tên, file dùng, có/thiếu, có phải bí mật (không trả giá trị)."""
        check = envvars.check(self.artifacts().workspace)
        return {**check, "secret": {name: envvars.is_secret(name) for name in check["required"]},
                "dotenv": str(self.artifacts().workspace / ".env")}

    def save_env(self, values: dict) -> dict:
        envvars.save_values(self.artifacts().workspace, {str(k): str(v) for k, v in (values or {}).items()})
        return self.env_status()

    def toolchain(self) -> dict:
        """Môi trường trên máy ghép với hợp đồng runtime của tasks.json (dò lại, tối đa 30 giây một lần)."""
        from raac import toolchains

        plan = self.artifacts().read_json("tasks.json") or {}
        return toolchains.resolve(plan.get("global_runtime_contract"), toolchains.detect_all(max_age=30))

    def _run_log(self, run_id: str) -> Path:
        if not run_id.startswith("chain-") or "/" in run_id or "\\" in run_id or ".." in run_id:
            raise ApiError("run_id không hợp lệ")
        path = RESULTS / run_id / "llm.jsonl"
        if not path.is_file():
            raise ApiError(f"Không có log {path}", 404)
        return path

    def mas_live(self, run_id: str) -> dict:
        """Graph role + token của một run MAS (đang chạy hoặc đã xong)."""
        path = self._run_log(run_id)
        if run_id not in self.live:
            meta = ((self.jobs.current.meta.get("run") if self.jobs.current else None) or {})
            self.live[run_id] = MasLive(path, meta.get("level") if meta.get("run_id") == run_id else None,
                                        meta.get("topology") if meta.get("run_id") == run_id else None)
        return self.live[run_id].snapshot()

    def trace_url(self, run_id: str) -> dict:
        """Mở trace viewer của MAS (raac.common.trace_web) cho một run, trên cổng riêng."""
        if run_id in self.trace_servers:
            return {"url": self.trace_servers[run_id]}
        path = self._run_log(run_id)
        from raac.common.trace_web import create_trace_server

        server = create_trace_server(path)
        threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.25}, daemon=True).start()
        url = f"http://127.0.0.1:{server.server_address[1]}/"
        self.trace_servers[run_id] = url
        return {"url": url}


def create_server(state: WebState, port: int = 8780) -> ThreadingHTTPServer:
    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *_):
            pass

        def respond(self, status: int, body: bytes, kind: str) -> None:
            self.send_response(status)
            self.send_header("Content-Type", kind)
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.send_header("X-Content-Type-Options", "nosniff")
            self.send_header("Content-Security-Policy", "default-src 'self'; script-src 'self'; style-src 'self' 'unsafe-inline'; "
                             "connect-src 'self'; object-src 'none'; frame-ancestors 'none'; base-uri 'none'")
            self.end_headers()
            self.wfile.write(body)

        def json(self, status: int, data) -> None:
            self.respond(status, json.dumps(data, ensure_ascii=False, default=str).encode("utf-8"),
                         "application/json; charset=utf-8")

        def allowed(self) -> bool:
            port_number = self.server.server_address[1]
            if self.headers.get("Host") not in {f"127.0.0.1:{port_number}", f"localhost:{port_number}"}:
                self.respond(403, b"Forbidden host", "text/plain")
                return False
            return True

        def do_GET(self):
            if not self.allowed():
                return
            url = urlsplit(self.path)
            query = {key: values[0] for key, values in parse_qs(url.query).items()}
            if url.path in ASSET_TYPES:
                name, kind = ASSET_TYPES[url.path]
                self.respond(200, (ASSETS / name).read_bytes(), kind)
                return
            routes = {
                "/api/overview": lambda: state.overview(),
                "/api/clarify": lambda: state.clarify_view(),
                "/api/doc": lambda: state.document(query.get("flow", "")),
                "/api/tasks": lambda: state.tasks(),
                "/api/task": lambda: state.task_detail(query.get("id", "")),
                "/api/job": lambda: (state.jobs.current.snapshot(int(query.get("since", "0")))
                                     if state.jobs.current else None),
                "/api/trace": lambda: state.trace_url(query.get("run_id", "")),
                "/api/mas_live": lambda: state.mas_live(query.get("run_id", "")),
                "/api/toolchain": lambda: state.toolchain(),
                "/api/env": lambda: state.env_status(),
                "/api/mas_handoffs": lambda: state.mas_handoffs(query.get("run_id", ""), query.get("agent", "")),
            }
            self.dispatch(routes.get(url.path))

        def do_POST(self):
            if not self.allowed():
                return
            # Chống CSRF từ trang khác: chỉ nhận JSON (trình duyệt không gửi được content-type này cross-site
            # mà không qua preflight, và server không trả CORS).
            if not (self.headers.get("Content-Type") or "").startswith("application/json"):
                self.respond(415, b"JSON only", "text/plain")
                return
            length = int(self.headers.get("Content-Length") or 0)
            if length > MAX_BODY:
                self.respond(413, b"Too large", "text/plain")
                return
            try:
                body = json.loads(self.rfile.read(length) or b"{}")
            except ValueError:
                self.respond(400, b"Invalid JSON", "text/plain")
                return
            routes = {
                "/api/workspace": lambda: state.set_workspace(str(body.get("path", ""))),
                "/api/request": lambda: state.save_request(str(body.get("text", ""))),
                "/api/clarify/answers": lambda: state.save_answers(body.get("answers") or {}),
                "/api/flow/run": lambda: state.start_flow(str(body.get("flow", "")), body.get("note"),
                                                          bool(body.get("auto_assume"))),
                "/api/flow/approve": lambda: state.approve(str(body.get("flow", ""))),
                "/api/ra/analyze": lambda: state.start_analyze(str(body.get("task", ""))),
                "/api/micro/run": lambda: state.start_task(str(body["task"]) if body.get("task") else None,
                                                           str(body.get("level", "")),
                                                           "all" if body.get("approve") == "all" else "ask",
                                                           bool(body.get("force")), body.get("gate", True) is not False,
                                                           str(body["topology"]) if body.get("topology") else None,
                                                           None if body.get("context") is None
                                                           else bool(body.get("context"))),
                "/api/env": lambda: state.save_env(body.get("values") or {}),
                "/api/orch/gate": lambda: state.start_gate(str(body.get("task", "")),
                                                           "all" if body.get("approve") == "all" else "ask"),
                "/api/approval": lambda: {"ok": bool(state.jobs.current and state.jobs.current.answer(
                    str(body.get("id", "")), bool(body.get("approve"))))},
            }
            self.dispatch(routes.get(urlsplit(self.path).path))

        def dispatch(self, handler) -> None:
            if handler is None:
                self.respond(404, b"Not found", "text/plain")
                return
            try:
                self.json(200, handler())
            except ApiError as exc:
                self.json(exc.status, {"error": str(exc)})
            except JobBusy as exc:
                self.json(409, {"error": str(exc)})
            except (ValueError, OrchestrationStateError, gate.GateError) as exc:
                self.json(400, {"error": str(exc)})
            except OSError as exc:
                self.json(500, {"error": f"{type(exc).__name__}: {exc}"})

    return ThreadingHTTPServer(("127.0.0.1", port), Handler)


def serve(workspace: Path | None, *, port: int = 8780, open_browser: bool = True, emit=print) -> None:
    state = WebState(workspace)
    with create_server(state, port) as server:
        url = f"http://127.0.0.1:{server.server_address[1]}/"
        emit(f"RAAC Studio: {url}")
        emit("Chỉ nghe trên máy này. Ctrl+C để dừng.")
        if open_browser:
            webbrowser.open(url)
        try:
            server.serve_forever(poll_interval=0.25)
        except KeyboardInterrupt:
            pass
