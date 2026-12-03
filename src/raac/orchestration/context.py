"""Snapshot workspace (repo_{i-1}), ghép prompt cho tầng Micro và trích handoff giữa các task."""

import hashlib
import json
import os
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any

from raac.harness.layer3_execution.tools.paths import excluded_directory, is_secret_file

from .controller import LevelDecision
from .store import HandoffNote, utc_now_iso


def _is_secret_file(name: str) -> bool:
    return is_secret_file(name)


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


VERSION_FLAGS = {"java": "java -version", "maven": "mvn -v", "gradle": "gradle -v", "node": "node --version",
                 "npm": "npm --version", "python": "python --version"}


def configure_env(resolved: dict[str, Any]) -> dict[str, str]:
    """`env` cho configure_environment: JAVA_HOME/MAVEN_HOME... + PATH đầy đủ (thư mục công cụ ở đầu, PATH hiện có
    phía sau), vì harness ghi đè cả PATH bằng giá trị trong env. Không chứa giá trị bí mật (.env không đưa vào)."""
    if not resolved.get("env") and not resolved.get("path_prepend"):
        return {}
    current = os.environ.get("PATH", "")
    parts = [*resolved.get("path_prepend", []), *[part for part in current.split(os.pathsep) if part]]
    seen, path = set(), []
    for part in parts:
        if part.lower() not in seen:
            seen.add(part.lower())
            path.append(part)
    return {**(resolved.get("env") or {}), "PATH": os.pathsep.join(path)}


def check_command(resolved: dict[str, Any]) -> list[str] | None:
    checks = [VERSION_FLAGS[tool] for tool in resolved.get("selected") or {} if tool in VERSION_FLAGS]
    if not checks:
        return None
    joined = " && ".join(checks)
    return ["cmd", "/c", joined] if os.name == "nt" else ["sh", "-c", joined]


def machine_environment_section(resolved: dict[str, Any]) -> list[str]:
    """Môi trường dò trên máy (raac.toolchains.resolve): công cụ đã nạp vào môi trường chạy lệnh; kèm `env` và
    `check_command` cho role Environment nếu có."""
    lines = ["", "## Môi trường trên máy này (đã dò sẵn bằng code)", "",
             "Dùng đúng các bản đã cài dưới đây; không tự tìm hay tải bản khác khi đã có bản dùng được. Chỉ kiểm "
             "phiên bản (một lần run_commands), KHÔNG chạy bộ test hay build đầy đủ: việc đó của Tester và Task Gate. "
             "Đặt biến môi trường chỉ qua tham số `env`, không dùng `cmd /c set ...` hay `set \"PATH=...\"`."]
    for tool, item in (resolved.get("selected") or {}).items():
        state = {True: "khớp", False: "LỆCH", None: "chưa so được"}[item.get("matches")]
        required = f", hợp đồng yêu cầu {item['required']} ({state})" if item.get("required") else ""
        lines.append(f"- {tool} {item.get('version') or '?'}{required}: `{item.get('home') or item.get('bin')}`")
    for item in resolved.get("missing") or []:
        lines.append(f"- Chưa cài {item['tool']} (cần {item['required'] or 'bản bất kỳ'}): hỏi trước khi tải về.")
    for item in resolved.get("mismatched") or []:
        lines.append(f"- {item['tool']} trên máy là {', '.join(v or '?' for v in item['available'])}, hợp đồng ghi "
                     f"{item['required']}: dùng bản có sẵn nếu vẫn chạy được, nếu không thì báo lại.")
    command = (resolved.get("commands") or {}).get("test_command")
    if command:
        lines += ["", f"Lệnh test theo hợp đồng: `{command}`. Dùng đúng lệnh này làm `test_command` (dạng tương đương "
                      "trên hệ điều hành hiện tại), không thay bằng lệnh chỉ chạy một phần dự án."]
    env = configure_env(resolved)
    if env:
        lines += ["", "Gọi `configure_environment` một lần với `env` dưới đây, chép nguyên (PATH đã gồm thư mục công cụ "
                      "ở đầu và PATH hiện có của máy; harness thay cả PATH bằng giá trị này):", "", "```json",
                  json.dumps(env, ensure_ascii=False, indent=2), "```"]
        check = check_command(resolved)
        if check:
            lines += ["", "`check_command` gợi ý (chỉ kiểm phiên bản):", "", "```json",
                      json.dumps(check, ensure_ascii=False), "```"]
    return lines


