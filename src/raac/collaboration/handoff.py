"""Shared collaboration role handoff selection.

Runtime adapters never choose role visibility; all collaboration levels call these
functions so every role receives consistent, deduplicated inputs.
"""

from copy import deepcopy
import re

# Tiêu đề mục hợp đồng toàn cục trong requirement do orchestration dựng (raac.orchestration.context). Mục này được cắt
# ra gửi thẳng cho các role không nhận requirement, để DM/API/CON không phụ thuộc việc Analyst có chép lại hay không.
IMMUTABLE_CONTRACT_HEADING = "## Immutable Global Contract (READ-ONLY)"
IMMUTABLE_CONTRACT_HEADINGS = (
    IMMUTABLE_CONTRACT_HEADING,
    "## Hợp đồng toàn cục (IMMUTABLE, chỉ đọc)",
)
CONTRACT_ROLES = {"Planner", "Coder", "Tester", "Reviewer"}


def extract_immutable_contract(requirement) -> str | None:
    """Mục hợp đồng toàn cục (tới tiêu đề `# ` hoặc `## ` kế tiếp) trong requirement markdown, None nếu không có."""
    if not isinstance(requirement, str):
        return None
    for heading in IMMUTABLE_CONTRACT_HEADINGS:
        start = requirement.find(heading)
        if start >= 0:
            body_start = start + len(heading)
            next_heading = re.search(r"\n#{1,2} ", requirement[body_start:])
            end = body_start + next_heading.start() if next_heading else None
            return requirement[start:end].strip()
    return None


def previous_test_summary(report) -> dict | None:
    """Tester chạy lại: chỉ test đã sinh và các ca fail/ghi chú của vòng trước, thay cho cả transcript."""
    if not isinstance(report, dict):
        return None
    failed = [{"test": str(item.get("test", "")), "status": item.get("status"),
               "details": str(item.get("details", ""))}
              for item in report.get("results") or [] if isinstance(item, dict)
              and item.get("status") in {"failed", "error"}][:10]
    return {key: value for key, value in {
        "status": report.get("status"),
        "verdict": report.get("verdict"),
        "generated_tests": report.get("generated_tests"),
        "failed_results": failed,
        "notes": report.get("notes") or report.get("blocking_issues"),
    }.items() if value not in (None, [], "")}


def _select_task_input(request, *, role=None):
    """Send raw chat only to Environment/Analyst/Reviewer, as a collaboration handoff rule."""
    result = deepcopy(request)
    if role not in {"Planner", "Coder", "Tester", "Hub"}:
        return result
    requirement = result.pop("requirement", None)
    incoming = result.get("incoming_message")
    artifacts = result.get("artifacts")
    has_spec = isinstance(artifacts, dict) and isinstance(artifacts.get("spec"), dict)
    if isinstance(incoming, dict):
        for key, value in list(incoming.items()):
            # Remove known handoff copies and keep references resolvable.
            if key == "requirement" or (key == "content" and requirement is not None and value == requirement):
                del incoming[key]
                if has_spec:
                    incoming[key + "_ref"] = "artifacts.spec"
            elif key.endswith("_ref") and value == "requirement":
                if has_spec:
                    incoming[key] = "artifacts.spec"
                else:
                    del incoming[key]
    return result


def _rewrite_task_incoming(incoming, requirement) -> None:
    """Replace raw requirement copies/refs in incoming_message with artifacts.task."""
    if not isinstance(incoming, dict):
        return
    for key, value in list(incoming.items()):
        if key == "requirement" or (key == "content" and requirement is not None and value == requirement):
            del incoming[key]
            incoming[key + "_ref"] = "artifacts.task"
        elif key.endswith("_ref") and value == "requirement":
            incoming[key] = "artifacts.task"


# Roles after the Planner work from the plan: the Analyst's file anchors and the conflicts the plan already resolved
# are Planner input only. Coder and Tester keep only assumptions that change behaviour (their test oracle); the
# Reviewer keeps every assumption to check the readings against the patch.
SPEC_AFTER_PLAN_DROPPED = ("code_context", "conflicts")
SPEC_PROJECTED_ROLES = frozenset({"Coder", "Tester", "Reviewer", "Security Reviewer"})


def project_spec(spec: dict, role: str, *, has_plan: bool) -> dict:
    """The part of the Analyst spec a role uses; Analyst and Planner (and runs without a plan) keep all of it."""
    if role not in SPEC_PROJECTED_ROLES or not has_plan:
        return spec
    view = {key: value for key, value in spec.items() if key not in SPEC_AFTER_PLAN_DROPPED}
    assumptions = view.get("assumptions")
    if role in {"Coder", "Tester"} and isinstance(assumptions, list):
        view["assumptions"] = [item for item in assumptions
                               if not isinstance(item, dict) or item.get("affects_behavior", True) is not False]
    return view


