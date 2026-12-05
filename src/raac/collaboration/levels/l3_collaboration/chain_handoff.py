"""Chain-owned input selection. Runtime adapters and Layer 2 never choose role visibility."""

from copy import deepcopy
import re

from raac.common.report_context import clip_text, compact_environment_report, compact_test_report

# Tiêu đề mục hợp đồng toàn cục trong requirement do orchestration dựng (raac.orchestration.context). Mục này được cắt
# ra gửi thẳng cho các role không nhận requirement, để DM/API/CON không phụ thuộc việc Analyst có chép lại hay không.
IMMUTABLE_CONTRACT_HEADING = "## Immutable Global Contract (READ-ONLY)"
IMMUTABLE_CONTRACT_HEADINGS = (
    IMMUTABLE_CONTRACT_HEADING,
    "## Hợp đồng toàn cục (IMMUTABLE, chỉ đọc)",
)
CONTRACT_ROLES = {"Planner", "Coder", "Tester", "Reviewer"}

SPEC_KEEP = {
    "Coder": ("product_goal", "non_functional_requirements", "out_of_scope", "assumptions", "open_questions"),
    "Tester": ("product_goal", "functional_requirements", "user_flows", "non_functional_requirements",
               "interface_contracts", "out_of_scope", "assumptions", "open_questions"),
}
SPEC_NOTE = {
    "Coder": "acceptance_criteria are verbatim in artifacts.ac_catalog; interface_contracts, user flows and "
             "functional requirements are turned into artifacts.plan (steps, interface_contracts). The full spec "
             "remains in the run artifact.",
    "Tester": "acceptance_criteria are verbatim in artifacts.ac_catalog. The full spec remains in the run artifact.",
}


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
    """Tester chạy lại: chỉ test đã sinh và các ca fail/blocker của vòng trước, thay cho cả transcript."""
    if not isinstance(report, dict):
        return None
    failed = [{"test": clip_text(str(item.get("test", "")), 300), "status": item.get("status"),
               "details": clip_text(str(item.get("details", "")), 400)}
              for item in report.get("results") or [] if isinstance(item, dict)
              and item.get("status") in {"failed", "error"}][:10]
    return {key: value for key, value in {
        "status": report.get("status"), "verdict": report.get("verdict"),
        "generated_tests": report.get("generated_tests"),
        "covered_ac_ids": report.get("covered_ac_ids"),
        "failed_results": failed,
        "failed_runtime_checks": [item for item in report.get("runtime_test_results") or []
                                  if isinstance(item, dict) and item.get("status") in {"failed", "error"}][:10],
        "blocking_issues": report.get("blocking_issues"),
    }.items() if value not in (None, [], "")}


def _select_task_input(request, *, role=None):
    """Send raw chat only to Environment/Analyst/Reviewer, as a Chain handoff rule."""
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


def prepare_role_request(request: dict, *, role: str, keep_requirement: bool = False) -> dict:
    """Select the Chain handoff before the runner receives it, independent of compaction.

    ``keep_requirement`` is for callers whose role has no spec to fall back on.
    """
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
        if isinstance(artifacts.get("test_report"), dict):
            artifacts["test_report"] = compact_test_report(artifacts["test_report"])
        # Runtime is shared once at the top level, not copied in artifacts.
        if artifacts.get("environment_report") == result.get("environment_report"):
            artifacts.pop("environment_report", None)
    if isinstance(result.get("environment_report"), dict):
        result["environment_report"] = compact_environment_report(result["environment_report"])
    if isinstance(incoming, dict):
        for key, value in incoming.items():
            if key.endswith("_ref") and value == "artifacts.environment_report" and "environment_report" not in artifacts:
                incoming[key] = "environment_report"
    # Coder/Tester: spec gửi lại mỗi lượt gọi nên chỉ giữ phần chưa có ở chỗ khác. AC đã có nguyên văn trong
    # ac_catalog; Coder có interface_contracts trong plan và các bước của plan thay cho FR/user flow.
    spec = artifacts.get("spec") if isinstance(artifacts, dict) else None
    if isinstance(spec, dict) and role in SPEC_KEEP and isinstance(artifacts.get("ac_catalog"), dict):
        kept = {key: deepcopy(value) for key, value in spec.items() if key in SPEC_KEEP[role]}
        kept["omitted"] = SPEC_NOTE[role]
        artifacts["spec"] = kept
    # Resolve duplicate incoming payloads first, so they cannot reintroduce a
    # full plan after filtering. The generated references still resolve here.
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
    return result

