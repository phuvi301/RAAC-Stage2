"""Giảm token cho Coder/Tester: spec bỏ phần trùng (AC có trong ac_catalog), run_tests luôn được rút gọn."""

import json
from pathlib import Path

import yaml

from raac.collaboration.levels.l3_collaboration.chain_handoff import prepare_role_request
from raac.harness.layer2_core.context_manager import RoleContextPolicy, compact_test_messages, prepare_messages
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


def run_tests_messages(summary, results=40, stdout="x" * 20000):
    report = {"tests_run": results, "failed": 1, "summary": summary,
              "results": [{"test": f"t{i}", "status": "failed" if i == 3 else "passed",
                           "details": "AssertionError: boom" if i == 3 else ""} for i in range(results)],
              "execution": {"stdout": stdout, "stderr": ""}}
    return [{"role": "system", "content": "s"}, {"role": "user", "content": "{}"},
            {"role": "assistant", "content": "", "tool_calls": [
                {"id": "c1", "type": "function", "function": {"name": "run_tests", "arguments": "{}"}}]},
            {"role": "tool", "tool_call_id": "c1", "content": json.dumps({"ok": True, "result": report})}]


def test_run_tests_output_is_compacted_even_when_context_compaction_is_off():
    log = "[INFO] start\n" + "noise line\n" * 3000 + "[ERROR] Tests run: 40, Failures: 1\n[INFO] BUILD FAILURE\n"
    messages = run_tests_messages(log)
    compact = compact_test_messages(messages, 8000)
    content = compact[-1]["content"]
    result = json.loads(content)["result"]
    assert len(content) < 8000 and result["failed"] == 1 and "stdout" not in result["execution"]
    assert any(item["status"] == "failed" and "boom" in item["details"] for item in result["results"])
    assert result["summary"].rstrip().endswith("BUILD FAILURE") and result["summary"].startswith("[INFO] start")
    prepared, _ = prepare_messages(messages, RoleContextPolicy(enabled=False, max_tool_output_chars=8000))
    assert len(prepared[-1]["content"]) < 8000
    small = run_tests_messages("ok", results=2, stdout="")
    assert compact_test_messages(small, 8000)[-1]["content"] == small[-1]["content"]  # nhỏ thì giữ nguyên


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
    assert len(suffix) <= 1000

    analyst = registry.get("Analyst")
    analyst_suffix = hydrate_messages(analyst, base_request)[0]["content"][len(analyst.system_prompt):]
    assert "read_tool_result" not in analyst_suffix
    assert analyst_suffix.endswith(
        "Follow output_format and output_schema. "
        "Return one JSON object matching output_schema without Markdown fences or prose."
    )

    with_history = {**base_request, "role_memory": {"conclusions": []}, "previous_attempt": []}
    hydrated_suffix = hydrate_messages(coder, with_history)[0]["content"][len(coder.system_prompt):]
    assert "role_memory" in hydrated_suffix
    assert "previous_attempt" in hydrated_suffix


def test_harness_yaml_defaults_keep_recent_turns_three_and_memory_disabled():
    harness = yaml.safe_load((ROOT / "configs" / "harness.yaml").read_text(encoding="utf-8"))
    assert harness["context"]["recent_tool_turns"] == 3
    assert harness["memory"]["enabled"] is False
