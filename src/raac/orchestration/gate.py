"""Task Gate: chạy global_runtime_contract.test_command sau mỗi task Micro."""

import hashlib
import json
import os
import shlex
import subprocess
import uuid
from pathlib import Path
from typing import Any

from pydantic import BaseModel, ConfigDict, Field

from raac.harness.layer3_execution.local_executor import (
    LocalExecutionPolicy,
    LocalExecutor,
)

from .config import TaskGateConfig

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


def parse_test_steps(test_command: str, workspace: Path | None = None) -> list[list[str]]:
    """Các bước argv của test_command (tách `&&`), mỗi bước kiểm như parse_test_command, không qua shell."""
    if not isinstance(test_command, str) or not test_command.strip():
        raise GateCommandError("test_command in global_runtime_contract is empty")
    steps = [parse_test_command(step) for step in split_and_steps(test_command)]
    return [windows_wrapper(step, workspace) for step in steps] if workspace is not None else steps


def _report_dir(steps: list[list[str]]) -> str | None:
    """Thư mục JUnit XML mà harness đọc được: Maven target/surefire-reports (theo `-f <pom>`), Gradle
    build/test-results/test. Không đoán được thì None (harness tự nhận pytest/unittest/Node TAP)."""
    for argv in steps:
        name = Path(argv[0].replace("\\", "/")).name.lower()
        if name in {"mvn", "mvn.cmd", "mvnw", "mvnw.cmd"}:
            pom = next((argv[i + 1] for i, arg in enumerate(argv[:-1]) if arg in {"-f", "--file"}), None)
            base = Path(pom).parent.as_posix() if pom and pom.endswith(".xml") else (pom or ".")
            return ("target/surefire-reports" if base in {"", "."} else f"{base.rstrip('/')}/target/surefire-reports")
        if name in {"gradle", "gradle.bat", "gradlew", "gradlew.bat"}:
            return "build/test-results/test"
    return None


def mas_test_spec(runtime_contract: dict[str, Any] | None, workspace: Path) -> dict[str, Any] | None:
    """Lệnh test của hợp đồng dạng `run_tests` của harness (thay việc role Environment từng làm): `run_tests {}`
    chạy đúng lệnh này ngay. Một bước thì argv trực tiếp; có `&&` thì qua `cmd /c` (Windows) hoặc `sh -c`. Công cụ
    gọi theo tên (mvn, npm): PATH đã được runner nạp sẵn, tránh đường dẫn có dấu cách."""
    raw = str((runtime_contract or {}).get("test_command") or "").strip()
    if not raw:
        return None
    try:
        steps = [parse_test_command(step) for step in split_and_steps(raw)]
    except GateCommandError:
        steps = None
    if steps and len(steps) == 1:
        command = windows_wrapper(steps[0], Path(workspace))  # không qua shell: đường dẫn tuyệt đối vẫn an toàn
    elif steps and os.name == "nt":
        # Qua cmd /c: không đặt đường dẫn tuyệt đối có dấu cách (cmd bỏ ngoặc sai); wrapper gọi tên tương đối
        # vì cwd là gốc workspace.
        local = [[WINDOWS_WRAPPERS.get(argv[0].replace("\\", "/").removeprefix("./"), argv[0])
                  if (Path(workspace) / WINDOWS_WRAPPERS.get(argv[0].replace("\\", "/").removeprefix("./"), "")).is_file()
                  else argv[0], *argv[1:]] for argv in steps]
        command = ["cmd", "/c", " && ".join(subprocess.list2cmdline(argv) for argv in local)]
    else:
        text = " && ".join(shlex.join(argv) for argv in steps) if steps else raw
        command = ["cmd", "/c", text] if os.name == "nt" else ["sh", "-c", text]
    return {"command": command, "cwd": ".", "env": {}, "report_path": _report_dir(steps or [])}


async def run_task_gate(
    workspace: Path,
    runtime_contract: dict[str, Any],
    *,
    config: TaskGateConfig,
    executor=None,
    approval_handler=None,
    task_id: str = "",
    env: dict[str, str] | None = None,
) -> TaskGateResult:
    """Kiểm tra global_runtime_contract.test_command trong workspace; không auto-escalate."""
    if not config.run_test_command:
        return TaskGateResult(
            passed=True,
            skipped=True,
            status="skipped",
            summary="Task Gate disabled by config",
        )

    raw_command = str((runtime_contract or {}).get("test_command") or "")
    try:
        steps = parse_test_steps(raw_command, Path(workspace))
    except GateCommandError as exc:
        return TaskGateResult(passed=False, status="invalid_command", summary=str(exc))
    argv = [token for index, step in enumerate(steps) for token in ([*(["&&"] if index else []), *step])]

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
    stdout_parts, stderr_parts = [], []
    status, exit_code, outcome = "completed", 0, {}
    for index, step in enumerate(steps, start=1):  # như `&&`: dừng ở bước đầu tiên không thành công
        outcome = await runner.run_command(Path(workspace), command=step, env=env or None)
        label = f"[bước {index}/{len(steps)}] {' '.join(step)}"
        stdout_parts.append(f"{label}\n{outcome.get('stdout') or ''}")
        if outcome.get("stderr"):
            stderr_parts.append(f"{label}\n{outcome.get('stderr')}")
        status = str(outcome.get("status") or "error")
        exit_code = outcome.get("exit_code")
        if status != "completed" or exit_code != 0:
            break
    limit = config.max_output_tail_chars
    stdout_tail = "\n".join(stdout_parts)[-limit:]
    stderr_tail = "\n".join(stderr_parts)[-limit:]
    passed = status == "completed" and exit_code == 0
    if passed:
        summary = f"Task Gate passed (exit 0): {' '.join(argv)}"
    else:
        summary = (f"Task Gate failed at step {index}/{len(steps)} (status={status}, exit_code={exit_code}): "
                   f"{outcome.get('summary') or ''}").strip()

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
