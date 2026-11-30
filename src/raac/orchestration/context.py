"""Snapshot workspace (repo_{i-1}), ghép prompt cho tầng Micro và trích handoff giữa các task."""

import hashlib
import json
import os
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any

from raac.collaboration.levels.l3_collaboration.chain_handoff import IMMUTABLE_CONTRACT_HEADING
from raac.harness.layer3_execution.tools.paths import excluded_directory, is_secret_file

from .controller import LevelDecision
from .store import HandoffNote, utc_now_iso


def _is_secret_file(name: str) -> bool:
    return is_secret_file(name)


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


def _value(value: Any) -> str:
    """Giá trị lồng nhau thành một dòng: list -> "a, b", dict -> "k: v", list dict -> "k=v; k=v"."""
    if isinstance(value, list):
        if value and all(isinstance(item, dict) for item in value):
            return "; ".join(", ".join(f"{k}={_value(v)}" for k, v in item.items() if v not in ("", None, [], {}))
                             for item in value)
        return ", ".join(_value(item) for item in value)
    if isinstance(value, dict):
        return ", ".join(f"{k}: {_value(v)}" for k, v in value.items() if v not in ("", None, [], {}))
    return " ".join(str(value).split())


TITLE_KEYS = ("signature", "name", "rule", "situation", "requirement", "description", "text", "topic")
SKIP_KEYS = {"id", "feature_ids", "fr_ids", "integration_ids", "entity_ids", "nfr_ids", "sources", "why_priority"}


def _item(item: Any) -> list[str]:
    """Một mục (API, CON, BR, EC, NFR...): dòng tiêu đề theo id + các trường còn lại, mỗi trường một dòng."""
    if not isinstance(item, dict):
        return [f"- {_value(item)}"]
    title_key = next((key for key in TITLE_KEYS if item.get(key)), None)
    head = " · ".join(_value(part) for part in (item.get("id"), item.get(title_key) if title_key else None) if part)
    lines = [f"- **{head or '(không tên)'}**"]
    for key, value in item.items():
        if key in SKIP_KEYS or key == title_key or value in ("", None, [], {}):
            continue
        lines.append(f"  - {key}: {_value(value)}")
    return lines


def _section(title: str, items: Any, *, level: str = "###") -> list[str]:
    if not items:
        return []
    lines = ["", f"{level} {title}", ""]
    for item in items:
        lines += _item(item)
    return lines


def _tech_stack(stack: dict[str, Any]) -> list[str]:
    """Chỉ tên + phiên bản; bỏ `reason` (lý do chọn không giúp viết code)."""
    lines = []
    for key, value in (stack or {}).items():
        if value in ("", None, [], {}):
            continue
        entries = value if isinstance(value, list) else [value]
        parts = []
        for entry in entries:
            if isinstance(entry, dict):
                version = entry.get("version_constraint") or entry.get("version")
                name = str(entry.get("name") or "")
                parts.append(f"{name} ({version})" if name and version else name or str(version or ""))
            else:
                parts.append(str(entry))
        lines.append(f"- {key}: {'; '.join(part for part in parts if part)}")
    return lines


def _data_model(model: dict[str, Any]) -> list[str]:
    """Một bảng/entity: tiêu đề + bảng cột (đủ tên, kiểu, ràng buộc) + quan hệ."""
    head = " · ".join(str(part) for part in (model.get("id"), model.get("name")) if part)
    owner = f" ({model['module_id']})" if model.get("module_id") else ""
    lines = ["", f"#### {head}{owner}"]
    if model.get("description"):
        lines.append(_value(model["description"]))
    fields = model.get("fields") or []
    if fields:
        lines += ["", "| cột | kiểu | ràng buộc |", "| --- | --- | --- |"]
        for field in fields:
            if isinstance(field, dict):
                cells = [_value(field.get(key) or "").replace("|", "\\|") for key in ("name", "field_type", "constraints")]
                lines.append(f"| {' | '.join(cells)} |")
            else:
                lines.append(f"| {_value(field)} | | |")
    for key, value in model.items():
        if key in {"id", "name", "module_id", "description", "fields", "entity_ids"} or value in ("", None, [], {}):
            continue
        lines.append(f"- {key}: {_value(value)}")
    return lines


