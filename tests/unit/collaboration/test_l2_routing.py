"""Unit tests for L2 Adaptive Routing collaboration level and 3-task mock runs."""
from __future__ import annotations

import json
import sys
from pathlib import Path
from typing import Any

import httpx
import pytest
import yaml

from raac.benchmark.dataset import load_tasks
from raac.collaboration import Engine
from raac.collaboration.levels import (
    L2_CATALOG,
    L2_OPTIONAL_ROLES,
    L2_REQUIRED_ROLES,
    L2Routing,
    parse_router_decision,
    validate_l2_config,
)
from raac.collaboration.levels.l2_routing import patch_stats, profile_floor
from raac.collaboration.role_verdicts import review_approved
from raac.common.agent_contracts import (
    OutputFormatError,
    RoleHandoff,
    parse_role_output,
)
from raac.harness.layer3_execution.local_executor import (
    LocalExecutionPolicy,
    LocalExecutor,
)
from raac.harness.layer3_execution.tool_orchestrator import ToolOrchestrator
from raac.harness.layer3_execution.tools.workspace import WorkspaceTools
from raac.llm.client import LLMClient
from raac.llm.config import LLMConfig
from raac.registry import load_registry

ROOT = Path(__file__).resolve().parents[3]


def _role_payload(role_id: str) -> Any:
    if role_id == "analyst":
        return {
            "code_context": [{"path": "app.py", "symbol": "VALUE", "note": "Fix target behavior"}],
            "conflicts": [],
            "assumptions": [],
            "acceptance_criteria": ["Target behavior passes tests"],
            "constraints": ["Preserve existing API"],
        }
    if role_id == "planner":
        return {
            "steps": [
                {
                    "id": 1,
                    "description": "Update module implementation",
                    "files": ["app.py"],
                    "ac_ids": ["AC1"],
                }
            ],
            "interface_contracts": {},
        }
    if role_id == "coder":
        return RoleHandoff(
            {"summary": "Set VALUE = 1", "blockers": []},
            {
                "patch": (
                    "--- a/app.py\n"
                    "+++ b/app.py\n"
                    "@@ -1,1 +1,1 @@\n"
                    "-VALUE = 0\n"
                    "+VALUE = 1\n"
                )
            },
        )
    if role_id == "tester":
        return RoleHandoff(
            {
                "covered_ac_ids": ["AC1"],
                "failure_scope": "none",
                "notes": [],
            },
            {
                "status": "passed",
                "tests_run": 1,
                "failed": 0,
                "skipped": 0,
                "results": [
                    {"test": "tests/test_app.py::test_value", "status": "passed", "details": ""}
                ],
                "test_cases": ["tests/test_app.py::test_value"],
                "summary": "1 passed",
            },
        )
    if role_id == "reviewer":
        return RoleHandoff(
            {
                "decision": "approve",
                "summary": "Patch satisfies AC1 and tests pass.",
                "comments": [],
                "covered_ac_ids": ["AC1"],
            },
            {},
        )
    if role_id == "security reviewer":
        return RoleHandoff(
            {"decision": "approve", "summary": "No security issue in the patch.",
             "comments": [], "covered_ac_ids": []},
            {},
        )
    raise AssertionError(f"Unexpected role {role_id!r}")


def _failing_tester() -> RoleHandoff:
    return RoleHandoff(
        {"covered_ac_ids": ["AC1"], "failure_scope": "product", "notes": ["AssertionError: 0 != 1"]},
        {"status": "failed", "tests_run": 1, "failed": 1, "skipped": 0,
         "results": [{"test": "tests/test_app.py::test_value", "status": "failed",
                      "details": "AssertionError: 0 != 1"}],
         "test_cases": ["tests/test_app.py::test_value"], "summary": "AssertionError: 0 != 1"},
    )


def _rejecting_review() -> RoleHandoff:
    return RoleHandoff(
        {"decision": "request_changes", "summary": "Edge case missing.",
         "comments": [{"file": "app.py", "line": 1, "severity": "blocker", "message": "Handle None"}],
         "covered_ac_ids": ["AC1"]},
        {},
    )


def _rejecting_security_review() -> RoleHandoff:
    return RoleHandoff(
        {"decision": "request_changes", "summary": "Unsanitized input reaches eval.",
         "comments": [{"file": "app.py", "line": 1, "severity": "blocker", "message": "Remove eval"}],
         "covered_ac_ids": []},
        {},
    )


