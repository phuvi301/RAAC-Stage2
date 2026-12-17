"""Handoff shaping: task inputs that roles need only in part live in read-only files under `.raac/context/`.

The global contract (written by orchestration) and the repository listing leave the task message; the role gets
a reference with a section index and reads only what it needs with read_file. Nothing is mandatory to read:
spec, plan and round reports, which every role uses, stay inline. Files are written deterministically (same
content -> same bytes, path and sha256), so the task message keeps the same prefix across rounds. `.raac/` stays
outside snapshots, patches, list_files and search_repo.
"""

from __future__ import annotations

import hashlib
import json
import re
from collections.abc import Mapping
from pathlib import Path
from typing import Any

from raac.harness.layer2_core.test_output import compact_test_report, needs_compaction
from raac.harness.layer3_execution.tools.paths import CONTEXT_DIR

# Task-chain roles that read context files; Hub, Router, Environment and pre-executor roles keep inputs inline.
CONTEXT_FILE_ROLES = frozenset({"analyst", "planner", "coder", "tester", "reviewer", "security_reviewer"})

_SAFE_SEGMENT = re.compile(r"[^A-Za-z0-9_.-]+")
_REPO_MAP_COUNTS = re.compile(r"^# Repository map: (\d+) of (\d+) ")


def segment(value: Any) -> str:
    return _SAFE_SEGMENT.sub("_", str(value)).strip("._") or "item"


def _line(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def render(value: Any) -> tuple[str, dict[str, dict[str, Any]]]:
    """Valid JSON with one top-level key per line and one list entry per line, plus each key's line range."""
    if not isinstance(value, Mapping):
        if isinstance(value, list):
            lines = ["["] + [_line(item) + ("," if i < len(value) - 1 else "") for i, item in enumerate(value)] + ["]"]
            return "\n".join(lines) + "\n", {"items": {"lines": [2, len(lines) - 1], "count": len(value)}}
        return _line(value) + "\n", {}
    lines = ["{"]
    sections: dict[str, dict[str, Any]] = {}
    names = sorted(value)
    for index, name in enumerate(names):
        item = value[name]
        comma = "," if index < len(names) - 1 else ""
        start = len(lines) + 1
        if isinstance(item, list) and item:
            lines.append(f"{_line(name)}:[")
            lines.extend(_line(entry) + ("," if i < len(item) - 1 else "") for i, entry in enumerate(item))
            lines.append("]" + comma)
        else:
            lines.append(f"{_line(name)}:{_line(item)}{comma}")
        sections[name] = {"lines": [start, len(lines)], **({"count": len(item)} if isinstance(item, list) else {})}
    lines.append("}")
    return "\n".join(lines) + "\n", sections


def write_context_file(project: Path, relative: str, value: Any, *, text: str | None = None) -> dict[str, Any]:
    """Write `value` (or raw `text`) to `<project>/<relative>` only when it changed; return its reference."""
    if text is None:
        text, sections = render(value)
    else:
        sections = {}
    data = text.encode("utf-8")
    target = Path(project) / relative
    target.parent.mkdir(parents=True, exist_ok=True)
    if not target.is_file() or target.read_bytes() != data:
        target.write_bytes(data)
    reference: dict[str, Any] = {"path": relative, "sha256": hashlib.sha256(data).hexdigest(),
                                 "lines": text.count("\n")}
    if sections:
        reference["sections"] = sections
    return reference


def repo_map_reference(project: Path, reference: Mapping[str, Any]) -> dict[str, Any]:
    """The repo map reference as the file is now: Coder/Tester turns rebuild the file after the task message was made."""
    current = dict(reference)
    try:
        data = (Path(project) / str(reference.get("path", ""))).read_bytes()
    except (OSError, ValueError):
        return current
    text = data.decode("utf-8", "replace")
    current.update(sha256=hashlib.sha256(data).hexdigest(), lines=text.count("\n"))
    counts = _REPO_MAP_COUNTS.match(text)
    if counts:
        current.update(files_shown=int(counts.group(1)), files_total=int(counts.group(2)))
    return current


def refresh_repo_map(project: Path, root: Path, reference: Mapping[str, Any], focus_paths,
                     max_chars: int = 6000) -> dict[str, Any] | None:
    """Rebuild the task's repo map file in place from the workspace as it is now.

    Called after a Coder or Tester turn: the files they created exist now, so they can be the map's focus and the
    later roles read current line numbers. Returns the new reference, or None when nothing could be built (the old
    file is then left as it was)."""
    from raac.harness.layer3_execution.tools.code_outline import build_repo_map

    path = str(reference.get("path") or "")
    if not path.startswith(f"{CONTEXT_DIR}/") or not path.endswith("/repo_map.txt"):
        return None
    try:
        built = build_repo_map(root, focus_paths, max_chars=max_chars)
    except (OSError, ValueError, RecursionError):
        return None
    if not built["files_shown"]:
        return None
    current = write_context_file(project, path, None, text=built["text"])
    current.update(files_total=built["files_total"], files_shown=built["files_shown"])
    return current


def role_context_dir(run_id: Any, work_id: Any, role_id: Any) -> str:
    return f"{CONTEXT_DIR}/{segment(run_id)}/{segment(work_id)}/{segment(role_id)}"


def externalize_test_report(report: Any, project: Path, directory: str, name: str | None = None) -> Any:
    """Write a large test report to `<directory>/<name>` and return the short view that points to it.

    Small reports come back unchanged. Without a name the file is named by content, so a later round's report
    never overwrites a file an earlier message still points to."""
    if not needs_compaction(report):
        return report
    if name is None:
        digest = hashlib.sha256(json.dumps(report, ensure_ascii=False, sort_keys=True, default=str).encode()).hexdigest()
        name = f"test_report-{digest[:12]}.json"
    reference = write_context_file(project, f"{directory}/{segment(name)}", report)
    reference.pop("sections", None)
    return compact_test_report(report, reference)


def externalize_request(request: dict, project: Path, role_id: str) -> None:
    """Move the global contract reference into `request["context_files"]` and write the repository listing to a
    file, replacing it with its reference. Mutates the role's own request copy."""
    if role_id not in CONTEXT_FILE_ROLES:
        return
    base = f"{CONTEXT_DIR}/{segment(request.get('run_id'))}/{segment(request.get('work_id'))}"
    artifacts = request.get("artifacts")
    if isinstance(artifacts, dict) and isinstance(artifacts.get("test_report"), dict):
        # Failing results and the output tail inline; every result and the full output in a file.
        artifacts["test_report"] = externalize_test_report(
            artifacts["test_report"], project, role_context_dir(request.get("run_id"), request.get("work_id"), role_id))
    task = artifacts.get("task") if isinstance(artifacts, dict) else None
    if isinstance(task, dict) and isinstance(task.get("global_contract_file"), dict):
        request["context_files"] = {"global_contract": task.pop("global_contract_file")}
    if isinstance(task, dict) and isinstance(task.get("repo_map_file"), dict):
        request.setdefault("context_files", {})["repo_map"] = repo_map_reference(project, task.pop("repo_map_file"))
    listing = request.get("repository_files")
    if isinstance(listing, list):
        # Changes every activation, so it stays a separate round-state key at the end of the message.
        request["repository_files"] = {
            **write_context_file(project, f"{base}/{segment(role_id)}/repository_files.txt", None,
                                 text="".join(f"{path}\n" for path in listing)),
            "count": len(listing),
            "truncated": bool(request.pop("repository_listing_truncated", False)),
        }
