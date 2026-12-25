"""L4 graph: forming and changing the team, handoffs, verdicts and limits, with a scripted runner."""
from __future__ import annotations

import json
from pathlib import Path

import pytest
import yaml

from raac.collaboration import Engine
from raac.collaboration.levels import L4TeamFormation
from raac.collaboration.levels.l4_team_policy import render_brief
from raac.common.agent_contracts import RoleHandoff
from raac.common.errors import AgentExecutionError, RunGuardError
from raac.registry import load_registry

ROOT = Path(__file__).resolve().parents[3]
ADVICE_TEXT = "Rows with a null status exist"
LEAD_REASON = "LEAD-ONLY-REASON"
PATCH = "--- a/app.py\n+++ b/app.py\n@@ -1,1 +1,1 @@\n-VALUE = 0\n+VALUE = 1\n"


def member(member_id, role=None, mission="Keep legacy rows"):
    if role is None:
        return {"id": member_id, "role": member_id.replace("_", " ").title(), "brief": None}
    return {"id": member_id, "role": role, "brief": {
        "title": f"{member_id} title", "mission": f"{mission} ({member_id})", "guidance": "Read migrations.",
        "gap": "Nobody surveys data."}}


ADVISOR = member("data_advisor", "Advisor")
SQL_CODER = member("sql_coder", "Coder")
INTEGRITY = member("integrity", "Specialist Reviewer")
CORE = [member("coder"), member("tester"), member("reviewer")]
STAGE = {"Coder": 1, "Tester": 2, "Security Reviewer": 3, "Specialist Reviewer": 3, "Reviewer": 4}


def run(*members, order=None):
    team = sorted(members or CORE, key=lambda m: STAGE.get(m["role"], 0))
    return {"action": "run", "team": team, "order": order or [m["id"] for m in team], "reason": LEAD_REASON,
            "evidence": ["AC1"]}


STOP = {"action": "stop", "reason": LEAD_REASON}


def _review(ok, file="app.py"):
    return {"decision": "approve" if ok else "request_changes", "summary": "ok" if ok else "bad", "covered_ac_ids": [],
            "comments": [] if ok else [{"file": file, "line": 1, "severity": "blocker", "message": f"fix {file}"}]}


def _tests(result):
    scope = {"pass": "none", "product": "product", "generated": "generated_test", "broken": "test_harness",
             "no_build": "product"}[result]
    status = {"pass": "passed", "broken": "error", "no_build": "error"}.get(result, "failed")
    failed = int(status == "failed")
    return RoleHandoff(
        {"covered_ac_ids": [], "failure_scope": scope, "notes": []},
        {"status": status, "tests_run": int(status != "error"), "failed": failed, "skipped": 0,
         "results": [{"test": "t::value", "status": status, "details": "AssertionError: 0 != 1"}],
         "test_cases": ["t::value"], "summary": "AssertionError: 0 != 1" if failed else status})


class _TeamRunner:
    """Scripts per role; a script's last entry repeats, an Exception entry is raised."""

    def __init__(self, registry, leads, **scripts):
        self.registry = registry
        self.scripts = {"Team Lead": list(leads), "Tester": ["pass"], "Reviewer": [True], "Security Reviewer": [True],
                        "Specialist Reviewer": [True], "Advisor": [ADVICE_TEXT],
                        **{role.replace("_", " "): list(values) for role, values in scripts.items()}}
        self.requests = []

    def calls(self, role):
        return [request for name, request, _ in self.requests if name == role]

    def prompts(self, role):
        return [prompt for name, _, prompt in self.requests if name == role]

    async def __call__(self, role, request):
        self.requests.append((role, request, self.registry.get(role).system_prompt))
        script = self.scripts.get(role)
        item = (script.pop(0) if len(script) > 1 else script[0]) if script else None
        if isinstance(item, Exception):
            raise item
        if role == "Team Lead":
            return item
        if role == "Tester":
            return _tests(item)
        if role.endswith("Reviewer"):
            return _review(item, "integrity.sql" if role == "Specialist Reviewer" else "app.py")
        if role == "Advisor":
            return {"summary": "Legacy data", "advice": [{"point": item, "evidence": "db/V1.sql"}]}
        if role == "Analyst":
            return {"code_context": [], "conflicts": [], "assumptions": [], "acceptance_criteria": [],
                    "constraints": []}
        if role == "Planner":
            return {"steps": [{"id": 1, "description": "Edit", "files": ["app.py"], "ac_ids": []}],
                    "interface_contracts": {}}
        return RoleHandoff({"summary": "done", "blockers": []}, {"patch": PATCH})


