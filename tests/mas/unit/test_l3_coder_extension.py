"""Tests for L3-only dynamic Coder call-budget extension based on real file-edit progress."""

from __future__ import annotations

from types import SimpleNamespace
from pathlib import Path

import pytest

from raac.harness.layer1_lifecycle.agent import AgentRunner


class _FakeUsage:
    def run_totals(self, _run_id):
        return {"prompt_tokens": 0, "completion_tokens": 0, "total_tokens": 0, "usage_complete": True}


class _FakeClient:
    def __init__(self, log_path: Path):
        self.log_path = log_path
        self.events: list[dict] = []
        self.usage = _FakeUsage()
        self.config = SimpleNamespace(resolve_role_models=lambda _m: None)

    def trace_event(self, context, event, **details):
        self.events.append({"event": event, **context, **details})


def _make_runner(
    tmp_path: Path,
    *,
    max_extra: int = 10,
    step: int = 5,
    tester_max_extra: int = 6,
    tester_step: int = 3,
):
    coder_spec = SimpleNamespace(
        id="coder", name="Coder", max_llm_calls=20,
        model=SimpleNamespace(ref="default"),
    )
    tester_spec = SimpleNamespace(
        id="tester", name="Tester", max_llm_calls=15,
        model=SimpleNamespace(ref="default"),
    )
    roles_map = {
        "coder": SimpleNamespace(spec=coder_spec, system_prompt="S", prompt_hash="h"),
        "tester": SimpleNamespace(spec=tester_spec, system_prompt="S", prompt_hash="h"),
    }
    registry = SimpleNamespace(
        version="0.25.0",
        roles={"coder": coder_spec, "tester": tester_spec},
        get=lambda name: roles_map[name.lower()],
    )
    workspace = SimpleNamespace(code_edit_count=0, test_edit_count=0)
    tools = SimpleNamespace(workspace=workspace)
    client = _FakeClient(tmp_path / "llm.jsonl")
    runner = AgentRunner(
        registry, client, tools, provenance={},
        l3_coder_max_extra_calls=max_extra, l3_coder_extension_step=step,
        l3_tester_max_extra_calls=tester_max_extra, l3_tester_extension_step=tester_step,
    )
    return runner, roles_map["coder"], workspace, client


def test_l3_coder_extends_when_making_file_edits_up_to_cap(tmp_path: Path):
    runner, role, workspace, client = _make_runner(tmp_path, max_extra=10, step=5)
    state = {"turn": 20, "call_budget": 20, "call_extensions": 0, "last_extension_edit_count": 0}
    ctx = {"level": "L3", "role": "Coder", "turn": 20}

    # Coder created/edited files during turns 1..19 -> grants first +5 (20 -> 25)
    workspace.code_edit_count = 4
    assert runner._effective_call_budget(state, role, ctx) == 25
    assert state["call_extensions"] == 5
    assert state["last_extension_edit_count"] == 4
    assert len(client.events) == 1 and client.events[-1]["event"] == "coder_budget_extended"

    # Turn 25 with MORE edits -> grants second +5 (25 -> 30, hitting +10 cap)
    state["turn"] = 25
    workspace.code_edit_count = 7
    assert runner._effective_call_budget(state, role, ctx) == 30
    assert state["call_extensions"] == 10
    assert len(client.events) == 2

    # Turn 30 even with more edits -> cap reached, no further extension
    state["turn"] = 30
    workspace.code_edit_count = 10
    assert runner._effective_call_budget(state, role, ctx) == 30
    assert state["call_extensions"] == 10
    assert len(client.events) == 2


