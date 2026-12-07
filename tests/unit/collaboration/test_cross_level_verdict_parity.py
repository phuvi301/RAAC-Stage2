"""Cross-level parity tests for role verdicts across L1, L2, and L3."""
from __future__ import annotations

from copy import deepcopy
from pathlib import Path
from typing import Any

import pytest

from raac.collaboration import Engine
from raac.collaboration.levels.l1_fixed import L1Fixed
from raac.collaboration.levels.l2_routing import L2Routing
from raac.collaboration.levels.l3_collaboration import (
    ChainLimits,
    ChainNodes,
    WorkItem,
    build_chain_graph,
    build_collaboration_graph,
    coordinate_chain,
    initial_chain_state,
)
from raac.collaboration.levels.l3_collaboration.hub_policy import hub_options
from raac.collaboration.role_verdicts import compute_patch_hash
from raac.common.agent_contracts import RoleHandoff
from raac.registry import load_registry

ROOT = Path(__file__).resolve().parents[3]


def _l3_state(*, topology="chain", rounds=2, baseline_ref="base-commit"):
    return initial_chain_state(
        WorkItem(
            run_id=f"parity-{topology}",
            task_id="t-parity",
            work_id="t-parity",
            scope="task",
            requirement="Return zero for empty input",
            baseline_ref=baseline_ref,
        ),
        ChainLimits(
            max_rounds=rounds,
            hard_max_rounds=max(rounds, 2),
            max_review_rounds=0,
            max_dispatches=10,
            timeout_seconds=10.0,
            agent_timeout_seconds=2.0,
        ),
        topology_id=topology,
    )


class ParityRunner:
    """Identical scripted role runner usable by Engine (L1/L2) and ChainNodes (L3)."""

    def __init__(self, scenario: str):
        self.scenario = scenario
        self.calls: list[str] = []

    async def __call__(self, role: str, request: dict):
        self.calls.append(role)
        patch = "--- a/app.py\n+++ b/app.py\n@@ -1 +1 @@\n-old\n+new\n"
        patch_hash = request.get("artifacts", {}).get("patch_hash") or compute_patch_hash(patch, "base-commit")

        if role == "Router":
            return {
                "selected_roles": ["Analyst", "Planner", "Coder", "Tester", "Reviewer"],
                "skipped": [{"role": "Security Reviewer", "reason": "no security surface"}],
                "reason": "full pass",
            }
        if role == "Analyst":
            return {
                "code_context": [{"path": "app.py", "symbol": "f", "note": "Return zero"}],
                "conflicts": [],
                "assumptions": [],
                "acceptance_criteria": ["Empty input returns zero"],
                "constraints": [],
            }
        if role == "Planner":
            ac_ids = [] if self.scenario == "incomplete_plan" else ["AC1"]
            return {
                "steps": [{"id": 1, "description": "Edit app.py", "files": ["app.py"], "ac_ids": ac_ids}],
                "interface_contracts": {},
            }
        if role == "Coder":
            return RoleHandoff(
                {"summary": "edited app.py", "blockers": []},
                {"patch": patch, "repository_changes": [{"path": "app.py", "deleted": False}]},
            )
        if role == "Tester":
            if self.scenario == "test_execution_error":
                out = {
                    "covered_ac_ids": ["AC1"],
                    "failure_scope": "product",
                    "notes": ["crash"],
                }
                return RoleHandoff(out, {"patch_hash": patch_hash, "status": "error", "tests_run": 0, "failed": 0, "summary": "crash"})
            if self.scenario == "all_skipped":
                out = {
                    "covered_ac_ids": ["AC1"],
                    "failure_scope": "none",
                    "notes": [],
                }
                return RoleHandoff(out, {"patch_hash": patch_hash, "status": "passed", "tests_run": 1, "failed": 0, "skipped": 1, "summary": "skip"})
            if self.scenario == "test_side_failure":
                out = {
                    "covered_ac_ids": ["AC1"],
                    "failure_scope": "generated_test",
                    "notes": ["broken test"],
                }
                return RoleHandoff(out, {"patch_hash": patch_hash, "status": "failed", "tests_run": 1, "failed": 1, "summary": "bad test"})
            if self.scenario == "test_failed":
                out = {
                    "covered_ac_ids": ["AC1"],
                    "failure_scope": "product",
                    "notes": ["assertion failed"],
                }
                return RoleHandoff(out, {"patch_hash": patch_hash, "status": "failed", "tests_run": 1, "failed": 1, "summary": "failed"})
            covered = [] if self.scenario == "missing_tester_ac" else ["AC1"]
            report_hash = "wrong-hash" if self.scenario == "stale_test_report" else patch_hash
            out = {
                "covered_ac_ids": covered,
                "failure_scope": "none",
                "notes": [],
            }
            return RoleHandoff(out, {"patch_hash": report_hash, "status": "passed", "tests_run": 1, "failed": 0, "skipped": 0, "summary": "ok"})
        if role == "Reviewer":
            covered = [] if self.scenario == "missing_reviewer_ac" else ["AC1"]
            rev_hash = "wrong-hash" if self.scenario == "stale_review_report" else patch_hash
            return RoleHandoff(
                {
                    "decision": "approve",
                    "summary": "reviewed",
                    "comments": [],
                    "covered_ac_ids": covered,
                },
                {"patch_hash": rev_hash},
            )
        raise AssertionError(f"Unexpected role {role!r}")


