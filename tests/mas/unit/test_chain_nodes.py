"""Run real LangGraph nodes with fake agents; no API or sandbox is used."""

import asyncio
import json
from copy import deepcopy
import time
import unittest

from langgraph.checkpoint.memory import InMemorySaver
from pydantic import ValidationError

from raac.collaboration.levels.l3_collaboration import (
    ChainLimits, ChainNodes, WorkItem, build_chain_graph, initial_chain_state,
)
from raac.collaboration.levels.l3_collaboration.chain_state import RoleHandoff, role_output_model
from raac.collaboration.topologies import get_topology
from raac.collaboration.handoff import project_spec


class FakeAgents:
    def __init__(self, *, pass_on_round=1, verdict="PASS", overrides=None):
        self.pass_on_round = pass_on_round
        self.verdict = verdict
        self.overrides = overrides or {}
        self.calls = []

    async def __call__(self, role, request):
        self.calls.append((role, deepcopy(request)))
        if role == "Analyst":
            output = {
                "code_context": [{"path": "app.py", "symbol": "f", "note": "Handle empty input"}],
                "conflicts": [],
                "assumptions": [],
                "acceptance_criteria": ["Empty input returns zero"],
                "constraints": [],
            }
        elif role == "Planner":
            output = {
                "steps": [
                    {
                        "id": 1,
                        "description": "Add an empty input guard; keep existing behavior",
                        "files": ["app.py"],
                        "ac_ids": ["AC1"],
                    }
                ],
                "interface_contracts": {},
            }
        elif role == "Environment":
            output = {"status": "ready", "summary": "Fake verified environment", "blocking_issues": []}
        elif role == "Coder":
            output = {
                "patch": f"--- a/app.py\n+++ b/app.py\n@@ -1 +1 @@\n-old\n+attempt_{request['round']}\n",
                "summary": "Add an empty input guard",
                "blockers": [],
            }
        elif role == "Tester":
            passed = request["round"] >= self.pass_on_round
            output = {
                "patch_hash": request["artifacts"]["patch_hash"],
                "status": "passed" if passed else "failed",
                "tests_run": 2,
                "failed": 0 if passed else 1,
                "skipped": 0,
                "test_cases": ["empty input", "non-empty input"],
                "covered_ac_ids": ["AC1"],
                "failure_scope": "none" if passed else "product",
                "notes": [] if passed else ["Empty input raises"],
                "summary": "Structured fake report, not a real test run",
            }
        else:
            rejected = self.verdict == "REJECT"
            output = {
                "patch_hash": request["artifacts"]["patch_hash"],
                "decision": "request_changes" if rejected else "approve",
                "summary": "Fake review",
                "comments": (
                    [{"severity": "blocker", "message": "Fixture review rejects this change"}]
                    if rejected
                    else []
                ),
                "covered_ac_ids": ["AC1"],
            }
        override = self.overrides.get(role)
        output = override(output, request) if override else output
        if isinstance(output, RoleHandoff) or not isinstance(output, dict):
            return output
        if role == "Coder":
            wire = {"summary": output["summary"], "blockers": list(output.get("blockers") or [])}
            runtime = {
                "patch": output["patch"],
                "execution_evidence": list(output.get("execution_evidence") or []),
                "repository_changes": list(output.get("repository_changes") or []),
            }
            return RoleHandoff(wire, runtime)
        if role == "Environment":
            return RoleHandoff(output, {"verified": True, "configuration": {"cwd": "."}})
        if role == "Tester":
            wire = {
                key: output[key]
                for key in ("covered_ac_ids", "failure_scope", "notes")
                if key in output
            }
            runtime = {
                key: output[key]
                for key in ("patch_hash", "status", "tests_run", "failed", "skipped", "test_cases", "summary")
                if key in output
            }
            return RoleHandoff(wire, runtime)
        if role == "Reviewer":
            wire = {
                key: output[key]
                for key in ("decision", "summary", "comments", "covered_ac_ids")
                if key in output
            }
            runtime = {"patch_hash": output["patch_hash"]} if "patch_hash" in output else {}
            return RoleHandoff(wire, runtime)
        return output


