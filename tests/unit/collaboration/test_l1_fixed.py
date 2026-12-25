"""Unit tests for the L1 fixed workflow (feedback loops, round cap, final review) and 3-task mock runs."""
from __future__ import annotations

import json
import sys
from pathlib import Path

import httpx
import pytest
import yaml
from langgraph.checkpoint.memory import InMemorySaver

from raac.benchmark.dataset import load_tasks
from raac.collaboration import Engine
from raac.collaboration.levels import (
    L1_FIXED_WORKFLOW,
    L1_REGISTRY_ROLES,
    L1_ROLES,
    L1Fixed,
    validate_l1_config,
)
from raac.collaboration.levels.l1_fixed import route_after_reviewer, route_after_tester
from raac.common.agent_contracts import RoleHandoff
from raac.harness.layer3_execution.local_executor import (
    LocalExecutionPolicy,
    LocalExecutor,
)
from raac.harness.layer3_execution.tool_orchestrator import ToolOrchestrator
from raac.harness.layer3_execution.tools.workspace import WorkspaceTools
from raac.llm.client import LLMClient
from raac.llm.config import LLMConfig
from raac.registry import load_registry

ROOT = Path(__file__).resolve().parents[3]
PREPARATION = ["Analyst", "Planner"]


def _payload(role_id: str, *, test_pass: bool = True, approve: bool = True, failure_scope: str = "none"):
    if role_id == "analyst":
        return {
            "code_context": [{"path": "app.py", "symbol": "VALUE", "note": "Fix target behavior"}],
            "conflicts": [],
            "assumptions": [],
            "acceptance_criteria": ["Target behavior passes tests"],
            "constraints": ["Preserve existing API"],
        }
    if role_id == "planner":
        return {
            "steps": [{"id": 1, "description": "Update module implementation", "files": ["app.py"], "ac_ids": ["AC1"]}],
            "interface_contracts": {},
        }
    if role_id == "coder":
        return RoleHandoff(
            {"summary": "Updated app.py VALUE to 1", "blockers": []},
            {"patch": "--- a/app.py\n+++ b/app.py\n@@ -1,1 +1,1 @@\n-VALUE = 0\n+VALUE = 1\n"},
        )
    if role_id == "tester":
        scope = failure_scope if failure_scope != "none" or test_pass else "product"
        return RoleHandoff(
            {
                "covered_ac_ids": ["AC1"],
                "failure_scope": scope,
                "notes": [] if test_pass else ["AssertionError: 0 != 1"],
            },
            {
                "status": "passed" if test_pass else "failed",
                "tests_run": 1,
                "failed": 0 if test_pass else 1,
                "skipped": 0,
                "results": [{"test": "tests/test_app.py::test_value",
                             "status": "passed" if test_pass else "failed",
                             "details": "" if test_pass else "AssertionError: 0 != 1"}],
                "test_cases": ["tests/test_app.py::test_value"],
                "summary": "1 passed" if test_pass else "AssertionError: 0 != 1",
            },
        )
    if role_id == "reviewer":
        if approve:
            return RoleHandoff(
                {"decision": "approve", "summary": "Patch satisfies AC1.", "comments": [], "covered_ac_ids": ["AC1"]},
                {},
            )
        return RoleHandoff(
            {
                "decision": "request_changes",
                "summary": "Needs changes.",
                "comments": [{"file": "app.py", "line": 1, "severity": "blocker",
                              "message": "Handle the edge case required by AC1."}],
                "covered_ac_ids": ["AC1"],
            },
            {},
        )
    raise AssertionError(f"Unexpected role {role_id!r}")


class ScriptedRunner:
    """Fake AgentRunner: per-round scripted Tester and Code Reviewer outcomes."""

    def __init__(self, *, tests=(True,), reviews=(True,), fail_role=None, fail_on_call=1):
        self.tests, self.reviews = list(tests), list(reviews)
        self.fail_role, self.fail_on_call = fail_role, fail_on_call
        self.calls: list[str] = []
        self.requests: list[tuple[str, dict]] = []
        self.tools = None
        self.provenance = {}

    def _pick(self, values, role):
        index = self.calls.count(role) - 1
        return values[min(index, len(values) - 1)]

    async def __call__(self, role, request):
        self.calls.append(role)
        self.requests.append((role, request))
        if role == self.fail_role and self.calls.count(role) == self.fail_on_call:
            raise RuntimeError(f"{role} boom")
        if role == "Tester":
            return _payload("tester", test_pass=self._pick(self.tests, role))
        if role == "Reviewer":
            return _payload("reviewer", approve=self._pick(self.reviews, role))
        return _payload(role.lower())


async def _run(runner, *, run_id="l1-run", config=None, **kwargs):
    engine = Engine(registry=load_registry(ROOT / "registry"), runner=runner, **kwargs)
    result = await engine.run(run_id=run_id, task={"task_id": "t1", "requirement": "fix bug"},
                              level=L1Fixed(), config=config or {})
    return engine, result


def _loop_cycle(*roles):
    return ["Coder", "Tester", "Reviewer"] if not roles else list(roles)


def test_l1_config_fixes_five_roles_and_caps_feedback_rounds_at_two():
    raw = yaml.safe_load((ROOT / "configs/levels/l1_fixed.yaml").read_text(encoding="utf-8-sig"))
    cfg = validate_l1_config(raw)
    assert cfg.version == "l1-fixed-v4" and cfg.level == "L1" and cfg.topology == "fixed-workflow"
    assert cfg.roles == L1_ROLES == ("Requirement Analyst", "Planner", "Developer", "Tester", "Code Reviewer")
    assert cfg.max_rounds == 2 and cfg.hard_max_rounds == 2
    assert validate_l1_config({"max_rounds": 1, "hard_max_rounds": 1}).max_rounds == 1
    for invalid in ({"max_rounds": 3}, {"max_rounds": 2, "hard_max_rounds": 1},
                    {"roles": ["Requirement Analyst", "Developer", "Tester"]}, {"topology": "linear"}):
        with pytest.raises(ValueError):
            validate_l1_config(invalid)