def test_l3_coder_does_not_extend_when_stalled_without_new_edits(tmp_path: Path):
    runner, role, workspace, client = _make_runner(tmp_path, max_extra=10, step=5)
    state = {"turn": 20, "call_budget": 20, "call_extensions": 0, "last_extension_edit_count": 0}
    ctx = {"level": "L3", "role": "Coder", "turn": 20}

    # No edits made -> no extension
    workspace.code_edit_count = 0
    assert runner._effective_call_budget(state, role, ctx) == 20
    assert state["call_extensions"] == 0
    assert client.events == []

    # After 1 extension at edit_count=3, if Coder makes NO new edits up to turn 25 -> no 2nd extension
    workspace.code_edit_count = 3
    assert runner._effective_call_budget(state, role, ctx) == 25
    state["turn"] = 25
    assert runner._effective_call_budget(state, role, ctx) == 25
    assert state["call_extensions"] == 5


@pytest.mark.parametrize("level", ["L1", "L2"])
def test_non_l3_coder_never_extends_budget(tmp_path: Path, level: str):
    runner, role, workspace, client = _make_runner(tmp_path, max_extra=10, step=5)
    state = {"turn": 20, "call_budget": 20, "call_extensions": 0, "last_extension_edit_count": 0}
    ctx = {"level": level, "role": "Coder", "turn": 20}

    workspace.code_edit_count = 12
    assert runner._effective_call_budget(state, role, ctx) == 20
    assert state["call_extensions"] == 0
    assert client.events == []


def test_l3_tester_extends_when_making_test_edits_up_to_cap(tmp_path: Path):
    runner, _coder, workspace, client = _make_runner(tmp_path, tester_max_extra=6, tester_step=3)
    tester_role = runner.registry.get("Tester")
    state = {"turn": 14, "call_budget": 15, "call_extensions": 0, "last_extension_edit_count": 0}
    ctx = {"level": "L3", "role": "Tester", "turn": 14}

    # Before handoff turn (turn 13 of 15): does not extend early
    state["turn"] = 13
    workspace.test_edit_count = 2
    assert runner._effective_call_budget(state, tester_role, ctx) == 15
    assert state["call_extensions"] == 0

    # At handoff turn (14 of 15) with test edits -> grants first +3 (15 -> 18)
    state["turn"] = 14
    assert runner._effective_call_budget(state, tester_role, ctx) == 18
    assert state["call_extensions"] == 3
    assert state["last_extension_edit_count"] == 2
    assert len(client.events) == 1 and client.events[-1]["event"] == "tester_budget_extended"

    # At next handoff turn (17 of 18) with MORE test edits -> grants second +3 (18 -> 21, hitting +6 cap)
    state["turn"] = 17
    workspace.test_edit_count = 4
    assert runner._effective_call_budget(state, tester_role, ctx) == 21
    assert state["call_extensions"] == 6
    assert len(client.events) == 2

    # At handoff turn (20 of 21) even with more edits -> cap reached, no further extension
    state["turn"] = 20
    workspace.test_edit_count = 6
    assert runner._effective_call_budget(state, tester_role, ctx) == 21
    assert state["call_extensions"] == 6
    assert len(client.events) == 2


def test_l3_tester_does_not_extend_when_stalled_without_new_test_edits(tmp_path: Path):
    runner, _coder, workspace, client = _make_runner(tmp_path, tester_max_extra=6, tester_step=3)
    tester_role = runner.registry.get("Tester")
    state = {"turn": 14, "call_budget": 15, "call_extensions": 0, "last_extension_edit_count": 0}
    ctx = {"level": "L3", "role": "Tester", "turn": 14}

    # No test edits made -> no extension
    workspace.test_edit_count = 0
    assert runner._effective_call_budget(state, tester_role, ctx) == 15
    assert state["call_extensions"] == 0
    assert client.events == []

    # After 1 extension at test_edit_count=2, if Tester makes NO new test edits -> no 2nd extension
    workspace.test_edit_count = 2
    assert runner._effective_call_budget(state, tester_role, ctx) == 18
    state["turn"] = 17
    assert runner._effective_call_budget(state, tester_role, ctx) == 18
    assert state["call_extensions"] == 3


