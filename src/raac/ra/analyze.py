"""Chấm Requirement Profile (C, T, S, A) cho một task đã duyệt ở Tầng Macro.

Vào:  tasks.json, ba_spec.json, solution_architecture.json trong .raac/pre_executor/ (đã duyệt đủ mọi flow Macro).
      Code gom spec_context và architecture_context gửi thẳng ở lượt gọi LLM duy nhất; rubric nằm trong system prompt.
Ra:   một mục trong <workspace>/.raac/ra/requirement_profile.json (+ requirement_profile.md).
Luật cứng (sai thì gửi lại agent kèm lỗi): factors của mỗi trục chỉ lấy từ bảng yếu tố của trục đó.
Tín hiệu mềm (không chặn, ghi vào `checks` để người xem lại): weak phrase / thiếu metric mà T thấp; từ khóa bảo mật
      mà S = 1; dấu hiệu đổi kiến trúc hoặc có API/DM trên task mà A = 1.
"""

import hashlib
import json
import re
import uuid
from datetime import datetime, timezone
from pathlib import Path

from raac.pre_executor import gate
from raac.pre_executor.artifacts import FLOWS
from raac.pre_executor.flows.base import run_role
from raac.pre_executor.runtime import PROJECT

from .context import build_ra_context, select_task
from .contracts import AXES, AXIS_FACTORS, PROMPT_FILE, RUBRIC_VERSION, RequirementProfileOutput
from .render import render_profiles

FLOW = "analyze"
ROLE = "RequirementAnalyzer"
SPEC = "ba_spec.json"
ARCHITECTURE_DATA = "solution_architecture.json"
# Task không có AC theo thiết kế của PM: tín hiệu "thiếu AC" không áp dụng.
NO_AC_KINDS = ("bootstrap", "hardening")

# Wilson et al. (1997) và rubric mục 4.2: cụm từ mơ hồ không đo được.
WEAK_PHRASES = re.compile(
    r"\b(adequate|appropriate|user[- ]friendly|effective|efficient|easy|fast|flexible|robust|as needed|"
    r"if possible|thân thiện|phù hợp|hiệu quả|dễ dùng|nhanh chóng|linh hoạt|ổn định|khi cần)\b", re.IGNORECASE)
SECURITY_WORDS = re.compile(
    r"\b(auth\w*|login|đăng nhập|mật khẩu|password|token|session|phiên|quyền|role|permission|otp|payment|"
    r"thanh toán|pii|cá nhân|encrypt\w*|mã hóa|admin|quản trị)\b", re.IGNORECASE)
ARCHITECTURE_WORDS = re.compile(
    r"\b(api|endpoint|schema|migration|queue|cache|service|webhook|integration|tích hợp|deploy\w*|"
    r"bảng dữ liệu|cơ sở dữ liệu|database)\b", re.IGNORECASE)


def _sha(data) -> str:
    return hashlib.sha256(json.dumps(data, ensure_ascii=False, sort_keys=True).encode("utf-8")).hexdigest()[:16]


def _task_spec_text(task, spec_ctx: dict) -> str:
    return " ".join([
        task.title,
        task.goal,
        task.verification_scope,
        task.integration_notes,
        *(f"{ac['given']} {ac['when']} {ac['then']}" for fr in spec_ctx["functional_requirements"]
          for ac in fr.get("acceptance_criteria", [])),
    ])


def require_macro_approved(sources) -> None:
    for flow in FLOWS:
        current = gate.state(sources, flow)
        if current != "approved":
            raise gate.GateError(f"Cần duyệt flow {flow} trước khi chạy Requirement Analyzer (hiện: {current})")


def _load_context(sources, task_id: str) -> tuple:
    tasks = sources.read_json("tasks.json")
    spec = sources.read_json(SPEC)
    sa_data = sources.read_json(ARCHITECTURE_DATA)
    if tasks is None:
        raise ValueError(f"Chưa có tasks.json trong {sources.folder} (chạy flow project_manager trước)")
    if spec is None:
        raise ValueError(f"Chưa có {SPEC} trong {sources.folder} (chạy flow business_analyst trước)")
    if sa_data is None:
        raise ValueError(f"Chưa có {ARCHITECTURE_DATA} trong {sources.folder} (chạy flow solution_architect trước)")
    task, dependencies = select_task(tasks, task_id)
    spec_ctx, arch_ctx = build_ra_context(spec, sa_data, task)
    if arch_ctx["security_architecture"] is None and SECURITY_WORDS.search(_task_spec_text(task, spec_ctx)):
        spec_ctx, arch_ctx = build_ra_context(spec, sa_data, task, include_security=True)
    return task, dependencies, spec_ctx, arch_ctx


def check_against():
    def check(output: RequirementProfileOutput) -> list[str]:
        problems = []
        for axis in AXES:
            wrong = [f for f in getattr(output, axis).factors if f not in AXIS_FACTORS[axis]]
            if wrong:
                problems.append(f"{axis}.factors {wrong} are not {axis} factors; use only {list(AXIS_FACTORS[axis])}")
        return problems
    return check


