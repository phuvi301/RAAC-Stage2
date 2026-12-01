"""Unit tests for shared collaboration handoff and role verdict rules."""
from __future__ import annotations

import hashlib

import pytest

from raac.collaboration import handoff
from raac.collaboration.levels.l3_collaboration import chain_handoff
from raac.collaboration.role_verdicts import (
    build_review_report,
    build_test_report,
    compute_patch_hash,
    derive_ac_catalog,
    error_kind,
    is_stale_report,
    is_test_side_failure,
    planner_covers_criteria,
    review_approved,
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


def test_derive_ac_catalog_prefers_fixed_and_falls_back_to_analysis():
    fixed = [{"id": "FR-1.AC1", "description": "x"}]
    analysis = {"acceptance_criteria": ["a", "b"]}
    assert derive_ac_catalog(analysis, fixed) == {"FR-1.AC1": "x"}
    assert derive_ac_catalog(analysis) == {"AC1": "a", "AC2": "b"}
    assert derive_ac_catalog(None) == {}


def test_error_kind_extracts_structured_codes():
    assert error_kind(AgentExecutionError("agent_call_limit")) == "agent_call_limit"
    assert error_kind(RunGuardError("budget_exceeded")) == "budget_exceeded"
    assert error_kind(WorkspaceSnapshotError("workspace_file_too_large")) == "workspace_file_too_large"
    assert error_kind(TimeoutError()) == "timeout"
    assert error_kind(RuntimeError("x")) == "RuntimeError"


def test_tests_passed_rejects_all_skipped_and_missing_ac_and_stale_hash():
    wire = {
        "tests_to_run": ["test_a", "test_b"],
        "results": [
            {"test": "test_a", "status": "skipped", "details": ""},
            {"test": "test_b", "status": "skipped", "details": ""},
        ],
        "verdict": "pass",
        "covered_ac_ids": ["AC1"],
        "blocking_issues": [],
    }
    all_skipped = build_test_report(
        wire, {"status": "passed", "tests_run": 2, "failed": 0, "skipped": 2}, "h1"
    ).model_dump()
    assert tests_passed(all_skipped, ac_catalog={"AC1": "x"}, patch_hash="h1") is False

    passing_wire = {
        **wire,
        "results": [{"test": "test_a", "status": "passed", "details": ""}],
        "covered_ac_ids": [],
    }
    missing_ac = build_test_report(
        passing_wire, {"status": "passed", "tests_run": 1, "failed": 0, "skipped": 0}, "h1"
    ).model_dump()
    assert tests_passed(missing_ac, ac_catalog={"AC1": "x"}, patch_hash="h1") is False
    assert tests_passed(missing_ac, ac_catalog={}, patch_hash="h1") is True

    covered = {**missing_ac, "covered_ac_ids": ["AC1"]}
    assert tests_passed(covered, ac_catalog={"AC1": "x"}, patch_hash="h1") is True
    assert is_stale_report(covered, "h2") is True
    assert tests_passed(covered, ac_catalog={"AC1": "x"}, patch_hash="h2") is False


def test_review_approved_enforces_ac_coverage_and_blockers_and_patch_hash():
    base_approve = {
        "decision": "approve",
        "stop": True,
        "completion_status": "completed",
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

    for variant in (
        {
            "decision": "request_changes",
            "stop": False,
            "completion_status": "needs_changes",
            "summary": "fix",
            "comments": [{"severity": "blocker", "message": "bug"}],
            "covered_ac_ids": ["AC1", "AC2"],
        },
        {
            "decision": "reject_final",
            "stop": True,
            "completion_status": "completed_with_failures",
            "summary": "fail",
            "blocking_failures": ["missing"],
            "comments": [],
            "covered_ac_ids": ["AC1", "AC2"],
        },
        {
            "decision": "approve_with_known_failures",
            "stop": True,
            "completion_status": "completed_with_failures",
            "summary": "partial",
            "blocking_failures": ["known"],
            "comments": [],
            "covered_ac_ids": ["AC1", "AC2"],
        },
    ):
        report = build_review_report(variant, {"patch_hash": "h1"}, "h1").model_dump()
        assert review_approved(report, ac_catalog={"AC1": "x", "AC2": "y"}, patch_hash="h1") == (
            "REJECT",
            "reviewer_rejected",
        )


def test_planner_covers_criteria_checks_both_covered_ids_and_step_ac_ids():
    assert planner_covers_criteria({"steps": [], "covered_ac_ids": []}, {}) is True
    assert planner_covers_criteria({"steps": [], "covered_ac_ids": []}, None) is True

    catalog = {"AC1": "one", "AC2": "two"}
    missing_covered = {
        "steps": [{"id": 1, "ac_ids": ["AC1", "AC2"]}],
        "covered_ac_ids": ["AC1"],
    }
    missing_step = {
        "steps": [{"id": 1, "ac_ids": ["AC1"]}],
        "covered_ac_ids": ["AC1", "AC2"],
    }
    complete = {
        "steps": [{"id": 1, "ac_ids": ["AC1"]}, {"id": 2, "ac_ids": ["AC2"]}],
        "covered_ac_ids": ["AC1", "AC2"],
    }
    assert planner_covers_criteria(missing_covered, catalog) is False
    assert planner_covers_criteria(missing_step, catalog) is False
    assert planner_covers_criteria(complete, catalog) is True


def test_is_test_side_failure_matches_only_generated_test_and_test_harness():
    assert is_test_side_failure({"failure_scope": "generated_test"}) is True
    assert is_test_side_failure({"failure_scope": "test_harness"}) is True
    assert is_test_side_failure({"failure_scope": "product"}) is False
    assert is_test_side_failure({"failure_scope": "unknown"}) is False
    assert is_test_side_failure(None) is False


def test_build_test_report_accepts_minimal_results_omitting_details():
    wire = {
        "tests_to_run": ["t1"],
        "results": [{"test": "t1", "status": "passed"}],
        "verdict": "pass",
        "covered_ac_ids": ["AC1"],
    }
    report = build_test_report(wire, None, "h1")
    assert report.status == "passed"
    assert report.tests_run == 1


def test_build_reports_reject_non_mapping_outputs_with_type_error():
    with pytest.raises(TypeError):
        build_review_report("not a dict", None, "h1")
    with pytest.raises(TypeError):
        build_test_report("not a dict", None, "h1")
