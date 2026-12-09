"""Shared role evaluation contracts and verdict predicates across L1, L2, and L3."""
from __future__ import annotations

import hashlib
from collections.abc import Mapping
from typing import Any, Literal

from pydantic import Field, model_validator

from raac.common.agent_contracts import (
    ReviewerOutput,
    TesterOutput,
    TestResult,
    Text,
    derive_ac_catalog,
    planner_covers_criteria,
)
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
    verdict: Literal["pass", "fail"]
    tests_run: int = Field(ge=0)
    failed: int = Field(ge=0)
    skipped: int = Field(default=0, ge=0)
    expected_failures: int = Field(default=0, ge=0)
    results: list[TestResult] = Field(default_factory=list)
    test_cases: list[Text] = Field(default_factory=list)
    generated_tests: list[Text] = Field(default_factory=list)
    summary: Text

    @model_validator(mode="after")
    def consistent_counts(self):
        if self.failed > self.tests_run or (self.status == "passed" and self.failed):
            raise ValueError("Observed test counts are inconsistent")
        if not 0 <= self.expected_failures <= self.skipped <= self.tests_run - self.failed:
            raise ValueError("Observed skipped/expected failure counts are inconsistent")
        expected_pass = (
            self.status == "passed"
            and self.tests_run > 0
            and self.failed == 0
            and self.tests_run > self.skipped
        )
        if (self.verdict == "pass") != expected_pass:
            raise ValueError("Observed test verdict does not match execution counts")
        return self


class ReviewReport(ReviewerOutput):
    """Reviewer report annotated with the patch revision and extracted blockers."""

    patch_hash: Text
    verdict: Literal["PASS", "REJECT"]
    blocking_issues: list[Text] = Field(default_factory=list)


def compute_patch_hash(patch: str, baseline_ref: str = "") -> str:
    """Compute the workspace patch hash matching AgentRunner's revision stamp."""
    return hashlib.sha256((f"{baseline_ref}\0{patch}").encode()).hexdigest()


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
    task_artifact = (
        task.get("task_artifact")
        if isinstance(task, Mapping)
        else getattr(task, "task_artifact", None)
    )
    if not isinstance(task_artifact, Mapping):
        artifacts = state.get("artifacts")
        if isinstance(artifacts, Mapping):
            candidate = artifacts.get("task")
            if isinstance(candidate, Mapping):
                task_artifact = candidate
    return derive_ac_catalog(state.get("analysis"), fixed, task_artifact)


def error_kind(exc: BaseException) -> str:
    """Map harness/runtime exceptions to their structured abort reason code."""
    if isinstance(exc, RunGuardError):
        return exc.reason
    if isinstance(exc, (AgentExecutionError, WorkspaceSnapshotError)):
        return exc.code
    if isinstance(exc, TimeoutError):
        return "timeout"
    return type(exc).__name__


def _apply_stdout_counts(exit_status: str, counts: Any) -> tuple[str, int, int, int, str]:
    """Merge the exit-code fact with the counts the Tester read from raw stdout (no parsed report).

    The exit code is authoritative for failure: a non-zero exit always fails, whatever the Tester counted.
    A zero exit passes only when the Tester saw executed, non-skipped tests and no failures in the output.
    """
    if hasattr(counts, "model_dump"):
        counts = counts.model_dump()
    data = counts if isinstance(counts, Mapping) else {}
    seen = data.get("tests_run")
    run = seen if isinstance(seen, int) and seen >= 0 else None
    bad = data.get("failed") if isinstance(data.get("failed"), int) and data.get("failed") >= 0 else 0
    skip = data.get("skipped") if isinstance(data.get("skipped"), int) and data.get("skipped") >= 0 else 0
    if exit_status == "failed":
        failed = max(1, bad)
        tests_run = max(run or 0, failed)
        skipped = min(skip, tests_run - failed)
        return "failed", tests_run, failed, skipped, "Test command exited non-zero (no parsed report)."
    if run is None:
        return ("error", 0, 0, 0, "Test command exited 0 but no report was parsed and the Tester reported no "
                "stdout_counts, so no executed test is evidenced.")
    if bad:
        failed = min(bad, run) or 1
        tests_run = max(run, failed)
        return ("failed", tests_run, failed, min(skip, tests_run - failed),
                "Test command exited 0 but the Tester read failing tests in its output.")
    if run - min(skip, run) <= 0:
        return "error", 0, 0, 0, "Test command exited 0 but the Tester read no executed tests in its output."
    return "passed", run, 0, min(skip, run), f"Exit code 0; Tester read {run} test(s) from stdout (no parsed report)."