class _ScriptRunner:
    """Router picks `selected`; Tester/reviewers answer from per-call scripts (True = pass/approve)."""

    def __init__(self, selected, *, tests=(True,), reviews=(True,), security=(True,), router=None,
                 patch=None):
        self.selected = list(selected)
        self.tests = list(tests)
        self.reviews = list(reviews)
        self.security = list(security)
        self.router = router
        self.patch = patch
        self.requests: list[tuple[str, dict]] = []

    def calls(self, role):
        return [request for name, request in self.requests if name == role]

    async def __call__(self, role, request):
        self.requests.append((role, request))
        if role == "Router":
            if self.router is not None:
                return self.router
            return {"selected_roles": self.selected,
                    "skipped": [{"role": r, "reason": "not needed"} for r in L2_CATALOG
                                if r not in self.selected],
                    "reason": "scripted"}
        if role == "Tester":
            ok = self.tests.pop(0) if len(self.tests) > 1 else self.tests[0]
            return _role_payload("tester") if ok else _failing_tester()
        if role == "Reviewer":
            ok = self.reviews.pop(0) if len(self.reviews) > 1 else self.reviews[0]
            return _role_payload("reviewer") if ok else _rejecting_review()
        if role == "Coder" and self.patch is not None:
            patch = self.patch.pop(0) if isinstance(self.patch, list) else self.patch
            return RoleHandoff({"summary": "Set VALUE = 1", "blockers": []}, {"patch": patch})
        if role == "Security Reviewer":
            ok = self.security.pop(0) if len(self.security) > 1 else self.security[0]
            return _role_payload("security reviewer") if ok else _rejecting_security_review()
        return _role_payload(role.lower())


async def _run_scripted(runner, run_id="l2-scripted", task=None, config=None, engine_events=None):
    registry = load_registry(ROOT / "registry")
    engine = Engine(registry=registry, runner=runner)
    result = await engine.run(
        run_id=run_id, task=task or {"task_id": "t", "requirement": "Set VALUE = 1"},
        level=L2Routing(), config=config or {},
    )
    if engine_events is not None:
        engine_events.extend(engine.events)
    return result


@pytest.mark.asyncio
async def test_l2_tester_failure_loops_back_to_coder_with_test_report():
    runner = _ScriptRunner(["Coder", "Tester"], tests=(False, True))
    result = await _run_scripted(runner)
    coder_calls = runner.calls("Coder")
    assert len(coder_calls) == 2
    assert {"previous_patch", "test_report"} <= set(coder_calls[1]["artifacts"])
    assert result.result["rounds_completed"] == 2 and result.result["verdict"] == "PASS"


@pytest.mark.asyncio
async def test_l2_reviewer_rejects_every_round_ends_rejected_at_max_rounds():
    runner = _ScriptRunner(["Coder", "Tester", "Reviewer"], reviews=(False,))
    result = await _run_scripted(runner)
    assert len(runner.calls("Coder")) == 2
    assert "review_report" in runner.calls("Coder")[1]["artifacts"]
    assert result.result["status"] == "rejected"
    assert result.result["stop_reason"] == "max_rounds_reached"


@pytest.mark.asyncio
@pytest.mark.parametrize("security, expected", [
    ((False, True), ["security_reviewer", "reviewer"]),
    ((True,), ["reviewer"]),
])
async def test_l2_retest_gets_only_the_reviews_still_rejecting(security, expected):
    runner = _ScriptRunner(["Coder", "Tester", "Security Reviewer", "Reviewer"],
                           security=security, reviews=(False, True))
    await _run_scripted(runner)
    first, second = [request["artifacts"] for request in runner.calls("Tester")]
    assert "review_reports" not in first
    assert [item["reviewer"] for item in second["review_reports"]] == expected
    assert second["previous_test_round"]["verdict"] == "pass"
    assert second["coder_report"]["summary"] == "Set VALUE = 1"


@pytest.mark.asyncio
async def test_l2_failing_tests_without_reviewer_end_completed_with_failures():
    runner = _ScriptRunner(["Coder", "Tester"], tests=(False,))
    result = await _run_scripted(runner)
    assert len(runner.calls("Coder")) == 2
    assert result.result["status"] == "completed_with_failures"
    assert result.result["verdict"] == "REJECT"


