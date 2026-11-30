import asyncio
import sys
from pathlib import Path

import pytest

from raac.harness.layer1_lifecycle import ApprovalDecision
from raac.orchestration.config import TaskGateConfig
from raac.orchestration.gate import GateCommandError, parse_test_command, run_task_gate


def test_parse_test_command_accepts_simple_argv_and_rejects_shell_operators():
    assert parse_test_command("pytest -q tests/unit") == ["pytest", "-q", "tests/unit"]
    for bad in ("", "   ", "pytest && rm -rf .", "pytest; echo hi", "pytest | cat", "pytest > out.txt", "pytest $(id)", "pytest `id`"):
        with pytest.raises(GateCommandError):
            parse_test_command(bad)


def test_run_task_gate_executes_real_passing_and_failing_commands(tmp_path: Path):
    ok_res = asyncio.run(run_task_gate(
        tmp_path,
        {"test_command": f'"{sys.executable}" -c "print(\'all good\')"'},
        config=TaskGateConfig(run_test_command=True, test_timeout_seconds=15.0),
    ))
    assert ok_res.passed is True
    assert ok_res.exit_code == 0
    assert ok_res.status == "completed"
    assert "all good" in ok_res.stdout_tail

    fail_res = asyncio.run(run_task_gate(
        tmp_path,
        {"test_command": f'"{sys.executable}" -c "import sys; sys.exit(1)"'},
        config=TaskGateConfig(run_test_command=True, test_timeout_seconds=15.0),
    ))
    assert fail_res.passed is False
    assert fail_res.exit_code == 1


def test_run_task_gate_skips_when_disabled_and_fails_on_unsafe_or_denied(tmp_path: Path):
    skipped = asyncio.run(run_task_gate(
        tmp_path, {"test_command": ""}, config=TaskGateConfig(run_test_command=False),
    ))
    assert skipped.passed is True and skipped.skipped is True

    unsafe = asyncio.run(run_task_gate(
        tmp_path, {"test_command": "pytest | tee pwned"}, config=TaskGateConfig(run_test_command=True),
    ))
    assert unsafe.passed is False and unsafe.status == "invalid_command"

    async def deny(request):
        assert request["tool"] == "task_gate"
        return ApprovalDecision(
            invocation_id=request["invocation_id"], revision=request["revision"],
            operation_id=request["operation_id"], arguments_hash=request["arguments_hash"],
            approve=False,
        )

    denied = asyncio.run(run_task_gate(
        tmp_path,
        {"test_command": f'"{sys.executable}" -c "print(1)"'},
        config=TaskGateConfig(run_test_command=True),
        approval_handler=deny,
        task_id="T1",
    ))
    assert denied.passed is False and denied.status == "denied"


def test_parse_test_command_rejects_compound_redirections_and_newlines(tmp_path: Path):
    for bad in ("pytest 2>&1", "pytest &> out.log", "pytest <<< input", "pytest\necho pwned", "pytest\recho pwned"):
        with pytest.raises(GateCommandError):
            parse_test_command(bad)

    unsafe = asyncio.run(run_task_gate(
        tmp_path, {"test_command": "pytest 2>&1"}, config=TaskGateConfig(run_test_command=True),
    ))
    assert unsafe.passed is False and unsafe.status == "invalid_command"


def test_and_operator_runs_steps_in_order_and_stops_at_first_failure(tmp_path: Path):
    py = f'"{sys.executable}"'
    ok = asyncio.run(run_task_gate(
        tmp_path, {"test_command": f'{py} -c "print(1)" && {py} -c "print(2)"'},
        config=TaskGateConfig(run_test_command=True),
    ))
    assert ok.passed and "&&" in ok.command and "[bước 2/2]" in ok.stdout_tail
    failed = asyncio.run(run_task_gate(
        tmp_path, {"test_command": f'{py} -c "import sys; sys.exit(3)" && {py} -c "print(12345)"'},
        config=TaskGateConfig(run_test_command=True),
    ))
    assert not failed.passed and failed.exit_code == 3 and "12345" not in failed.stdout_tail
    assert "step 1/2" in failed.summary


def test_windows_wrapper_and_quoted_and(tmp_path: Path, monkeypatch):
    from raac.orchestration import gate as gate_mod

    (tmp_path / "mvnw.cmd").write_text("@echo off\n", encoding="utf-8")
    monkeypatch.setattr(gate_mod.os, "name", "nt")
    assert gate_mod.windows_wrapper(["./mvnw", "-B", "test"], tmp_path) == [str(tmp_path / "mvnw.cmd"), "-B", "test"]
    assert gate_mod.split_and_steps('echo "a && b"') == ['echo "a && b"']
