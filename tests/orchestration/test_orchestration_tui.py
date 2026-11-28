import asyncio
from pathlib import Path

import pytest

pytest.importorskip("textual")

from test_runner import _seed_approved_macro
from textual.widgets import DataTable, Select

from raac.harness.layer1_lifecycle import ApprovalDecision
from raac.orchestration.gate import TaskGateResult
from raac.orchestration.store import OrchestrationArtifacts
from raac.orchestration.tui import ApprovalModal, OrchestrationApp, TaskFailureModal
from raac.pre_executor import gate as macro_gate
from raac.pre_executor.tui import DraftScreen, MessageScreen
from raac.ra.cli import RaArtifacts


async def _wait_for_screen(pilot, screen_type, tries=80):
    for _ in range(tries):
        await pilot.pause()
        if isinstance(pilot.app.screen, screen_type):
            return pilot.app.screen
    raise AssertionError(f"{screen_type.__name__} did not appear (current: {type(pilot.app.screen).__name__})")


def test_tui_transitions_from_macro_approval_directly_into_micro_dashboard(tmp_path: Path):
    artifacts = _seed_approved_macro(tmp_path)
    macro_gate.invalidate_from(artifacts, "project_manager")

    async def fake_ra(workspace, task_id, **kwargs):
        store = RaArtifacts(workspace)
        data = store.read_json("requirement_profile.json") or {"profiles": {}}
        data["profiles"][task_id] = {"task_id": task_id, "profile": [1, 1, 1, 1], "summary": "Simple", "inputs": {}}
        store.write_json("requirement_profile.json", data)
        return {"status": "done", "profile": [1, 1, 1, 1]}

    async def fake_mas(workspace, requirement, topology="chain", approval_handler=None, *, level="L3", **kwargs):
        return {"run_id": "chain-ok", "status": "completed", "verdict": "PASS", "diff": "", "usage": {}}

    async def fake_gate(workspace, runtime_contract, **kwargs):
        return TaskGateResult(passed=True, command=["pytest"], exit_code=0, status="completed", summary="ok")

    app = OrchestrationApp(tmp_path, run_ra=fake_ra, run_mas=fake_mas, run_gate=fake_gate, auto_start_micro=True)

    async def scenario():
        async with app.run_test() as pilot:
            await _wait_for_screen(pilot, DraftScreen)
            await pilot.click("#approve")
            done_macro = await _wait_for_screen(pilot, MessageScreen)
            assert "project_manager" in done_macro.message.lower() or "kế hoạch" in done_macro.message.lower()
            await pilot.click("#next")
            for _ in range(60):
                await pilot.pause()
                state = OrchestrationArtifacts(tmp_path).load_state()
                if state and all(r.status == "passed" for r in state.tasks.values()):
                    break
            table = app.query_one("#tasks", DataTable)
            assert table.row_count == 2

    asyncio.run(scenario())
    state = OrchestrationArtifacts(tmp_path).load_state()
    assert state.tasks["T1"].status == "passed" and state.tasks["T2"].status == "passed"


