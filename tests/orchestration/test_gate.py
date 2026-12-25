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


def test_run_task_gate_filters_unchanged_packages_and_falls_back_on_shared_file(tmp_path: Path):
    (tmp_path / "backend").mkdir()
    (tmp_path / "frontend").mkdir()
    py = f'"{sys.executable}"'
    cmd = (
        f"cd backend && {py} -c \"print('be-ran')\" "
        f"&& cd ../frontend && {py} -c \"print('fe-ran')\""
    )

    # Chỉ sửa file frontend -> bỏ qua backend trong mode smart.
    fe_only = asyncio.run(run_task_gate(
        tmp_path, {"test_command": cmd},
        config=TaskGateConfig(mode="smart", test_timeout_seconds=15.0),
        changed_files=["frontend/src/App.tsx"],
    ))
    assert fe_only.passed is True
    assert "fe-ran" in fe_only.stdout_tail and "be-ran" not in fe_only.stdout_tail
    assert "backend" in fe_only.summary

    # Sửa file root dùng chung -> chạy đủ cả hai gói.
    shared = asyncio.run(run_task_gate(
        tmp_path, {"test_command": cmd},
        config=TaskGateConfig(mode="smart", test_timeout_seconds=15.0),
        changed_files=["docker-compose.yml", "frontend/src/App.tsx"],
    ))
    assert shared.passed is True
    assert "be-ran" in shared.stdout_tail and "fe-ran" in shared.stdout_tail

    # mode=always_full hoặc full_regression=True -> chạy đủ dù chỉ sửa 1 gói.
    forced = asyncio.run(run_task_gate(
        tmp_path, {"test_command": cmd},
        config=TaskGateConfig(mode="always_full", test_timeout_seconds=15.0),
        changed_files=["frontend/src/App.tsx"],
    ))
    assert forced.passed is True
    assert "be-ran" in forced.stdout_tail and "fe-ran" in forced.stdout_tail


def test_run_task_gate_runs_independent_package_steps_in_parallel(tmp_path: Path):
    (tmp_path / "backend").mkdir()
    (tmp_path / "frontend").mkdir()
    entered: list[str] = []
    both_started = asyncio.Event()

    class BarrierExecutor:
        async def run_command(self, root, *, command, cwd=".", env=None):
            entered.append(cwd)
            if len(entered) == 2:
                both_started.set()
            await asyncio.wait_for(both_started.wait(), timeout=2.0)
            return {"status": "completed", "exit_code": 0, "stdout": f"ok:{cwd}", "stderr": "", "summary": "ok"}

    res = asyncio.run(run_task_gate(
        tmp_path,
        {"test_command": "cd backend && pytest && cd ../frontend && npm test"},
        config=TaskGateConfig(mode="smart"),
        executor=BarrierExecutor(),
    ))
    assert res.passed is True
    assert set(entered) == {"backend", "frontend"}
    assert "chạy song song" in res.summary
    assert res.stdout_tail.index("ok:backend") < res.stdout_tail.index("ok:frontend")


def test_should_run_full_regression_and_reuse_tester_gate(tmp_path: Path):
    from raac.orchestration.gate import should_run_full_regression, try_reuse_tester_gate

    cfg = TaskGateConfig(mode="smart", full_regression_every=3)
    assert should_run_full_regression(
        cfg, task_kind="feature", task_index=0, total_tasks=5, changed_files=["a.py"], prior_files=set()
    ) == (False, False, "scoped_only")
    assert should_run_full_regression(
        cfg, task_kind="feature", task_index=1, total_tasks=5, changed_files=["a.py"], prior_files={"a.py"}
    ) == (True, False, "modified_prior_task_files")
    assert should_run_full_regression(
        cfg, task_kind="feature", task_index=2, total_tasks=5, changed_files=["c.py"], prior_files={"a.py"}
    ) == (True, False, "periodic_every_3")
    assert should_run_full_regression(
        cfg, task_kind="feature", task_index=4, total_tasks=5, changed_files=["e.py"], prior_files=set()
    ) == (True, True, "final_task")
    assert should_run_full_regression(
        cfg, task_kind="integration", task_index=1, total_tasks=5, changed_files=["b.py"], prior_files=set()
    ) == (True, True, "task_kind=integration")

    scoped_record = {
        "last_passed_test": {
            "command": ["pytest", "tests/test_a.py"],
            "cwd": ".",
            "matches_contract": False,
            "extends_contract": False,
            "tests_run": 4,
            "workspace_sha256": "hash-1",
        }
    }
    reused = try_reuse_tester_gate(
        tmp_path, {"test_command": "pytest -q"}, scoped_record,
        workspace_sha256="hash-1", config=cfg, full_suite_required=False, all_packages=False,
    )
    assert reused is not None and reused.passed is True and reused.status == "reused_from_tester"
    # Hash đổi -> không reuse.
    assert try_reuse_tester_gate(
        tmp_path, {"test_command": "pytest -q"}, scoped_record,
        workspace_sha256="hash-2", config=cfg, full_suite_required=False, all_packages=False,
    ) is None
    # Yêu cầu full suite nhưng Tester chỉ chạy scoped -> không reuse.
    assert try_reuse_tester_gate(
        tmp_path, {"test_command": "pytest -q"}, scoped_record,
        workspace_sha256="hash-1", config=cfg, full_suite_required=True, all_packages=True,
    ) is None
    # Tester chạy full suite khớp hash -> reuse cả khi full_suite_required=True.
    full_record = {"last_passed_test": {**scoped_record["last_passed_test"], "extends_contract": True}}
    reused_full = try_reuse_tester_gate(
        tmp_path, {"test_command": "pytest -q"}, full_record,
        workspace_sha256="hash-1", config=cfg, full_suite_required=True, all_packages=True,
        initial_mas_subs={None},
    )
    assert reused_full is not None and reused_full.status == "reused_from_tester"
    # mode=always_full -> không bao giờ reuse.
    assert try_reuse_tester_gate(
        tmp_path, {"test_command": "pytest -q"}, full_record,
        workspace_sha256="hash-1", config=TaskGateConfig(mode="always_full"),
        full_suite_required=True, all_packages=True,
    ) is None
