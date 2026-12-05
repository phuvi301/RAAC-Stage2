"""Tạo và chèn task tiên quyết (prerequisite fix task) ngay trước task bị chặn do lỗi ngoài phạm vi.

Khi Reviewer trả `decision == "reject_final"` kèm `prerequisite_task` (vì lỗi nằm ở file ngoài `target_paths` của task
hiện tại, vd. backend T1 bỏ sót route `/staff/menu` chặn frontend T3), orchestrator:
1. Kiểm tra an toàn: đường dẫn tương đối POSIX, không chạm `.raac/` hay file secret, ít nhất 1 đường dẫn thực sự nằm
   ngoài `target_paths` của task bị chặn, không tạo lồng nhau cho một task tiên quyết khác, và không vượt giới hạn
   `MAX_PREREQUISITES_PER_TASK`.
2. Sinh task mới `T<n+1>` (`kind="hardening"`, `acceptance_criteria_ids=[]`) kế thừa `depends_on` của task bị chặn,
   cắt `context_slice` bằng `project_manager.build_context_slice`, chèn ngay trước task bị chặn trong `tasks.json`
   (+ render `tasks.md`), đồng bộ hash `approvals.json["project_manager"]`, đồng bộ `state.json` (gắn `T<n+1>` vào
   `depends_on` của task bị chặn và đưa task bị chặn về `pending` kèm xóa prompt cũ đã cache).
"""

import re
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any

from raac.harness.layer3_execution.tools.paths import is_secret_file
from raac.pre_executor.artifacts import Artifacts
from raac.pre_executor.flows._checks import validate_relative_path
from raac.pre_executor.flows.project_manager import build_context_slice
from raac.pre_executor.render import render_tasks

from .context import _in_targets
from .store import OrchestrationArtifacts, OrchestrationState, TaskRecord, sha256_file

MAX_PREREQUISITES_PER_TASK = 2
TASK_ID_RE = re.compile(r"^T(\d+)$")


class PrerequisiteTaskError(ValueError):
    """Đề xuất task tiên quyết không hợp lệ hoặc vượt ngưỡng bảo vệ chống lặp."""


def extract_prerequisite_proposal(mas_record: Mapping[str, Any] | None) -> dict[str, Any] | None:
    """Trích `prerequisite_task` từ kết quả Reviewer (L3 `review_report` hoặc L1/L2 `review`), hoặc None."""
    if not isinstance(mas_record, Mapping):
        return None
    review = mas_record.get("review_report")
    if not isinstance(review, Mapping):
        review = mas_record.get("review")
    if not isinstance(review, Mapping):
        return None
    proposal = review.get("prerequisite_task")
    if not isinstance(proposal, Mapping):
        return None
    if not all(isinstance(proposal.get(k), str) and proposal.get(k, "").strip()
               for k in ("title", "goal", "verification_scope", "reason")):
        return None
    paths = proposal.get("target_paths")
    if not isinstance(paths, list) or not paths:
        return None
    return {
        "title": str(proposal["title"]).strip(),
        "goal": str(proposal["goal"]).strip(),
        "target_paths": [str(p).strip() for p in paths if str(p).strip()],
        "verification_scope": str(proposal["verification_scope"]).strip(),
        **({"retry_verification": proposal["retry_verification"]} if proposal.get("retry_verification") else {}),
        "reason": str(proposal["reason"]).strip(),
    }


