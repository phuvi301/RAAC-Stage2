"""Verify Coder append-only session continuation across retry rounds and removal of update_memory."""

import json
from pathlib import Path
from types import SimpleNamespace

import pytest
from test_lifecycle_loop import make_runner, tool

from raac.harness.layer3_execution.tool_orchestrator import SCHEMAS, ToolOrchestrator
from raac.registry.loader import load_registry

ROOT = Path(__file__).resolve().parents[3]


def _coder_request(*, run_id="run-cont", round_number=1, plan_step="Implement feature A", test_report=None, review_report=None):
    artifacts = {
        "spec": {"product_goal": "Demo", "acceptance_criteria": ["AC1"]},
        "ac_catalog": {"AC1": "Works"},
        "plan": {"steps": [{"id": "S1", "action": plan_step, "ac_ids": ["AC1"]}], "covered_ac_ids": ["AC1"]},
    }
    if test_report is not None:
        artifacts["test_report"] = test_report
    if review_report is not None:
        artifacts["review_report"] = review_report
    return {
        "run_id": run_id,
        "task_id": "T1",
        "work_id": "T1",
        "scope": "task",
        "level": "L3",
        "round": round_number,
        "max_rounds": 3,
        "baseline_ref": "base",
        "requirement": "Demo requirement",
        "incoming_message": {"from": "Tester" if test_report else "Planner", "content": "feedback" if test_report else "plan"},
        "artifacts": artifacts,
        "output_format": "json",
    }


@pytest.mark.asyncio
async def test_update_memory_removed_from_registry_and_rejected():
    registry = load_registry(ROOT / "registry")
    assert "update_memory" not in registry.tools
    assert "update_memory" not in SCHEMAS
    coder = registry.get("Coder")
    assert "update_memory" not in coder.spec.tools
    tools = ToolOrchestrator(SimpleNamespace())
    assert "update_memory" not in {d["function"]["name"] for d in tools.declarations(coder)}
    res = await tools.execute(coder, "update_memory", {"conclusions": [], "ruled_out": [], "next_steps": []})
    assert res["ok"] is False and res["error_kind"] == "ToolNotAllowed"


@pytest.mark.asyncio
async def test_coder_continues_session_append_only_when_plan_unchanged_and_resets_on_replan_or_new_run(tmp_path):
    replies = [
        # Round 1: read_file then handoff
        {"tool_calls": [tool("read_file", {"path": "value.py"}, identifier="r1-read")]},
        {"content": json.dumps({"summary": "read value.py and finished round 1", "blockers": []})},
        # Round 2 (same plan, with test_report): should receive full Round 1 prefix + 1 user feedback message
        {"content": json.dumps({"summary": "fixed failure from round 2", "blockers": []})},
        # Round 3 (plan changed): must reset and start fresh from 2 messages
        {"content": json.dumps({"summary": "implemented new plan", "blockers": []})},
        # New run_id: must never leak session from previous run
        {"content": json.dumps({"summary": "fresh run", "blockers": []})},
    ]
    runner, client, seen = make_runner(tmp_path, replies)
    try:
        # Round 1
        await runner("Coder", _coder_request(run_id="run-1", round_number=1))
        assert len(seen) == 2
        r1_initial = [m for m in seen[0]["messages"] if not (m["role"] == "user" and str(m.get("content", "")).startswith("[Harness note]"))]

        # Round 2: same run_id, same plan, new test_report feedback
        test_feedback = {"status": "failed", "failed": 1, "summary": "AssertionError on AC1"}
        await runner("Coder", _coder_request(run_id="run-1", round_number=2, test_report=test_feedback))
        assert len(seen) == 3
        r2_msgs = [m for m in seen[2]["messages"] if not (m["role"] == "user" and str(m.get("content", "")).startswith("[Harness note]"))]

        # Byte-identical Round 1 system + user_init + tool exchange + assistant handoff + 1 user feedback message
        assert r2_msgs[:2] == r1_initial
        assert [m["role"] for m in r2_msgs] == ["system", "user", "assistant", "tool", "assistant", "user"]
        assert r2_msgs[2]["tool_calls"][0]["id"] == "r1-read"
        assert "VALUE = 1" in r2_msgs[3]["content"]
        assert "finished round 1" in r2_msgs[4]["content"]
        followup = json.loads(r2_msgs[5]["content"])
        assert followup["round"] == 2
        assert followup["test_report"] == test_feedback
        assert "session_continuation" in followup

        # Round 3: plan changed -> must start a fresh session (only system + user_init)
        await runner("Coder", _coder_request(run_id="run-1", round_number=3, plan_step="Completely new plan B"))
        assert len(seen) == 4
        r3_msgs = [m for m in seen[3]["messages"] if not (m["role"] == "user" and str(m.get("content", "")).startswith("[Harness note]"))]
        assert len(r3_msgs) == 2
        assert [m["role"] for m in r3_msgs] == ["system", "user"]
        assert "Completely new plan B" in r3_msgs[1]["content"]

        # New run_id -> isolated, starts fresh
        await runner("Coder", _coder_request(run_id="run-2", round_number=1, plan_step="Completely new plan B"))
        assert len(seen) == 5
        r4_msgs = [m for m in seen[4]["messages"] if not (m["role"] == "user" and str(m.get("content", "")).startswith("[Harness note]"))]
        assert len(r4_msgs) == 2
    finally:
        await client.aclose()
