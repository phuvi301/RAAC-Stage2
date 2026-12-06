"""L2 Adaptive Routing: Router selects a subset of L1 roles (always keeping Coder and Tester)."""
from __future__ import annotations

import json
from collections.abc import Mapping
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, ValidationError, model_validator

from raac.collaboration.levels.base import BaseLevel, LevelGraph
from raac.collaboration.levels.l1_fixed import (
    _patch_ref,
    _require_engine,
    retry_artifacts,
)
from raac.collaboration.role_verdicts import (
    is_product_test_error,
    is_stale_report,
    is_test_side_failure,
    planner_covers_criteria,
    review_approved,
    state_ac_catalog,
    tests_passed,
)
from raac.collaboration.state import CollaborationState
from raac.collaboration.topologies import TopologySpec, TopologyStep
from raac.common.agent_contracts import (
    OutputFormatError,
    RouterOutput,
    parse_role_output,
)
from raac.common.report_context import compact_test_report

# L2 routes over its own fixed five-role catalog; L1 now uses a separate fixed workflow.
L2_CATALOG: tuple[str, ...] = (
    "Analyst", "Planner", "Coder", "Tester", "Security Reviewer", "Reviewer",
)
L2_REQUIRED_ROLES: tuple[str, ...] = ("Coder", "Tester")
L2_OPTIONAL_ROLES: tuple[str, ...] = ("Analyst", "Planner", "Security Reviewer", "Reviewer")
# Review stage after the Tester, in catalog order; its last selected role decides the feedback loop.
L2_REVIEWERS: tuple[str, ...] = ("Security Reviewer", "Reviewer")
# Review-stage role -> state key holding its report.
L2_REVIEW_KEYS: Mapping[str, str] = {"Security Reviewer": "security_review", "Reviewer": "review"}
L2_MAX_ROUNDS = 2

L2_ROUTED_LINEAR = TopologySpec(
    topology_id="linear-routed",
    version="2",
    steps=(
        TopologyStep("router", "Router"),
        TopologyStep("analyst", "Analyst"),
        TopologyStep("planner", "Planner"),
        TopologyStep("coder", "Coder"),
        TopologyStep("tester", "Tester"),
        TopologyStep("security_reviewer", "Security Reviewer"),
        TopologyStep("reviewer", "Reviewer"),
        TopologyStep("finish", None),
    ),
    edges=(
        ("router", "analyst"),
        ("router", "planner"),
        ("router", "coder"),
        ("analyst", "planner"),
        ("analyst", "coder"),
        ("planner", "coder"),
        ("coder", "tester"),
        ("tester", "security_reviewer"),
        ("tester", "reviewer"),
        ("security_reviewer", "reviewer"),
        ("security_reviewer", "coder"),
        ("security_reviewer", "finish"),
        ("tester", "coder"),
        ("tester", "finish"),
        ("reviewer", "coder"),
        ("reviewer", "finish"),
    ),
    entry_node="router",
    exit_node="finish",
)


PROFILE_AXES = ("complexity", "testability", "security", "architecture_impact")


class FloorRule(BaseModel):
    """Requirement Profile axis score at or above ``min_score`` makes ``require`` roles mandatory."""

    model_config = ConfigDict(strict=True, extra="forbid")

    id: str = Field(min_length=1)
    axis: Literal["complexity", "testability", "security", "architecture_impact"]
    min_score: int = Field(ge=1, le=5)
    require: list[str] = Field(min_length=1)


