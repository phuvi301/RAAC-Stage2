"""Gom đầu vào cho Requirement Analyzer bằng code (không qua model), dùng chung chuẩn cắt lát với project_manager.

- select_task: lấy task theo id trong tasks.json (+ tên các task nó phụ thuộc).
- build_ra_context: kiểm tra mọi id BA/SA mà task trỏ tới, gọi project_manager.build_context_slice rồi tách thành
  (spec_context, architecture_context) gửi thẳng ở lượt gọi LLM duy nhất.
- rubric_text / prompt_with_rubric / prompt_in_sync / sync_prompt: đồng bộ rubric mục 2-7 vào system prompt.
"""

import re
from pathlib import Path

from pydantic import ValidationError

from raac.pre_executor.flows.project_manager import build_context_slice

from .contracts import RUBRIC_MARKER, TaskInput


class ContextError(ValueError):
    pass


def select_task(tasks_data: dict | list, task_id: str) -> tuple[TaskInput, list[dict]]:
    items = tasks_data.get("tasks", []) if isinstance(tasks_data, dict) else tasks_data
    by_id = {str(item.get("id")): item for item in items if isinstance(item, dict)}
    if task_id not in by_id:
        known = ", ".join(sorted(by_id)) or "(trống)"
        raise ContextError(f"Không có task {task_id} trong tasks.json. Các task có: {known}")
    try:
        task = TaskInput.model_validate(by_id[task_id])
    except ValidationError as exc:
        fields = ", ".join(".".join(map(str, error["loc"])) for error in exc.errors())
        raise ContextError(f"Task {task_id} trong tasks.json thiếu hoặc sai trường: {fields}") from None
    dependencies = [{"id": dep, "title": by_id.get(dep, {}).get("title", "(không có trong tasks.json)")}
                    for dep in task.depends_on]
    return task, dependencies


def entity_ids(architecture: dict | None, task: TaskInput) -> set[str] | None:
    """ENT-n mà task chạm: theo data model của task (entity_ids), không ra gì thì theo module (owns_entities).
    None khi không có kiến trúc dạng json: khi đó gửi mọi thực thể."""
    if not architecture:
        return None
    # data model chỉ đúng hơn module (kiểu MVC: một module model sở hữu mọi thực thể); data model không gắn thực thể
    # nào thì mới dựa vào module.
    found = {eid for model in architecture.get("data_models", []) if model.get("id") in task.data_model_ids
             for eid in model.get("entity_ids", [])}
    return found or {eid for module in architecture.get("modules", []) if module.get("id") in task.module_ids
                     for eid in module.get("owns_entities", [])}