@pytest.mark.asyncio
async def test_l2_reviewer_receives_coder_report():
    runner = _ScriptRunner(["Coder", "Tester", "Reviewer"])
    await _run_scripted(runner)
    assert runner.calls("Reviewer")[0]["artifacts"]["coder_report"]["summary"] == "Set VALUE = 1"


def test_security_reviewer_uses_reviewer_contract():
    assert load_registry(ROOT / "registry").get("Security Reviewer").spec.tools == [
        "list_files", "read_file", "search_repo"]
    assert parse_role_output(
        "Security Reviewer",
        '{"decision":"approve","summary":"ok","comments":[],"covered_ac_ids":[]}',
    ).decision == "approve"


@pytest.mark.asyncio
async def test_l2_security_reviewer_blocker_loops_back_to_coder():
    runner = _ScriptRunner(["Coder", "Tester", "Security Reviewer"], security=(False, True))
    result = await _run_scripted(runner)
    coder_calls = runner.calls("Coder")
    assert len(coder_calls) == 2
    assert "security_review_report" in coder_calls[1]["artifacts"]
    assert result.result["verdict"] == "PASS"


@pytest.mark.asyncio
async def test_l2_pass_requires_all_selected_reviewers_to_approve():
    runner = _ScriptRunner(["Coder", "Tester", "Security Reviewer", "Reviewer"],
                           security=(True,), reviews=(False,))
    result = await _run_scripted(runner)
    assert len(runner.calls("Security Reviewer")) == 2
    assert result.result["verdict"] == "REJECT"


@pytest.mark.asyncio
async def test_l2_fallback_runs_full_catalog_with_feedback_loop():
    runner = _ScriptRunner([], tests=(False, True), router="invalid json {{{")
    result = await _run_scripted(runner)
    assert result.result["routing"]["selected_roles"] == list(L2_CATALOG)
    assert result.result["routing"]["reason"].startswith("Fallback to full L2 catalog")
    assert len(runner.calls("Coder")) == 2
    assert result.result["verdict"] == "PASS"


def _yaml_config() -> dict:
    return yaml.safe_load((ROOT / "configs/levels/l2_routing.yaml").read_text(encoding="utf-8-sig"))


def test_profile_floor_maps_axes_to_roles():
    floor = profile_floor({"testability": {"score": 4, "confidence": 0.9},
                           "security": {"score": 1, "confidence": 0.9}}, validate_l2_config(_yaml_config()))
    assert floor == {"Analyst": ["T>=3"], "Reviewer": ["T>=3"]}


def test_profile_floor_keeps_role_when_confidence_low():
    floor = profile_floor({"security": {"score": 1, "confidence": 0.3}}, validate_l2_config(_yaml_config()))
    assert "Security Reviewer" in floor


def test_profile_floor_empty_without_profile():
    assert profile_floor(None, validate_l2_config(_yaml_config())) == {}


@pytest.mark.asyncio
async def test_router_cannot_skip_floor_roles():
    runner = _ScriptRunner(["Coder", "Tester"])
    registry = load_registry(ROOT / "registry")
    engine = Engine(registry=registry, runner=runner)
    result = await engine.run(
        run_id="l2-floor", level=L2Routing(), config=_yaml_config(),
        task={"task_id": "t", "requirement": "fix",
              "requirement_profile": {"testability": {"score": 4, "confidence": 0.9}}},
    )
    assert result.result["routing"]["selected_roles"] == ["Analyst", "Coder", "Tester", "Reviewer"]
    assert result.result["routing"]["floor_overrides"] == ["Analyst", "Reviewer"]
    decided = next(e for e in engine.events if e.get("event") == "routing_decided")
    assert decided["floor"] == {"Analyst": ["T>=3"], "Reviewer": ["T>=3"]}
    assert [e["agent_id"] for e in engine.events if e.get("event") == "agent_skipped"] == [
        "Planner", "Security Reviewer"]


@pytest.mark.asyncio
async def test_router_request_carries_profile_and_role_costs():
    runner = _ScriptRunner(["Coder", "Tester"])
    registry = load_registry(ROOT / "registry")
    await Engine(registry=registry, runner=runner).run(
        run_id="l2-costs", level=L2Routing(), config=_yaml_config(),
        task={"task_id": "t", "requirement": "fix",
              "requirement_profile": {"testability": {"score": 4, "confidence": 0.9, "evidence": "x"}}},
    )
    artifacts = runner.calls("Router")[0]["artifacts"]
    assert artifacts["role_costs"]["Coder"] == registry.get("Coder").spec.max_llm_calls
    assert artifacts["requirement_profile"] == {"testability": {"score": 4, "confidence": 0.9}}
    assert artifacts["required_by_profile"] == ["Analyst", "Reviewer"]