def build_test_report(
    output: Mapping[str, Any], runtime: Mapping[str, Any] | None, patch_hash: str
) -> TestReport:
    """Combine Tester wire output with observed execution facts into a normalized TestReport."""
    if not isinstance(output, Mapping):
        raise TypeError("Tester output must be a JSON mapping")
    wire = {
        key: output[key]
        for key in ("covered_ac_ids", "failure_scope", "notes", "stdout_counts")
        if key in output
    }
    rt = dict(runtime or {})
    status = rt.get("status", "error")
    tests_run = int(rt.get("tests_run", 0))
    failed = int(rt.get("failed", 0))
    skipped = int(rt.get("skipped", 0))
    if "skipped" not in rt:
        skipped = min(skipped, max(0, tests_run - failed))
    expected_failures = int(rt.get("expected_failures", 0))
    test_cases = list(rt.get("test_cases") or [])
    generated_tests = list(rt.get("generated_tests") or [])
    if rt.get("report_mode") == "raw_stdout" and status in {"passed", "failed"}:
        status, tests_run, failed, skipped, note = _apply_stdout_counts(status, output.get("stdout_counts"))
        expected_failures = 0
        rt["summary"] = note + "\n" + str(rt.get("summary") or "")
        rt["results"] = None  # the observed placeholder carried the exit-code status; rebuild it below
    raw_results = rt.get("results") or (
        [
            {
                "test": "<observed test execution>",
                "status": status if status in {"passed", "failed", "error", "skipped"} else "error",
                "details": str(rt.get("summary") or ""),
            }
        ]
        if tests_run > 0 or status in {"failed", "error"}
        else []
    )
    summary = str(rt.get("summary") or "Observed test execution")
    verdict: Literal["pass", "fail"] = (
        "pass"
        if (status == "passed" and tests_run > 0 and failed == 0 and tests_run > skipped)
        else "fail"
    )
    return TestReport.model_validate(
        {
            **wire,
            "observation_ref": rt.get("observation_ref"),
            "patch_hash": rt.get("patch_hash", patch_hash),
            "status": status,
            "verdict": verdict,
            "tests_run": tests_run,
            "failed": failed,
            "skipped": skipped,
            "expected_failures": expected_failures,
            "results": raw_results,
            "test_cases": test_cases,
            "generated_tests": generated_tests,
            "summary": summary,
        }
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
    return str(test_report.get("failure_scope", "none")) in TEST_SIDE_FAILURE_SCOPES


def is_product_test_error(test_report: Any) -> bool:
    """True when test execution errored due to product code (e.g. missing module or build error)."""
    if not isinstance(test_report, Mapping):
        return False
    return (
        test_report.get("status") == "error"
        and str(test_report.get("failure_scope", "none")) == "product"
    )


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
    if test_report.get("status") != "passed":
        return False
    tests_run = int(test_report.get("tests_run") or 0)
    failed = int(test_report.get("failed") or 0)
    skipped = int(test_report.get("skipped") or 0)
    return tests_run > 0 and failed == 0 and tests_run > skipped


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
    has_blockers = bool(has_blocker or review.get("blocking_issues"))
    if decision != "approve" or has_blockers:
        return "REJECT", "reviewer_rejected"
    if ac_catalog and set(review.get("covered_ac_ids") or ()) != set(ac_catalog):
        return "REJECT", "incomplete_review_coverage"
    return "PASS", "tests_and_review_passed"