async def _run(leads, *, profile=None, config=None, **scripts):
    registry = load_registry(ROOT / "registry")
    runner = _TeamRunner(registry, leads, **scripts)
    settings = yaml.safe_load((ROOT / "configs/levels/l4_team_formation.yaml").read_text(encoding="utf-8-sig"))
    engine = Engine(registry=registry, runner=runner)
    task = {"task_id": "t", "requirement": "Migrate orders"}
    if profile:
        task["requirement_profile"] = profile
    result = await engine.run(run_id="l4", task=task, level=L4TeamFormation(), config={**settings, **(config or {})})
    return result.result, runner, engine


def events(engine, kind):
    return [event for event in engine.events if event["event"] == kind]


def started(engine):
    return [event["agent_id"] for event in events(engine, "agent_started")]


@pytest.mark.asyncio
async def test_new_advisor_passes_first_round():
    result, runner, engine = await _run([run(ADVISOR, *CORE)])
    assert (result["status"], result["verdict"], result["rounds_completed"]) == ("completed", "PASS", 1)
    assert started(engine) == ["team_lead", "advisor", "coder", "tester", "reviewer", "finish"]
    assert result["formation_used"] is True
    assert "Keep legacy rows (data_advisor)" in runner.prompts("Advisor")[0]
    advice = runner.calls("Coder")[0]["artifacts"]["advice"]
    assert advice["items"][0]["advice"][0]["point"] == ADVICE_TEXT and "take precedence" in advice["note"]
    assert runner.calls("Advisor")[0]["work_id"] == "t:data_advisor"
    assert runner.calls("Coder")[0]["work_id"] == "t"
    formed = events(engine, "team_formed")[0]
    assert formed["source"] == "llm" and formed["reason"] == LEAD_REASON and len(events(engine, "round_planned")) == 1


@pytest.mark.asyncio
async def test_team_without_new_roles_does_not_count_as_formation():
    result, _, _ = await _run([run()])
    assert result["verdict"] == "PASS" and result["formation_used"] is False and result["created_roles"] == []


@pytest.mark.asyncio
async def test_swap_coder_and_add_specialist_after_failure():
    second = run(SQL_CODER, member("tester"), INTEGRITY, member("reviewer"))
    result, runner, engine = await _run([run(), second], Tester=["product", "pass"])
    assert result["verdict"] == "PASS" and result["rounds_completed"] == 2
    assert runner.calls("Reviewer")[0]["round"] == 2  # failing tests skip the round-1 review
    changed = events(engine, "team_changed")[0]
    assert changed["replaced"] == [{"from": "coder", "to": "sql_coder"}] and changed["added"] == ["integrity"]
    assert [m["id"] for m in changed["before"]] == ["coder", "tester", "reviewer"]
    request = runner.calls("Coder")[1]
    assert "Keep legacy rows (sql_coder)" in runner.prompts("Coder")[1]
    assert request["artifacts"]["previous_patch"] == PATCH
    assert request["artifacts"]["test_report"]["status"] == "failed"
    lead = runner.calls("Team Lead")[1]["artifacts"]
    assert lead["last_round"]["test_report"]["status"] == "failed"
    assert lead["limits"] == {"rounds_left": 2, "new_roles_left": 3}


@pytest.mark.asyncio
async def test_specialist_blocker_prevents_pass():
    result, runner, _ = await _run([run(INTEGRITY, *CORE)], Specialist_Reviewer=[False])
    assert (result["status"], result["verdict"], result["stop_reason"]) == ("rejected", "REJECT", "max_rounds_reached")
    assert result["rounds_completed"] == 3
    reviews = runner.calls("Coder")[1]["incoming_message"]["content"]["reviews"]
    assert [item["member_id"] for item in reviews] == ["integrity"]
    assert reviews[0]["blockers"][0]["file"] == "integrity.sql"


