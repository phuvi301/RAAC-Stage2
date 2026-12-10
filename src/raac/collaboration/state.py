"""State owned by collaboration orchestration, not an individual agent lifecycle."""
from __future__ import annotations

import operator
from typing import Annotated, Any, TypedDict


class CollaborationState(TypedDict, total=False):
    run_id: str
    task: Any
    requirement: str
    analysis: Any
    ac_catalog: dict[str, str]
    plan: Any
    patch: str | None
    patch_hash: str | None
    coder_report: dict[str, Any] | None
    repository_changes: list[dict[str, Any]]
    test_results: Any
    # Immutable per-round history for levels with feedback loops; current artifacts above stay latest-only.
    iterations: Annotated[list[dict[str, Any]], operator.add]
    feedback: dict[str, Any] | None
    messages: Annotated[list[Any], operator.add]
    agent_outputs: Annotated[list[dict[str, Any]], operator.add]
    tool_observations: Annotated[list[dict[str, Any]], operator.add]
    rounds: int
    active_agent: str | None
    level: str
    registry_version: str
    routing_raw: Any
    routing: dict[str, Any] | None
    # L4: the Team Lead's raw decision, the team record and the round's per-member outputs.
    team_raw: Any
    team: dict[str, Any] | None
    advice: dict[str, Any]
    member_review: Any
    team_reviews: dict[str, Any]
    events: Annotated[list[dict[str, Any]], operator.add]
    result: Any
    review: Any
    security_review: Any
    status: str
    error: dict[str, str] | None


def initial_state(*, run_id: str, task: Any, level: str, registry_version: str) -> CollaborationState:
    """Create a fresh collaboration state; Layer 1 state is intentionally absent."""
    requirement = task.get("requirement", "") if isinstance(task, dict) else getattr(task, "requirement", "")
    return {
        "run_id": run_id,
        "task": task,
        "requirement": requirement,
        "analysis": None,
        "ac_catalog": {},
        "plan": None,
        "patch": None,
        "patch_hash": None,
        "coder_report": None,
        "repository_changes": [],
        "test_results": None,
        "iterations": [],
        "feedback": None,
        "messages": [],
        "agent_outputs": [],
        "tool_observations": [],
        "rounds": 0,
        "active_agent": None,
        "level": level,
        "registry_version": registry_version,
        "routing_raw": None,
        "routing": None,
        "team_raw": None,
        "team": None,
        "advice": {},
        "member_review": None,
        "team_reviews": {},
        "events": [],
        "result": None,
        "review": None,
        "security_review": None,
        "status": "running",
        "error": None,
    }