def test_l1_topology_declares_only_fixed_feedback_edges_to_the_developer():
    graph = L1Fixed().build_graph(task={"task_id": "t"}, registry=load_registry(ROOT / "registry"), config={})
    assert tuple(graph.nodes) == ("requirement_analyst", "planner", "developer",
                                  "tester", "code_reviewer", "finish")
    assert graph.entry_node == "requirement_analyst" and graph.exit_node == "finish"
    loops = {(src, dst) for src, dst in L1_FIXED_WORKFLOW.edges if dst == "developer"}
    assert loops == {("planner", "developer"), ("tester", "developer"), ("code_reviewer", "developer")}
    for source, (_, targets) in graph.conditional_edges.items():
        declared = {dst for src, dst in L1_FIXED_WORKFLOW.edges if src == source} | {"finish"}
        assert set(targets.values()) <= declared, source
    assert [L1_REGISTRY_ROLES[label] for label in L1_ROLES] == [
        "Analyst", "Planner", "Coder", "Tester", "Reviewer"]

def test_test_side_failure_routes_to_reviewer_and_only_retries_developer_when_review_rejects():
    state = {"test_results": {"status": "failed", "tests_run": 1, "failed": 1,
                              "verdict": "fail", "failure_scope": "generated_test"}, "rounds": 1}
    settings = validate_l1_config({})
    assert route_after_tester(state, settings) == "code_reviewer"
    assert route_after_reviewer({**state, "review": {"decision": "approve"}}, settings) == "finish"
    assert route_after_reviewer({**state, "review": {"decision": "request_changes"}}, settings) == "developer"
    assert route_after_reviewer(
        {**state, "rounds": settings.max_rounds, "review": {"decision": "request_changes"}}, settings
    ) == "finish"


def test_review_passed_and_routing_handle_approve_with_known_failures():
    from raac.collaboration.role_verdicts import review_approved

    settings = validate_l1_config({})
    passing_tests = {
        "status": "passed",
        "verdict": "pass",
        "tests_run": 1,
        "failed": 0,
        "skipped": 0,
        "results": [{"status": "passed"}],
        "blocking_issues": [],
    }

    approved = {
        "decision": "approve",
        "comments": [{"file": "README.md", "severity": "minor", "message": "Update README later."}],
        "covered_ac_ids": ["AC1"],
    }
    assert review_approved(approved, ac_catalog={"AC1": "ok"}) == ("PASS", "tests_and_review_passed")
    assert route_after_reviewer({"test_results": passing_tests, "review": approved, "rounds": 1}, settings) == "finish"

    rejected = {
        "decision": "request_changes",
        "comments": [{"file": "app.py", "severity": "blocker", "message": "Must fix."}],
        "covered_ac_ids": ["AC1"],
    }
    assert review_approved(rejected, ac_catalog={"AC1": "ok"}) == ("REJECT", "reviewer_rejected")
    assert route_after_reviewer({"test_results": passing_tests, "review": rejected, "rounds": 1}, settings) == "developer"

    final_rejected = {
        "decision": "reject_final",
        "comments": [{"file": "app.py", "severity": "blocker", "message": "Out of scope."}],
        "covered_ac_ids": ["AC1"],
    }
    assert route_after_reviewer({"test_results": passing_tests, "review": final_rejected, "rounds": 1}, settings) == "finish"


@pytest.mark.asyncio
async def test_pass_in_round_one_stops_early_after_review():
    runner = ScriptedRunner()
    engine, result = await _run(runner)
    assert runner.calls == [*PREPARATION, *_loop_cycle()]
    assert result.result["status"] == "completed" and result.result["verdict"] == "PASS"
    assert result.result["stop_reason"] == "tests_and_review_passed"
    assert result.result["rounds_completed"] == 1
    assert [item["stage"] for item in result.result["iterations"]] == ["developer", "tester", "code_reviewer"]
    assert not [e for e in engine.events if e.get("event") == "feedback_loop"]


@pytest.mark.asyncio
async def test_failed_tests_loop_back_to_developer_with_the_test_report():
    runner = ScriptedRunner(tests=(False, True))
    engine, result = await _run(runner)
    assert runner.calls == [*PREPARATION, "Coder", "Tester", "Coder", "Tester", "Reviewer"]
    assert result.result["verdict"] == "PASS" and result.result["rounds_completed"] == 2
    retry = [request for role, request in runner.requests if role == "Coder"][1]
    assert retry["incoming_message"]["from"] == "Tester"
    assert retry["artifacts"]["test_report"]["verdict"] == "fail"
    assert retry["artifacts"]["previous_patch"].startswith("--- a/app.py")
    assert retry["round"] == 2
    loops = [e for e in engine.events if e.get("event") == "feedback_loop"]
    assert [(e["source"], e["target"], e["reason"]) for e in loops] == [("Tester", "Developer", "tests_failed")]


@pytest.mark.asyncio
async def test_review_changes_loop_back_and_round_two_approval_ends_early():
    runner = ScriptedRunner(reviews=(False, True))
    engine, result = await _run(runner)
    assert runner.calls == [*PREPARATION, *_loop_cycle(), *_loop_cycle()]
    assert runner.calls.count("Coder") == 2  # approved in round 2: no third Developer call
    assert result.result["verdict"] == "PASS" and result.result["rounds_completed"] == 2
    retry = [request for role, request in runner.requests if role == "Coder"][1]
    assert retry["incoming_message"]["from"] == "Code Reviewer"
    assert retry["artifacts"]["review_report"]["decision"] == "request_changes"
    loops = [e for e in engine.events if e.get("event") == "feedback_loop"]
    assert [(e["source"], e["reason"]) for e in loops] == [("Code Reviewer", "review_changes_requested")]


