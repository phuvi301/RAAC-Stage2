"""Executable Chain nodes using an injected shared-Engine agent runner.

The runner must resolve roles via Registry, call the shared LLM client, and
execute tools/tests through the configured backend. These nodes do none of those
operations directly, and never treat a model's unstructured text as a report.
"""

import asyncio
import time
from collections.abc import Callable
from copy import deepcopy
from typing import Any, Protocol

from raac.collaboration.handoff import prepare_role_request, previous_test_summary
from raac.collaboration.role_verdicts import (
    build_review_report,
    build_test_report,
    compute_patch_hash,
    derive_ac_catalog,
    is_product_test_error,
    is_stale_report,
    is_test_side_failure,
    planner_covers_criteria,
    review_approved,
    tests_passed,
)
from raac.collaboration.topologies import get_topology
from raac.common.errors import (
    AgentExecutionError,
    RunGuardError,
    WorkspaceSnapshotError,
)

from .chain_state import (
    ChainState,
    CodeOutput,
    RoleHandoff,
    parse_role_output,
    role_output_model,
)
from .hub_policy import hub_options, hub_summary, needs_hub_model


class AgentRunner(Protocol):
    async def __call__(self, role: str, request: dict[str, Any]) -> dict[str, Any] | str | RoleHandoff:
        """Return structured output; enforce tool timeouts inside the adapter."""
        ...


def _tests_pass(state: ChainState) -> bool:
    return tests_passed(
        state["test_report"],
        ac_catalog=state["ac_catalog"],
        patch_hash=state["patch_hash"],
    )


def _tester_review_reports(review: Any) -> list[dict[str, Any]]:
    """Định dạng `review_reports` cho Tester giống `retest_artifacts` của L1/L2/L4 (chỉ giữ review đang từ chối)."""
    if not isinstance(review, dict) or review.get("verdict") == "PASS":
        return []
    entry = {"reviewer": "reviewer", **{key: review[key] for key in ("decision", "summary", "comments") if key in review}}
    return [entry] if len(entry) > 1 else []


_PLANNER_REPLAN_PHRASES = (
    "replan", "re-plan", "architecture", "module boundary", "module boundaries",
    "wrong file layout", "file layout", "scope decision", "plan step", "missing module",
    "target_paths", "contract mismatch", "wrong directory", "wrong package",
)


def choose_review_feedback_target(
    review_report: dict[str, Any],
    allowed_targets: tuple[str, ...],
) -> tuple[str, str]:
    """Chọn đích phản hồi Reviewer trong `chain_review_loop`:
    - `planner`: chỉ khi lệch kiến trúc, phạm vi/hợp đồng cấp kế hoạch hoặc cần lập lại plan;
    - `coder`: mặc định cho lỗi code, bảo mật, test, xử lý biên cục bộ."""
    if not allowed_targets:
        raise ValueError("allowed_targets must not be empty")
    if len(allowed_targets) == 1:
        return allowed_targets[0], "single_target"
    explicit = review_report.get("route_to")
    if isinstance(explicit, str) and explicit in allowed_targets:
        return explicit, "explicit_route"
    if "planner" in allowed_targets:
        comments = [c for c in (review_report.get("comments") or []) if isinstance(c, dict)]
        critical = [c for c in comments if c.get("severity") in {"blocker", "major"}] or comments
        for item in critical:
            cat = str(item.get("category") or "")
            if cat == "architecture_consistency":
                return "planner", "architecture_consistency"
            if cat == "requirement_coverage" and not item.get("file"):
                return "planner", "project_wide_requirement_gap"
        texts = [
            *(str(item.get("message") or "") for item in critical),
            *(str(x) for x in (review_report.get("blocking_failures") or [])),
            *(str(x) for x in (review_report.get("blocking_issues") or [])),
        ]
        blob = " ".join(texts).lower()
        for phrase in _PLANNER_REPLAN_PHRASES:
            if phrase in blob:
                return "planner", f"replan_signal:{phrase}"
    if "coder" in allowed_targets:
        return "coder", "local_code_fix"
    return allowed_targets[0], "fallback"


