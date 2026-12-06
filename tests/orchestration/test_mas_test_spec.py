"""Lệnh test của hợp đồng nạp sẵn cho harness, thư mục JUnit (Maven surefire) đọc được,
tách `&&`, wrapper Windows, và bật/tắt cắt bớt context theo từng lần chạy."""

import asyncio
import os
import sys
import time
from pathlib import Path

from raac.harness.layer3_execution.local_executor import LocalExecutionPolicy, LocalExecutor
from raac.orchestration import gate as gate_mod
from raac.orchestration.gate import mas_test_spec, parse_test_steps
from raac.orchestration.runner import run_single_task
from raac.ra.cli import RaArtifacts
from test_runner import _seed_approved_macro

COMPOSITE = "mvn -B -f backend/pom.xml test && npm --prefix frontend run test"
DETECTED = {"detected_at": "now", "platform": "test", "tools": {
    "python": [{"bin": "/py/bin", "executable": "/py/bin/python", "version": "3.12.1", "source": "PATH"}],
    "java": [], "maven": [], "gradle": [], "node": [], "npm": [], "git": [], "docker": []}}


async def fake_ra(workspace, task_id, **_kwargs):
    store = RaArtifacts(workspace)
    data = store.read_json("requirement_profile.json") or {"profiles": {}}
    data["profiles"][task_id] = {"task_id": task_id, "profile": [1, 1, 1, 1], "summary": "s", "inputs": {}}
    store.write_json("requirement_profile.json", data)


def test_single_step_is_direct_argv_with_maven_report_dir(tmp_path):
    spec = mas_test_spec({"test_command": "mvn -B -f backend/pom.xml test"}, tmp_path)
    assert spec == {"command": ["mvn", "-B", "-f", "backend/pom.xml", "test"], "cwd": ".", "env": {},
                    "report_path": "backend/target/surefire-reports"}
    assert mas_test_spec({"test_command": "pytest -q"}, tmp_path)["report_path"] is None
    assert mas_test_spec({"test_command": ""}, tmp_path) is None and mas_test_spec(None, tmp_path) is None


def test_and_steps_and_windows_wrapper(tmp_path, monkeypatch):
    monkeypatch.setattr(gate_mod.os, "name", "nt")
    steps = parse_test_steps(COMPOSITE, tmp_path)
    assert steps == [["mvn", "-B", "-f", "backend/pom.xml", "test"], ["npm", "--prefix", "frontend", "run", "test"]]
    spec = mas_test_spec({"test_command": COMPOSITE}, tmp_path)
    assert spec["command"] == ["cmd", "/c", COMPOSITE] and spec["report_path"] == "backend/target/surefire-reports"
    (tmp_path / "mvnw.cmd").write_text("@echo off\n", encoding="utf-8")
    wrapped_steps = parse_test_steps("./mvnw -B test && npm test", tmp_path)
    assert wrapped_steps[0][0].endswith("mvnw.cmd")
    wrapped = mas_test_spec({"test_command": "./mvnw -B test && npm test"}, tmp_path)
    assert wrapped["command"] == ["cmd", "/c", "mvnw.cmd -B test && npm test"]


def test_cd_steps_report_dir_windows_wrapper_and_target_filtering(tmp_path, monkeypatch):
    monkeypatch.setattr(gate_mod.os, "name", "nt")
    (tmp_path / "backend").mkdir()
    (tmp_path / "backend" / "mvnw.cmd").write_text("@echo off\n", encoding="utf-8")

    # Single executable step after cd -> chạy trực tiếp trong cwd="backend" và report_path tương đối theo cwd.
    single = mas_test_spec({"test_command": "cd backend && ./mvnw -B test"}, tmp_path)
    assert single["cwd"] == "backend"
    assert single["command"][0].endswith("mvnw.cmd")
    assert single["report_path"] == "target/surefire-reports"

    # Composite fullstack: khi T1 chỉ có target_paths ở backend và frontend chưa tồn tại -> lọc gọn chỉ chạy backend.
    fullstack = {"test_command": "cd backend && mvn test && cd ../frontend && npm test"}
    t1_spec = mas_test_spec(fullstack, tmp_path, target_paths=["backend/pom.xml", "backend/src/"])
    assert t1_spec == {
        "command": ["mvn", "test"],
        "cwd": "backend",
        "env": {},
        "report_path": "target/surefire-reports",
    }

    # Khi T2 có target_paths ở frontend (backend đã có) -> giữ đủ cả 2 bước.
    t2_spec = mas_test_spec(fullstack, tmp_path, target_paths=["frontend/package.json"])
    assert t2_spec["cwd"] == "."
    assert t2_spec["report_path"] == "backend/target/surefire-reports"
    assert t2_spec["command"][:2] == ["cmd", "/c"]
    assert "mvn test" in t2_spec["command"][2] and "npm test" in t2_spec["command"][2]