@pytest.mark.asyncio
async def test_blocker_survives_a_round_with_failing_tests():
    keep, drop = run(INTEGRITY, *CORE), run()
    result, runner, engine = await _run([keep, keep, drop], Tester=["pass", "product", "pass"],
                                        Specialist_Reviewer=[False, True])
    assert events(engine, "team_decision_rejected")[0]["violations"] == ["blocking_member_removed"]
    assert [request["round"] for request in runner.calls("Specialist Reviewer")] == [1, 3]
    reviews = runner.calls("Coder")[2]["incoming_message"]["content"]["reviews"]
    assert reviews[0]["member_id"] == "integrity" and reviews[0]["round"] == 1
    assert runner.calls("Team Lead")[2]["artifacts"]["blocking_members"] == ["integrity"]
    assert result["verdict"] == "PASS" and result["team"]["blocking"] == {}


@pytest.mark.asyncio
async def test_open_blocker_reaches_the_tester_even_after_a_round_without_review():
    _, runner, _ = await _run([run(INTEGRITY, *CORE)], Tester=["pass", "product", "pass"],
                              Specialist_Reviewer=[False, True])
    first, second, third = [request["artifacts"] for request in runner.calls("Tester")]
    assert "review_reports" not in first
    for artifacts in (second, third):
        assert [item["comments"][0]["file"] for item in artifacts["review_reports"]] == ["integrity.sql"]
        assert "member_id" not in json.dumps(artifacts["review_reports"])
        assert artifacts["coder_report"]["summary"] == "done"
    assert third["previous_test_round"]["verdict"] == "fail"


@pytest.mark.asyncio
async def test_bad_first_decision_uses_default_team():
    profile = {"security": {"score": 4, "confidence": 0.9}}
    result, _, engine = await _run([AgentExecutionError("invalid_output")], profile=profile)
    assert started(engine) == ["team_lead", "analyst", "planner", "coder", "tester", "security_reviewer", "reviewer",
                               "finish"]
    assert result["team_history"][0]["source"] == "fallback" and result["formation_used"] is False
    assert events(engine, "team_decision_rejected")[0]["violations"] == ["invalid_output"]


@pytest.mark.asyncio
async def test_decision_missing_a_profile_role_uses_default_team():
    result, _, engine = await _run([run()], profile={"complexity": {"score": 3, "confidence": 0.9}})
    assert events(engine, "team_decision_rejected")[0]["violations"] == ["profile_role_missing"]
    assert "planner" in [m["id"] for m in result["team"]["members"]]


@pytest.mark.asyncio
async def test_bad_mid_run_decision_keeps_team():
    result, _, engine = await _run([run(ADVISOR, *CORE), AgentExecutionError("invalid_output")],
                                   Tester=["product", "pass"])
    assert started(engine)[4:] == ["team_lead", "coder", "tester", "reviewer", "finish"]
    assert result["verdict"] == "PASS" and not events(engine, "team_changed")
    assert [entry["source"] for entry in result["team_history"]] == ["llm", "fallback"]


@pytest.mark.asyncio
async def test_budget_error_in_team_lead_aborts():
    result, _, _ = await _run([RunGuardError("budget_exceeded")])
    assert (result["status"], result["verdict"], result["stop_reason"]) == ("aborted", None, "budget_exceeded")


@pytest.mark.asyncio
async def test_lead_can_stop_early():
    result, runner, _ = await _run([run(), STOP], Tester=["product"])
    assert (result["status"], result["verdict"], result["stop_reason"]) == (
        "completed_with_failures", "REJECT", "lead_stopped")
    assert len(runner.calls("Coder")) == 1 and result["team"]["members"]


@pytest.mark.asyncio
async def test_stop_with_passing_tests_is_still_rejected():
    result, _, _ = await _run([run(), STOP], Reviewer=[False])
    assert (result["status"], result["verdict"], result["stop_reason"]) == ("rejected", "REJECT", "lead_stopped")


@pytest.mark.asyncio
async def test_runs_without_requirement_profile():
    result, runner, _ = await _run([run()])
    artifacts = runner.calls("Team Lead")[0]["artifacts"]
    assert result["verdict"] == "PASS" and result["requirement_profile"] is None
    assert artifacts["required_by_profile"] == [] and "requirement_profile" not in artifacts
    assert artifacts["catalog"]["Tester"] == 15 and set(artifacts["templates"]) == {
        "Advisor", "Specialist Reviewer", "Coder"}
    assert not {"current_team", "blocking_members", "last_round"} & set(artifacts)