SENSITIVE_PATCH = "--- a/auth/login.py\n+++ b/auth/login.py\n@@ -1 +1 @@\n-OK = 0\n+OK = 1\n"


def test_patch_stats_counts_files_lines_and_deleted_paths():
    patch = SENSITIVE_PATCH + "--- a/old/secret.py\n+++ /dev/null\n@@ -1 +0,0 @@\n-KEY = 1\n"
    assert patch_stats(patch) == (2, 3, ["auth/login.py", "old/secret.py"])


@pytest.mark.asyncio
async def test_gate_prunes_reviewer_for_small_passing_patch():
    runner, events = _ScriptRunner(["Coder", "Tester", "Reviewer"]), []
    result = await _run_scripted(runner, config=_yaml_config(), engine_events=events)
    assert runner.calls("Reviewer") == []
    assert result.result["routing"]["revisions"][0]["pruned"] == ["Reviewer"]
    assert result.result["stop_reason"] == "tests_passed_no_review"
    assert any(e.get("event") == "routing_revised" for e in events)


@pytest.mark.asyncio
async def test_gate_keeps_reviewer_when_patch_touches_sensitive_path():
    runner = _ScriptRunner(["Coder", "Tester", "Reviewer"], patch=SENSITIVE_PATCH)
    await _run_scripted(runner, config=_yaml_config())
    assert len(runner.calls("Reviewer")) == 1


@pytest.mark.asyncio
async def test_gate_keeps_floor_required_reviewer():
    runner = _ScriptRunner(["Coder", "Tester", "Reviewer"])
    await _run_scripted(runner, config=_yaml_config(), task={
        "task_id": "t", "requirement": "fix",
        "requirement_profile": {"architecture_impact": {"score": 3, "confidence": 0.9}}})
    assert len(runner.calls("Reviewer")) == 1


@pytest.mark.asyncio
async def test_gate_keeps_reviewer_when_patch_empty():
    runner = _ScriptRunner(["Coder", "Tester", "Reviewer"], patch="")
    await _run_scripted(runner, config=_yaml_config())
    assert len(runner.calls("Reviewer")) == 1


@pytest.mark.asyncio
async def test_gate_inactive_after_round_one():
    runner = _ScriptRunner(["Coder", "Tester", "Reviewer"], tests=(False, True))
    result = await _run_scripted(runner, config=_yaml_config())
    assert len(runner.calls("Coder")) == 2 and len(runner.calls("Reviewer")) == 1
    assert "revisions" not in result.result["routing"]


LARGE_PATCH = "--- a/value.py\n+++ b/value.py\n@@ -1,25 +1,25 @@\n" + "".join(
    f"-V{i} = 0\n+V{i} = 1\n" for i in range(15))


@pytest.mark.asyncio
async def test_gate_prune_applies_only_to_its_round():
    runner = _ScriptRunner(["Coder", "Tester", "Security Reviewer", "Reviewer"], security=(False, True))
    result = await _run_scripted(runner, config=_yaml_config())
    assert len(runner.calls("Coder")) == 2 and len(runner.calls("Reviewer")) == 1
    assert result.result["stop_reason"] == "tests_and_review_passed"


@pytest.mark.asyncio
async def test_gate_keeps_reviewer_in_round_two_after_round_one_rejection():
    runner = _ScriptRunner(["Coder", "Tester", "Reviewer"], reviews=(False, True), patch=[LARGE_PATCH, None])
    runner.patch[1] = "--- a/value.py\n+++ b/value.py\n@@ -1 +1 @@\n-VALUE = 0\n+VALUE = 1\n"
    result = await _run_scripted(runner, config=_yaml_config())
    assert len(runner.calls("Reviewer")) == 2 and "revisions" not in result.result["routing"]


@pytest.mark.asyncio
async def test_coder_iteration_trigger_names_actual_sender():
    result = await _run_scripted(_ScriptRunner(["Coder", "Tester"]))
    assert result.result["iterations"][0]["trigger"] == "Router"


@pytest.mark.asyncio
async def test_gate_disabled_when_enabled_false():
    config = _yaml_config()
    config["late_gate"]["enabled"] = False
    runner = _ScriptRunner(["Coder", "Tester", "Reviewer"])
    await _run_scripted(runner, config=config)
    assert len(runner.calls("Reviewer")) == 1


