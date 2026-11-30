"""Lệnh test của hợp đồng nạp sẵn cho harness (thay role Environment), thư mục JUnit (Maven surefire) đọc được,
và bật/tắt cắt bớt context theo từng lần chạy."""

import asyncio
import os
import sys
import time
from pathlib import Path

from raac.harness.layer3_execution.local_executor import LocalExecutionPolicy, LocalExecutor
from raac.orchestration import gate as gate_mod
from raac.orchestration.gate import mas_test_spec
from raac.orchestration.runner import run_single_task
from test_env_toolchain import DETECTED, fake_ra
from test_runner import _seed_approved_macro

COMPOSITE = "mvn -B -f backend/pom.xml test && npm --prefix frontend run test"


def test_single_step_is_direct_argv_with_maven_report_dir(tmp_path):
    spec = mas_test_spec({"test_command": "mvn -B -f backend/pom.xml test"}, tmp_path)
    assert spec == {"command": ["mvn", "-B", "-f", "backend/pom.xml", "test"], "cwd": ".", "env": {},
                    "report_path": "backend/target/surefire-reports"}
    assert mas_test_spec({"test_command": "pytest -q"}, tmp_path)["report_path"] is None
    assert mas_test_spec({"test_command": ""}, tmp_path) is None and mas_test_spec(None, tmp_path) is None


def test_and_steps_go_through_the_shell_with_tool_names_not_paths(tmp_path, monkeypatch):
    monkeypatch.setattr(gate_mod.os, "name", "nt")
    spec = mas_test_spec({"test_command": COMPOSITE}, tmp_path)
    assert spec["command"] == ["cmd", "/c", COMPOSITE] and spec["report_path"] == "backend/target/surefire-reports"
    (tmp_path / "mvnw.cmd").write_text("@echo off\n", encoding="utf-8")
    wrapped = mas_test_spec({"test_command": "./mvnw -B test && npm test"}, tmp_path)
    assert wrapped["command"] == ["cmd", "/c", "mvnw.cmd -B test && npm test"]  # tương đối, không đường dẫn có dấu cách
    if sys.platform != "win32":  # Path chỉ đổi được hệ khi chạy thật trên POSIX
        monkeypatch.setattr(gate_mod.os, "name", "posix")
        assert mas_test_spec({"test_command": COMPOSITE}, tmp_path)["command"] == ["sh", "-c", COMPOSITE]


WRITE_REPORTS = r"""
import pathlib, sys
d = pathlib.Path("reports"); d.mkdir(exist_ok=True)
case = '<testcase classname="{c}" name="{n}">{body}</testcase>'
def suite(name, cases):
    (d / f"TEST-{name}.xml").write_text('<testsuite>' + ''.join(cases) + '</testsuite>', encoding="utf-8")
suite("A", [case.format(c="A", n="ok", body="")])
suite("B", [case.format(c="B", n="ok", body=""), case.format(c="B", n="bad", body='<failure message="boom"/>')])
sys.exit(1)
"""


def test_harness_reads_a_junit_directory_and_ignores_stale_reports(tmp_path):
    stale = tmp_path / "reports" / "TEST-Old.xml"
    stale.parent.mkdir()
    stale.write_text('<testsuite><testcase classname="Old" name="x"/></testsuite>', encoding="utf-8")
    old = time.time() - 3600
    os.utime(stale, (old, old))
    (tmp_path / "write_reports.py").write_text(WRITE_REPORTS, encoding="utf-8")
    executor = LocalExecutor(LocalExecutionPolicy(timeout_seconds=60.0))
    report = asyncio.run(executor.run_tests(tmp_path, command=[sys.executable, "write_reports.py"],
                                            report_path="reports"))
    assert report["status"] == "failed" and report["tests_run"] == 3 and report["failed"] == 1
    assert sorted(report["test_cases"]) == ["A.ok", "B.bad", "B.ok"]  # TEST-Old.xml cũ không bị đếm


def test_runner_passes_contract_test_spec_and_context_switch_to_mas(tmp_path):
    _seed_approved_macro(tmp_path)
    seen = {}

    async def fake_mas(workspace, requirement, **kwargs):
        seen.update(kwargs)
        return {"run_id": "chain-1", "status": "completed", "verdict": "PASS", "diff": "", "usage": {}}

    async def fake_gate(workspace, runtime_contract, **kwargs):
        return gate_mod.TaskGateResult(passed=True, command=["x"], exit_code=0, status="completed", summary="ok")
    asyncio.run(run_single_task(tmp_path, "T1", run_ra=fake_ra, run_mas=fake_mas, run_gate=fake_gate,
                                detect=lambda: DETECTED, context_compaction=False))
    contract = OrchestrationContract(tmp_path)
    assert seen["context_enabled"] is False
    assert seen["test_spec"] == mas_test_spec(contract, Path(tmp_path))


def OrchestrationContract(workspace):
    from raac.pre_executor.artifacts import Artifacts

    return (Artifacts(workspace).read_json("tasks.json") or {}).get("global_runtime_contract")
