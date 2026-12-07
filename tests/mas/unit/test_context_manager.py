"""Unit tests for Compact Context v2: Append-only below threshold + Batch Observation Masking + read_file dedup."""

import hashlib
import json

import pytest
from test_lifecycle_loop import make_runner, tool

from raac.harness.layer2_core.context_manager import (
    RoleContextPolicy,
    compact_request,
    compact_schema,
    compact_tools,
    find_active_read_in_messages,
    mask_old_observations,
    prepare_messages,
)


def exchange(name, args, observation, call_id="c1"):
    return [
        {
            "role": "assistant",
            "content": f"calling {name}",
            "tool_calls": [
                {"id": call_id, "type": "function", "function": {"name": name, "arguments": json.dumps(args)}}
            ],
        },
        {"role": "tool", "tool_call_id": call_id, "content": json.dumps(observation)},
    ]


def test_append_only_below_threshold_preserves_prefix_byte_for_byte():
    base = [
        {"role": "system", "content": "System rules"},
        {"role": "user", "content": json.dumps({"task": "demo"})},
    ]
    msgs = base + exchange(
        "read_file",
        {"path": "a.py"},
        {"ok": True, "result": {"path": "a.py", "content": "line\n" * 200, "total_lines": 200}},
        "c1",
    )
    policy = RoleContextPolicy(enabled=True, trigger_chars=50000, recent_tool_turns=1)
    prepared, metrics = prepare_messages(msgs, policy)
    assert metrics["compacted_turns"] == 0
    assert prepared == msgs


def test_threshold_masks_old_tool_observations_and_write_payloads_while_preserving_protocol_and_continuation():
    base = [
        {"role": "system", "content": "System rules"},
        {"role": "user", "content": json.dumps({"task": "demo"})},
    ]
    big_file = "code_line = 1\n" * 400
    big_cmd = "stdout line\n" * 400
    msgs = (
        base
        + exchange(
            "read_file",
            {"path": "old.py", "start_line": 1, "end_line": 400},
            {"ok": True, "result": {"path": "old.py", "content": big_file, "total_lines": 400}},
            "c1",
        )
        + exchange(
            "edit_file",
            {"path": "old.py", "content": big_file},
            {"ok": True, "result": {"path": "old.py", "sha256": "abc"}},
            "c2",
        )
        + exchange(
            "run_command",
            {"command": ["pytest", "-q"]},
            {"ok": True, "result": {"status": "completed", "exit_code": 0, "stdout": big_cmd, "observation_ref": "ref-1"}},
            "c3",
        )
        # Coder session continuation boundary (assistant handoff + user feedback) MUST be preserved!
        + [
            {"role": "assistant", "content": "STEP S1 | done | finished round 1"},
            {"role": "user", "content": json.dumps({"session_continuation": "round 2", "test_report": {"failed": 1}})},
        ]
        + exchange(
            "read_file",
            {"path": "recent.py"},
            {"ok": True, "result": {"path": "recent.py", "content": "recent_code = 2\n" * 100, "total_lines": 100}},
            "c4",
        )
    )
    policy = RoleContextPolicy(enabled=True, trigger_chars=2000, recent_tool_turns=1)
    masked, metrics = mask_old_observations(msgs, policy)

    assert metrics["after_chars"] < metrics["before_chars"]
    assert metrics["compacted_turns"] == 3
    assert metrics["masked_tool_messages"] == 2
    # Roles & structure preserved 100% (no role_file_context, no context_checkpoint user blobs)
    assert [m["role"] for m in masked] == [m["role"] for m in msgs]
    assert "role_file_context" not in json.dumps(masked)
    assert "context_checkpoint" not in json.dumps(masked)

    # Old read_file masked with recoverable placeholder
    obs1 = json.loads(masked[3]["content"])
    assert obs1["masked"] is True
    assert obs1["result"]["path"] == "old.py"
    assert obs1["result"]["sha256"] == hashlib.sha256(big_file.encode()).hexdigest()

    # Old edit_file write payload stripped in assistant tool_calls
    edit_args = json.loads(masked[4]["tool_calls"][0]["function"]["arguments"])
    assert "content" not in edit_args and edit_args["content_chars"] == len(big_file)

    # Old run_command masked but keeps observation_ref
    obs3 = json.loads(masked[7]["content"])
    assert obs3["masked"] is True and obs3["result"]["observation_ref"] == "ref-1"

    # Session continuation handoff + feedback preserved verbatim
    assert masked[8]["content"] == "STEP S1 | done | finished round 1"
    assert json.loads(masked[9]["content"])["test_report"] == {"failed": 1}

    # Recent turn (c4) preserved in full
    obs4 = json.loads(masked[11]["content"])
    assert "masked" not in obs4 and "recent_code = 2" in obs4["result"]["content"]

    # Idempotent: masking again does not mutate anything
    again, again_metrics = mask_old_observations(masked, policy)
    assert again == masked and again_metrics["compacted_turns"] == 0