@pytest.mark.asyncio
async def test_forced_roles_skip_router_call():
    config = {**_yaml_config(), "forced_roles": ["Coder", "Tester", "Reviewer"]}
    runner = _ScriptRunner(["Analyst", "Coder", "Tester"])
    result = await _run_scripted(runner, config=config)
    assert runner.calls("Router") == [] and result.result["routing"]["source"] == "forced"
    assert result.result["routing"]["selected_roles"] == ["Coder", "Tester", "Reviewer"]
    assert len(runner.calls("Reviewer")) == 1  # late gate is off for ablation runs


def test_forced_roles_must_keep_coder_and_tester():
    with pytest.raises(ValueError, match="forced_roles must include Coder and Tester"):
        validate_l2_config({"forced_roles": ["Analyst", "Coder"]})


def test_l2_config_enforces_required_coder_and_tester_and_fixed_catalog():
    raw = yaml.safe_load((ROOT / "configs/levels/l2_routing.yaml").read_text(encoding="utf-8-sig"))
    cfg = validate_l2_config(raw)
    assert cfg.version == "l2-routing-v2"
    assert cfg.level == "L2"
    assert cfg.topology == "linear-routed"
    assert cfg.roles == L2_CATALOG
    assert cfg.required_roles == L2_REQUIRED_ROLES
    assert cfg.optional_roles == L2_OPTIONAL_ROLES
    assert cfg.fallback == "L1"
    assert cfg.max_rounds == 2

    with pytest.raises(ValueError, match="Coder and Tester"):
        validate_l2_config({"required_roles": ["Coder"], "optional_roles": ["Analyst", "Planner", "Tester", "Reviewer"]})
    with pytest.raises(ValueError, match="L2 catalog is fixed"):
        validate_l2_config({"roles": ["Coder", "Tester"]})
    with pytest.raises(ValueError):
        validate_l2_config({"max_rounds": 3})


def test_router_decision_validation_rejects_missing_mandatory_or_unexplained_skips():
    cfg = validate_l2_config({})
    valid = parse_router_decision(
        {
            "selected_roles": ["Analyst", "Coder", "Tester"],
            "skipped": [{"role": "Security Reviewer", "reason": "no security surface"},
                {"role": "Planner", "reason": "Single-file fix needs no multi-step plan"},
                {"role": "Reviewer", "reason": "Direct unit assertion covers behavior"},
            ],
            "reason": "Keep Analyst, Coder and Tester only",
        },
        cfg,
    )
    assert valid.selected_roles == ["Analyst", "Coder", "Tester"]

    for invalid in (
        {"selected_roles": ["Analyst", "Planner"], "skipped": [], "reason": "missing coder/tester"},
        {"selected_roles": ["Tester", "Coder"], "skipped": [
            {"role": "Analyst", "reason": "skip"},
            {"role": "Planner", "reason": "skip"},
            {"role": "Reviewer", "reason": "skip"},
        ], "reason": "wrong order"},
        {"selected_roles": ["Coder", "Tester"], "skipped": [{"role": "Analyst", "reason": "only one"}], "reason": "missing skip entries"},
        "not valid json {",
    ):
        with pytest.raises(OutputFormatError):
            parse_router_decision(invalid, cfg)


