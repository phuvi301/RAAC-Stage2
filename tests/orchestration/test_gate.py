import asyncio
import sys
from pathlib import Path

import pytest

from raac.harness.layer1_lifecycle import ApprovalDecision
from raac.orchestration.config import TaskGateConfig
from raac.orchestration.gate import GateCommandError, parse_test_command, plan_test_steps, run_task_gate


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


@pytest.mark.parametrize("code", [0, 7])
def test_verbose_gate_preserves_exit_and_first_diagnostic(tmp_path, code):
    (tmp_path / "verbose.py").write_text(
        "import sys\nprint('begin')\nprint('x' * 180000)\n"
        "print('FATAL: invalid timezone')\nprint('y' * 180000)\nprint('end')\n"
        f"sys.exit({code})\n", encoding="utf-8")
    gate = asyncio.run(run_task_gate(tmp_path, {"test_command": "python verbose.py"}, config=TaskGateConfig()))
    assert gate.exit_code == code and gate.passed == (code == 0)
    assert "begin" in gate.stdout_tail and "end" in gate.stdout_tail
    if code:
        assert "FATAL: invalid timezone" in gate.summary


def test_run_task_gate_skips_when_disabled_and_fails_on_unsafe_or_denied(tmp_path: Path):
    skipped = asyncio.run(run_task_gate(
        tmp_path, {"test_command": ""}, config=TaskGateConfig(run_test_command=False),
    ))
    assert skipped.passed is True and skipped.skipped is True

    unsafe = asyncio.run(run_task_gate(
        tmp_path, {"test_command": "pytest | echo pwned"}, config=TaskGateConfig(run_test_command=True),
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


def test_run_task_gate_handles_cd_steps_and_rejects_escape(tmp_path: Path):
    (tmp_path / "backend").mkdir()
    (tmp_path / "frontend").mkdir()
    py = f'"{sys.executable}"'
    cmd = (
        f"cd backend && {py} -c \"import pathlib; assert pathlib.Path.cwd().name == 'backend'; print('be-ok')\" "
        f"&& cd ../frontend && {py} -c \"import pathlib; assert pathlib.Path.cwd().name == 'frontend'; print('fe-ok')\""
    )
    res = asyncio.run(run_task_gate(
        tmp_path,
        {"test_command": cmd},
        config=TaskGateConfig(run_test_command=True, test_timeout_seconds=15.0),
    ))
    assert res.passed is True
    assert res.exit_code == 0
    assert "be-ok" in res.stdout_tail and "fe-ok" in res.stdout_tail

    for bad in ("cd ../../outside && pytest", "cd /etc && pytest", "cd && pytest", "cd - && pytest", "cd backend"):
        with pytest.raises(GateCommandError):
            plan_test_steps(bad, tmp_path)
        bad_res = asyncio.run(run_task_gate(
            tmp_path, {"test_command": bad}, config=TaskGateConfig(run_test_command=True),
        ))
        assert bad_res.passed is False and bad_res.status == "invalid_command"


def test_run_task_gate_skips_uncreated_subpackage_only_when_out_of_scope(tmp_path: Path):
    (tmp_path / "backend").mkdir()
    py = f'"{sys.executable}"'
    cmd = (
        f"cd backend && {py} -c \"print('be-pass')\" "
        f"&& cd ../frontend && {py} -c \"print('fe-pass')\""
    )
    # T1 (backend-only): frontend chưa tạo và không nằm trong target_paths -> bỏ qua bước frontend, gate PASS.
    t1_res = asyncio.run(run_task_gate(
        tmp_path,
        {"test_command": cmd},
        config=TaskGateConfig(run_test_command=True, test_timeout_seconds=15.0),
        target_paths=["backend/pom.xml", "backend/src/"],
    ))
    assert t1_res.passed is True
    assert "be-pass" in t1_res.stdout_tail
    assert "frontend" in t1_res.summary

    # T2 (frontend nằm trong target_paths) nhưng frontend chưa tạo -> bắt buộc FAIL.
    t2_res = asyncio.run(run_task_gate(
        tmp_path,
        {"test_command": cmd},
        config=TaskGateConfig(run_test_command=True, test_timeout_seconds=15.0),
        target_paths=["frontend/package.json"],
    ))
    assert t2_res.passed is False
    assert t2_res.status == "error"
    assert "frontend" in t2_res.summary

    # Lệnh đơn trỏ vào thư mục chưa tạo -> FAIL.
    single_missing = asyncio.run(run_task_gate(
        tmp_path,
        {"test_command": f"cd missing_dir && {py} -c \"print('x')\""},
        config=TaskGateConfig(run_test_command=True, test_timeout_seconds=15.0),
    ))
    assert single_missing.passed is False
    assert single_missing.status == "error"

    # Cả 2 thư mục đều chưa tồn tại (0 bước chạy được) -> FAIL.
    both_missing = asyncio.run(run_task_gate(
        tmp_path,
        {"test_command": f"cd missing_a && {py} -c \"print(1)\" && cd ../missing_b && {py} -c \"print(2)\""},
        config=TaskGateConfig(run_test_command=True, test_timeout_seconds=15.0),
    ))
    assert both_missing.passed is False
    assert both_missing.status == "error"
