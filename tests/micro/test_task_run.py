"""raac.micro: dựng requirement từ task, gọi MAS (giả), Task Gate, progress.json, CLI."""

import asyncio
import hashlib
import json
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "pre_executor"))
from pe_helpers import BA_SPEC, pm_output, sa_output  # noqa: E402

from raac.micro import cli  # noqa: E402
from raac.micro.requirement import render_requirement  # noqa: E402
from raac.micro.task_run import MicroArtifacts, MicroError, files_changed, run_task  # noqa: E402
from raac.pre_executor.artifacts import Artifacts  # noqa: E402
from raac.pre_executor.contracts import (BusinessAnalystOutput, ProjectManagerOutput,  # noqa: E402
                                         SolutionArchitectureOutput)
from raac.pre_executor.flows.project_manager import hydrate  # noqa: E402

def make_plan() -> dict:
    """tasks.json như flow project_manager ghi: đầu ra đã qua schema rồi hydrate (context_slice, execution_order)."""
    return hydrate(ProjectManagerOutput.model_validate(pm_output()).model_dump(),
                   BusinessAnalystOutput.model_validate(BA_SPEC).model_dump(),
                   SolutionArchitectureOutput.model_validate(sa_output()).model_dump(), "greenfield")


DIFF = "--- /dev/null\n+++ b/src/shop/cart/api.py\n@@ -0,0 +1 @@\n+x\n--- a/old.py\n+++ /dev/null\n"


def workspace(tmp_path, approved=True) -> Path:
    ws = tmp_path / "ws"
    sources = Artifacts(ws)
    plan = make_plan()
    sources.write_json("tasks.json", plan)
    if approved:
        digest = hashlib.sha256(sources.path("tasks.json").read_bytes()).hexdigest()
        sources.write_json("approvals.json", {"project_manager": {"sha256": digest, "approved_at": "now"}})
    return ws


class FakeMas:
    def __init__(self, verdict="PASS", diff=DIFF):
        self.verdict, self.diff, self.calls = verdict, diff, []

    async def __call__(self, ws, requirement, level):
        self.calls.append((ws, requirement, level))
        return {"run_id": f"chain-{len(self.calls)}", "status": "completed", "verdict": self.verdict,
                "stop_reason": None, "diff": self.diff, "usage": {"prompt_tokens": 100, "completion_tokens": 10}}


DETECTED = {"detected_at": "now", "platform": "test", "tools": {
    "python": [{"bin": "/py/bin", "executable": "/py/bin/python", "version": "3.12.1", "source": "PATH"}],
    "java": [], "maven": [], "gradle": [], "node": [], "npm": [], "git": [], "docker": []}}


def passing_tests(ws, command, timeout, env=None):
    passing_tests.env = env
    return {"command": command, "exit_code": 0, "passed": True, "output_tail": "ok"}


def failing_tests(ws, command, timeout, env=None):
    return {"command": command, "exit_code": 1, "passed": False, "output_tail": "1 failed"}


def run(ws, task_id, level="L2", mas=None, **kwargs):
    kwargs.setdefault("test_runner", passing_tests)
    kwargs.setdefault("detect", lambda: DETECTED)
    return asyncio.run(run_task(ws, task_id, level, mas=mas or FakeMas(), **kwargs))


def progress(ws):
    return MicroArtifacts(ws).read_json("progress.json")["tasks"]


# ---------------------------------------------------------------- requirement

def test_requirement_has_goal_only_the_tasks_acceptance_criteria_contracts_and_test_command():
    plan = make_plan()
    task = next(t for t in plan["tasks"] if t["id"] == "T2")
    task = {**task, "acceptance_criteria_ids": ["FR-1.AC1", "FR-2.AC1"]}  # bỏ FR-1.AC2: thuộc task khác
    text = render_requirement(task, plan, [{"id": "T1", "title": "Khung", "level": "L1", "files_changed": ["a.py"]}])
    assert text.startswith("# T2: Task T2") and "mục tiêu T2" in text
    assert "**FR-1.AC1**: Given bối cảnh FR-1.AC1" in text and "**FR-1.AC2**" not in text
    assert "Không làm trong task này (thuộc task khác): FR-1.AC2" in text
    assert "## Hợp đồng kiến trúc (không được tự ý đổi)" in text and "API-1 · POST /cart/items" in text
    assert "MOD-2 · cart" in text and "CON-1" in text  # ràng buộc architecture dùng chung
    assert "`python -m pytest -q` ở thư mục gốc phải chạy qua" in text
    assert "giới hạn 10 món áp dụng mỗi giỏ" in text  # open_assumptions của task
    assert "- T1 (Khung): đã xong ở L1, file đã đổi: `a.py`" in text


def test_files_changed_reads_added_modified_and_deleted_paths():
    assert files_changed(DIFF) == ["src/shop/cart/api.py", "old.py"] and files_changed(None) == []


# ---------------------------------------------------------------- run_task