def _tester_artifacts(runner):
    return [request["artifacts"] for role, request in runner.requests if role == "Tester"]


@pytest.mark.asyncio
async def test_retest_after_review_gets_the_review_the_last_tests_and_the_coder_report():
    runner = ScriptedRunner(reviews=(False, True))
    await _run(runner)
    first, second = _tester_artifacts(runner)
    assert not {"previous_test_round", "review_reports", "coder_report"} & set(first)
    review = second["review_reports"][0]
    assert set(review) == {"reviewer", "decision", "summary", "comments"}
    assert review["comments"][0]["message"] == "Handle the edge case required by AC1."
    assert second["previous_test_round"]["verdict"] == "pass"
    assert second["coder_report"]["summary"] == "Updated app.py VALUE to 1"


@pytest.mark.asyncio
async def test_retest_after_failed_tests_has_no_review():
    runner = ScriptedRunner(tests=(False, True))
    await _run(runner)
    second = _tester_artifacts(runner)[1]
    assert second["previous_test_round"]["verdict"] == "fail"
    assert "review_reports" not in second


@pytest.mark.asyncio
async def test_final_round_with_failing_tests_is_reviewed_and_ends_without_pass():
    runner = ScriptedRunner(tests=(False,), reviews=(True,))
    engine, result = await _run(runner)
    # Round 1 loops from Tester; round 2 is forced through the Code Reviewer and then ends.
    assert runner.calls == [*PREPARATION, "Coder", "Tester", "Coder", "Tester", "Reviewer"]
    assert result.result["status"] == "completed_with_failures"
    assert result.result["verdict"] == "REJECT"
    assert result.result["stop_reason"] == "max_rounds_reached"
    assert result.result["rounds_completed"] == 2
    assert result.state["status"] == "completed_with_failures"
    finished = [e for e in engine.events if e.get("event") == "workflow_finished"]
    assert finished and finished[-1]["verdict"] == "REJECT"


@pytest.mark.asyncio
async def test_reviewer_rejection_in_final_round_ends_without_another_loop():
    runner = ScriptedRunner(reviews=(False,))
    _, result = await _run(runner)
    assert runner.calls == [*PREPARATION, *_loop_cycle(), *_loop_cycle()]
    assert runner.calls.count("Coder") == 2
    assert result.result["status"] == "rejected" and result.result["verdict"] == "REJECT"
    assert result.result["stop_reason"] == "max_rounds_reached"


@pytest.mark.asyncio
async def test_reviewer_approval_cannot_waive_failing_tests():
    runner = ScriptedRunner(tests=(False,), reviews=(True,))
    _, result = await _run(runner, config={"max_rounds": 1, "hard_max_rounds": 1})
    assert runner.calls == [*PREPARATION, "Coder", "Tester", "Reviewer"]
    assert result.result["status"] == "completed_with_failures" and result.result["verdict"] == "REJECT"


@pytest.mark.asyncio
async def test_agent_failure_inside_the_loop_aborts_and_keeps_iteration_history():
    runner = ScriptedRunner(tests=(False,), fail_role="Coder", fail_on_call=2)
    _, result = await _run(runner)
    assert runner.calls == [*PREPARATION, "Coder", "Tester", "Coder"]
    assert result.state["status"] == "failed"
    assert result.result["status"] == "aborted" and result.result["verdict"] is None
    assert result.result["stop_reason"] == "RuntimeError"
    assert [(item["round"], item["stage"]) for item in result.result["iterations"]] == [
        (1, "developer"), (1, "tester")]


@pytest.mark.asyncio
async def test_resume_in_round_two_does_not_rerun_preparation_roles():
    checkpointer = InMemorySaver()
    runner = ScriptedRunner(tests=(False, True))
    engine = Engine(registry=load_registry(ROOT / "registry"), runner=runner, checkpointer=checkpointer)
    task = {"task_id": "t1", "requirement": "fix bug"}
    first = await engine.run(run_id="l1-resume", task=task, level=L1Fixed(), config={},
                             interrupt_after=["tester"])
    assert first.state["rounds"] == 1 and runner.calls == [*PREPARATION, "Coder", "Tester"]
    resumed = await engine.run(run_id="l1-resume", task=task, level=L1Fixed(), config={}, resume=True)
    assert runner.calls[4:] == ["Coder", "Tester", "Reviewer"]
    assert all(runner.calls.count(role) == 1 for role in PREPARATION)
    assert resumed.result["verdict"] == "PASS" and resumed.result["rounds_completed"] == 2