def make_state(*, run_id="run-1", work_id="task-1", scope="task", rounds=3):
    return initial_chain_state(
        WorkItem(
            run_id=run_id, task_id="task-1", work_id=work_id, scope=scope,
            requirement="Return zero for empty input", baseline_ref="base-commit",
        ),
        ChainLimits(
            max_rounds=rounds, hard_max_rounds=4,
            timeout_seconds=10.0, agent_timeout_seconds=2.0,
        ),
    )


class ChainNodeTests(unittest.IsolatedAsyncioTestCase):
    async def run_graph(self, agents, state=None, **node_options):
        state = state or make_state()
        graph = build_chain_graph(ChainNodes(agents, **node_options))
        return await graph.ainvoke(
            state, {"recursion_limit": 6 * state["limits"]["max_rounds"] + 16},
        )

    async def test_all_nodes_advertise_and_parse_the_shared_json_contract(self):
        class JsonAgents(FakeAgents):
            async def __call__(self, role, request):
                result = await super().__call__(role, request)
                if isinstance(result, RoleHandoff):
                    return RoleHandoff(json.dumps(result.output), result.runtime)
                return json.dumps(result)

        agents = JsonAgents()
        output = await self.run_graph(agents)
        self.assertEqual(output["result"]["verdict"], "PASS")
        self.assertEqual(len(agents.calls), 5)
        for role, request in agents.calls:
            self.assertEqual(request["output_schema"], role_output_model(role).model_json_schema())

    async def test_role_visibility_is_selected_by_chain_before_the_runner(self):
        class ObservedChanges(FakeAgents):
            async def __call__(self, role, request):
                output = await super().__call__(role, request)
                if role == "Coder":
                    patch = "--- a/app.py\n+++ b/app.py\n@@ -1 +1 @@\n-old\n+" + "x" * 2100 + str(request["round"]) + "\n"
                    return RoleHandoff(output.output, {**output.runtime,
                        "patch": patch,
                        "repository_changes": [{"path": "app.py", "deleted": False}]})
                return output

        agents = ObservedChanges(pass_on_round=2)
        state = make_state()
        original = deepcopy(state)
        output = await self.run_graph(agents, state)
        self.assertEqual(output["result"]["verdict"], "PASS")
        self.assertEqual([role for role, _ in agents.calls], [
            "Analyst", "Planner", "Coder", "Tester", "Coder", "Tester", "Reviewer"])
        for role, request in agents.calls:
            with self.subTest(role=role, round=request["round"]):
                if role in {"Environment", "Analyst", "Reviewer"}:
                    self.assertEqual(request["requirement"], original["work"]["requirement"])
                else:
                    self.assertNotIn("requirement", request)
                if role in {"Coder", "Tester", "Reviewer"}:
                    spec = request["artifacts"]["spec"]
                    # After the Planner, file anchors and resolved conflicts are Planner input only (d1a8675).
                    self.assertNotIn("code_context", spec)
                    self.assertNotIn("conflicts", spec)
                    self.assertEqual(spec, project_spec(output["spec"], role, has_plan=True))
                    if role == "Reviewer":
                        self.assertEqual(spec["assumptions"], output["spec"]["assumptions"])
                    self.assertEqual(request["artifacts"]["ac_catalog"], output["ac_catalog"])
                if role == "Tester":
                    self.assertEqual(request["artifacts"]["plan"], {
                        "interface_contracts": output["plan"]["interface_contracts"],
                    })
                    self.assertNotIn("patch", request["artifacts"])
                    self.assertEqual(request["incoming_message"]["patch_ref"], "artifacts.patch_context")
                    self.assertEqual(request["repository_changes"], [{"path": "app.py", "deleted": False}])
                elif role == "Reviewer":
                    self.assertEqual(request["artifacts"]["patch"], output["patch"])
                    self.assertIn("decisions", request["artifacts"]["plan"])
                elif role == "Coder" and request["round"] == 2:
                    self.assertIn("previous_patch_context", request["artifacts"])
                    self.assertEqual(request["artifacts"]["test_report"]["failed"], 1)
        self.assertIn("steps", output["plan"])
        self.assertIn("requirement", output["work"])
        self.assertEqual(state, original)
        self.assertEqual(output["result"]["repository_changes"], [{"path": "app.py", "deleted": False}])

    async def test_inherited_ac_ids_survive_string_ac_format(self):
        state = make_state()
        state["work"]["acceptance_criteria"] = [{"id": "ROOT9", "description": "Empty input returns zero"}]
        nodes = ChainNodes(FakeAgents())
        update = await nodes.analyst(state)
        self.assertEqual(update["ac_catalog"], {"ROOT9": "Empty input returns zero"})
        self.assertEqual(update["spec"]["acceptance_criteria"], ["Empty input returns zero"])
        self.assertTrue(update["spec"]["code_context"])

    async def test_missing_plan_coverage_is_not_invented(self):
        agents = FakeAgents(overrides={
            "Planner": lambda output, request: {
                **output,
                "steps": [{**output["steps"][0], "ac_ids": []}],
            }
        })
        output = await self.run_graph(agents)
        self.assertEqual(output["stop_reason"], "incomplete_plan")
        self.assertNotIn("Coder", [role for role, _ in agents.calls])

    async def test_pass_first_attempt_runs_all_roles_once(self):
        agents = FakeAgents()
        output = await self.run_graph(agents)
        self.assertEqual([role for role, _ in agents.calls], [
            "Analyst", "Planner", "Coder", "Tester", "Reviewer",
        ])
        self.assertEqual(output["result"]["verdict"], "PASS")
        self.assertEqual(output["rounds_completed"], 1)
        self.assertEqual((output["events"][0]["node"], output["events"][0]["event"]), ("hub", "hub_decision"))
        self.assertEqual(agents.calls[0][1]["incoming_message"]["from"], "Hub")
        self.assertEqual(output["stop_reason"], "tests_and_review_passed")
        self.assertEqual(output["events"][-1]["event"], "chain_stopped")

    async def test_adapter_error_code_is_recorded_without_exception_body(self):
        from raac.common.errors import AgentExecutionError

        def fail_coder(output, request):
            raise AgentExecutionError("invalid_coder_patch")

        output = await self.run_graph(FakeAgents(overrides={"Coder": fail_coder}))
        self.assertEqual(output["stop_reason"], "invalid_coder_patch")
        self.assertEqual(output["error"], {"node": "coder", "kind": "invalid_coder_patch"})

    async def test_retry_only_coder_tester_and_deliver_feedback(self):
        agents = FakeAgents(pass_on_round=2)
        output = await self.run_graph(agents)
        self.assertEqual([role for role, _ in agents.calls], [
            "Analyst", "Planner", "Coder", "Tester", "Coder", "Tester", "Reviewer",
        ])
        coders = [request for role, request in agents.calls if role == "Coder"]
        self.assertEqual(coders[0]["incoming_message"]["from"], "Planner")
        self.assertEqual(coders[1]["incoming_message"]["from"], "Tester")
        self.assertEqual(coders[1]["artifacts"]["test_report"]["failed"], 1)
        self.assertEqual([role for role, _ in agents.calls].count("Environment"), 0)
        self.assertEqual(output["rounds_completed"], 2)
        self.assertEqual(output["result"]["verdict"], "PASS")

    async def test_review_approval_at_cap_passes_even_when_tests_fail(self):
        agents = FakeAgents(pass_on_round=100)
        output = await self.run_graph(agents, make_state(rounds=3))
        roles = [role for role, _ in agents.calls]
        self.assertEqual(roles.count("Environment"), 0)
        self.assertEqual(roles.count("Coder"), 3)
        self.assertEqual(roles.count("Tester"), 3)
        self.assertEqual(roles.count("Reviewer"), 1)
        self.assertEqual(output["review_report"]["verdict"], "PASS")
        self.assertEqual(output["verdict"], "REJECT")
        self.assertEqual(output["stop_reason"], "max_rounds_reached")

    async def test_review_rejection_does_not_restart_coder(self):
        output = await self.run_graph(FakeAgents(verdict="REJECT"))
        self.assertEqual(output["rounds_completed"], 1)
        self.assertEqual(output["verdict"], "REJECT")
        self.assertEqual(output["stop_reason"], "reviewer_rejected")

    async def test_zero_tests_missing_coverage_or_blockers_cannot_pass(self):
        tester_failures = (
            {"tests_run": 0, "test_cases": []},
            {"tests_run": 1, "skipped": 1, "test_cases": []},
            {"status": "failed", "tests_run": 1, "failed": 1},
        )
        for changes in tester_failures:
            with self.subTest(tester=changes):
                agents = FakeAgents(overrides={
                    "Tester": lambda output, request, ch=changes: {**output, **ch},
                })
                output = await self.run_graph(agents, make_state(rounds=1))
                self.assertEqual(output["verdict"], "REJECT")
                self.assertFalse(output["tests_passed"])
                self.assertEqual(output["stop_reason"], "max_rounds_reached")

        # Passing real run_tests wins even if Tester omits covered_ac_ids or records notes.
        agents_ok = FakeAgents(overrides={
            "Tester": lambda output, request: {**output, "covered_ac_ids": [], "notes": ["non-blocking note"]},
        })
        output_ok = await self.run_graph(agents_ok, make_state(rounds=1))
        self.assertTrue(output_ok["tests_passed"])
        self.assertEqual(output_ok["verdict"], "PASS")

        # Reviewer missing coverage or blocker comments still causes REJECT.
        for rev_changes in (
            {"covered_ac_ids": []},
            {"decision": "request_changes", "comments": [{"severity": "blocker", "message": "Unresolved requirement"}]},
        ):
            with self.subTest(reviewer=rev_changes):
                agents_rev = FakeAgents(overrides={
                    "Reviewer": lambda output, request, ch=rev_changes: {**output, **ch},
                })
                output_rev = await self.run_graph(agents_rev, make_state(rounds=1))
                self.assertEqual(output_rev["verdict"], "REJECT")

    async def test_an_observed_run_without_test_names_passes_but_skips_alone_do_not(self):
        """Django's runtests.py reports counts without names; that used to force retries until max_rounds."""
        for tests_run, skipped, passes in ((377, 0, True), (1, 1, False)):  # 1 run, 1 skipped: nothing really executed
            with self.subTest(tests_run=tests_run, skipped=skipped):
                agents = FakeAgents(overrides={
                    "Tester": lambda output, request, tr=tests_run, sk=skipped: {
                        **output, "tests_run": tr, "skipped": sk, "test_cases": []
                    },
                })
                output = await self.run_graph(agents, make_state(rounds=1))
                self.assertEqual(output["tests_passed"], passes)
                self.assertEqual(output["verdict"], "PASS" if passes else "REJECT")

    async def test_old_patch_test_or_review_is_rejected(self):
        for role, reason in (("Tester", "stale_test_report"), ("Reviewer", "stale_review_report")):
            with self.subTest(role=role):
                agents = FakeAgents(overrides={
                    role: lambda output, request: {**output, "patch_hash": "old"},
                })
                output = await self.run_graph(agents)
                self.assertEqual(output["result"]["status"], "aborted")
                self.assertEqual(output["stop_reason"], reason)

    async def test_invalid_json_stops_without_running_downstream_roles(self):
        agents = FakeAgents(overrides={"Planner": lambda output, request: "not JSON"})
        output = await self.run_graph(agents)
        self.assertEqual(output["stop_reason"], "invalid_output")
        self.assertEqual([role for role, _ in agents.calls], ["Analyst", "Planner"])

    async def test_plan_cannot_drop_acceptance_criteria(self):
        agents = FakeAgents(overrides={
            "Planner": lambda output, request: {
                **output,
                "steps": [{**output["steps"][0], "ac_ids": ["AC-other"]}],
            },
        })
        output = await self.run_graph(agents)
        self.assertEqual(output["stop_reason"], "incomplete_plan")

    async def test_plan_steps_must_cover_actual_ac_even_when_global_list_claims_coverage(self):
        agents = FakeAgents(overrides={
            "Planner": lambda output, request: {**output, "steps": [
                {**output["steps"][0], "ac_ids": ["AC-other"]}]},
        })
        output = await self.run_graph(agents)
        self.assertEqual(output["stop_reason"], "incomplete_plan")
        self.assertNotIn("Coder", [role for role, _ in agents.calls])

    async def test_plan_cannot_repeat_step_ids(self):
        agents = FakeAgents(overrides={
            "Planner": lambda output, request: {**output, "steps": output["steps"] * 2},
        })
        output = await self.run_graph(agents)
        self.assertEqual(output["stop_reason"], "invalid_output")

    async def test_inherited_criteria_replace_the_analyst_criteria(self):
        state = make_state(scope="subtask", work_id="subtask-1")
        state["work"]["acceptance_criteria"] = [
            {"id": "FR-1.AC1", "description": "Must preserve this requirement"},
        ]
        update = await ChainNodes(FakeAgents()).analyst(state)
        self.assertEqual(update["ac_catalog"], {"FR-1.AC1": "Must preserve this requirement"})
        self.assertEqual(update["spec"]["acceptance_criteria"], ["Must preserve this requirement"])

    async def test_patch_change_invalidates_previous_test_and_review(self):
        agents = FakeAgents()
        nodes = ChainNodes(agents)
        state = make_state()
        state.update(await nodes.analyst(state))
        state.update(await nodes.planner(state))
        state.update(await nodes.coder(state))
        old_hash = state["patch_hash"]
        state.update(await nodes.tester(state))
        state["review_report"] = {"patch_hash": old_hash, "verdict": "PASS"}
        state.update(await nodes.coder(state))
        self.assertNotEqual(state["patch_hash"], old_hash)
        self.assertIsNone(state["test_report"])
        self.assertIsNone(state["review_report"])
        self.assertFalse(state["tests_passed"])

    async def test_budget_guard_stops_between_agents(self):
        agents = FakeAgents()
        output = await self.run_graph(
            agents, budget_guard=lambda state: len(agents.calls) < 2,
        )
        self.assertEqual(output["stop_reason"], "budget_exceeded")
        self.assertNotIn("Coder", [role for role, _ in agents.calls])

    async def test_deadline_and_agent_timeout_end_run(self):
        state = make_state()
        state["deadline_at"] = time.time() - 1
        agents = FakeAgents()
        output = await self.run_graph(agents, state)
        self.assertEqual(output["stop_reason"], "timeout")
        self.assertEqual(agents.calls, [])

        ready = FakeAgents()

        async def slow_agent(role, request):
            if role == "Environment":  # has no agent timeout; the first timed role is Analyst
                return await ready(role, request)
            await asyncio.sleep(1)

        state = make_state()
        state["limits"]["agent_timeout_seconds"] = 0.01
        output = await self.run_graph(slow_agent, state)
        self.assertEqual(output["stop_reason"], "timeout")

    async def test_test_infrastructure_error_is_not_a_code_retry(self):
        agents = FakeAgents(overrides={
            "Tester": lambda output, request: {**output, "status": "error"},
        })
        output = await self.run_graph(agents)
        self.assertEqual(output["stop_reason"], "test_execution_error")
        self.assertEqual(output["rounds_completed"], 1)
        self.assertIsNotNone(output["test_report"])
        self.assertNotIn("Reviewer", [role for role, _ in agents.calls])

    async def test_adapter_errors_are_sanitized(self):
        async def broken_agent(role, request):
            raise RuntimeError("SECRET-EXAMPLE should not reach events or result")

        output = await self.run_graph(broken_agent)
        self.assertEqual(output["stop_reason"], "agent_error")
        self.assertNotIn("SECRET-EXAMPLE", repr(output))

    async def test_reused_graph_does_not_inherit_another_work_items_state(self):
        agents = FakeAgents(pass_on_round=2)
        graph = build_chain_graph(ChainNodes(agents))
        first = await graph.ainvoke(make_state(), {"recursion_limit": 24})
        second = await graph.ainvoke(
            make_state(run_id="run-2", scope="subtask", work_id="subtask-2"),
            {"recursion_limit": 24},
        )
        self.assertEqual(first["rounds_completed"], second["rounds_completed"])
        self.assertTrue(all(event["run_id"] == "run-2" for event in second["events"]))
        self.assertEqual(second["result"]["scope"], "subtask")
        self.assertEqual(second["result"]["work_id"], "subtask-2")

    async def test_graph_checkpoint_resume_keeps_round_and_feedback(self):
        agents = FakeAgents(pass_on_round=2)
        saver = InMemorySaver()
        graph = build_chain_graph(ChainNodes(agents), checkpointer=saver)
        config = {"configurable": {"thread_id": "run-1:task-1"}, "recursion_limit": 24}
        interrupted = await graph.ainvoke(make_state(), config, interrupt_after=["tester"])
        self.assertEqual(interrupted["rounds_completed"], 1)
        completed = await graph.ainvoke(None, config)
        self.assertEqual(completed["verdict"], "PASS")
        self.assertEqual(completed["rounds_completed"], 2)
        self.assertEqual([role for role, _ in agents.calls].count("Analyst"), 1)
        self.assertEqual([role for role, _ in agents.calls].count("Coder"), 2)
        self.assertEqual([role for role, _ in agents.calls].count("Environment"), 0)


