import json
import time

import pytest
from test_lifecycle_loop import FINAL, make_runner, request, tool
from test_lifecycle_resume import approve

from raac.common.errors import AgentExecutionError, RunGuardError
from raac.harness.layer1_lifecycle.approval import AgentPaused


@pytest.mark.asyncio
@pytest.mark.parametrize("invalid", ["not json", '<｜｜DSML｜｜ invoke name="replace_text">'])
async def test_repair_once_without_executing_text(tmp_path, invalid):
    runner, client, seen = make_runner(tmp_path, [
        {"content": invalid}, {"content": json.dumps(FINAL)},
    ])
    try:
        assert (await runner("Analyst", request())) == FINAL
        assert len(seen) == 2
        assert "Correct the response format once" in seen[1]["messages"][-1]["content"]
        state = runner.checkpoints.latest_run("run-one")
        assert state["output_recoveries"] == 1
        assert runner.checkpoints.load(state["invocation_id"])["output_recoveries"] == 1
        assert (runner.tools.workspace.root / "value.py").read_text() == "VALUE = 1\n"
    finally:
        await client.aclose()


@pytest.mark.asyncio
async def test_second_invalid_output_fails_with_code(tmp_path):
    runner, client, seen = make_runner(tmp_path, [{"content": "bad"}, {"content": "bad again"}])
    try:
        with pytest.raises(AgentExecutionError, match="invalid_output"):
            await runner("Analyst", request())
        assert len(seen) == 2
    finally:
        await client.aclose()


@pytest.mark.asyncio
async def test_dsml_documented_inside_valid_json_is_not_a_tool_call(tmp_path):
    output = {**FINAL, "constraints": ['<DSML invoke name="example"> is documentation']}
    runner, client, seen = make_runner(tmp_path, [{"content": json.dumps(output)}])
    try:
        assert (await runner("Analyst", request())) == output
        assert len(seen) == 1
    finally:
        await client.aclose()


@pytest.mark.asyncio
@pytest.mark.parametrize("invalid,code,saved", [
    ('{"patch":"not a diff"}', "invalid_output", False),
    ("plain prose without json", "invalid_output", True),
    ('<｜｜DSML｜｜ invoke name="replace_text">', "invalid_tool_call_format", False),
    ('<｜｜DSML｜｜ invoke name="replace_text">', "invalid_tool_call_format", True),
])
async def test_coder_reports_preserve_output_recovery_and_tool_markup_guards(tmp_path, invalid, code, saved):
    runner, client, seen = make_runner(tmp_path, [{"content": invalid}, {"content": invalid}])
    expected = "VALUE = 2\n" if saved else "VALUE = 1\n"
    if saved:
        runner.tools.workspace.edit_file(role="Coder", path="value.py", content=expected)
    try:
        with pytest.raises(AgentExecutionError, match=code):
            await runner("Coder", request())
        assert len(seen) == 2
        assert runner.checkpoints.latest_run("run-one")["output_recoveries"] == 1
        assert (runner.tools.workspace.root / "value.py").read_text() == expected
    finally:
        await client.aclose()


@pytest.mark.asyncio
async def test_resume_does_not_reset_repair_quota(tmp_path):
    runner, client, _ = make_runner(tmp_path, [
        {"content": "bad"}, {"tool_calls": [tool()]},
    ], auto_approve=False)
    try:
        with pytest.raises(AgentPaused) as paused:
            await runner("Analyst", request())
        resumed, next_client, seen = make_runner(tmp_path, [{"content": "bad again"}], auto_approve=False)
        try:
            with pytest.raises(AgentExecutionError, match="invalid_output"):
                await resumed.resume(paused.value.invocation_id, approval=approve(resumed, paused.value))
            assert len(seen) == 1
            assert next_client.usage.snapshot(run_id="run-one")["calls"] == 3
        finally:
            await next_client.aclose()
    finally:
        await client.aclose()


@pytest.mark.asyncio
async def test_finalize_adapter_failure_does_not_trigger_model_retry(tmp_path, monkeypatch):
    from raac.common.agent_contracts import OutputFormatError

    runner, client, seen = make_runner(tmp_path, [{"content": json.dumps(FINAL)}])
    calls = []
    async def finalize(state):
        calls.append(True)
        raise OutputFormatError("adapter result invalid after execution")
    monkeypatch.setattr(runner, "_finalize_output", finalize)
    try:
        with pytest.raises(OutputFormatError):
            await runner("Analyst", request())
        assert len(seen) == len(calls) == 1
    finally:
        await client.aclose()


