"""L4 Adaptive Team Formation: a Team Lead forms the team and may change it before every round.

The graph is fixed; only the path through it follows the validated ``order`` of the current round.
"""
from __future__ import annotations

from copy import deepcopy

from collections.abc import Mapping
from typing import Any

from raac.collaboration.levels.base import BaseLevel, LevelGraph
from raac.collaboration.levels.l1_fixed import (
    _patch_ref,
    _require_engine,
    retest_artifacts,
    retry_artifacts,
)
from raac.collaboration.levels.l2_routing import (
    PROFILE_AXES,
    _failed,
    _node,
    _profile,
    _state_tests_ok,
    profile_floor,
)
from raac.collaboration.levels.l4_team_policy import (
    L4Config,
    check_team_decision,
    default_team,
    diff_teams,
    keep_team_order,
    render_brief,
    validate_l4_config,
)
from raac.collaboration.role_verdicts import (
    error_kind,
    is_product_test_error,
    is_stale_report,
    is_test_side_failure,
    planner_covers_criteria,
    review_approved,
    state_ac_catalog,
)
from raac.collaboration.state import CollaborationState
from raac.collaboration.topologies import TopologySpec, TopologyStep
from raac.common.agent_contracts import CORE_MEMBER_IDS, parse_role_output
from raac.common.errors import RunGuardError, WorkspaceSnapshotError

TEMPLATES = ("Advisor", "Specialist Reviewer", "Coder")
# Review-stage role -> state key holding its latest report; team_reviews keeps one per member.
REVIEW_KEYS = {"Security Reviewer": "security_review", "Specialist Reviewer": "member_review", "Reviewer": "review"}

# Early exits (stop, failure) are added by build_graph: declaring them here would make
# team_lead -> finish the viewer's main row and stack the reviewers on one spot.
TEAM_FORMATION = TopologySpec(
    topology_id="team-formation", version="1",
    steps=(
        TopologyStep("team_lead", "Team Lead"),
        TopologyStep("analyst", "Analyst"),
        TopologyStep("planner", "Planner"),
        TopologyStep("advisor", "Advisor"),
        TopologyStep("coder", "Coder"),
        TopologyStep("tester", "Tester"),
        TopologyStep("security_reviewer", "Security Reviewer"),
        TopologyStep("specialist_reviewer", "Specialist Reviewer"),
        TopologyStep("reviewer", "Reviewer"),
        TopologyStep("finish", None),
    ),
    edges=(
        *(("team_lead", target) for target in ("analyst", "planner", "advisor", "coder")),
        *(("analyst", target) for target in ("planner", "advisor", "coder")),
        *(("planner", target) for target in ("advisor", "coder")),
        *(("advisor", target) for target in ("advisor", "analyst", "planner", "coder")),
        ("coder", "tester"),
        *(("tester", target) for target in
          ("security_reviewer", "specialist_reviewer", "reviewer", "team_lead")),
        *(("security_reviewer", target) for target in ("specialist_reviewer", "reviewer")),
        *(("specialist_reviewer", target) for target in ("specialist_reviewer", "security_reviewer", "reviewer")),
        *(("reviewer", target) for target in ("team_lead", "finish")),
    ),
    entry_node="team_lead", exit_node="finish",
)


def _role_of(team: Mapping[str, Any], member_id: str) -> str:
    return next(member["role"] for member in team["members"] if member["id"] == member_id)


def _current_member(state: CollaborationState) -> dict[str, Any]:
    team = state["team"]
    member_id = team["order"][team["cursor"]]
    return next(member for member in team["members"] if member["id"] == member_id)


def _advance(state: CollaborationState, member: Mapping[str, Any]) -> dict[str, Any]:
    """Team record after ``member`` finished its turn in the round being worked on."""
    team = state["team"]
    created = dict(team["created"])
    if member["id"] in created:
        entry = created[member["id"]]
        created[member["id"]] = {**entry, "rounds": [*entry["rounds"], len(team["history"])]}
    return {**team, "cursor": team["cursor"] + 1, "created": created}