@pytest.mark.asyncio
async def test_l2_routing_skips_unselected_roles_and_logs_skip_reasons():
    registry = load_registry(ROOT / "registry")
    called_roles: list[str] = []

    class SelectiveRunner:
        def __init__(self):
            self.tools = None
            self.provenance = {}

        async def __call__(self, role, request):
            called_roles.append(role)
            if role == "Router":
                return {
                    "selected_roles": ["Coder", "Tester"],
                    "skipped": [{"role": "Security Reviewer", "reason": "no security surface"},
                        {"role": "Analyst", "reason": "Requirement is already a one-line bug report"},
                        {"role": "Planner", "reason": "Trivial one-line constant change"},
                        {"role": "Reviewer", "reason": "Unit test directly verifies constant"},
                    ],
                    "reason": "Minimal Coder+Tester path for trivial fix",
                }
            return _role_payload(role.lower())

    engine = Engine(registry=registry, runner=SelectiveRunner())
    result = await engine.run(
        run_id="l2-minimal-run",
        task={"task_id": "t-min", "requirement": "Set VALUE = 1"},
        level=L2Routing(),
        config={"version": "l2-routing-v1"},
    )
    assert called_roles == ["Router", "Coder", "Tester"]
    assert result.state["status"] == "completed"
    assert result.result["verdict"] == "PASS"
    assert result.result["stop_reason"] == "tests_passed_no_review"
    assert result.result["roles"] == ["Coder", "Tester"]
    assert result.state["routing"]["source"] == "router"
    skipped_events = [e for e in engine.events if e.get("event") == "agent_skipped"]
    assert [(e["agent_id"], e["reason"]) for e in skipped_events] == [
        ("Security Reviewer", "no security surface"),
        ("Analyst", "Requirement is already a one-line bug report"),
        ("Planner", "Trivial one-line constant change"),
        ("Reviewer", "Unit test directly verifies constant"),
    ]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "bad_router_response",
    [
        "invalid json {{{",
        {"selected_roles": ["Analyst", "Planner"], "skipped": [], "reason": "dropped Coder and Tester"},
        RuntimeError("router LLM error"),
    ],
)
async def test_l2_routing_falls_back_to_full_l1_when_router_output_is_invalid(bad_router_response):
    registry = load_registry(ROOT / "registry")
    called_roles: list[str] = []

    class FallbackRunner:
        def __init__(self):
            self.tools = None
            self.provenance = {}

        async def __call__(self, role, request):
            called_roles.append(role)
            if role == "Router":
                if isinstance(bad_router_response, Exception):
                    raise bad_router_response
                return bad_router_response
            return _role_payload(role.lower())

    engine = Engine(registry=registry, runner=FallbackRunner())
    result = await engine.run(
        run_id="l2-fallback-run",
        task={"task_id": "t-fb", "requirement": "Fix bug"},
        level=L2Routing(),
        config={"version": "l2-routing-v1"},
    )
    assert called_roles == ["Router", *L2_CATALOG]
    assert result.state["status"] == "completed"
    assert result.result["verdict"] == "PASS"
    assert result.state["routing"]["source"] == "fallback_l1"
    assert result.state["routing"]["selected_roles"] == list(L2_CATALOG)
    assert any(e.get("event") == "routing_fallback" for e in engine.events)


