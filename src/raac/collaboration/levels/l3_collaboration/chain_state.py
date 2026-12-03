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

from raac.collaboration.role_verdicts import (  # noqa: F401
    ReviewReport,
    TestReport,
)
from raac.collaboration.role_verdicts import build_test_report as execution_report  # noqa: F401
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


WorkSpec = AnalystOutput
TechnicalPlan = PlannerOutput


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
    task_artifact: dict[str, Any] | None = None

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
    coder_stalled: bool  # Coder vòng sau không đổi patch: không test lại, chuyển Reviewer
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
        "round_number": 0, "rounds_completed": 0, "ac_catalog": {},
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
