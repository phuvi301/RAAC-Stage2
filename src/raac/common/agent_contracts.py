"""Shared role wire contracts and trusted adapter handoffs."""

import json
from collections.abc import Mapping
from dataclasses import dataclass, field
from typing import Annotated, Any, Literal

from pydantic import (
    BaseModel,
    BeforeValidator,
    ConfigDict,
    Field,
    StringConstraints,
    ValidationError,
    model_validator,
)

Text = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1)]
OptionalText = Annotated[str, StringConstraints(strip_whitespace=True)]


class StructuredOutput(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid")


class AcceptanceCriterion(StructuredOutput):
    id: Text
    description: Text


def _clip(limit: int):
    """Shorten an over-long string instead of rejecting the whole role output."""
    def clip(value):
        if isinstance(value, str):
            value = value.strip()
            if len(value) > limit:
                return value[:limit - 1].rstrip() + "…"
        return value
    return clip


def Brief(limit: int):  # noqa: N802 -- type factory
    """Text whose schema shows `maxLength` to the model; longer values are clipped, never an invalid output.

    The Analyst spec is resent to later roles on every call, so its prose has a size budget."""
    return Annotated[Text, BeforeValidator(_clip(limit)), Field(json_schema_extra={"maxLength": limit})]


# Analyst spec budget (items per list, characters per entry); the schema shows it, validation clips to it.
ANALYST_LIMITS = {"code_context": 12, "conflicts": 6, "assumptions": 8}


class Assumption(StructuredOutput):
    """A reading the Analyst chose because the request leaves a behaviour undecided; nobody is asked during a run."""

    question: Brief(200)
    assumption: Brief(300)
    affects_behavior: bool = True


class CodeAnchor(StructuredOutput):
    """Repository file/symbol pointer surfaced by the Analyst."""

    path: Text
    symbol: str = ""
    note: Brief(240)


class AnalystOutput(StructuredOutput):
    code_context: list[CodeAnchor] = Field(default_factory=list,
                                           json_schema_extra={"maxItems": ANALYST_LIMITS["code_context"]})
    conflicts: list[Brief(300)] = Field(default_factory=list,
                                        json_schema_extra={"maxItems": ANALYST_LIMITS["conflicts"]})
    assumptions: list[Assumption] = Field(default_factory=list,
                                          json_schema_extra={"maxItems": ANALYST_LIMITS["assumptions"]})
    acceptance_criteria: list[Text] = Field(default_factory=list)
    constraints: list[Text] = Field(default_factory=list)

    @model_validator(mode="before")
    @classmethod
    def keep_within_budget(cls, data):
        """Keep the first entries of an over-long list; assumptions that change behaviour are kept first."""
        if not isinstance(data, dict):
            return data
        data = dict(data)
        assumptions = data.get("assumptions")
        if isinstance(assumptions, list) and len(assumptions) > ANALYST_LIMITS["assumptions"]:
            data["assumptions"] = sorted(assumptions, key=lambda item: isinstance(item, dict)
                                         and item.get("affects_behavior", True) is False)
        for key, limit in ANALYST_LIMITS.items():
            if isinstance(data.get(key), list):
                data[key] = data[key][:limit]
        return data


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


class StdoutTestCounts(StructuredOutput):
    """Counts the Tester read from the real output of its last suite run (used when no report was parsed)."""

    tests_run: int = Field(ge=0)
    failed: int = Field(default=0, ge=0)
    skipped: int = Field(default=0, ge=0)


class TesterOutput(StructuredOutput):
    __test__ = False
    covered_ac_ids: list[Text] = Field(default_factory=list)
    failure_scope: Literal["product", "generated_test", "test_harness", "none"] = "none"
    notes: list[Text] = Field(default_factory=list)
    stdout_counts: StdoutTestCounts | None = None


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


# L4 team formation. Existing roles keep one fixed member id; a new role is a template plus a brief.
CORE_MEMBER_IDS: dict[str, str] = {
    "Analyst": "analyst", "Planner": "planner", "Coder": "coder", "Tester": "tester",
    "Security Reviewer": "security_reviewer", "Reviewer": "reviewer",
}
TEAM_STAGE: dict[str, int] = {
    "Analyst": 0, "Planner": 0, "Advisor": 0, "Coder": 1, "Tester": 2,
    "Security Reviewer": 3, "Specialist Reviewer": 3, "Reviewer": 4,
}


class RoleBrief(StructuredOutput):
    """Specialization the Team Lead writes for a new role; tools, output and limits stay with the template."""

    title: Annotated[Text, StringConstraints(max_length=60)]
    mission: Annotated[Text, StringConstraints(max_length=400)]
    guidance: Annotated[Text, StringConstraints(max_length=1500)]
    gap: Annotated[Text, StringConstraints(max_length=400)]


class TeamMember(StructuredOutput):
    id: Annotated[str, StringConstraints(pattern=r"^[a-z][a-z0-9_]{1,39}$")]
    role: Literal["Analyst", "Planner", "Advisor", "Coder", "Tester",
                  "Security Reviewer", "Specialist Reviewer", "Reviewer"]
    brief: RoleBrief | None = None


class TeamLeadOutput(StructuredOutput):
    """The whole desired team plus who runs this round. Rules that need run state live in l4_team_policy."""

    action: Literal["run", "stop"]
    team: list[TeamMember] = Field(default_factory=list)
    order: list[str] = Field(default_factory=list)
    reason: Text
    evidence: list[Text] = Field(default_factory=list)

    @model_validator(mode="after")
    def valid_team(self):
        if self.action == "stop":
            if self.team or self.order:
                raise ValueError("action 'stop' requires an empty team and order")
            return self
        problems = [*self._member_problems(), *self._order_problems()]
        if problems:
            raise ValueError("; ".join(problems))
        return self

    def _member_problems(self):
        ids = [member.id for member in self.team]
        if len(set(ids)) != len(ids):
            yield "duplicate member ids in team"
        for role in ("Coder", "Tester", "Reviewer"):
            if sum(member.role == role for member in self.team) != 1:
                yield f"team needs exactly one {role}"
        for member in self.team:
            core_id = CORE_MEMBER_IDS.get(member.role)
            if member.brief is None:
                if core_id is None:
                    yield f"member '{member.id}' ({member.role}) needs a brief"
                elif member.id != core_id:
                    yield f"{member.role} without a brief must use id '{core_id}'"
            elif core_id is not None and member.role != "Coder":
                yield f"member '{member.id}' ({member.role}) cannot have a brief"
            elif member.id in CORE_MEMBER_IDS.values():
                yield f"id '{member.id}' is reserved for the existing role; give the new role its own id"

    def _order_problems(self):
        members = {member.id: member for member in self.team}
        if unknown := [item for item in self.order if item not in members]:
            yield f"order contains ids not in team: {unknown}"
        if len(set(self.order)) != len(self.order):
            yield "order repeats a member"
        for member in self.team:
            if TEAM_STAGE[member.role] >= 1 and member.id not in self.order:
                yield f"order must include '{member.id}' ({member.role})"
        roles = [members[item].role for item in self.order if item in members]
        stages = [TEAM_STAGE[role] for role in roles]
        if stages != sorted(stages):
            yield ("order breaks the stage order: Analyst/Planner/Advisor, then Coder, Tester, "
                   "Security/Specialist Reviewers, Reviewer")
        if "Analyst" in roles and "Planner" in roles and roles.index("Analyst") > roles.index("Planner"):
            yield "order must run the Analyst before Planner"


class AdviceItem(StructuredOutput):
    point: Text
    evidence: Text


class AdvisorOutput(StructuredOutput):
    summary: Text
    advice: list[AdviceItem] = Field(default_factory=list, max_length=8)


class SpecialistReviewOutput(ReviewerOutput):
    @model_validator(mode="after")
    def located_blockers(self):
        if any(comment.severity == "blocker" and not comment.file for comment in self.comments):
            raise ValueError("every blocker comment must name its file")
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
    "hub": HubOutput,
    "router": RouterOutput,
    "team lead": TeamLeadOutput,
    "advisor": AdvisorOutput,
    "specialist reviewer": SpecialistReviewOutput,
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