@pytest.mark.asyncio
async def test_l2_routing_runs_three_sample_tasks_through_llm_client_and_saves_logs(tmp_path):
    registry = load_registry(ROOT / "registry")
    all_tasks = list(load_tasks(ROOT / "data/tasks/cleaned_benchmark.json").values())[:3]
    assert len(all_tasks) == 3
    level_cfg = yaml.safe_load((ROOT / "configs/levels/l2_routing.yaml").read_text(encoding="utf-8-sig"))
    level_cfg["late_gate"]["enabled"] = False  # this test pins the full Router-selected Reviewer flow

    for idx, sample in enumerate(all_tasks, 1):
        project = tmp_path / f"task_{idx}"
        (project / "repo" / "tests").mkdir(parents=True)
        (project / "requirement").mkdir()
        (project / "repo" / "app.py").write_text("VALUE = 0\n", encoding="utf-8")
        (project / "repo" / "tests" / "test_app.py").write_text(
            "import sys\nfrom pathlib import Path\n"
            "sys.path.insert(0, str(Path(__file__).resolve().parents[1]))\n"
            "import unittest\nimport app\n\n"
            "class AppTest(unittest.TestCase):\n"
            "    def test_value(self):\n"
            "        self.assertEqual(app.VALUE, 1)\n",
            encoding="utf-8",
        )
        requirement_text = f"{sample.title}\n\n{sample.body}"
        (project / "requirement" / "user_chat.txt").write_text(requirement_text, encoding="utf-8")

        def make_transport():
            edited = {"done": False}

            def handler(request: httpx.Request) -> httpx.Response:
                body = json.loads(request.content.decode("utf-8"))
                user_msg = json.loads(body["messages"][1]["content"])
                assert user_msg.get("output_format") == "json"
                props = (user_msg.get("output_schema") or {}).get("properties") or {}
                if "selected_roles" in props:
                    message = {
                        "content": json.dumps(
                            {
                                "selected_roles": ["Analyst", "Coder", "Tester", "Reviewer"],
                                "skipped": [{"role": "Security Reviewer", "reason": "no security surface"},
                                    {
                                        "role": "Planner",
                                        "reason": "Direct single-file fix after Analyst specification",
                                    }
                                ],
                                "reason": "Skip Planner for localized defect",
                            }
                        )
                    }
                elif "code_context" in props:
                    message = {"content": json.dumps(_role_payload("analyst"))}
                elif "blockers" in props:
                    if not edited["done"]:
                        edited["done"] = True
                        message = {
                            "tool_calls": [
                                {
                                    "id": "edit-app-1",
                                    "type": "function",
                                    "function": {
                                        "name": "edit_file",
                                        "arguments": json.dumps(
                                            {"path": "app.py", "content": "VALUE = 1\n"}
                                        ),
                                    },
                                }
                            ]
                        }
                    else:
                        message = {
                            "content": json.dumps({"summary": "Set VALUE = 1", "blockers": []})
                        }
                elif "failure_scope" in props:
                    message = {"content": json.dumps(_role_payload("tester").output)}
                elif "decision" in props:
                    message = {"content": json.dumps(_role_payload("reviewer").output)}
                else:
                    raise AssertionError(f"Unexpected schema properties: {list(props)}")
                return httpx.Response(
                    200,
                    json={
                        "choices": [{"message": message}],
                        "usage": {"prompt_tokens": 20, "completion_tokens": 10, "total_tokens": 30},
                    },
                )

            return httpx.MockTransport(handler)

        log_dir = tmp_path / "logs" / sample.id
        llm_log = log_dir / "llm.jsonl"
        engine_log = log_dir / "engine.jsonl"
        client = LLMClient(
            LLMConfig(model="mock-l2"),
            log_path=llm_log,
            transport=make_transport(),
        )
        workspace = WorkspaceTools(project, LocalExecutor(LocalExecutionPolicy()))
        workspace.test_spec = {
            "command": [sys.executable, "-m", "unittest", "discover", "-s", "tests"],
            "cwd": ".",
            "env": {},
            "report_path": None,
        }
        engine = Engine.from_runtime(
            registry=registry,
            client=client,
            tools=ToolOrchestrator(workspace),
            provenance={"test": True, "task_id": sample.id},
            log_path=engine_log,
        )
        try:
            run_id = f"l2-sample-{idx}"
            result = await engine.run(
                run_id=run_id,
                task={"task_id": sample.id, "requirement": requirement_text},
                level=L2Routing(),
                config=level_cfg,
            )
            assert result.state["status"] == "completed"
            assert result.result["verdict"] == "PASS"
            assert result.result["roles"] == ["Analyst", "Coder", "Tester", "Reviewer"]
            assert "+VALUE = 1" in result.state["patch"]
            started = [
                e["agent_id"]
                for e in engine.events
                if e.get("event") == "agent_call_started"
            ]
            assert started == ["Router", "Analyst", "Coder", "Tester", "Reviewer"]
            skipped = [e for e in engine.events if e.get("event") == "agent_skipped"]
            assert [e["agent_id"] for e in skipped] == ["Security Reviewer", "Planner"]
            usage = client.usage.snapshot(run_id=run_id)
            assert usage["calls"] == 6
            assert usage["total_tokens"] == 180
            assert llm_log.is_file() and llm_log.stat().st_size > 0
            assert engine_log.is_file() and engine_log.stat().st_size > 0
        finally:
            await client.aclose()


@pytest.mark.asyncio
async def test_l2_skips_ac_coverage_when_analyst_skipped_and_no_fixed_criteria():
    registry = load_registry(ROOT / "registry")

    class Runner:
        async def __call__(self, role, request):
            if role == "Router":
                return {"selected_roles": ["Coder", "Tester"],
                        "skipped": [{"role": "Security Reviewer", "reason": "no security surface"},{"role": "Analyst", "reason": "ok"},
                                    {"role": "Planner", "reason": "ok"},
                                    {"role": "Reviewer", "reason": "ok"}],
                        "reason": "minimal"}
            if role == "Tester":
                base = _role_payload("tester")
                return RoleHandoff({**base.output, "covered_ac_ids": []}, base.runtime)
            return _role_payload(role.lower())

    result = await Engine(registry=registry, runner=Runner()).run(
        run_id="l2-no-ac", task={"task_id": "t", "requirement": "fix"},
        level=L2Routing(), config={"version": "l2-routing-v1"},
    )
    assert result.result["verdict"] == "PASS"
    assert result.result["stop_reason"] == "tests_passed_no_review"