def _verdict(role: str, review: Any, state: CollaborationState) -> tuple[str, str]:
    # Only the Reviewer answers for acceptance-criteria coverage; the others have a narrower scope.
    catalog = state_ac_catalog(state) if role == "Reviewer" else None
    return review_approved(review, ac_catalog=catalog, patch_hash=state.get("patch_hash"))


def _rejection(state: CollaborationState) -> str | None:
    """Why the team does not approve the current patch, or None when every reviewer in it does."""
    reviews = state.get("team_reviews") or {}
    for member in state["team"]["members"]:
        if member["role"] in REVIEW_KEYS:
            verdict, reason = _verdict(member["role"], reviews.get(member["id"]), state)
            if verdict != "PASS":
                return reason
    return None


def next_node(state: CollaborationState, settings: L4Config) -> str:
    team = state.get("team") or {}
    if _failed(state) or team.get("stopped"):
        return "finish"
    order, cursor = team["order"], team["cursor"]
    rounds_left = state.get("rounds", 0) < settings.max_rounds
    acceptable = _state_tests_ok(state) or is_test_side_failure(state.get("test_results"))
    if cursor and _role_of(team, order[cursor - 1]) == "Tester" and not acceptable and rounds_left:
        return "team_lead"  # a product failure is fixed first, reviewed later
    if cursor < len(order):
        return _node(_role_of(team, order[cursor]))
    if (acceptable and _rejection(state) is None) or not rounds_left:
        return "finish"
    return "team_lead"


def round_feedback(state: CollaborationState) -> dict[str, Any]:
    """What the finished round leaves open. Blockers stay until their reviewer approves."""
    return {
        "test_report": deepcopy(state.get("test_results")),
        "reviews": [{"member_id": member_id, **entry} for member_id, entry in state["team"]["blocking"].items()],
        "coder_blockers": list((state.get("coder_report") or {}).get("blockers") or []),
    }


def _advice(state: CollaborationState) -> dict[str, Any]:
    """``{"advice": ...}`` from Advisors still in the team, or nothing."""
    present = {member["id"] for member in state["team"]["members"]}
    items = [{"member_id": member_id, **entry} for member_id, entry in (state.get("advice") or {}).items()
             if member_id in present]
    if not items:
        return {}
    return {"advice": {"note": "Advisory only. The task contract and acceptance criteria take precedence.",
                       "items": items}}


def l4_outcome(state: CollaborationState, settings: L4Config) -> dict[str, Any]:
    """Terminal status; only passing tests plus every reviewer's approval give PASS."""
    if _failed(state):
        error = state.get("error") or {}
        return {"status": "aborted", "verdict": None,
                "stop_reason": error.get("kind") or "agent_failed", "error": error}
    tests_ok = _state_tests_ok(state)
    stopped = state["team"]["stopped"]
    rejection = _rejection(state)
    if tests_ok and rejection is None and not stopped:
        return {"status": "completed", "verdict": "PASS", "stop_reason": "tests_and_review_passed"}
    reason = ("lead_stopped" if stopped else "max_rounds_reached" if state.get("rounds", 0) >= settings.max_rounds
              else rejection if tests_ok else "tests_failed")
    return {"status": "rejected" if tests_ok else "completed_with_failures", "verdict": "REJECT",
            "stop_reason": reason}


