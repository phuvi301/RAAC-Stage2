import json

import pytest
from test_lifecycle_loop import make_runner, request, tool

from raac.common.errors import AgentExecutionError
from raac.harness.layer3_execution.tool_orchestrator import RunCommand, RunTests


def report(covered, *, failure_scope="none", notes=()):
    # stdout_counts is optional and normalized to None when the Tester omits it.
    return {"covered_ac_ids": covered, "failure_scope": failure_scope, "notes": list(notes), "stdout_counts": None}


def handoff_request():
    return request() | {"artifacts": {"patch_hash": "fixture", "ac_catalog": {"AC1": "first", "AC2": "second"}}}


@pytest.mark.asyncio
@pytest.mark.parametrize("status", ["passed", "failed"])
async def test_tester_valid_subset_or_failed_suite_hands_off_without_looping(tmp_path, status):
    replies = [{"content": json.dumps(report(["AC1"]))}]
    runner, client, seen = make_runner(tmp_path, replies)
    workspace = runner.tools.workspace
    workspace.test_spec = {"command": ["python", "-m", "unittest"], "cwd": ".", "env": {}}
    executions = []

    async def execute(*args, **kwargs):
        executions.append(kwargs)
        return {"status": status, "tests_run": 1, "failed": int(status == "failed"),
                "test_cases": ["suite"], "summary": "observed"}

    workspace.executor.run_tests = execute
    try:
        result = await runner("Tester", handoff_request())
        assert result.runtime["status"] == status
        assert result.output == report(["AC1"])
        assert len(seen) == len(executions) == 1
    finally:
        await client.aclose()


@pytest.mark.asyncio
async def test_tester_unknown_ac_id_triggers_single_repair(tmp_path):
    replies = [{"content": json.dumps(report(["AC1", "AC99"]))}, {"content": json.dumps(report(["AC1", "AC2"]))}]
    runner, client, seen = make_runner(tmp_path, replies)
    workspace = runner.tools.workspace
    workspace.test_spec = {"command": ["python", "-m", "unittest"], "cwd": ".", "env": {}}
    executions = []

    async def execute(*args, **kwargs):
        executions.append(kwargs)
        return {"status": "passed", "tests_run": 1, "failed": 0, "test_cases": ["suite"], "summary": "observed"}

    workspace.executor.run_tests = execute
    try:
        result = await runner("Tester", handoff_request())
        assert len(seen) == 2
        assert len(executions) == 1
        assert "unknown IDs" in seen[1]["messages"][-1]["content"]
        assert result.output == report(["AC1", "AC2"])
        assert runner.checkpoints.latest_run("run-one")["output_recoveries"] == 1
    finally:
        await client.aclose()


@pytest.mark.asyncio
async def test_tester_reuses_fresh_run_tests_when_no_edits_follow(tmp_path):
    replies = [
        {"tool_calls": [tool("run_tests", {"command": ["node", "--test"]})]},
        {"content": json.dumps(report(["AC1", "AC2"]))},
    ]
    runner, client, seen = make_runner(tmp_path, replies)
    executions = []

    async def execute(*args, **kwargs):
        executions.append(kwargs)
        return {"status": "passed", "tests_run": 2, "failed": 0, "test_cases": ["suite"], "summary": "observed"}

    runner.tools.workspace.executor.run_tests = execute
    try:
        result = await runner("Tester", handoff_request())
        assert len(seen) == 2
        assert len(executions) == 1
        assert result.runtime["status"] == "passed"
        assert result.runtime["tests_run"] == 2
    finally:
        await client.aclose()


@pytest.mark.asyncio
async def test_tester_reruns_tests_at_finalize_when_test_file_edited_after_run_tests(tmp_path):
    replies = [
        {"tool_calls": [tool("run_tests", {"command": ["node", "--test"]}, "run-1")]},
        {"tool_calls": [tool("edit_file", {"path": "test_extra.py", "content": "def test_ok():\n    assert True\n"}, "edit-1")]},
        {"content": json.dumps(report(["AC1", "AC2"]))},
    ]
    runner, client, seen = make_runner(tmp_path, replies)
    executions = []

    async def execute(*args, **kwargs):
        executions.append(kwargs)
        return {"status": "passed", "tests_run": len(executions), "failed": 0, "test_cases": ["suite"], "summary": "observed"}

    runner.tools.workspace.executor.run_tests = execute
    try:
        result = await runner("Tester", handoff_request())
        assert len(seen) == 3
        assert len(executions) == 2
        assert runner.tools.workspace.test_edit_count == 1
        assert result.runtime["tests_run"] == 2
        assert result.runtime["generated_tests"] == ["test_extra.py"]
    finally:
        await client.aclose()


