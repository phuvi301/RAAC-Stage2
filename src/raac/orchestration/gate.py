"""Task Gate: chạy global_runtime_contract.test_command sau mỗi task Micro."""

import asyncio
import hashlib
import inspect
import json
import os
import shlex
import subprocess
import uuid
from collections.abc import Sequence
from pathlib import Path
from typing import Any

from pydantic import BaseModel, ConfigDict, Field

from raac.harness.layer3_execution.local_executor import (
    LocalExecutionPolicy,
    LocalExecutor,
)

from .config import TaskGateConfig
from .envvars import is_secret

SHELL_SUBSTITUTIONS = ("$(", "`")
SHELL_OPERATOR_CHARS = frozenset(";&|<>")


class GateCommandError(ValueError):
    """Raised when global_runtime_contract.test_command is empty or contains shell operators."""


class TaskGateResult(BaseModel):
    model_config = ConfigDict(extra="forbid")

    passed: bool
    skipped: bool = False
    command: list[str] = Field(default_factory=list)
    exit_code: int | None = None
    status: str
    stdout_tail: str = ""
    stderr_tail: str = ""
    summary: str


def _has_unquoted_newline(text: str) -> bool:
    quote: str | None = None
    escaped = False
    for ch in text:
        if escaped:
            escaped = False
            continue
        if ch == "\\" and quote != "'":
            escaped = True
            continue
        if ch in ("'", '"'):
            quote = None if quote == ch else (quote or ch)
        elif ch in ("\n", "\r") and quote is None:
            return True
    return False


def _strip_outer_quotes(token: str) -> str:
    if len(token) >= 2 and token[0] == token[-1] and token[0] in ("'", '"'):
        return token[1:-1]
    return token


def parse_test_command(test_command: str) -> list[str]:
    if not isinstance(test_command, str) or not test_command.strip():
        raise GateCommandError("test_command in global_runtime_contract is empty")
    if _has_unquoted_newline(test_command):
        raise GateCommandError("test_command contains unquoted newline")
    for token in SHELL_SUBSTITUTIONS:
        if token in test_command:
            raise GateCommandError(f"test_command contains forbidden shell operator {token!r}")
    try:
        lex = shlex.shlex(test_command, posix=False, punctuation_chars=";&|<>")
        lex.whitespace_split = True
        for tok in lex:
            if not tok.startswith(('"', "'")) and any(ch in tok for ch in SHELL_OPERATOR_CHARS):
                raise GateCommandError(f"test_command contains forbidden shell operator in {tok!r}")
        raw_argv = shlex.split(test_command, posix=(os.name != "nt"))
        argv = [_strip_outer_quotes(tok) for tok in raw_argv] if os.name == "nt" else raw_argv
    except ValueError as exc:
        if isinstance(exc, GateCommandError):
            raise
        raise GateCommandError(f"Invalid test_command syntax: {exc}") from None
    if not argv:
        raise GateCommandError("test_command parsed to an empty argument list")
    return argv


def split_and_steps(test_command: str) -> list[str]:
    """Tách lệnh theo `&&` nằm ngoài dấu ngoặc (vd. "mvn test && npm test") thành các bước chạy lần lượt.
    Không có `&&` thì trả một bước. Các toán tử shell khác vẫn bị parse_test_command chặn trong từng bước."""
    steps, current, quote, i = [], [], None, 0
    while i < len(test_command):
        ch = test_command[i]
        if ch in ("'", '"'):
            quote = None if quote == ch else (quote or ch)
        if quote is None and test_command.startswith("&&", i):
            steps.append("".join(current).strip())
            current, i = [], i + 2
            continue
        current.append(ch)
        i += 1
    steps.append("".join(current).strip())
    if len(steps) > 1 and any(not step for step in steps):
        raise GateCommandError("test_command has an empty step around '&&'")
    return steps


WINDOWS_WRAPPERS = {"mvnw": "mvnw.cmd", "gradlew": "gradlew.bat"}