@pytest.mark.asyncio
async def test_l1_fixed_runs_three_sample_tasks_through_llm_client_and_saves_logs(tmp_path):
    registry = load_registry(ROOT / "registry")
    all_tasks = list(load_tasks(ROOT / "data/tasks/cleaned_benchmark.json").values())[:3]
    assert len(all_tasks) == 3
    level_cfg = yaml.safe_load((ROOT / "configs/levels/l1_fixed.yaml").read_text(encoding="utf-8-sig"))

    for idx, sample in enumerate(all_tasks, 1):
        project = tmp_path / f"task_{idx}"
        (project / "repo" / "tests").mkdir(parents=True)
        (project / "requirement").mkdir()
        (project / "repo" / "app.py").write_text("VALUE = 0\n", encoding="utf-8")
        (project / "repo" / "tests" / "test_app.py").write_text(
            "import sys\nfrom pathlib import Path\n"
            "sys.path.insert(0, str(Path(__file__).resolve().parents[1]))\n"
            "import unittest\nimport app\n\n"
            "class AppTest(unittest.TestCase):\n"
            "    def test_value(self):\n"
            "        self.assertEqual(app.VALUE, 1)\n",
            encoding="utf-8",
        )
        requirement_text = f"{sample.title}\n\n{sample.body}"
        (project / "requirement" / "user_chat.txt").write_text(requirement_text, encoding="utf-8")
        reviews = {"count": 0}
        edited = {"done": False}

        def handler(request: httpx.Request) -> httpx.Response:
            body = json.loads(request.content.decode("utf-8"))
            user_msg = json.loads(body["messages"][1]["content"])
            assert user_msg.get("output_format") == "json"
            props = (user_msg.get("output_schema") or {}).get("properties") or {}
            if "code_context" in props:
                role_id = "analyst"
            elif "steps" in props:
                role_id = "planner"
            elif "blockers" in props:
                role_id = "coder"
            elif "failure_scope" in props:
                role_id = "tester"
            elif "decision" in props:
                role_id = "reviewer"
            else:
                raise AssertionError(f"Unrecognized schema properties: {list(props)}")
            if role_id == "coder" and not edited["done"]:
                edited["done"] = True
                message = {
                    "tool_calls": [{
                        "id": "edit-app-1",
                        "type": "function",
                        "function": {
                            "name": "edit_file",
                            "arguments": json.dumps({"path": "app.py", "content": "VALUE = 1\n"}),
                        },
                    }]
                }
            elif role_id == "coder":
                message = {"content": json.dumps({"summary": "Updated VALUE = 1", "blockers": []})}
            elif role_id == "reviewer":
                # Round 1 review requests changes; round 2 approves, exercising Reviewer -> Developer.
                reviews["count"] += 1
                message = {"content": json.dumps(_payload("reviewer", approve=reviews["count"] > 1).output)}
            elif role_id == "tester":
                message = {"content": json.dumps(_payload("tester").output)}
            else:
                message = {"content": json.dumps(_payload(role_id))}
            return httpx.Response(200, json={
                "choices": [{"message": message}],
                "usage": {"prompt_tokens": 20, "completion_tokens": 10, "total_tokens": 30},
            })

        log_dir = tmp_path / "logs" / sample.id
        llm_log = log_dir / "llm.jsonl"
        engine_log = log_dir / "engine.jsonl"
        client = LLMClient(LLMConfig(model="mock-l1"), log_path=llm_log, transport=httpx.MockTransport(handler))
        workspace = WorkspaceTools(project, LocalExecutor(LocalExecutionPolicy()))
        # L1 has no Environment role; bind the suite the Tester adapter re-runs, as the benchmark does.
        workspace.test_spec = {"command": [sys.executable, "-m", "unittest", "discover", "-s", "tests"],
                               "cwd": ".", "env": {}, "report_path": None}
        engine = Engine.from_runtime(registry=registry, client=client, tools=ToolOrchestrator(workspace),
                                     provenance={"test": True, "task_id": sample.id}, log_path=engine_log)
        try:
            run_id = f"l1-sample-{idx}"
            result = await engine.run(run_id=run_id, task={"task_id": sample.id, "requirement": requirement_text},
                                      level=L1Fixed(), config=level_cfg)
            assert result.state["status"] == "completed", result.state.get("error")
            assert result.result["verdict"] == "PASS"
            assert result.result["stop_reason"] == "tests_and_review_passed"
            assert result.result["roles"] == list(L1_ROLES)
            assert result.result["rounds_completed"] == 2
            assert "+VALUE = 1" in result.state["patch"]
            started = [e["agent_id"] for e in engine.events if e.get("event") == "agent_call_started"]
            assert started == [*PREPARATION, "Coder", "Tester", "Reviewer", "Coder", "Tester", "Reviewer"]
            usage = client.usage.snapshot(run_id=run_id)
            assert usage["calls"] == 9 and usage["total_tokens"] == 270
            assert llm_log.is_file() and llm_log.stat().st_size > 0
            assert engine_log.is_file() and engine_log.stat().st_size > 0
            assert any(json.loads(line).get("event") == "feedback_loop"
                       for line in engine_log.read_text(encoding="utf-8").splitlines())
        finally:
            await client.aclose()

@pytest.mark.asyncio
@pytest.mark.parametrize('existing', [False, True])
async def test_workspace_handoff_from_tool_edits_reaches_tester_and_reviewer(tmp_path, existing):
    workspace_dir = tmp_path / 'workspace'
    workspace_dir.mkdir()
    if existing:
        (workspace_dir / 'app.py').write_text('VALUE = 0\n', encoding='utf-8')
    workspace = WorkspaceTools(workspace_dir, LocalExecutor(LocalExecutionPolicy()), requirement='Create app')
    assert bool(workspace.baseline_files) == existing
    edits = {
        'app.py': 'VALUE = 1',
        'tests/test_app.py': 'import unittest\nfrom app import VALUE\nclass AppTest(unittest.TestCase):\n def test_value(self):\n  self.assertEqual(VALUE, 1)\n',
        'empty.txt': '',
    }
    workspace.test_spec = {'command': [sys.executable, '-m', 'unittest', 'discover', '-s', 'tests'],
                           'cwd': '.', 'env': {}, 'report_path': None}
    sent = []
    pending = list(edits.items())
    outputs = {
        'analyst': _payload('analyst'),
        'planner': _payload('planner'),
        'tester': _payload('tester').output,
        'reviewer': _payload('reviewer', approve=True).output,
    }

    def handler(request):
        body = json.loads(request.content)
        handoff = json.loads(body['messages'][1]['content'])
        props = handoff.get('output_schema', {}).get('properties', {})
        role = next((role for key, role in [('code_context', 'analyst'),
                    ('steps', 'planner'), ('failure_scope', 'tester'), ('decision', 'reviewer')]
                    if key in props), 'coder')
        sent.append(role)
        if role == 'coder' and pending:
            path, content = pending.pop(0)
            message = {'tool_calls': [{'id': f'edit-{len(pending)}', 'type': 'function', 'function': {
                'name': 'edit_file', 'arguments': json.dumps({'path': path, 'content': content})}}]}
        else:
            output = {'summary': 'Workspace saved', 'blockers': []} if role == 'coder' else outputs[role]
            message = {'content': json.dumps(output)}
        return httpx.Response(200, json={'choices': [{'message': message}],
                                       'usage': {'prompt_tokens': 10, 'completion_tokens': 5}})

    client = LLMClient(LLMConfig(model='fixture'), log_path=tmp_path / 'logs/llm.jsonl',
                       transport=httpx.MockTransport(handler))
    engine = Engine.from_runtime(registry=load_registry(ROOT / 'registry'), client=client,
                                 tools=ToolOrchestrator(workspace), provenance={})
    try:
        result = await engine.run(run_id='greenfield', task={'task_id': 'new-app', 'requirement': 'Create app'},
                                  level=L1Fixed(), config={})
        assert result.result['verdict'] == 'PASS', result.state.get('error')
        assert sent[-2:] == ['tester', 'reviewer']
        assert '/dev/null' in result.state['patch'] and 'empty.txt' in result.state['patch']
        assert result.state['test_results']['verdict'] == 'pass'
        assert len(result.state['test_results']['results']) == 1
        assert result.state['test_results']['results'][0]['status'] == 'passed'
        for path, content in edits.items():
            assert (workspace_dir / path).read_text(encoding='utf-8') == content
    finally:
        await client.aclose()


