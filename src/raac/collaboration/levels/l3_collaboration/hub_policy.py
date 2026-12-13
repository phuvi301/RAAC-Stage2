"""Routing rules of the star Hub. Pure functions over ChainState; no model call lives here.

``hub_options`` is the safety net for the LLM Hub: it computes which roles may run next from
what the state already contains, and which one the rules would pick. A model may only choose
among the options, so it cannot skip a prerequisite or dispatch a role whose input is missing.
"""

from typing import Any

from raac.collaboration.role_verdicts import is_product_test_error, is_test_side_failure

SPOKES = ("analyst", "planner", "coder", "tester", "reviewer")


ORDER = ("analyst", "planner", "coder", "tester", "reviewer", "finish")


def hub_options(state: dict[str, Any], tests_passed: bool) -> tuple[list[str], str]:
    """(allowed next nodes, rule-based default); ``finish`` ends the run.

    A revised spec forces Planner. An unchanged patch blocks further Coder calls until
    replanning. Otherwise the Hub may choose among roles with valid inputs:
    - analyst needs only the requirement, so it can be consulted again at any point;
    - planner needs a spec, coder a plan, tester a patch, reviewer a test report for the current patch;
    - coder is withdrawn once its rounds are used up; nothing can change the code after that, so only a
      final review (if none yet) or ``finish`` remains;
    - ``finish`` needs a review of the current patch (or no coder rounds left); an accepted run (PASS) can
      only finish.
    Totals stay bounded by max_rounds, max_review_rounds and max_dispatches.
    """
    limits = state["limits"]
    coder_left = state.get("round_number", 0) < limits["max_rounds"]
    review_left = state.get("review_rounds", 0) < limits.get("max_review_rounds", 0)
    spec, plan, patch = state.get("spec"), state.get("plan"), state.get("patch")
    report, review = state.get("test_report"), state.get("review_report")
    if spec is None:
        return ["analyst"], "analyst"
    if state.get("spec_changed"):
        return ["planner"], "planner"
    available = {"analyst", "planner"}
    if plan is not None and coder_left:
        available.add("coder")
    product_error = is_product_test_error(report)
    if patch is not None and not product_error:
        available.add("tester")
    if report is not None and not product_error:
        available.add("reviewer")
    if state.get("coder_stalled"):
        if review is not None:
            return ["finish"], "finish"
        if report is None:
            return ["tester"], "tester"
        if product_error:
            return (["planner"], "planner") if coder_left else (["finish"], "finish")
        if not coder_left or is_test_side_failure(report):
            return ["reviewer"], "reviewer"
        return ["planner", "reviewer"], "reviewer"
    if plan is None:
        default = "planner"
    elif patch is None:
        default = "coder"
    elif report is None:
        # After a re-plan the patch is rebuilt by default; re-testing it is a choice the Hub may make.
        default = "coder" if state.get("plan_changed") and "coder" in available else "tester"
    elif not tests_passed:
        if review is not None and (review.get("stop") is True or review.get("decision") == "reject_final"):
            return ["finish"], "finish"
        if product_error:
            if not coder_left:
                return ["finish"], "finish"
            default = "coder"
        elif not coder_left or is_test_side_failure(report):
            return (["reviewer"], "reviewer") if review is None else (["finish"], "finish")
        else:
            default = "coder"
            if review is not None:
                available.add("finish")
    elif review is None:
        default = "reviewer"
    elif state.get("verdict") == "PASS" or review.get("stop") is True or review.get("decision") == "reject_final":
        return ["finish"], "finish"
    elif coder_left and review_left:
        uncovered = set(state["ac_catalog"]) - set(review.get("covered_ac_ids", []))
        default = "planner" if uncovered else "coder"
        available.add("finish")
    else:
        return ["finish"], "finish"
    return [name for name in ORDER if name in available], default


def _consecutive_failures(state: dict[str, Any], tests_passed: bool) -> bool:
    previous = state.get("previous_test_report") or {}
    return bool(state.get("test_report") and not tests_passed and previous.get("status") in {"failed", "error"})


def needs_hub_model(state: dict[str, Any], tests_passed: bool) -> bool:
    """Called only when policy offers more than one legal action."""
    mode = state.get("hub_mode")
    if mode != "hybrid":
        return mode == "llm"
    report = state.get("test_report")
    return bool(
        state.get("coder_stalled")
        or state.get("review_report")
        or (report and not tests_passed and (
            report.get("failure_scope") != "product" or _consecutive_failures(state, tests_passed)
        ))
    )


def _brief(items: list | None) -> list[str]:
    return [str(item)[:200] for item in (items or [])[:5]]


def hub_summary(state: dict[str, Any], tests_passed: bool) -> dict[str, Any]:
    """Compact account of the run for the Hub; the Hub never receives raw artifacts."""
    limits = state["limits"]
    report, review = state.get("test_report"), state.get("review_report")
    history = [event for event in state.get("events", []) if event.get("event") == "hub_decision"]
    plan = state.get("plan") or {}
    coder = state.get("coder_report") or {}
    return {
        "recent_decisions": [
            {"role": event["next"], "source": event["source"], "reason": event["reason"][:160]}
            for event in history[-4:]
        ],
        "progress": {
            "plan_ready": state.get("plan") is not None and not state.get("spec_changed"),
            "patch_ready": state.get("patch") is not None,
            "criteria": _brief((state.get("spec") or {}).get("acceptance_criteria")),
            "plan_steps": _brief([step.get("description", "") for step in plan.get("steps", [])[:5]]),
            "coder_attempts": state.get("round_number", 0),
            "coder_stalled": bool(state.get("coder_stalled")),
            "coder_summary": (state.get("coder_summary") or "")[:300],
            "blockers": _brief(coder.get("blockers")),
            "consecutive_failures": _consecutive_failures(state, tests_passed),
        },
        "rounds": {"completed": state["rounds_completed"], "max": limits["max_rounds"]},
        "review_rounds": {"used": state.get("review_rounds", 0), "max": limits.get("max_review_rounds", 0)},
        "dispatches": {"used": state.get("hub_dispatches", 0), "max": limits.get("max_dispatches", 0)},
        "plan_changed_since_patch": bool(state.get("plan_changed")),
        "spec_changed_since_plan": bool(state.get("spec_changed")),
        "tests": None if report is None else {
            "passed": tests_passed, "status": report.get("status"), "tests_run": report.get("tests_run"),
            "failed": report.get("failed"), "notes": _brief(report.get("notes") or report.get("blocking_issues")),
            "failure_scope": report.get("failure_scope"),
            "previous_notes": _brief((state.get("previous_test_report") or {}).get("notes"))[:2],
        },
        "review": None if review is None else {
            "verdict": review.get("verdict"), "blocking_issues": _brief(review.get("blocking_issues")),
            "uncovered_ac_ids": sorted(set(state["ac_catalog"]) - set(review.get("covered_ac_ids", []))),
        },
    }