def windows_wrapper(argv: list[str], workspace: Path) -> list[str]:
    """Trên Windows, `./mvnw` hoặc `./gradlew` (script sh) đổi sang mvnw.cmd / gradlew.bat nếu repo có."""
    if os.name != "nt" or not argv:
        return argv
    name = argv[0].replace("\\", "/").removeprefix("./")
    wrapper = WINDOWS_WRAPPERS.get(name)
    if wrapper and (Path(workspace) / wrapper).is_file():
        return [str(Path(workspace) / wrapper), *argv[1:]]
    return argv


def _cd_target(argv: list[str]) -> str | None:
    """Nhận diện bước `cd <dir>` (hỗ trợ `cd /d <dir>` trên Windows). Trả None nếu không phải lệnh cd."""
    if not argv or argv[0].lower() != "cd":
        return None
    if len(argv) == 2:
        target = argv[1]
    elif len(argv) == 3 and argv[1].lower() == "/d":
        target = argv[2]
    else:
        raise GateCommandError(f"Invalid cd step in test_command: {' '.join(argv)}")
    if not target or target == "-":
        raise GateCommandError(f"Unsupported cd target in test_command: {target!r}")
    if Path(target).is_absolute():
        raise GateCommandError(f"cd target must be relative to workspace: {target!r}")
    return target


def _flag_value(argv: list[str], flags: set[str]) -> str | None:
    for i, arg in enumerate(argv):
        if arg in flags and i + 1 < len(argv):
            return argv[i + 1]
        for flag in flags:
            if flag.startswith("--") and arg.startswith(flag + "="):
                return arg.split("=", 1)[1]
    return None


def _normalize_rel_subdir(cwd: str, raw: str | None) -> str | None:
    if not raw or Path(raw).is_absolute():
        return None
    root = Path("/__raac_ws__").resolve()
    base = root if cwd in {"", "."} else (root / cwd)
    candidate = (base / raw).resolve()
    if not candidate.is_relative_to(root):
        return None
    rel = candidate.relative_to(root).as_posix()
    return None if rel in {"", "."} else rel


def _step_subdir(cwd: str, argv: list[str]) -> str | None:
    """Thư mục con tương đối trong workspace mà bước test nhắm tới (từ `cd` hoặc cờ `-f`/`--prefix`/`--cwd`/`-p`)."""
    if cwd not in {"", "."}:
        return cwd
    if not argv:
        return None
    name = Path(argv[0].replace("\\", "/")).name.lower()
    if name in {"mvn", "mvn.cmd", "mvnw", "mvnw.cmd"}:
        pom = _flag_value(argv[1:], {"-f", "--file"})
        if pom:
            raw = Path(pom.replace("\\", "/")).parent.as_posix() if pom.lower().endswith(".xml") else pom
            return _normalize_rel_subdir(cwd, raw)
    if name in {"npm", "npm.cmd"}:
        return _normalize_rel_subdir(cwd, _flag_value(argv[1:], {"--prefix"}))
    if name in {"pnpm", "pnpm.cmd", "yarn", "yarn.cmd"}:
        return _normalize_rel_subdir(cwd, _flag_value(argv[1:], {"--dir", "--cwd", "-C"}))
    if name in {"gradle", "gradle.bat", "gradlew", "gradlew.bat"}:
        return _normalize_rel_subdir(cwd, _flag_value(argv[1:], {"-p", "--project-dir"}))
    if name in {"cargo", "cargo.exe"}:
        manifest = _flag_value(argv[1:], {"--manifest-path"})
        if manifest:
            raw = Path(manifest.replace("\\", "/")).parent.as_posix() if manifest.lower().endswith(".toml") else manifest
            return _normalize_rel_subdir(cwd, raw)
    return None


def _path_matches_target(subdir: str, target_paths: Sequence[str] | None) -> bool:
    if not target_paths:
        return False
    sub = subdir.replace("\\", "/").strip("/")
    for item in target_paths:
        norm = str(item or "").replace("\\", "/").strip().removeprefix("./").strip("/")
        if not norm:
            continue
        if norm == sub or norm.startswith(sub + "/") or sub.startswith(norm + "/"):
            return True
    return False


