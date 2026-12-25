import re
import shutil
from pathlib import Path

import pytest
import yaml

from raac.registry import (
    REQUIRED_CORE_ROLES,
    RegistryError,
    RoleGroup,
    load_registry,
    read_registry_version,
    render_prompt,
    stamp_record,
)

REPO_ROOT = Path(__file__).resolve().parents[3]
REAL_REGISTRY = REPO_ROOT / "registry"


@pytest.fixture
def reg_dir(tmp_path):
    """A writable copy of the real registry."""
    dest = tmp_path / "registry"
    shutil.copytree(REAL_REGISTRY, dest)
    return dest


def test_real_registry_loads():
    registry = load_registry(REAL_REGISTRY)
    assert set(REQUIRED_CORE_ROLES) <= set(registry.roles)
    assert {r.id for r in registry.roles_in_group(RoleGroup.CORE)} == (
        set(REQUIRED_CORE_ROLES) | {"hub", "router", "security_reviewer"}
    )
    assert {r.id for r in registry.roles_in_group(RoleGroup.EXTENDED)} == {"team_lead", "advisor", "specialist_reviewer"}
    assert registry.version == read_registry_version(REAL_REGISTRY) == "0.28.2"


def test_every_role_uses_only_catalog_tools_and_has_prompt():
    registry = load_registry(REAL_REGISTRY)
    for role in registry.roles.values():
        assert all(t in registry.tools for t in role.tools)
        assert registry.prompts[role.id].strip()
        assert role.model.ref == "default"
        assert role.cost_weight == 1.0


def test_unknown_role_gives_clear_error():
    with pytest.raises(KeyError, match="unknown role 'nope'"):
        load_registry(REAL_REGISTRY).get_role("nope")


def test_missing_registry_dir(tmp_path):
    with pytest.raises(RegistryError, match="registry directory not found"):
        load_registry(tmp_path / "nothing")


def test_missing_field_names_file_and_field(reg_dir):
    path = reg_dir / "roles" / "core" / "coder.yaml"
    data = yaml.safe_load(path.read_text())
    del data["max_llm_calls"]
    path.write_text(yaml.safe_dump(data))
    with pytest.raises(RegistryError) as exc:
        load_registry(reg_dir)
    msg = str(exc.value)
    assert "coder.yaml" in msg and "missing required field 'max_llm_calls'" in msg


def test_unknown_yaml_key_is_reported(reg_dir):
    path = reg_dir / "roles" / "core" / "coder.yaml"
    path.write_text(path.read_text() + "temprature: 0.2\n")
    with pytest.raises(RegistryError, match="unknown field 'temprature'"):
        load_registry(reg_dir)


def test_unknown_tool_is_reported(reg_dir):
    path = reg_dir / "roles" / "core" / "coder.yaml"
    data = yaml.safe_load(path.read_text())
    data["tools"].append("launch_missiles")
    path.write_text(yaml.safe_dump(data))
    with pytest.raises(RegistryError, match="unknown tools \\['launch_missiles'\\]"):
        load_registry(reg_dir)


def test_missing_prompt_file_is_reported(reg_dir):
    (reg_dir / "prompts" / "tester.md").unlink()
    with pytest.raises(RegistryError, match="tester.md not found"):
        load_registry(reg_dir)


def test_group_must_match_directory(reg_dir):
    path = reg_dir / "roles" / "core" / "reviewer.yaml"
    path.write_text(path.read_text().replace("group: core", "group: extended"))
    with pytest.raises(RegistryError, match="file is under roles/core/"):
        load_registry(reg_dir)


def test_file_name_must_match_id(reg_dir):
    (reg_dir / "roles" / "core" / "planner.yaml").rename(reg_dir / "roles" / "core" / "plan.yaml")
    with pytest.raises(RegistryError, match="file name must match id 'planner'"):
        load_registry(reg_dir)


def test_missing_core_role_is_reported(reg_dir):
    (reg_dir / "roles" / "core" / "analyst.yaml").unlink()
    with pytest.raises(RegistryError, match="missing core roles: analyst"):
        load_registry(reg_dir)
    # allowed when explicitly not required (e.g. loader tests with partial registries)
    assert "analyst" not in load_registry(reg_dir, require_core=False).roles


def test_all_problems_reported_together(reg_dir):
    (reg_dir / "prompts" / "tester.md").unlink()
    (reg_dir / "prompts" / "coder.md").unlink()
    with pytest.raises(RegistryError) as exc:
        load_registry(reg_dir)
    assert "tester.md" in str(exc.value) and "coder.md" in str(exc.value)


