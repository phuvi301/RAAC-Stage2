"""Unit tests for shared collaboration handoff and ground-truth role verdict rules."""
from __future__ import annotations

import hashlib

import pytest
from pydantic import ValidationError

from raac.collaboration import handoff
from raac.collaboration.levels.l3_collaboration import chain_handoff
from raac.collaboration.role_verdicts import (
    TestReport,
    build_review_report,
    build_test_report,
    compute_patch_hash,
    derive_ac_catalog,
    error_kind,
    is_stale_report,
    is_test_side_failure,
    planner_covers_criteria,
    review_approved,
    state_ac_catalog,
    tests_passed,
)
from raac.common.errors import (
    AgentExecutionError,
    RunGuardError,
    WorkspaceSnapshotError,
)


def test_shared_handoff_exports_match_chain_handoff_shim():
    assert handoff.prepare_role_request is chain_handoff.prepare_role_request
    assert handoff.extract_immutable_contract is chain_handoff.extract_immutable_contract
    assert handoff.previous_test_summary is chain_handoff.previous_test_summary


def test_compute_patch_hash_matches_agent_runner_format():
    assert compute_patch_hash("diff", "base-1") == hashlib.sha256(b"base-1\x00diff").hexdigest()
    assert compute_patch_hash("diff") == hashlib.sha256(b"\x00diff").hexdigest()


def test_derive_ac_catalog_prefers_fixed_then_task_artifact_then_analysis():
    fixed = [{"id": "FR-1.AC1", "description": "x"}]
    task_artifact = {
        "acceptance_criteria": [
            {"id": "AC1", "given": "a", "when": "b", "then": "c"},
            {"id": "AC2", "description": "plain description"},
        ]
    }
    analysis = {"acceptance_criteria": ["legacy a", "legacy b"]}

    assert derive_ac_catalog(analysis, fixed, task_artifact) == {"FR-1.AC1": "x"}
    assert derive_ac_catalog(analysis, None, task_artifact) == {
        "AC1": "Given a, when b, then c",
        "AC2": "plain description",
    }
    assert derive_ac_catalog(analysis) == {"AC1": "legacy a", "AC2": "legacy b"}
    assert derive_ac_catalog(None) == {}


def test_state_ac_catalog_reads_artifacts_task_and_legacy_fallbacks():
    assert state_ac_catalog({"ac_catalog": {"AC9": "explicit"}}) == {"AC9": "explicit"}
    assert state_ac_catalog(
        {
            "artifacts": {
                "task": {
                    "acceptance_criteria": [
                        {"id": "AC1", "given": "g", "when": "w", "then": "t"}
                    ]
                }
            },
            "analysis": {"acceptance_criteria": ["ignored"]},
        }
    ) == {"AC1": "Given g, when w, then t"}
    assert state_ac_catalog({"analysis": {"acceptance_criteria": ["legacy"]}}) == {"AC1": "legacy"}


def test_error_kind_extracts_structured_codes():
    assert error_kind(AgentExecutionError("agent_call_limit")) == "agent_call_limit"
    assert error_kind(RunGuardError("budget_exceeded")) == "budget_exceeded"
    assert error_kind(WorkspaceSnapshotError("workspace_file_too_large")) == "workspace_file_too_large"
    assert error_kind(TimeoutError()) == "timeout"
    assert error_kind(RuntimeError("x")) == "RuntimeError"


def test_tests_passed_is_code_decided_from_real_execution():
    wire = {
        "covered_ac_ids": [],
        "failure_scope": "none",
        "notes": ["Tester noted potential edge case"],
    }
    passing = build_test_report(
        wire,
        {"status": "passed", "tests_run": 2, "failed": 0, "skipped": 0, "summary": "2 passed"},
        "h1",
    ).model_dump()
    assert passing["verdict"] == "pass"
    # Even with non-empty notes and partial/empty covered_ac_ids, real execution pass wins.
    assert tests_passed(passing, ac_catalog={"AC1": "x"}, patch_hash="h1") is True
    assert is_stale_report(passing, "h2") is True
    assert tests_passed(passing, ac_catalog={"AC1": "x"}, patch_hash="h2") is False

    all_skipped = build_test_report(
        {"covered_ac_ids": ["AC1"], "failure_scope": "none", "notes": []},
        {"status": "passed", "tests_run": 2, "failed": 0, "skipped": 2, "summary": "2 skipped"},
        "h1",
    ).model_dump()
    assert all_skipped["verdict"] == "fail"
    assert tests_passed(all_skipped, ac_catalog={"AC1": "x"}, patch_hash="h1") is False

    zero_tests = build_test_report(
        {"covered_ac_ids": ["AC1"], "failure_scope": "none", "notes": []},
        {"status": "passed", "tests_run": 0, "failed": 0, "skipped": 0, "summary": "0 tests"},
        "h1",
    ).model_dump()
    assert zero_tests["verdict"] == "fail"
    assert tests_passed(zero_tests, patch_hash="h1") is False

    no_runtime = build_test_report(wire, None, "h1")
    assert no_runtime.status == "error"
    assert no_runtime.verdict == "fail"
    assert no_runtime.tests_run == 0
    assert tests_passed(no_runtime.model_dump(), patch_hash="h1") is False