def plan_test_steps(test_command: str, workspace: Path | None = None) -> list[tuple[str, list[str]]]:
    """Tách test_command theo `&&` thành danh sách `(cwd_rel, argv)` thực thi trực tiếp (không qua shell).
    Các bước `cd <dir>` được chuyển thành đổi thư mục làm việc (giới hạn trong workspace)."""
    if not isinstance(test_command, str) or not test_command.strip():
        raise GateCommandError("test_command in global_runtime_contract is empty")
    raw_steps = [parse_test_command(step) for step in split_and_steps(test_command)]
    root = Path(workspace).resolve() if workspace is not None else Path("/__raac_ws__").resolve()
    current = root
    planned: list[tuple[str, list[str]]] = []
    for step in raw_steps:
        target = _cd_target(step)
        if target is not None:
            candidate = (current / target).resolve()
            if not candidate.is_relative_to(root):
                raise GateCommandError(f"cd target escapes workspace: {target!r}")
            current = candidate
            continue
        rel_cwd = current.relative_to(root).as_posix() or "."
        argv = windows_wrapper(step, current) if workspace is not None else step
        planned.append((rel_cwd, argv))
    if not planned:
        raise GateCommandError("test_command contains no executable step")
    return planned


def parse_test_steps(test_command: str, workspace: Path | None = None) -> list[list[str]]:
    """Các bước argv thực thi của test_command (tách `&&`, đã xử lý `cd` và wrapper Windows)."""
    return [argv for _, argv in plan_test_steps(test_command, workspace)]


def _display_command(planned: list[tuple[str, list[str]]]) -> list[str]:
    tokens: list[str] = []
    cur = "."
    for cwd, argv in planned:
        if cwd != cur:
            rel = os.path.relpath(cwd, cur).replace("\\", "/")
            if tokens:
                tokens.append("&&")
            tokens.extend(["cd", rel])
            cur = cwd
        if tokens:
            tokens.append("&&")
        tokens.extend(argv)
    return tokens


def _report_dir(planned: list[tuple[str, list[str]]]) -> str | None:
    """Thư mục JUnit XML mà harness đọc được: Maven target/surefire-reports (theo `cd` và `-f <pom>`), Gradle
    build/test-results/test. Không đoán được thì None (harness tự nhận pytest/unittest/Node TAP)."""
    for cwd, argv in planned:
        name = Path(argv[0].replace("\\", "/")).name.lower()
        if name in {"mvn", "mvn.cmd", "mvnw", "mvnw.cmd"}:
            pom = _flag_value(argv[1:], {"-f", "--file"})
            pom_dir = Path(pom.replace("\\", "/")).parent.as_posix() if pom and pom.lower().endswith(".xml") else pom
            base = _normalize_rel_subdir(cwd, pom_dir) if pom_dir else (None if cwd in {"", "."} else cwd)
            return "target/surefire-reports" if not base else f"{base.rstrip('/')}/target/surefire-reports"
        if name in {"gradle", "gradle.bat", "gradlew", "gradlew.bat"}:
            proj = _flag_value(argv[1:], {"-p", "--project-dir"})
            base = _normalize_rel_subdir(cwd, proj) if proj else (None if cwd in {"", "."} else cwd)
            return "build/test-results/test" if not base else f"{base.rstrip('/')}/build/test-results/test"
    return None


def _shell_steps(planned: list[tuple[str, list[str]]], workspace: Path) -> list[list[str]]:
    """Chuyển danh sách `(cwd, argv)` về chuỗi bước có `cd` khi phải gom thành một lệnh shell cho harness."""
    root = Path(workspace).resolve()
    cur = "."
    out: list[list[str]] = []
    for cwd, argv in planned:
        if cwd != cur:
            rel = os.path.relpath(cwd, cur)
            if os.name != "nt":
                rel = rel.replace("\\", "/")
            out.append(["cd", rel])
            cur = cwd
        step_dir = root if cwd in {"", "."} else (root / cwd)
        head = argv[0]
        if os.name == "nt":
            # Dùng tên wrapper cục bộ (vd. mvnw.cmd) khi chạy trong cmd /c tại đúng cwd.
            head_path = Path(head)
            if head_path.is_absolute() and head_path.parent.resolve() == step_dir.resolve() and head_path.name in WINDOWS_WRAPPERS.values():
                head = head_path.name
            else:
                short = head.replace("\\", "/").removeprefix("./")
                wrapper = WINDOWS_WRAPPERS.get(short)
                if wrapper and (step_dir / wrapper).is_file():
                    head = wrapper
        out.append([head, *argv[1:]])
    return out