SECURITY_WORDS = ("auth", "login", "logout", "session", "csrf", "token", "password", "permission", "role",
                  "đăng nhập", "đăng xuất", "mật khẩu", "phân quyền", "quyền")


def needs_security_architecture(task: dict[str, Any]) -> bool:
    """security_architecture chỉ gửi khi task có NFR bảo mật hoặc API dính tới xác thực/phân quyền."""
    ctx = task.get("context_slice") or {}
    if any(isinstance(item, dict) and str(item.get("category", "")).lower() == "security"
           for item in ctx.get("non_functional_requirements") or []):
        return True
    text = json.dumps(ctx.get("api_contracts") or [], ensure_ascii=False).lower()
    return any(word in text for word in SECURITY_WORDS)


def format_immutable_contract(task: dict[str, Any], tasks_data: dict[str, Any]) -> list[str]:
    """Hợp đồng toàn cục dạng markdown gọn. Mục này còn được chain_handoff cắt ra (theo tiêu đề
    IMMUTABLE_CONTRACT_HEADING) để gửi thẳng cho Planner/Coder/Tester/Reviewer."""
    ctx = task.get("context_slice") or {}
    lines = [IMMUTABLE_CONTRACT_HEADING, "",
             "Không tự ý đổi `CON-n`, `API-n`, `DM-n`, tech stack hay runtime. Nếu code hiện có không thể khớp thì "
             "dừng và báo xung đột rõ ràng."]
    stack = _tech_stack(tasks_data.get("global_tech_stack") or {})
    if stack:
        lines += ["", "### Tech stack", "", *stack]
    runtime = tasks_data.get("global_runtime_contract") or {}
    if runtime:
        lines += ["", "### Runtime và kiểm thử", ""]
        for key, value in runtime.items():
            if value in ("", None, [], {}):
                continue
            if isinstance(value, dict):
                lines.append(f"- {key}:")
                lines += [f"  - {name}: {_value(item)}" for name, item in value.items() if item not in ("", None)]
            else:
                lines.append(f"- {key}: {_value(value)}")
    lines += _section("Ràng buộc toàn cục (CON)", ctx.get("global_constraints"))
    lines += _section("Hợp đồng API", ctx.get("api_contracts"))
    models = [model for model in ctx.get("data_models") or [] if isinstance(model, dict)]
    if models:
        lines += ["", "### Data model (DM)"]
        for model in models:
            lines += _data_model(model)
    modules = ctx.get("modules") or []
    if modules:
        lines += ["", "### Module", ""]
        for module in modules:
            if not isinstance(module, dict):
                lines.append(f"- {_value(module)}")
                continue
            head = " · ".join(str(part) for part in (module.get("id"), module.get("name")) if part)
            path = f" `{module['path']}`" if module.get("path") else ""
            extra = f" (phụ thuộc: {', '.join(module['depends_on'])})" if module.get("depends_on") else ""
            lines.append(f"- **{head}**{path}: {_value(module.get('responsibility') or '')}{extra}")
    files = ctx.get("files") or []
    if files:
        lines += ["", "### File dự kiến", "",
                  "Tạo/sửa đúng các đường dẫn này khi task cần; thêm file khác nếu thật sự cần và giữ đúng quy ước."]
        for item in files:
            if isinstance(item, dict):
                lines.append(f"- `{item.get('path')}` ({item.get('kind', 'source')}, {item.get('module_id') or 'gốc'}): "
                             f"{_value(item.get('purpose') or '')}")
            else:
                lines.append(f"- `{item}`")
    security = ctx.get("security_architecture")
    if security and needs_security_architecture(task):
        lines += ["", "### Kiến trúc bảo mật", ""]
        if isinstance(security, dict):
            lines += [f"- {key}: {_value(value)}" for key, value in security.items() if value not in ("", None, [], {})]
        else:
            lines.append(_value(security))
    return lines