def test_find_active_read_respects_masked_state():
    content = "hello world\n" * 40
    sha = hashlib.sha256(content.encode("utf-8")).hexdigest()
    base = [{"role": "system", "content": "S"}, {"role": "user", "content": "U"}]
    msgs = base + exchange(
        "read_file",
        {"path": "a.py", "start_line": 1},
        {"ok": True, "result": {"path": "a.py", "content": content, "total_lines": 40}},
        "r1",
    )
    assert find_active_read_in_messages(msgs, "a.py", 1, None, sha) is True
    assert find_active_read_in_messages(msgs, "a.py", 1, None, "different-sha") is False
    # After masking, the file is no longer active -> re-reading must return full content again
    masked, _ = mask_old_observations(msgs, RoleContextPolicy(enabled=True, trigger_chars=100, recent_tool_turns=0))
    assert find_active_read_in_messages(masked, "a.py", 1, None, sha) is False


@pytest.mark.asyncio
async def test_agent_deduplicates_unchanged_read_file_and_commits_batch_masking_statefully(tmp_path):
    big_source = "VALUE = 1\n" * 60
    (tmp_path / "seed.txt").write_text("ok", encoding="utf-8")
    replies = [
        {"tool_calls": [tool("read_file", {"path": "value.py"}, identifier="r1")]},
        # Re-read the exact same unchanged file while r1 is still in context -> should be deduplicated
        {"tool_calls": [tool("read_file", {"path": "value.py"}, identifier="r2")]},
        {"content": json.dumps({"summary": "finished", "blockers": []})},
    ]
    runner, client, seen = make_runner(tmp_path, replies)
    (runner.tools.workspace.root / "value.py").write_text(big_source, encoding="utf-8")
    runner.context_policy = RoleContextPolicy(enabled=True, trigger_chars=60000, recent_tool_turns=4)
    try:
        await runner("Coder", {
            "run_id": "run-dedup", "task_id": "T1", "work_id": "T1", "scope": "task", "level": "L3",
            "round": 1, "max_rounds": 2, "baseline_ref": "base", "requirement": "Demo",
            "incoming_message": {"from": "Planner", "content": "plan"},
            "artifacts": {"spec": {}, "plan": {}, "ac_catalog": {}}, "output_format": "json",
        })
        assert len(seen) == 3
        # Turn 2 saw full content from r1
        t2_tool1 = json.loads(seen[1]["messages"][3]["content"])
        assert t2_tool1["result"]["content"] == big_source
        # Turn 3 has byte-identical prefix from Turn 2 (KV-cache preserved!) and r2 is deduplicated
        assert seen[2]["messages"][:4] == seen[1]["messages"][:4]
        t3_tool2 = json.loads(seen[2]["messages"][5]["content"])
        assert t3_tool2["result"]["unchanged"] is True
        assert t3_tool2["result"]["already_in_context"] is True
    finally:
        await client.aclose()


def test_prepare_messages_never_retroactively_masks_history_even_above_trigger():
    base = [
        {"role": "system", "content": "System rules"},
        {"role": "user", "content": json.dumps({"task": "demo"})},
    ]
    big_file = "code_line = 1\n" * 400
    msgs = (
        base
        + exchange(
            "read_file",
            {"path": "a.py"},
            {"ok": True, "result": {"path": "a.py", "content": big_file, "total_lines": 400}},
            "c1",
        )
        + exchange(
            "read_file",
            {"path": "b.py"},
            {"ok": True, "result": {"path": "b.py", "content": big_file, "total_lines": 400}},
            "c2",
        )
    )
    policy = RoleContextPolicy(enabled=True, trigger_chars=100, recent_tool_turns=0)
    prepared, metrics = prepare_messages(msgs, policy)
    assert metrics["masked_tool_messages"] == 0
    assert metrics["compacted_turns"] == 0
    assert prepared == msgs


def test_compact_schema_request_and_tools_still_strip_titles_and_dedup():
    schema = {"title": "Root", "type": "object", "properties": {"title": {"title": "Field", "type": "string"}}}
    assert compact_schema(schema) == {"type": "object", "properties": {"title": {"type": "string"}}}
    req = compact_request({"incoming_message": {"from": "Planner", "spec": {"a": 1}}, "artifacts": {"spec": {"a": 1}}})
    assert req["incoming_message"] == {"from": "Planner", "spec_ref": "artifacts.spec"}
    tools = compact_tools([{"type": "function", "function": {"name": "x", "parameters": schema}}])
    assert "title" not in tools[0]["function"]["parameters"]
