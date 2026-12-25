"""Snapshot workspace (repo_{i-1}), ghép prompt cho tầng Micro và trích handoff giữa các task."""

import hashlib
import json
import os
import re
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any

from raac.harness.layer2_core.context_files import segment, write_context_file
from raac.harness.layer3_execution.tools.paths import CONTEXT_DIR, excluded_directory, is_secret_file

from .controller import LevelDecision
from .gate import describe_task_test_command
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


# File migration đánh số trong thư mục migration(s): Flyway `V12__payout.sql`, `V2_1__x.sql` hoặc dạng số `0003_x.sql`.
_MIGRATION_FILE = re.compile(
    r"^(?P<dir>(?:.+/)?migrations?)/(?P<name>(?P<prefix>[Vv]?)(?P<num>\d+)(?:_\d+)*(?:__|_|-)[^/]*\.sql)$"
)


def schema_migrations(paths: Sequence[str]) -> list[dict[str, Any]]:
    """Migration đang có theo từng thư mục và số trống kế tiếp (số thứ tự trong hợp đồng chỉ là dự kiến)."""
    groups: dict[str, list[tuple[int, str, str, int]]] = {}
    for path in paths:
        match = _MIGRATION_FILE.match(path)
        if match:
            groups.setdefault(match["dir"], []).append(
                (int(match["num"]), match["name"], match["prefix"], len(match["num"]))
            )
    result = []
    for directory in sorted(groups):
        items = sorted(groups[directory])
        top, _, prefix, width = items[-1]
        next_number = str(top + 1).zfill(width if not prefix else 0)
        result.append({
            "directory": directory,
            "existing": [name for _, name, _, _ in items],
            "next_free_version": f"{prefix}{next_number}",
        })
    return result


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

    snapshot = {
        "file_count": file_count,
        "truncated": truncated,
        "tree": tree,
        "existing_target_files": existing_target_files,
        "missing_target_paths": missing_target_paths,
    }
    migrations = schema_migrations(all_files)
    if migrations:
        snapshot["schema_migrations"] = migrations
    return snapshot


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


def _sort_nested(value: Any) -> Any:
    if isinstance(value, dict):
        return {k: _sort_nested(v) for k, v in sorted(value.items())}
    if isinstance(value, list):
        return [_sort_nested(item) for item in value]
    return value


def _dump_json(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, indent=2, sort_keys=True)


def _dump_ordered_top_json(value: Mapping[str, Any]) -> str:
    """Giữ đúng thứ tự khóa cấp 1 (global trước, task-scoped sau để tối đa tiền tố chung KV-cache),
    nhưng sắp xếp khóa đệ quy bên trong từng phần tử để đảm bảo tính tất định."""
    ordered = {k: _sort_nested(v) for k, v in value.items()}
    return json.dumps(ordered, ensure_ascii=False, indent=2)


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


def machine_environment_section(
    resolved: dict[str, Any],
    *,
    workspace: Path | None = None,
    repo_snapshot: dict[str, Any] | None = None,
    target_paths: Sequence[str] | None = None,
) -> list[str]:
    """Môi trường dò trên máy (raac.toolchains.resolve): công cụ đã nạp vào môi trường chạy lệnh; kèm `env` và
    `check_command` cho role Environment nếu có."""
    lines = ["", "## Môi trường trên máy này (đã dò sẵn bằng code)", "",
             "Các công cụ dưới đây đã được nạp sẵn vào `PATH` và biến môi trường (`JAVA_HOME`, `MAVEN_HOME`...) "
             "của phiên chạy; dùng trực tiếp, không tự tìm hay tải bản khác khi đã có bản dùng được. "
             "Đặt biến môi trường bổ sung chỉ qua tham số `env`, không dùng `cmd /c set ...` hay `set \"PATH=...\"`."]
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
        effective_cmd, skipped_dirs = describe_task_test_command(
            command,
            workspace=workspace,
            existing_paths=(repo_snapshot or {}).get("tree"),
            target_paths=target_paths,
        )
        if skipped_dirs:
            skipped_label = ", ".join(f"`{d}`" for d in skipped_dirs)
            lines += [
                "",
                f"Lệnh test hiệu lực cho task này: `{effective_cmd}` "
                f"(hợp đồng toàn dự án là `{command}`, nhưng gói {skipped_label} chưa tồn tại và nằm ngoài "
                "`target_paths` của task này nên Task Gate và harness tự động bỏ qua bước của gói đó). "
                "Dùng đúng lệnh hiệu lực này cho task hiện tại; không gắn nhãn `REQUIRED`, không chặn review chỉ vì "
                "gói chưa tạo kia chưa tồn tại và không tạo gói giả ngoài phạm vi task.",
            ]
        else:
            lines += ["", f"Lệnh test theo hợp đồng: `{command}`. Dùng đúng lệnh này làm `test_command` (dạng tương đương "
                          "trên hệ điều hành hiện tại), không thay bằng lệnh chỉ chạy một phần dự án."]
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