def _normalize_target_paths(paths: Sequence[str], blocked_targets: Sequence[str]) -> list[str]:
    cleaned: list[str] = []
    seen: set[str] = set()
    for raw in paths:
        item = str(raw or "").strip()
        err = validate_relative_path(item)
        if err:
            raise PrerequisiteTaskError(f"target_paths không hợp lệ ({item!r}): {err}")
        normalized = item.rstrip("/")
        if not normalized or normalized == ".":
            raise PrerequisiteTaskError(f"target_paths quá rộng ({item!r}): phải chỉ định file hoặc thư mục cụ thể")
        parts = normalized.split("/")
        if parts[0] == ".raac":
            raise PrerequisiteTaskError(f"target_paths không được nhắm vào thư mục nội bộ .raac ({item!r})")
        if is_secret_file(parts[-1]):
            raise PrerequisiteTaskError(f"target_paths không được nhắm vào file bí mật ({item!r})")
        if normalized not in seen:
            seen.add(normalized)
            cleaned.append(normalized)
    if not cleaned:
        raise PrerequisiteTaskError("prerequisite_task.target_paths rỗng")
    if blocked_targets and all(_in_targets(path, blocked_targets) for path in cleaned):
        raise PrerequisiteTaskError(
            "Mọi target_paths đề xuất đều đã nằm trong phạm vi task hiện tại; không cần tạo task tiên quyết"
        )
    return cleaned


def _next_task_id(tasks_data: Mapping[str, Any], state: OrchestrationState) -> str:
    highest = 0
    ids = [str(item.get("id", "")) for item in tasks_data.get("tasks") or [] if isinstance(item, Mapping)]
    ids.extend(state.tasks.keys())
    for tid in ids:
        match = TASK_ID_RE.fullmatch(tid)
        if match:
            highest = max(highest, int(match.group(1)))
    return f"T{highest + 1}"


def _infer_module_ids(
    target_paths: Sequence[str],
    sa_data: Mapping[str, Any],
    fallback_modules: Sequence[str],
) -> list[str]:
    files = sa_data.get("files") or []
    modules = sa_data.get("modules") or []
    matched: list[str] = []
    seen: set[str] = set()

    def _add(mid: str) -> None:
        if mid and mid not in seen:
            seen.add(mid)
            matched.append(mid)

    for path in target_paths:
        for file_spec in files:
            if not isinstance(file_spec, Mapping):
                continue
            fpath = str(file_spec.get("path") or "").rstrip("/")
            if fpath and (path == fpath or path.startswith(fpath + "/") or fpath.startswith(path + "/")):
                _add(str(file_spec.get("module_id") or ""))
        for mod in modules:
            if not isinstance(mod, Mapping):
                continue
            mpath = str(mod.get("path") or "").rstrip("/")
            if mpath and (path == mpath or path.startswith(mpath + "/")):
                _add(str(mod.get("id") or ""))

    if matched:
        return matched
    if fallback_modules:
        return list(dict.fromkeys(str(m) for m in fallback_modules if m))
    if modules and isinstance(modules[0], Mapping) and modules[0].get("id"):
        return [str(modules[0]["id"])]
    return []