class L4TeamFormation(BaseLevel):
    """Level 4 Adaptive Team Formation over the fixed ``team-formation`` graph."""

    name = "L4"
    topology = TEAM_FORMATION

    def build_graph(self, task: Any, registry: Any, config: Mapping[str, Any]) -> LevelGraph:
        if task is None:
            raise ValueError("L4TeamFormation requires a task")
        if registry is None:
            raise ValueError("L4TeamFormation requires a registry")
        settings = validate_l4_config(config)
        calls = {role: registry.get(role).spec.max_llm_calls for role in ("Team Lead", *CORE_MEMBER_IDS, *TEMPLATES)}

        def specialize(member: Mapping[str, Any]):
            role_id = registry.get(member["role"]).spec.id
            return registry.specialize(role_id, member["id"], render_brief(member["brief"]))

        async def call(member: Mapping[str, Any], state: CollaborationState, **options) -> dict[str, Any]:
            engine = _require_engine(config)
            if member["brief"] is not None:
                options["registry"] = specialize(member)
                if member["role"] != "Coder":  # a replacement Coder inherits the work; same-template members do not
                    task_id = engine._task_value(task, "task_id", engine._task_value(task, "id", state["run_id"]))
                    options["work_id"] = f"{task_id}:{member['id']}"
            return dict(await engine.invoke_agent(member["role"], state, **options))

        def lead_artifacts(state: CollaborationState, floor: Mapping[str, Any]) -> dict[str, Any]:
            team, rounds, profile = state.get("team"), state.get("rounds", 0), _profile(state)
            artifacts: dict[str, Any] = {
                "catalog": {role: calls[role] for role in CORE_MEMBER_IDS},
                "templates": {role: calls[role] for role in TEMPLATES},
                "required_by_profile": [role for role in CORE_MEMBER_IDS if role in floor],
                "limits": {"rounds_left": settings.max_rounds - rounds,
                           "new_roles_left": settings.max_new_roles - len((team or {}).get("created") or {})},
            }
            if profile is not None:
                artifacts["requirement_profile"] = {
                    axis: {key: profile[axis][key] for key in ("score", "confidence") if key in profile[axis]}
                    for axis in PROFILE_AXES if isinstance(profile.get(axis), Mapping)
                }
            if team:
                artifacts.update(current_team=team["members"], blocking_members=list(team["blocking"]),
                                 last_round={"round": rounds, **round_feedback(state)})
            return artifacts

        async def team_lead(state: CollaborationState) -> Mapping[str, Any]:
            engine = _require_engine(config)
            previous, rounds = state.get("team"), state.get("rounds", 0)
            floor = profile_floor(_profile(state), settings)
            update: dict[str, Any] = {}
            decision = None
            try:
                update = dict(await engine.invoke_agent(
                    "Team Lead", {**state, "rounds": rounds + 1},
                    incoming_message={"from": "caller", "requirement": state.get("requirement", "")},
                    artifacts=lead_artifacts(state, floor), output_key="team_raw"))
                decision = parse_role_output("Team Lead", update["team_raw"])
                violations = check_team_decision(decision, team=previous, rounds=rounds, floor=floor,
                                                 settings=settings)
            except (RunGuardError, WorkspaceSnapshotError):
                raise
            except Exception as exc:  # noqa: BLE001 -- a failed or malformed decision falls back like an invalid one.
                violations = [error_kind(exc)]

            def log(event: str, **fields) -> None:
                engine._log({"event": event, "run_id": state.get("run_id"), "level": settings.level,
                             "round": rounds + 1, **fields})

            before = previous["members"] if previous else []
            if violations:
                log("team_decision_rejected", violations=violations,
                    reason="Quyết định của Team Lead không hợp lệ: " + ", ".join(violations))
                members, order = (before, keep_team_order(previous)) if previous else default_team(floor)
                source, action, evidence = "fallback", "run", []
                reason = "Giữ đội hiện tại" if previous else "Dùng đội mặc định"
            else:
                source, action, reason, evidence = "llm", decision.action, decision.reason, decision.evidence
                members = [member.model_dump() for member in decision.team] if action == "run" else before
                order = decision.order
            created = dict(previous["created"]) if previous else {}
            for member in members:
                if member["brief"] is not None and member["id"] not in created:
                    created[member["id"]] = {"role": member["role"], "brief": member["brief"], "rounds": [],
                                             "prompt_hash": specialize(member).get(member["role"]).prompt_hash}
            entry = {"round": rounds + 1, "source": source, "action": action, "members": members, "order": order,
                     **diff_teams(before, members), "reason": reason, "evidence": evidence, "rejected": violations}
            why = {"source": source, "reason": reason, "evidence": evidence}
            if previous is None:
                log("team_formed", members=members, order=order, **why)
            elif entry["added"] or entry["removed"] or entry["replaced"]:
                log("team_changed", before=before, after=members, added=entry["added"], removed=entry["removed"],
                    replaced=entry["replaced"], **why)
            log("round_planned", action=action, order=order, **why)
            return {**update, "team": {
                "members": members, "order": order, "cursor": 0, "created": created,
                "blocking": dict(previous["blocking"]) if previous else {}, "stopped": action == "stop",
                "history": [*(previous["history"] if previous else []), entry]}}

        def prep_incoming(state: CollaborationState) -> dict[str, Any]:
            if state.get("rounds", 0):
                return {"from": "Team Lead", "content": round_feedback(state)}
            return {"from": "Team Lead", "requirement": state.get("requirement", "")}

        def context(state: CollaborationState) -> dict[str, Any]:
            return {name: state[key] for name, key in (("spec", "analysis"), ("plan", "plan"))
                    if state.get(key) is not None}

        async def analyst(state: CollaborationState) -> Mapping[str, Any]:
            member = _current_member(state)
            update = await call(member, {**state, "rounds": state.get("rounds", 0) + 1},
                                incoming_message=prep_incoming(state), artifacts=context(state),
                                output_key="analysis")
            return {**update, "team": _advance(state, member)}

        async def planner(state: CollaborationState) -> Mapping[str, Any]:
            member = _current_member(state)
            update = await call(member, {**state, "rounds": state.get("rounds", 0) + 1},
                                incoming_message=prep_incoming(state),
                                artifacts={**context(state), **_advice(state)}, output_key="plan")
            if not planner_covers_criteria(update.get("plan"), state_ac_catalog(state)):
                return {**update, "status": "failed", "error": {"agent_id": "planner", "kind": "incomplete_plan"}}
            return {**update, "team": _advance(state, member)}

        async def advisor(state: CollaborationState) -> Mapping[str, Any]:
            member, round_number = _current_member(state), state.get("rounds", 0) + 1
            update = await call(member, {**state, "rounds": round_number}, incoming_message=prep_incoming(state),
                                artifacts=context(state))
            output = update["agent_outputs"][0]["output"]
            advice = {"title": member["brief"]["title"], "summary": output["summary"], "advice": output["advice"]}
            return {**update, "team": _advance(state, member),
                    "advice": {**(state.get("advice") or {}), member["id"]: advice},
                    "iterations": [{"round": round_number, "stage": "advisor", "member_id": member["id"],
                                    "advice_count": len(output["advice"])}]}

        async def coder(state: CollaborationState) -> Mapping[str, Any]:
            member, round_number = _current_member(state), state.get("rounds", 0) + 1
            artifacts = context(state)
            if round_number > 1:
                # A continued Coder session only sees incoming_message and artifacts.test_report.
                feedback = round_feedback(state)
                del feedback["test_report"]
                artifacts.update(retry_artifacts(state))
                incoming = {"from": "Team Lead", "content": {**feedback, **_advice(state)}}
            else:
                artifacts.update(_advice(state))
                sender, content = next(
                    ((name, state[key]) for name, key in (("Planner", "plan"), ("Analyst", "analysis"))
                     if state.get(key) is not None), ("Team Lead", state.get("requirement", "")))
                incoming = {"from": sender, "content": content}
            update = await call(member, {**state, "rounds": round_number}, incoming_message=incoming,
                                artifacts=artifacts, output_key="patch")
            patch = update.get("patch") if isinstance(update.get("patch"), str) else ""
            return {**update, "rounds": round_number, "team": _advance(state, member),
                    "test_results": None, "review": None, "security_review": None, "member_review": None,
                    "team_reviews": {},
                    "iterations": [{"round": round_number, "stage": "coder", "member_id": member["id"],
                                    "trigger": incoming["from"], **_patch_ref(patch)}]}

        async def tester(state: CollaborationState) -> Mapping[str, Any]:
            member = _current_member(state)
            patch = state.get("patch") or ""
            update = await call(member, state, incoming_message={"from": "Coder", "patch": patch},
                                artifacts={**context(state), "patch": patch, **retest_artifacts(state)},
                                output_key="test_results")
            report = update.get("test_results")
            if is_stale_report(report, state.get("patch_hash")):
                return {**update, "status": "failed", "error": {"agent_id": "tester", "kind": "stale_test_report"}}
            if report["status"] == "error" and not is_product_test_error(report):
                return {**update, "status": "failed", "error": {"agent_id": "tester", "kind": "test_execution_error"}}
            return {**update, "team": _advance(state, member),
                    "iterations": [{"round": state.get("rounds", 0), "stage": "tester", "member_id": member["id"],
                                    "tests_passed": _state_tests_ok({**state, **update}),
                                    "test_report": deepcopy(report)}]}

        async def review(state: CollaborationState) -> Mapping[str, Any]:
            member = _current_member(state)
            role, key = member["role"], REVIEW_KEYS[member["role"]]
            artifacts = {**context(state), "patch": state.get("patch") or "", "test_report": state.get("test_results")}
            if state.get("coder_report"):
                artifacts["coder_report"] = state["coder_report"]
            update = await call(member, state, incoming_message={"from": "Tester", "content": state["test_results"]},
                                artifacts=artifacts, output_key=key)
            report = update[key]
            if is_stale_report(report, state.get("patch_hash")):
                return {**update, "status": "failed", "error": {"agent_id": _node(role), "kind": f"stale_{key}_report"}}
            verdict, reason = _verdict(role, report, state)
            team = _advance(state, member)
            blocking = {member_id: entry for member_id, entry in team["blocking"].items() if member_id != member["id"]}
            if verdict != "PASS":
                blocking[member["id"]] = {
                    "role": role, "round": state.get("rounds", 0), "reason": reason, "summary": report["summary"],
                    "blockers": [item for item in report["comments"] if item["severity"] == "blocker"]}
            return {**update, "team": {**team, "blocking": blocking},
                    "team_reviews": {**(state.get("team_reviews") or {}), member["id"]: report},
                    "iterations": [{"round": state.get("rounds", 0), "stage": _node(role), "member_id": member["id"],
                                    "review_verdict": verdict, "review": report}]}

        def finish(state: CollaborationState) -> Mapping[str, Any]:
            end = l4_outcome(state, settings)
            team = state.get("team") or {}
            created = team.get("created") or {}
            result = {
                "run_id": state.get("run_id"),
                "level": settings.level,
                "topology": TEAM_FORMATION.topology_id,
                "topology_version": TEAM_FORMATION.version,
                "roles": [member["role"] for member in team.get("members") or ()],
                "team": {key: team.get(key) for key in ("members", "order", "blocking")} if team else None,
                "team_history": team.get("history") or [],
                "created_roles": [{"id": member_id, **entry} for member_id, entry in created.items()],
                "formation_used": any(entry["rounds"] for entry in created.values()),
                "requirement_profile": _profile(state),
                "max_rounds": settings.max_rounds,
                "rounds_completed": state.get("rounds", 0),
                "analysis": state.get("analysis"),
                "plan": state.get("plan"),
                "patch": state.get("patch"),
                "coder_report": state.get("coder_report"),
                "test_results": state.get("test_results"),
                "review": state.get("review"),
                "team_reviews": state.get("team_reviews") or {},
                "iterations": list(state.get("iterations") or []),
                **end,
            }
            return {"status": "failed" if end["status"] == "aborted" else end["status"], "result": result}

        nodes = {"team_lead": team_lead, "analyst": analyst, "planner": planner, "advisor": advisor, "coder": coder,
                 "tester": tester, "security_reviewer": review, "specialist_reviewer": review, "reviewer": review,
                 "finish": finish}
        targets: dict[str, dict[str, str]] = {}
        for source, target in TEAM_FORMATION.edges:
            targets.setdefault(source, {"finish": "finish"})[target] = target
        return LevelGraph(
            nodes=nodes, edges=(), entry_node=TEAM_FORMATION.entry_node, exit_node=TEAM_FORMATION.exit_node,
            conditional_edges={source: (lambda state: next_node(state, settings), reachable)
                               for source, reachable in targets.items()})
