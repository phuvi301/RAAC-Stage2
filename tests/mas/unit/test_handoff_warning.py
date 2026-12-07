import json

import pytest
from test_lifecycle_loop import FINAL, make_runner, request, tool
from test_tester_handoff import handoff_request, report

from raac.common.errors import AgentExecutionError


@pytest.mark.asyncio
async def test_analyst_warns_before_tools_disabled_without_extending_cap(tmp_path):
    replies = [{"tool_calls": [tool(identifier=str(i))]} for i in range(4)]
    replies.append({"content": json.dumps(FINAL)})
    runner, client, seen = make_runner(tmp_path, replies)
    try:
        await runner("Analyst", request())
        assert len(seen) == 5
        # System prompt và tools_schema bất biến 100% suốt activation; cảnh báo nằm ở [Harness note] cuối.
        assert len({item["messages"][0]["content"] for item in seen}) == 1
        assert len({json.dumps(item.get("tools"), sort_keys=True) for item in seen}) == 1
        assert "Prepare to hand off" not in seen[1]["messages"][-1]["content"]
        for index, left in [(2, 2), (3, 1)]:
            note = seen[index]["messages"][-1]["content"]
            assert seen[index]["messages"][-1]["role"] == "user"
            assert f"{left} tool-enabled model call(s)" in note
            assert "unavailable starting at call 5" in note
            assert note.count("Prepare to hand off") == 1
            assert seen[index].get("tools") and seen[index].get("tool_choice") == "auto"
        assert seen[4].get("tools") and seen[4].get("tool_choice") == "none"
    finally:
        await client.aclose()


@pytest.mark.asyncio
async def test_planner_warning_respects_existing_final_call_boundary(tmp_path):
    replies = [{"tool_calls": [tool(identifier=str(i))]} for i in range(4)]
    replies.extend([{"content": "invalid handoff"}, {"content": "still invalid"}])
    runner, client, seen = make_runner(tmp_path, replies)
    try:
        with pytest.raises(AgentExecutionError):
            await runner("Planner", request())
        assert len(seen) == 6
        assert len({item["messages"][0]["content"] for item in seen}) == 1
        assert "Prepare to hand off" not in seen[1]["messages"][-1]["content"]
        for index, left in [(2, 2), (3, 1)]:
            note = seen[index]["messages"][-1]["content"]
            assert f"{left} tool-enabled model call(s)" in note
            assert "unavailable starting at call 5" in note
            assert seen[index].get("tools") and seen[index].get("tool_choice") == "auto"
        assert seen[4].get("tools") and seen[4].get("tool_choice") == "none"
        assert seen[5].get("tools") and seen[5].get("tool_choice") == "none"
    finally:
        await client.aclose()


@pytest.mark.asyncio
async def test_tester_prioritizes_explicit_suite_and_warns_before_handoff(tmp_path):
    replies = [{"tool_calls": [tool(identifier=str(i))]} for i in range(11)]
    replies += [{"tool_calls": [tool("run_tests", {"command": ["node", "--test"]})]},
                {"tool_calls": [tool(identifier="after-suite")]},
                {"content": json.dumps(report(["AC1", "AC2"]))}]
    runner, client, seen = make_runner(tmp_path, replies)
    async def execute(*args, **kwargs):
        return {"status": "passed", "tests_run": 1, "failed": 0,
                "test_cases": ["suite"], "summary": "observed"}
    runner.tools.workspace.executor.run_tests = execute
    try:
        result = await runner("Tester", handoff_request())
        assert result.runtime["status"] == "passed"
        assert len(seen) == 14
        assert len({item["messages"][0]["content"] for item in seen}) == 1
        assert "No test suite has been selected" in seen[0]["messages"][-1]["content"]
        assert "run_command probes" in seen[0]["messages"][-1]["content"]
        assert "unavailable starting at call 14" in seen[11]["messages"][-1]["content"]
        assert "A test suite is selected" in seen[12]["messages"][-1]["content"]
        assert "No test suite has been selected" not in seen[12]["messages"][-1]["content"]
        assert all(item.get("tools") and item.get("tool_choice") == "auto" for item in seen[:13])
        assert seen[13].get("tools") and seen[13].get("tool_choice") == "none"
    finally:
        await client.aclose()