def test_test_report_rejects_inconsistent_verdict_and_ignores_forged_wire_verdict():
    forged_wire = {
        "covered_ac_ids": ["AC1"],
        "failure_scope": "none",
        "notes": [],
        "verdict": "pass",
        "tests_run": 99,
        "status": "passed",
    }
    report = build_test_report(
        forged_wire,
        {"status": "failed", "tests_run": 1, "failed": 1, "skipped": 0, "summary": "1 failed"},
        "h1",
    )
    assert report.verdict == "fail"
    assert report.tests_run == 1

    with pytest.raises(ValidationError):
        TestReport.model_validate(
            {
                "patch_hash": "h1",
                "status": "passed",
                "verdict": "pass",
                "tests_run": 0,
                "failed": 0,
                "skipped": 0,
                "summary": "none",
            }
        )


def test_review_approved_enforces_ac_coverage_and_blockers_and_patch_hash():
    base_approve = {
        "decision": "approve",
        "summary": "ok",
        "comments": [],
        "covered_ac_ids": ["AC1", "AC2"],
    }
    approved = build_review_report(base_approve, {"patch_hash": "h1"}, "h1").model_dump()
    assert review_approved(approved, ac_catalog={"AC1": "x", "AC2": "y"}, patch_hash="h1") == (
        "PASS",
        "tests_and_review_passed",
    )

    partial = build_review_report(
        {**base_approve, "covered_ac_ids": ["AC1"]}, {"patch_hash": "h1"}, "h1"
    ).model_dump()
    assert review_approved(partial, ac_catalog={"AC1": "x", "AC2": "y"}, patch_hash="h1") == (
        "REJECT",
        "incomplete_review_coverage",
    )
    assert review_approved(partial, ac_catalog={}, patch_hash="h1") == (
        "PASS",
        "tests_and_review_passed",
    )

    assert is_stale_report(approved, "h2") is True
    assert review_approved(approved, ac_catalog={"AC1": "x", "AC2": "y"}, patch_hash="h2") == (
        "REJECT",
        "stale_review_report",
    )

    request_changes = {
        "decision": "request_changes",
        "summary": "fix",
        "comments": [{"severity": "blocker", "message": "bug"}],
        "covered_ac_ids": ["AC1", "AC2"],
    }
    report = build_review_report(request_changes, {"patch_hash": "h1"}, "h1").model_dump()
    assert review_approved(report, ac_catalog={"AC1": "x", "AC2": "y"}, patch_hash="h1") == (
        "REJECT",
        "reviewer_rejected",
    )


def test_planner_covers_criteria_checks_step_ac_ids():
    assert planner_covers_criteria({"steps": []}, {}) is True
    assert planner_covers_criteria({"steps": []}, None) is True

    catalog = {"AC1": "one", "AC2": "two"}
    missing_step = {
        "steps": [{"id": 1, "ac_ids": ["AC1"]}],
    }
    complete = {
        "steps": [{"id": 1, "ac_ids": ["AC1"]}, {"id": 2, "ac_ids": ["AC2"]}],
    }
    assert planner_covers_criteria(missing_step, catalog) is False
    assert planner_covers_criteria(complete, catalog) is True


def test_is_test_side_failure_matches_only_generated_test_and_test_harness():
    assert is_test_side_failure({"failure_scope": "generated_test"}) is True
    assert is_test_side_failure({"failure_scope": "test_harness"}) is True
    assert is_test_side_failure({"failure_scope": "product"}) is False
    assert is_test_side_failure({"failure_scope": "none"}) is False
    assert is_test_side_failure(None) is False


def test_build_reports_reject_non_mapping_outputs_with_type_error():
    with pytest.raises(TypeError):
        build_review_report("not a dict", None, "h1")
    with pytest.raises(TypeError):
        build_test_report("not a dict", None, "h1")


def test_raw_stdout_report_uses_tester_counts_and_exit_code_is_authoritative():
    raw_pass = {"status": "passed", "tests_run": 1, "failed": 0, "skipped": 0, "report_mode": "raw_stdout",
                "summary": "npm notice run kanban-board@1.0.0 test\n  14 passed (4.1s)",
                "results": [{"test": "<observed test execution>", "status": "passed", "details": "x"}]}
    wire = {"covered_ac_ids": ["AC1"], "failure_scope": "none", "notes": []}

    counted = build_test_report({**wire, "stdout_counts": {"tests_run": 14, "failed": 0, "skipped": 0}},
                                raw_pass, "h1")
    assert counted.status == "passed" and counted.verdict == "pass"
    assert counted.tests_run == 14 and counted.stdout_counts.tests_run == 14
    assert tests_passed(counted.model_dump(), patch_hash="h1") is True

    missing = build_test_report(wire, raw_pass, "h1")
    assert missing.status == "error" and missing.tests_run == 0 and missing.verdict == "fail"
    assert missing.results[0].status == "error"

    none_ran = build_test_report({**wire, "stdout_counts": {"tests_run": 2, "failed": 0, "skipped": 2}},
                                 raw_pass, "h1")
    assert none_ran.status == "error" and none_ran.verdict == "fail"

    failing_output = build_test_report({**wire, "stdout_counts": {"tests_run": 3, "failed": 1}}, raw_pass, "h1")
    assert failing_output.status == "failed" and failing_output.failed == 1

    # A non-zero exit fails even when the Tester claims everything passed.
    raw_fail = {**raw_pass, "status": "failed", "failed": 1}
    forged = build_test_report({**wire, "stdout_counts": {"tests_run": 14, "failed": 0}}, raw_fail, "h1")
    assert forged.status == "failed" and forged.verdict == "fail" and forged.failed == 1

    # Parsed reports keep their own counts; stdout_counts is ignored there.
    parsed = build_test_report({**wire, "stdout_counts": {"tests_run": 99}},
                               {"status": "passed", "tests_run": 2, "failed": 0, "summary": "2 passed"}, "h1")
    assert parsed.tests_run == 2
