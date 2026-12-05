"""Executable Chain nodes using an injected shared-Engine agent runner.

The runner must resolve roles via Registry, call the shared LLM client, and
execute tools/tests through the configured backend. These nodes do none of those
operations directly, and never treat a model's unstructured text as a report.
"""

import asyncio
import hashlib
import time
from collections.abc import Callable
from copy import deepcopy
from typing import Any, Protocol

from raac.collaboration.topologies import get_topology
from raac.common.errors import (
    AgentExecutionError,
    RunGuardError,
    WorkspaceSnapshotError,
)

from .chain_handoff import prepare_role_request, previous_test_summary
from .chain_state import (
    ChainState,
    CodeOutput,
    ReviewReport,
    RoleHandoff,
    execution_report,
    parse_role_output,
    role_output_model,
)
from .hub_policy import hub_options, hub_summary


class AgentRunner(Protocol):
    async def __call__(self, role: str, request: dict[str, Any]) -> dict[str, Any] | str | RoleHandoff:
        """Return structured output; enforce tool timeouts inside the adapter."""
        ...


def _ac_ids(state: ChainState) -> set[str]:
    return set(state["ac_catalog"])


def _tests_pass(state: ChainState) -> bool:
    report = state["test_report"]
    return bool(
        report and state["patch_hash"]
        and report["patch_hash"] == state["patch_hash"]
        and report["status"] == "passed" and report["verdict"] == "pass"
        and report["tests_run"] > 0 and report["failed"] == 0
        # At least one test really ran (not only skips). Test names are not required: a runner such as
        # Django's runtests.py reports counts without names unless run verbosely.
        and report["tests_run"] > report.get("skipped", 0) and not report["blocking_issues"]
        and set(report["covered_ac_ids"]) == _ac_ids(state)
    )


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
        request = prepare_role_request({
            **state["work"], "topology": get_topology(state.get("topology_id", "chain")).topology_id,
            "topology_version": get_topology(state.get("topology_id", "chain")).version,
            "round": round_number, "round_in_cycle": review_cycle_rounds,
            "max_rounds": state["limits"]["max_rounds"],
            "incoming_message": incoming, "artifacts": {"ac_catalog": state["ac_catalog"], **artifacts},
            "repository_changes": state.get("repository_changes", []),
            "environment_report": state.get("environment_report"),
            "output_format": "json",
            "output_schema": role_output_model(role).model_json_schema(),
        }, role=role)
        events = [self._event(state, node, "agent_started", role=role, round=round_number)]
        started_at = time.time()
        deadline_extension = 0.0
        try:
            default = None if role == "Environment" else state["limits"]["agent_timeout_seconds"]
            resolver = getattr(self.runner, "role_timeout", None)
            timeout = resolver(role, default) if resolver else default
            if role != "Environment":
                remaining = max(0, state["deadline_at"] - time.time())
                timeout = remaining if timeout is None else min(timeout, remaining)
            raw = await asyncio.wait_for(self.runner(role, request), timeout=timeout)
            if role == "Environment":
                # Environment preparation has its own clock. Preserve the time
                # remaining for development even after a long dependency install.
                deadline_extension = time.time() - started_at
                state = {**state, "deadline_at": state["deadline_at"] + deadline_extension}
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
        if deadline_extension:
            output = RoleHandoff(output.output, {**output.runtime, "deadline_at": state["deadline_at"]})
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
        inherited = state["work"]["acceptance_criteria"]
        if inherited:
            descriptions = [item["description"] for item in inherited]
            # A task with only setup obligations still needs Analyst-derived functional acceptance criteria.
            if all(item["id"].startswith("AC-SETUP-") for item in inherited):
                descriptions = list(dict.fromkeys([*output["acceptance_criteria"], *descriptions]))
            output = {**output, "acceptance_criteria": descriptions}
        inherited_constraints = state["work"]["constraints"]
        if inherited_constraints:
            # The spec contract renamed constraints to non_functional_requirements; accept either.
            kept = output.get("constraints", output.get("non_functional_requirements", []))
            if not set(inherited_constraints).issubset(kept):
                return self._abort(state, "analyst", "changed_constraints", events=events)
        catalog = {item["id"]: item["description"] for item in inherited}
        index = 1
        for description in output["acceptance_criteria"]:
            if description not in catalog.values():
                while f"AC{index}" in catalog:
                    index += 1
                catalog[f"AC{index}"] = description
                index += 1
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
        step_criteria = {criterion for step in output["steps"] for criterion in step["ac_ids"]}
        if (set(output["covered_ac_ids"]) != _ac_ids(state)
                or step_criteria != _ac_ids(state)):
            return self._abort(state, "planner", "incomplete_plan", events=events)
        update = {"plan": output, "next_node": self._next(state, "coder"), "events": events, "spec_changed": False}
        if rework:
            # A new plan makes the earlier tests/review stale; the patch stays as the Coder's baseline.
            update.update(plan_changed=True, test_report=None, review_report=None, tests_passed=False,
                          review_feedback=None, coder_stalled=False, verdict=None, stop_reason=None)
        return update

    async def environment(self, state: ChainState) -> dict:
        # First node: verify the runtime before spending Analyst/Planner tokens.
        # No spec/plan exists yet, so it selects the suite from the raw requirement and repository.
        output, failure, events = await self._call(
            state, "environment", "Environment",
            {"from": "caller", "requirement": state["work"]["requirement"]}, {},
        )
        if failure:
            return failure
        report = {**output.output, "configuration": output.runtime.get("configuration"),
                  "verification": output.runtime.get("verification", []),
                  "smoke_report": output.runtime.get("smoke_report"),
                  "observation_ref": output.runtime.get("observation_ref")}
        if output.output["status"] != "ready" or output.runtime.get("verified") is not True:
            return {**self._abort(state, "environment", "environment_setup_failed", events=events),
                    "environment_report": report}
        # Every topology enters the team through the Hub; in chain it only passes the run on to the Analyst.
        return {"environment_report": report, "next_node": "hub",
                "deadline_at": output.runtime.get("deadline_at", state["deadline_at"]),
                "events": [*events, self._event(state, "environment", "environment_verified", target="hub")]}

    async def coder(self, state: ChainState) -> dict:
        review_cycle_rounds = state.get("review_cycle_rounds", state["round_number"])
        if review_cycle_rounds >= state["limits"]["max_rounds"]:
            return self._abort(state, "coder", "max_rounds_reached")
        feedback = state["test_report"]
        review = state.get("review_feedback")
        output, failure, events = await self._call(
            state, "coder", "Coder",
            {"from": "Reviewer" if review else "Tester" if feedback else "Planner",
             "content": review or feedback or state["plan"]},
            {"spec": state["spec"], "plan": state["plan"],
             "previous_patch": state["patch"], "test_report": feedback, "review_report": review,
             "previous_coder_report": state.get("coder_report"),
             **({"hub_note": state["hub_note"]} if state.get("hub_note") else {})},
        )
        if failure:
            return failure
        step_report = output.runtime.get("step_report")
        try:
            output = CodeOutput(patch=output.output,
                                summary=output.runtime.get("summary", "Coder supplied a cumulative patch"),
                                execution_evidence=output.runtime.get("execution_evidence", []),
                                repository_changes=output.runtime.get("repository_changes", [])).model_dump()
        except (ValueError, TypeError):
            return self._abort(state, "coder", "invalid_output", events=events)
        patch_hash = hashlib.sha256(
            (state["work"]["baseline_ref"] + "\0" + output["patch"]).encode("utf-8")
        ).hexdigest()
        unchanged = feedback is not None and state["patch"] is not None and output["patch"] == state["patch"]
        if unchanged:
            events.append(self._event(state, "coder", "coder_no_progress", round=state["round_number"] + 1))
        return {
            "patch": output["patch"], "patch_hash": patch_hash,
            "coder_evidence": output["execution_evidence"],
            "repository_changes": state.get("repository_changes", []) if unchanged else output["repository_changes"],
            "coder_summary": output["summary"],
            "coder_report": step_report,
            "round_number": state["round_number"] + 1,
            "review_cycle_rounds": review_cycle_rounds + 1,
            "previous_test_report": feedback or state.get("previous_test_report"), "coder_stalled": unchanged,
            "test_report": None, "review_report": None,
            "review_feedback": (review or state.get("review_report")) if unchanged else None,
            "tests_passed": False,
            "plan_changed": False, "hub_note": "",
            "verdict": None, "stop_reason": None,
            "next_node": self._next(state, "tester"), "events": events,
        }

    async def tester(self, state: ChainState) -> dict:
        unchanged = state.get("coder_stalled", False)
        previous = previous_test_summary(
            (state.get("test_report") if unchanged else None) or state.get("previous_test_report")
        )
        review = state.get("review_report") or (state.get("review_feedback") if unchanged else None)
        output, failure, events = await self._call(
            state, "tester", "Tester",
            {"from": "Hub" if state.get("review_report") is not None else "Coder",
             "patch_hash": state["patch_hash"], "patch": state["patch"]},
            {**{key: state[key] for key in ("spec", "plan", "patch", "patch_hash", "coder_evidence", "coder_summary")},
             # A re-test can address review feedback without changing the patch.
             **({"review_report": review} if review is not None else {}),
             **({"previous_test_round": previous} if previous else {}),
             **({"hub_note": state["hub_note"]} if state.get("hub_note") else {})},
        )
        if failure:
            return failure
        try:
            output = execution_report(output.output, output.runtime, state["patch_hash"]).model_dump()
        except ValueError:
            return self._abort(state, "tester", "invalid_output", events=events)
        if output["patch_hash"] != state["patch_hash"]:
            return self._abort(state, "tester", "stale_test_report", events=events)
        if output["status"] == "error":
            return {
                **self._abort(state, "tester", "test_execution_error", events=events),
                "test_report": output, "rounds_completed": state["round_number"],
            }
        update = {
            "test_report": output, "rounds_completed": state["round_number"],
            "next_node": self._next(state, "check"), "events": events, "hub_note": "",
        }
        if state.get("review_report") is not None:
            # The earlier review judged the earlier test report. Keep it as feedback, but the new
            # results need a fresh verdict, so the run is not finished on (or stuck behind) the old one.
            update.update(review_report=None, review_feedback=state["review_report"], verdict=None, stop_reason=None)
        elif unchanged:
            update.update(review_feedback=None, stop_reason=None)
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
        elif state.get("hub_mode") == "llm" and len(options) > 1:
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
            if state.get("verdict") != "PASS" and source == "forced":
                stop = "max_dispatches_reached"
            return {"next_node": "result", "stop_reason": stop, "events": decided}
        update = {"next_node": choice, "hub_dispatches": used + 1, "hub_note": note, "events": decided}
        if (choice == "reviewer" and not passed and state["stop_reason"] is None
                and state.get("round_number", 0) >= limits["max_rounds"]):
            update["stop_reason"] = "max_rounds_reached"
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
        repeat = review_cycle_rounds < state["limits"]["max_rounds"]
        reason = "retry" if repeat else "max_rounds_reached"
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
             **({"hub_note": state["hub_note"]} if state.get("hub_note") else {})},
        )
        if failure:
            return failure
        payload = output.output
        try:
            blocking_issues = [item["message"] for item in payload["comments"] if item["severity"] == "blocker"]
            blocking_failures = list(payload.get("blocking_failures") or [])
            approved_decision = (
                payload["decision"] == "approve"
                or (
                    payload["decision"] == "approve_with_known_failures"
                    and not blocking_issues
                    and not blocking_failures
                )
            )
            output = ReviewReport.model_validate({**payload,
                "patch_hash": output.runtime.get("patch_hash", state["patch_hash"]),
                "verdict": "PASS" if approved_decision else "REJECT",
                "blocking_issues": blocking_issues,
            }).model_dump()
        except (ValueError, TypeError):
            return self._abort(state, "reviewer", "invalid_output", events=events)
        if output["patch_hash"] != state["patch_hash"]:
            return self._abort(state, "reviewer", "stale_review_report", events=events)
        passed = output["verdict"] == "PASS"
        verdict = "PASS" if passed else "REJECT"
        topology = get_topology(state.get("topology_id", "chain"))
        feedback_targets = tuple(target for source, target in topology.edges if source == "reviewer" and target != "result")
        rejection = output["verdict"] == "REJECT"
        retryable_stop = state["stop_reason"] in {None, "max_rounds_reached", "coder_no_progress"}
        can_loop = (
            not passed and rejection and retryable_stop and not output.get("prerequisite_task")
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
            reason = "tests_and_review_passed" if _tests_pass(state) else "reviewer_approved"
        elif output.get("prerequisite_task"):
            reason = "prerequisite_task_requested"
        else:
            reason = "reviewer_rejected"
        return {
            "review_report": output, "verdict": verdict, "stop_reason": reason,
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
                "environment_report", "spec", "ac_catalog", "plan", "patch", "patch_hash", "coder_evidence", "coder_summary", "coder_report", "repository_changes", "test_report", "review_report",
                "verdict", "stop_reason", "error", "round_number", "rounds_completed",
            )},
        }
        return {
            "result": result, "next_node": "END",
            "events": [self._event(state, "result", "chain_stopped", reason=state["stop_reason"])],
        }
