"""Token trims: each role gets the part of the Analyst spec it uses, and test runs reach the model as a short view."""

import json
from pathlib import Path

import httpx

from raac.collaboration.handoff import prepare_role_request, project_spec
from raac.common.agent_contracts import AnalystOutput
from raac.harness.layer1_lifecycle import AgentRunner
from raac.harness.layer2_core.context_files import externalize_request, externalize_test_report
from raac.harness.layer2_core.test_output import FULL_REPORT_NOTE, compact_test_report
from raac.harness.layer3_execution.local_executor import LocalExecutionPolicy, LocalExecutor
from raac.harness.layer3_execution.tool_orchestrator import ToolOrchestrator
from raac.harness.layer3_execution.tools.workspace import WorkspaceTools
from raac.llm.client import LLMClient
from raac.llm.config import LLMConfig
from raac.registry.loader import load_registry

ROOT = Path(__file__).resolve().parents[3]
SPEC = {
    "code_context": [{"path": "src/a.py", "symbol": "A", "note": "Holds A"}],
    "conflicts": ["Contract says X, code does Y"],
    "assumptions": [{"question": "Empty name?", "assumption": "Reject it", "affects_behavior": True},
                    {"question": "Log wording?", "assumption": "Keep it", "affects_behavior": False}],
    "acceptance_criteria": ["Name is required"],
    "constraints": ["No new dependency"],
}
PLAN = {"steps": [{"id": 1, "description": "Validate name", "files": ["src/a.py"], "ac_ids": ["AC-1"]}],
        "interface_contracts": {}}


def request(**artifacts):
    return {"run_id": "r1", "task_id": "t1", "work_id": "t1", "scope": "task", "round": 1,
            "incoming_message": {"from": "Planner"}, "artifacts": artifacts}


def test_roles_after_the_planner_get_only_the_spec_they_use():
    for role in ("Coder", "Tester"):
        spec = prepare_role_request(request(spec=SPEC, plan=PLAN), role=role)["artifacts"]["spec"]
        assert spec == {"acceptance_criteria": SPEC["acceptance_criteria"], "constraints": SPEC["constraints"],
                        "assumptions": [SPEC["assumptions"][0]]}
    reviewer = prepare_role_request(request(spec=SPEC, plan=PLAN), role="Reviewer")["artifacts"]["spec"]
    assert reviewer["assumptions"] == SPEC["assumptions"]
    assert "code_context" not in reviewer and "conflicts" not in reviewer


def test_planner_and_runs_without_a_plan_keep_the_whole_spec():
    assert prepare_role_request(request(spec=SPEC), role="Planner")["artifacts"]["spec"] == SPEC
    # L2 can bypass the Planner: the Coder then needs the Analyst's file anchors.
    assert prepare_role_request(request(spec=SPEC), role="Coder")["artifacts"]["spec"] == SPEC
    assert project_spec(SPEC, "Analyst", has_plan=True) is SPEC


def test_projection_never_touches_the_state_copy():
    state_spec = json.loads(json.dumps(SPEC))
    prepare_role_request(request(spec=state_spec, plan=PLAN), role="Coder")
    assert state_spec == SPEC


def test_analyst_spec_is_kept_within_its_budget_instead_of_failing():
    schema = AnalystOutput.model_json_schema()
    assert schema["properties"]["code_context"]["maxItems"] == 12
    assert schema["$defs"]["CodeAnchor"]["properties"]["note"]["maxLength"] == 240
    output = AnalystOutput.model_validate({
        "code_context": [{"path": f"f{i}.py", "note": "n" * 500} for i in range(20)],
        "conflicts": ["c" * 400] * 9,
        "assumptions": [{"question": "q", "assumption": "minor", "affects_behavior": False}] * 6
                       + [{"question": "q", "assumption": "major"}] * 4,
    })
    assert len(output.code_context) == 12 and len(output.code_context[0].note) == 240
    assert output.code_context[0].note.endswith("…")
    assert len(output.conflicts) == 6 and len(output.conflicts[0]) == 300
    # Behaviour-changing assumptions survive the cut first.
    assert [item.assumption for item in output.assumptions] == ["major"] * 4 + ["minor"] * 4