@pytest.mark.asyncio
async def test_explicitly_untested_ac_hands_off_without_mutating_output(tmp_path):
    untested = report(["AC1"], notes=["AC2 manual only"])
    runner, client, seen = make_runner(tmp_path, [{"content": json.dumps(untested)}])
    runner.tools.workspace.test_spec = {"command": ["node", "--test"], "cwd": ".", "env": {}}
    async def execute(*args, **kwargs):
        return {"status": "passed", "tests_run": 1, "failed": 0, "test_cases": ["suite"], "summary": "observed"}
    runner.tools.workspace.executor.run_tests = execute
    try:
        result = await runner("Tester", handoff_request())
        assert len(seen) == 1
        assert result.output == untested and result.runtime["status"] == "passed"
    finally:
        await client.aclose()


@pytest.mark.asyncio
async def test_missing_command_can_be_selected_without_guessing(tmp_path):
    runner, client, seen = make_runner(tmp_path, [
        {"content": json.dumps(report(["AC1", "AC2"]))},
        {"tool_calls": [tool("run_tests", {"command": ["node", "--test"]})]},
        {"content": json.dumps(report(["AC1", "AC2"]))},
    ])
    async def execute(*args, **kwargs):
        assert kwargs["command"] == ["node", "--test"]
        return {"status": "passed", "tests_run": 1, "failed": 0, "test_cases": ["suite"], "summary": "observed"}
    runner.tools.workspace.executor.run_tests = execute
    try:
        assert (await runner("Tester", handoff_request())).runtime["status"] == "passed"
        assert len(seen) == 3
        # The repair instruction is the last conversation message; the request's trailing [Harness note] follows it.
        assert "No test suite was selected" in seen[1]["messages"][-2]["content"]
    finally:
        await client.aclose()


@pytest.mark.asyncio
@pytest.mark.parametrize("selected", [False, True])
async def test_tester_single_repair_fails_without_unlimited_loop(tmp_path, selected):
    payload = report(["AC99"] if selected else [])
    runner, client, seen = make_runner(tmp_path, [{"content": json.dumps(payload)}] * 2)
    if selected:
        runner.tools.workspace.test_spec = {"command": ["node", "--test"], "cwd": ".", "env": {}}
        async def execute(*args, **kwargs):
            return {"status": "passed", "tests_run": 1, "failed": 0, "test_cases": ["suite"], "summary": "observed"}
        runner.tools.workspace.executor.run_tests = execute
    try:
        with pytest.raises(AgentExecutionError, match="invalid_output" if selected else "missing_test_command"):
            await runner("Tester", handoff_request())
        assert len(seen) == 2
        assert runner.checkpoints.latest_run("run-one")["output_recoveries"] == 1
        assert (runner.tools.workspace.test_spec is not None) == selected
    finally:
        await client.aclose()


@pytest.mark.parametrize("model,args", [(RunCommand, {"command": ["echo"], "cwd": "/workspace"}),
    (RunTests, {"report_path": "../report.xml"})])
def test_path_errors_explain_repository_relative_contract(model, args):
    with pytest.raises(ValueError, match="repository-relative"):
        model.model_validate(args)


@pytest.mark.asyncio
async def test_tester_reserves_final_call_to_repair_dsml_without_executing_it(tmp_path):
    replies = []
    runner, client, seen = make_runner(tmp_path, replies)
    max_calls = runner.registry.get("Tester").spec.max_llm_calls
    replies.extend({"tool_calls": [tool(identifier=str(i))]} for i in range(max_calls - 2))
    replies.extend([
        {"content": '<｜DSML｜ invoke name="delete_file">value.py</DSML>'},
        {"content": json.dumps(report(["AC1", "AC2"]))},
    ])
    runner.tools.workspace.test_spec = {"command": ["node", "--test"], "cwd": ".", "env": {}}
    async def execute(*args, **kwargs):
        return {"status": "passed", "tests_run": 1, "failed": 0, "test_cases": ["suite"], "summary": "observed"}
    runner.tools.workspace.executor.run_tests = execute
    try:
        result = await runner("Tester", handoff_request())
        assert result.runtime["tests_run"] == 1 and len(seen) == max_calls
        assert all(item.get("tools") and item["tool_choice"] == "auto" for item in seen[:max_calls - 2])
        # Handoff and repair calls keep the declarations (prefix cache) but disable them with tool_choice=none.
        assert all(item["tool_choice"] == "none" and item["tools"] == seen[0]["tools"] for item in seen[max_calls - 2:])
        # The repair instruction is the last conversation message; the request's trailing [Harness note] follows it.
        assert "Tools are unavailable" in seen[max_calls - 1]["messages"][-2]["content"]
        assert (runner.tools.workspace.root / "value.py").exists()
    finally:
        await client.aclose()
