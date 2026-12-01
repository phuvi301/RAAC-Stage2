"""Shared role evaluation contracts and verdict predicates across L1, L2, and L3."""
from __future__ import annotations

import hashlib
from collections.abc import Mapping
from typing import Any, Literal

from pydantic import Field, model_validator

from raac.common.agent_contracts import ReviewerOutput, TesterOutput, Text
from raac.common.errors import (
    AgentExecutionError,
    RunGuardError,
    WorkspaceSnapshotError,
)

TEST_SIDE_FAILURE_SCOPES: frozenset[str] = frozenset({"generated_test", "test_harness"})


class TestReport(TesterOutput):
    """Role report plus observed execution/revision used by all collaboration levels."""

    observation_ref: str | None = None
    patch_hash: Text
    status: Literal["passed", "failed", "error"]
    tests_run: int = Field(ge=0)
    failed: int = Field(ge=0)
    skipped: int = Field(default=0, ge=0)
    expected_failures: int = Field(default=0, ge=0)
    test_cases: list[Text] = Field(default_factory=list)
    summary: Text

    @model_validator(mode="after")
    def consistent_counts(self):
        if self.failed > self.tests_run or (self.status == "passed" and self.failed):
            raise ValueError("Observed test counts are inconsistent")
        if not 0 <= self.expected_failures <= self.skipped <= self.tests_run - self.failed:
            raise ValueError("Observed skipped/expected failure counts are inconsistent")
        return self


class ReviewReport(ReviewerOutput):
    """Reviewer report annotated with the patch revision and extracted blockers."""

    patch_hash: Text
    verdict: Literal["PASS", "REJECT"]
    blocking_issues: list[Text] = Field(default_factory=list)


def compute_patch_hash(patch: str, baseline_ref: str = "") -> str:
    """Compute the workspace patch hash matching AgentRunner's revision stamp."""
    return hashlib.sha256((f"{baseline_ref}\0{patch}").encode()).hexdigest()


def derive_ac_catalog(
    analysis: Any, fixed: list[Mapping[str, Any]] | None = None
) -> dict[str, str]:
    """Build `{ac_id: description}` preferring caller-fixed criteria over Analyst output."""
    if fixed:
        return {item["id"]: item["description"] for item in fixed}
    if isinstance(analysis, Mapping):
        criteria = analysis.get("acceptance_criteria")
        if isinstance(criteria, list):
            return {f"AC{idx}": str(item) for idx, item in enumerate(criteria, 1)}
    return {}


def state_ac_catalog(state: Mapping[str, Any]) -> dict[str, str]:
    """Resolve the active AC catalog from collaboration state or task/analysis fields."""
    catalog = state.get("ac_catalog")
    if isinstance(catalog, Mapping) and catalog:
        return dict(catalog)
    task = state.get("task")
    fixed = (
        task.get("acceptance_criteria")
        if isinstance(task, Mapping)
        else getattr(task, "acceptance_criteria", None)
    )
    return derive_ac_catalog(state.get("analysis"), fixed)


def error_kind(exc: BaseException) -> str:
    """Map harness/runtime exceptions to their structured abort reason code."""
    if isinstance(exc, RunGuardError):
        return exc.reason
    if isinstance(exc, (AgentExecutionError, WorkspaceSnapshotError)):
        return exc.code
    if isinstance(exc, TimeoutError):
        return "timeout"
    return type(exc).__name__


def build_test_report(
    output: Mapping[str, Any], runtime: Mapping[str, Any] | None, patch_hash: str
) -> TestReport:
    """Combine Tester wire output with observed execution facts into a normalized TestReport."""
    if not isinstance(output, Mapping):
        raise TypeError("Tester output must be a JSON mapping")
    results = output["results"]
    if not isinstance(results, list) or not all(isinstance(item, Mapping) for item in results):
        raise TypeError("Tester results must be a list of JSON mappings")
    rt = dict(runtime or {})
    failed = sum(item.get("status") in {"failed", "error"} for item in results)
    status = (
        "error"
        if any(item.get("status") == "error" for item in results)
        else (
            "passed"
            if output.get("verdict") == "pass" and all(item.get("status") == "passed" for item in results)
            else "failed"
        )
    )
    observed: dict[str, Any] = {
        "patch_hash": patch_hash,
        "status": status,
        "tests_run": len(results),
        "failed": failed,
        "test_cases": [item["test"] for item in results],
        "skipped": sum(item.get("status") == "skipped" for item in results),
        "expected_failures": 0,
        "summary": "\n".join(
            f"{item['test']}: {item['status']} {item.get('details', '')}" for item in results
        ),
    }
    for key in observed:
        if key in rt:
            observed[key] = rt[key]
    if "skipped" not in rt:
        # A zero-test adapter can carry a placeholder skipped result; keep counts consistent.
        observed["skipped"] = min(observed["skipped"], max(0, observed["tests_run"] - observed["failed"]))
    return TestReport.model_validate(
        {**output, **observed, "observation_ref": rt.get("observation_ref")}
    )