def describe_task_test_command(
    test_command: str,
    *,
    workspace: Path | None = None,
    existing_paths: Sequence[str] | None = None,
    target_paths: Sequence[str] | None = None,
) -> tuple[str, list[str]]:
    """Tính lệnh test hiệu lực cho task hiện tại và danh sách thư mục gói con chưa tồn tại sẽ bị bỏ qua.

    Dùng chung quy tắc lọc với `mas_test_spec` và `run_task_gate`: chỉ bỏ qua bước của gói con khi lệnh có
    từ 2 bước trở lên, thư mục gói đó chưa tồn tại trong workspace (hoặc `existing_paths`) và nằm ngoài
    `target_paths` của task.
    """
    raw = str(test_command or "").strip()
    if not raw:
        return "", []
    try:
        planned = plan_test_steps(raw, workspace)
    except GateCommandError:
        return raw, []
    if len(planned) <= 1 or not target_paths:
        return raw, []

    root = Path(workspace).resolve() if workspace is not None else None
    tree_entries = [str(p).replace("\\", "/").strip().lstrip("./") for p in (existing_paths or ())]

    def _dir_exists(sub: str) -> bool:
        if root is not None:
            return (root / sub).is_dir()
        prefix = sub.strip("/")
        return any(entry == prefix or entry.startswith(prefix + "/") for entry in tree_entries)

    active: list[tuple[str, list[str]]] = []
    skipped: list[str] = []
    for item in planned:
        sub = _step_subdir(item[0], item[1])
        if sub is not None and not _dir_exists(sub) and not _path_matches_target(sub, target_paths):
            if sub not in skipped:
                skipped.append(sub)
            continue
        active.append(item)
    if not active or not skipped:
        return raw, []
    return " ".join(_display_command(active)), skipped


def mas_test_spec(
    runtime_contract: dict[str, Any] | None,
    workspace: Path,
    *,
    target_paths: Sequence[str] | None = None,
) -> dict[str, Any] | None:
    """Lệnh test của hợp đồng dạng `run_tests` của harness: `run_tests {}` chạy đúng lệnh này ngay."""
    raw = str((runtime_contract or {}).get("test_command") or "").strip()
    if not raw:
        return None
    root = Path(workspace)
    try:
        planned = plan_test_steps(raw, root)
    except GateCommandError:
        planned = None
    if planned:
        active = planned
        if len(planned) > 1 and target_paths:
            filtered = [
                item for item in planned
                if (sub := _step_subdir(item[0], item[1])) is None
                or (root / sub).is_dir()
                or _path_matches_target(sub, target_paths)
            ]
            if filtered:
                active = filtered
        if len(active) == 1:
            cwd, command = active[0]
            # local_test_runner.py nối `cwd / report_path`, nên report_path phải tính tương đối từ `cwd`.
            return {"command": command, "cwd": cwd, "env": {}, "report_path": _report_dir([(".", command)])}
        shell_steps = _shell_steps(active, root)
        if os.name == "nt":
            command = ["cmd", "/c", " && ".join(subprocess.list2cmdline(argv) for argv in shell_steps)]
        else:
            command = ["sh", "-c", " && ".join(shlex.join(argv) for argv in shell_steps)]
        return {"command": command, "cwd": ".", "env": {}, "report_path": _report_dir(active)}
    command = ["cmd", "/c", raw] if os.name == "nt" else ["sh", "-c", raw]
    return {"command": command, "cwd": ".", "env": {}, "report_path": None}