@pytest.mark.asyncio
async def test_l3_chain_does_not_retry_coder_on_test_side_failure():
    runner = ParityRunner("test_side_failure")
    state = _l3_state(topology="chain", rounds=2)
    graph = build_chain_graph(ChainNodes(runner))
    out = await graph.ainvoke(state, {"recursion_limit": 28})
    assert runner.calls.count("Coder") == 1
    assert out["stop_reason"] == "test_side_failure"
    assert out["verdict"] == "REJECT"


@pytest.mark.asyncio
async def test_l3_star_hub_does_not_dispatch_coder_on_test_side_failure():
    base_state = {
        "limits": {"max_rounds": 3, "max_review_rounds": 0},
        "round_number": 1,
        "rounds_completed": 1,
        "review_rounds": 0,
        "spec": {"ok": True},
        "plan": {"ok": True},
        "patch": "diff",
        "test_report": {"failure_scope": "test_harness", "status": "failed"},
        "review_report": None,
        "ac_catalog": {"AC1": "x"},
    }
    assert hub_options(deepcopy(base_state), tests_passed=False) == (["reviewer"], "reviewer")
    assert hub_options(
        {**base_state, "review_report": {"verdict": "REJECT", "covered_ac_ids": ["AC1"]}},
        tests_passed=False,
    ) == (["finish"], "finish")

    decision = coordinate_chain(
        {"version": "v1", "max_rounds": 2, "hard_max_rounds": 2},
        topology="star",
        hub_mode="rules",
        max_dispatches=10,
    )
    runner = ParityRunner("test_side_failure")
    graph = build_collaboration_graph(decision, ChainNodes(runner))
    out = await graph.ainvoke(_l3_state(topology="star", rounds=2), {"recursion_limit": 28})
    assert runner.calls.count("Coder") == 1
    assert out["result"]["stop_reason"] == "test_side_failure"
    assert out["result"]["verdict"] == "REJECT"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "scenario,expected_verdict,expected_abort_reason",
    [
        ("clean_pass", "PASS", None),
        ("all_skipped", "REJECT", None),
        ("missing_tester_ac", "PASS", None),
        ("test_failed", "REJECT", None),
        ("missing_reviewer_ac", "REJECT", None),
        ("incomplete_plan", None, "incomplete_plan"),
        ("test_execution_error", None, "test_execution_error"),
        ("stale_test_report", None, "stale_test_report"),
        ("stale_review_report", None, "stale_review_report"),
    ],
)
async def test_l1_l2_l3_agree_on_identical_role_outputs(
    scenario: str, expected_verdict: str | None, expected_abort_reason: str | None
):
    registry = load_registry(ROOT / "registry")
    task = {
        "task_id": "t-parity",
        "requirement": "Return zero for empty input",
        "baseline_ref": "base-commit",
    }

    l1_res = await Engine(registry=registry, runner=ParityRunner(scenario)).run(
        run_id=f"l1-{scenario}",
        task=deepcopy(task),
        level=L1Fixed(),
        config={"max_rounds": 1, "hard_max_rounds": 1},
    )
    l2_res = await Engine(registry=registry, runner=ParityRunner(scenario)).run(
        run_id=f"l2-{scenario}",
        task=deepcopy(task),
        level=L2Routing(),
        config={"version": "l2-routing-v1"},
    )
    l3_out = await build_chain_graph(ChainNodes(ParityRunner(scenario))).ainvoke(
        _l3_state(topology="chain", rounds=1), {"recursion_limit": 22}
    )

    assert l1_res.result["verdict"] == expected_verdict
    assert l2_res.result["verdict"] == expected_verdict
    assert l3_out["result"]["verdict"] == expected_verdict

    if expected_abort_reason is not None:
        assert l1_res.result["stop_reason"] == expected_abort_reason
        assert l2_res.result["stop_reason"] == expected_abort_reason
        assert l3_out["result"]["stop_reason"] == expected_abort_reason