def build_review_report(
    output: Mapping[str, Any], runtime: Mapping[str, Any] | None, patch_hash: str
) -> ReviewReport:
    """Combine Reviewer wire output with patch revision metadata into a normalized ReviewReport."""
    if not isinstance(output, Mapping):
        raise TypeError("Reviewer output must be a JSON mapping")
    rt = dict(runtime or {})
    comments = output.get("comments") or []
    return ReviewReport.model_validate(
        {
            **output,
            "patch_hash": rt.get("patch_hash", patch_hash),
            "verdict": "PASS" if output.get("decision") == "approve" else "REJECT",
            "blocking_issues": [
                item["message"]
                for item in comments
                if isinstance(item, Mapping) and item.get("severity") == "blocker"
            ],
        }
    )


def is_stale_report(report: Any, patch_hash: str | None) -> bool:
    """True when a report carries a patch_hash that does not match the current patch."""
    return bool(
        patch_hash
        and isinstance(report, Mapping)
        and report.get("patch_hash")
        and report.get("patch_hash") != patch_hash
    )


def is_test_side_failure(test_report: Any) -> bool:
    """True when test failure evidence points to generated tests or test harness, not product code."""
    if not isinstance(test_report, Mapping):
        return False
    return str(test_report.get("failure_scope", "unknown")) in TEST_SIDE_FAILURE_SCOPES


def planner_covers_criteria(plan: Any, ac_catalog: Mapping[str, str] | None) -> bool:
    """Enforce that Planner covered_ac_ids and steps[].ac_ids match ac_catalog when criteria exist."""
    if not ac_catalog:
        return True
    if not isinstance(plan, Mapping):
        return False
    steps = plan.get("steps")
    if not isinstance(steps, list):
        return False
    expected = set(ac_catalog)
    covered = set(plan.get("covered_ac_ids") or ())
    step_criteria = {
        ac
        for step in steps
        if isinstance(step, Mapping)
        for ac in (step.get("ac_ids") or ())
    }
    return covered == expected and step_criteria == expected


def tests_passed(
    test_report: Any,
    *,
    ac_catalog: Mapping[str, str] | None = None,
    patch_hash: str | None = None,
) -> bool:
    """Shared pass predicate for Tester results across L1, L2, and L3."""
    if not isinstance(test_report, Mapping):
        return False
    if is_stale_report(test_report, patch_hash):
        return False
    verdict = str(test_report.get("verdict", "")).lower()
    if verdict != "pass" or test_report.get("blocking_issues"):
        return False
    if "tests_run" in test_report:
        if test_report.get("status") != "passed":
            return False
        tests_run = int(test_report.get("tests_run") or 0)
        failed = int(test_report.get("failed") or 0)
        skipped = int(test_report.get("skipped") or 0)
        if tests_run <= 0 or failed != 0 or tests_run <= skipped:
            return False
    else:
        results = test_report.get("results")
        if not isinstance(results, list) or not results:
            return False
        if any(
            isinstance(item, Mapping) and item.get("status") in {"failed", "error"}
            for item in results
        ):
            return False
        skipped = sum(
            isinstance(item, Mapping) and item.get("status") == "skipped"
            for item in results
        )
        if len(results) <= skipped:
            return False
    return not (ac_catalog and set(test_report.get("covered_ac_ids") or ()) != set(ac_catalog))


tests_passed.__test__ = False  # Keep pytest from collecting imported helpers named test*.


def review_approved(
    review: Any,
    *,
    ac_catalog: Mapping[str, str] | None = None,
    patch_hash: str | None = None,
) -> tuple[str, str]:
    """Shared approval predicate for Reviewer outputs across L1, L2, and L3."""
    if not isinstance(review, Mapping):
        return "REJECT", "invalid_review_output"
    if is_stale_report(review, patch_hash):
        return "REJECT", "stale_review_report"
    decision = str(review.get("decision", "")).lower()
    comments = review.get("comments") if isinstance(review.get("comments"), list) else []
    has_blocker = any(
        isinstance(item, Mapping) and item.get("severity") == "blocker"
        for item in comments
    )
    has_blockers = bool(
        has_blocker or review.get("blocking_issues") or review.get("blocking_failures")
    )
    if decision != "approve" or has_blockers:
        return "REJECT", "reviewer_rejected"
    if ac_catalog and set(review.get("covered_ac_ids") or ()) != set(ac_catalog):
        return "REJECT", "incomplete_review_coverage"
    return "PASS", "tests_and_review_passed"