def big_report(status="failed", mode=None):
    results = [{"test": f"test_ok_{i}", "status": "passed", "details": ""} for i in range(80)]
    if status != "passed":
        results += [{"test": f"test_bad_{i}", "status": "failed", "details": "E" * 3000} for i in range(12)]
    report = {"status": status, "tests_run": 92, "failed": 0 if status == "passed" else 12, "skipped": 0,
              "test_cases": [item["test"] for item in results], "results": results,
              "summary": "noise\n" * 2000 + "92 tests, 12 failed", "exit_code": 1, "command": ["pytest"]}
    if mode:
        report["report_mode"] = mode
    return report


def test_compact_view_keeps_counts_failures_and_output_tail():
    view = compact_test_report(big_report(), {"path": ".raac/context/x.json", "sha256": "s", "lines": 9})
    assert {key: view[key] for key in ("status", "tests_run", "failed", "exit_code")} == {
        "status": "failed", "tests_run": 92, "failed": 12, "exit_code": 1}
    assert len(view["failed_results"]) == 8 and view["failed_results_omitted"] == 4
    assert all(len(item["details"]) <= 803 for item in view["failed_results"])
    assert view["test_cases_count"] == 92 and "test_cases" not in view and "results" not in view
    assert view["summary"].endswith("92 tests, 12 failed") and len(view["summary"]) <= 2001
    assert view["full_report"]["path"] == ".raac/context/x.json" and view["full_report"]["note"] == FULL_REPORT_NOTE
    passed = compact_test_report(big_report("passed"), {"path": "p"})
    assert "summary" not in passed and "failed_results" not in passed
    # raw_stdout: the Tester reads its counts from the output, so the tail stays even when the run passed.
    raw = compact_test_report(big_report("passed", "raw_stdout"), {"path": "p"})
    assert raw["summary"].endswith("92 tests, 12 failed")


def test_small_reports_stay_inline_and_large_ones_go_to_a_file(tmp_path):
    small = {"status": "passed", "tests_run": 3, "failed": 0, "summary": "3 passed"}
    assert externalize_test_report(small, tmp_path, ".raac/context/r/w/coder") is small
    report = big_report()
    view = externalize_test_report(report, tmp_path, ".raac/context/r/w/coder")
    saved = tmp_path / view["full_report"]["path"]
    assert view["full_report"]["path"].startswith(".raac/context/r/w/coder/test_report-")
    assert json.loads(saved.read_text(encoding="utf-8")) == report
    assert len(json.dumps(view)) < len(json.dumps(report)) / 5


def test_handoff_test_report_becomes_a_view_with_a_file(tmp_path):
    message = {"run_id": "r1", "work_id": "t1", "artifacts": {"test_report": big_report()}}
    externalize_request(message, tmp_path, "coder")
    view = message["artifacts"]["test_report"]
    assert "failed_results" in view and (tmp_path / view["full_report"]["path"]).is_file()


def test_run_tests_observation_reaches_the_model_as_a_view(tmp_path):
    project = tmp_path / "project"
    (project / "repo").mkdir(parents=True)
    (project / "requirement").mkdir()
    (project / "requirement/user_chat.txt").write_text("x")
    client = LLMClient(LLMConfig(model="fixture"), log_path=tmp_path / "llm.jsonl",
                       transport=httpx.MockTransport(lambda request: httpx.Response(500)))
    runner = AgentRunner(load_registry(ROOT / "registry"),
                         client, ToolOrchestrator(WorkspaceTools(project, LocalExecutor(LocalExecutionPolicy()))),
                         provenance={})
    state = {"context": {"role": "Tester", "run_id": "run-1", "work_id": "T1"}}
    call = {"id": "call-9", "function": {"name": "run_tests"}}
    observation = {"ok": True, "result": big_report()}
    view = runner._test_run_view(state, call, observation)
    assert view["result"]["full_report"]["path"] == ".raac/context/run-1/T1/tester/tests/call-9.json"
    assert json.loads((project / view["result"]["full_report"]["path"]).read_text(encoding="utf-8")) == big_report()
    assert observation["result"] == big_report()  # the full result stays for verdicts and last_test_run
    other = {"ok": True, "result": big_report()}
    assert runner._test_run_view(state, {"id": "c", "function": {"name": "run_command"}}, other) is other
