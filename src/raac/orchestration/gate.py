"""Task Gate: chạy global_runtime_contract.test_command sau mỗi task Micro."""

import hashlib
import json
import os
import shlex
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


async def run_task_gate(
    workspace: Path,
    runtime_contract: dict[str, Any],
    *,
    config: TaskGateConfig,
    executor=None,
    approval_handler=None,
    task_id: str = "",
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
        argv = parse_test_command(raw_command)
    except GateCommandError as exc:
        return TaskGateResult(passed=False, status="invalid_command", summary=str(exc))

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
    outcome = await runner.run_command(Path(workspace), command=argv)
    limit = config.max_output_tail_chars
    stdout_tail = str(outcome.get("stdout") or "")[-limit:]
    stderr_tail = str(outcome.get("stderr") or "")[-limit:]
    status = str(outcome.get("status") or "error")
    exit_code = outcome.get("exit_code")
    passed = status == "completed" and exit_code == 0
    if passed:
        summary = f"Task Gate passed (exit 0): {' '.join(argv)}"
    else:
        summary = f"Task Gate failed (status={status}, exit_code={exit_code}): {outcome.get('summary') or ''}".strip()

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
