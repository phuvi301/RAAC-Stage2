"""Team decision rules that depend on run state. Pure functions, no model."""
from __future__ import annotations

from pathlib import Path

import pytest
import yaml
from pydantic import ValidationError

from raac.collaboration.levels.l4_team_policy import (
    check_team_decision,
    default_team,
    diff_teams,
    keep_team_order,
    render_brief,
    validate_l4_config,
)
from raac.common.agent_contracts import TeamLeadOutput

ROOT = Path(__file__).resolve().parents[3]
BRIEF = {"title": "T", "mission": "M", "guidance": "G", "gap": "P"}
CODER, TESTER, REVIEWER = ({"id": r.lower(), "role": r, "brief": None} for r in ("Coder", "Tester", "Reviewer"))
ANALYST, PLANNER = ({"id": r.lower(), "role": r, "brief": None} for r in ("Analyst", "Planner"))
SECURITY = {"id": "security_reviewer", "role": "Security Reviewer", "brief": None}
CORE = [CODER, TESTER, REVIEWER]
SETTINGS = validate_l4_config({})


def new(member_id, role="Advisor", brief=BRIEF):
    return {"id": member_id, "role": role, "brief": dict(brief)}


def decide(team=CORE, order=None):
    by_stage = {"Coder": 1, "Tester": 2, "Security Reviewer": 3, "Specialist Reviewer": 3, "Reviewer": 4}
    ordered = [m["id"] for m in sorted(team, key=lambda m: by_stage.get(m["role"], 0))]
    return TeamLeadOutput.model_validate(
        {"action": "run", "team": list(team), "order": ordered if order is None else order, "reason": "r"})


def record(created=(), blocking=(), members=CORE):
    return {"members": list(members), "order": ["coder", "tester", "reviewer"], "cursor": 3,
            "created": {m["id"]: {"role": m["role"], "brief": m["brief"], "prompt_hash": "h", "rounds": [1]}
                        for m in created},
            "blocking": list(blocking), "stopped": False, "history": []}


def check(decision, team=None, rounds=1, floor=None, settings=SETTINGS):
    return check_team_decision(decision, team=team, rounds=rounds, floor=floor or {}, settings=settings)


def test_new_role_limit_counts_removed_roles():
    created = [new("a1"), new("a2"), new("a3")]
    assert check(decide([new("a4"), *CORE]), record(created)) == ["new_role_limit"]
    assert check(decide([new("a1"), *CORE]), record(created)) == []


def test_first_team_may_use_the_whole_allowance_but_not_more():
    three = [new("a1"), new("a2"), new("a3")]
    assert check(decide([*three, *CORE]), rounds=0) == []
    assert check(decide([*three, new("a4"), *CORE]), rounds=0) == ["new_role_limit"]


def test_created_role_keeps_its_brief_and_template():
    team = record([new("a1")])
    assert check(decide([new("a1", brief={**BRIEF, "mission": "other"}), *CORE]), team) == ["brief_changed"]
    assert check(decide([new("a1", role="Specialist Reviewer"), *CORE]), team) == ["brief_changed"]


def test_blocking_member_cannot_leave():
    integrity = new("integrity", role="Specialist Reviewer")
    team = record([integrity], blocking=["integrity"])
    assert check(decide(CORE), team) == ["blocking_member_removed"]
    assert check(decide([integrity, *CORE]), team) == []


def test_profile_roles_required():
    security = {"Security Reviewer": ["S>=3"]}
    assert check(decide(CORE), rounds=0, floor=security) == ["profile_role_missing"]
    assert check(decide(CORE), record(), floor=security) == ["profile_role_missing"]
    assert check(decide([SECURITY, *CORE]), record(), floor=security) == []
    benched = decide([PLANNER, *CORE], ["coder", "tester", "reviewer"])
    assert check(benched, rounds=0, floor={"Planner": ["C>=3"]}) == ["profile_role_missing"]
    assert check(benched, record(), floor={"Planner": ["C>=3"]}) == []


def test_analyst_rerun_needs_planner():
    assert check(decide([ANALYST, *CORE]), record()) == ["planner_not_rerun"]
    assert check(decide([ANALYST, PLANNER, *CORE]), record()) == []
    assert check(decide([ANALYST, *CORE]), rounds=0) == []


def test_stop_only_after_a_round_and_ignores_the_other_rules():
    stop = TeamLeadOutput(action="stop", reason="r")
    assert check(stop, rounds=0) == ["stop_before_first_round"]
    assert check(stop, record(blocking=["reviewer"]), floor={"Planner": ["C>=3"]}) == []


def test_all_violations_are_reported_together():
    assert check(decide(CORE), record(blocking=["gone"]), floor={"Planner": ["C>=3"]}) == [
        "blocking_member_removed", "profile_role_missing"]


def test_default_team_includes_profile_roles():
    members, order = default_team({"Security Reviewer": ["S>=3"]})
    assert order == ["analyst", "planner", "coder", "tester", "security_reviewer", "reviewer"]
    assert [m["id"] for m in members] == order and all(m["brief"] is None for m in members)
    assert default_team({})[1] == ["analyst", "planner", "coder", "tester", "reviewer"]


def test_kept_team_restarts_from_the_coder():
    team = {**record(members=[PLANNER, new("a1"), *CORE]), "order": ["a1", "planner", "coder", "tester", "reviewer"]}
    assert keep_team_order(team) == ["coder", "tester", "reviewer"]


def test_coder_swap_is_one_replacement():
    after = [new("sql_coder", role="Coder"), TESTER, REVIEWER]
    assert diff_teams(CORE, after) == {
        "added": [], "removed": [], "replaced": [{"from": "coder", "to": "sql_coder"}]}
    assert diff_teams([PLANNER, *CORE], [new("a1"), *CORE]) == {"added": ["a1"], "removed": ["planner"], "replaced": []}
    assert diff_teams(CORE, CORE) == {"added": [], "removed": [], "replaced": []}


def test_rendered_brief_keeps_the_original_rules_on_top():
    text = render_brief(BRIEF)
    assert text.startswith("## Assigned specialization: T\nMission: M\nGuidance: G\n")
    assert "always take precedence over it." in text and "gap" not in text.lower()


def test_shipped_config_is_valid_and_shares_the_l2_floor():
    l4 = yaml.safe_load((ROOT / "configs/levels/l4_team_formation.yaml").read_text(encoding="utf-8-sig"))
    l2 = yaml.safe_load((ROOT / "configs/levels/l2_routing.yaml").read_text(encoding="utf-8-sig"))
    assert validate_l4_config({**l4, "engine": object()}).max_new_roles == 3
    assert l4["version"] == "l4-team-formation-v1" and l4["profile_floor"] == l2["profile_floor"]


@pytest.mark.parametrize("bad", [{"max_rounds": 4}, {"max_rounds": 0}, {"max_new_roles": 4}, {"hard_max_rounds": 4},
                                 {"max_rounds": 3, "hard_max_rounds": 2}, {"surprise": 1}])
def test_config_limits_are_enforced(bad):
    with pytest.raises(ValidationError):
        validate_l4_config(bad)
