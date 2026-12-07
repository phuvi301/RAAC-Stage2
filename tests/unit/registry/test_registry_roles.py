"""Canonical role prompts and fixture outputs share the current wire contract; no LLM is called."""

import json
from pathlib import Path

import pytest

from raac.registry import (
    REQUIRED_CORE_ROLES,
    OutputFormat,
    OutputFormatError,
    load_registry,
    parse_role_output,
    render_prompt,
)

ROOT = Path(__file__).resolve().parents[3]
TASK = json.loads((ROOT / "tests" / "fixtures" / "sample_task.json").read_text(encoding="utf-8"))


@pytest.fixture(scope="module")
def registry():
    return load_registry(ROOT / "registry")


def user_message(task):
    return f"Repository: {task['repo']}\n\nIssue:\n{task['issue']}"


OUTPUTS = {
    "analyst": json.dumps({
        "code_context": [{"path": "app.py", "symbol": "VALUE", "note": "Fix target behavior"}],
        "conflicts": [],
        "assumptions": [],
        "acceptance_criteria": ["Behavior is correct"],
        "constraints": [],
    }),
    "planner": json.dumps({
        "steps": [{"id": 1, "description": "Fix behavior", "files": ["app.py"], "ac_ids": ["AC1"]}],
        "interface_contracts": {},
    }),
    "coder": json.dumps({"summary": "Updated app.py", "blockers": []}),
    "tester": json.dumps({"covered_ac_ids": ["AC1"], "failure_scope": "none", "notes": []}),
    "reviewer": json.dumps({
        "decision": "approve",
        "summary": "Reviewed",
        "comments": [],
        "covered_ac_ids": ["AC1"],
    }),
}


@pytest.mark.parametrize("role_id", REQUIRED_CORE_ROLES)
def test_prompt_and_fixture_output_share_contract(registry, role_id):
    role = registry.get_role(role_id)
    parsed = parse_role_output(role, OUTPUTS[role_id])
    loaded = registry.get(role_id)
    assert loaded.spec is role
    assert loaded.system_prompt == render_prompt(registry, role_id)
    assert parsed
    assert role.output_format is OutputFormat.JSON
    assert hasattr(parsed, "model_dump")


@pytest.mark.parametrize("role_id", REQUIRED_CORE_ROLES)
def test_malformed_answer_is_rejected_for_every_role(registry, role_id):
    role = registry.get_role(role_id)
    with pytest.raises(OutputFormatError):
        parse_role_output(role, "I fixed it, here is my explanation.")


@pytest.mark.parametrize("role_id", REQUIRED_CORE_ROLES)
def test_prompt_is_english_and_the_framework_states_the_output_contract(registry, role_id):
    # The role prompt carries the role's job and rules; inputs and outputs are defined by the framework:
    # the request brings output_format/output_schema and the hydrator adds the instruction to follow them.
    from raac.harness.layer2_core.prompt_hydrator import hydrate_messages
    prompt = render_prompt(registry, role_id)
    assert registry.get_role(role_id).role in prompt
    assert prompt.isascii()  # English only; no stray Vietnamese
    assert len(prompt) <= 2200
    system = hydrate_messages(registry.get(role_id), {"requirement": "x"})[0]["content"]
    assert "Follow output_format and output_schema" in system
    assert "one JSON object matching output_schema" in system


# keys the prompt documents must be exactly the keys the validator accepts
JSON_KEYS = {
    "analyst": ["code_context", "conflicts", "assumptions", "acceptance_criteria", "constraints"],
    "planner": ["steps", "files", "ac_ids", "interface_contracts"],
    "coder": ["summary", "blockers"],
    "tester": ["covered_ac_ids", "failure_scope", "notes"],
    "reviewer": ["decision", "summary", "comments", "severity", "message", "covered_ac_ids"],
}


@pytest.mark.parametrize("role_id", JSON_KEYS)
def test_output_schema_documents_every_output_key(registry, role_id):
    import json
    from raac.common.agent_contracts import role_output_model
    schema = json.dumps(role_output_model(role_id).model_json_schema())
    for key in JSON_KEYS[role_id]:
        assert f'"{key}"' in schema, f"{role_id} output schema does not define '{key}'"


def test_permissions_match_current_mas_roles(registry):
    can_run = sorted(role.id for role in registry.roles.values() if "run_tests" in role.tools)
    assert can_run == ["coder", "tester"]
    for role_id in ("analyst", "planner", "reviewer"):
        role = registry.get_role(role_id)
        assert len(role.tools) == 3
        assert all(registry.tools[name].read_only for name in role.tools)
    for role_id in ("coder", "tester"):
        assert len(registry.get_role(role_id).tools) == 8
    removed = {"read_files", "run_commands", "apply_patch", "update_memory", "read_tool_result"}
    for role_id in REQUIRED_CORE_ROLES:
        assert not (removed & set(registry.get_role(role_id).tools)), role_id