class ReviewLoopNodeTests(unittest.IsolatedAsyncioTestCase):
    async def run_loop(self, agents, *, rounds=3, review_rounds=2):
        state = initial_chain_state(
            WorkItem(run_id="run-1", task_id="task-1", work_id="task-1", scope="task",
                     requirement="Return zero for empty input", baseline_ref="base-commit"),
            ChainLimits(max_rounds=rounds, hard_max_rounds=4, max_review_rounds=review_rounds,
                        timeout_seconds=10.0, agent_timeout_seconds=2.0),
            "chain_review_loop",
        )
        graph = build_chain_graph(ChainNodes(agents), topology=get_topology("chain_review_loop"))
        return await graph.ainvoke(state, {"recursion_limit": 6 * rounds + 16})

    @staticmethod
    def reject_until(round_number, *, comments=None, blocking_issues=None):
        def override(output, request):
            rejected = request["round"] < round_number
            return {
                **output,
                "decision": "request_changes" if rejected else "approve",
                "comments": (comments if comments is not None else [{"severity": "blocker", "message": "Handle None too"}]) if rejected else [],
            }
        return override

    async def test_reviewer_local_code_rejection_sends_feedback_directly_to_coder(self):
        agents = FakeAgents(overrides={"Reviewer": self.reject_until(2, comments=[{
            "file": "app/controller.py", "line": 42,
            "severity": "blocker", "message": "Check ADMIN role before validating request body",
        }])})
        output = await self.run_loop(agents)
        self.assertEqual([role for role, _ in agents.calls], [
            "Analyst", "Planner", "Coder", "Tester", "Reviewer",
            "Coder", "Tester", "Reviewer",
        ])
        second_coder = [request for role, request in agents.calls if role == "Coder"][1]
        self.assertEqual(second_coder["incoming_message"]["from"], "Reviewer")
        self.assertEqual(second_coder["artifacts"]["review_report"]["verdict"], "REJECT")
        second_tester = [request for role, request in agents.calls if role == "Tester"][1]
        self.assertEqual(second_tester["artifacts"]["review_reports"][0]["decision"], "request_changes")
        self.assertIn("Check ADMIN role", second_tester["artifacts"]["review_reports"][0]["comments"][0]["message"])
        self.assertIn("coder_report", second_tester["artifacts"])
        self.assertIn("previous_test_round", second_tester["artifacts"])
        first_reviewer = [request for role, request in agents.calls if role == "Reviewer"][0]
        self.assertIn("coder_report", first_reviewer["artifacts"])
        self.assertEqual(output["verdict"], "PASS")
        self.assertEqual(output["rounds_completed"], 2)
        self.assertEqual(output["result"]["topology"], "chain_review_loop")
        sent = [event for event in output["events"] if event["event"] == "review_feedback_sent"]
        self.assertEqual([(e["target"], e["topology"]) for e in sent], [("coder", "chain_review_loop")])
        self.assertEqual(sent[0]["routing_reason"], "local_code_fix")
        self.assertIsNone(output["review_feedback"])

    async def test_reviewer_architecture_rejection_sends_feedback_back_to_planner(self):
        agents = FakeAgents(overrides={"Reviewer": self.reject_until(2, comments=[{
            "file": None, "line": None,
            "severity": "blocker", "message": "Files placed in wrong module boundary; replan file layout",
        }])})
        output = await self.run_loop(agents)
        self.assertEqual([role for role, _ in agents.calls], [
            "Analyst", "Planner", "Coder", "Tester", "Reviewer",
            "Planner", "Coder", "Tester", "Reviewer",
        ])
        second_planner = [request for role, request in agents.calls if role == "Planner"][1]
        self.assertEqual(second_planner["incoming_message"]["from"], "Reviewer")
        self.assertEqual(second_planner["artifacts"]["review_report"]["verdict"], "REJECT")
        second_coder = [request for role, request in agents.calls if role == "Coder"][1]
        self.assertEqual(second_coder["incoming_message"]["from"], "Planner")
        second_tester = [request for role, request in agents.calls if role == "Tester"][1]
        self.assertEqual(second_tester["artifacts"]["review_reports"][0]["decision"], "request_changes")
        self.assertIn("replan file layout", second_tester["artifacts"]["review_reports"][0]["comments"][0]["message"])
        self.assertEqual(output["verdict"], "PASS")
        self.assertEqual(output["rounds_completed"], 2)
        sent = [event for event in output["events"] if event["event"] == "review_feedback_sent"]
        self.assertEqual([(e["target"], e["topology"]) for e in sent], [("planner", "chain_review_loop")])
        self.assertTrue(sent[0]["routing_reason"].startswith("replan_signal:"))
        self.assertIsNone(output["review_feedback"])

    async def test_review_feedback_budget_resets_coder_round_cap(self):
        agents = FakeAgents(verdict="REJECT")
        output = await self.run_loop(agents, rounds=2, review_rounds=2)
        roles = [role for role, _ in agents.calls]
        self.assertEqual((roles.count("Planner"), roles.count("Coder"), roles.count("Reviewer")), (1, 3, 3))
        self.assertEqual(output["verdict"], "REJECT")
        self.assertEqual(output["stop_reason"], "reviewer_rejected")
        self.assertEqual(output["rounds_completed"], 3)
        self.assertEqual(output["review_rounds"], 2)

    async def test_review_feedback_rounds_have_their_own_cap(self):
        agents = FakeAgents(verdict="REJECT")
        output = await self.run_loop(agents, rounds=4, review_rounds=1)
        roles = [role for role, _ in agents.calls]
        self.assertEqual((roles.count("Planner"), roles.count("Coder"), roles.count("Reviewer")), (1, 2, 2))
        self.assertEqual(output["review_rounds"], 1)
        sent = [e for e in output["events"] if e["event"] == "review_feedback_sent"]
        self.assertEqual([(e["review_round"], e["max_review_rounds"]) for e in sent], [(1, 1)])
        self.assertEqual(output["stop_reason"], "reviewer_rejected")

    async def test_zero_review_rounds_disables_the_feedback_edge(self):
        agents = FakeAgents(verdict="REJECT")
        output = await self.run_loop(agents, review_rounds=0)
        roles = [role for role, _ in agents.calls]
        self.assertEqual((roles.count("Coder"), roles.count("Reviewer")), (1, 1))
        self.assertEqual(output["review_rounds"], 0)

    async def test_failing_tests_do_not_use_the_review_loop(self):
        agents = FakeAgents(pass_on_round=100)
        output = await self.run_loop(agents, rounds=2)
        roles = [role for role, _ in agents.calls]
        self.assertEqual(roles.count("Reviewer"), 1)
        self.assertEqual(output["stop_reason"], "max_rounds_reached")

    async def test_test_side_failure_loops_to_coder_when_reviewer_requests_changes(self):
        tester_calls = {"n": 0}

        def harness_then_pass(output, request):
            tester_calls["n"] += 1
            if tester_calls["n"] == 1:
                return {**output, "status": "failed", "failed": 1, "failure_scope": "test_harness",
                        "notes": ["PostgreSQL rejected JVM timezone"]}
            return {**output, "status": "passed", "failed": 0, "failure_scope": "none", "notes": []}

        agents = FakeAgents(overrides={
            "Tester": harness_then_pass,
            "Reviewer": self.reject_until(2, comments=[{
                "file": "backend/pom.xml", "line": None,
                "severity": "blocker", "message": "Set -Duser.timezone=UTC in surefire argLine",
            }]),
        })
        output = await self.run_loop(agents, rounds=2, review_rounds=2)
        self.assertEqual([role for role, _ in agents.calls], [
            "Analyst", "Planner", "Coder", "Tester", "Reviewer",
            "Coder", "Tester", "Reviewer",
        ])
        self.assertEqual(output["verdict"], "PASS")
        self.assertEqual(output["stop_reason"], "tests_and_review_passed")

    async def test_plain_chain_never_loops_back_from_reviewer(self):
        agents = FakeAgents(verdict="REJECT")
        graph = build_chain_graph(ChainNodes(agents))
        output = await graph.ainvoke(make_state(rounds=3), {"recursion_limit": 40})
        self.assertEqual([role for role, _ in agents.calls].count("Coder"), 1)
        self.assertEqual(output["topology_id"], "chain")