@pytest.mark.asyncio
async def test_l1_l2_l3_retry_coder_on_product_test_execution_error_and_recover():
    """When Tester errors with failure_scope='product' and rounds remain, all levels retry Coder."""

    class RecoveringRunner:
        def __init__(self):
            self.calls: list[str] = []
            self.coder_round = 0

        async def __call__(self, role: str, request: dict[str, Any]):
            self.calls.append(role)
            patch = f"diff --git a/app.py b/app.py\n--- a/app.py\n+++ b/app.py\n@@ -1 +1 @@\n-x\n+y{self.coder_round}\n"
            patch_hash = compute_patch_hash(patch, "base-commit")
            if role == "Router":
                return {
                    "selected_roles": ["Analyst", "Planner", "Coder", "Tester", "Reviewer"],
                    "skipped": [{"role": "Security Reviewer", "reason": "no security surface"}],
                    "reason": "parity",
                }
            if role == "Analyst":
                return {
                    "code_context": [{"path": "app.py", "symbol": "f", "note": "Works"}],
                    "conflicts": [],
                    "assumptions": [],
                    "acceptance_criteria": ["Works"],
                    "constraints": [],
                }
            if role == "Planner":
                return {
                    "steps": [{"id": 1, "description": "Edit app.py", "files": ["app.py"], "ac_ids": ["AC1"]}],
                    "interface_contracts": {},
                }
            if role == "Coder":
                self.coder_round += 1
                new_patch = f"diff --git a/app.py b/app.py\n--- a/app.py\n+++ b/app.py\n@@ -1 +1 @@\n-x\n+y{self.coder_round}\n"
                return RoleHandoff(
                    {"summary": f"round {self.coder_round}", "blockers": []},
                    {"patch": new_patch, "repository_changes": [{"path": "app.py", "deleted": False}]},
                )
            if role == "Tester":
                if self.coder_round == 1:
                    return RoleHandoff(
                        {"covered_ac_ids": ["AC1"], "failure_scope": "product", "notes": ["missing scripts/test.mjs"]},
                        {"patch_hash": patch_hash, "status": "error", "tests_run": 0, "failed": 0, "summary": "MODULE_NOT_FOUND"},
                    )
                return RoleHandoff(
                    {"covered_ac_ids": ["AC1"], "failure_scope": "none", "notes": []},
                    {"patch_hash": patch_hash, "status": "passed", "tests_run": 1, "failed": 0, "skipped": 0, "summary": "ok"},
                )
            if role == "Reviewer":
                return RoleHandoff(
                    {"decision": "approve", "summary": "reviewed", "covered_ac_ids": ["AC1"], "comments": []},
                    {"patch_hash": patch_hash},
                )
            raise AssertionError(f"Unexpected role: {role}")

    registry = load_registry(ROOT / "registry")
    task = {"task_id": "t-recover", "requirement": "Implement app", "baseline_ref": "base-commit"}

    l1_runner = RecoveringRunner()
    l1_res = await Engine(registry=registry, runner=l1_runner).run(
        run_id="l1-recover", task=deepcopy(task), level=L1Fixed(), config={"max_rounds": 2, "hard_max_rounds": 2},
    )
    assert l1_res.result["verdict"] == "PASS"
    assert l1_runner.calls.count("Coder") == 2

    l2_runner = RecoveringRunner()
    l2_res = await Engine(registry=registry, runner=l2_runner).run(
        run_id="l2-recover", task=deepcopy(task), level=L2Routing(),
        config={"version": "l2-routing-v1", "max_rounds": 2, "hard_max_rounds": 2},
    )
    assert l2_res.result["verdict"] == "PASS"
    assert l2_runner.calls.count("Coder") == 2

    l3_chain_runner = RecoveringRunner()
    l3_chain = await build_chain_graph(ChainNodes(l3_chain_runner)).ainvoke(
        _l3_state(topology="chain", rounds=2), {"recursion_limit": 32},
    )
    assert l3_chain["result"]["verdict"] == "PASS"
    assert l3_chain_runner.calls.count("Coder") == 2

    l3_star_runner = RecoveringRunner()
    decision = coordinate_chain(
        {"version": "v1", "max_rounds": 2, "hard_max_rounds": 2},
        topology="star", hub_mode="rules", max_dispatches=12,
    )
    l3_star = await build_collaboration_graph(decision, ChainNodes(l3_star_runner)).ainvoke(
        _l3_state(topology="star", rounds=2), {"recursion_limit": 36},
    )
    assert l3_star["result"]["verdict"] == "PASS"
    assert l3_star_runner.calls.count("Coder") == 2