class ChainNodes:
    """Bound node functions; no mutable state is shared between invocations.

    ``budget_guard`` returns True while the run-wide budget permits a call.
    Its implementation belongs to the shared Engine/cost controller; it must
    account for all work scopes rather than reset for each subtask.
    """

    def __init__(
        self, runner: AgentRunner,
        *, budget_guard: Callable[[ChainState], bool] | None = None,
        hub_shows_default: bool = False,
    ):
        self.runner = runner
        self.budget_guard = budget_guard
        # The LLM Hub decides without seeing the rule's pick, so it cannot simply copy it; the rule
        # default stays internal as the fallback. Tests with scripted Hubs may opt back in.
        self.hub_shows_default = hub_shows_default

    def _event(self, state, node, event, **details):
        work = state["work"]
        topology = get_topology(state.get("topology_id", "chain"))
        return {
            "run_id": work["run_id"], "task_id": work["task_id"],
            "work_id": work["work_id"], "scope": work["scope"],
            "level": "L3", "topology": topology.topology_id, "topology_version": topology.version,
            "node": node, "round": state["round_number"],
            "event": event, **details,
        }

    @staticmethod
    def _next(state, normal):
        """Star roles always report back to the Hub; other topologies follow their own edges."""
        return "hub" if get_topology(state.get("topology_id", "chain")).layout == "star" else normal

    def _abort(self, state, node, reason, *, error_kind=None, events=()):
        return {
            "next_node": "result", "stop_reason": reason, "verdict": None,
            "error": {"node": node, "kind": error_kind or reason},
            "events": [*events, self._event(state, node, "chain_aborted", reason=reason)],
        }

    # Kiểm tra deadline và ngân sách trước khi gọi agent. Nếu vượt quá, trả về trạng thái bị gián đoạn.
    def _guard(self, state, node):
        if time.time() >= state["deadline_at"]:
            return self._abort(state, node, "timeout")
        if self.budget_guard is not None:
            try:
                allowed = self.budget_guard(deepcopy(state))
            except Exception as exc:  # noqa: BLE001 -- isolate injected runner/guard errors without payloads
                return self._abort(state, node, "guard_error", error_kind=type(exc).__name__)
            if allowed is not True:
                return self._abort(state, node, "budget_exceeded")
        return None

    # chuẩn bị dữ liệu bàn giao, schema output và gọi runner.
    async def _call(self, state, node, role, incoming, artifacts):
        interrupted = self._guard(state, node)
        if interrupted:
            return None, interrupted, []
        round_number = state["round_number"] + (node == "coder")
        review_cycle_rounds = state.get("review_cycle_rounds", state["round_number"]) + (node == "coder")
        request_artifacts = {"ac_catalog": state["ac_catalog"], **artifacts}
        task_artifact = state["work"].get("task_artifact")
        if isinstance(task_artifact, dict):
            request_artifacts["task"] = task_artifact
        request = prepare_role_request({
            **state["work"], "topology": get_topology(state.get("topology_id", "chain")).topology_id,
            "topology_version": get_topology(state.get("topology_id", "chain")).version,
            "round": round_number, "round_in_cycle": review_cycle_rounds,
            "max_rounds": state["limits"]["max_rounds"],
            "incoming_message": incoming, "artifacts": request_artifacts,
            "repository_changes": state.get("repository_changes", []),
            "output_format": "json",
            "output_schema": role_output_model(role).model_json_schema(),
        }, role=role)
        events = [self._event(state, node, "agent_started", role=role, round=round_number)]
        try:
            default = state["limits"]["agent_timeout_seconds"]
            resolver = getattr(self.runner, "role_timeout", None)
            timeout = resolver(role, default) if resolver else default
            remaining = max(0, state["deadline_at"] - time.time())
            timeout = remaining if timeout is None else min(timeout, remaining)
            raw = await asyncio.wait_for(self.runner(role, request), timeout=timeout)
            runtime = deepcopy(raw.runtime) if isinstance(raw, RoleHandoff) else {}
            payload = raw.output if isinstance(raw, RoleHandoff) else raw
            output = RoleHandoff(parse_role_output(role, payload).model_dump(), runtime)
        except RunGuardError as exc:
            return None, self._abort(state, node, exc.reason, events=events), []
        except AgentExecutionError as exc:
            return None, self._abort(state, node, exc.code, events=events), []
        except TimeoutError:
            return None, self._abort(state, node, "timeout", events=events), []
        except WorkspaceSnapshotError as exc:
            return None, self._abort(state, node, exc.code, events=events), []
        except (ValueError, TypeError):
            return None, self._abort(state, node, "invalid_output", events=events), []
        except Exception as exc:  # noqa: BLE001 -- isolate injected runner/guard errors without payloads
            # Do not copy exception messages/raw model output into logs: an
            # adapter might include credentials or sensitive task content.
            return None, self._abort(
                state, node, "agent_error", error_kind=type(exc).__name__, events=events,
            ), []
        interrupted = self._guard(state, node)
        if interrupted:
            interrupted["events"] = events + interrupted["events"]
            return None, interrupted, []
        events.append(self._event(state, node, "agent_completed", role=role, round=round_number))
        return output, None, events

    async def analyst(self, state: ChainState) -> dict:
        rework = state.get("spec") is not None
        output, failure, events = await self._call(
            state, "analyst", "Analyst",
            {"from": "Hub", "requirement": state["work"]["requirement"]},
            ({"previous_spec": state["spec"], "test_report": state["test_report"],
              "review_report": state.get("review_feedback"),
              **({"hub_note": state["hub_note"]} if state.get("hub_note") else {})} if rework else {}),
        )
        if failure:
            return failure
        output = output.output
        task_art = state["work"].get("task_artifact")
        inherited = state["work"]["acceptance_criteria"]
        if not task_art:
            if inherited:
                descriptions = [item["description"] for item in inherited]
                if all(item["id"].startswith("AC-SETUP-") for item in inherited):
                    descriptions = list(dict.fromkeys([*output["acceptance_criteria"], *descriptions]))
                output = {**output, "acceptance_criteria": descriptions}
            inherited_constraints = state["work"]["constraints"]
            if inherited_constraints:
                # The spec contract renamed constraints to non_functional_requirements; accept either.
                kept = output.get("constraints", output.get("non_functional_requirements", []))
                if not set(inherited_constraints).issubset(kept):
                    return self._abort(state, "analyst", "changed_constraints", events=events)
        if not task_art and inherited and all(item["id"].startswith("AC-SETUP-") for item in inherited):
            # Setup checks alone do not describe the feature: keep the Analyst's functional criteria in the catalog
            # (AC1, AC2, ...) next to the inherited AC-SETUP-* items, so the Planner must cover both.
            setup = {item["description"] for item in inherited}
            functional = [text for text in dict.fromkeys(output["acceptance_criteria"]) if text not in setup]
            catalog = {f"AC{index}": text for index, text in enumerate(functional, 1)}
            catalog.update({item["id"]: item["description"] for item in inherited})
        else:
            catalog = derive_ac_catalog(output, inherited, task_art)
        update = {"spec": output, "ac_catalog": catalog, "next_node": self._next(state, "planner"), "events": events}
        if rework:
            # A new spec makes the plan, patch verdicts and tests stale; the Hub must re-plan before anything else.
            update.update(spec_changed=True, test_report=None, review_report=None, tests_passed=False,
                          verdict=None, stop_reason=None)
        return update

    async def planner(self, state: ChainState) -> dict:
        review_feedback = state.get("review_feedback")
        rework = (
            state.get("patch") is not None
            or state.get("test_report") is not None
            or review_feedback is not None
        )
        output, failure, events = await self._call(
            state, "planner", "Planner",
            {"from": "Reviewer" if review_feedback else "Hub" if rework else "Analyst", "content": state["spec"]},
            {"spec": state["spec"],
             **({"test_report": state["test_report"], "review_report": review_feedback} if rework else {}),
             **({"hub_note": state["hub_note"]} if state.get("hub_note") else {})},
        )
        if failure:
            return failure
        output = output.output
        if not planner_covers_criteria(output, state["ac_catalog"]):
            return self._abort(state, "planner", "incomplete_plan", events=events)
        update = {"plan": output, "next_node": self._next(state, "coder"), "events": events, "spec_changed": False}
        if rework:
            # A new plan makes the earlier tests/review stale; keep review_feedback until the next review settles it.
            update.update(plan_changed=True, test_report=None, review_report=None, tests_passed=False,
                          coder_stalled=False, verdict=None, stop_reason=None)
        return update

    async def coder(self, state: ChainState) -> dict:
        review_cycle_rounds = state.get("review_cycle_rounds", state["round_number"])
        if review_cycle_rounds >= state["limits"]["max_rounds"]:
            return self._abort(state, "coder", "max_rounds_reached")
        feedback = state["test_report"]
        review = state.get("review_feedback")
        incoming_from = (
            "Planner" if state.get("plan_changed")
            else "Reviewer" if review
            else "Tester" if feedback
            else "Planner"
        )
        incoming_content = state["plan"] if state.get("plan_changed") else (review or feedback or state["plan"])
        output, failure, events = await self._call(
            state, "coder", "Coder",
            {"from": incoming_from, "content": incoming_content},
            {"spec": state["spec"], "plan": state["plan"],
             "previous_patch": state["patch"], "test_report": feedback, "review_report": review,
             "previous_coder_report": state.get("coder_report"),
             **({"hub_note": state["hub_note"]} if state.get("hub_note") else {})},
        )
        if failure:
            return failure
        coder_report = output.output
        try:
            code_output = CodeOutput(
                patch=str(output.runtime.get("patch") or ""),
                summary=coder_report["summary"],
                execution_evidence=output.runtime.get("execution_evidence", []),
                repository_changes=output.runtime.get("repository_changes", []),
            ).model_dump()
        except (ValueError, TypeError, KeyError):
            return self._abort(state, "coder", "invalid_output", events=events)
        patch_hash = compute_patch_hash(code_output["patch"], state["work"]["baseline_ref"])
        unchanged = (
            (feedback is not None or state.get("topology_id") == "star")
            and state["patch"] is not None and code_output["patch"] == state["patch"]
        )
        if unchanged:
            # Preserve valid reports. Star can also stall before the first test of a patch.
            return {
                "coder_evidence": code_output["execution_evidence"], "coder_summary": code_output["summary"],
                "coder_report": coder_report, "round_number": state["round_number"] + 1,
                "review_cycle_rounds": review_cycle_rounds + 1,
                "coder_stalled": True, "hub_note": "", "next_node": self._next(state, "tester"),
                "events": [*events, self._event(state, "coder", "coder_no_progress", round=state["round_number"] + 1)],
            }
        return {
            "patch": code_output["patch"], "patch_hash": patch_hash,
            "coder_evidence": code_output["execution_evidence"],
            "repository_changes": code_output["repository_changes"],
            "coder_summary": code_output["summary"],
            "coder_report": coder_report,
            "round_number": state["round_number"] + 1,
            "review_cycle_rounds": review_cycle_rounds + 1,
            "previous_test_report": feedback or state.get("previous_test_report"), "coder_stalled": unchanged,
            "test_report": None, "review_report": None,
            "review_feedback": review or state.get("review_report"),
            "tests_passed": False,
            "plan_changed": False, "hub_note": "",
            "verdict": None, "stop_reason": None,
            "next_node": self._next(state, "tester"), "events": events,
        }

    async def tester(self, state: ChainState) -> dict:
        previous = previous_test_summary(state.get("test_report") or state.get("previous_test_report"))
        review_reports = _tester_review_reports(state.get("review_report") or state.get("review_feedback"))
        output, failure, events = await self._call(
            state, "tester", "Tester",
            {"from": "Hub" if state.get("review_report") is not None else "Coder",
             "patch_hash": state["patch_hash"], "patch": state["patch"]},
            {**{key: state[key] for key in ("spec", "plan", "patch", "patch_hash", "coder_evidence", "coder_summary")},
             **({"coder_report": state["coder_report"]} if state.get("coder_report") else {}),
             # Pass standing review rejections on every re-test (even after Coder edits or Planner rework),
             # matching L1/L2/L4 `retest_artifacts`.
             **({"review_reports": review_reports} if review_reports else {}),
             **({"previous_test_round": previous} if previous else {}),
             **({"hub_note": state["hub_note"]} if state.get("hub_note") else {})},
        )
        if failure:
            return failure
        try:
            output = build_test_report(output.output, output.runtime, state["patch_hash"]).model_dump()
        except ValueError:
            return self._abort(state, "tester", "invalid_output", events=events)
        if is_stale_report(output, state["patch_hash"]):
            return self._abort(state, "tester", "stale_test_report", events=events)
        if output["status"] == "error":
            can_retry_product_error = (
                is_product_test_error(output)
                and state["round_number"] < state["limits"]["max_rounds"]
                and not state.get("coder_stalled")
            )
            if not can_retry_product_error:
                return {
                    **self._abort(state, "tester", "test_execution_error", events=events),
                    "test_report": output, "rounds_completed": state["round_number"],
                }
        update = {
            "test_report": output, "rounds_completed": state["round_number"],
            "next_node": self._next(state, "check"), "events": events, "hub_note": "",
        }
        if state.get("topology_id") == "star" and state.get("test_report") is not None:
            update["previous_test_report"] = state["test_report"]
        if state.get("review_report") is not None:
            # The earlier review judged the earlier test report. Keep it as feedback, but the new
            # results need a fresh verdict, so the run is not finished on (or stuck behind) the old one.
            update.update(review_report=None, review_feedback=state["review_report"], verdict=None, stop_reason=None)
        elif state.get("coder_stalled"):
            update.update(stop_reason=None)
        return update

    async def hub(self, state: ChainState) -> dict:
        """Enter through Analyst; star routing may revisit the Hub after each role."""
        passed = _tests_pass(state)
        options, default = hub_options(state, passed)
        limits = state["limits"]
        used = state.get("hub_dispatches", 0)
        choice, source, reason, note, events = default, "rules", "rule-based default", "", []
        if default != "finish" and used >= limits["max_dispatches"]:
            choice, source, reason = "finish", "forced", "max_dispatches reached"
        elif len(options) > 1 and needs_hub_model(state, passed):
            output, failure, events = await self._call(
                state, "hub", "Hub",
                {"from": "Framework", "content": "Choose the next role"},
                {"allowed": options, "summary": hub_summary(state, passed),
                 **({"default": default} if self.hub_shows_default else {})},
            )
            if failure and failure["stop_reason"] not in {"invalid_output", "agent_error"}:
                return failure
            if failure:
                events, source, reason = failure["events"], "fallback", f"hub call failed: {failure['stop_reason']}"
            elif output.output["next"] not in options:
                source, reason = "fallback", f"hub chose {output.output['next']!r}, not in the allowed set"
            else:
                choice, source = output.output["next"], "llm"
                reason, note = output.output["reason"], output.output.get("note", "")
        decision = {"source": source, "next": choice, "default": default, "allowed": options, "reason": reason,
                    "dispatch": used + (choice != "finish"), "max_dispatches": limits["max_dispatches"]}
        decided = [*events, self._event(state, "hub", "hub_decision", **decision)]
        if choice == "finish":
            stop = state["stop_reason"]
            if state.get("coder_stalled") and not stop:
                stop = "coder_no_progress"
            if state.get("verdict") != "PASS" and source == "forced":
                stop = "max_dispatches_reached"
            return {"next_node": "result", "stop_reason": stop, "events": decided}
        update = {"next_node": choice, "hub_dispatches": used + 1, "hub_note": note, "events": decided}
        test_side = is_test_side_failure(state.get("test_report"))
        if (choice == "reviewer" and not passed and state["stop_reason"] is None
                and (state.get("round_number", 0) >= limits["max_rounds"] or state.get("coder_stalled") or test_side)):
            update["stop_reason"] = (
                "test_side_failure" if test_side
                else "coder_no_progress" if state.get("coder_stalled")
                else "max_rounds_reached"
            )
        if state.get("review_report") is not None and passed and state.get("verdict") != "PASS" and choice in {"coder", "planner", "analyst", "tester"}:
            update.update(review_feedback=state["review_report"], review_rounds=state.get("review_rounds", 0) + 1)
        return update

    def check(self, state: ChainState) -> dict:
        passed = _tests_pass(state)
        return {
            "tests_passed": passed, "next_node": "reviewer" if passed else "limit",
            "events": [self._event(state, "check", "tests_evaluated", passed=passed)],
        }

    def limit(self, state: ChainState) -> dict:
        review_cycle_rounds = state.get("review_cycle_rounds", state["round_number"])
        stalled = bool(state.get("coder_stalled"))
        test_side = is_test_side_failure(state.get("test_report"))
        repeat = review_cycle_rounds < state["limits"]["max_rounds"] and not stalled and not test_side
        reason = (
            "retry" if repeat
            else "test_side_failure" if test_side
            else "coder_no_progress" if stalled
            else "max_rounds_reached"
        )
        return {
            "next_node": "coder" if repeat else "reviewer",
            "stop_reason": None if repeat else reason,
            "events": [self._event(state, "limit", "round_limit_evaluated", repeat=repeat, reason=reason,
                                   review_cycle_rounds=review_cycle_rounds,
                                   max_rounds=state["limits"]["max_rounds"])],
        }

    async def reviewer(self, state: ChainState) -> dict:
        output, failure, events = await self._call(
            state, "reviewer", "Reviewer",
            {"from": "Tester", "content": state["test_report"]},
            {**{key: state[key] for key in ("spec", "plan", "patch", "patch_hash", "test_report", "coder_evidence", "coder_summary")},
             **({"coder_report": state["coder_report"]} if state.get("coder_report") else {}),
             **({"hub_note": state["hub_note"]} if state.get("hub_note") else {})},
        )
        if failure:
            return failure
        payload = output.output
        try:
            output = build_review_report(payload, output.runtime, state["patch_hash"]).model_dump()
        except (ValueError, TypeError):
            return self._abort(state, "reviewer", "invalid_output", events=events)
        if is_stale_report(output, state["patch_hash"]):
            return self._abort(state, "reviewer", "stale_review_report", events=events)
        passed = bool(
            _tests_pass(state)
            and review_approved(
                output, ac_catalog=state["ac_catalog"], patch_hash=state["patch_hash"]
            )[0] == "PASS"
        )
        verdict = "PASS" if passed else "REJECT"
        topology = get_topology(state.get("topology_id", "chain"))
        feedback_targets = tuple(target for source, target in topology.edges if source == "reviewer" and target != "result")
        rejection = output["verdict"] == "REJECT"
        final_reject = output.get("decision") == "reject_final" or bool(output.get("stop"))
        retryable_stop = state["stop_reason"] in {None, "test_side_failure"}
        can_loop = (
            not passed and rejection and not final_reject and retryable_stop
            and topology.topology_id == "chain_review_loop"
            and bool(feedback_targets)
            and state.get("review_rounds", 0) < state["limits"].get("max_review_rounds", 0)
        )
        if can_loop:
            target, routing_reason = choose_review_feedback_target(output, feedback_targets)
            return {
                "review_report": output, "review_feedback": output, "verdict": None,
                "review_rounds": state.get("review_rounds", 0) + 1,
                "review_cycle_rounds": 0, "coder_stalled": False,
                "stop_reason": None, "next_node": target, "events": [*events, self._event(
                    state, "reviewer", "review_feedback_sent", target=target, reason="reviewer_rejected",
                    routing_reason=routing_reason,
                    rounds_completed=state["rounds_completed"],
                    review_cycle_rounds=state.get("review_cycle_rounds", state["round_number"]),
                    max_rounds=state["limits"]["max_rounds"],
                    review_round=state.get("review_rounds", 0) + 1,
                    max_review_rounds=state["limits"]["max_review_rounds"],
                )],
            }
        if passed:
            reason = "tests_and_review_passed"
        else:
            reason = state["stop_reason"] or "reviewer_rejected"
        return {
            "review_report": output, "review_feedback": None, "verdict": verdict, "stop_reason": reason,
            "next_node": self._next(state, "result"), "events": [*events, self._event(
                state, "reviewer", "review_evaluated", verdict=verdict,
                reported_verdict=output["verdict"], reason=reason,
            )],
        }

    def result(self, state: ChainState) -> dict:
        result = {
            **{key: state["work"][key] for key in ("run_id", "task_id", "work_id", "scope")},
            "topology": get_topology(state.get("topology_id", "chain")).topology_id,
            "topology_version": get_topology(state.get("topology_id", "chain")).version,
            # Readings chosen for undecided behaviour, kept visible next to the verdict.
            "assumptions": deepcopy((state["spec"] or {}).get("assumptions", [])),
            "status": "aborted" if state["error"] else (
                "completed" if state["verdict"] == "PASS" else "rejected"
            ),
            **{key: deepcopy(state[key]) for key in (
                "spec", "ac_catalog", "plan", "patch", "patch_hash", "coder_evidence", "coder_summary", "coder_report", "repository_changes", "test_report", "review_report",
                "verdict", "stop_reason", "error", "round_number", "rounds_completed",
            )},
        }
        return {
            "result": result, "next_node": "END",
            "events": [self._event(state, "result", "chain_stopped", reason=state["stop_reason"])],
        }
