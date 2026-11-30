"""Snapshot workspace (repo_{i-1}), ghép prompt cho tầng Micro và trích handoff giữa các task."""

import hashlib
import json
import os
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any

from raac.harness.layer3_execution.tools.paths import SECRET_FILES, excluded_directory

from .controller import LevelDecision
from .store import HandoffNote, utc_now_iso


def _is_secret_file(name: str) -> bool:
    lower = name.lower()
    return (
        lower in SECRET_FILES
        or lower == ".env"
        or lower.startswith(".env.")
        or lower.endswith((".pem", ".key"))
    )


def _in_targets(path: str, targets: Sequence[str]) -> bool:
    """path nằm trong một target_paths (file đúng tên hoặc dưới thư mục; "" hoặc "." = toàn workspace)."""
    for raw in targets:
        prefix = str(raw).replace("\\", "/").strip().rstrip("/")
        if prefix in ("", ".") or path == prefix or path.startswith(prefix + "/"):
            return True
    return False


def snapshot_repo(
    workspace: Path,
    target_paths: Sequence[str],
    *,
    max_tree_entries: int = 200,
    max_target_files: int = 30,
) -> dict[str, Any]:
    """Chụp danh sách file hiện có trong workspace (loại .raac/, secret và thư mục build/cache)."""
    root = Path(workspace).resolve()
    all_files: list[str] = []
    if root.is_dir():
        for dirpath, dirnames, filenames in os.walk(root):
            dirnames[:] = sorted(d for d in dirnames if d != ".raac" and not excluded_directory(d))
            rel_dir = Path(dirpath).relative_to(root)
            for name in sorted(filenames):
                if _is_secret_file(name):
                    continue
                rel = (rel_dir / name).as_posix() if rel_dir != Path(".") else name
                all_files.append(rel)

    all_files.sort()
    file_count = len(all_files)
    truncated = file_count > max_tree_entries
    tree = all_files[:max_tree_entries]

    existing_target_files: list[str] = []
    seen_targets: set[str] = set()
    missing_target_paths: list[str] = []

    for raw_target in target_paths:
        matches = [path for path in all_files if _in_targets(path, [raw_target])]
        if matches:
            for path in matches:
                if path not in seen_targets and len(existing_target_files) < max_target_files:
                    seen_targets.add(path)
                    existing_target_files.append(path)
        else:
            missing_target_paths.append(raw_target)

    return {
        "file_count": file_count,
        "truncated": truncated,
        "tree": tree,
        "existing_target_files": existing_target_files,
        "missing_target_paths": missing_target_paths,
    }


def workspace_digests(workspace: Path, *, max_file_bytes: int = 4 * 1024 * 1024) -> dict[str, str]:
    """Tính SHA-256 cho các file thông thường trong workspace (loại .raac/, secret và thư mục build/cache)."""
    root = Path(workspace).resolve()
    digests: dict[str, str] = {}
    if not root.is_dir():
        return digests
    for dirpath, dirnames, filenames in os.walk(root):
        dirnames[:] = sorted(d for d in dirnames if d != ".raac" and not excluded_directory(d))
        rel_dir = Path(dirpath).relative_to(root)
        for name in sorted(filenames):
            if _is_secret_file(name):
                continue
            full = Path(dirpath) / name
            if full.is_symlink() or not full.is_file():
                continue
            try:
                if full.stat().st_size > max_file_bytes:
                    continue
                digest = hashlib.sha256(full.read_bytes()).hexdigest()
            except OSError:
                continue
            rel = (rel_dir / name).as_posix() if rel_dir != Path(".") else name
            digests[rel] = digest
    return digests


def _dump_json(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, indent=2)


def macro_acceptance_criteria(task: dict[str, Any]) -> list[dict[str, str]]:
    """AC automated mà Macro giao cho task (đúng id FR-n.ACm), dùng làm ac_catalog cố định của tầng Micro."""
    criteria = []
    for fr in (task.get("context_slice") or {}).get("functional_requirements") or []:
        for ac in fr.get("acceptance_criteria") or []:
            criteria.append({"id": ac["id"], "description": f"{fr.get('description', '')} Cho {ac.get('given', '')}, "
                                                             f"khi {ac.get('when', '')}, thì {ac.get('then', '')}"})
    return criteria


