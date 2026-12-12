"""L4 configuration and the code-owned checks on Team Lead decisions. Pure functions, no model calls."""
from __future__ import annotations

from collections.abc import Mapping
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator

from raac.collaboration.levels.l2_routing import ProfileFloor
from raac.common.agent_contracts import CORE_MEMBER_IDS, TEAM_STAGE, TeamLeadOutput

L4_MAX_ROUNDS = 3
L4_MAX_NEW_ROLES = 3
DEFAULT_ROLES = ("Analyst", "Planner", "Coder", "Tester", "Reviewer")


class L4Config(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid")

    version: str = Field(default="l4-team-formation-v1", min_length=1)
    level: Literal["L4"] = "L4"
    topology: Literal["team-formation"] = "team-formation"
    # A round is one Team Lead decision plus one Coder patch.
    max_rounds: int = Field(default=L4_MAX_ROUNDS, ge=1, le=L4_MAX_ROUNDS)
    hard_max_rounds: int = Field(default=L4_MAX_ROUNDS, ge=1, le=L4_MAX_ROUNDS)
    max_new_roles: int = Field(default=L4_MAX_NEW_ROLES, ge=0, le=L4_MAX_NEW_ROLES)
    profile_floor: ProfileFloor = Field(default_factory=ProfileFloor)

    @model_validator(mode="after")
    def _validate_limits(self) -> L4Config:
        if self.max_rounds > self.hard_max_rounds:
            raise ValueError("L4 max_rounds exceeds hard_max_rounds")
        for rule in self.profile_floor.rules:
            if not set(rule.require).issubset(CORE_MEMBER_IDS):
                raise ValueError(f"profile_floor rule {rule.id} may only require existing roles")
        return self


def validate_l4_config(config: Mapping[str, Any] | None = None) -> L4Config:
    """Validate L4 config while ignoring the runtime-injected ``engine``."""
    return L4Config.model_validate({key: value for key, value in (config or {}).items() if key != "engine"})


def check_team_decision(decision: TeamLeadOutput, *, team: Mapping[str, Any] | None, rounds: int,
                        floor: Mapping[str, Any], settings: L4Config) -> list[str]:
    """Codes of every broken rule that depends on run state; ``rounds`` counts finished rounds."""
    if decision.action == "stop":
        return [] if rounds else ["stop_before_first_round"]
    created = (team or {}).get("created") or {}
    blocking = (team or {}).get("blocking") or []
    new_members = {member.id: member for member in decision.team if member.brief is not None}
    ids = {member.id for member in decision.team}
    ran = {member.role for member in decision.team if member.id in decision.order}
    present = ran if not rounds else {member.role for member in decision.team}
    checks = {
        "new_role_limit": len(set(created) | set(new_members)) > settings.max_new_roles,
        "brief_changed": any(
            member_id in created and (created[member_id]["role"], created[member_id]["brief"])
            != (member.role, member.brief.model_dump()) for member_id, member in new_members.items()),
        "blocking_member_removed": not ids.issuperset(blocking),
        "profile_role_missing": not present.issuperset(floor),
        "planner_not_rerun": bool(rounds) and "Analyst" in ran and "Planner" not in ran,
    }
    return [code for code, broken in checks.items() if broken]


def default_team(floor: Mapping[str, Any]) -> tuple[list[dict[str, Any]], list[str]]:
    """Every default and profile-required role, in catalog order, all running."""
    members = [{"id": member_id, "role": role, "brief": None} for role, member_id in CORE_MEMBER_IDS.items()
               if role in DEFAULT_ROLES or role in floor]
    return members, [member["id"] for member in members]


def keep_team_order(team: Mapping[str, Any]) -> list[str]:
    """The current order without its preparation stage: the round restarts at the Coder."""
    roles = {member["id"]: member["role"] for member in team["members"]}
    return [member_id for member_id in team["order"] if TEAM_STAGE[roles[member_id]] >= TEAM_STAGE["Coder"]]


def diff_teams(before: list[dict[str, Any]], after: list[dict[str, Any]]) -> dict[str, list[Any]]:
    """Added/removed member ids; a different Coder is one replacement, since a team always has exactly one."""
    old, new = ({member["id"]: member["role"] for member in team} for team in (before, after))
    added = [member_id for member_id in new if member_id not in old]
    removed = [member_id for member_id in old if member_id not in new]
    replaced = [{"from": source, "to": target} for source in removed for target in added
                if old[source] == new[target] == "Coder"]
    swapped = {member_id for item in replaced for member_id in item.values()}
    return {"added": [item for item in added if item not in swapped],
            "removed": [item for item in removed if item not in swapped], "replaced": replaced}


def render_brief(brief: Mapping[str, str]) -> str:
    return (f"## Assigned specialization: {brief['title']}\n"
            f"Mission: {brief['mission']}\n"
            f"Guidance: {brief['guidance']}\n"
            "This section only narrows your focus. The rules, tools and output contract above, the task\n"
            "contract and the acceptance criteria always take precedence over it.")