def test_invalid_yaml(reg_dir):
    (reg_dir / "roles" / "core" / "coder.yaml").write_text("id: [unclosed\n")
    with pytest.raises(RegistryError, match="invalid YAML"):
        load_registry(reg_dir)


def test_render_prompt_substitutes_known_variables_only(reg_dir):
    (reg_dir / "prompts" / "coder.md").write_text("Language: ${lang}. Keep ${other}.")
    registry = load_registry(reg_dir)
    assert render_prompt(registry, "coder", lang="Python") == "Language: Python. Keep ${other}."


# ---------------------------------------------------------------- version stamping
def test_version_file_exists_and_is_semver():
    assert re.fullmatch(r"\d+\.\d+\.\d+", read_registry_version(REAL_REGISTRY))


def test_bad_or_missing_version(reg_dir):
    (reg_dir / "VERSION").write_text("latest\n")
    with pytest.raises(RegistryError, match="not a valid version"):
        read_registry_version(reg_dir)
    (reg_dir / "VERSION").unlink()
    with pytest.raises(RegistryError, match="file not found"):
        read_registry_version(reg_dir)
    with pytest.raises(RegistryError):
        load_registry(reg_dir)


def test_stamp_record_adds_version_without_mutating_input(reg_dir):
    record = {"task_id": "t1", "level": "L1"}
    stamped = stamp_record(record, reg_dir)
    assert stamped == {"task_id": "t1", "level": "L1", "registry_version": read_registry_version(reg_dir)}
    assert "registry_version" not in record


def test_stamp_record_follows_version_file(reg_dir):
    (reg_dir / "VERSION").write_text("0.2.0\n")
    assert stamp_record({}, reg_dir)["registry_version"] == "0.2.0"


def test_stamp_record_rejects_mixed_versions(reg_dir):
    version = read_registry_version(reg_dir)
    with pytest.raises(RegistryError, match="already has registry_version='0.0.9'"):
        stamp_record({"registry_version": "0.0.9"}, reg_dir)
    assert stamp_record({"registry_version": version}, reg_dir)["registry_version"] == version


FORBIDDEN_PROMPT_TOKENS = (
    "read_files",
    "run_commands",
    "apply_patch",
    "update_memory",
    "read_tool_result",
    "product_goal",
    "user_flows",
    "test_strategy",
    "STEP |",
    "acceptance_results",
    "runtime_test_results",
    "completion_status",
    "blocking_failures",
)
FORBIDDEN_WORD_TOKENS = ("stop", "category")


def test_tester_prompt_covers_review_feedback_on_retest():
    prompt = load_registry(REAL_REGISTRY).get("Tester").system_prompt
    assert "`review_reports`" in prompt and "`coder_report`" in prompt
    assert "the Coder cannot edit tests" in prompt


def test_core_roles_match_v026_caps_allowlists_and_concise_prompts():
    registry = load_registry(REAL_REGISTRY)
    expected_versions = {
        "analyst": "chain-v14",
        "planner": "chain-v14",
        "coder": "chain-v23",
        "tester": "chain-v23",
        "reviewer": "chain-v15",
    }
    expected_calls = {"analyst": 6, "planner": 6, "coder": 25, "tester": 15, "reviewer": 8}
    read_only_tools = {"list_files", "read_file", "search_repo", "outline", "read_symbol"}
    dev_tools = read_only_tools | {"edit_file", "replace_text", "delete_file", "run_command", "run_tests"}
    expected_tools = {
        "analyst": read_only_tools,
        "planner": read_only_tools,
        "coder": dev_tools,
        "tester": dev_tools,
        "reviewer": read_only_tools,
    }

    for role_id in REQUIRED_CORE_ROLES:
        spec = registry.get_role(role_id)
        prompt = registry.prompts[role_id]
        assert spec.prompt_version == expected_versions[role_id], role_id
        assert spec.max_llm_calls == expected_calls[role_id], role_id
        assert set(spec.tools) == expected_tools[role_id], role_id
        assert len(spec.tools) == len(expected_tools[role_id]), role_id
        assert spec.model.ref == "default", role_id
        assert spec.cost_weight == 1.0, role_id
        for token in FORBIDDEN_PROMPT_TOKENS:
            assert token not in prompt, (role_id, token)
        for word in FORBIDDEN_WORD_TOKENS:
            assert not re.search(rf"\b{word}\b", prompt), (role_id, word)

    assert "covered_ac_ids" not in registry.prompts["planner"]
    assert "artifacts.task" in registry.prompts["analyst"]
    assert "acceptance_criteria" in registry.prompts["analyst"]
    assert "interface_contracts" in registry.prompts["planner"]
    assert "global_contract" in registry.prompts["planner"]
    assert "blockers" in registry.prompts["coder"]
    assert "failure_scope" in registry.prompts["tester"]
    for role_id in ("coder", "tester"):  # L2 may route without a Planner
        assert "When `artifacts.plan` is absent" in registry.prompts[role_id], role_id
    assert registry.get_role("router").prompt_version == "l2-router-v3"
    assert "required_by_profile" in registry.prompts["router"]
    assert "Security Reviewer" in registry.prompts["router"]
    assert "run_tests" in registry.prompts["tester"]
    assert "ASSUMPTION:" in registry.prompts["reviewer"]
    assert "covered_ac_ids" in registry.prompts["reviewer"]


