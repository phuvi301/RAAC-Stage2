"""Hợp đồng toàn cục gửi thẳng cho Planner/Coder/Tester/Reviewer, Reviewer không nhận lại requirement,
Tester vòng sau chỉ nhận tóm tắt vòng trước, và dừng sớm khi Coder không đổi patch."""

import unittest
from copy import deepcopy

from raac.collaboration.levels.l3_collaboration import ChainNodes, build_chain_graph
from raac.collaboration.levels.l3_collaboration.chain_handoff import (
    IMMUTABLE_CONTRACT_HEADING, extract_immutable_contract, previous_test_summary,
)
from raac.collaboration.levels.l3_collaboration.chain_state import RoleHandoff

from test_chain_nodes import make_state

CONTRACT = (f"{IMMUTABLE_CONTRACT_HEADING}\n\n### Data model (DM)\n\n#### DM-1 · User\n\n"
            "| cột | kiểu | ràng buộc |\n| --- | --- | --- |\n| email | VARCHAR(254) | unique |")
REQUIREMENT = ("# Task T1: demo\n\n## Mục tiêu\n\nReturn zero for empty input\n\n" + CONTRACT
               + "\n\n## Scoped Requirements & Acceptance Criteria\n\n{}\n")


class Agents:
    """Agent giả theo đúng schema output hiện tại của từng role."""

    def __init__(self, *, pass_on_round=1, same_patch=False):
        self.pass_on_round, self.same_patch, self.calls = pass_on_round, same_patch, []

    async def __call__(self, role, request):
        self.calls.append((role, deepcopy(request)))
        if role == "Analyst":
            return {
                "code_context": [{"path": "app.py", "symbol": "f", "note": "Return zero for empty input"}],
                "conflicts": [],
                "assumptions": [],
                "acceptance_criteria": ["Empty input returns zero"],
                "constraints": [],
            }
        if role == "Planner":
            return {
                "steps": [{"id": 1, "description": "Add guard", "files": ["app.py"], "ac_ids": ["AC1"]}],
                "interface_contracts": {},
            }
        if role == "Coder":
            line = "same" if self.same_patch else f"attempt_{request['round']}"
            patch = f"--- a/app.py\n+++ b/app.py\n@@ -1 +1 @@\n-old\n+{line}\n"
            return RoleHandoff({"summary": "guard", "blockers": []}, {"patch": patch})
        if role == "Tester":
            passed = request["round"] >= self.pass_on_round
            output = {
                "covered_ac_ids": ["AC1"],
                "failure_scope": "none" if passed else "product",
                "notes": [] if passed else ["Empty input raises"],
            }
            runtime = {
                "patch_hash": request["artifacts"]["patch_hash"],
                "status": "passed" if passed else "failed",
                "tests_run": 1,
                "failed": 0 if passed else 1,
                "skipped": 0,
                "test_cases": ["test_empty"],
                "generated_tests": ["tests/test_app.py"],
                "results": [{"test": "test_empty", "status": "passed" if passed else "failed",
                             "details": "ok" if passed else "raises"}],
                "summary": "fake",
            }
            return RoleHandoff(output, runtime)
        return RoleHandoff(
            {"decision": "approve", "summary": "ok", "comments": [], "covered_ac_ids": ["AC1"]},
            {"patch_hash": request["artifacts"]["patch_hash"]},
        )


class ContractAndStallTests(unittest.IsolatedAsyncioTestCase):
    async def run_graph(self, agents, state):
        graph = build_chain_graph(ChainNodes(agents))
        return await graph.ainvoke(state, {"recursion_limit": 6 * state["limits"]["max_rounds"] + 16})

    def test_extract_contract_stops_at_next_section_for_both_headings(self):
        self.assertEqual(extract_immutable_contract(REQUIREMENT), CONTRACT)
        vi_contract = "## Hợp đồng toàn cục (IMMUTABLE, chỉ đọc)\n- DM-1 User"
        self.assertEqual(extract_immutable_contract(f"# T1\n\n{vi_contract}\n\n## Khác\nx"), vi_contract)
        self.assertIsNone(extract_immutable_contract("# no contract"))
        self.assertIsNone(extract_immutable_contract(None))

    async def test_contract_reaches_every_role_without_requirement_and_reviewer_drops_requirement(self):
        state = make_state()
        state["work"]["requirement"] = REQUIREMENT
        agents = Agents()
        output = await self.run_graph(agents, state)
        self.assertEqual(output["result"]["verdict"], "PASS", output["stop_reason"])
        self.assertEqual([role for role, _ in agents.calls], ["Analyst", "Planner", "Coder", "Tester", "Reviewer"])
        for role, request in agents.calls:
            with self.subTest(role=role):
                if role == "Analyst":
                    self.assertEqual(request["requirement"], REQUIREMENT)
                    self.assertNotIn("immutable_contract", request["artifacts"])
                else:
                    self.assertNotIn("requirement", request)
                    self.assertEqual(request["artifacts"]["immutable_contract"], CONTRACT)

    async def test_tester_retry_gets_previous_round_summary(self):
        agents = Agents(pass_on_round=2)
        output = await self.run_graph(agents, make_state())
        self.assertEqual(output["result"]["verdict"], "PASS", output["stop_reason"])
        testers = [request for role, request in agents.calls if role == "Tester"]
        self.assertNotIn("previous_test_round", testers[0]["artifacts"])
        previous = testers[1]["artifacts"]["previous_test_round"]
        self.assertEqual(previous["notes"], ["Empty input raises"])
        self.assertEqual(previous["generated_tests"], ["tests/test_app.py"])
        self.assertEqual([item["test"] for item in previous["failed_results"]], ["test_empty"])

    async def test_coder_without_new_edits_goes_straight_to_reviewer(self):
        agents = Agents(pass_on_round=100, same_patch=True)
        output = await self.run_graph(agents, make_state(rounds=3))
        self.assertEqual([role for role, _ in agents.calls],
                         ["Analyst", "Planner", "Coder", "Tester", "Coder", "Reviewer"])
        self.assertEqual(output["stop_reason"], "coder_no_progress")
        self.assertEqual(output["verdict"], "REJECT")
        self.assertEqual(output["rounds_completed"], 2)
        self.assertIn("test_skipped_no_changes", [event["event"] for event in output["events"]])


def test_previous_test_summary_keeps_only_failures_and_generated_tests():
    report = {"status": "failed", "verdict": "fail", "generated_tests": ["tests/test_a.py"],
              "results": [{"test": "a", "status": "passed", "details": "ok"},
                          {"test": "b", "status": "failed", "details": "boom"}],
              "runtime_test_results": [{"test": "env", "status": "failed", "details": "missing"}],
              "notes": ["b fails in test_b"],
              "blocking_issues": ["legacy blocker"], "tests_to_run": ["x"] * 50}
    summary = previous_test_summary(report)
    assert summary["generated_tests"] == ["tests/test_a.py"]
    assert [item["test"] for item in summary["failed_results"]] == ["b"]
    assert summary["notes"] == ["b fails in test_b"]
    assert "failed_runtime_checks" not in summary
    assert "blocking_issues" not in summary
    assert "tests_to_run" not in summary


def test_previous_test_summary_falls_back_to_blocking_issues_when_notes_missing():
    report = {"status": "failed", "verdict": "fail", "blocking_issues": ["missing dep"]}
    summary = previous_test_summary(report)
    assert summary["notes"] == ["missing dep"]
    assert "blocking_issues" not in summary