@pytest.mark.asyncio
async def test_handoff_sends_each_artifact_once_without_architecture():
    runner = ScriptedRunner(tests=(False, True))
    await _run(runner)
    requests = {}
    for role, request in runner.requests:
        requests.setdefault(role, []).append(request)
    for role, request in runner.requests:
        assert "collaboration_state" not in request["artifacts"], role
        assert "architecture" not in request["artifacts"], role
    # A payload already carried as an artifact is referenced, never repeated.
    assert requests["Planner"][0]["incoming_message"] == {"from": "Requirement Analyst", "content_ref": "artifacts.spec"}
    assert requests["Coder"][0]["incoming_message"] == {"from": "Planner", "content_ref": "artifacts.plan"}
    assert requests["Tester"][0]["incoming_message"] == {"from": "Developer", "patch_ref": "artifacts.patch"}
    # Same role visibility as L3: only the Analyst and Reviewer read the raw request.
    assert "requirement" not in requests["Coder"][0] and "requirement" not in requests["Tester"][0]
    assert requests["Reviewer"][0]["requirement"] == "fix bug"
    assert set(requests["Tester"][0]["artifacts"]["plan"]) == {"interface_contracts"}
    assert "earlier_rounds" not in requests["Coder"][1]["artifacts"]


@pytest.mark.asyncio
async def test_l1_deduplicates_test_report_incoming_message_and_forwards_repository_changes():
    many_results = [{"test": f"tests/test_app.py::t{i}", "status": "failed" if i == 0 else "passed",
                     "details": "boom" if i == 0 else ""} for i in range(30)]
    long_diff = ("--- a/app.py\n+++ b/app.py\n@@ -1 +1 @@\n-VALUE = 0\n+VALUE = 1\n") + ("# pad line\n" * 250)

    class HandoffRunner(ScriptedRunner):
        async def __call__(self, role, request):
            self.calls.append(role)
            self.requests.append((role, request))
            if role == "Coder":
                return RoleHandoff(
                    {"summary": "Updated app.py", "blockers": []},
                    {"patch": long_diff, "repository_changes": [{"path": "app.py", "deleted": False}]},
                )
            if role == "Tester":
                passed = self._pick([False, True], role)
                return RoleHandoff(
                    {
                        "covered_ac_ids": ["AC1"],
                        "failure_scope": "none" if passed else "product",
                        "notes": [] if passed else ["t0 boom"],
                    },
                    {
                        "status": "passed" if passed else "failed",
                        "tests_run": 30,
                        "failed": 0 if passed else 1,
                        "skipped": 0,
                        "test_cases": [f"tests/test_app.py::t{i}" for i in range(30)],
                        "results": [{"test": f"t{i}", "status": "passed", "details": ""} for i in range(30)] if passed else many_results,
                        "summary": "30 passed" if passed else "1 failed",
                    },
                )
            if role == "Reviewer":
                return _payload("reviewer", approve=True)
            return _payload(role.lower())

    runner = HandoffRunner()
    _, result = await _run(runner)
    assert result.result["verdict"] == "PASS"

    reqs_by_role: dict[str, list[dict]] = {}
    for role, req in runner.requests:
        reqs_by_role.setdefault(role, []).append(req)

    # Coder r2 retry & Reviewer must reference compacted test_report without duplicating incoming content.
    coder_retry = reqs_by_role["Coder"][1]
    assert coder_retry["incoming_message"] == {"from": "Tester", "content_ref": "artifacts.test_report"}
    assert "content" not in coder_retry["incoming_message"]
    reviewer_req = reqs_by_role["Reviewer"][0]
    assert reviewer_req["incoming_message"] == {"from": "Tester", "content_ref": "artifacts.test_report"}
    assert "content" not in reviewer_req["incoming_message"]

    # Tester & Coder retry get patch_context / previous_patch_context; Reviewer keeps full patch.
    tester_req = reqs_by_role["Tester"][0]
    assert "patch" not in tester_req["artifacts"] and "patch_context" in tester_req["artifacts"]
    assert "previous_patch" not in coder_retry["artifacts"] and "previous_patch_context" in coder_retry["artifacts"]
    assert reviewer_req["artifacts"]["patch"] == long_diff