@pytest.mark.asyncio
async def test_tester_and_reviewers_never_see_formation_data():
    _, runner, _ = await _run([run(ADVISOR, INTEGRITY, *CORE)], Tester=["product", "pass"])
    for role in ("Tester", "Reviewer", "Specialist Reviewer"):
        for request in runner.calls(role):
            text = json.dumps(request)
            assert not any(secret in text for secret in (ADVICE_TEXT, LEAD_REASON, "Keep legacy rows", "data_advisor"))


@pytest.mark.asyncio
async def test_second_round_advice_reaches_coder_in_message():
    _, runner, _ = await _run([run(ADVISOR, *CORE)], Tester=["product", "pass"], Advisor=["old advice", "new advice"])
    request = runner.calls("Coder")[1]
    assert request["incoming_message"]["content"]["advice"]["items"][0]["advice"][0]["point"] == "new advice"
    assert "advice" not in request["artifacts"]
    assert runner.calls("Advisor")[1]["incoming_message"]["content"]["test_report"]["status"] == "failed"


@pytest.mark.asyncio
async def test_advice_leaves_with_its_advisor():
    _, runner, _ = await _run([run(ADVISOR, *CORE), run()], Tester=["product", "pass"])
    assert "advice" not in runner.calls("Coder")[1]["incoming_message"]["content"]


@pytest.mark.asyncio
async def test_test_side_failure_still_reviewed():
    result, runner, _ = await _run([run()], Tester=["generated"])
    assert (result["status"], result["verdict"]) == ("completed_with_failures", "REJECT")
    assert len(runner.calls("Team Lead")) == 1 and len(runner.calls("Reviewer")) == 1


@pytest.mark.asyncio
async def test_final_round_failure_is_still_reviewed():
    result, runner, _ = await _run([run()], Tester=["product"])
    assert (result["status"], result["verdict"], result["stop_reason"]) == (
        "completed_with_failures", "REJECT", "max_rounds_reached")
    assert [request["round"] for request in runner.calls("Reviewer")] == [3]


@pytest.mark.asyncio
async def test_unrunnable_tests_abort():
    result, _, _ = await _run([run()], Tester=["broken"])
    assert (result["status"], result["verdict"], result["stop_reason"]) == ("aborted", None, "test_execution_error")


@pytest.mark.asyncio
async def test_product_that_never_builds_is_rejected_not_aborted():
    result, runner, _ = await _run([run()], Tester=["no_build"])
    assert (result["status"], result["verdict"], result["stop_reason"]) == (
        "completed_with_failures", "REJECT", "max_rounds_reached")
    assert [request["round"] for request in runner.calls("Reviewer")] == [3]


@pytest.mark.asyncio
async def test_advisor_failure_aborts():
    result, _, _ = await _run([run(ADVISOR, *CORE)], Advisor=[AgentExecutionError("invalid_output")])
    assert result["status"] == "aborted" and result["error"] == {"agent_id": "advisor", "kind": "invalid_output"}


@pytest.mark.asyncio
async def test_longest_run_fits_the_step_budget():
    everyone = run(member("analyst"), member("planner"), ADVISOR, member("second_advisor", "Advisor"),
                   member("coder"), member("tester"), member("security_reviewer"), INTEGRITY, member("reviewer"))
    result, runner, engine = await _run([everyone], Reviewer=[False])
    assert (result["status"], result["stop_reason"]) == ("rejected", "max_rounds_reached")
    assert len(runner.calls("Team Lead")) == 3 and len(started(engine)) == 31
    assert len(runner.calls("Advisor")) == 6


@pytest.mark.asyncio
async def test_created_roles_are_reproducible():
    result, runner, _ = await _run([run(ADVISOR, *CORE)])
    created = result["created_roles"][0]
    special = runner.registry.specialize("advisor", "data_advisor", render_brief(ADVISOR["brief"])).get("Advisor")
    assert (created["id"], created["role"], created["brief"]) == ("data_advisor", "Advisor", ADVISOR["brief"])
    assert created["rounds"] == [1] and created["prompt_hash"] == special.prompt_hash
    advice = next(item for item in result["iterations"] if item["stage"] == "advisor")
    assert advice["member_id"] == "data_advisor" and advice["advice_count"] == 1
