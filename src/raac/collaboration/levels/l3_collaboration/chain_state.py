"""Role output formats based on 39d39e7, plus revision-aware Chain artifacts.

Wire outputs follow role prompts. RoleHandoff carries framework observations
separately, so model output cannot author execution counts or revision stamps.
ChainState owns collaboration, not an agent's Layer 1 lifecycle.
"""

import operator
import time
from typing import Annotated, Any, Literal

from pydantic import Field, model_validator
from typing_extensions import TypedDict

from raac.collaboration.topologies import get_topology

# Preserve existing collaboration imports after extracting shared wire contracts.
from raac.common.agent_contracts import (  # noqa: F401
    JSON_OUTPUT_MODELS,
    ROLE_OUTPUT_MODELS,
    AcceptanceCriterion,
    AnalystOutput,
    CoderOutput,
    EnvironmentOutput,
    OutputFormatError,
    PlannerOutput,
    PlanStep,
    Requirement,
    ReviewComment,
    ReviewerOutput,
    RoleHandoff,
    StructuredOutput,
    TesterOutput,
    TestResult,
    Text,
    _embedded_json_objects,
    _recover_embedded,
    parse_role_output,
    role_output_model,
)


class RepositoryChange(StructuredOutput):
    path: Text
    deleted: bool


class CodeOutput(StructuredOutput):
    """Framework artifact, not the Coder's wire format."""
    patch: str = ""
    summary: Text
    execution_evidence: list[dict[str, Any]] = Field(default_factory=list, max_length=8)
    repository_changes: list[RepositoryChange] = Field(default_factory=list)


class TestReport(TesterOutput):
    """Role report plus observed execution/revision used by Chain control nodes."""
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
    patch_hash: Text
    verdict: Literal["PASS", "REJECT"]
    blocking_issues: list[Text] = Field(default_factory=list)


WorkSpec = AnalystOutput
TechnicalPlan = PlannerOutput


def execution_report(output: dict, runtime: dict, patch_hash: str) -> TestReport:
    """Use adapter observations when present, otherwise an injected runner's report."""
    results = output["results"]
    failed = sum(item["status"] in {"failed", "error"} for item in results)
    status = "error" if any(item["status"] == "error" for item in results) else (
        "passed" if output["verdict"] == "pass" and all(item["status"] == "passed" for item in results) else "failed")
    observed = {"patch_hash": patch_hash, "status": status, "tests_run": len(results),
                "failed": failed, "test_cases": [item["test"] for item in results],
                "skipped": sum(item["status"] == "skipped" for item in results), "expected_failures": 0,
                "summary": "\n".join(f"{item['test']}: {item['status']} {item['details']}" for item in results)}
    for key in observed:
        if key in runtime:
            observed[key] = runtime[key]
    if "skipped" not in runtime:
        # A zero-test adapter can carry a placeholder skipped result. It is
        # not an executed skip and must not replace the actual suite count.
        observed["skipped"] = min(observed["skipped"], max(0, observed["tests_run"] - observed["failed"]))
    return TestReport.model_validate({**output, **observed, "observation_ref": runtime.get("observation_ref")})


class WorkItem(StructuredOutput):
    run_id: Text
    task_id: Text
    work_id: Text
    scope: Literal["task", "subtask"]
    requirement: Text
    baseline_ref: Text
    acceptance_criteria: list[AcceptanceCriterion] = Field(default_factory=list)
    constraints: list[Text] = Field(default_factory=list)
    parent_context: dict[str, Any] = Field(default_factory=dict)

    @model_validator(mode="after")
    def unique_criteria(self):
        ids = [criterion.id for criterion in self.acceptance_criteria]
        if len(set(ids)) != len(ids):
            raise ValueError("Acceptance criterion IDs must be unique")
        return self


class ChainLimits(StructuredOutput):
    max_rounds: int = Field(ge=1)
    hard_max_rounds: int = Field(ge=1)
    max_review_rounds: int = Field(default=2, ge=0)
    max_dispatches: int = Field(default=12, ge=1)
    timeout_seconds: float = Field(gt=0, allow_inf_nan=False)
    agent_timeout_seconds: float = Field(gt=0, allow_inf_nan=False)

    @model_validator(mode="after")
    def within_hard_limit(self):
        if self.max_rounds > self.hard_max_rounds:
            raise ValueError("max_rounds exceeds hard_max_rounds")
        return self


class ChainState(TypedDict):
    work: dict[str, Any]
    limits: dict[str, Any]
    environment_report: dict[str, Any] | None
    deadline_at: float
    round_number: int
    rounds_completed: int
    review_cycle_rounds: int
    spec: dict[str, Any] | None
    ac_catalog: dict[str, str]
    plan: dict[str, Any] | None
    patch: str | None
    patch_hash: str | None
    coder_evidence: list[dict[str, Any]]
    repository_changes: list[dict[str, Any]]
    workspace_changes: list[dict[str, Any]]
    patch_status: str | None
    developer_report: dict[str, Any] | None
    coder_summary: str | None
    coder_report: dict[str, Any] | None
    test_report: dict[str, Any] | None
    previous_test_report: dict[str, Any] | None  # báo cáo Tester vòng trước, cho Tester vòng sau
    coder_stalled: bool  # Coder giữ nguyên patch, Tester nhận lại bằng chứng và phản hồi của vòng trước.
    review_report: dict[str, Any] | None
    review_feedback: dict[str, Any] | None
    review_rounds: int
    hub_mode: str
    hub_dispatches: int
    hub_note: str
    plan_changed: bool
    spec_changed: bool
    topology_id: str
    tests_passed: bool
    verdict: str | None
    stop_reason: str | None
    error: dict[str, str] | None
    next_node: str
    events: Annotated[list[dict[str, Any]], operator.add]
    result: dict[str, Any] | None


def initial_chain_state(work: WorkItem, limits: ChainLimits, topology_id: str = "chain",
                        hub_mode: str = "rules") -> ChainState:
    """Start fresh; resume must use this contract version's graph checkpoint."""
    return {
        "work": work.model_dump(), "limits": limits.model_dump(),
        "deadline_at": time.time() + limits.timeout_seconds,
        "round_number": 0, "rounds_completed": 0, "review_cycle_rounds": 0, "ac_catalog": {},
        "spec": None, "plan": None, "patch": None, "patch_hash": None,
        "coder_evidence": [], "coder_summary": None, "coder_report": None, "repository_changes": [],
        "workspace_changes": [], "patch_status": None, "developer_report": None,
        "test_report": None, "previous_test_report": None, "coder_stalled": False,
        "review_report": None, "review_feedback": None, "review_rounds": 0,
        "hub_mode": hub_mode, "hub_dispatches": 0, "hub_note": "", "plan_changed": False, "spec_changed": False,
        "topology_id": topology_id, "tests_passed": False,
        "verdict": None, "stop_reason": None, "error": None,
        "environment_report": None,
        "next_node": get_topology(topology_id).entry_node, "events": [], "result": None,
    }