def required_env_section(env_check: dict[str, Any] | None) -> list[str]:
    """Chỉ tên biến và trạng thái có/thiếu; giá trị không bao giờ vào prompt."""
    if not env_check or not env_check.get("required"):
        return []
    provided = env_check.get("provided") or {}
    return ["", "## Biến môi trường bắt buộc", "",
            "Các biến dưới đây đã được người dùng cung cấp trong môi trường chạy (giá trị không ghi ở đây, không in ra "
            "log, không ghi vào code hay file commit):",
            *[f"- `{name}`: " + ("đã có" if name in provided else "CHƯA CÓ") for name in env_check["required"]]]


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
    toolchain: dict[str, Any] | None = None,
    env_check: dict[str, Any] | None = None,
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
        *(machine_environment_section(toolchain) if toolchain else []),
        *required_env_section(env_check),
        "",
        "## Requirement Profile & Adaptivity Decision",
        f"- Profile (C,T,S,A): {decision.profile}",
        f"- Decision: {decision.level}" + (f" (topology={decision.topology})" if decision.topology else ""),
        f"- Rationale: {decision.rationale}",
    ]
    if profile_entry and profile_entry.get("summary"):
        sections.append(f"- Analyzer summary: {profile_entry['summary']}")
    return "\n".join(sections)


def _build_toolchain_info(
    toolchain: dict[str, Any] | None,
    env_check: dict[str, Any] | None,
) -> dict[str, Any]:
    """Build compact non-secret toolchain and required-env status dict."""
    info: dict[str, Any] = {}
    if toolchain:
        selected = {
            tool: {"version": item.get("version"), "bin": item.get("home") or item.get("bin")}
            for tool, item in (toolchain.get("selected") or {}).items()
        }
        if selected:
            info["selected"] = selected
        if toolchain.get("missing"):
            info["missing"] = toolchain["missing"]
        test_command = (toolchain.get("commands") or {}).get("test_command")
        if test_command:
            info["test_command"] = test_command
    if env_check and env_check.get("required"):
        provided = env_check.get("provided") or {}
        info["required_env_vars"] = {
            name: ("present" if name in provided else "missing")
            for name in env_check["required"]
        }
    return info


def build_micro_task_artifact(
    task: dict[str, Any],
    tasks_data: dict[str, Any],
    *,
    repo_snapshot: dict[str, Any],
    dependency_handoffs: Sequence[HandoffNote],
    toolchain: dict[str, Any] | None = None,
    env_check: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Build a structured single-source task artifact for Micro MAS execution."""
    ctx = task.get("context_slice") or {}
    frs = ctx.get("functional_requirements") or []
    acceptance_criteria = [
        {"id": ac["id"], "fr_id": fr["id"], "given": ac["given"], "when": ac["when"], "then": ac["then"]}
        for fr in frs
        for ac in fr.get("acceptance_criteria") or []
    ]
    functional_requirements = [
        {"id": fr["id"], "description": fr["description"], "priority": fr.get("priority", "medium")}
        for fr in frs
    ]
    non_functional_requirements = [
        {
            "id": item["id"],
            "category": item["category"],
            "requirement": item["requirement"],
            "metric": item.get("metric", ""),
        }
        for item in ctx.get("non_functional_requirements") or []
    ]
    external_integrations = [
        {
            "id": item["id"],
            "name": item["name"],
            "purpose": item["purpose"],
            "failure_behavior": item.get("failure_behavior", ""),
        }
        for item in ctx.get("external_integrations") or []
    ]
    global_contract: dict[str, Any] = {
        "tech_stack": tasks_data.get("global_tech_stack") or {},
        "runtime_contract": tasks_data.get("global_runtime_contract") or {},
        "constraints": [
            {"id": c["id"], "category": c["category"], "rule": c["rule"]}
            for c in ctx.get("global_constraints") or []
        ],
        "api_contracts": ctx.get("api_contracts") or [],
        "data_models": ctx.get("data_models") or [],
        "modules": ctx.get("modules") or [],
        "files": ctx.get("files") or [],
        **({"security_architecture": ctx["security_architecture"]} if ctx.get("security_architecture") else {}),
    }
    artifact: dict[str, Any] = {
        "id": task["id"],
        "title": task.get("title", ""),
        "kind": task.get("kind", ""),
        "goal": task.get("goal", ""),
        "depends_on": list(task.get("depends_on") or []),
        "target_paths": list(task.get("target_paths") or []),
        "verification_scope": task.get("verification_scope", ""),
        "acceptance_criteria": acceptance_criteria,
        "functional_requirements": functional_requirements,
        "global_contract": global_contract,
    }
    optional = {
        "integration_notes": task.get("integration_notes"),
        "non_functional_requirements": non_functional_requirements,
        "external_integrations": external_integrations,
        "assumptions": ctx.get("relevant_assumptions"),
        "open_questions": ctx.get("relevant_open_questions"),
        "dependency_handoffs": [note.model_dump(mode="json") for note in dependency_handoffs],
        "toolchain": _build_toolchain_info(toolchain, env_check),
        "existing_target_files": repo_snapshot.get("existing_target_files"),
        "missing_target_paths": repo_snapshot.get("missing_target_paths"),
    }
    for key, value in optional.items():
        if value:
            artifact[key] = value
    return artifact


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