class ChainInputTests(unittest.TestCase):
    def test_invalid_round_limits_rejected(self):
        for rounds in (0, -1, True, "2", 5):
            with self.subTest(rounds=rounds):
                with self.assertRaises(ValidationError):
                    ChainLimits(
                        max_rounds=rounds, hard_max_rounds=4,
                        timeout_seconds=10.0, agent_timeout_seconds=2.0,
                    )


class CoderReportHandoffTests(unittest.IsolatedAsyncioTestCase):
    REPORT = {
        "summary": "Step 1 done: guard added (round 2)\nStep 2 blocked: no API for it",
        "blockers": ["no API for it"],
    }

    class ReportingAgents(FakeAgents):
        async def __call__(self, role, request):
            result = await super().__call__(role, request)
            if role == "Coder":
                number = request["round"]
                return RoleHandoff(
                    {
                        "summary": f"Step 1 done: guard added (round {number})\nStep 2 blocked: no API for it",
                        "blockers": ["no API for it"],
                    },
                    result.runtime,
                )
            return result

    async def test_report_goes_to_tester_and_reviewer_and_back_to_the_coder_on_retry(self):
        agents = self.ReportingAgents(pass_on_round=2)
        state = make_state()
        graph = build_chain_graph(ChainNodes(agents))
        output = await graph.ainvoke(state, {"recursion_limit": 40})
        coders = [request for role, request in agents.calls if role == "Coder"]
        self.assertIsNone(coders[0]["artifacts"]["previous_coder_report"])
        self.assertEqual(
            coders[1]["artifacts"]["previous_coder_report"],
            {"summary": "Step 1 done: guard added (round 1)\nStep 2 blocked: no API for it", "blockers": ["no API for it"]},
        )
        testers = [request for role, request in agents.calls if role == "Tester"]
        self.assertIn("Step 2 blocked: no API for it", testers[0]["artifacts"]["coder_summary"])
        reviewer = [request for role, request in agents.calls if role == "Reviewer"][0]
        self.assertIn("round 2", reviewer["artifacts"]["coder_summary"])
        self.assertEqual(output["coder_report"], self.REPORT)
        self.assertEqual(output["result"]["coder_report"], self.REPORT)

    async def test_l3_task_artifact_single_source_of_truth(self):
        task_artifact = {
            "id": "T1",
            "title": "Guard empty",
            "acceptance_criteria": [{"id": "FR-1.AC1", "given": "empty", "when": "call", "then": "zero"}],
        }
        state = initial_chain_state(
            WorkItem(
                run_id="run-art", task_id="task-1", work_id="task-1", scope="task",
                requirement="RAW_MARKDOWN", baseline_ref="base-commit",
                task_artifact=task_artifact,
            ),
            ChainLimits(max_rounds=2, hard_max_rounds=4, timeout_seconds=10.0, agent_timeout_seconds=2.0),
        )
        agents = FakeAgents(overrides={
            "Analyst": lambda out, req: {**out, "acceptance_criteria": [], "constraints": []},
            "Planner": lambda out, req: {**out, "steps": [{**out["steps"][0], "ac_ids": ["FR-1.AC1"]}]},
            "Tester": lambda out, req: {**out, "covered_ac_ids": ["FR-1.AC1"]},
            "Reviewer": lambda out, req: {**out, "covered_ac_ids": ["FR-1.AC1"]},
        })
        output = await build_chain_graph(ChainNodes(agents)).ainvoke(state, {"recursion_limit": 30})
        self.assertEqual(output["verdict"], "PASS")
        self.assertEqual(output["ac_catalog"], {"FR-1.AC1": "Given empty, when call, then zero"})
        for role, req in agents.calls:
            self.assertNotIn("requirement", req, role)
            self.assertEqual(req["artifacts"]["task"], task_artifact, role)
            self.assertNotIn("task_artifact", req, role)  # sent once, as artifacts.task
            self.assertNotIn("ac_catalog", req["artifacts"], role)