def test_coder_tool_declarations_fit_footprint_budget():
    import json
    from raac.harness.layer3_execution.local_executor import LocalExecutionPolicy, LocalExecutor
    from raac.harness.layer3_execution.tool_orchestrator import ToolOrchestrator

    class _StubWorkspace:
        executor = LocalExecutor(LocalExecutionPolicy())

    registry = load_registry(REAL_REGISTRY)
    tools = ToolOrchestrator(_StubWorkspace())
    # Declarations are sent as-is (no schema-title compaction); 4167 chars at registry 0.27.8,
    # 4980 with outline/read_symbol (2026-12-16).
    decls = tools.declarations(registry.get("Coder"))
    serialized = json.dumps(decls, ensure_ascii=False, separators=(",", ":"))
    assert len(decls) == 10
    assert len(serialized) <= 5200, len(serialized)


def test_pre_executor_sa_and_pm_prompts_separate_frontend_and_backend():
    registry = load_registry(REAL_REGISTRY)
    assert registry.get_role("solution_architect").prompt_version == "pre-executor-v15"
    assert registry.get_role("project_manager").prompt_version == "pre-executor-v13"

    sa_prompt = " ".join(registry.prompts["solution_architect"].split())
    assert "Separate frontend UI and backend system packages" in sa_prompt
    assert "two separate top-level packages/directories" in sa_prompt
    assert "never combine backend and frontend files in the same `MOD-n`" in sa_prompt
    assert "External provider selection & integration specification" in sa_prompt
    assert "concrete external provider/service" in sa_prompt
    assert "`external_integrations`" in sa_prompt
    # Docker Compose is a delivery package only: tests and commands stay host-native.
    assert "Docker Compose delivery package" in sa_prompt
    assert "`docker compose up --build`" in sa_prompt
    assert "automated tests never build images" in sa_prompt

    pm_prompt = " ".join(registry.prompts["project_manager"].split())
    assert "Separate backend and frontend tasks" in pm_prompt
    assert "never mix backend implementation and frontend UI implementation in the same task" in pm_prompt
    assert "Pair each frontend task with its corresponding backend task(s)" in pm_prompt
    # Fewer, larger tasks: no 4–8 AC anchor, no forced 1-to-1 frontend/backend mirroring, tiny tasks are merged.
    assert "4–8" not in pm_prompt
    assert "prefer fewer, larger tasks" in pm_prompt
    assert "one frontend task may cover the UI of several backend tasks" in pm_prompt
    assert "merge a task with only one or two automated ACs" in pm_prompt
    assert "every `automated` AC belongs to **exactly one** task" in pm_prompt
    assert "never assign a server-algorithm AC to a frontend-only task" in pm_prompt
    assert "shared API/HTTP client" in pm_prompt
    assert "`PATCH`, `PUT`, `DELETE`" in pm_prompt
    assert "shared API client paths in subsequent frontend tasks' `target_paths`" in pm_prompt


def test_pre_executor_clarifier_and_ba_restored_without_assumptions():
    registry = load_registry(REAL_REGISTRY)
    assert registry.get_role("clarifier").prompt_version == "pre-executor-v8"
    assert registry.get_role("business_analyst").prompt_version == "pre-executor-v9"

    clarifier_prompt = " ".join(registry.prompts["clarifier"].split())
    assert "user flows, functional requirements and acceptance criteria" in clarifier_prompt
    assert "Do not suggest features" not in clarifier_prompt

    ba_prompt = " ".join(registry.prompts["business_analyst"].split())
    assert "`user_flows`" in ba_prompt and "`key_entities`" in ba_prompt and "`success_criteria`" in ba_prompt
    assert "One place per fact" in ba_prompt
    assert "assumptions" not in ba_prompt.lower()
    assert "`business_rules`" not in ba_prompt and "`edge_cases`" not in ba_prompt