@pytest.mark.asyncio
async def test_l1_l2_l3_abort_on_non_product_error_or_exhausted_product_error():
    """Infra/harness errors abort immediately; persistent product errors abort on final round without Reviewer."""
    registry = load_registry(ROOT / "registry")
    task = {"task_id": "t-err", "requirement": "Implement app", "baseline_ref": "base-commit"}

    class ScopedErrorRunner(ParityRunner):
        def __init__(self, scope: str):
            super().__init__("test_execution_error")
            self.scope = scope
            self.coder_round = 0

        async def __call__(self, role: str, request: dict[str, Any]):
            if role == "Coder":
                self.coder_round += 1
                self.calls.append(role)
                patch = f"diff --git a/app.py b/app.py\n--- a/app.py\n+++ b/app.py\n@@ -1 +1 @@\n-x\n+y{self.coder_round}\n"
                return RoleHandoff(
                    {"summary": f"round {self.coder_round}", "blockers": []},
                    {"patch": patch, "repository_changes": [{"path": "app.py", "deleted": False}]},
                )
            if role == "Tester":
                self.calls.append(role)
                patch = f"diff --git a/app.py b/app.py\n--- a/app.py\n+++ b/app.py\n@@ -1 +1 @@\n-x\n+y{self.coder_round}\n"
                patch_hash = compute_patch_hash(patch, "base-commit")
                return RoleHandoff(
                    {"covered_ac_ids": ["AC1"], "failure_scope": self.scope, "notes": ["crash"]},
                    {"patch_hash": patch_hash, "status": "error", "tests_run": 0, "failed": 0, "summary": "crash"},
                )
            return await super().__call__(role, request)

    # 1) test_harness error aborts immediately on round 1 even when max_rounds=2
    for level_name, run_coro in (
        ("L1", lambda r: Engine(registry=registry, runner=r).run(
            run_id="l1-harness", task=deepcopy(task), level=L1Fixed(), config={"max_rounds": 2, "hard_max_rounds": 2},
        )),
        ("L2", lambda r: Engine(registry=registry, runner=r).run(
            run_id="l2-harness", task=deepcopy(task), level=L2Routing(),
            config={"version": "l2-routing-v1", "max_rounds": 2, "hard_max_rounds": 2},
        )),
    ):
        runner = ScopedErrorRunner("test_harness")
        res = await run_coro(runner)
        assert res.result["stop_reason"] == "test_execution_error", level_name
        assert res.result["verdict"] is None, level_name
        assert runner.calls.count("Coder") == 1, level_name
        assert "Reviewer" not in runner.calls, level_name

    l3_harness_runner = ScopedErrorRunner("test_harness")
    l3_harness = await build_chain_graph(ChainNodes(l3_harness_runner)).ainvoke(
        _l3_state(topology="chain", rounds=2), {"recursion_limit": 28},
    )
    assert l3_harness["result"]["stop_reason"] == "test_execution_error"
    assert l3_harness["result"]["verdict"] is None
    assert l3_harness_runner.calls.count("Coder") == 1
    assert "Reviewer" not in l3_harness_runner.calls

    # 2) persistent product error retries round 2, then aborts without invoking Reviewer
    l1_prod_runner = ScopedErrorRunner("product")
    l1_prod = await Engine(registry=registry, runner=l1_prod_runner).run(
        run_id="l1-prod-err", task=deepcopy(task), level=L1Fixed(), config={"max_rounds": 2, "hard_max_rounds": 2},
    )
    assert l1_prod.result["stop_reason"] == "test_execution_error"
    assert l1_prod.result["verdict"] is None
    assert l1_prod_runner.calls.count("Coder") == 2
    assert "Reviewer" not in l1_prod_runner.calls

    l3_prod_runner = ScopedErrorRunner("product")
    l3_prod = await build_chain_graph(ChainNodes(l3_prod_runner)).ainvoke(
        _l3_state(topology="chain", rounds=2), {"recursion_limit": 32},
    )
    assert l3_prod["result"]["stop_reason"] == "test_execution_error"
    assert l3_prod["result"]["verdict"] is None
    assert l3_prod_runner.calls.count("Coder") == 2
    assert "Reviewer" not in l3_prod_runner.calls

    # 3) Hub options never allow Reviewer or Tester while a product test execution error is active
    hub_state = {
        "limits": {"max_rounds": 2, "max_review_rounds": 0},
        "round_number": 1,
        "rounds_completed": 1,
        "review_rounds": 0,
        "spec": {"ok": True},
        "plan": {"ok": True},
        "patch": "diff",
        "test_report": {"failure_scope": "product", "status": "error"},
        "review_report": None,
        "ac_catalog": {"AC1": "x"},
    }
    options, default = hub_options(deepcopy(hub_state), tests_passed=False)
    assert default == "coder"
    assert "reviewer" not in options
    assert "tester" not in options