@pytest.mark.asyncio
async def test_l1_aborts_on_incomplete_plan():
    class IncompletePlanRunner(ScriptedRunner):
        async def __call__(self, role, request):
            self.calls.append(role)
            self.requests.append((role, request))
            if role == "Planner":
                return {"steps": [{"id": 1, "description": "s", "files": ["app.py"], "ac_ids": []}],
                        "interface_contracts": {}}
            return _payload(role.lower())

    runner = IncompletePlanRunner()
    _, result = await _run(runner)
    assert runner.calls == ["Analyst", "Planner"]
    assert result.result["status"] == "aborted"
    assert result.result["stop_reason"] == "incomplete_plan"
    assert result.result["verdict"] is None


@pytest.mark.asyncio
async def test_l1_rejects_all_skipped_tests():
    class AllSkippedRunner(ScriptedRunner):
        async def __call__(self, role, request):
            self.calls.append(role)
            self.requests.append((role, request))
            if role == "Tester":
                return RoleHandoff(
                    {"covered_ac_ids": ["AC1"], "failure_scope": "none", "notes": []},
                    {"status": "passed", "tests_run": 1, "failed": 0, "skipped": 1,
                     "results": [{"test": "t1", "status": "skipped", "details": ""}],
                     "summary": "1 skipped"},
                )
            return _payload(role.lower())

    _, result = await _run(AllSkippedRunner())
    assert result.result["verdict"] == "REJECT"
    assert result.result["status"] == "completed_with_failures"


@pytest.mark.asyncio
async def test_l1_aborts_on_test_execution_error():
    class ErrorTesterRunner(ScriptedRunner):
        async def __call__(self, role, request):
            self.calls.append(role)
            self.requests.append((role, request))
            if role == "Tester":
                return RoleHandoff(
                    {"covered_ac_ids": ["AC1"], "failure_scope": "none", "notes": ["boom"]},
                    {"status": "error", "tests_run": 0, "failed": 0, "summary": "boom"},
                )
            return _payload(role.lower())

    _, result = await _run(ErrorTesterRunner())
    assert result.result["status"] == "aborted"
    assert result.result["stop_reason"] == "test_execution_error"
    assert result.result["verdict"] is None


@pytest.mark.asyncio
async def test_l1_aborts_on_stale_test_and_review_patch_hash():
    class StaleTesterRunner(ScriptedRunner):
        async def __call__(self, role, request):
            self.calls.append(role)
            self.requests.append((role, request))
            if role == "Tester":
                base = _payload("tester", test_pass=True)
                return RoleHandoff(base.output, {**base.runtime, "patch_hash": "wrong-hash"})
            return _payload(role.lower())

    _, test_res = await _run(StaleTesterRunner())
    assert test_res.result["status"] == "aborted"
    assert test_res.result["stop_reason"] == "stale_test_report"

    class StaleReviewerRunner(ScriptedRunner):
        async def __call__(self, role, request):
            self.calls.append(role)
            self.requests.append((role, request))
            if role == "Reviewer":
                base = _payload("reviewer", approve=True)
                return RoleHandoff(base.output, {"patch_hash": "wrong-hash"})
            return _payload(role.lower())

    _, rev_res = await _run(StaleReviewerRunner())
    assert rev_res.result["status"] == "aborted"
    assert rev_res.result["stop_reason"] == "stale_review_report"


@pytest.mark.asyncio
async def test_l1_rejects_reviewer_missing_ac_coverage():
    class UncoveredReviewerRunner(ScriptedRunner):
        async def __call__(self, role, request):
            self.calls.append(role)
            self.requests.append((role, request))
            if role == "Reviewer":
                base = _payload("reviewer", approve=True)
                return RoleHandoff({**base.output, "covered_ac_ids": []}, {})
            return _payload(role.lower())

    runner = UncoveredReviewerRunner()
    _, result = await _run(runner)
    assert runner.calls.count("Coder") == 2
    assert result.result["verdict"] == "REJECT"
    assert result.result["status"] == "rejected"


@pytest.mark.asyncio
async def test_l1_structured_task_artifact_omits_requirement_and_forwards_coder_report():
    task_artifact = {
        "id": "T1",
        "title": "Fix bug",
        "acceptance_criteria": [{"id": "FR-1.AC1", "given": "x", "when": "y", "then": "z"}],
    }

    class TaskArtifactRunner(ScriptedRunner):
        async def __call__(self, role, request):
            self.calls.append(role)
            self.requests.append((role, request))
            if role == "Analyst":
                return {"code_context": [], "conflicts": [], "assumptions": [],
                        "acceptance_criteria": [], "constraints": []}
            if role == "Planner":
                return {"steps": [{"id": 1, "description": "Fix", "files": ["app.py"], "ac_ids": ["FR-1.AC1"]}],
                        "interface_contracts": {}}
            if role == "Tester":
                base = _payload("tester", test_pass=True)
                return RoleHandoff({**base.output, "covered_ac_ids": ["FR-1.AC1"]}, base.runtime)
            if role == "Reviewer":
                base = _payload("reviewer", approve=True)
                return RoleHandoff({**base.output, "covered_ac_ids": ["FR-1.AC1"]}, {})
            return _payload(role.lower())

    runner = TaskArtifactRunner()
    engine = Engine(registry=load_registry(ROOT / "registry"), runner=runner)
    result = await engine.run(
        run_id="l1-task-artifact",
        task={"task_id": "t1", "requirement": "RAW_MARKDOWN", "task_artifact": task_artifact},
        level=L1Fixed(),
        config={},
    )
    assert result.result["verdict"] == "PASS"
    assert result.result["coder_report"] == {"summary": "Updated app.py VALUE to 1", "blockers": []}
    assert result.result["coder_summary"] == "Updated app.py VALUE to 1"
    for role, req in runner.requests:
        assert "requirement" not in req, role
        assert req["artifacts"]["task"] == task_artifact, role
        assert "ac_catalog" not in req["artifacts"], role
    reviewer_req = [req for role, req in runner.requests if role == "Reviewer"][0]
    assert reviewer_req["artifacts"]["coder_report"] == {"summary": "Updated app.py VALUE to 1", "blockers": []}