def test_passing_task_is_recorded_with_requirement_files_and_gate(tmp_path):
    ws = workspace(tmp_path)
    mas = FakeMas()
    result = run(ws, "T1", "L1", mas=mas)
    assert result["passed"] and mas.calls[0][2] == "L1" and mas.calls[0][0] == ws.resolve()
    assert (ws / ".raac/micro/T1/requirement.md").read_text(encoding="utf-8") == mas.calls[0][1]
    entry = progress(ws)["T1"]
    assert entry["status"] == "passed" and entry["level"] == "L1" and entry["run_id"] == "chain-1"
    assert entry["files_changed"] == ["src/shop/cart/api.py", "old.py"]
    attempt = entry["attempts"][0]
    assert attempt["gate"]["passed"] and attempt["gate"]["command"] == "python -m pytest -q"
    assert attempt["usage"]["prompt_tokens"] == 100 and attempt["toolchain"] == {"python": "3.12.1"}
    toolchain = MicroArtifacts(ws).read_json("toolchain.json")
    assert toolchain["path_prepend"] == ["/py/bin"] and toolchain["commands"]["test_command"] == "python -m pytest -q"
    assert "## Môi trường trên máy này" in mas.calls[0][1] and "`/py/bin`" in mas.calls[0][1]
    assert "KHÔNG chạy bộ test" in mas.calls[0][1] and '"PATH": "/py/bin' in mas.calls[0][1]
    assert '"python --version"' in mas.calls[0][1] or "python --version" in mas.calls[0][1]
    assert passing_tests.env["PATH"].startswith("/py/bin")  # Task Gate chạy với PATH đã dò


def test_dependencies_must_pass_first_unless_forced(tmp_path):
    ws = workspace(tmp_path)
    with pytest.raises(MicroError, match="T2 phụ thuộc T1 chưa passed"):
        run(ws, "T2")
    result = run(ws, "T2", force=True)
    assert result["attempt"]["forced_with_pending"] == ["T1"]


def test_handoff_of_passed_dependency_goes_into_the_next_requirement(tmp_path):
    ws = workspace(tmp_path)
    run(ws, "T1", "L1")
    mas = FakeMas()
    run(ws, "T2", mas=mas)
    assert "## Bàn giao từ task trước" in mas.calls[0][1] and "`src/shop/cart/api.py`" in mas.calls[0][1]


def test_gate_failure_or_mas_failure_marks_the_task_failed_and_keeps_attempts(tmp_path):
    ws = workspace(tmp_path)
    assert not run(ws, "T1", test_runner=failing_tests)["passed"]
    result = run(ws, "T1", "L3", mas=FakeMas(verdict="FAIL"))
    assert not result["passed"] and result["attempt"]["gate"] == {"skipped": "MAS không PASS"}
    entry = progress(ws)["T1"]
    assert entry["status"] == "failed" and [a["level"] for a in entry["attempts"]] == ["L2", "L3"]
    assert entry["attempts"][0]["gate"]["output_tail"] == "1 failed"
    assert run(ws, "T1", "L3")["passed"] and progress(ws)["T1"]["status"] == "passed"  # chạy lại thì cập nhật


def test_no_gate_skips_the_test_command(tmp_path):
    result = run(workspace(tmp_path), "T1", gate=False, test_runner=failing_tests)
    assert result["passed"] and result["attempt"]["gate"] == {"skipped": "tắt bằng --no-gate"}


def test_unapproved_or_edited_plan_and_unknown_task_are_rejected(tmp_path):
    with pytest.raises(MicroError, match="project_manager: draft"):
        run(workspace(tmp_path, approved=False), "T1")
    ws = workspace(tmp_path / "b")
    path = ws / ".raac/pre_executor/tasks.json"
    path.write_text(path.read_text(encoding="utf-8").replace("Task T1", "Task một"), encoding="utf-8")
    with pytest.raises(MicroError, match="project_manager: stale"):
        run(ws, "T1")
    with pytest.raises(MicroError, match="Không có task T9"):
        run(workspace(tmp_path / "c"), "T9")
    with pytest.raises(MicroError, match="Level phải là"):
        run(workspace(tmp_path / "d"), "T1", "L4")


# ---------------------------------------------------------------- CLI

def test_cli_run_and_status(tmp_path, capsys):
    ws = workspace(tmp_path)
    original = cli.run_task

    async def with_passing_tests(*args, **kwargs):
        return await original(*args, **kwargs, test_runner=passing_tests)

    cli.run_task = with_passing_tests
    try:
        assert cli.main(["run", "--workspace", str(ws), "--task", "T1", "--level", "L1"], mas=FakeMas()) == 0
        out = capsys.readouterr().out
        assert "T1: PASSED ở L1" in out and "Task Gate: `python -m pytest -q` qua (mã 0)" in out
        assert cli.main(["run", "--workspace", str(ws), "--task", "T2", "--level", "L2"],
                        mas=FakeMas(verdict="FAIL")) == 1
        assert "T2: FAILED ở L2" in capsys.readouterr().out
        assert cli.main(["run", "--workspace", str(ws), "--task", "T4", "--level", "L2"], mas=FakeMas()) == 2
        assert "T4 phụ thuộc T3 chưa passed" in capsys.readouterr().err
    finally:
        cli.run_task = original
    assert cli.main(["status", "--workspace", str(ws)]) == 0
    lines = capsys.readouterr().out.splitlines()
    assert lines[0].split()[:2] == ["T1", "passed"] and lines[1].split()[:2] == ["T2", "failed"]
    assert lines[2].split()[:2] == ["T3", "pending"] and json.dumps(progress(ws))
