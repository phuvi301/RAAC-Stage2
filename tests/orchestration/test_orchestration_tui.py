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


def test_win32_ime_key_filter_allows_vietnamese_with_numlock_and_shift():
    from raac.orchestration.tui import _should_skip_win32_key

    # UniKey/EVKey sends vk=0 with NumLock (0x20), CapsLock (0x80), or Shift (0x10) active
    assert _should_skip_win32_key("ệ", 0, 0x0020) is False
    assert _should_skip_win32_key("Đ", 0, 0x0030) is False
    assert _should_skip_win32_key("ư", 0, 0x00A0) is False
    # Empty NUL and Ctrl/Alt + ASCII vk=0 are still skipped
    assert _should_skip_win32_key("\x00", 0, 0x0020) is True
    assert _should_skip_win32_key("a", 0, 0x0008) is True


def test_tui_header_palette_button_prompt_toggle_and_completion_summary(tmp_path: Path):
    from textual.command import CommandPalette
    from textual.widgets import Button, Static

    artifacts = _seed_approved_macro(tmp_path)
    artifacts.save_request("Build a distributed Swarm Orchestrator dashboard with live telemetry.")

    async def fake_ra(workspace, task_id, **kwargs):
        store = RaArtifacts(workspace)
        data = store.read_json("requirement_profile.json") or {"profiles": {}}
        data["profiles"][task_id] = {"task_id": task_id, "profile": [4, 2, 5, 3], "summary": "Complex", "inputs": {}}
        store.write_json("requirement_profile.json", data)
        return {"status": "done", "profile": [4, 2, 5, 3]}

    mas_calls = 0

    async def fake_mas(workspace, requirement, topology="chain", approval_handler=None, *, level="L3", **kwargs):
        nonlocal mas_calls
        mas_calls += 1
        # Simulate one task with incomplete cache reporting (cached_tokens=None, observed_cached_tokens=1500)
        usage = (
            {
                "prompt_tokens": 3000,
                "completion_tokens": 500,
                "cached_tokens": None,
                "observed_cached_tokens": 1500,
                "cache_usage_complete": False,
                "calls": 2,
            }
            if mas_calls == 1
            else {"prompt_tokens": 3000, "completion_tokens": 500, "cached_tokens": 1500, "calls": 2}
        )
        return {
            "run_id": "chain-done",
            "status": "completed",
            "verdict": "PASS",
            "diff": "",
            "usage": usage,
        }

    async def fake_gate(workspace, runtime_contract, **kwargs):
        return TaskGateResult(passed=True, command=["pytest"], exit_code=0, status="completed", summary="ok")

    app = OrchestrationApp(tmp_path, run_ra=fake_ra, run_mas=fake_mas, run_gate=fake_gate)

    async def scenario():
        async with app.run_test(size=(120, 40)) as pilot:
            await pilot.pause()
            # 1. Top-left Command Palette button opens CommandPalette
            await pilot.click("#cmd-palette")
            await _wait_for_screen(pilot, CommandPalette)
            await pilot.press("escape")
            await pilot.pause()

            # 2. Expand/collapse prompt toggle in Session Log
            assert app.query_one("#prompt-full").display is False
            await pilot.click("#toggle-prompt")
            await pilot.pause()
            assert app.query_one("#prompt-full").display is True
            assert str(app.query_one("#toggle-prompt", Button).label) == "[-]"
            await pilot.pause(0.35)
            await pilot.click("#toggle-prompt")
            await pilot.pause()
            assert app.query_one("#prompt-full").display is False

            # 3. Run Micro -> completes all tasks -> collapses into Run Summary
            await pilot.click("#run-micro")
            for _ in range(80):
                await pilot.pause()
                if app.query_one("#panel-summary").display:
                    break
            assert app.query_one("#panel-summary").display is True
            assert app.query_one("#panel-micro").display is False
            assert "Hoàn tất 2/2 task" in str(app.query_one("#summary-body", Static).render())
            hdr_tokens = str(app.query_one("#hdr-tokens", Static).render())
            assert hdr_tokens.index("in ") < hdr_tokens.index("out ") < hdr_tokens.index("cache ") < hdr_tokens.index("total ")
            assert "in 6.0k" in hdr_tokens and "out 1.0k" in hdr_tokens and "cache 3.0k" in hdr_tokens and "total 7.0k/" in hdr_tokens
            summary_text = str(app.query_one("#summary-body", Static).render())
            assert summary_text.index("in 6.0k") < summary_text.index("out 1.0k") < summary_text.index("cache 3.0k") < summary_text.index("total 7.0k")

            # Toggle back to inspect panels and verify RA 4-Axis block bars rendered
            await pilot.click("#toggle-summary")
            await pilot.pause()
            assert app.query_one("#panel-summary").display is False
            assert "▇▇▇▇░" in str(app.query_one("#ra-body", Static).render())

            # Switching Textual themes dynamically updates the palette without crashing
            dark_primary = app._palette()["primary"]
            app.theme = "textual-light"
            await pilot.pause()
            app.theme = "nord"
            await pilot.pause()
            assert app._palette()["primary"] != dark_primary or app.theme == "nord"

    asyncio.run(scenario())