@pytest.mark.parametrize("level", ["L1", "L2"])
def test_non_l3_tester_never_extends_budget(tmp_path: Path, level: str):
    runner, _coder, workspace, client = _make_runner(tmp_path, tester_max_extra=6, tester_step=3)
    tester_role = runner.registry.get("Tester")
    state = {"turn": 14, "call_budget": 15, "call_extensions": 0, "last_extension_edit_count": 0}
    ctx = {"level": level, "role": "Tester", "turn": 14}

    workspace.test_edit_count = 5
    assert runner._effective_call_budget(state, tester_role, ctx) == 15
    assert state["call_extensions"] == 0
    assert client.events == []


def test_solution_architect_and_pm_prompts_include_ui_kit_guidance():
    from raac.registry.loader import load_registry

    reg = load_registry(Path("registry"))
    sa = reg.get("SolutionArchitect")
    pm = reg.get("ProjectManager")
    assert sa.spec.prompt_version == "pre-executor-v13"
    assert "Tailwind CSS" in sa.system_prompt and "lucide-react" in sa.system_prompt
    assert ".env.example" in sa.system_prompt and "cd <pkg>" in sa.system_prompt
    assert pm.spec.prompt_version == "pre-executor-v11"
    assert "UI kit" in pm.system_prompt


def test_choose_review_feedback_target_splits_coder_vs_planner():
    from raac.collaboration.levels.l3_collaboration.chain_nodes import choose_review_feedback_target

    targets = ("coder", "planner")

    # 1. Local security / code / test fix -> directly to coder
    local_review = {
        "comments": [{
            "file": "backend/src/AdminUserController.java", "line": 48,
            "category": "security_constraints", "severity": "blocker",
            "message": "Check ADMIN role before validating request body",
        }],
        "blocking_failures": ["Non-admin gets 400 instead of 403"],
    }
    assert choose_review_feedback_target(local_review, targets) == ("coder", "local_code_fix")

    # 2. Architecture consistency blocker -> planner
    arch_review = {
        "comments": [{
            "file": "frontend/src/App.tsx", "line": 12,
            "category": "architecture_consistency", "severity": "blocker",
            "message": "Module depends on forbidden layer",
        }],
    }
    assert choose_review_feedback_target(arch_review, targets) == ("planner", "architecture_consistency")

    # 3. Project-wide requirement gap (file=None) -> planner
    req_gap = {
        "comments": [{
            "file": None, "line": None,
            "category": "requirement_coverage", "severity": "blocker",
            "message": "Missing entire reporting workflow from specification",
        }],
    }
    assert choose_review_feedback_target(req_gap, targets) == ("planner", "project_wide_requirement_gap")

    # 4. Explicit replan phrase in blocking_issues -> planner
    replan_review = {
        "comments": [{
            "file": "src/foo.py", "line": 1,
            "category": "implementation_completeness", "severity": "blocker",
            "message": "Files are in the wrong file layout; need to move modules",
        }],
    }
    target, reason = choose_review_feedback_target(replan_review, targets)
    assert target == "planner" and reason.startswith("replan_signal:")