def insert_prerequisite_task(
    workspace: Path,
    pre: Artifacts,
    store: OrchestrationArtifacts,
    state: OrchestrationState,
    tasks_data: dict[str, Any],
    blocked_task_id: str,
    proposal: Mapping[str, Any],
    *,
    source_run_id: str | None = None,
    max_per_task: int = MAX_PREREQUISITES_PER_TASK,
) -> dict[str, Any]:
    """Chèn task tiên quyết mới ngay trước `blocked_task_id` vào `tasks.json`, `tasks.md`, `approvals.json`, `state.json`."""
    tasks_list = tasks_data.get("tasks")
    if not isinstance(tasks_list, list):
        raise PrerequisiteTaskError("tasks.json thiếu danh sách tasks")
    blocked_index = next((idx for idx, item in enumerate(tasks_list) if str(item.get("id")) == blocked_task_id), None)
    if blocked_index is None or blocked_task_id not in state.tasks:
        raise PrerequisiteTaskError(f"Không tìm thấy task {blocked_task_id}")
    blocked_task = tasks_list[blocked_index]

    if blocked_task.get("prerequisite_for") or state.tasks[blocked_task_id].prerequisite_for:
        raise PrerequisiteTaskError(
            f"Không tạo task tiên quyết lồng nhau cho task tiên quyết {blocked_task_id}"
        )
    existing_count = sum(1 for item in tasks_list if item.get("prerequisite_for") == blocked_task_id)
    if existing_count >= max_per_task:
        raise PrerequisiteTaskError(
            f"Đã đạt giới hạn tối đa {max_per_task} task tiên quyết cho {blocked_task_id}"
        )

    target_paths = _normalize_target_paths(proposal["target_paths"], blocked_task.get("target_paths") or [])
    new_id = _next_task_id(tasks_data, state)
    ba_spec = pre.read_ba_spec() or {}
    sa_data = pre.read_json("solution_architecture.json") or {}
    module_ids = _infer_module_ids(target_paths, sa_data, blocked_task.get("module_ids") or [])

    base_deps = list(blocked_task.get("depends_on") or [])
    new_task: dict[str, Any] = {
        "id": new_id,
        "title": str(proposal["title"]).strip(),
        "kind": "hardening",
        "goal": str(proposal["goal"]).strip(),
        "depends_on": base_deps,
        "acceptance_criteria_ids": [],
        "fr_ids": [],
        "feature_ids": [],
        "nfr_ids": [],
        "module_ids": module_ids,
        "api_contract_ids": [],
        "data_model_ids": [],
        "constraint_ids": [],
        "target_paths": target_paths,
        "verification_scope": str(proposal["verification_scope"]).strip(),
        "integration_notes": (
            f"Task tiên quyết do Reviewer đề xuất để gỡ chặn {blocked_task_id}: "
            f"{str(proposal['reason']).strip()}"
        ),
        "open_assumptions": [],
        "prerequisite_for": blocked_task_id,
        **({"retry_verification": proposal["retry_verification"]} if proposal.get("retry_verification") else {}),
        "created_by": "reviewer",
        "source_run_id": source_run_id,
    }
    new_task["context_slice"] = build_context_slice(new_task, ba_spec, sa_data)

    # Cập nhật tasks.json: chèn new_task và new_id ngay trước blocked_task_id; thêm new_id vào depends_on của blocked_task.
    tasks_list.insert(blocked_index, new_task)
    order = list(tasks_data.get("execution_order") or [str(t["id"]) for t in tasks_list])
    if blocked_task_id in order:
        order.insert(order.index(blocked_task_id), new_id)
    else:
        order.append(new_id)
    tasks_data["execution_order"] = order
    blocked_deps = list(blocked_task.get("depends_on") or [])
    if new_id not in blocked_deps:
        blocked_deps.append(new_id)
    blocked_task["depends_on"] = blocked_deps

    pre.write_json("tasks.json", tasks_data)
    if tasks_data.get("summary") is not None:
        try:
            pre.write_text("tasks.md", render_tasks(tasks_data))
        except KeyError:
            pass

    new_sha = sha256_file(pre.path("tasks.json"))
    approvals = pre.read_json("approvals.json")
    if isinstance(approvals, dict) and isinstance(approvals.get("project_manager"), dict):
        approvals["project_manager"]["sha256"] = new_sha
        pre.write_json("approvals.json", approvals)

    # Cập nhật orchestration state đồng bộ với tasks.json mới (không làm mất lịch sử attempts của blocked_task).
    state.tasks_sha256 = new_sha
    eff = state.provenance.get("effective_config")
    if isinstance(eff, dict) and "tasks_sha256" in eff:
        eff["tasks_sha256"] = new_sha
    if blocked_task_id in state.execution_order:
        state.execution_order.insert(state.execution_order.index(blocked_task_id), new_id)
    else:
        state.execution_order.append(new_id)
    state.tasks[new_id] = TaskRecord(
        task_id=new_id,
        title=new_task["title"],
        kind=new_task["kind"],
        depends_on=list(new_task["depends_on"]),
        prerequisite_for=blocked_task_id,
    )
    blocked_rec = state.tasks[blocked_task_id]
    if new_id not in blocked_rec.depends_on:
        blocked_rec.depends_on.append(new_id)
    blocked_rec.status = "pending"
    blocked_rec.error = f"waiting_for_prerequisite:{new_id}"

    # Xóa prompt cache cũ của blocked_task để lần chạy sau nhận handoff của new_id và repo_snapshot mới.
    cached_prompt = store.path(f"prompts/{blocked_task_id}.md")
    if cached_prompt.is_file():
        cached_prompt.unlink()

    store.save_state(state)
    return new_task
