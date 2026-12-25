"""Web UI cục bộ cho cả chuỗi: pre_executor (clarify, business_analyst, solution_architect, project_manager) ->
Requirement Analyzer (raac.ra) -> chạy task qua MAS (raac.orchestration).

Chỉ nghe 127.0.0.1, kiểm Host như trace viewer của MAS. Không thêm dependency: http.server + HTML/JS tĩnh trong
assets/. Mọi việc gọi model chạy nền qua JobRunner (mỗi lúc một việc); trình duyệt hỏi trạng thái định kỳ.
"""

import asyncio
import json
import os
import re
import threading
import webbrowser
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

import yaml

from raac.orchestration import config as orch_cfg
from raac.orchestration import envvars
from raac.orchestration import runner as orch_runner
from raac.orchestration.context import build_micro_prompt, snapshot_repo
from raac.orchestration.controller import LevelDecision, decide
from raac.orchestration.store import OrchestrationArtifacts, OrchestrationStateError
from raac.pre_executor import cli as pe_cli
from raac.pre_executor import gate
from raac.pre_executor.artifacts import FLOWS, Artifacts
from raac.pre_executor.flows import clarify
from raac.pre_executor.render import CATEGORY_LABELS
from raac.pre_executor.runtime import PROJECT
from raac.ra import analyze as ra_analyze
from raac.ra import cli as ra_cli
from raac.ra.contracts import AXES

from .jobs import JobBusy, JobRunner
from .mas_live import MasLive, context_trace, handoffs, inputs, raw_llm_payload

LEVELS = ("auto", "L1", "L2", "L3", "L4")
TOPOLOGIES = ("chain", "chain_review_loop", "star")  # topology khi chạy L3
RESULTS = Path(__file__).resolve().parents[3] / "results"

MODEL_GROUPS = (
    {
        "id": "default",
        "title": "Mặc định chung",
        "description": "Áp dụng cho mọi thành phần để trống (ghi đè model mặc định trong configs/llm.yaml).",
        "items": ({"id": "default", "label": "Model mặc định", "role": "configs/llm.yaml"},),
    },
    {
        "id": "macro",
        "title": "Tầng Macro (pre_executor)",
        "description": "Model riêng cho từng bước làm rõ, đặc tả, kiến trúc và chia task.",
        "items": (
            {"id": "clarifier", "label": "Clarifier", "role": "Yêu cầu & làm rõ"},
            {"id": "business_analyst", "label": "Business Analyst", "role": "Đặc tả nghiệp vụ"},
            {"id": "solution_architect", "label": "Solution Architect", "role": "Kiến trúc giải pháp"},
            {"id": "project_manager", "label": "Project Manager", "role": "Kế hoạch task"},
        ),
    },
    {
        "id": "ra",
        "title": "Requirement Analyzer",
        "description": "Model chấm điểm C/T/S/A cho từng task trước khi chọn level.",
        "items": ({"id": "requirement_analyzer", "label": "Requirement Analyzer", "role": "Chấm C/T/S/A"},),
    },
    {
        "id": "micro",
        "title": "Tầng Micro (MAS — từng role)",
        "description": "Ghi đè model riêng cho từng role khi chạy MAS trên web.",
        "items": (
            {"id": "analyst", "label": "Analyst", "role": "Phân tích task"},
            {"id": "planner", "label": "Planner", "role": "Lập kế hoạch"},
            {"id": "coder", "label": "Coder", "role": "Viết & sửa mã"},
            {"id": "tester", "label": "Tester", "role": "Viết & chạy test"},
            {"id": "reviewer", "label": "Reviewer", "role": "Review & kết luận"},
            {"id": "hub", "label": "Hub", "role": "Điều phối L3 Star"},
            {"id": "router", "label": "Router", "role": "Định tuyến L2"},
            {"id": "security_reviewer", "label": "Security Reviewer", "role": "Rà soát bảo mật (L2, L4)"},
            {"id": "team_lead", "label": "Team Lead", "role": "Lập và đổi đội L4"},
            {"id": "advisor", "label": "Advisor", "role": "Cố vấn chuyên môn L4"},
            {"id": "specialist_reviewer", "label": "Specialist Reviewer", "role": "Rà soát chuyên môn L4"},
        ),
    },
)
FLOW_MODEL_KEYS = {
    "clarify": "clarifier",
    "business_analyst": "business_analyst",
    "solution_architect": "solution_architect",
    "project_manager": "project_manager",
}
MAS_ROLE_KEYS = ("analyst", "planner", "coder", "tester", "reviewer", "hub", "router",
                "security_reviewer", "team_lead", "advisor", "specialist_reviewer")