@pytest.mark.asyncio
async def test_chain_review_loop_routes_local_bug_to_coder_and_arch_bug_to_planner():
    from raac.collaboration.levels.l3_collaboration.chain_graph import build_chain_graph
    from raac.collaboration.levels.l3_collaboration.chain_nodes import ChainNodes
    from raac.collaboration.levels.l3_collaboration.chain_state import (
        ChainLimits, RoleHandoff, WorkItem, initial_chain_state,
    )
    from raac.collaboration.topologies import get_topology

    class _ScriptedRunner:
        def __init__(self, first_review_comments):
            self.calls: list[tuple[str, dict]] = []
            self.first_review_comments = first_review_comments
            self.review_count = 0

        async def __call__(self, role, request):
            self.calls.append((role, request))
            if role == "Analyst":
                return RoleHandoff({
                    "code_context": [{"path": "app.py", "symbol": "run", "note": "Do X"}],
                    "conflicts": [],
                    "assumptions": [],
                    "acceptance_criteria": ["Works"],
                    "constraints": [],
                }, {})
            if role == "Planner":
                ac_id = next(iter(request["artifacts"]["ac_catalog"]))
                return RoleHandoff({
                    "steps": [{"id": 1, "description": "Implement", "files": ["app.py"], "ac_ids": [ac_id]}],
                    "interface_contracts": {},
                }, {})
            if role == "Coder":
                rnd = request.get("round", 0)
                return RoleHandoff(
                    {"summary": f"round {rnd}", "blockers": []},
                    {
                        "patch": f"--- a/app.py\n+++ b/app.py\n@@ -1 +1 @@\n-old\n+v{rnd}\n",
                        "execution_evidence": [],
                        "repository_changes": [],
                    },
                )
            if role == "Tester":
                ph = request["artifacts"]["patch_hash"]
                ac_id = next(iter(request["artifacts"]["ac_catalog"]))
                return RoleHandoff(
                    {
                        "covered_ac_ids": [ac_id],
                        "failure_scope": "none",
                        "notes": [],
                    },
                    {
                        "patch_hash": ph,
                        "status": "passed",
                        "tests_run": 1,
                        "failed": 0,
                        "skipped": 0,
                        "test_cases": ["test_app.py::test_ok"],
                        "summary": "1 passed",
                    },
                )
            if role == "Reviewer":
                self.review_count += 1
                ph = request["artifacts"]["patch_hash"]
                ac_id = next(iter(request["artifacts"]["ac_catalog"]))
                if self.review_count == 1:
                    return RoleHandoff(
                        {
                            "decision": "request_changes",
                            "summary": "Fix issue",
                            "comments": self.first_review_comments,
                            "covered_ac_ids": [ac_id],
                        },
                        {"patch_hash": ph},
                    )
                return RoleHandoff(
                    {
                        "decision": "approve",
                        "summary": "LGTM",
                        "comments": [],
                        "covered_ac_ids": [ac_id],
                    },
                    {"patch_hash": ph},
                )
            raise AssertionError(f"Unexpected role: {role}")

    async def _run(comments):
        runner = _ScriptedRunner(comments)
        state = initial_chain_state(
            WorkItem(run_id="r1", task_id="t1", work_id="t1", scope="task", requirement="Do X", baseline_ref="base"),
            ChainLimits(max_rounds=3, hard_max_rounds=4, max_review_rounds=2, timeout_seconds=30.0, agent_timeout_seconds=10.0),
            "chain_review_loop",
        )
        graph = build_chain_graph(ChainNodes(runner), topology=get_topology("chain_review_loop"))
        out = await graph.ainvoke(state, {"recursion_limit": 40})
        return runner, out

    # Local security bug -> Reviewer goes straight to Coder (Planner called only once!)
    r_local, out_local = await _run([{
        "file": "app.py", "line": 10,
        "severity": "blocker", "message": "Check role before validating body",
    }])
    assert [role for role, _ in r_local.calls] == [
        "Analyst", "Planner", "Coder", "Tester", "Reviewer", "Coder", "Tester", "Reviewer",
    ]
    assert out_local["verdict"] == "PASS"
    sent_local = [e for e in out_local["events"] if e["event"] == "review_feedback_sent"]
    assert [(e["target"], e["routing_reason"]) for e in sent_local] == [("coder", "local_code_fix")]

    # Architecture issue -> Reviewer routes back to Planner -> Coder
    r_arch, out_arch = await _run([{
        "file": "app.py", "line": 1,
        "severity": "blocker", "message": "Wrong module boundary",
    }])
    assert [role for role, _ in r_arch.calls] == [
        "Analyst", "Planner", "Coder", "Tester", "Reviewer", "Planner", "Coder", "Tester", "Reviewer",
    ]
    assert out_arch["verdict"] == "PASS"
    sent_arch = [e for e in out_arch["events"] if e["event"] == "review_feedback_sent"]
    assert [(e["target"], e["routing_reason"]) for e in sent_arch] == [("planner", "replan_signal:module boundary")]