class ProfileFloor(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid")

    # An axis scored with lower confidence counts as triggered: keeping a role is the safe default.
    min_confidence: float = Field(default=0.5, ge=0.0, le=1.0)
    rules: list[FloorRule] = Field(default_factory=list)


class LateGate(BaseModel):
    """Evidence gate after the Tester: may prune a selected Reviewer for a small, passing, non-sensitive patch."""

    model_config = ConfigDict(strict=True, extra="forbid")

    enabled: bool = False
    max_patch_files: int = Field(default=1, ge=0)
    max_patch_lines: int = Field(default=20, ge=0)
    sensitive_path_patterns: list[str] = Field(default_factory=list)


class L2Config(BaseModel):
    """Fixed catalog and routing boundaries for L2 Adaptive Routing."""

    model_config = ConfigDict(strict=True, extra="forbid")

    version: str = Field(default="l2-routing-v2", min_length=1)
    level: Literal["L2"] = "L2"
    topology: Literal["linear-routed"] = "linear-routed"
    router_role: Literal["Router"] = "Router"
    roles: tuple[str, ...] = L2_CATALOG
    required_roles: tuple[str, ...] = L2_REQUIRED_ROLES
    optional_roles: tuple[str, ...] = L2_OPTIONAL_ROLES
    fallback: Literal["L1"] = "L1"
    profile_floor: ProfileFloor = Field(default_factory=ProfileFloor)
    late_gate: LateGate = Field(default_factory=LateGate)
    # Ablation only: run exactly these roles, without the Router, the profile floor or the late gate.
    forced_roles: tuple[str, ...] | None = None
    # Same feedback policy as L1: a round is one Coder patch; Tester/Reviewer may loop back.
    max_rounds: int = Field(default=L2_MAX_ROUNDS, ge=1, le=L2_MAX_ROUNDS)
    hard_max_rounds: int = Field(default=L2_MAX_ROUNDS, ge=1, le=L2_MAX_ROUNDS)

    @model_validator(mode="before")
    @classmethod
    def _coerce_sequences(cls, data: Any) -> Any:
        if isinstance(data, Mapping):
            cleaned = {k: v for k, v in data.items() if k != "engine"}
            for key in ("roles", "required_roles", "optional_roles", "forced_roles"):
                if isinstance(cleaned.get(key), list):
                    cleaned[key] = tuple(cleaned[key])
            return cleaned
        return data

    @model_validator(mode="after")
    def _validate_l2_rules(self) -> L2Config:
        if self.roles != L2_CATALOG:
            raise ValueError(f"L2 catalog is fixed to {list(L2_CATALOG)}; got {list(self.roles)}")
        if not set(L2_REQUIRED_ROLES).issubset(self.required_roles):
            raise ValueError("L2 required_roles must always include Coder and Tester")
        if not set(self.required_roles).issubset(self.roles):
            raise ValueError("L2 required_roles must be a subset of the fixed role catalog")
        expected_optional = tuple(r for r in self.roles if r not in self.required_roles)
        if set(self.optional_roles) != set(expected_optional):
            raise ValueError("L2 optional_roles must complement required_roles within the fixed catalog")
        if self.max_rounds > self.hard_max_rounds:
            raise ValueError("L2 max_rounds exceeds hard_max_rounds")
        if self.forced_roles is not None:
            if not set(self.required_roles).issubset(self.forced_roles):
                raise ValueError("forced_roles must include Coder and Tester")
            if list(self.forced_roles) != [r for r in self.roles if r in self.forced_roles]:
                raise ValueError("forced_roles must follow the catalog order without duplicates or unknown roles")
        for rule in self.profile_floor.rules:
            if not set(rule.require).issubset(self.optional_roles):
                raise ValueError(f"profile_floor rule {rule.id} may only require optional catalog roles")
        return self


def validate_l2_config(config: Mapping[str, Any] | None = None) -> L2Config:
    """Validate L2 config while ignoring runtime-injected keys like ``engine``."""
    return L2Config.model_validate(dict(config or {}))


def profile_floor(profile: Mapping[str, Any] | None, settings: L2Config) -> dict[str, list[str]]:
    """Roles the Requirement Profile makes mandatory, mapped to the rule ids that required them."""
    floor: dict[str, list[str]] = {}
    if not isinstance(profile, Mapping):
        return floor
    for rule in settings.profile_floor.rules:
        axis = profile.get(rule.axis)
        if not isinstance(axis, Mapping) or not isinstance(axis.get("score"), int):
            continue
        confidence = axis.get("confidence", 1.0)
        if axis["score"] >= rule.min_score or confidence < settings.profile_floor.min_confidence:
            for role in rule.require:
                floor.setdefault(role, []).append(rule.id)
    return floor


def parse_router_decision(raw: Any, settings: L2Config) -> RouterOutput:
    """Validate router output against RouterOutput schema and L2Config required_roles."""
    if isinstance(raw, RouterOutput):
        parsed = raw
    elif isinstance(raw, str):
        parsed = parse_role_output("router", raw)
    elif isinstance(raw, Mapping):
        try:
            parsed = RouterOutput.model_validate(dict(raw))
        except ValidationError as exc:
            raise OutputFormatError(f"router: {exc}") from exc
    else:
        raise OutputFormatError("router: output must be a JSON object")
    if not set(settings.required_roles).issubset(parsed.selected_roles):
        raise OutputFormatError("router: selected_roles missing required roles")
    return parsed


def _fallback_routing(settings: L2Config, fallback_reason: str) -> dict[str, Any]:
    return {
        "source": "fallback_l1",
        "selected_roles": list(settings.roles),
        "skipped": [],
        "reason": f"Fallback to full L2 catalog ({fallback_reason})",
        "fallback_reason": fallback_reason,
    }


def _next_node_after(current_role: str | None, state: CollaborationState) -> str:
    if state.get("status") == "failed" or state.get("error"):
        return "finish"
    routing = state.get("routing") or {}
    selected = routing.get("selected_roles") or list(L2_CATALOG)
    order = [role for role in L2_CATALOG if role in selected]
    if current_role is None:
        return order[0].lower() if order else "finish"
    if current_role not in order:
        idx_in_catalog = L2_CATALOG.index(current_role)
        remaining = [r for r in L2_CATALOG[idx_in_catalog + 1 :] if r in selected]
        return remaining[0].lower() if remaining else "finish"
    idx = order.index(current_role)
    return order[idx + 1].lower() if idx + 1 < len(order) else "finish"


def _failed(state: CollaborationState) -> bool:
    return state.get("status") == "failed" or bool(state.get("error"))


def _review_stage(state: CollaborationState) -> list[str]:
    routing = state.get("routing") or {}
    selected = routing.get("selected_roles") or list(L2_CATALOG)
    # A late-gate prune only holds for the round whose patch was the evidence.
    pruned = {role for rev in routing.get("revisions") or () if rev.get("round") == state.get("rounds", 0)
              for role in rev.get("pruned", ())}
    return [role for role in L2_REVIEWERS if role in selected and role not in pruned]


def _profile(state: CollaborationState) -> Mapping[str, Any] | None:
    task = state.get("task")
    profile = task.get("requirement_profile") if isinstance(task, Mapping) else None
    return profile if isinstance(profile, Mapping) else None


def _node(role: str) -> str:
    return role.lower().replace(" ", "_")


def _state_tests_ok(state: CollaborationState) -> bool:
    return tests_passed(state.get("test_results"), ac_catalog=state_ac_catalog(state),
                        patch_hash=state.get("patch_hash"))


def _review_verdict(role: str, state: CollaborationState) -> tuple[str, str]:
    # The Security Reviewer has a security-only scope, so acceptance-criteria coverage is not required of it.
    catalog = state_ac_catalog(state) if role == "Reviewer" else None
    return review_approved(state.get(L2_REVIEW_KEYS[role]), ac_catalog=catalog,
                           patch_hash=state.get("patch_hash"))


def _reviews_approved(state: CollaborationState) -> tuple[bool, str]:
    """All selected review-stage roles approve; returns (approved, first rejection reason)."""
    for role in _review_stage(state):
        verdict, reason = _review_verdict(role, state)
        if verdict != "PASS":
            return False, reason
    return True, ""


def _rejecting_reviewer(state: CollaborationState) -> str | None:
    return next((role for role in _review_stage(state) if _review_verdict(role, state)[0] != "PASS"), None)


def patch_stats(patch: str) -> tuple[int, int, list[str]]:
    """(files, changed +/- lines, paths) of a unified diff."""
    paths: list[str] = []
    old_path, changed = None, 0
    for line in patch.splitlines():
        if line.startswith("--- "):
            old_path = line[4:].strip().removeprefix("a/")
        elif line.startswith("+++ "):
            new_path = line[4:].strip().removeprefix("b/")
            # shortcut: a removed content line starting with "-- " is read as a header; diffs here come from git.
            paths.append(old_path if new_path == "/dev/null" and old_path else new_path)
        elif line.startswith(("+", "-")):
            changed += 1
    return len(paths), changed, paths


def late_gate(state: CollaborationState, settings: L2Config) -> dict[str, Any] | None:
    """Evidence for pruning the Reviewer after a passing round-1 Tester run, else None."""
    gate = settings.late_gate
    routing = state.get("routing") or {}
    if not gate.enabled or state.get("rounds", 0) != 1 or routing.get("source") == "forced":
        return None
    if "Reviewer" not in (routing.get("selected_roles") or ()) or "Reviewer" in (routing.get("floor") or {}):
        return None
    patch = state.get("patch") if isinstance(state.get("patch"), str) else ""
    if not patch.strip() or not _state_tests_ok(state):
        return None
    files, lines, paths = patch_stats(patch)
    if files > gate.max_patch_files or lines > gate.max_patch_lines:
        return None
    if any(pattern.lower() in path.lower() for path in paths for pattern in gate.sensitive_path_patterns):
        return None
    return {"files": files, "lines": lines, "paths": paths}


def route_after_l2_tester(state: CollaborationState, settings: L2Config) -> str:
    """L1's Tester policy over the selected review stage (finish when no reviewer is selected)."""
    if _failed(state):
        return "finish"
    stage = _review_stage(state)
    review_or_finish = _node(stage[0]) if stage else "finish"
    if _state_tests_ok(state) or is_test_side_failure(state.get("test_results")):
        return review_or_finish
    return "coder" if state.get("rounds", 0) < settings.max_rounds else review_or_finish


def route_after_l2_review(state: CollaborationState, settings: L2Config) -> str:
    """L1's Code Reviewer policy, applied after the last selected review-stage role."""
    if _failed(state):
        return "finish"
    approved = _reviews_approved(state)[0]
    if approved and (_state_tests_ok(state) or is_test_side_failure(state.get("test_results"))):
        return "finish"
    return "coder" if state.get("rounds", 0) < settings.max_rounds else "finish"


def l2_outcome(state: CollaborationState, settings: L2Config) -> dict[str, Any]:
    """Terminal status with L1 semantics; failing tests never produce PASS."""
    if _failed(state):
        error = state.get("error") or {}
        return {"status": "aborted", "verdict": None,
                "stop_reason": error.get("kind") or "agent_failed", "error": error}
    tests_ok = _state_tests_ok(state)
    final_round = state.get("rounds", 0) >= settings.max_rounds
    if not tests_ok:
        return {"status": "completed_with_failures", "verdict": "REJECT",
                "stop_reason": "max_rounds_reached" if final_round else "tests_failed"}
    if not _review_stage(state):
        return {"status": "completed", "verdict": "PASS", "stop_reason": "tests_passed_no_review"}
    approved, reason = _reviews_approved(state)
    if approved:
        return {"status": "completed", "verdict": "PASS", "stop_reason": "tests_and_review_passed"}
    return {"status": "rejected", "verdict": "REJECT",
            "stop_reason": "max_rounds_reached" if final_round else reason}


class L2Routing(BaseLevel):
    """Level 2 Adaptive Routing: Router activates a subset of the fixed 5-role pipeline."""

    name = "L2"
    topology = L2_ROUTED_LINEAR
    roles = L2_CATALOG

    def build_graph(self, task: Any, registry: Any, config: Mapping[str, Any]) -> LevelGraph:
        if task is None:
            raise ValueError("L2Routing requires a task")
        if registry is None:
            raise ValueError("L2Routing requires a registry")
        settings = validate_l2_config(config)
        registry.get(settings.router_role)
        for role_name in settings.roles:
            registry.get(role_name)

        async def router(state: CollaborationState) -> Mapping[str, Any]:
            engine = _require_engine(config)
            requirement = state.get("requirement", "")
            raw_output: Any = None
            agent_updates: dict[str, Any] = {}
            fallback_reason: str | None = None
            profile = _profile(state)
            forced = settings.forced_roles
            floor = {} if forced is not None else profile_floor(profile, settings)
            router_artifacts = {
                "role_costs": {role: registry.get(role).spec.max_llm_calls for role in settings.roles},
                "required_by_profile": [r for r in L2_CATALOG if r in floor],
            }
            if profile is not None:
                router_artifacts["requirement_profile"] = {
                    axis: {k: profile[axis][k] for k in ("score", "confidence") if k in profile[axis]}
                    for axis in PROFILE_AXES if isinstance(profile.get(axis), Mapping)
                }
            if forced is not None:
                routing = {
                    "source": "forced",
                    "selected_roles": list(forced),
                    "skipped": [{"role": r, "reason": "forced_roles ablation config"}
                                for r in L2_CATALOG if r not in forced],
                    "reason": "forced_roles ablation config",
                    "fallback_reason": None,
                }
            else:
                try:
                    agent_updates = dict(
                        await engine.invoke_agent(
                            settings.router_role,
                            {**state, "rounds": 1},
                            incoming_message={"from": "caller", "requirement": requirement},
                            artifacts=router_artifacts,
                            output_key="routing_raw",
                        )
                    )
                    raw_output = agent_updates.get("routing_raw")
                    if isinstance(raw_output, str):
                        try:
                            raw_json = json.loads(raw_output)
                        except ValueError:
                            raw_json = raw_output
                    else:
                        raw_json = raw_output
                    decision = parse_router_decision(raw_json, settings)
                    # The profile floor is code, not advice: roles it requires are added back if skipped.
                    overrides = [r for r in L2_CATALOG if r in floor and r not in decision.selected_roles]
                    routing = {
                        "source": "router",
                        "selected_roles": [r for r in L2_CATALOG if r in decision.selected_roles or r in floor],
                        "skipped": [item.model_dump(mode="json") for item in decision.skipped
                                    if item.role not in floor],
                        "reason": decision.reason,
                        "fallback_reason": None,
                        "floor_overrides": overrides,
                    }
                except Exception as exc:  # noqa: BLE001 -- invalid router output or call failure falls back to L1.
                    fallback_reason = type(exc).__name__
                    routing = _fallback_routing(settings, fallback_reason)
                    engine._log(
                        {
                            "event": "routing_fallback",
                            "run_id": state.get("run_id"),
                            "level": settings.level,
                            "fallback": settings.fallback,
                            "fallback_reason": fallback_reason,
                            "selected_roles": routing["selected_roles"],
                        }
                    )

            routing["floor"] = floor
            routing.setdefault("floor_overrides", [])
            engine._log(
                {
                    "event": "routing_decided",
                    "run_id": state.get("run_id"),
                    "level": settings.level,
                    "source": routing["source"],
                    "selected_roles": routing["selected_roles"],
                    "skipped": routing["skipped"],
                    "reason": routing["reason"],
                    "fallback_reason": routing["fallback_reason"],
                    "floor": routing["floor"],
                    "floor_overrides": routing["floor_overrides"],
                }
            )
            for item in routing["skipped"]:
                engine._log(
                    {
                        "event": "agent_skipped",
                        "run_id": state.get("run_id"),
                        "level": settings.level,
                        "agent_id": item["role"],
                        "reason": item["reason"],
                    }
                )
            return {**agent_updates, "routing": routing}

        async def analyst(state: CollaborationState) -> Mapping[str, Any]:
            if state.get("status") == "failed" or state.get("error"):
                return {}
            engine = _require_engine(config)
            requirement = state.get("requirement", "")
            return await engine.invoke_agent(
                "Analyst",
                state,
                incoming_message={"from": "Router", "requirement": requirement},
                output_key="analysis",
            )

        async def planner(state: CollaborationState) -> Mapping[str, Any]:
            if state.get("status") == "failed" or state.get("error"):
                return {}
            engine = _require_engine(config)
            analysis = state.get("analysis")
            sender = "Analyst" if analysis is not None else "Router"
            content = analysis if analysis is not None else state.get("requirement", "")
            artifacts = {"spec": analysis} if analysis is not None else {}
            update = dict(await engine.invoke_agent(
                "Planner",
                state,
                incoming_message={"from": sender, "content": content},
                artifacts=artifacts,
                output_key="plan",
            ))
            if not planner_covers_criteria(update.get("plan"), state_ac_catalog(state)):
                return {**update, "status": "failed",
                        "error": {"agent_id": "planner", "kind": "incomplete_plan"}}
            return update

        async def coder(state: CollaborationState) -> Mapping[str, Any]:
            if _failed(state):
                return {}
            engine = _require_engine(config)
            round_number = state.get("rounds", 0) + 1
            if round_number > settings.max_rounds:
                raise RuntimeError("L2 Coder round cap exceeded")
            analysis = state.get("analysis")
            plan = state.get("plan")
            feedback = state.get("feedback")
            artifacts: dict[str, Any] = {}
            if analysis is not None:
                artifacts["spec"] = analysis
            if plan is not None:
                artifacts["plan"] = plan
            if feedback:
                artifacts.update(retry_artifacts(state))
                for key in L2_REVIEW_KEYS.values():
                    if state.get(key) is not None:
                        artifacts[f"{key}_report"] = state.get(key)
                incoming = {"from": feedback["from"], "content": feedback.get("content")}
            elif plan is not None:
                incoming = {"from": "Planner", "content": plan}
            elif analysis is not None:
                incoming = {"from": "Analyst", "content": analysis}
            else:
                incoming = {"from": "Router", "content": state.get("requirement", "")}
            update = dict(await engine.invoke_agent(
                "Coder",
                {**state, "rounds": round_number},
                incoming_message=incoming,
                artifacts=artifacts,
                output_key="patch",
            ))
            patch = update.get("patch") if isinstance(update.get("patch"), str) else ""
            return {**update, "rounds": round_number, "feedback": None,
                    "test_results": None, "review": None, "security_review": None,
                    "iterations": [{"round": round_number, "stage": "coder",
                                    "trigger": incoming["from"],
                                    **_patch_ref(patch)}]}

        async def tester(state: CollaborationState) -> Mapping[str, Any]:
            if _failed(state):
                return {}
            engine = _require_engine(config)
            analysis = state.get("analysis")
            plan = state.get("plan")
            patch = state.get("patch") if isinstance(state.get("patch"), str) else ""
            artifacts: dict[str, Any] = {"patch": patch}
            if analysis is not None:
                artifacts["spec"] = analysis
            if plan is not None:
                artifacts["plan"] = plan
            update = dict(await engine.invoke_agent(
                "Tester",
                state,
                incoming_message={"from": "Coder", "patch": patch},
                artifacts=artifacts,
                output_key="test_results",
            ))
            report = update.get("test_results")
            patch_hash = state.get("patch_hash")
            if is_stale_report(report, patch_hash):
                return {**update, "status": "failed",
                        "error": {"agent_id": "tester", "kind": "stale_test_report"}}
            if isinstance(report, Mapping) and report.get("status") == "error":
                can_retry_product_error = (
                    is_product_test_error(report)
                    and state.get("rounds", 0) < settings.max_rounds
                )
                if not can_retry_product_error:
                    return {**update, "status": "failed",
                            "error": {"agent_id": "tester", "kind": "test_execution_error"}}
            next_state = {**state, **update}
            evidence = late_gate(next_state, settings)
            if evidence is not None:
                routing = dict(state.get("routing") or {})
                revision = {"stage": "after_tester", "round": state.get("rounds", 0),
                            "pruned": ["Reviewer"], "evidence": evidence}
                routing["revisions"] = [*(routing.get("revisions") or []), revision]
                update["routing"] = next_state["routing"] = routing
                engine._log({"event": "routing_revised", "run_id": state.get("run_id"),
                             "level": settings.level, **revision})
            update["iterations"] = [{"round": state.get("rounds", 0), "stage": "tester",
                                     "tests_passed": _state_tests_ok(next_state),
                                     "test_report": compact_test_report(report)}]
            if route_after_l2_tester(next_state, settings) == "coder":
                reason = "test_execution_error" if is_product_test_error(report) else "tests_failed"
                update["feedback"] = {"from": "Tester", "reason": reason,
                                      "content": compact_test_report(report)}
                engine._log({"event": "feedback_loop", "run_id": state.get("run_id"),
                             "level": settings.level, "round": state.get("rounds", 0),
                             "source": "Tester", "target": "Coder", "reason": reason})
            return update

        def review_node(role: str):
            output_key = L2_REVIEW_KEYS[role]

            async def node(state: CollaborationState) -> Mapping[str, Any]:
                if _failed(state):
                    return {}
                engine = _require_engine(config)
                analysis = state.get("analysis")
                plan = state.get("plan")
                patch = state.get("patch") if isinstance(state.get("patch"), str) else ""
                test_results = state.get("test_results")
                artifacts: dict[str, Any] = {"patch": patch, "test_report": test_results}
                if analysis is not None:
                    artifacts["spec"] = analysis
                if plan is not None:
                    artifacts["plan"] = plan
                if state.get("coder_report"):
                    artifacts["coder_report"] = state.get("coder_report")
                update = dict(await engine.invoke_agent(
                    role,
                    state,
                    incoming_message={"from": "Tester", "content": test_results},
                    artifacts=artifacts,
                    output_key=output_key,
                ))
                review = update.get(output_key)
                if is_stale_report(review, state.get("patch_hash")):
                    return {**update, "status": "failed",
                            "error": {"agent_id": _node(role), "kind": f"stale_{output_key}_report"}}
                next_state = {**state, **update}
                update["iterations"] = [{"round": state.get("rounds", 0), "stage": _node(role),
                                         "review_verdict": _review_verdict(role, next_state)[0],
                                         "review": review}]
                if _next_review_node(role, next_state) == "coder":
                    source = _rejecting_reviewer(next_state) or role
                    update["feedback"] = {"from": source, "reason": f"{L2_REVIEW_KEYS[source]}_changes_requested",
                                          "content": next_state.get(L2_REVIEW_KEYS[source])}
                    engine._log({"event": "feedback_loop", "run_id": state.get("run_id"),
                                 "level": settings.level, "round": state.get("rounds", 0),
                                 "source": source, "target": "Coder",
                                 "reason": f"{L2_REVIEW_KEYS[source]}_changes_requested"})
                return update

            return node

        def _next_review_node(role: str, state: CollaborationState) -> str:
            if _failed(state):
                return "finish"
            stage = _review_stage(state)
            later = stage[stage.index(role) + 1:] if role in stage else []
            # Only the last selected reviewer decides the loop, after every report of the round exists.
            return _node(later[0]) if later else route_after_l2_review(state, settings)

        def finish(state: CollaborationState) -> Mapping[str, Any]:
            routing = state.get("routing") or _fallback_routing(settings, "missing_routing")
            selected = routing.get("selected_roles") or list(settings.roles)
            end = l2_outcome(state, settings)
            result = {
                "run_id": state.get("run_id"),
                "level": settings.level,
                "topology": L2_ROUTED_LINEAR.topology_id,
                "topology_version": L2_ROUTED_LINEAR.version,
                "roles": list(selected),
                "routing": routing,
                "requirement_profile": _profile(state),
                "max_rounds": settings.max_rounds,
                "rounds_completed": state.get("rounds", 0),
                "analysis": state.get("analysis"),
                "plan": state.get("plan"),
                "patch": state.get("patch"),
                "coder_report": state.get("coder_report"),
                "test_results": state.get("test_results"),
                "review": state.get("review"),
                "iterations": list(state.get("iterations") or []),
                **end,
            }
            return {"status": "failed" if end["status"] == "aborted" else end["status"],
                    "result": result}

        nodes = {
            "router": router,
            "analyst": analyst,
            "planner": planner,
            "coder": coder,
            "tester": tester,
            "security_reviewer": review_node("Security Reviewer"),
            "reviewer": review_node("Reviewer"),
            "finish": finish,
        }
        conditional_edges = {
            "router": (
                lambda s: _next_node_after(None, s),
                {"analyst": "analyst", "planner": "planner", "coder": "coder", "finish": "finish"},
            ),
            "analyst": (
                lambda s: _next_node_after("Analyst", s),
                {"planner": "planner", "coder": "coder", "finish": "finish"},
            ),
            "planner": (
                lambda s: _next_node_after("Planner", s),
                {"coder": "coder", "finish": "finish"},
            ),
            "coder": (
                lambda s: "finish" if _failed(s) else "tester",
                {"tester": "tester", "finish": "finish"},
            ),
            "tester": (
                lambda s: route_after_l2_tester(s, settings),
                {"coder": "coder", "security_reviewer": "security_reviewer",
                 "reviewer": "reviewer", "finish": "finish"},
            ),
            "security_reviewer": (
                lambda s: _next_review_node("Security Reviewer", s),
                {"coder": "coder", "reviewer": "reviewer", "finish": "finish"},
            ),
            "reviewer": (
                lambda s: _next_review_node("Reviewer", s),
                {"coder": "coder", "finish": "finish"},
            ),
        }
        return LevelGraph(
            nodes=nodes,
            edges=(),
            entry_node="router",
            exit_node="finish",
            conditional_edges=conditional_edges,
        )