def prepare_role_request(request: dict, *, role: str, keep_requirement: bool = False) -> dict:
    """Select the role handoff before the runner receives it; reports are passed through unclipped.

    ``keep_requirement`` is for callers whose role has no spec to fall back on.
    """
    raw_artifacts = request.get("artifacts")
    has_task_artifact = isinstance(raw_artifacts, dict) and isinstance(raw_artifacts.get("task"), dict)
    if has_task_artifact:
        result = deepcopy(request)
        requirement = result.pop("requirement", None)
        # The work item's task_artifact is the same object as artifacts.task; send it once.
        result.pop("task_artifact", None)
        incoming = result.get("incoming_message")
        artifacts = result.get("artifacts", {})
        _rewrite_task_incoming(incoming, requirement)
        task_ac_ids = {
            item["id"]
            for item in (artifacts["task"].get("acceptance_criteria") or [])
            if isinstance(item, dict) and item.get("id")
        }
        ac_catalog = artifacts.get("ac_catalog")
        if task_ac_ids and (not isinstance(ac_catalog, dict) or set(ac_catalog).issubset(task_ac_ids)):
            artifacts.pop("ac_catalog", None)
    else:
        result = deepcopy(request) if keep_requirement else _select_task_input(request, role=role)
        incoming = result.get("incoming_message")
        artifacts = result.get("artifacts", {})
        contract = extract_immutable_contract(request.get("requirement"))
        if contract and role in CONTRACT_ROLES and isinstance(artifacts, dict):
            artifacts["immutable_contract"] = contract
            if role == "Reviewer" and not keep_requirement and isinstance(artifacts.get("spec"), dict):
                # Reviewer đối chiếu với spec + AC + hợp đồng; không gửi lại cả requirement.
                result.pop("requirement", None)
    if isinstance(incoming, dict):
        for key, value in list(incoming.items()):
            if key == "from":
                continue
            reference = None
            if key in result and key != "incoming_message" and value == result[key]:
                reference = key
            elif isinstance(artifacts, dict):
                reference = next(("artifacts." + name for name, item in artifacts.items()
                                  if value == item), None)
            if reference is not None:
                del incoming[key]
                incoming[key + "_ref"] = reference
    if isinstance(artifacts, dict):
        # Runtime is shared once at the top level, not copied in artifacts.
        if artifacts.get("environment_report") == result.get("environment_report"):
            artifacts.pop("environment_report", None)
    if isinstance(incoming, dict):
        for key, value in incoming.items():
            if key.endswith("_ref") and value == "artifacts.environment_report" and "environment_report" not in artifacts:
                incoming[key] = "environment_report"
    # Resolve duplicate incoming payloads first, so they cannot reintroduce a
    # full plan after filtering. The generated references still resolve here.
    if isinstance(artifacts, dict) and isinstance(artifacts.get("spec"), dict):
        artifacts["spec"] = project_spec(artifacts["spec"], role, has_plan=isinstance(artifacts.get("plan"), dict))
    plan = artifacts.get("plan") if isinstance(artifacts, dict) else None
    if isinstance(plan, dict) and role == "Tester":
        # Independent oracles come from the Analyst's spec/AC, not implementation.
        contracts = deepcopy(plan.get("interface_contracts", {}))
        same = isinstance(artifacts.get("spec"), dict) and artifacts["spec"].get("interface_contracts") == contracts
        artifacts["plan"] = ({"interface_contracts_ref": "artifacts.spec.interface_contracts"} if same
                             else {"interface_contracts": contracts})
    elif isinstance(plan, dict) and role == "Reviewer":
        steps = plan.get("steps")
        if isinstance(steps, list) and steps and all(isinstance(step, dict) for step in steps):
            artifacts["plan"] = {
                "decisions": [{key: deepcopy(step[key]) for key in
                               (("id", "description", "files", "depends_on", "ac_ids") if "description" in step
                                else ("ac_ids", "target", "approach", "complexity", "risks")) if key in step}
                              for step in steps],
                "interface_contracts": deepcopy(plan.get("interface_contracts", {})),
            }
        # Legacy recorded plans lack structured decisions; retain their prose
        # for offline inspection rather than guessing which text is safe to drop.
    # Tester needs current implementation, not a full diff repeated every turn.
    # Coder retries can likewise inspect saved files. Reviewer keeps the full diff.
    # Only substitute when Chain state contains observed changed paths from the Coder.
    patch_key = "patch" if role == "Tester" else "previous_patch" if role == "Coder" else None
    changes = result.get("repository_changes")
    if (patch_key and changes and isinstance(artifacts, dict)
            and isinstance(artifacts.get(patch_key), str) and len(artifacts[patch_key]) > 2000):
        patch = artifacts.pop(patch_key)
        context_key = patch_key + "_context"
        artifacts[context_key] = {"chars": len(patch), "changed_files_ref": "repository_changes",
            "note": "Read the indicated current files to inspect implementation; deleted files are marked. The full diff remains in the run artifact."}
        if isinstance(incoming, dict):
            for key, value in incoming.items():
                if key.endswith("_ref") and value == "artifacts." + patch_key:
                    incoming[key] = "artifacts." + context_key
    if has_task_artifact:
        _drop_task_duplicates(result, artifacts["task"], incoming)
    return result


def _drop_task_duplicates(result: dict, task: dict, incoming) -> None:
    """Send what artifacts.task already holds once (result is a deep copy; state is untouched).

    - Top-level `acceptance_criteria` is the task's structured criteria flattened to text.
    - `target_paths` equals `existing_target_files` + `missing_target_paths` when every target is a concrete
      path; a directory/glob target or a capped file listing keeps it, so the declared scope is never lost.
    """
    if task.get("acceptance_criteria"):
        result.pop("acceptance_criteria", None)
        if isinstance(incoming, dict) and incoming.get("acceptance_criteria_ref") == "acceptance_criteria":
            incoming["acceptance_criteria_ref"] = "artifacts.task.acceptance_criteria"
    targets, existing, missing = (task.get(key) for key in
                                  ("target_paths", "existing_target_files", "missing_target_paths"))
    if (isinstance(targets, list) and isinstance(existing, list) and isinstance(missing, list)
            and set(map(str, targets)) == {*map(str, existing), *map(str, missing)}):
        del task["target_paths"]