@pytest.mark.asyncio
async def test_final_call_cannot_get_an_extra_repair(tmp_path):
    runner, client, seen = make_runner(tmp_path, [{"content": "bad"}])
    role = runner.registry.get("Analyst")
    object.__setattr__(role.spec, "max_llm_calls", 1)
    try:
        with pytest.raises(AgentExecutionError, match="invalid_output"):
            await runner("Analyst", request())
        assert len(seen) == 1
    finally:
        await client.aclose()


@pytest.mark.asyncio
@pytest.mark.parametrize("guard", ["deadline", "usage"])
async def test_repair_does_not_bypass_guards(tmp_path, guard):
    runner, client, _ = make_runner(tmp_path, [])
    state = {"request": request(), "deadline_at": time.time() - 1 if guard == "deadline" else None}
    if guard == "usage":
        client.usage.add({"run_id": "run-one", "agent_id": "analyst", "level": "L3"}, None)
    try:
        with pytest.raises(TimeoutError if guard == "deadline" else RunGuardError):
            runner._recover_output(state, "invalid_output", "bad")
    finally:
        await client.aclose()


@pytest.mark.asyncio
async def test_repaired_tool_call_still_enforces_allowlist(tmp_path):
    runner, client, seen = make_runner(tmp_path, [
        {"content": '<DSML invoke name="replace_text">'},
        {"tool_calls": [tool("delete_file", {"path": "value.py"})]},
        {"content": json.dumps(FINAL)},
    ])
    try:
        await runner("Analyst", request())
        tool_msg = next(m for m in reversed(seen[2]["messages"]) if m.get("role") == "tool")
        assert json.loads(tool_msg["content"])["error_kind"] == "ToolNotAllowed"
        assert (runner.tools.workspace.root / "value.py").exists()
    finally:
        await client.aclose()


@pytest.mark.asyncio
async def test_coder_progress_is_bounded_and_tracks_stale_evidence(tmp_path):
    runner, client, _ = make_runner(tmp_path, [])
    context = {"agent_call_id": "fixture"}
    runner.tools._evidence["fixture"] = [
        {"tool_call_id": str(i), "status": "completed", "exit_code": 0, "code_edit_count": 0, "patch_hash": "fixture"}
        for i in range(8)
    ]
    try:
        assert len(runner.tools.coder_progress(context)) == 3
        assert all(e["matches_current_revision"] for e in runner.tools.coder_progress(context))
        runner.tools.workspace.code_edit_count += 1
        assert not any(e["matches_current_revision"] for e in runner.tools.coder_progress(context))
    finally:
        await client.aclose()


@pytest.mark.asyncio
async def test_coder_prefix_stays_byte_identical_across_turns_and_final_call(tmp_path):
    runner, client, seen = make_runner(
        tmp_path,
        [
            {"tool_calls": [tool("edit_file", {"path": "value.py", "content": "VALUE = 2\n"}, "edit-1")]},
            {"tool_calls": [tool("read_file", {"path": "value.py"}, "read-1")]},
            {"content": json.dumps({"summary": "Updated value", "blockers": []})},
        ],
    )
    object.__setattr__(runner.registry.get("Coder").spec, "max_llm_calls", 4)
    runner.l3_coder_max_extra_calls = 0
    try:
        handoff = await runner("Coder", request())
        assert handoff.output == {"summary": "Updated value", "blockers": []}
        assert "+VALUE = 2" in handoff.runtime["patch"]
        assert len(seen) == 3
        assert seen[0]["messages"][0] == seen[1]["messages"][0] == seen[2]["messages"][0]
        assert seen[0]["messages"][1] == seen[1]["messages"][1] == seen[2]["messages"][1]
        assert "Runtime progress:" not in seen[0]["messages"][0]["content"]
        assert seen[0]["tools"] and seen[0].get("tool_choice") == "auto"
        assert seen[1]["tools"] and seen[1].get("tool_choice") == "auto"
        assert seen[2]["tools"] == seen[0]["tools"] and seen[2].get("tool_choice") == "none"
        assert seen[2]["messages"][-1]["role"] == "user"
        assert "tool_choice=none" in seen[2]["messages"][-1]["content"]
    finally:
        await client.aclose()


