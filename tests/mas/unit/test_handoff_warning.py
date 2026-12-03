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
        for item in seen:
            assert item["messages"][0] == seen[0]["messages"][0]
            assert item["messages"][1] == seen[0]["messages"][1]
        assert all(item.get("tools") for item in seen[:4])
        assert not seen[4].get("tools")
        assert "Tools are unavailable on this handoff turn" in seen[4]["messages"][-1]["content"]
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
        assert all(item.get("tools") for item in seen[:4])
        assert not seen[4].get("tools")
        assert not seen[5].get("tools")
        assert seen[4]["messages"][0] == seen[0]["messages"][0]
    finally:
        await client.aclose()


@pytest.mark.asyncio
async def test_tester_prioritizes_explicit_suite_and_warns_before_handoff(tmp_path):
    replies = [{"tool_calls": [tool(identifier=str(i))]} for i in range(7)]
    replies += [{"tool_calls": [tool("run_tests", {"command": ["node", "--test"]})]},
                {"content": json.dumps(report(["AC1", "AC2"]))}]
    runner, client, seen = make_runner(tmp_path, replies)
    async def execute(*args, **kwargs):
        return {"status": "passed", "tests_run": 1, "failed": 0,
                "test_cases": ["suite"], "summary": "observed"}
    runner.tools.workspace.executor.run_tests = execute
    try:
        result = await runner("Tester", handoff_request())
        assert result.runtime["status"] == "passed"
        assert len(seen) == 9
        for item in seen:
            assert item["messages"][0] == seen[0]["messages"][0]
        assert all(item.get("tools") for item in seen[:8])
        assert not seen[8].get("tools")
        assert "Tools are unavailable on this handoff turn" in seen[8]["messages"][-1]["content"]
    finally:
        await client.aclose()