def _scoped_requirements(task: dict[str, Any]) -> list[str]:
    """FR kèm AC (given/when/then); task chỉ phụ trách các AC trong acceptance_criteria_ids."""
    ctx = task.get("context_slice") or {}
    lines: list[str] = []
    frs = [fr for fr in ctx.get("functional_requirements") or [] if isinstance(fr, dict)]
    wanted = set(task.get("acceptance_criteria_ids") or [])
    if frs:
        lines += ["", "### Yêu cầu chức năng và tiêu chí chấp nhận", ""]
        for fr in frs:
            lines.append(f"- **{fr.get('id', '')}**: {_value(fr.get('description') or '')}")
            criteria = [ac for ac in fr.get("acceptance_criteria") or [] if isinstance(ac, dict)]
            mine = [ac for ac in criteria if not wanted or ac.get("id") in wanted]
            for ac in mine:
                text = " ".join(f"{word} {_value(ac[key])}" for key, word in
                                (("given", "Given"), ("when", "When"), ("then", "Then")) if ac.get(key))
                lines.append(f"  - {ac.get('id', '')}: {text or _value(ac.get('description') or ac)}")
            others = [ac.get("id") for ac in criteria if ac not in mine]
            if others:
                lines.append(f"  - (AC thuộc task khác, không làm: {', '.join(str(x) for x in others)})")
    lines += _section("Chức năng liên quan", ctx.get("features"))
    lines += _section("Quy tắc nghiệp vụ", ctx.get("business_rules"))
    lines += _section("Trường hợp biên", ctx.get("edge_cases"))
    lines += _section("Yêu cầu phi chức năng", ctx.get("non_functional_requirements"))
    lines += _section("Tích hợp ngoài", ctx.get("external_integrations"))
    notes = [*(ctx.get("relevant_assumptions") or []), *(task.get("open_assumptions") or [])]
    if notes:
        lines += ["", "### Giả định", "", *[f"- {_value(note)}" for note in dict.fromkeys(map(str, notes))]]
    if ctx.get("relevant_open_questions"):
        lines += ["", "### Câu hỏi còn mở (không tự quyết thay)", "",
                  *[f"- {_value(question)}" for question in ctx["relevant_open_questions"]]]
    return ["", "## Yêu cầu của task", *lines] if lines else []


def _snapshot_section(repo_snapshot: dict[str, Any]) -> list[str]:
    snap = repo_snapshot or {}
    tree = snap.get("tree") or []
    lines = ["", "## Workspace hiện tại", "",
             f"- Số file: {snap.get('file_count', len(tree))}" + (" (danh sách bị cắt)" if snap.get("truncated") else "")]
    if snap.get("existing_target_files"):
        lines.append(f"- File đích đã có: {', '.join(f'`{p}`' for p in snap['existing_target_files'])}")
    if snap.get("missing_target_paths"):
        lines.append(f"- Đường dẫn đích chưa có: {', '.join(f'`{p}`' for p in snap['missing_target_paths'])}")
    if tree:
        lines += ["", "```text", *tree, "```"]
    return lines


def _handoffs_section(dependency_handoffs: Sequence[HandoffNote]) -> list[str]:
    if not dependency_handoffs:
        return []
    lines = ["", "## Bàn giao từ task phụ thuộc", ""]
    for note in dependency_handoffs:
        changed = ", ".join(f"`{p}`" for p in note.changed_files[:40]) or "(không có)"
        lines.append(f"- {note.task_id} ({note.title}, {note.level}, verdict {note.verdict or '?'}): {note.diff_stat}; "
                     f"file đã đổi: {changed}")
        if note.deleted_files:
            lines.append(f"  - file đã xoá: {', '.join(f'`{p}`' for p in note.deleted_files[:40])}")
        if note.gate_summary:
            lines.append(f"  - gate: {_value(note.gate_summary)}")
        if note.notes:
            lines.append(f"  - ghi chú: {_value(note.notes)}")
    return lines