def soft_checks(output: RequirementProfileOutput, task, context: dict) -> list[str]:
    """Tín hiệu bằng code để người xem lại; không ép điểm vì rubric là phán đoán."""
    text = _task_spec_text(task, context)
    notes = []
    weak = sorted({m.group(0).lower() for m in WEAK_PHRASES.finditer(text)})
    if weak and output.testability.score <= 2:
        notes.append(f"testability {output.testability.score} nhưng có cụm mơ hồ: {', '.join(weak)}")
    if (not task.acceptance_criteria_ids and task.kind not in NO_AC_KINDS and not task.verification_scope.strip()
            and output.testability.score <= 2):
        notes.append(f"testability {output.testability.score} nhưng task không có acceptance criteria")
    security = sorted({m.group(0).lower() for m in SECURITY_WORDS.finditer(text)})
    if security and output.security.score == 1:
        notes.append(f"security 1 nhưng có từ khóa bảo mật: {', '.join(security)}")
    arch_words = sorted({m.group(0).lower() for m in ARCHITECTURE_WORDS.finditer(
        " ".join([text, *task.target_paths, *task.api_contract_ids, *task.data_model_ids]))})
    arch_refs = [*task.api_contract_ids, *task.data_model_ids]
    if (arch_words or arch_refs) and output.architecture_impact.score == 1:
        notes.append(f"architecture_impact 1 nhưng có dấu hiệu đổi kiến trúc: {', '.join([*arch_words, *arch_refs])}")
    return notes


def _input_hashes(task, spec_ctx: dict, arch_ctx: dict, prompt_path: Path | None = None) -> dict[str, str]:
    prompt_file = Path(prompt_path) if prompt_path else (PROJECT / PROMPT_FILE)
    prompt_text = prompt_file.read_text(encoding="utf-8-sig") if prompt_file.is_file() else ""
    return {
        "task": _sha(task.model_dump()),
        "spec_context": _sha(spec_ctx),
        "architecture_context": _sha(arch_ctx),
        "rubric_version": RUBRIC_VERSION,
        "prompt": _sha(prompt_text),
    }


async def run(sources, store, runtime, config, task_id: str, *, prompt_path: Path | None = None) -> dict:
    """sources: Artifacts của pre_executor (tasks.json, ba_spec.json, solution_architecture.json);
    store: Artifacts của ra (requirement_profile.json)."""
    require_macro_approved(sources)
    task, dependencies, spec_ctx, arch_ctx = _load_context(sources, task_id)

    payload = {
        "task": task.model_dump(),
        "dependencies": dependencies,
        "spec_context": spec_ctx,
        "architecture_context": arch_ctx,
        "axis_factors": {axis: list(factors) for axis, factors in AXIS_FACTORS.items()},
        "rubric_version": RUBRIC_VERSION,
    }
    # work_id riêng cho từng lần chấm: harness không đưa lượt chấm của task khác, hay lần chấm trước của chính task
    # này (đầu vào có thể đã đổi), vào previous_attempt; các lần chạy lại vì vi phạm luật trong lần này vẫn dùng chung.
    attempt_id = uuid.uuid4().hex[:8]
    output = await run_role(runtime, f"{FLOW}:{task_id}:{attempt_id}", ROLE, RequirementProfileOutput, payload,
                            check_against(), retries=config.max_flow_retries, level="RA")
    entry = {
        "task_id": task_id,
        **output.model_dump(),
        "profile": [getattr(output, axis).score for axis in AXES],
        "checks": soft_checks(output, task, spec_ctx),
        "rubric_version": RUBRIC_VERSION, "run_id": runtime.run_id,
        "inputs": _input_hashes(task, spec_ctx, arch_ctx, prompt_path=prompt_path),
        "analyzed_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "human": None,  # điểm người sửa (nếu có) để đối chiếu với analyzer
    }
    data = store.read_json("requirement_profile.json") or {"profiles": {}}
    data["profiles"][task_id] = entry
    store.write_json("requirement_profile.json", data)
    path = store.write_text("requirement_profile.md", render_profiles(data["profiles"]))
    profile = entry["profile"]
    return {"status": "done", "run_id": runtime.run_id, "path": str(store.path("requirement_profile.json")),
            "profile": profile, "checks": entry["checks"],
            "message": (f"{task_id}: (C={profile[0]}, T={profile[1]}, S={profile[2]}, A={profile[3]})"
                        + (f"\n  Cần xem lại: " + "; ".join(entry["checks"]) if entry["checks"] else "")
                        + f"\n  Kết quả: {store.path('requirement_profile.json')} (đọc: {path})")}


def stale(sources, entry: dict, task_id: str, *, prompt_path: Path | None = None) -> bool:
    """Đầu vào (Macro gate, task, spec_context, architecture_context, rubric_version, prompt) đã đổi kể từ lần chấm."""
    try:
        require_macro_approved(sources)
        task, _, spec_ctx, arch_ctx = _load_context(sources, task_id)
    except (ValueError, gate.GateError):
        return True
    return _input_hashes(task, spec_ctx, arch_ctx, prompt_path=prompt_path) != entry.get("inputs")
