"""Giảm token cho Coder/Tester: spec bỏ phần trùng (AC có trong ac_catalog); không còn rút gọn output run_tests."""

from pathlib import Path

import yaml

from raac.collaboration.levels.l3_collaboration.chain_handoff import prepare_role_request
from raac.harness.layer2_core.prompt_hydrator import hydrate_messages
from raac.registry.loader import load_registry

ROOT = Path(__file__).resolve().parents[3]

SPEC = {"product_goal": "g", "target_users": ["u"], "user_flows": [{"id": "UF-1"}],
        "functional_requirements": [{"id": "FR-1"}], "non_functional_requirements": ["n"],
        "interface_contracts": {"api": "POST /x"}, "acceptance_criteria": ["FR-1.AC1: ..."], "out_of_scope": [],
        "assumptions": [{"text": "a", "affects_behavior": True}], "open_questions": []}
PLAN = {"steps": [{"id": "S1"}], "interface_contracts": {"api": "POST /x"}}


def request(**artifacts):
    return {"run_id": "r", "artifacts": {"ac_catalog": {"AC1": "FR-1.AC1: ..."}, "spec": SPEC, "plan": PLAN, **artifacts}}


def test_coder_gets_spec_and_full_plan():
    sent = prepare_role_request(request(), role="Coder")["artifacts"]
    assert sent["spec"] == SPEC and sent["plan"] == PLAN


def test_tester_keeps_spec_and_drops_duplicate_plan_contracts():
    sent = prepare_role_request(request(), role="Tester")["artifacts"]
    assert sent["spec"] == SPEC
    assert sent["plan"] == {"interface_contracts_ref": "artifacts.spec.interface_contracts"}


def test_other_roles_and_requests_without_ac_catalog_keep_the_full_spec():
    assert prepare_role_request(request(), role="Reviewer")["artifacts"]["spec"] == SPEC
    plain = {"run_id": "r", "artifacts": {"spec": SPEC, "plan": PLAN}}
    assert prepare_role_request(plain, role="Coder")["artifacts"]["spec"] == SPEC


def test_hydrate_messages_uses_concise_json_for_coder_and_omits_absent_sections():
    registry = load_registry(ROOT / "registry")
    coder = registry.get("Coder")
    base_request = {"run_id": "r1", "artifacts": {"task": {"title": "Fix bug"}}}
    messages = hydrate_messages(coder, base_request)
    system = messages[0]["content"]
    assert system.startswith(coder.system_prompt)
    suffix = system[len(coder.system_prompt):]
    assert "STEP <id> |" not in suffix
    assert "plain-text handoff" not in suffix
    assert suffix.endswith(
        "Follow output_format and output_schema. "
        "Return one JSON object matching output_schema without Markdown fences or prose."
    )
    assert "role_memory" not in suffix
    assert "previous_attempt" not in suffix
    assert "read_tool_result" not in suffix
    assert "edit_file" in suffix
    # Budget grew with the deliberate batching rule (157a725) and outline/read_symbol guidance (d1a8675).
    assert len(suffix) <= 1600, len(suffix)

    analyst = registry.get("Analyst")
    analyst_suffix = hydrate_messages(analyst, base_request)[0]["content"][len(analyst.system_prompt):]
    assert "read_tool_result" not in analyst_suffix
    assert analyst_suffix.endswith(
        "Follow output_format and output_schema. "
        "Return one JSON object matching output_schema without Markdown fences or prose."
    )


def test_harness_yaml_has_no_memory_section_and_only_the_summary_context_layer():
    for name in ("harness.yaml", "experiments/harness-no-budget.yaml"):
        harness = yaml.safe_load((ROOT / "configs" / name).read_text(encoding="utf-8"))
        assert "memory" not in harness
        assert set(harness.get("context") or {}) <= {"summary"}
    summary = yaml.safe_load((ROOT / "configs/harness.yaml").read_text(encoding="utf-8"))["context"]["summary"]
    assert summary == {"enabled": False, "trigger_tokens": 300000, "keep_recent_turns": 3}  # off unless a run turns it on