def _supports_cwd(runner: Any) -> bool:
    try:
        params = inspect.signature(runner.run_command).parameters
    except (TypeError, ValueError, AttributeError):
        return True
    return "cwd" in params or any(p.kind == inspect.Parameter.VAR_KEYWORD for p in params.values())


def _steps_independent(steps: list[tuple[int, str, list[str], str | None]]) -> bool:
    """True khi mọi bước chạy trong các thư mục con riêng biệt, không trùng/lồng nhau (an toàn chạy song song)."""
    if len(steps) < 2:
        return False
    subs: list[str] = []
    for _, _, _, sub in steps:
        if sub is None:
            return False
        norm = sub.replace("\\", "/").strip("/")
        if any(norm == other or norm.startswith(other + "/") or other.startswith(norm + "/") for other in subs):
            return False
        subs.append(norm)
    return True


def _partition_gate_steps(
    planned: list[tuple[str, list[str]]],
    root: Path,
    *,
    target_paths: Sequence[str] | None,
    changed_files: Sequence[str] | None,
    full_regression: bool,
    mode: str,
) -> tuple[
    list[tuple[int, str, list[str], str | None]],
    list[tuple[int, str]],
    list[tuple[int, str]],
    tuple[int, str, list[str], str] | None,
]:
    """Tách các bước gate thành runnable / bỏ qua do chưa tồn tại / bỏ qua do gói không đổi / lỗi thiếu thư mục."""
    all_with_sub = [(idx, cwd, step, _step_subdir(cwd, step)) for idx, (cwd, step) in enumerate(planned, start=1)]
    existing: list[tuple[int, str, list[str], str | None]] = []
    skipped_missing: list[tuple[int, str]] = []
    for idx, cwd, step, sub in all_with_sub:
        if sub is not None and not (root / sub).is_dir():
            if len(planned) > 1 and not _path_matches_target(sub, target_paths):
                skipped_missing.append((idx, sub))
                continue
            return existing, skipped_missing, [], (idx, cwd, step, sub)
        existing.append((idx, cwd, step, sub))

    skipped_unchanged: list[tuple[int, str]] = []
    if len(planned) > 1 and mode == "smart" and not full_regression and changed_files is not None and len(existing) > 1:
        all_subs = [sub for _, _, _, sub in all_with_sub if sub is not None]
        norm_changed = [str(p).replace("\\", "/").strip().removeprefix("./").strip("/") for p in changed_files if p]
        touches_shared = any(not any(_path_matches_target(sub, [p]) for sub in all_subs) for p in norm_changed)
        if not touches_shared:
            scope = norm_changed or list(target_paths or ())
            if scope:
                kept = [item for item in existing if item[3] is None or _path_matches_target(item[3], scope)]
                if kept:
                    kept_ids = {item[0] for item in kept}
                    skipped_unchanged = [(item[0], item[3]) for item in existing if item[0] not in kept_ids and item[3] is not None]
                    existing = kept
    return existing, skipped_missing, skipped_unchanged, None


def should_run_full_regression(
    config: TaskGateConfig,
    *,
    task_kind: str,
    task_index: int,
    total_tasks: int,
    changed_files: Sequence[str],
    prior_files: set[str],
) -> tuple[bool, bool, str]:
    """Quyết định (full_suite_required, all_packages, reason) hoàn toàn theo path & vị trí task, không theo ngôn ngữ."""
    if config.mode == "always_full":
        return True, True, "always_full"
    if task_kind in {"integration", "hardening"}:
        return True, True, f"task_kind={task_kind}"
    if total_tasks > 0 and task_index == total_tasks - 1:
        return True, True, "final_task"
    if config.full_regression_every > 0 and (task_index + 1) % config.full_regression_every == 0:
        # Mốc định kỳ: chạy full suite cho các gói có thay đổi kể từ lần full gate gần nhất, không ép chạy lại gói sạch.
        return True, False, f"periodic_every_{config.full_regression_every}"
    if set(changed_files) & prior_files:
        # Chạm file từ task trước: cần chạy full suite trong gói bị chạm, nhưng không ép chạy gói không đổi.
        return True, False, "modified_prior_task_files"
    return False, False, "scoped_only"


