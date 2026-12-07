"""Hợp đồng toàn cục gửi thẳng cho Planner/Coder/Tester/Reviewer, Reviewer không nhận lại requirement,
Tester vòng sau nhận tóm tắt vòng trước và có thể bổ sung bằng chứng cho cùng patch."""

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

    async def test_coder_without_new_edits_stops_with_coder_no_progress(self):
        agents = Agents(pass_on_round=100, same_patch=True)
        output = await self.run_graph(agents, make_state(rounds=3))
        self.assertEqual([role for role, _ in agents.calls],
                         ["Analyst", "Planner", "Coder", "Tester", "Coder", "Tester", "Reviewer"])
        self.assertEqual(output["stop_reason"], "coder_no_progress")
        self.assertEqual(output["verdict"], "REJECT")
        self.assertEqual(output["rounds_completed"], 2)
        self.assertEqual([event["event"] for event in output["events"]].count("coder_no_progress"), 1)

    async def test_review_loop_uses_remaining_budget_when_coder_stalls_on_feedback(self):
        from raac.collaboration.levels.l3_collaboration import ChainLimits, WorkItem, initial_chain_state
        from raac.collaboration.topologies import get_topology

        class StallingLoopAgents(Agents):
            async def __call__(self, role, request):
                result = await super().__call__(role, request)
                if role == "Reviewer":
                    return RoleHandoff({
                        "decision": "request_changes",
                        "summary": "Needs local code fix",
                        "comments": [{"file": "app.py", "line": 1,
                                      "severity": "blocker",
                                      "message": "Still missing required behavior"}],
                        "covered_ac_ids": [],
                    }, {"patch_hash": request["artifacts"]["patch_hash"]})
                return result

        agents = StallingLoopAgents(same_patch=True)
        state = initial_chain_state(
            WorkItem(run_id="run-1", task_id="task-1", work_id="task-1", scope="task",
                     requirement="Return zero for empty input", baseline_ref="base-commit"),
            ChainLimits(max_rounds=3, hard_max_rounds=4, max_review_rounds=2,
                        timeout_seconds=10.0, agent_timeout_seconds=2.0),
            "chain_review_loop",
        )
        graph = build_chain_graph(ChainNodes(agents), topology=get_topology("chain_review_loop"))
        output = await graph.ainvoke(state, {"recursion_limit": 40})
        self.assertEqual([role for role, _ in agents.calls],
                         ["Analyst", "Planner", "Coder", "Tester", "Reviewer",
                          "Coder", "Tester", "Reviewer", "Coder", "Tester", "Reviewer"])
        self.assertEqual(output["verdict"], "REJECT")
        self.assertEqual(output["stop_reason"], "reviewer_rejected")
        self.assertEqual(output["rounds_completed"], 3)
        self.assertEqual(output["review_rounds"], 2)

    async def test_review_loop_allows_planner_replan_even_after_coder_stall(self):
        from raac.collaboration.levels.l3_collaboration import ChainLimits, WorkItem, initial_chain_state
        from raac.collaboration.topologies import get_topology

        class ReplanAfterStallAgents(Agents):
            async def __call__(self, role, request):
                if role == "Coder":
                    line = "v1" if request["round"] in (1, 2) else "v3"
                    self.calls.append((role, deepcopy(request)))
                    return RoleHandoff(
                        {"summary": line, "blockers": []},
                        {"patch": f"--- a/app.py\n+++ b/app.py\n@@ -1 +1 @@\n-old\n+{line}\n"},
                    )
                result = await super().__call__(role, request)
                if role == "Reviewer":
                    if request["round"] == 1:
                        return RoleHandoff({
                            "decision": "request_changes",
                            "summary": "Local fix needed",
                            "comments": [{"file": "app.py", "line": 1,
                                          "severity": "blocker",
                                          "message": "Fix local logic"}],
                            "covered_ac_ids": [],
                        }, {"patch_hash": request["artifacts"]["patch_hash"]})
                    if request["round"] == 2:
                        return RoleHandoff({
                            "decision": "request_changes",
                            "summary": "Needs architecture replan",
                            "comments": [{"file": None, "line": None,
                                          "severity": "blocker",
                                          "message": "Replan module boundary"}],
                            "covered_ac_ids": [],
                        }, {"patch_hash": request["artifacts"]["patch_hash"]})
                return result

        agents = ReplanAfterStallAgents()
        state = initial_chain_state(
            WorkItem(run_id="run-1", task_id="task-1", work_id="task-1", scope="task",
                     requirement="Return zero for empty input", baseline_ref="base-commit"),
            ChainLimits(max_rounds=3, hard_max_rounds=4, max_review_rounds=2,
                        timeout_seconds=10.0, agent_timeout_seconds=2.0),
            "chain_review_loop",
        )
        graph = build_chain_graph(ChainNodes(agents), topology=get_topology("chain_review_loop"))
        output = await graph.ainvoke(state, {"recursion_limit": 40})
        self.assertEqual([role for role, _ in agents.calls],
                         ["Analyst", "Planner", "Coder", "Tester", "Reviewer",
                          "Coder", "Tester", "Reviewer", "Planner", "Coder", "Tester", "Reviewer"])
        self.assertEqual(output["verdict"], "PASS")
        self.assertEqual(output["stop_reason"], "tests_and_review_passed")

    async def test_star_hub_terminates_on_final_reject_or_stop(self):
        from raac.collaboration.levels.l3_collaboration.hub_policy import hub_options

        star_state = {
            "limits": {"max_rounds": 3, "max_review_rounds": 2},
            "round_number": 1, "review_rounds": 0, "ac_catalog": {"AC1": "x"},
            "spec": {"ok": True}, "plan": {"ok": True}, "patch": "diff", "test_report": {"ok": True},
            "review_report": {"decision": "reject_final", "verdict": "REJECT"}, "verdict": "REJECT",
        }
        self.assertEqual(hub_options(star_state, tests_passed=True), (["finish"], "finish"))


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


def test_agent_contracts_empty_defaults_round_trip_safely():
    """Omitted optional fields with default='' must survive model_validate_json() -> model_dump() -> model_validate()."""
    import json
    from pydantic import BaseModel
    from raac.common import agent_contracts as ac

    for name in dir(ac):
        obj = getattr(ac, name)
        if isinstance(obj, type) and issubclass(obj, BaseModel) and obj is not BaseModel:
            for field_name, field_info in obj.model_fields.items():
                if field_info.default == "":
                    for meta in field_info.metadata:
                        assert getattr(meta, "min_length", None) in (None, 0), (
                            f"{name}.{field_name} has default='' but min_length={meta.min_length}"
                        )

    raw = json.dumps({
        "steps": [{"id": 1, "description": "Implement fix", "files": ["app.py"], "ac_ids": ["AC1"]}],
    })
    dumped = ac.parse_role_output("Planner", raw).model_dump()
    reparsed = ac.parse_role_output("Planner", dumped)
    assert reparsed.steps[0].id == 1