def test_local_test_runner_auto_detects_maven_and_gradle_junit_dirs(tmp_path):
    from raac.harness.layer3_execution.local_test_runner import default_junit_report_dir

    assert default_junit_report_dir(["mvn", "test"]) == "target/surefire-reports"
    assert default_junit_report_dir(["C:/tools/mvn.cmd", "-f", "backend/pom.xml", "test"]) == "backend/target/surefire-reports"
    assert default_junit_report_dir(["C:\\WINDOWS\\system32\\cmd.EXE", "/c", "mvnw.cmd", "-B", "test"]) == "target/surefire-reports"
    assert default_junit_report_dir([
        "C:\\WINDOWS\\system32\\cmd.exe", "/d", "/c",
        "cd backend && call mvnw.cmd -B test && cd .. && npm --prefix frontend test",
    ]) == "backend/target/surefire-reports"
    assert default_junit_report_dir(["cmd", "/c", "cd backend && mvnw.cmd -B test && cd ../frontend && npm test"]) == "backend/target/surefire-reports"
    assert default_junit_report_dir(["sh", "-c", "./mvnw -B -DreportsDirectory=target/custom test"]) == "target/custom"
    assert default_junit_report_dir(["./gradlew", "test"]) == "build/test-results/test"
    assert default_junit_report_dir(["gradle", "-p", "service", "test"]) == "service/build/test-results/test"
    assert default_junit_report_dir(["pytest", "-q"]) is None

    from raac.harness.layer3_execution.local_test_runner import (
        maven_text_report,
        parse_text_report,
        vitest_jest_text_report,
    )

    mvn_txt = "[INFO] Tests run: 6, Failures: 0, Errors: 0, Skipped: 0 -- in com.app.A\n[INFO] Results:\n[INFO] Tests run: 71, Failures: 0, Errors: 0, Skipped: 0\n"
    assert maven_text_report(mvn_txt) == {
        "tests_run": 71, "failed": 0, "skipped": 0, "expected_failures": 0, "test_cases": ["com.app.A"],
    }
    vitest_txt = " Test Files  5 passed (5)\n      Tests  25 passed (25)\n"
    assert vitest_jest_text_report(vitest_txt) == {
        "tests_run": 25, "failed": 0, "skipped": 0, "expected_failures": 0, "test_cases": ["<vitest suite>"],
    }
    vitest_fail = "      Tests  2 failed | 23 passed (25)\n"
    assert vitest_jest_text_report(vitest_fail)["failed"] == 2
    jest_txt = "Tests:       1 failed, 24 passed, 25 total\n"
    assert vitest_jest_text_report(jest_txt) == {
        "tests_run": 25, "failed": 1, "skipped": 0, "expected_failures": 0, "test_cases": ["<jest suite>"],
    }
    assert parse_text_report(mvn_txt)["tests_run"] == 71
    assert parse_text_report(vitest_txt)["tests_run"] == 25
    assert parse_text_report("random log line\n") is None

    # Giả lập wrapper mvnw.cmd tạo surefire-reports mà không truyền report_path -> LocalExecutor vẫn đọc đủ JUnit XML.
    backend = tmp_path / "backend"
    backend.mkdir()
    if os.name == "nt":
        wrapper = backend / "mvnw.cmd"
        wrapper.write_text(
            '@echo off\r\n'
            'if not exist "target\\surefire-reports" mkdir "target\\surefire-reports"\r\n'
            'echo ^<testsuite^>^<testcase classname="TaskApiTest" name="ok"/^>^<testcase classname="TaskApiTest" name="ok2"/^>^</testsuite^> > "target\\surefire-reports\\TEST-TaskApiTest.xml"\r\n',
            encoding="utf-8",
        )
        cmd = [str(wrapper), "test"]
        wrapped_cmd = ["cmd", "/c", "mvnw.cmd", "-B", "test"]
    else:
        wrapper = backend / "mvnw"
        wrapper.write_text(
            '#!/bin/sh\nmkdir -p target/surefire-reports\n'
            'printf \'<testsuite><testcase classname="TaskApiTest" name="ok"/><testcase classname="TaskApiTest" name="ok2"/></testsuite>\' > target/surefire-reports/TEST-TaskApiTest.xml\n',
            encoding="utf-8",
        )
        wrapper.chmod(0o755)
        cmd = [str(wrapper), "test"]
        wrapped_cmd = ["sh", "-c", "./mvnw -B test"]
    executor = LocalExecutor(LocalExecutionPolicy(timeout_seconds=60.0))
    report = asyncio.run(executor.run_tests(tmp_path, command=cmd, cwd="backend"))
    assert report["status"] == "passed"
    assert report["tests_run"] == 2 and report["failed"] == 0
    assert report["test_cases"] == ["TaskApiTest.ok", "TaskApiTest.ok2"]

    # Bọc qua cmd /c (hoặc sh -c) không truyền report_path -> vẫn tự nhận diện target/surefire-reports.
    wrapped_report = asyncio.run(executor.run_tests(tmp_path, command=wrapped_cmd, cwd="backend"))
    assert wrapped_report["status"] == "passed" and wrapped_report["tests_run"] == 2

    # Khi model đoán sai report_path (vd. target/sr/missing.xml) nhưng Maven vừa ghi XML ở thư mục chuẩn -> fallback vẫn đọc được.
    fallback_report = asyncio.run(executor.run_tests(
        tmp_path, command=wrapped_cmd, cwd="backend", report_path="target/sr/TEST-Missing.xml",
    ))
    assert fallback_report["status"] == "passed" and fallback_report["tests_run"] == 2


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
    assert sorted(report["test_cases"]) == ["A.ok", "B.bad", "B.ok"]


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
    from raac.pre_executor.artifacts import Artifacts
    contract = (Artifacts(tmp_path).read_json("tasks.json") or {}).get("global_runtime_contract")
    assert seen["context_enabled"] is False
    assert seen["test_spec"] == mas_test_spec(contract, Path(tmp_path))