def active_step_subdirs(
    runtime_contract: dict[str, Any] | None,
    workspace: Path,
    *,
    target_paths: Sequence[str] | None = None,
) -> set[str | None] | None:
    """Tập thư mục con mà `mas_test_spec` đã phủ trước khi chạy MAS (dùng đối chiếu khi kiểm tra reuse full suite)."""
    raw = str((runtime_contract or {}).get("test_command") or "").strip()
    if not raw:
        return None
    root = Path(workspace).resolve()
    try:
        planned = plan_test_steps(raw, root)
    except GateCommandError:
        return None
    if len(planned) > 1 and target_paths:
        filtered = [
            item for item in planned
            if (sub := _step_subdir(item[0], item[1])) is None
            or (root / sub).is_dir()
            or _path_matches_target(sub, target_paths)
        ]
        if filtered:
            planned = filtered
    return {_step_subdir(cwd, step) for cwd, step in planned}


def try_reuse_tester_gate(
    workspace: Path,
    runtime_contract: dict[str, Any],
    mas_record: dict[str, Any],
    *,
    workspace_sha256: str,
    config: TaskGateConfig,
    full_suite_required: bool,
    all_packages: bool,
    target_paths: Sequence[str] | None = None,
    changed_files: Sequence[str] | None = None,
    initial_mas_subs: set[str | None] | None = None,
) -> TaskGateResult | None:
    """Tái sử dụng kết quả test pass của Tester khi workspace không đổi sau lượt chạy đó (tránh chạy lặp ở Gate)."""
    if not config.run_test_command or config.mode != "smart":
        return None
    last_test = mas_record.get("last_passed_test") if isinstance(mas_record, dict) else None
    if not isinstance(last_test, dict):
        return None
    if last_test.get("workspace_sha256") != workspace_sha256 or int(last_test.get("tests_run") or 0) <= 0:
        return None
    root = Path(workspace).resolve()
    raw_command = str((runtime_contract or {}).get("test_command") or "")
    try:
        planned = plan_test_steps(raw_command, root)
    except GateCommandError:
        return None
    runnable, _, _, missing_error = _partition_gate_steps(
        planned, root,
        target_paths=target_paths,
        changed_files=changed_files,
        full_regression=all_packages,
        mode=config.mode,
    )
    if missing_error is not None or not runnable:
        return None
    cmd = [str(tok) for tok in (last_test.get("command") or [])]
    tests_run = int(last_test.get("tests_run") or 0)
    if not full_suite_required:
        return TaskGateResult(
            passed=True,
            skipped=False,
            command=cmd,
            exit_code=0,
            status="reused_from_tester",
            summary=f"Task Gate reused passed Tester run ({tests_run} test(s), workspace unchanged): {' '.join(cmd)}",
        )
    if not last_test.get("extends_contract"):
        return None
    if initial_mas_subs is not None:
        needed_subs = {sub for _, _, _, sub in runnable}
        if not needed_subs.issubset(initial_mas_subs):
            return None
    return TaskGateResult(
        passed=True,
        skipped=False,
        command=cmd,
        exit_code=0,
        status="reused_from_tester",
        summary=f"Task Gate reused passed full-suite Tester run ({tests_run} test(s), workspace unchanged): {' '.join(cmd)}",
    )