VALID_MODEL_KEYS = frozenset(item["id"] for group in MODEL_GROUPS for item in group["items"])
MODELS_FILE = ".raac/webui_models.json"
MODEL_COMMENT_RE = re.compile(r"^\s*#\s*([A-Za-z0-9._-]+/[A-Za-z0-9._:-]+)\s*$")


def _load_yaml_safe(path: Path) -> dict:
    try:
        if path.is_file():
            data = yaml.safe_load(path.read_text(encoding="utf-8-sig"))
            return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        pass
    return {}


def _read_model_defaults(project: Path = PROJECT) -> tuple[dict[str, str], str, list[str]]:
    """Đọc model mặc định và gợi ý từ configs/llm.yaml, pre_executor.yaml, ra.yaml (không ném lỗi nếu file thiếu)."""
    llm_path = project / "configs/llm.yaml"
    llm_data = _load_yaml_safe(llm_path)
    pe_data = _load_yaml_safe(project / "configs/pre_executor.yaml")
    ra_data = _load_yaml_safe(project / "configs/ra.yaml")
    reasoning_data = llm_data.get("reasoning") if isinstance(llm_data.get("reasoning"), dict) else {}
    decision_data = llm_data.get("decision") if isinstance(llm_data.get("decision"), dict) else {}

    base_url = (
        os.getenv("REASONING_LLM_BASE_URL")
        or os.getenv("LLM_BASE_URL")
        or str(reasoning_data.get("base_url") or llm_data.get("base_url") or "http://127.0.0.1:20128/v1")
    )
    default_model = (
        os.getenv("REASONING_LLM_MODEL")
        or os.getenv("LLM_MODEL")
        or str(reasoning_data.get("model") or llm_data.get("model") or "")
    ).strip()
    decision_default = (os.getenv("DECISION_LLM_MODEL") or str(decision_data.get("model") or "")).strip()
    pe_models = pe_data.get("models") if isinstance(pe_data.get("models"), dict) else {}

    defaults: dict[str, str] = {"default": default_model}
    for key in ("clarifier", "business_analyst", "solution_architect", "project_manager"):
        defaults[key] = str(pe_models.get(key) or "").strip()
    defaults["requirement_analyzer"] = str(ra_data.get("model") or "").strip() or decision_default
    profiles = llm_data.get("profiles") if isinstance(llm_data.get("profiles"), dict) else {}
    for role in MAS_ROLE_KEYS:
        named = profiles.get(role) if isinstance(profiles.get(role), dict) else {}
        defaults[role] = decision_default if role in {"hub", "router"} else str(named.get("model") or "").strip()

    suggestions: list[str] = []

    def add_suggestion(value: str) -> None:
        v = str(value or "").strip()
        if v and v not in suggestions:
            suggestions.append(v)

    add_suggestion(default_model)
    add_suggestion(decision_default)
    for prof in (llm_data.get("profiles") or {}).values():
        if isinstance(prof, dict):
            add_suggestion(prof.get("model", ""))
    for val in defaults.values():
        add_suggestion(val)
    if llm_path.is_file():
        try:
            for line in llm_path.read_text(encoding="utf-8-sig").splitlines():
                m = MODEL_COMMENT_RE.match(line)
                if m:
                    add_suggestion(m.group(1))
        except OSError:
            pass
    return defaults, base_url, suggestions

ASSETS = Path(__file__).with_name("assets")
ASSET_TYPES = {"/": ("index.html", "text/html; charset=utf-8"),
               "/app.css": ("app.css", "text/css; charset=utf-8"),
               "/app.js": ("app.js", "text/javascript; charset=utf-8")}
DOC_FILES = {"business_analyst": "ba_spec.md", "solution_architect": "solution_architecture.md",
             "project_manager": "tasks.md"}
MAX_BODY = 1024 * 1024


class ApiError(ValueError):
    def __init__(self, message: str, status: int = 400, *, extra: dict | None = None):
        super().__init__(message)
        self.status = status
        self.extra = dict(extra or {})


DEFAULT_SUMMARY_TOKENS = 300_000


def summary_option(body: dict) -> dict:
    """Per-run LLM context summary (T4) from the run options: off unless `context_summary` is true."""
    try:
        tokens = int(body.get("summary_tokens") or DEFAULT_SUMMARY_TOKENS)
    except (TypeError, ValueError):
        raise ApiError("Ngưỡng tóm tắt context phải là số token") from None
    enabled = body.get("context_summary") is True
    if enabled and tokens < 1000:
        raise ApiError("Ngưỡng tóm tắt context phải từ 1000 token trở lên")
    return {"enabled": enabled, "trigger_tokens": tokens}


