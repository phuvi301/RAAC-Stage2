"""Tests for L3 role-level resume (chain_graph entry_node, runner state extraction, MasLive)."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from raac.collaboration.levels.l3_collaboration.chain_graph import build_chain_graph
from raac.collaboration.topologies import CHAIN
from raac.orchestration.runner import extract_l3_resume_state, inspect_l3_resume_options
from raac.webui.mas_live import MasLive


class _FakeNodes:
    def __init__(self, executed: list[str]):
        self.executed = executed

    async def hub(self, state):
        self.executed.append("hub")
        return {"next_node": "analyst"}

    async def analyst(self, state):
        self.executed.append("analyst")
        return {"spec": {"summary": "new"}, "next_node": "planner"}

    async def planner(self, state):
        self.executed.append("planner")
        return {"plan": {"summary": "new"}, "next_node": "coder"}

    async def coder(self, state):
        self.executed.append("coder")
        return {"patch": "diff", "round_number": state.get("round_number", 0) + 1, "next_node": "tester"}

    async def tester(self, state):
        self.executed.append("tester")
        return {"tests_passed": True, "test_report": {"status": "passed", "verdict": "pass"}, "next_node": "check"}

    async def check(self, state):
        self.executed.append("check")
        return {"next_node": "reviewer"}

    async def limit(self, state):
        self.executed.append("limit")
        return {"next_node": "result"}

    async def reviewer(self, state):
        self.executed.append("reviewer")
        return {"review_approved": True, "review_report": {"decision": "approve"}, "next_node": "result"}

    async def result(self, state):
        self.executed.append("result")
        return {"verdict": "PASS", "status": "completed"}


@pytest.mark.asyncio
async def test_chain_graph_entry_node_skips_upstream_roles():
    executed: list[str] = []
    graph = build_chain_graph(_FakeNodes(executed), topology=CHAIN, entry_node="tester")
    final = await graph.ainvoke({
        "task_id": "t1", "requirement": "req", "max_rounds": 2, "round_number": 1,
        "spec": {"summary": "cached-spec"}, "plan": {"summary": "cached-plan"},
        "patch": "cached-patch",
    })
    assert executed == ["tester", "check", "reviewer", "result"]
    assert final["verdict"] == "PASS"
    assert final["spec"]["summary"] == "cached-spec"


def test_chain_graph_rejects_invalid_entry_node():
    with pytest.raises(ValueError, match="entry_node"):
        build_chain_graph(_FakeNodes([]), topology=CHAIN, entry_node="unknown")


def test_inspect_and_extract_l3_resume_state_recommendations(tmp_path: Path):
    # Case 1: Tester failed with failure_scope == "product" -> recommend coder
    r1 = tmp_path / "chain-prod-err"
    r1.mkdir()
    (r1 / "result.json").write_text(json.dumps({
        "level": "L3", "topology": "chain", "status": "aborted", "stop_reason": "test_execution_error",
        "spec": {"summary": "S"}, "plan": {"summary": "P"},
        "patch": "diff-1", "patch_hash": "hash1", "coder_summary": "coded",
        "test_report": {"status": "error", "verdict": "inconclusive", "failure_scope": "product",
                        "summary": "compile error", "tests_run": [], "patch_hash": "hash1"},
    }), encoding="utf-8")

    opts1 = inspect_l3_resume_options("chain-prod-err", results_dir=tmp_path)
    assert opts1["resumable_roles"] == ["analyst", "planner", "coder", "tester", "reviewer"]
    assert opts1["recommended_resume"] == "coder"

    state_coder = extract_l3_resume_state("chain-prod-err", "coder", results_dir=tmp_path, note="Fix pom.xml")
    assert state_coder["entry_node"] == "coder"
    assert state_coder["state"]["round_number"] == 0
    assert state_coder["state"]["patch"] == "diff-1"
    assert state_coder["state"]["hub_note"] == "Fix pom.xml"
    assert state_coder["state"]["test_report"]["failure_scope"] == "product"

    # Case 2: Reviewer rejected -> recommend coder
    r2 = tmp_path / "chain-reject"
    r2.mkdir()
    (r2 / "result.json").write_text(json.dumps({
        "level": "L3", "topology": "chain", "status": "completed", "verdict": "REJECT",
        "spec": {"summary": "S"}, "plan": {"summary": "P"},
        "patch": "diff-2", "patch_hash": "hash2",
        "test_report": {"status": "passed", "verdict": "pass", "tests_run": ["t1"], "patch_hash": "hash2"},
        "review_report": {"decision": "request_changes", "issues": [{"summary": "missing null check"}]},
    }), encoding="utf-8")
    opts2 = inspect_l3_resume_options("chain-reject", results_dir=tmp_path)
    assert opts2["recommended_resume"] == "coder"
    state_rev_coder = extract_l3_resume_state("chain-reject", "coder", results_dir=tmp_path)
    assert state_rev_coder["state"]["review_feedback"]["issues"][0]["summary"] == "missing null check"

    # Case 3: Non-L3 run rejected
    r3 = tmp_path / "chain-l1"
    r3.mkdir()
    (r3 / "result.json").write_text(json.dumps({"level": "L1", "status": "completed"}), encoding="utf-8")
    assert inspect_l3_resume_options("chain-l1", results_dir=tmp_path)["resumable_roles"] == []
    with pytest.raises(ValueError, match="L3"):
        extract_l3_resume_state("chain-l1", "coder", results_dir=tmp_path)


def test_mas_live_marks_upstream_roles_skipped_on_resumed_event(tmp_path: Path):
    run_dir = tmp_path / "chain-resumed"
    run_dir.mkdir()
    log = run_dir / "llm.jsonl"
    log.write_text("\n".join([
        json.dumps({"event": "run_started", "level": "L3", "decision": {"topology": "chain"}}),
        json.dumps({"event": "resumed_from_node", "entry_node": "tester", "source_run_id": "chain-old"}),
        json.dumps({"event": "agent_started", "agent_id": "tester"}),
    ]) + "\n", encoding="utf-8")

    snap = MasLive(log).snapshot()
    by_id = {n["id"]: n for n in snap["nodes"]}
    assert snap["resumed_from"] == {"entry_node": "tester", "source_run_id": "chain-old"}
    assert by_id["analyst"]["status"] == "skipped"
    assert by_id["planner"]["status"] == "skipped"
    assert by_id["coder"]["status"] == "skipped"
    assert by_id["tester"]["status"] == "running"
    assert by_id["reviewer"]["status"] == "idle"