def build_micro_prompt(
    task: dict[str, Any],
    tasks_data: dict[str, Any],
    *,
    repo_snapshot: dict[str, Any],
    dependency_handoffs: Sequence[HandoffNote],
    decision: LevelDecision,
    profile_entry: dict[str, Any] | None = None,
) -> str:
    """Dựng prompt cô đọng cho L1/L2/L3 từ Global Contract bất biến + context_slice + repo_snapshot + handoffs."""
    ctx = task.get("context_slice") or {}
    immutable_contract = {
        "global_tech_stack": tasks_data.get("global_tech_stack") or {},
        "global_runtime_contract": tasks_data.get("global_runtime_contract") or {},
        "global_constraints": ctx.get("global_constraints") or [],
        "api_contracts": ctx.get("api_contracts") or [],
        "data_models": ctx.get("data_models") or [],
        "modules": ctx.get("modules") or [],
        "files": ctx.get("files") or [],
        "security_architecture": ctx.get("security_architecture"),
    }
    scoped_requirements = {
        "features": ctx.get("features") or [],
        "functional_requirements": ctx.get("functional_requirements") or [],
        "manual_checks": ctx.get("manual_checks") or [],
        "non_functional_requirements": ctx.get("non_functional_requirements") or [],
        "external_integrations": ctx.get("external_integrations") or [],
        "relevant_assumptions": ctx.get("relevant_assumptions") or [],
        "relevant_open_questions": ctx.get("relevant_open_questions") or [],
    }
    handoffs_payload = [note.model_dump(mode="json") for note in dependency_handoffs]

    sections = [
        f"# Task {task['id']}: {task.get('title', '')}",
        f"- Kind: `{task.get('kind', '')}`",
        f"- Goal: {task.get('goal', '')}",
        f"- Depends on: {', '.join(task.get('depends_on') or []) or '(none)'}",
        f"- Target paths: {', '.join(task.get('target_paths') or []) or '(none)'}",
        f"- Verification scope: {task.get('verification_scope', '')}",
        f"- Integration notes: {task.get('integration_notes', '') or '(none)'}",
        "",
        "## Immutable Global Contract (READ-ONLY)",
        (
            "Do NOT silently change `CON-n` (global_constraints), `API-n` (api_contracts), "
            "`DM-n` (data_models), `global_tech_stack`, or `global_runtime_contract`. "
            "If an irreconcilable conflict is discovered in the codebase, stop and report the conflict explicitly. "
            "`files[].purpose` and `modules[].responsibility` describe the final project; implement only what this "
            "task's scoped requirements need."
        ),
        "```json",
        _dump_json(immutable_contract),
        "```",
        "",
        "## Scoped Requirements & Acceptance Criteria",
        ("Only functional_requirements with their acceptance criteria (plus Goal and Verification scope) are "
         "deliverables; manual_checks are verified by a person, not by tests; other entries are context."),
        "```json",
        _dump_json(scoped_requirements),
        "```",
        "",
        "## Current Workspace Snapshot (repo_snapshot)",
        "```json",
        _dump_json(repo_snapshot),
        "```",
        "",
        "## Completed Dependency Handoffs",
        "```json",
        _dump_json(handoffs_payload),
        "```",
        "",
        "## Requirement Profile & Adaptivity Decision",
        f"- Profile (C,T,S,A): {decision.profile}",
        f"- Decision: {decision.level}" + (f" (topology={decision.topology})" if decision.topology else ""),
        f"- Rationale: {decision.rationale}",
    ]
    if profile_entry and profile_entry.get("summary"):
        sections.append(f"- Analyzer summary: {profile_entry['summary']}")
    return "\n".join(sections)


def extract_handoff(
    task: dict[str, Any],
    mas_record: dict[str, Any],
    decision: LevelDecision,
    gate_result: dict[str, Any],
    *,
    before_digests: Mapping[str, str] | None = None,
    after_digests: Mapping[str, str] | None = None,
) -> HandoffNote:
    """Trích danh sách file đã sửa/xóa và tóm tắt từ diff MAS, snapshot workspace và Task Gate."""
    diff_text = str(mas_record.get("diff") or "")
    changed_set: set[str] = set()
    deleted_set: set[str] = set()
    pending_old: str | None = None
    added = 0
    removed = 0
    for line in diff_text.splitlines():
        if line.startswith("--- a/"):
            pending_old = line[6:].strip() or None
        elif line.startswith("--- /dev/null"):
            pending_old = None
        elif line.startswith("+++ /dev/null"):
            if pending_old:
                deleted_set.add(pending_old)
            pending_old = None
        elif line.startswith("+++ b/"):
            rel = line[6:].strip()
            if rel and rel != "/dev/null":
                changed_set.add(rel)
            pending_old = None
        elif line.startswith("+") and not line.startswith("+++"):
            added += 1
        elif line.startswith("-") and not line.startswith("---"):
            removed += 1

    if before_digests is not None and after_digests is not None:
        changed_set.update(p for p, h in after_digests.items() if before_digests.get(p) != h)
        deleted_set.update(p for p in before_digests if p not in after_digests)

    changed = sorted(changed_set - deleted_set)
    deleted = sorted(deleted_set)
    del_suffix = f", {len(deleted)} deleted" if deleted else ""
    if diff_text:
        diff_stat = f"{len(changed)} file(s) changed, +{added}/-{removed} lines{del_suffix}"
    elif changed or deleted:
        diff_stat = f"{len(changed)} file(s) changed{del_suffix}"
    else:
        diff_stat = "0 file(s) changed"

    review = mas_record.get("review") or mas_record.get("review_report")
    review_summary = review.get("summary") if isinstance(review, dict) else None
    raw_note = (
        mas_record.get("coder_summary")
        or review_summary
        or mas_record.get("stop_reason")
        or ""
    )
    note_text = str(raw_note).strip()
    if len(note_text) > 300:
        note_text = note_text[:297] + "..."

    return HandoffNote(
        task_id=str(task["id"]),
        title=str(task.get("title", task["id"])),
        level=decision.level,
        mas_run_id=mas_record.get("run_id"),
        changed_files=changed,
        deleted_files=deleted,
        out_of_scope_files=[p for p in [*changed, *deleted] if not _in_targets(p, task.get("target_paths") or [])]
        if task.get("target_paths") else [],
        diff_stat=diff_stat,
        verdict=mas_record.get("verdict"),
        gate_summary=str(gate_result.get("summary") or ""),
        notes=note_text,
        created_at=utc_now_iso(),
    )