def summary_note(option: dict | None) -> str:
    if not option or not option.get("enabled"):
        return ""
    return f" · tóm tắt context khi vượt {option['trigger_tokens']:,} token"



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

    def __init__(self, workspace: Path | None, *, mas=None, open_runtime=None, run_ra=None,
                 list_models=None, project: Path = PROJECT):
        self.workspace = Path(workspace).resolve() if workspace else None
        self.project = Path(project)
        self.jobs = JobRunner()
        self.mas = mas  # thay MAS thật trong test
        self.open_runtime = open_runtime  # thay runtime thật trong test
        self.run_ra = run_ra  # thay RA thật trong test
        self.list_models = list_models  # thay LLMClient.list_models trong test
        self.trace_servers: dict[str, str] = {}
        self.live: dict[str, MasLive] = {}
        self.available_models_cache: list[str] = []
        self.available_loaded = False
        self.model_overrides: dict[str, str] = self._load_workspace_models()

    def artifacts(self) -> Artifacts:
        if self.workspace is None:
            raise ApiError("Chưa chọn workspace")
        return Artifacts(self.workspace)

    # ------------------------------------------------------------------ cấu hình model từng thành phần
    def _models_path(self) -> Path | None:
        return (self.workspace / MODELS_FILE) if self.workspace is not None else None

    def _load_workspace_models(self) -> dict[str, str]:
        path = self._models_path()
        if path is None or not path.is_file():
            return {}
        try:
            raw = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return {}
        if not isinstance(raw, dict):
            return {}
        return {
            k: v.strip()
            for k, v in raw.items()
            if k in VALID_MODEL_KEYS and isinstance(v, str) and v.strip()
        }

    def _persist_workspace_models(self) -> None:
        path = self._models_path()
        if path is None:
            return
        if not self.model_overrides:
            if path.is_file():
                try:
                    path.unlink()
                except OSError:
                    pass
            return
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(self.model_overrides, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")

    def _resolved_models(self) -> tuple[dict[str, str], dict[str, str], str, list[str]]:
        defaults, base_url, suggestions = _read_model_defaults(self.project)
        overrides = dict(self.model_overrides)
        eff_default = overrides.get("default") or defaults["default"]
        effective: dict[str, str] = {"default": eff_default}
        for key in VALID_MODEL_KEYS:
            if key == "default":
                continue
            effective[key] = overrides.get(key) or defaults.get(key) or eff_default
        for value in (*self.available_models_cache, *overrides.values()):
            v = str(value or "").strip()
            if v and v not in suggestions:
                suggestions.append(v)
        return defaults, effective, base_url, suggestions

    def models_status(self) -> dict:
        defaults, effective, base_url, suggestions = self._resolved_models()
        groups = [
            {
                "id": g["id"],
                "title": g["title"],
                "description": g["description"],
                "items": [dict(item) for item in g["items"]],
            }
            for g in MODEL_GROUPS
        ]
        path = self._models_path()
        return {
            "groups": groups,
            "defaults": defaults,
            "overrides": dict(self.model_overrides),
            "effective": effective,
            "custom_count": len(self.model_overrides),
            "suggestions": suggestions,
            "base_url": base_url,
            "available_loaded": self.available_loaded,
            "persisted_path": str(path) if path else None,
        }

    def save_models(self, overrides: dict | None = None, *, reset: bool = False) -> dict:
        if reset:
            self.model_overrides = {}
            self._persist_workspace_models()
            return self.models_status()
        if not isinstance(overrides, dict):
            raise ApiError("overrides phải là JSON object")
        updated = dict(self.model_overrides)
        for key, raw in overrides.items():
            if key not in VALID_MODEL_KEYS:
                raise ApiError(f"Thành phần model không hợp lệ: {key}")
            if raw is None:
                updated.pop(key, None)
                continue
            if not isinstance(raw, str):
                raise ApiError(f"Tên model cho {key} phải là chuỗi")
            value = raw.strip()
            if not value:
                updated.pop(key, None)
                continue
            if len(value) > 200 or any(ch in value for ch in ("\r", "\n", "\0")):
                raise ApiError(f"Tên model không hợp lệ cho {key}")
            updated[key] = value
        self.model_overrides = updated
        self._persist_workspace_models()
        return self.models_status()

    def fetch_available_models(self) -> dict:
        """Hỏi danh sách model sẵn có từ 9router (không lỗi server nếu endpoint đang tắt)."""
        _, base_url, _ = _read_model_defaults(self.project)
        try:
            if self.list_models is not None:
                raw = self.list_models()
                models = asyncio.run(raw) if asyncio.iscoroutine(raw) else list(raw)
            else:
                from raac.llm.client import LLMClient
                from raac.llm.config import load_dotenv, load_llm_config

                load_dotenv(self.project / ".env")
                cfg = load_llm_config(self.project / "configs/llm.yaml")
                cfg = cfg.model_copy(update={"timeout_seconds": min(cfg.timeout_seconds, 10.0), "max_retries": 0})
                base_url = cfg.base_url

                async def _query():
                    client = LLMClient(cfg, log_path=self.project / "results/model-check.jsonl")
                    try:
                        return await client.list_models()
                    finally:
                        await client.aclose()

                models = asyncio.run(_query())
            clean = sorted({str(m).strip() for m in models if str(m or "").strip()})
            self.available_models_cache = clean
            self.available_loaded = True
            return {"models": clean, "base_url": base_url, "error": None}
        except Exception as exc:
            return {"models": list(self.available_models_cache), "base_url": base_url,
                    "error": f"Không lấy được danh sách model từ {base_url}: {type(exc).__name__}: {exc}"}

    def _override_for_component(self, key: str) -> str | None:
        """Model cần truyền để ghi đè cho 1 thành phần Macro/RA (None = giữ nguyên cấu hình YAML)."""
        defaults, _, _ = _read_model_defaults(self.project)
        if self.model_overrides.get(key):
            return self.model_overrides[key]
        if not defaults.get(key) and self.model_overrides.get("default"):
            return self.model_overrides["default"]
        return None

    def _mas_role_overrides(self) -> dict[str, str]:
        return {role: self.model_overrides[role] for role in MAS_ROLE_KEYS if self.model_overrides.get(role)}

    # ------------------------------------------------------------------ đọc
    def overview(self) -> dict:
        if self.workspace is None:
            return {"workspace": None}
        defaults, effective, _, _ = self._resolved_models()
        model_info = {"default": effective["default"] or defaults["default"], "custom_count": len(self.model_overrides)}
        artifacts = self.artifacts()
        usage = artifacts.usage_by_flow()
        flows = {flow: {"state": gate.state(artifacts, flow), "usage": usage.get(flow),
                        "feedback": len(artifacts.feedback_history(flow))} for flow in FLOWS}
        profiles = (ra_cli.RaArtifacts(self.workspace).read_json("requirement_profile.json") or {}).get("profiles", {})
        state = OrchestrationArtifacts(self.workspace).load_state()
        job = self.jobs.current.snapshot(10 ** 9) if self.jobs.current else None
        passed = sum(1 for r in state.tasks.values() if r.status == "passed") if state else 0
        env_info = envvars.status(self.workspace)
        env_summary = {
            "required_count": len(env_info["required"]),
            "missing_count": len(env_info["missing"]),
            "missing": env_info["missing"],
            "provided_count": (
                len(env_info["provided"])
                + len(env_info["custom_keys"])
                + sum(1 for k in env_info["contract_provided"] if k not in env_info["required"])
            ),
            "contract_count": len(env_info["contract"]),
        }
        return {"workspace": str(self.workspace), "request": artifacts.request(), "run_id": artifacts.run_id(),
                "flows": flows, "usage_total": artifacts.usage_total(),
                "ra_usage": ra_cli.RaArtifacts(self.workspace).usage_total(), "micro_usage": _orch_usage(state),
                "profiles_count": len(profiles), "micro_passed": passed,
                "task_count": len((artifacts.read_json("tasks.json") or {}).get("tasks", [])), "job": job,
                "models": model_info, "env": env_summary}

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
                                            and last.mas_status == "completed")} if rec and (rec.status != "pending" or rec.error) else None
            items.append({"id": task_id, "title": task.get("title", ""), "kind": task.get("kind", ""),
                          "depends_on": task.get("depends_on", []),
                          "prerequisite_for": task.get("prerequisite_for") or (rec.prerequisite_for if rec else None),
                          "profile": entry and entry["profile"],
                          "stale": bool(entry) and ra_analyze.stale(artifacts, entry, task_id),
                          "micro": micro_row})
        return {"state": gate.state(artifacts, "project_manager"), "tasks": items, "levels": list(LEVELS),
                "summary": plan.get("summary", ""), "test_command": (plan.get("global_runtime_contract") or {}).get(
                    "test_command", "")}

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
            env_check=envvars.check(self.workspace), workspace=self.workspace)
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
        self.model_overrides = self._load_workspace_models()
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
        model = self._override_for_component(FLOW_MODEL_KEYS[flow])

        async def work(job):
            job.log(f"▶ {flow}" + (f" · model: {model}" if model else "") + (f" · góp ý: {note}" if note else ""))
            result = await pe_cli._run_flow(flow, artifacts, note=note, write=job.log, event_handler=job.on_trace,
                                            open_runtime=self.open_runtime, model=model, auto_assume=auto_assume)
            return {k: v for k, v in result.items() if isinstance(v, (str, int, float, bool, list, dict, type(None)))}
        return self.jobs.start("flow", f"{flow}{' (góp ý)' if note else ''}", work).snapshot()

    def start_analyze(self, task_id: str) -> dict:
        workspace = self.workspace or self.artifacts().workspace
        model = self._override_for_component("requirement_analyzer")

        async def work(job):
            job.log(f"▶ Requirement Analyzer · {task_id}" + (f" · model: {model}" if model else ""))
            return await ra_cli.run_analyze(workspace, task_id, model=model, observe="none", write=job.log,
                                            event_handler=job.on_trace, open_runtime=self.open_runtime)
        return self.jobs.start("analyze", f"Chấm {task_id}", work).snapshot()

    def _require_env_ready(self, workspace: Path) -> None:
        env_info = envvars.status(workspace)
        missing = env_info["missing"]
        if missing:  # báo ngay kèm metadata để web tự mở hộp thoại yêu cầu điền biến môi trường
            raise ApiError(
                f"Thiếu biến môi trường bắt buộc: {', '.join(missing)}. Điền ngay trong hộp thoại Biến môi trường rồi chạy tiếp.",
                status=400,
                extra={"code": "missing_env", "missing": missing, "env": env_info},
            )

    def start_task(self, task_id: str | None, level: str, approve: str, force: bool, gate_enabled: bool,
                   topology: str | None = None, *, model_stream: bool = True,
                   context_summary: dict | None = None) -> dict:
        """Một task (task_id) hoặc cả chuỗi (task_id=None) qua raac.orchestration (auto hoặc ép L1–L4).
        topology: topology khi task chạy L3 (chain | chain_review_loop | star); None = theo configs/orchestration.yaml."""
        workspace = self.workspace or self.artifacts().workspace
        if topology not in (None, *TOPOLOGIES):
            raise ApiError(f"Topology phải là một trong {', '.join(TOPOLOGIES)}")
        if level not in LEVELS:
            raise ApiError(f"Level phải là một trong {', '.join(LEVELS)}")
        self._require_env_ready(workspace)
        label = f"Orchestration {level} · {task_id or 'cả chuỗi'}"
        force_level = None if level == "auto" else level
        default_model = self.model_overrides.get("default") or None
        ra_model = self._override_for_component("requirement_analyzer")
        role_models = self._mas_role_overrides() or None

        async def work(job):
            model_note = []
            if default_model:
                model_note.append(f"default={default_model}")
            if ra_model and ra_model != default_model:
                model_note.append(f"ra={ra_model}")
            if role_models:
                model_note.extend(f"{k}={v}" for k, v in role_models.items())
            job.log(f"▶ {label}" + (" · tự duyệt mọi lệnh" if approve == "all" else "")
                    + (f" · model: {', '.join(model_note)}" if model_note else "")
                    + summary_note(context_summary))
            cfg = orch_cfg.load_config()
            cfg.task_gate.run_test_command = gate_enabled
            mas = self.mas or self._mas_runner(job, approve, model_stream=model_stream,
                                               context_summary=context_summary)

            def on_event(event: dict) -> None:
                kind, tid = event.get("event"), event.get("task_id", "")
                if tid:
                    job.meta["task_id"] = tid
                if kind == "task_env_required":
                    job.log(f"[{tid}] Cần điền biến môi trường: {', '.join(event.get('missing') or [])}")
                elif kind == "task_ra_started":
                    job.log(f"[{tid}] Đang chấm Requirement Profile (C,T,S,A)...")
                elif kind == "task_ra_skipped":
                    job.log(f"[{tid}] Bỏ qua Requirement Analyzer (đang ép {event.get('force_level')}).")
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
                elif kind == "task_prerequisite_created":
                    job.log(
                        f"➕ [{tid}] Reviewer tạo task tiên quyết {event.get('prerequisite_task_id')} trước {tid}: "
                        f"{event.get('title')} ({', '.join(event.get('target_paths') or [])})"
                    )
                elif kind == "task_prerequisite_rejected":
                    job.log(f"⚠ [{tid}] Bỏ qua đề xuất task tiên quyết: {event.get('reason')}")
                elif kind == "task_failed":
                    job.log(f"✖ FAILED {tid}: {event.get('error')}")

            if task_id is None:
                res = await orch_runner.run_pipeline(
                    workspace, config=cfg, force_level=force_level, topology=topology,
                    model=default_model, ra_model=ra_model, role_models=role_models,
                    retry_failed=True, allow_config_changes=True,
                    auto_approve=(approve == "all"),
                    approval_handler=None if approve == "all" else job.approve,
                    env_handler=job.request_env,
                    event_handler=job.on_trace, on_task_event=on_event,
                    run_ra=self.run_ra, run_mas=mas,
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
                model=default_model, ra_model=ra_model, role_models=role_models,
                auto_approve=(approve == "all"),
                approval_handler=None if approve == "all" else job.approve,
                env_handler=job.request_env,
                event_handler=job.on_trace, on_task_event=on_event,
                run_ra=self.run_ra, run_mas=mas,
            )
        return self.jobs.start("task", label, work).snapshot()

    def _mas_runner(self, job, approve: str, *, model_stream: bool = True, context_summary: dict | None = None):
        from raac import mas_cli

        async def approve_all(request):
            from raac.harness.layer1_lifecycle import ApprovalDecision
            job.log(f"✓ Tự duyệt: {request.get('tool')} {str(request.get('arguments'))[:160]}")
            return ApprovalDecision(**{k: request[k] for k in ("invocation_id", "revision", "operation_id",
                                                               "arguments_hash")}, approve=True)

        async def run(workspace, requirement, topology="chain", approval_handler=None, *, level="L3",
                      event_handler=None, model=None, hub=None, test_spec=None,
                      role_models=None, acceptance_criteria=None, resume_from=None, task_artifact=None,
                      requirement_profile=None, run_handler=None, **_kwargs):
            def started(info):  # MAS báo run_id/log/topology ngay khi bắt đầu: web vẽ graph trực tiếp
                job.meta["run"] = {key: info.get(key) for key in ("run_id", "level", "topology")}
                if run_handler is not None:
                    run_handler(info)
            return await mas_cli.run_local(
                workspace, requirement, topology=topology,
                approval_handler=approve_all if approve == "all" else (approval_handler or job.approve),
                level=level, stream=model_stream, event_handler=event_handler or job.on_trace,
                run_handler=started, model=model, hub=hub, test_spec=test_spec,
                role_models=role_models,
                acceptance_criteria=acceptance_criteria, resume_from=resume_from,
                task_artifact=task_artifact, requirement_profile=requirement_profile,
                context_summary=context_summary,
            )
        return run

    def stop_job(self) -> dict:
        """Dừng việc nền đang chạy (hủy asyncio task + mở khóa hộp thoại duyệt nếu đang chờ)."""
        snap = self.jobs.stop()
        if snap is None:
            raise ApiError("Không có tác vụ nào đang chạy", 400)
        return snap

    def start_resume_role(
        self,
        task_id: str,
        run_id: str,
        role: str,
        approve: str,
        gate_enabled: bool,
        topology: str | None = None,
        note: str | None = None,
        *,
        model_stream: bool = True,
        context_summary: dict | None = None,
    ) -> dict:
        """Chạy tiếp hoặc chạy lại một task L3 bắt đầu từ `role`, dùng lại đầu ra các role trước của `run_id`."""
        workspace = self.workspace or self.artifacts().workspace
        if not task_id:
            raise ApiError("Thiếu mã task")
        if role not in orch_runner.L3_RESUME_ORDER:
            raise ApiError(f"Role phải là một trong {', '.join(orch_runner.L3_RESUME_ORDER)}")
        if topology not in (None, *TOPOLOGIES):
            raise ApiError(f"Topology phải là một trong {', '.join(TOPOLOGIES)}")
        path = self._run_log(run_id)
        results_dir = path.parent.parent
        self._require_env_ready(workspace)
        # Kiểm tra trước điều kiện tiên quyết của role để báo lỗi 400 ngay thay vì chết nền
        orch_runner.extract_l3_resume_state(run_id, role, results_dir=results_dir)

        default_model = self.model_overrides.get("default") or None
        role_models = self._mas_role_overrides() or None
        clean_note = (note or "").strip() or None
        label = f"Chạy từ {role} · {task_id}"

        async def work(job):
            job.meta["task_id"] = task_id
            model_note = []
            if default_model:
                model_note.append(f"default={default_model}")
            if role_models:
                model_note.extend(f"{k}={v}" for k, v in role_models.items())
            job.log(f"▶ {label} (từ {run_id})"
                    + (" · tự duyệt mọi lệnh" if approve == "all" else "")
                    + (f" · model: {', '.join(model_note)}" if model_note else "")
                    + (f" · ghi chú: {clean_note}" if clean_note else "")
                    + summary_note(context_summary))
            cfg = orch_cfg.load_config()
            cfg.task_gate.run_test_command = gate_enabled
            mas = self.mas or self._mas_runner(job, approve, model_stream=model_stream,
                                               context_summary=context_summary)

            def on_event(event: dict) -> None:
                kind, tid = event.get("event"), event.get("task_id", "")
                if kind == "task_env_required":
                    job.log(f"[{tid}] Cần điền biến môi trường: {', '.join(event.get('missing') or [])}")
                elif kind == "task_mas_started":
                    job.log(f"[{tid}] Đang chạy tiếp L3 từ {event.get('entry_node')}...")
                elif kind == "task_gate_started":
                    job.log(f"[{tid}] Đang chạy Task Gate...")
                elif kind == "task_passed":
                    job.log(f"✔ PASSED {tid} ở L3 · run {event.get('mas_run_id')}")
                elif kind == "task_prerequisite_created":
                    job.log(
                        f"➕ [{tid}] Reviewer tạo task tiên quyết {event.get('prerequisite_task_id')} trước {tid}: "
                        f"{event.get('title')} ({', '.join(event.get('target_paths') or [])})"
                    )
                elif kind == "task_prerequisite_rejected":
                    job.log(f"⚠ [{tid}] Bỏ qua đề xuất task tiên quyết: {event.get('reason')}")
                elif kind == "task_failed":
                    job.log(f"✖ FAILED {tid}: {event.get('error')}")

            return await orch_runner.resume_task_from_role(
                workspace, task_id, source_run_id=run_id, entry_node=role,
                config=cfg, topology=topology, model=default_model, role_models=role_models,
                auto_approve=(approve == "all"),
                approval_handler=None if approve == "all" else job.approve,
                env_handler=job.request_env,
                event_handler=job.on_trace, on_task_event=on_event,
                run_mas=mas,
                note=clean_note, results_dir=results_dir, project=self.project,
            )
        return self.jobs.start("resume_role", label, work).snapshot()

    def start_gate(self, task_id: str, approve: str) -> dict:
        """Chạy lại riêng Task Gate cho task mà MAS đã PASS (vd. gate lỗi lệnh/môi trường), không chạy lại MAS."""
        workspace = self.workspace or self.artifacts().workspace
        self._require_env_ready(workspace)

        async def work(job):
            job.log(f"▶ Task Gate · {task_id}")
            outcome = await orch_runner.rerun_gate(
                workspace, task_id, auto_approve=(approve == "all"),
                approval_handler=None if approve == "all" else job.approve,
                env_handler=job.request_env,
            )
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

    def _parse_context_args(self, run_id: str, agent: str, turn: str | None = None) -> tuple[Path, int | None]:
        if not agent or not agent.replace("_", "").isalnum():
            raise ApiError("Tên role không hợp lệ")
        turn_index = None
        if turn is not None and turn != "":
            try:
                turn_index = int(turn)
            except ValueError:
                raise ApiError("turn phải là số nguyên") from None
        return self._run_log(run_id), turn_index

    def mas_context(self, run_id: str, agent: str, turn: str | None = None, full: str | None = None) -> dict:
        """Theo dõi context từng lượt gọi (turn-by-turn) của một role trong run MAS (cả khi đang chạy)."""
        path, turn_index = self._parse_context_args(run_id, agent, turn)
        want_full = str(full or "").strip().lower() in {"1", "true", "yes"}
        return {"run_id": run_id, **context_trace(path, agent, turn_index=turn_index, full=want_full)}

    def mas_context_raw(self, run_id: str, agent: str, turn: str | None = None) -> dict:
        """Trả nguyên vẹn JSON payload gửi đi (request) và nhận về (response) của 1 lượt gọi LLM."""
        path, turn_index = self._parse_context_args(run_id, agent, turn)
        return {"run_id": run_id, **raw_llm_payload(path, agent, turn_index=turn_index)}

    def env_status(self) -> dict:
        """Biến môi trường của dự án: bắt buộc, hợp đồng kiến trúc, biến tuỳ chỉnh trong .env (không trả giá trị)."""
        return envvars.status(self.artifacts().workspace)

    def save_env(self, values: dict | None = None, *, delete: list | None = None) -> dict:
        workspace = self.artifacts().workspace
        if delete is not None:
            if not isinstance(delete, list):
                raise ApiError("delete phải là danh sách tên biến")
            bad = [str(k) for k in delete if not isinstance(k, str) or not envvars.ENV_KEY_RE.fullmatch(k.strip())]
            if bad:
                raise ApiError(f"Tên biến môi trường không hợp lệ: {', '.join(bad)}")
            envvars.delete_keys(workspace, delete)
        if values is not None:
            if not isinstance(values, dict):
                raise ApiError("values phải là JSON object")
            clean: dict[str, str] = {}
            for raw_k, raw_v in values.items():
                name = str(raw_k or "").strip()
                val = str(raw_v or "")
                if not name and not val:
                    continue
                if not envvars.ENV_KEY_RE.fullmatch(name):
                    raise ApiError(f"Tên biến môi trường không hợp lệ: {name} (chỉ dùng A-Z, 0-9 và _)")
                if any(ch in val for ch in ("\r", "\n", "\0")):
                    raise ApiError(f"Giá trị của {name} không được chứa ký tự xuống dòng")
                if val != "":
                    clean[name] = val
            if clean:
                envvars.save_values(workspace, clean)
        return self.env_status()

    def submit_env_request(self, request_id: str, values: dict | None = None, *, cancel: bool = False) -> dict:
        """Trả lời yêu cầu điền biến môi trường đang tạm dừng trong job nền."""
        job = self.jobs.current
        if job is None or job.status != "running":
            raise ApiError("Không có tác vụ nào đang chờ điền biến môi trường", 400)
        return job.submit_env(request_id, values, cancel=cancel)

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

    def _task_for_run(self, run_id: str) -> str | None:
        if self.workspace:
            state = OrchestrationArtifacts(self.workspace).load_state()
            if state:
                for tid, rec in state.tasks.items():
                    if rec.mas_run_id == run_id or any(a.mas_run_id == run_id for a in rec.attempts):
                        return tid
        job = self.jobs.current
        if job and (job.meta.get("run") or {}).get("run_id") == run_id:
            return job.meta.get("task_id")
        return None

    def mas_live(self, run_id: str) -> dict:
        """Graph role + token của một run MAS (đang chạy hoặc đã xong)."""
        path = self._run_log(run_id)
        if run_id not in self.live:
            meta = ((self.jobs.current.meta.get("run") if self.jobs.current else None) or {})
            self.live[run_id] = MasLive(path, meta.get("level") if meta.get("run_id") == run_id else None,
                                        meta.get("topology") if meta.get("run_id") == run_id else None)
        snap = self.live[run_id].snapshot()
        snap["task_id"] = self._task_for_run(run_id)
        try:
            resume_info = orch_runner.inspect_l3_resume_options(run_id, results_dir=path.parent.parent)
        except (ValueError, OSError):
            resume_info = {"resumable_roles": [], "recommended_resume": None}
        snap["resumable_roles"] = resume_info.get("resumable_roles", [])
        snap["recommended_resume"] = resume_info.get("recommended_resume")
        return snap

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
                "/api/models": lambda: state.models_status(),
                "/api/models/available": lambda: state.fetch_available_models(),
                "/api/mas_handoffs": lambda: state.mas_handoffs(query.get("run_id", ""), query.get("agent", "")),
                "/api/mas_context": lambda: state.mas_context(
                    query.get("run_id", ""), query.get("agent", ""), query.get("turn"), query.get("full"),
                ),
                "/api/mas_context_raw": lambda: state.mas_context_raw(
                    query.get("run_id", ""), query.get("agent", ""), query.get("turn"),
                ),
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
                                                           model_stream=body.get("model_stream", True) is not False,
                                                           context_summary=summary_option(body)),
                "/api/env": lambda: state.save_env(body.get("values"), delete=body.get("delete")),
                "/api/env/submit": lambda: state.submit_env_request(
                    str(body.get("id", "")), body.get("values"), cancel=bool(body.get("cancel"))
                ),
                "/api/models": lambda: state.save_models(body.get("overrides"), reset=bool(body.get("reset"))),
                "/api/orch/gate": lambda: state.start_gate(str(body.get("task", "")),
                                                           "all" if body.get("approve") == "all" else "ask"),
                "/api/orch/resume_role": lambda: state.start_resume_role(
                    str(body.get("task", "")),
                    str(body.get("run_id", "")),
                    str(body.get("role", "")),
                    "all" if body.get("approve") == "all" else "ask",
                    body.get("gate", True) is not False,
                    str(body["topology"]) if body.get("topology") else None,
                    str(body.get("note", "")) or None,
                    model_stream=body.get("model_stream", True) is not False,
                    context_summary=summary_option(body),
                ),
                "/api/job/stop": lambda: state.stop_job(),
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
                self.json(exc.status, {"error": str(exc), **exc.extra})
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