VERSION_FLAGS = {"java": "java -version", "maven": "mvn -v", "gradle": "gradle -v", "node": "node --version",
                 "npm": "npm --version", "python": "python --version"}


def configure_env(resolved: dict[str, Any]) -> dict[str, str]:
    """JAVA_HOME/MAVEN_HOME... + PATH đầy đủ (thư mục công cụ ở đầu, PATH hiện có phía sau). Runner bơm tạm vào
    os.environ trong lúc MAS chạy nên không còn đưa vào prompt."""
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
    """Phiên bản công cụ đã dò + lệnh test. JAVA_HOME/PATH đã được runner nạp sẵn vào môi trường chạy lệnh."""
    lines = ["", "## Môi trường trên máy này", "",
             "Công cụ dưới đây đã nạp sẵn vào môi trường chạy lệnh (JAVA_HOME, PATH...); dùng luôn, không tự tìm/tải bản khác."]
    for tool, item in (resolved.get("selected") or {}).items():
        mismatch = " (LỆCH hợp đồng " + str(item["required"]) + ")" if item.get("matches") is False else ""
        lines.append(f"- {tool} {item.get('version') or '?'}{mismatch}")
    for item in resolved.get("missing") or []:
        lines.append(f"- Chưa cài {item['tool']} (cần {item['required'] or 'bản bất kỳ'}): hỏi trước khi tải về.")
    for item in resolved.get("mismatched") or []:
        lines.append(f"- {item['tool']} trên máy là {', '.join(v or '?' for v in item['available'])}, hợp đồng ghi "
                     f"{item['required']}: dùng bản có sẵn nếu vẫn chạy được, nếu không thì báo lại.")
    command = (resolved.get("commands") or {}).get("test_command")
    if command:
        lines += [f"- Lệnh test toàn dự án: `{command}` (không thay bằng lệnh chỉ chạy một phần)."]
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
    """Prompt markdown cô đọng cho L1/L2/L3: task, hợp đồng toàn cục bất biến, yêu cầu của task, workspace, bàn giao,
    môi trường. `decision`/`profile_entry` chỉ dùng để chọn level, không gửi cho MAS (không giúp viết code)."""
    del decision, profile_entry
    lines = [
        f"# Task {task['id']}: {task.get('title', '')}",
        "",
        f"- Loại: `{task.get('kind', '')}`",
        f"- Phụ thuộc: {', '.join(task.get('depends_on') or []) or '(không)'}",
        f"- Vùng mã đích: {', '.join(f'`{p}`' for p in task.get('target_paths') or []) or '(không)'}",
        "",
        "## Mục tiêu",
        "",
        _value(task.get("goal", "")),
        "",
        "## Kiểm chứng",
        "",
        _value(task.get("verification_scope", "")),
    ]
    test_command = (tasks_data.get("global_runtime_contract") or {}).get("test_command")
    if test_command:
        lines += ["", f"Sau task này `{test_command}` ở thư mục gốc phải chạy qua, kể cả test của các task trước."]
    if task.get("integration_notes"):
        lines += ["", "## Ghi chú tích hợp", "", _value(task["integration_notes"])]
    lines += ["", *format_immutable_contract(task, tasks_data)]
    lines += _scoped_requirements(task)
    lines += _snapshot_section(repo_snapshot)
    lines += _handoffs_section(dependency_handoffs)
    if toolchain:
        lines += machine_environment_section(toolchain)
    lines += required_env_section(env_check)
    return "\n".join(lines).strip() + "\n"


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
        diff_stat=diff_stat,
        verdict=mas_record.get("verdict"),
        gate_summary=str(gate_result.get("summary") or ""),
        notes=note_text,
        created_at=utc_now_iso(),
    )