def _verification_scopes(task: dict[str, Any]) -> tuple[str, str]:
    local = task.get("verification_scope") or ""
    retry = task.get("retry_verification") or ""
    if task.get("prerequisite_for"):
        # Older Reviewer proposals embedded the downstream check at the end of the same field.
        match = re.search(r"(?:^|(?<=[.!?])\s+)(?:on retry of the [\w -]+ task|on the [\w -]+ task retry)\s*,", local, re.I)
        if match:
            legacy_retry = local[match.start():].strip()
            local = local[:match.start()].strip()
            retry = " ".join(dict.fromkeys(filter(None, [legacy_retry, retry])))
    return local, retry


def _retry_checks(task: dict[str, Any], tasks_data: dict[str, Any]) -> dict[str, str]:
    return {
        item["id"]: check for item in tasks_data.get("tasks", [])
        if item.get("prerequisite_for") == task["id"] and (check := _verification_scopes(item)[1])
    }


def _setup_checks(task: dict[str, Any]) -> list[str]:
    by_path: dict[str, list[str]] = {}
    for name, path in (task.get("env_examples") or {}).items():
        by_path.setdefault(path, []).append(name)
    checks = []
    for path, names in by_path.items():
        if len(names) == 1:
            checks.append(
                f"Verify {path} documents {names[0]}, its purpose and a safe example or placeholder consistent with "
                "the implemented configuration. Keep real credentials out of the example."
            )
        else:
            checks.append(
                f"Verify {path} documents {', '.join(names)}, their purpose and safe examples or placeholders "
                "consistent with the implemented configuration. Keep real credentials out of the example."
            )
    for component, guide in (task.get("startup_guides") or {}).items():
        checks.append(
            f"Follow {guide} for {component} from a clean setup using the documented prerequisites, directory, "
            "installation, configuration and start command. Report the observed readiness check and stop the test "
            "process afterwards. Record any unavailable external dependency and the unverified step."
        )
    return checks