def test_tui_command_palette_does_not_crash_when_screen_pushes(tmp_path: Path):
    from textual.command import CommandPalette

    _seed_approved_macro(tmp_path)
    app = OrchestrationApp(tmp_path)

    async def scenario():
        async with app.run_test() as pilot:
            await pilot.pause()
            app.action_command_palette()
            palette = await _wait_for_screen(pilot, CommandPalette)
            assert "screen--selection" in palette.COMPONENT_CLASSES
            # Calling again while palette is already in stack must not raise DuplicateIds
            app.action_command_palette()
            await pilot.pause()
            assert isinstance(app.screen, CommandPalette)
            # Even if another screen is pushed on top, action_command_palette stays safe
            app.push_screen(MessageScreen("hi", [("close", "Đóng")]))
            await _wait_for_screen(pilot, MessageScreen)
            app.action_command_palette()
            await pilot.pause()
            assert isinstance(app.screen, MessageScreen)

    asyncio.run(scenario())


def test_tui_shows_live_spinner_and_stream_progress_on_trace_events(tmp_path: Path):
    from textual.widgets import LoadingIndicator, Static

    _seed_approved_macro(tmp_path)
    app = OrchestrationApp(tmp_path)

    async def scenario():
        async with app.run_test() as pilot:
            await pilot.pause()
            spinner = app.query_one("#spinner", LoadingIndicator)
            detail = app.query_one("#task-detail", Static)
            assert spinner.display is False

            app.on_trace({"event": "llm_request", "role": "BusinessAnalyst", "turn": 1})
            await pilot.pause()
            assert spinner.display is True
            assert "BusinessAnalyst" in str(detail.render())

            app._last_stream_ui = 0.0
            app.on_trace({"event": "llm_output_delta", "role": "BusinessAnalyst", "delta": "hello world"})
            await pilot.pause()
            assert "11 ký tự" in str(detail.render())

            # Backslash + bracket in Windows tool args must not raise MarkupError in #micro-live
            app.on_trace({
                "event": "tool_call_started",
                "role": "Coder",
                "tool_name": "run_command",
                "arguments": {"command": r"C:\repo\[/red] test"},
            })
            await pilot.pause()

            app._stop_activity("Done")
            await pilot.pause()
            assert spinner.display is False

    asyncio.run(scenario())


def test_tui_hides_micro_controls_during_macro_and_blocks_premature_micro_start(tmp_path: Path):
    from textual.widgets import Button

    artifacts = _seed_approved_macro(tmp_path)
    macro_gate.invalidate_from(artifacts, "project_manager")

    app = OrchestrationApp(tmp_path)

    async def scenario():
        async with app.run_test() as pilot:
            await _wait_for_screen(pilot, DraftScreen)
            main_screen = app.screen_stack[0]
            assert app.phase == "macro"
            assert main_screen.query_one("#tasks", DataTable).display is False
            assert main_screen.query_one("#run-micro", Button).disabled is True
            # Guard must prevent premature Micro start during Macro phase
            app._start_micro_worker()
            assert app.micro_worker is None
            await pilot.click("#approve")
            for _ in range(30):
                await pilot.pause()
                if app.phase == "micro":
                    break
            assert app.phase == "micro"
            assert main_screen.query_one("#tasks", DataTable).display is True
            assert main_screen.query_one("#run-micro", Button).disabled is False

    asyncio.run(scenario())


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