@pytest.mark.asyncio
async def test_l1_legacy_mode_without_task_artifact_keeps_requirement_and_derives_ac_catalog():
    runner = ScriptedRunner()
    _, result = await _run(runner)
    assert result.result["verdict"] == "PASS"
    assert result.state["ac_catalog"] == {"AC1": "Target behavior passes tests"}
    reqs = {role: req for role, req in runner.requests}
    assert reqs["Analyst"]["requirement"] == "fix bug"
    assert reqs["Reviewer"]["requirement"] == "fix bug"


@pytest.mark.asyncio
async def test_l1_macro_task_e2e_footprint_prefix_cache_and_real_test_verdict(tmp_path):
    from raac.orchestration.context import build_micro_task_artifact

    project = tmp_path / "macro_e2e"
    (project / "tests").mkdir(parents=True)
    (project / "app.py").write_text("VALUE = 0\n", encoding="utf-8")
    (project / "tests" / "test_app.py").write_text(
        "import sys\nfrom pathlib import Path\n"
        "sys.path.insert(0, str(Path(__file__).resolve().parents[1]))\n"
        "import unittest\nimport app\n\n"
        "class AppTest(unittest.TestCase):\n"
        "    def test_value(self):\n"
        "        self.assertEqual(app.VALUE, 1)\n",
        encoding="utf-8",
    )

    tasks_data = {
        "global_tech_stack": {"language": {"name": "Python", "version": "3.12"}},
        "global_runtime_contract": {
            "test_framework": "unittest",
            "test_command": f"{sys.executable} -m unittest discover -s tests",
        },
    }
    macro_task = {
        "id": "T1",
        "title": "Set app VALUE to 1",
        "kind": "feature",
        "goal": "Update app.VALUE from 0 to 1 so AppTest passes.",
        "depends_on": [],
        "target_paths": ["app.py", "tests/test_app.py"],
        "verification_scope": "Run unittest discovery in tests/",
        "context_slice": {
            "functional_requirements": [
                {
                    "id": "FR-1",
                    "description": "Expose VALUE = 1",
                    "priority": "high",
                    "acceptance_criteria": [
                        {
                            "id": "FR-1.AC1",
                            "given": "app module is imported",
                            "when": "reading app.VALUE",
                            "then": "it equals 1",
                        }
                    ],
                }
            ],
            "global_constraints": [{"id": "CON-1", "category": "api", "rule": "Keep app.py at repo root"}],
            "api_contracts": [{"id": "API-1", "signature": "app.VALUE: int"}],
        },
    }
    task_artifact = build_micro_task_artifact(
        macro_task,
        tasks_data,
        repo_snapshot={"existing_target_files": ["app.py", "tests/test_app.py"], "missing_target_paths": []},
        dependency_handoffs=[],
    )

    registry = load_registry(ROOT / "registry")
    level_cfg = yaml.safe_load((ROOT / "configs/levels/l1_fixed.yaml").read_text(encoding="utf-8-sig"))

    captured: list[tuple[str, dict]] = []
    coder_round = {"n": 0, "turns": 0}
    tester_turns = {"n": 0}

    def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content.decode("utf-8"))
        handoff = json.loads(body["messages"][1]["content"])
        props = (handoff.get("output_schema") or {}).get("properties") or {}
        if "code_context" in props:
            role_id = "analyst"
        elif "steps" in props:
            role_id = "planner"
        elif "blockers" in props:
            role_id = "coder"
        elif "failure_scope" in props:
            role_id = "tester"
        elif "decision" in props:
            role_id = "reviewer"
        else:
            raise AssertionError(f"Unrecognized schema properties: {list(props)}")
        captured.append((role_id, body))

        if role_id == "analyst":
            message = {
                "content": json.dumps({
                    "code_context": [{"path": "app.py", "symbol": "VALUE", "note": "Currently 0"}],
                    "conflicts": [],
                    "assumptions": [],
                    "acceptance_criteria": [],
                    "constraints": [],
                })
            }
        elif role_id == "planner":
            message = {
                "content": json.dumps({
                    "steps": [{"id": 1, "description": "Set VALUE = 1", "files": ["app.py"], "ac_ids": ["FR-1.AC1"]}],
                    "interface_contracts": {},
                })
            }
        elif role_id == "coder":
            last_msg = body["messages"][-1]
            if len(body["messages"]) == 2 or (
                last_msg.get("role") == "user"
                and "session_continuation" in str(last_msg.get("content", ""))
            ):
                coder_round["n"] += 1
                coder_round["turns"] = 0
            coder_round["turns"] += 1
            turn = coder_round["turns"]
            if coder_round["n"] == 1:
                if turn == 1:
                    message = {"tool_calls": [{"id": f"c1-t{turn}", "type": "function", "function": {
                        "name": "read_file", "arguments": json.dumps({"path": "app.py"})}}]}
                elif turn == 2:
                    message = {"tool_calls": [{"id": f"c1-t{turn}", "type": "function", "function": {
                        "name": "edit_file", "arguments": json.dumps({"path": "app.py", "content": "VALUE = 2\n"})}}]}
                elif turn == 3:
                    message = {"tool_calls": [{"id": f"c1-t{turn}", "type": "function", "function": {
                        "name": "run_tests", "arguments": json.dumps({
                            "command": [sys.executable, "-m", "unittest", "discover", "-s", "tests"],
                            "cwd": ".", "env": {},
                        })}}]}
                elif turn < registry.get("Coder").spec.max_llm_calls - 1:
                    # Additional tool turns lead into final_call on handoff turn.
                    message = {"tool_calls": [{"id": f"c1-t{turn}", "type": "function", "function": {
                        "name": "read_file", "arguments": json.dumps({"path": "app.py"})}}]}
                else:
                    message = {"content": json.dumps({"summary": "Attempted VALUE = 2", "blockers": []})}
            else:
                if turn == 1:
                    message = {"tool_calls": [{"id": f"c2-t{turn}", "type": "function", "function": {
                        "name": "edit_file", "arguments": json.dumps({"path": "app.py", "content": "VALUE = 1\n"})}}]}
                elif turn == 2:
                    message = {"tool_calls": [{"id": f"c2-t{turn}", "type": "function", "function": {
                        "name": "run_tests", "arguments": json.dumps({
                            "command": [sys.executable, "-m", "unittest", "discover", "-s", "tests"],
                            "cwd": ".", "env": {},
                        })}}]}
                else:
                    message = {"content": json.dumps({"summary": "Fixed VALUE = 1", "blockers": []})}
        elif role_id == "tester":
            if len(body["messages"]) == 2:
                tester_turns["n"] = 0
            tester_turns["n"] += 1
            if tester_turns["n"] == 1:
                message = {"tool_calls": [{"id": f"t-{len(captured)}", "type": "function", "function": {
                    "name": "run_tests", "arguments": json.dumps({
                        "command": [sys.executable, "-m", "unittest", "discover", "-s", "tests"],
                        "cwd": ".", "env": {},
                    })}}]}
            else:
                scope = "product" if coder_round["n"] == 1 else "none"
                message = {"content": json.dumps({
                    "covered_ac_ids": ["FR-1.AC1"],
                    "failure_scope": scope,
                    "notes": ["Observed real run_tests outcome; non-empty note must not override verdict"],
                })}
        else:
            message = {"content": json.dumps({
                "decision": "approve",
                "summary": "Patch satisfies FR-1.AC1",
                "comments": [],
                "covered_ac_ids": ["FR-1.AC1"],
            })}
        return httpx.Response(200, json={
            "choices": [{"message": message}],
            "usage": {"prompt_tokens": 25, "completion_tokens": 12, "total_tokens": 37},
        })

    client = LLMClient(
        LLMConfig(model="mock-macro-e2e"),
        log_path=tmp_path / "logs" / "llm.jsonl",
        transport=httpx.MockTransport(handler),
    )
    workspace = WorkspaceTools(project, LocalExecutor(LocalExecutionPolicy()), requirement="macro task")
    workspace.test_spec = {
        "command": [sys.executable, "-m", "unittest", "discover", "-s", "tests"],
        "cwd": ".",
        "env": {},
        "report_path": None,
    }
    engine = Engine.from_runtime(
        registry=registry,
        client=client,
        tools=ToolOrchestrator(workspace),
        provenance={"test": True, "task_id": "T1"},
        log_path=tmp_path / "logs" / "engine.jsonl",
    )
    try:
        result = await engine.run(
            run_id="l1-macro-e2e",
            task={"task_id": "T1", "requirement": "RAW_MARKDOWN_MUST_BE_OMITTED", "task_artifact": task_artifact},
            level=L1Fixed(),
            config=level_cfg,
        )
    finally:
        await client.aclose()

    assert result.state["status"] == "completed", result.state.get("error")
    assert result.result["verdict"] == "PASS"
    assert result.result["rounds_completed"] == 2
    assert result.state["test_results"]["status"] == "passed"
    assert result.state["test_results"]["verdict"] == "pass"

    seen_roles = {role for role, _ in captured}
    assert seen_roles == {"analyst", "planner", "coder", "tester", "reviewer"}
    for role_id, body in captured:
        handoff = json.loads(body["messages"][1]["content"])
        assert "requirement" not in handoff, role_id
        assert "immutable_contract" not in handoff, role_id
        assert "ac_catalog" not in handoff.get("artifacts", {}), role_id

    coder_handoff_turn = registry.get("Coder").spec.max_llm_calls - 1
    coder_bodies = [body for role_id, body in captured if role_id == "coder"]
    r1_coder = coder_bodies[:coder_handoff_turn]
    assert len(r1_coder) == coder_handoff_turn
    assert r1_coder[-1].get("tool_choice") == "none", f"Turn {coder_handoff_turn} should be final_call with tool_choice=none"
    for turn_idx, body in enumerate(r1_coder, 1):
        assert body["messages"][0] == r1_coder[0]["messages"][0], f"system changed on r1 turn {turn_idx}"
        assert body["messages"][1] == r1_coder[0]["messages"][1], f"task_handoff changed on r1 turn {turn_idx}"

    r2_coder = coder_bodies[coder_handoff_turn:]
    assert len(r2_coder) >= 2
    for turn_idx, body in enumerate(r2_coder, 1):
        assert body["messages"][0] == r2_coder[0]["messages"][0], f"system changed on r2 turn {turn_idx}"
        assert body["messages"][1] == r2_coder[0]["messages"][1], f"task_handoff changed on r2 turn {turn_idx}"

    tools_json = json.dumps(r1_coder[0]["tools"], ensure_ascii=False, separators=(",", ":"))
    # Tool declarations are sent uncompacted (schema titles kept): 4167 chars at registry 0.27.8,
    # 4980 with outline/read_symbol (2026-12-16).
    assert len(tools_json) <= 5200, len(tools_json)
    turn1_payload = (
        json.dumps(r1_coder[0]["messages"][0], ensure_ascii=False, separators=(",", ":"))
        + json.dumps(r1_coder[0]["messages"][1], ensure_ascii=False, separators=(",", ":"))
        + tools_json
    )
    assert len(turn1_payload) < 14000, len(turn1_payload)