@pytest.mark.asyncio
async def test_l2_enforces_caller_fixed_ac_coverage_even_when_analyst_skipped():
    registry = load_registry(ROOT / "registry")

    class Runner:
        async def __call__(self, role, request):
            if role == "Router":
                return {"selected_roles": ["Coder", "Tester", "Reviewer"],
                        "skipped": [{"role": "Security Reviewer", "reason": "no security surface"},{"role": "Analyst", "reason": "ok"},
                                    {"role": "Planner", "reason": "ok"}],
                        "reason": "skip analysis and planning"}
            if role == "Reviewer":
                base = _role_payload("reviewer")
                return RoleHandoff({**base.output, "covered_ac_ids": []}, base.runtime)
            return _role_payload(role.lower())

    result = await Engine(registry=registry, runner=Runner()).run(
        run_id="l2-fixed-ac",
        task={"task_id": "t", "requirement": "fix",
              "acceptance_criteria": [{"id": "FR-1.AC1", "description": "must pass"}]},
        level=L2Routing(), config={"version": "l2-routing-v1"},
    )
    assert result.result["verdict"] == "REJECT"
    # L1 feedback policy: the rejection loops once, then the final round ends at the cap.
    assert result.result["stop_reason"] == "max_rounds_reached"
    assert review_approved(result.result["review"], ac_catalog={"FR-1.AC1": "must pass"}) == (
        "REJECT", "incomplete_review_coverage")


@pytest.mark.asyncio
async def test_l2_rejects_all_skipped_tests_and_aborts_on_incomplete_plan_and_test_error():
    registry = load_registry(ROOT / "registry")

    class SkippedRunner:
        async def __call__(self, role, request):
            if role == "Router":
                return {"selected_roles": ["Coder", "Tester"],
                        "skipped": [{"role": "Security Reviewer", "reason": "no security surface"},{"role": "Analyst", "reason": "ok"},
                                    {"role": "Planner", "reason": "ok"},
                                    {"role": "Reviewer", "reason": "ok"}],
                        "reason": "minimal"}
            if role == "Tester":
                base = _role_payload("tester")
                return RoleHandoff(
                    base.output,
                    {"status": "passed", "tests_run": 1, "failed": 0, "skipped": 1,
                     "results": [{"test": "t1", "status": "skipped", "details": ""}],
                     "summary": "1 skipped"},
                )
            return _role_payload(role.lower())

    res_skip = await Engine(registry=registry, runner=SkippedRunner()).run(
        run_id="l2-skip", task={"task_id": "t", "requirement": "fix"},
        level=L2Routing(), config={"version": "l2-routing-v1"},
    )
    assert res_skip.result["verdict"] == "REJECT"

    class IncompletePlanRunner:
        async def __call__(self, role, request):
            if role == "Router":
                return {"selected_roles": ["Analyst", "Planner", "Coder", "Tester"],
                        "skipped": [{"role": "Security Reviewer", "reason": "no security surface"},{"role": "Reviewer", "reason": "ok"}], "reason": "plan"}
            if role == "Planner":
                return {"steps": [{"id": 1, "description": "d", "files": ["app.py"], "ac_ids": []}],
                        "interface_contracts": {}}
            return _role_payload(role.lower())

    res_plan = await Engine(registry=registry, runner=IncompletePlanRunner()).run(
        run_id="l2-plan", task={"task_id": "t", "requirement": "fix"},
        level=L2Routing(), config={"version": "l2-routing-v1"},
    )
    assert res_plan.result["status"] == "aborted"
    assert res_plan.result["stop_reason"] == "incomplete_plan"

    class ErrorTesterRunner:
        async def __call__(self, role, request):
            if role == "Router":
                return {"selected_roles": ["Coder", "Tester"],
                        "skipped": [{"role": "Security Reviewer", "reason": "no security surface"},{"role": "Analyst", "reason": "ok"},
                                    {"role": "Planner", "reason": "ok"},
                                    {"role": "Reviewer", "reason": "ok"}],
                        "reason": "minimal"}
            if role == "Tester":
                base = _role_payload("tester")
                return RoleHandoff(base.output, {"status": "error", "tests_run": 0, "failed": 0, "summary": "boom"})
            return _role_payload(role.lower())

    res_err = await Engine(registry=registry, runner=ErrorTesterRunner()).run(
        run_id="l2-err", task={"task_id": "t", "requirement": "fix"},
        level=L2Routing(), config={"version": "l2-routing-v1"},
    )
    assert res_err.result["status"] == "aborted"
    assert res_err.result["stop_reason"] == "test_execution_error"