def macro_acceptance_criteria(task: dict[str, Any], tasks_data: dict[str, Any] | None = None) -> list[dict[str, str]]:
    """AC automated mà Macro giao cho task (đúng id FR-n.ACm), dùng làm ac_catalog cố định của tầng Micro."""
    criteria = []
    for fr in (task.get("context_slice") or {}).get("functional_requirements") or []:
        for ac in fr.get("acceptance_criteria") or []:
            criteria.append({"id": ac["id"], "description": f"{fr.get('description', '')} Cho {ac.get('given', '')}, "
                                                             f"khi {ac.get('when', '')}, thì {ac.get('then', '')}"})
    if task.get("prerequisite_for"):
        local, _ = _verification_scopes(task)
        criteria.append({"id": "AC-LOCAL", "description": local or task["goal"]})
    if criteria and tasks_data:
        for source, check in _retry_checks(task, tasks_data).items():
            criteria.append({"id": f"AC-RETRY-{source}", "description": check})
    for index, check in enumerate(_setup_checks(task), 1):
        criteria.append({"id": f"AC-SETUP-{index}", "description": check})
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
    workspace: Path | None = None,
) -> str:
    """Dựng prompt cô đọng cho L1–L4 từ Global Contract bất biến + context_slice + repo_snapshot + handoffs."""
    ctx = task.get("context_slice") or {}
    # Đặt trường toàn dự án (global_tech_stack, global_runtime_contract, global_constraints) lên đầu
    # để tối đa hóa tiền tố byte trùng nhau giữa các task liên tiếp (cross-task KV-cache).
    immutable_contract = {
        "global_tech_stack": tasks_data.get("global_tech_stack") or {},
        "global_runtime_contract": tasks_data.get("global_runtime_contract") or {},
        "global_constraints": ctx.get("global_constraints") or [],
        "security_architecture": ctx.get("security_architecture"),
        "external_integration_specs": ctx.get("external_integration_specs") or [],
        "modules": ctx.get("modules") or [],
        "data_models": ctx.get("data_models") or [],
        "api_contracts": ctx.get("api_contracts") or [],
        "files": ctx.get("files") or [],
    }
    scoped_requirements = {
        "features": ctx.get("features") or [],
        "functional_requirements": ctx.get("functional_requirements") or [],
        "user_flows": ctx.get("user_flows") or [],
        "manual_checks": ctx.get("manual_checks") or [],
        "non_functional_requirements": ctx.get("non_functional_requirements") or [],
        "external_integrations": ctx.get("external_integrations") or [],
        "constraints": ctx.get("constraints") or [],
        "relevant_assumptions": ctx.get("relevant_assumptions") or [],
        "relevant_open_questions": ctx.get("relevant_open_questions") or [],
    }
    handoffs_payload = [note.model_dump(mode="json") for note in dependency_handoffs]

    # Đặt khối hợp đồng bất biến lên đầu prompt (trước phần biến thiên theo task) để tái sử dụng KV-cache
    # giữa các role trong cùng task và tối đa hóa tiền tố chung giữa nhiều task liên tiếp.
    sections = [
        "## Immutable Global Contract (READ-ONLY)",
        (
            "Do NOT silently change `CON-n` (global_constraints), `API-n` (api_contracts), "
            "`DM-n` (data_models), `external_integration_specs` (chosen external provider/protocol), "
            "`global_tech_stack`, or `global_runtime_contract`. "
            "Sequence numbers and planned names (migration versions such as `V9__x.sql`, planned file names or "
            "paths) are planned values, not contract rules: when the repository already uses one, take the next "
            "free number (`repo_snapshot.schema_migrations[].next_free_version`), keep every other rule (never edit "
            "an existing migration), record it as an assumption and continue; this is not a contract conflict. "
            "Only a conflict in behavior, API shape, data shape, provider or stack that the repository cannot "
            "satisfy is irreconcilable: then finish every change that does not depend on it and report that "
            "conflict explicitly as the single remaining blocker. "
            "`files[].purpose`, `modules[].responsibility`, and multi-package `global_runtime_contract` commands "
            "(e.g. `backend && frontend`) describe the final project; implement only what this task's scoped "
            "requirements need. When `test_command` chains multiple packages and another package directory does not "
            "exist yet and is outside this task's `target_paths`, Task Gate and the test harness automatically skip "
            "that uncreated package — run only the active package's test step and do NOT mark the uncreated package "
            "as a REQUIRED check or blocker."
        ),
        "```json",
        _dump_ordered_top_json(immutable_contract),
        "```",
        "",
        f"# Task {task['id']}: {task.get('title', '')}",
        f"- Kind: `{task.get('kind', '')}`",
        f"- Goal: {task.get('goal', '')}",
        f"- Depends on: {', '.join(task.get('depends_on') or []) or '(none)'}",
        f"- Target paths (reference / primary focus; related wiring/config/shared files may also be edited when needed): {', '.join(task.get('target_paths') or []) or '(none)'}",
        f"- Verification scope: {_verification_scopes(task)[0]}",
        *[f"- Required retry check (after {source}): {check}" for source, check in _retry_checks(task, tasks_data).items()],
        *[f"- Required setup acceptance criterion: {check}" for check in _setup_checks(task)],
        f"- Integration notes: {task.get('integration_notes', '') or '(none)'}",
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
        *(machine_environment_section(
            toolchain,
            workspace=workspace,
            repo_snapshot=repo_snapshot,
            target_paths=task.get("target_paths"),
        ) if toolchain else []),
        *required_env_section(env_check),
        "",
        "## Requirement Profile & Adaptivity Decision",
        f"- Profile (C,T,S,A): {decision.profile or '(skipped — force_level)'}",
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
        # test_command is already in the contract's runtime_contract; the env gate fills the present vars.
    if env_check and env_check.get("required"):
        provided = env_check.get("provided") or {}
        missing = [name for name in env_check["required"] if name not in provided]
        if missing:
            info["missing_env_vars"] = missing
    return info


def write_repo_map_file(workspace: Path, task_id: str, target_paths: Sequence[str] = (),
                        max_chars: int = 6000) -> dict[str, Any] | None:
    """Write `.raac/context/<task>/repo_map.txt`: source signatures ranked toward the task's target paths.

    Built from the workspace as the task starts; the harness rebuilds the same file after each Coder/Tester turn
    (`context_files.refresh_repo_map`). Returns its reference, or None when the repository has no supported source
    file yet (a bootstrap task) or the outline parser is unavailable."""
    from raac.harness.layer3_execution.tools.code_outline import build_repo_map

    try:
        built = build_repo_map(workspace, target_paths, max_chars=max_chars)
    except (OSError, ValueError, RecursionError):  # optional context: never block the task
        return None
    if not built["files_shown"]:
        return None
    reference = write_context_file(workspace, f"{CONTEXT_DIR}/{segment(task_id)}/repo_map.txt", None,
                                   text=built["text"])
    reference.update(files_total=built["files_total"], files_shown=built["files_shown"])
    return reference


def write_contract_file(workspace: Path, task_id: str, contract: Mapping[str, Any],
                        target_paths: Sequence[str] = ()) -> dict[str, Any]:
    """Write the task's global contract to `.raac/context/<task>/global_contract.json`, one list entry per line.

    The contract is not sent inline: a role reads an entry when a step needs it. Per section the reference gives the
    1-based line range (read_file start_line/end_line), the entry count and an index from entry to its own line:
    the entry ID (`CON-1`, `API-2`, `DM-3 User`...) or, in `files`, the paths inside this task's target_paths. Same
    contract -> same bytes and reference, so the task message stays identical across rounds (prefix cache). The
    file is outside every snapshot and patch.
    """
    reference = write_context_file(workspace, f"{CONTEXT_DIR}/{segment(task_id)}/global_contract.json", dict(contract))
    for name, section in reference.get("sections", {}).items():
        entries = contract.get(name)
        if not isinstance(entries, list) or not entries:
            continue
        first = section["lines"][0] + 1
        index: dict[str, int] = {}
        for offset, item in enumerate(entries):
            if not isinstance(item, Mapping):
                continue
            if item.get("id"):
                key = " ".join(str(part) for part in (item.get("id"), item.get("name")) if part)
            elif name == "files" and isinstance(item.get("path"), str) and _in_targets(item["path"], target_paths):
                key = item["path"]
            else:
                continue
            index[key] = first + offset
        if index:
            section["index"] = index
    return reference


def _compact_handoff(note: HandoffNote) -> dict[str, Any]:
    """What a later task's roles use from a finished dependency: which files it produced and whether it passed.

    Run ids, levels, diff stats, gate command lines and the Coder's notes (written before testing) stay in the store."""
    data: dict[str, Any] = {"task_id": note.task_id, "title": note.title, "verdict": note.verdict,
                            "changed_files": note.changed_files}
    if note.deleted_files:
        data["deleted_files"] = note.deleted_files
    return data


def build_micro_task_artifact(
    task: dict[str, Any],
    tasks_data: dict[str, Any],
    *,
    repo_snapshot: dict[str, Any],
    dependency_handoffs: Sequence[HandoffNote],
    toolchain: dict[str, Any] | None = None,
    env_check: dict[str, Any] | None = None,
    context_dir: Path | None = None,
) -> dict[str, Any]:
    """Build a structured single-source task artifact for Micro MAS execution.

    With `context_dir` (the workspace), the contract is written to `.raac/context/<task>/` and the artifact carries
    only `global_contract_file` (path + section index); without it (previews, tests), the contract stays inline."""
    ctx = task.get("context_slice") or {}
    frs = ctx.get("functional_requirements") or []
    acceptance_criteria = [
        {"id": ac["id"], "fr_id": fr["id"], "given": ac["given"], "when": ac["when"], "then": ac["then"]}
        for fr in frs
        for ac in fr.get("acceptance_criteria") or []
    ]
    if task.get("prerequisite_for"):
        local, _ = _verification_scopes(task)
        acceptance_criteria.append({"id": "AC-LOCAL", "description": local or task.get("goal", "")})
    if acceptance_criteria and tasks_data:
        for source, check in _retry_checks(task, tasks_data).items():
            acceptance_criteria.append({"id": f"AC-RETRY-{source}", "description": check})
    for index, check in enumerate(_setup_checks(task), 1):
        acceptance_criteria.append({"id": f"AC-SETUP-{index}", "description": check})
    # An FR with acceptance criteria is restated by them (each carries fr_id); only uncovered FRs stay as prose.
    functional_requirements = [
        {"id": fr["id"], "description": fr["description"], "priority": fr.get("priority", "medium")}
        for fr in frs
        if not fr.get("acceptance_criteria")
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
        "global_contract": global_contract,
    }
    if context_dir is not None:
        # Handoff shaping: the whole contract lives in a file; the role reads the sections it needs.
        del artifact["global_contract"]
        artifact["global_contract_file"] = write_contract_file(context_dir, task["id"], global_contract,
                                                              task.get("target_paths") or [])
        repo_map = write_repo_map_file(context_dir, task["id"], task.get("target_paths") or [])
        if repo_map:
            artifact["repo_map_file"] = repo_map
    optional = {
        "functional_requirements": functional_requirements,
        "integration_notes": task.get("integration_notes"),
        "non_functional_requirements": non_functional_requirements,
        "external_integrations": external_integrations,
        "constraints": ctx.get("constraints"),
        "assumptions": ctx.get("relevant_assumptions"),
        # Open questions are the pre-executor's to settle; roles cannot answer them.
        "dependency_handoffs": [_compact_handoff(note) for note in dependency_handoffs],
        "toolchain": _build_toolchain_info(toolchain, env_check),
        "existing_target_files": repo_snapshot.get("existing_target_files"),
        "missing_target_paths": repo_snapshot.get("missing_target_paths"),
        "schema_migrations": repo_snapshot.get("schema_migrations"),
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
