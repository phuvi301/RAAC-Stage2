"""The model receives the conversation as-is: no compaction, clipping or rewriting of earlier turns."""

import json
from unittest.mock import AsyncMock

import pytest
from test_lifecycle_loop import make_runner, tool


def coder_request(run_id):
    return {
        "run_id": run_id, "task_id": "T1", "work_id": "T1", "scope": "task", "level": "L3",
        "round": 1, "max_rounds": 2, "baseline_ref": "base", "requirement": "Demo",
        "incoming_message": {"from": "Planner", "content": "plan"},
        "artifacts": {"spec": {}, "plan": {}, "ac_catalog": {}}, "output_format": "json",
    }


@pytest.mark.asyncio
async def test_agent_sends_repeated_read_file_in_full_and_keeps_prefix(tmp_path):
    big_source = "VALUE = 1\n" * 60
    replies = [
        {"tool_calls": [tool("read_file", {"path": "value.py"}, identifier="r1")]},
        # Re-read the exact same unchanged file: no deduplication, the full content is sent again.
        {"tool_calls": [tool("read_file", {"path": "value.py"}, identifier="r2")]},
        {"content": json.dumps({"summary": "finished", "blockers": []})},
    ]
    runner, client, seen = make_runner(tmp_path, replies)
    (runner.tools.workspace.root / "value.py").write_text(big_source, encoding="utf-8")
    try:
        await runner("Coder", coder_request("run-dedup"))
        assert len(seen) == 3
        # Turn 2 saw full content from r1
        t2_tool1 = json.loads(seen[1]["messages"][3]["content"])
        assert t2_tool1["result"]["content"] == big_source
        # Turn 3 has byte-identical prefix from Turn 2 (KV-cache preserved) and r2 carries the full content
        assert seen[2]["messages"][:4] == seen[1]["messages"][:4]
        t3_tool2 = json.loads(seen[2]["messages"][5]["content"])
        assert t3_tool2["result"]["content"] == big_source
        assert "already_in_context" not in t3_tool2["result"]
    finally:
        await client.aclose()


@pytest.mark.asyncio
async def test_large_run_command_output_reaches_the_model_unclipped(tmp_path):
    stdout = "[INFO] Noise middle line\n" * 6000 + "[INFO] BUILD FAILURE\n"
    raw = {"command": ["mvn", "test"], "cwd": ".", "status": "completed", "exit_code": 1,
           "stdout": stdout, "stderr": ""}
    replies = [
        {"tool_calls": [tool("run_command", {"command": ["mvn", "test"]}, identifier="c1")]},
        {"content": json.dumps({"summary": "finished", "blockers": []})},
    ]
    runner, client, seen = make_runner(tmp_path, replies)
    runner.tools.workspace.run_command = AsyncMock(return_value=raw)
    try:
        await runner("Coder", coder_request("run-raw"))
        assert len(seen) == 2
        observation = json.loads(next(m for m in seen[1]["messages"] if m.get("tool_call_id") == "c1")["content"])
        assert observation["result"]["stdout"] == stdout
        assert "output_clipped" not in observation["result"]
        events = [json.loads(line) for line in client.log_path.read_text(encoding="utf-8").splitlines()]
        assert not [event for event in events if event["event"] == "context_compacted"]
        metrics = [event for event in events if event["event"] == "context_metrics"]
        assert metrics and all("policy" not in event for event in metrics)
        # Without compaction the measured history equals what is sent, except an optional trailing harness note.
        assert metrics[-1]["after"]["total"]["chars"] >= metrics[-1]["before"]["total"]["chars"]
    finally:
        await client.aclose()