def build_ra_context(ba_spec: dict, sa_data: dict, task: TaskInput, *,
                     include_security: bool = False) -> tuple[dict, dict]:
    """Kiểm tra id BA/SA rồi dùng chung build_context_slice của PM để tạo (spec_context, architecture_context)."""
    requirements = {fr["id"]: fr for fr in ba_spec.get("functional_requirements", [])}
    ac_ids = {ac["id"] for fr in requirements.values() for ac in fr.get("acceptance_criteria", [])}
    ba_known = {
        "AC": ac_ids,
        "FR": set(requirements),
        "feature": {f["id"] for f in ba_spec.get("features", [])},
        "EC": {c["id"] for c in ba_spec.get("edge_cases", [])},
        "NFR": {n["id"] for n in ba_spec.get("non_functional_requirements", [])},
    }
    for label, ids in (("AC", task.acceptance_criteria_ids), ("FR", task.fr_ids), ("feature", task.feature_ids),
                       ("EC", task.edge_case_ids), ("NFR", task.nfr_ids)):
        unknown = [item for item in ids if item not in ba_known[label]]
        if unknown:
            raise ContextError(f"Task {task.id} trỏ tới {label} không có trong ba_spec.json: {', '.join(unknown)}")

    sa_known = {
        "module": {m["id"] for m in sa_data.get("modules", [])},
        "API": {a["id"] for a in sa_data.get("api_contracts", [])},
        "data model": {d["id"] for d in sa_data.get("data_models", [])},
        "constraint": {c["id"] for c in sa_data.get("global_constraints", [])},
    }
    for label, ids in (("module", task.module_ids), ("API", task.api_contract_ids),
                       ("data model", task.data_model_ids), ("constraint", task.constraint_ids)):
        unknown = [item for item in ids if item not in sa_known[label]]
        if unknown:
            raise ContextError(
                f"Task {task.id} trỏ tới {label} không có trong solution_architecture.json: {', '.join(unknown)}"
            )

    sliced = build_context_slice(task.model_dump(), ba_spec, sa_data)
    features = {f["id"] for f in sliced["features"]} | {fr["feature_id"] for fr in sliced["functional_requirements"]}
    entities = entity_ids(sa_data, task)
    spec_context = {
        "features": sliced["features"],
        "functional_requirements": sliced["functional_requirements"],
        "business_rules": sliced["business_rules"],
        "edge_cases": sliced["edge_cases"],
        "user_flows": [{"id": u["id"], "name": u.get("name", ""), "feature_ids": u.get("feature_ids", [])}
                       for u in ba_spec.get("user_flows", []) if features & set(u.get("feature_ids", []))],
        "non_functional_requirements": sliced["non_functional_requirements"],
        "external_integrations": sliced["external_integrations"],
        "key_entities": [e for e in ba_spec.get("key_entities", [])
                         if entities is None or e.get("id") in entities or e.get("name") in entities],
        "constraints": ba_spec.get("constraints", []),
        "assumptions": sliced["relevant_assumptions"],
        "open_questions": sliced["relevant_open_questions"],
    }
    security = sliced["security_architecture"]
    if security is None and include_security:
        security = sa_data.get("security_architecture") or None
    architecture_context = {
        "summary": sa_data.get("summary", ""),
        "tech_stack": sa_data.get("tech_stack", {}),
        "runtime_contract": sa_data.get("runtime_contract", {}),
        "modules": sliced["modules"],
        "data_models": sliced["data_models"],
        "api_contracts": sliced["api_contracts"],
        "global_constraints": sliced["global_constraints"],
        "security_architecture": security,
        "decisions": sa_data.get("decisions", []),
    }
    return spec_context, architecture_context


def rubric_text(path: Path) -> str:
    """Mục 2-7 của rubric (ranh giới trục, định nghĩa, yếu tố, thang điểm, ví dụ)."""
    text = Path(path).read_text(encoding="utf-8-sig")
    start = re.search(r"^# 2\.", text, re.MULTILINE)
    end = re.search(r"^# 8\.", text, re.MULTILINE)
    if not start:
        raise ContextError(f"Rubric {path} không có mục '# 2.'")
    return text[start.start():end.start() if end else len(text)].strip()


def prompt_with_rubric(prompt: str, rubric: str) -> str:
    """Phần hướng dẫn của prompt (trước RUBRIC_MARKER) + marker + rubric mục 2-7."""
    instructions = prompt.split(RUBRIC_MARKER, 1)[0].rstrip()
    return f"{instructions}\n\n{RUBRIC_MARKER}\n\n# RAAC 4-axis rubric (sections 2-7)\n\n{rubric}\n"


def prompt_in_sync(prompt_path: Path, rubric_path: Path) -> bool:
    prompt = Path(prompt_path).read_text(encoding="utf-8-sig")
    return prompt.strip() == prompt_with_rubric(prompt, rubric_text(rubric_path)).strip()


def sync_prompt(prompt_path: Path, rubric_path: Path) -> bool:
    """Ghi lại phần rubric trong prompt của role theo file rubric. Trả True nếu có thay đổi."""
    prompt = Path(prompt_path).read_text(encoding="utf-8-sig")
    updated = prompt_with_rubric(prompt, rubric_text(rubric_path))
    if prompt.strip() == updated.strip():
        return False
    Path(prompt_path).write_text(updated, encoding="utf-8")
    return True