@pytest.mark.asyncio
async def test_coder_empty_completion_triggers_single_repair(tmp_path):
    runner, client, seen = make_runner(
        tmp_path,
        [{"content": " "}, {"content": json.dumps({"summary": "Done", "blockers": []})}],
    )
    try:
        handoff = await runner("Coder", request())
        assert handoff.output == {"summary": "Done", "blockers": []}
        assert len(seen) == 2
        assert runner.checkpoints.latest_run("run-one")["output_recoveries"] == 1
    finally:
        await client.aclose()


@pytest.mark.asyncio
async def test_planner_missing_ac_id_repairs_once(tmp_path):
    bad_plan = {"steps": [{"id": 1, "description": "step", "files": ["value.py"], "ac_ids": ["AC1"]}], "interface_contracts": {}}
    good_plan = {"steps": [{"id": 1, "description": "step", "files": ["value.py"], "ac_ids": ["AC1", "AC2"]}], "interface_contracts": {}}
    runner, client, seen = make_runner(
        tmp_path, [{"content": json.dumps(bad_plan)}, {"content": json.dumps(good_plan)}]
    )
    req = request() | {"artifacts": {"ac_catalog": {"AC1": "first", "AC2": "second"}}}
    try:
        result = await runner("Planner", req)
        assert result == good_plan
        assert len(seen) == 2
        assert "steps[].ac_ids must cover" in seen[1]["messages"][-1]["content"]
        assert runner.checkpoints.latest_run("run-one")["output_recoveries"] == 1
    finally:
        await client.aclose()


@pytest.mark.asyncio
async def test_reviewer_approve_missing_covered_ac_ids_repairs_once(tmp_path):
    bad_review = {"decision": "approve", "summary": "LGTM", "comments": [], "covered_ac_ids": ["AC1"]}
    good_review = {"decision": "approve", "summary": "LGTM", "comments": [], "covered_ac_ids": ["AC1", "AC2"]}
    runner, client, seen = make_runner(
        tmp_path, [{"content": json.dumps(bad_review)}, {"content": json.dumps(good_review)}]
    )
    req = request() | {"artifacts": {"patch_hash": "fixture-hash", "ac_catalog": {"AC1": "first", "AC2": "second"}}}
    try:
        result = await runner("Reviewer", req)
        assert result.output == good_review
        assert result.runtime == {"patch_hash": "fixture-hash"}
        assert len(seen) == 2
        assert "covered_ac_ids" in seen[1]["messages"][-1]["content"]
        assert runner.checkpoints.latest_run("run-one")["output_recoveries"] == 1
    finally:
        await client.aclose()


@pytest.mark.asyncio
async def test_tool_call_batch_allows_10_calls_and_soft_rejects_overflow(tmp_path):
    # 1. Default cap=16 executes a 10-call batch cleanly (no too_many_tool_calls crash)
    ten_reads = [tool("read_file", {"path": "value.py"}, f"read-{i}") for i in range(10)]
    runner, client, seen = make_runner(
        tmp_path,
        [{"tool_calls": ten_reads}, {"content": json.dumps(FINAL)}],
    )
    try:
        assert await runner("Analyst", request()) == FINAL
        tool_msgs = [m for m in seen[1]["messages"] if m.get("role") == "tool"]
        assert len(tool_msgs) == 10
        assert all(json.loads(m["content"])["ok"] is True for m in tool_msgs)
    finally:
        await client.aclose()

    # 2. Overflow beyond max_tool_calls_per_turn executes first N and soft-rejects the rest
    three_reads = [tool("read_file", {"path": "value.py"}, f"over-{i}") for i in range(3)]
    runner2, client2, seen2 = make_runner(
        tmp_path / "overflow",
        [{"tool_calls": three_reads}, {"content": json.dumps(FINAL)}],
    )
    runner2.max_tool_calls_per_turn = 2
    try:
        assert await runner2("Analyst", request()) == FINAL
        tool_msgs = [m for m in seen2[1]["messages"] if m.get("role") == "tool"]
        assert [m["tool_call_id"] for m in tool_msgs] == ["over-0", "over-1", "over-2"]
        parsed = [json.loads(m["content"]) for m in tool_msgs]
        assert parsed[0]["ok"] is True and parsed[1]["ok"] is True
        assert parsed[2]["ok"] is False and parsed[2]["error_kind"] == "ToolBatchLimitExceeded"
    finally:
        await client2.aclose()