def test_tui_opens_micro_directly_handles_failure_modal_manual_l3_retry_and_approval(tmp_path: Path):
    _seed_approved_macro(tmp_path)
    levels_seen = []

    async def fake_ra(workspace, task_id, **kwargs):
        store = RaArtifacts(workspace)
        data = store.read_json("requirement_profile.json") or {"profiles": {}}
        data["profiles"][task_id] = {"task_id": task_id, "profile": [1, 1, 1, 1], "summary": "Simple", "inputs": {}}
        store.write_json("requirement_profile.json", data)
        return {"status": "done", "profile": [1, 1, 1, 1]}

    async def fake_mas(workspace, requirement, topology="chain", approval_handler=None, *, level="L3", **kwargs):
        levels_seen.append((level, topology))
        if len(levels_seen) == 1:
            decision = await approval_handler({
                "invocation_id": "inv-1", "revision": 1, "operation_id": "op-1",
                "arguments_hash": "hash-1", "role": "Coder", "tool": "run_tests", "arguments": {"command": ["pytest"]},
            })
            assert isinstance(decision, ApprovalDecision) and decision.approve is True
            return {
                "run_id": "chain-fail", "status": "rejected", "verdict": "REJECT",
                "stop_reason": "tests_failed", "diff": "", "usage": {},
            }
        return {"run_id": f"chain-{len(levels_seen)}", "status": "completed", "verdict": "PASS", "diff": "", "usage": {}}

    async def fake_gate(workspace, runtime_contract, **kwargs):
        return TaskGateResult(passed=True, command=["pytest"], exit_code=0, status="completed", summary="ok")

    app = OrchestrationApp(tmp_path, run_ra=fake_ra, run_mas=fake_mas, run_gate=fake_gate)

    async def scenario():
        async with app.run_test() as pilot:
            await pilot.pause()
            assert app.phase == "micro"
            assert app.query_one("#approval-mode", Select).value == "manual"
            await pilot.click("#run-micro")
            await _wait_for_screen(pilot, ApprovalModal)
            await pilot.click("#approve")
            await _wait_for_screen(pilot, TaskFailureModal)
            await pilot.click("#retry-l3")
            for _ in range(80):
                await pilot.pause()
                state = OrchestrationArtifacts(tmp_path).load_state()
                if state and state.tasks["T1"].status == "passed" and state.tasks["T2"].status == "passed":
                    break

    asyncio.run(scenario())
    assert levels_seen == [("L1", "chain"), ("L3", "star"), ("L1", "chain")]


def test_tui_escapes_rich_markup_in_errors_and_surfaces_worker_errors(tmp_path: Path):
    from textual.widgets import Static

    artifacts = _seed_approved_macro(tmp_path)

    async def fake_ra(workspace, task_id, **kwargs):
        store = RaArtifacts(workspace)
        data = store.read_json("requirement_profile.json") or {"profiles": {}}
        data["profiles"][task_id] = {"task_id": task_id, "profile": [1, 1, 1, 1], "summary": "Simple", "inputs": {}}
        store.write_json("requirement_profile.json", data)
        return {"status": "done", "profile": [1, 1, 1, 1]}

    async def failing_mas(workspace, requirement, topology="chain", approval_handler=None, *, level="L3", **kwargs):
        return {
            "run_id": "chain-bad", "status": "aborted", "verdict": "REJECT",
            "stop_reason": "[Errno 2] bad [/red] bracket", "diff": "", "usage": {},
        }

    async def ok_gate(workspace, runtime_contract, **kwargs):
        return TaskGateResult(passed=True, command=["pytest"], exit_code=0, status="completed", summary="ok")

    app = OrchestrationApp(tmp_path, run_ra=fake_ra, run_mas=failing_mas, run_gate=ok_gate)

    async def scenario_markup():
        async with app.run_test() as pilot:
            await pilot.pause()
            # Trigger failure with [/red] in stop_reason (must NOT raise MarkupError)
            await pilot.click("#run-micro")
            modal = await _wait_for_screen(pilot, TaskFailureModal)
            await pilot.click("#stop")
            await pilot.pause()
            assert modal.task_id == "T1"
            app.query_one("#tasks", DataTable).action_select_cursor()
            await pilot.pause()
            detail_text = str(app.query_one("#task-detail", Static).render())
            assert "[failed]" in detail_text

    asyncio.run(scenario_markup())

    # Now mutate tasks.json so resume raises OrchestrationStateError; worker must show MessageScreen
    data = artifacts.read_json("tasks.json")
    data["summary"] = "mutated"
    artifacts.write_json("tasks.json", data)
    macro_gate.approve(artifacts, "project_manager")

    app2 = OrchestrationApp(tmp_path, run_ra=fake_ra, run_mas=failing_mas, run_gate=ok_gate)

    async def scenario_worker_error():
        async with app2.run_test() as pilot:
            await pilot.pause()
            await pilot.click("#run-micro")
            err_modal = await _wait_for_screen(pilot, MessageScreen)
            assert "reset" in err_modal.message.lower()
            await pilot.click("#close")

    asyncio.run(scenario_worker_error())
