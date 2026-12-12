"""L4 wire contracts: rules that need no run state, plus the three registry roles behind them."""
from __future__ import annotations

from pathlib import Path

import pytest

from raac.common.agent_contracts import OutputFormatError, parse_role_output
from raac.llm.config import infer_model_kind
from raac.registry import RoleGroup, load_registry

ROOT = Path(__file__).resolve().parents[3]
BRIEF = {"title": "Data migration advisor", "mission": "Keep legacy rows.",
         "guidance": "Read existing migrations.", "gap": "Planner does not survey data."}
CORE = [{"id": "coder", "role": "Coder"}, {"id": "tester", "role": "Tester"}, {"id": "reviewer", "role": "Reviewer"}]


def lead(team=CORE, order=("coder", "tester", "reviewer"), **extra):
    return {"action": "run", "team": list(team), "order": list(order), "reason": "r", **extra}


def test_team_with_all_three_templates_is_valid():
    team = [{"id": "migration_advisor", "role": "Advisor", "brief": BRIEF},
            {"id": "migration_coder", "role": "Coder", "brief": BRIEF}, CORE[1],
            {"id": "integrity_reviewer", "role": "Specialist Reviewer", "brief": BRIEF}, CORE[2]]
    out = parse_role_output("Team Lead", lead(team, [m["id"] for m in team]))
    assert [m.id for m in out.team] == out.order


def test_member_may_stay_in_team_without_running_this_round():
    team = [{"id": "planner", "role": "Planner"}, *CORE]
    assert parse_role_output("Team Lead", lead(team)).order == ["coder", "tester", "reviewer"]


ADVISOR = {"id": "adv", "role": "Advisor", "brief": BRIEF}
ANALYST, PLANNER = {"id": "analyst", "role": "Analyst"}, {"id": "planner", "role": "Planner"}


@pytest.mark.parametrize(("bad", "message"), [
    (lead([*CORE, CORE[0]]), "duplicate member ids"),
    (lead([{"id": "dev", "role": "Coder"}, *CORE[1:]], ["dev", "tester", "reviewer"]), "must use id 'coder'"),
    (lead([{"id": "coder", "role": "Coder", "brief": BRIEF}, *CORE[1:]]), "reserved"),
    (lead([{"id": "adv", "role": "Advisor"}, *CORE], ["adv", "coder", "tester", "reviewer"]), "needs a brief"),
    (lead([CORE[0], {"id": "tester", "role": "Tester", "brief": BRIEF}, CORE[2]]), "cannot have a brief"),
    (lead(CORE[:2], ["coder", "tester"]), "exactly one Reviewer"),
    (lead([*CORE, {"id": "sql_coder", "role": "Coder", "brief": BRIEF}]), "exactly one Coder"),
    (lead(order=["coder", "tester"]), "order must include 'reviewer'"),
    (lead(order=["tester", "coder", "reviewer"]), "stage order"),
    (lead(order=["coder", "tester", "reviewer", "ghost"]), "not in team"),
    (lead(order=["coder", "coder", "tester", "reviewer"]), "repeats"),
    (lead([PLANNER, ANALYST, *CORE], ["planner", "analyst", "coder", "tester", "reviewer"]), "Analyst before Planner"),
    (lead([ADVISOR, *CORE], ["coder", "adv", "tester", "reviewer"]), "stage order"),
    (lead([{**ADVISOR, "id": "Adv-1"}, *CORE]), "id"),
    (lead([{**ADVISOR, "brief": {**BRIEF, "title": "x" * 61}}, *CORE]), "title"),
    ({**lead(), "action": "stop"}, "stop"),
])
def test_invalid_team_is_rejected_with_a_repairable_message(bad, message):
    with pytest.raises(OutputFormatError, match=message):
        parse_role_output("Team Lead", bad)


def test_stop_needs_only_a_reason():
    assert parse_role_output("Team Lead", {"action": "stop", "reason": "Environment is broken"}).team == []


def test_advisor_output_is_bounded_and_may_be_empty():
    assert parse_role_output("Advisor", {"summary": "Nothing special.", "advice": []}).advice == []
    item = {"point": "Keep null status rows", "evidence": "db/V1.sql"}
    with pytest.raises(OutputFormatError):
        parse_role_output("Advisor", {"summary": "s", "advice": [item] * 9})


def test_specialist_blocker_needs_a_file():
    review = {"decision": "request_changes", "summary": "s", "comments": [{"severity": "blocker", "message": "m"}]}
    with pytest.raises(OutputFormatError, match="file"):
        parse_role_output("Specialist Reviewer", review)
    review["comments"][0]["file"] = "db/V2.sql"
    assert parse_role_output("Specialist Reviewer", review).decision == "request_changes"


def test_extended_roles_are_read_only_and_team_lead_uses_the_reasoning_tier():
    registry = load_registry(ROOT / "registry")
    for role_id, name in (("team_lead", "Team Lead"), ("advisor", "Advisor"),
                          ("specialist_reviewer", "Specialist Reviewer")):
        spec = registry.get_role(role_id)
        assert spec.role == name and registry.prompts[role_id].startswith(f"You are the **{name}**")
        assert spec.group is RoleGroup.EXTENDED and set(spec.tools) == {"list_files", "read_file", "search_repo"}
        assert spec.max_llm_calls == 6
        assert infer_model_kind(role_id) == "reasoning"
