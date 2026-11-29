"""Snapshot workspace (repo_{i-1}), ghép prompt cho tầng Micro và trích handoff giữa các task."""

import json
import os
from collections.abc import Sequence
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
        norm = str(raw_target).replace("\\", "/").strip()
        prefix = norm.rstrip("/")
        if prefix in ("", "."):
            matches = all_files
        else:
            matches = [path for path in all_files if path == prefix or path.startswith(prefix + "/")]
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


def _dump_json(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, indent=2)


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
        "business_rules": ctx.get("business_rules") or [],
        "edge_cases": ctx.get("edge_cases") or [],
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
            "If an irreconcilable conflict is discovered in the codebase, stop and report the conflict explicitly."
        ),
        "```json",
        _dump_json(immutable_contract),
        "```",
        "",
        "## Scoped Requirements & Acceptance Criteria",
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
) -> HandoffNote:
    """Trích danh sách file đã sửa và tóm tắt diff từ kết quả MAS + Task Gate."""
    diff_text = str(mas_record.get("diff") or "")
    changed: list[str] = []
    seen: set[str] = set()
    added = 0
    removed = 0
    for line in diff_text.splitlines():
        if line.startswith("+++ b/"):
            rel = line[6:].strip()
            if rel and rel != "/dev/null" and rel not in seen:
                seen.add(rel)
                changed.append(rel)
        elif line.startswith("+") and not line.startswith("+++"):
            added += 1
        elif line.startswith("-") and not line.startswith("---"):
            removed += 1

    changed.sort()
    diff_stat = f"{len(changed)} file(s) changed, +{added}/-{removed} lines" if diff_text else "0 file(s) changed"
    return HandoffNote(
        task_id=str(task["id"]),
        title=str(task.get("title", task["id"])),
        level=decision.level,
        mas_run_id=mas_record.get("run_id"),
        changed_files=changed,
        diff_stat=diff_stat,
        verdict=mas_record.get("verdict"),
        gate_summary=str(gate_result.get("summary") or ""),
        notes=str(mas_record.get("stop_reason") or ""),
        created_at=utc_now_iso(),
    )