async def run_task_gate(
    workspace: Path,
    runtime_contract: dict[str, Any],
    *,
    config: TaskGateConfig,
    executor=None,
    approval_handler=None,
    task_id: str = "",
    env: dict[str, str] | None = None,
    target_paths: Sequence[str] | None = None,
    changed_files: Sequence[str] | None = None,
    full_regression: bool = False,
) -> TaskGateResult:
    """Kiểm tra global_runtime_contract.test_command trong workspace; không auto-escalate."""
    if not config.run_test_command:
        return TaskGateResult(
            passed=True,
            skipped=True,
            status="skipped",
            summary="Task Gate disabled by config",
        )

    root = Path(workspace).resolve()
    raw_command = str((runtime_contract or {}).get("test_command") or "")
    try:
        planned = plan_test_steps(raw_command, root)
    except GateCommandError as exc:
        return TaskGateResult(passed=False, status="invalid_command", summary=str(exc))
    argv = _display_command(planned)

    if approval_handler is not None:
        args_payload = {"task_id": task_id, "command": argv}
        args_hash = hashlib.sha256(
            json.dumps(args_payload, ensure_ascii=False, sort_keys=True).encode("utf-8")
        ).hexdigest()
        request = {
            "invocation_id": f"gate-{uuid.uuid4().hex[:12]}",
            "revision": 1,
            "operation_id": f"gate-op-{uuid.uuid4().hex[:12]}",
            "arguments_hash": args_hash,
            "role": "TaskGate",
            "tool": "task_gate",
            "arguments": args_payload,
        }
        decision = await approval_handler(request)
        if not getattr(decision, "approve", False):
            return TaskGateResult(
                passed=False,
                command=argv,
                status="denied",
                summary="Task Gate command denied by user",
            )

    runner = executor or LocalExecutor(LocalExecutionPolicy(timeout_seconds=config.test_timeout_seconds))
    can_cwd = _supports_cwd(runner)
    runnable, skipped_missing, skipped_unchanged, missing_error = _partition_gate_steps(
        planned,
        root,
        target_paths=target_paths,
        changed_files=changed_files,
        full_regression=full_regression,
        mode=config.mode,
    )
    skipped_dirs = [sub for _, sub in skipped_missing]
    unchanged_dirs = [sub for _, sub in skipped_unchanged]

    step_stdout: dict[int, str] = {}
    step_stderr: dict[int, str] = {}
    for idx, sub in skipped_missing:
        step_stdout[idx] = f"[bước {idx}/{len(planned)}] (bỏ qua: thư mục '{sub}' chưa tồn tại trong workspace)"
    for idx, sub in skipped_unchanged:
        step_stdout[idx] = f"[bước {idx}/{len(planned)}] (bỏ qua: gói '{sub}' không thay đổi trong task này)"

    async def _run_one(index: int, cwd: str, step: list[str]) -> tuple[int, str, list[str], dict[str, Any]]:
        run_kwargs: dict[str, Any] = {"command": step, "env": env or None}
        if executor is None:
            run_kwargs["capture_gate_output"] = True
        if can_cwd and cwd != ".":
            run_kwargs["cwd"] = cwd
            result = await runner.run_command(root, **run_kwargs)
        elif cwd != ".":
            # Executor mock cũ không nhận `cwd`: truyền thư mục đích trực tiếp.
            result = await runner.run_command(root / cwd, **run_kwargs)
        else:
            result = await runner.run_command(root, **run_kwargs)
        return index, cwd, step, result

    executed = 0
    status, exit_code, outcome = "completed", 0, {}
    failed_index = 0
    ran_parallel = False

    if missing_error is not None:
        m_idx, m_cwd, m_step, m_sub = missing_error
        # Nếu còn bước trước đó đã pass tuần tự trước bước thiếu thư mục, giữ hành vi fail ngay ở bước thiếu thư mục.
        for index, cwd, step, _ in runnable:
            _, _, _, step_outcome = await _run_one(index, cwd, step)
            executed += 1
            cwd_note = f" (cwd={cwd})" if cwd != "." else ""
            label = f"[bước {index}/{len(planned)}]{cwd_note} {' '.join(step)}"
            step_stdout[index] = f"{label}\n{step_outcome.get('stdout') or ''}"
            if step_outcome.get("stderr"):
                step_stderr[index] = f"{label}\n{step_outcome.get('stderr')}"
            st = str(step_outcome.get("status") or "error")
            ec = step_outcome.get("exit_code")
            if st != "completed" or ec != 0:
                status, exit_code, outcome, failed_index = st, ec, step_outcome, index
                break
        if failed_index == 0:
            status, exit_code = "error", None
            outcome = {"summary": f"Thư mục kiểm thử không tồn tại trong workspace: {m_sub}"}
            failed_index = m_idx
            step_stdout[m_idx] = f"[bước {m_idx}/{len(planned)}] (cwd={m_cwd}) {' '.join(m_step)}"
    elif _steps_independent(runnable):
        ran_parallel = True
        results = await asyncio.gather(*(_run_one(i, c, s) for i, c, s, _ in runnable))
        executed = len(results)
        for index, cwd, step, step_outcome in sorted(results, key=lambda item: item[0]):
            cwd_note = f" (cwd={cwd})" if cwd != "." else ""
            label = f"[bước {index}/{len(planned)}]{cwd_note} {' '.join(step)}"
            step_stdout[index] = f"{label}\n{step_outcome.get('stdout') or ''}"
            if step_outcome.get("stderr"):
                step_stderr[index] = f"{label}\n{step_outcome.get('stderr')}"
            st = str(step_outcome.get("status") or "error")
            ec = step_outcome.get("exit_code")
            if failed_index == 0 and (st != "completed" or ec != 0):
                status, exit_code, outcome, failed_index = st, ec, step_outcome, index
    else:
        for index, cwd, step, _ in runnable:  # như `&&`: dừng ở bước đầu tiên không thành công
            _, _, _, step_outcome = await _run_one(index, cwd, step)
            executed += 1
            cwd_note = f" (cwd={cwd})" if cwd != "." else ""
            label = f"[bước {index}/{len(planned)}]{cwd_note} {' '.join(step)}"
            step_stdout[index] = f"{label}\n{step_outcome.get('stdout') or ''}"
            if step_outcome.get("stderr"):
                step_stderr[index] = f"{label}\n{step_outcome.get('stderr')}"
            st = str(step_outcome.get("status") or "error")
            ec = step_outcome.get("exit_code")
            if st != "completed" or ec != 0:
                status, exit_code, outcome, failed_index = st, ec, step_outcome, index
                break

    stdout_parts = [step_stdout[i] for i in sorted(step_stdout)]
    stderr_parts = [step_stderr[i] for i in sorted(step_stderr)]

    limit = config.max_output_tail_chars
    secrets = sorted({v for k, v in (env or {}).items() if v and is_secret(k)}, key=len, reverse=True)

    def excerpt(value):
        for secret in secrets:
            value = value.replace(secret, "[REDACTED]")
        if len(value) <= limit:
            return value
        middle = "\n[...]\n"
        head = (limit - len(middle)) // 2
        return value[:head] + middle + value[-(limit - head - len(middle)):]

    stdout_tail = excerpt("\n".join(stdout_parts))
    stderr_tail = excerpt("\n".join(stderr_parts))
    if executed == 0 and status == "completed":
        passed = False
        status = "error"
        exit_code = None
        summary = f"Task Gate failed: không có thư mục kiểm thử nào tồn tại ({', '.join(skipped_dirs)})"
    else:
        passed = status == "completed" and exit_code == 0
        notes: list[str] = []
        if skipped_dirs:
            notes.append(f"bỏ qua thư mục chưa tạo: {', '.join(skipped_dirs)}")
        if unchanged_dirs:
            notes.append(f"bỏ qua gói không đổi: {', '.join(unchanged_dirs)}")
        if ran_parallel:
            notes.append("chạy song song")
        note_text = f"; {'; '.join(notes)}" if notes else ""
        if passed:
            summary = f"Task Gate passed (exit 0{note_text}): {' '.join(argv)}"
        else:
            step_number = failed_index or len(planned)
            command_text = excerpt(" ".join(planned[step_number - 1][1]))
            summary = (f"Task Gate failed at step {step_number}/{len(planned)} "
                       f"(status={status}, exit_code={exit_code}): {command_text}: "
                       f"{excerpt(outcome.get('summary') or '')}").strip()

    return TaskGateResult(
        passed=passed,
        skipped=False,
        command=argv,
        exit_code=exit_code,
        status=status,
        stdout_tail=stdout_tail,
        stderr_tail=stderr_tail,
        summary=summary,
    )
