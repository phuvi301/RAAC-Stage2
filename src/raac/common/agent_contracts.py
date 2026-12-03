"""Shared role wire contracts and trusted adapter handoffs."""

import json
from collections.abc import Mapping
from dataclasses import dataclass, field
from typing import Annotated, Any, Literal

from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    StringConstraints,
    ValidationError,
    model_validator,
)

Text = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1)]


class StructuredOutput(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid")


class AcceptanceCriterion(StructuredOutput):
    id: Text
    description: Text


class Assumption(StructuredOutput):
    """A reading the Analyst chose because the request leaves a behaviour undecided; nobody is asked during a run."""

    question: Text
    assumption: Text
    affects_behavior: bool = True


class CodeAnchor(StructuredOutput):
    """Repository file/symbol pointer surfaced by the Analyst."""

    path: Text
    symbol: str = ""
    note: Text


class AnalystOutput(StructuredOutput):
    code_context: list[CodeAnchor] = Field(default_factory=list)
    conflicts: list[Text] = Field(default_factory=list)
    assumptions: list[Assumption] = Field(default_factory=list)
    acceptance_criteria: list[Text] = Field(default_factory=list)
    constraints: list[Text] = Field(default_factory=list)


class PlanStep(StructuredOutput):
    id: int = Field(ge=1)
    description: Text
    files: list[Text] = Field(min_length=1)
    ac_ids: list[Text] = Field(default_factory=list)


class PlannerOutput(StructuredOutput):
    steps: list[PlanStep] = Field(min_length=1)
    interface_contracts: dict[str, str] = Field(default_factory=dict)

    @model_validator(mode="after")
    def consecutive_step_ids(self):
        if [step.id for step in self.steps] != list(range(1, len(self.steps) + 1)):
            raise ValueError("Plan step IDs must be consecutive integers starting at 1")
        return self


class CoderOutput(StructuredOutput):
    summary: Text
    blockers: list[Text] = Field(default_factory=list)


class TestResult(StructuredOutput):
    __test__ = False
    test: Text
    status: Literal["passed", "failed", "error", "skipped"]
    details: str = ""


class TesterOutput(StructuredOutput):
    __test__ = False
    covered_ac_ids: list[Text] = Field(default_factory=list)
    failure_scope: Literal["product", "generated_test", "test_harness", "none"] = "none"
    notes: list[Text] = Field(default_factory=list)


class ReviewComment(StructuredOutput):
    file: Text | None = None
    line: int | None = Field(default=None, ge=1)
    severity: Literal["blocker", "minor"]
    message: Text


class ReviewerOutput(StructuredOutput):
    decision: Literal["approve", "request_changes"]
    summary: Text
    comments: list[ReviewComment] = Field(default_factory=list)
    covered_ac_ids: list[Text] = Field(default_factory=list)

    @model_validator(mode="after")
    def consistent_decision(self):
        has_blocker = any(c.severity == "blocker" for c in self.comments)
        if self.decision == "approve" and has_blocker:
            raise ValueError("An 'approve' decision cannot have blocker comments")
        if self.decision == "request_changes" and not has_blocker:
            raise ValueError("A 'request_changes' decision requires at least one blocker comment")
        return self


class EnvironmentOutput(StructuredOutput):
    status: Literal["ready", "blocked"]
    summary: Text
    blocking_issues: list[Text] = Field(default_factory=list)

    @model_validator(mode="after")
    def consistent_status(self):
        if self.status == "ready" and self.blocking_issues:
            raise ValueError("Ready environment cannot have blockers")
        if self.status == "blocked" and not self.blocking_issues:
            raise ValueError("Blocked environment must explain its blockers")
        return self


class HubOutput(StructuredOutput):
    """Hub routing decision. The framework validates it against the allowed set before use."""

    next: Literal["analyst", "planner", "coder", "tester", "reviewer", "finish"]
    reason: Text
    note: str = ""


class SkippedRole(StructuredOutput):
    role: Literal["Analyst", "Planner", "Security Reviewer", "Reviewer"]
    reason: Text


ROUTABLE_ROLES = ("Analyst", "Planner", "Coder", "Tester", "Security Reviewer", "Reviewer")


class RouterOutput(StructuredOutput):
    selected_roles: list[
        Literal["Analyst", "Planner", "Coder", "Tester", "Security Reviewer", "Reviewer"]
    ] = Field(min_length=2)
    skipped: list[SkippedRole] = Field(default_factory=list)
    reason: Text

    @model_validator(mode="after")
    def valid_selection(self):
        ordered = [role for role in ROUTABLE_ROLES if role in self.selected_roles]
        if len(set(self.selected_roles)) != len(self.selected_roles) or self.selected_roles != ordered:
            raise ValueError("selected_roles must follow the fixed catalog order without duplicates")
        if not {"Coder", "Tester"}.issubset(self.selected_roles):
            raise ValueError("selected_roles must always include Coder and Tester")
        skipped_names = [item.role for item in self.skipped]
        expected_skipped = [role for role in ROUTABLE_ROLES if role not in self.selected_roles]
        if len(set(skipped_names)) != len(skipped_names) or set(skipped_names) != set(expected_skipped):
            raise ValueError("skipped must list every omitted role from the catalog exactly once with a reason")
        return self


class OutputFormatError(ValueError):
    """A role's response violates its prompt's output contract."""


JSON_OUTPUT_MODELS = {
    "analyst": AnalystOutput,
    "planner": PlannerOutput,
    "coder": CoderOutput,
    "tester": TesterOutput,
    "reviewer": ReviewerOutput,
    "security reviewer": ReviewerOutput,  # same wire contract, security-only scope
    "environment": EnvironmentOutput,
    "hub": HubOutput,
    "router": RouterOutput,
}
ROLE_OUTPUT_MODELS = dict(JSON_OUTPUT_MODELS)


def register_output_model(role: str, model) -> None:
    """Đăng ký schema đầu ra cho role ngoài bộ lõi (ví dụ role của raac.pre_executor); không ghi đè role lõi."""
    key = role.lower()
    if key in JSON_OUTPUT_MODELS:
        raise ValueError(f"Cannot replace the output contract of core role {role!r}")
    ROLE_OUTPUT_MODELS[key] = model


def role_output_model(role: str):
    if not isinstance(role, str) or role.lower() not in ROLE_OUTPUT_MODELS:
        raise OutputFormatError("No Chain output contract registered for role")
    return ROLE_OUTPUT_MODELS[role.lower()]


def _embedded_json_objects(text: str) -> list[dict[str, Any]]:
    """Top-level JSON objects inside prose or fences, in order of appearance."""
    decoder, found, index = json.JSONDecoder(), [], 0
    while (start := text.find("{", index)) != -1:
        try:
            value, end = decoder.raw_decode(text, start)
        except ValueError:
            index = start + 1
            continue
        if isinstance(value, dict):
            found.append(value)
        index = end
    return found


def _recover_embedded(model, text: str):
    """Models sometimes narrate before the report. Accept the last JSON object that fully
    satisfies the role schema; prose alone, or an object that breaks the schema, stays an error."""
    for candidate in reversed(_embedded_json_objects(text)):
        try:
            return model.model_validate(candidate)
        except ValidationError:
            continue
    return None


def parse_role_output(role: str, output: str | dict[str, Any]):
    model = role_output_model(role)
    try:
        return (
            model.model_validate_json(output)
            if isinstance(output, str)
            else model.model_validate(output)
        )
    except (ValidationError, ValueError) as exc:
        if isinstance(output, str):
            recovered = _recover_embedded(model, output)
            if recovered is not None:
                return recovered
        if isinstance(exc, ValidationError):
            details = "; ".join(
                f"{'.'.join(map(str, error['loc'])) or '<root>'}: {error['msg']}"
                for error in exc.errors(include_input=False, include_url=False)
            )
        else:
            details = "output is not valid JSON"
        raise OutputFormatError(f"{role.lower()}: {details}") from exc


@dataclass(frozen=True)
class RoleHandoff:
    """Adapter-owned metadata is separate from untrusted model wire output."""

    output: dict[str, Any] | str
    runtime: dict[str, Any] = field(default_factory=dict)


def derive_ac_catalog(
    analysis: Any,
    fixed: list[Mapping[str, Any]] | None = None,
    task_artifact: Mapping[str, Any] | None = None,
) -> dict[str, str]:
    """Build `{ac_id: description}` preferring fixed criteria, then task artifact, then analysis."""
    if fixed:
        return {item["id"]: item["description"] for item in fixed}
    if isinstance(task_artifact, Mapping) and task_artifact.get("acceptance_criteria"):
        return {
            ac["id"]: (
                f"Given {ac.get('given', '')}, when {ac.get('when', '')}, then {ac.get('then', '')}"
                if "given" in ac
                else str(ac.get("description", ""))
            )
            for ac in task_artifact["acceptance_criteria"]
        }
    if isinstance(analysis, Mapping):
        criteria = analysis.get("acceptance_criteria")
        if isinstance(criteria, list):
            return {f"AC{idx}": str(item) for idx, item in enumerate(criteria, 1)}
    return {}


def planner_covers_criteria(plan: Any, ac_catalog: Mapping[str, str] | None) -> bool:
    """Enforce that Planner steps[].ac_ids cover ac_catalog when criteria exist."""
    if not ac_catalog:
        return True
    if not isinstance(plan, Mapping):
        return False
    steps = plan.get("steps")
    if not isinstance(steps, list):
        return False
    step_criteria = {
        ac
        for step in steps
        if isinstance(step, Mapping)
        for ac in (step.get("ac_ids") or ())
    }
    return step_criteria == set(ac_catalog)
