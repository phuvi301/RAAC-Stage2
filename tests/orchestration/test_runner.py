import asyncio
import os
from pathlib import Path

import pytest

from raac.orchestration.gate import TaskGateResult
from raac.orchestration.runner import run_pipeline, run_single_task
from raac.orchestration.store import OrchestrationArtifacts
from raac.pre_executor import gate as macro_gate
from raac.pre_executor.artifacts import Artifacts
from raac.pre_executor.flows import project_manager
from raac.ra.cli import RaArtifacts


def _seed_approved_macro(workspace: Path) -> Artifacts:
    """Create minimal valid approved Macro artifacts (clarify, BA, SA, PM with T1 -> T2)."""
    artifacts = Artifacts(workspace)
    artifacts.save_request("Build a small auth service")
    artifacts.write_text("answers.md", "Q1: Stack?\nA: Python\n")
    macro_gate.approve(artifacts, "clarify")
    ba_spec = {
        "overview": "Auth service",
        "features": [{"id": "F-1", "name": "Auth", "summary": "Login", "priority": "high", "independent_test": "POST /login"}],
        "success_criteria": [],
        "key_entities": [{"id": "ENT-1", "name": "User", "description": "Account"}],
        "non_functional_requirements": [
            {"id": "NFR-1", "category": "security", "requirement": "Hash passwords", "feature_ids": ["F-1"]}
        ],
        "external_integrations": [],
        "user_flows": [],
        "business_rules": [],
        "functional_requirements": [{
            "id": "FR-1",
            "feature_id": "F-1",
            "description": "User can log in",
            "acceptance_criteria": [{"id": "FR-1.AC1", "given": "a user", "when": "logging in", "then": "returns token"}],
        }],
        "edge_cases": [],
        "constraints": [],
        "assumptions": [],
        "out_of_scope": [],
        "open_questions": [],
    }
    artifacts.write_json("ba_spec.json", ba_spec)
    macro_gate.approve(artifacts, "business_analyst")
    sa_data = {
        "summary": "Python service",
        "tech_stack": {
            "language": {"name": "Python", "version": "3.11"},
            "framework": {"name": "FastAPI", "version": "0.115"},
            "database": {"name": "SQLite", "version": "3"},
            "extra": [],
        },
        "folders": [{"path": "src", "purpose": "code"}],
        "modules": [
            {"id": "MOD-1", "name": "core", "path": "src/core", "responsibility": "base", "depends_on": [], "owns_entities": []},
            {"id": "MOD-2", "name": "auth", "path": "src/auth", "responsibility": "auth", "depends_on": ["MOD-1"], "owns_entities": ["ENT-1"]},
        ],
        "data_models": [{
            "id": "DM-1", "name": "User", "module_id": "MOD-2", "description": "user table",
            "fields": [{"name": "id", "type": "int", "constraints": "pk"}], "relations": [], "entity_ids": ["ENT-1"],
        }],
        "api_contracts": [{
            "id": "API-1", "module_id": "MOD-2", "kind": "http", "signature": "POST /login", "purpose": "auth",
            "request_or_input": "creds", "response_or_output": "token", "error_cases": ["401"], "fr_ids": ["FR-1"], "integration_ids": [],
        }],
        "security_architecture": {
            "auth_strategy": "JWT", "authorization_model": "RBAC", "sensitive_data_rules": [], "trust_boundaries": [], "nfr_ids": ["NFR-1"]
        },
        "runtime_contract": {
            "runtime_versions": {"python": ">=3.11"}, "package_manager": "pip", "install_command": "pip install -e .",
            "build_command": "", "run_command": "", "test_framework": "pytest", "test_command": "pytest -q", "env_vars": {},
        },
        "global_constraints": [{"id": "CON-1", "category": "security", "rule": "Use argon2"}],
        "decisions": [{"id": "ADR-1", "topic": "JWT", "decision": "Use HS256", "alternatives_rejected": [], "rationale": "Simple"}],
        "open_assumptions": [],
    }
    artifacts.write_json("solution_architecture.json", sa_data)
    macro_gate.approve(artifacts, "solution_architect")
    pm_output = {
        "summary": "2 tasks",
        "milestones": [{"id": "M1", "name": "MVP", "goal": "Auth", "task_ids": ["T1", "T2"]}],
        "tasks": [
            {
                "id": "T1", "title": "Bootstrap", "kind": "bootstrap", "goal": "Init project", "depends_on": [],
                "feature_ids": [], "fr_ids": [], "acceptance_criteria_ids": [], "edge_case_ids": [], "nfr_ids": [],
                "module_ids": ["MOD-1"], "api_contract_ids": [], "data_model_ids": [], "constraint_ids": [],
                "target_paths": ["src/core/"], "verification_scope": "smoke test", "integration_notes": "", "open_assumptions": [],
            },
            {
                "id": "T2", "title": "Auth login", "kind": "feature", "goal": "Implement login", "depends_on": ["T1"],
                "feature_ids": ["F-1"], "fr_ids": ["FR-1"], "acceptance_criteria_ids": ["FR-1.AC1"], "edge_case_ids": [], "nfr_ids": ["NFR-1"],
                "module_ids": ["MOD-2"], "api_contract_ids": ["API-1"], "data_model_ids": ["DM-1"], "constraint_ids": ["CON-1"],
                "target_paths": ["src/auth/"], "verification_scope": "auth tests", "integration_notes": "uses core", "open_assumptions": [],
            },
        ],
        "open_questions": [],
    }
    artifacts.write_json("tasks.json", project_manager.hydrate(pm_output, ba_spec, sa_data, "greenfield"))
    macro_gate.approve(artifacts, "project_manager")
    return artifacts


def test_pipeline_requires_macro_approved(tmp_path: Path):
    Artifacts(tmp_path).save_request("Need app")
    with pytest.raises(macro_gate.GateError):
        asyncio.run(run_pipeline(tmp_path))


def test_pipeline_runs_dag_in_order_routes_l1_and_l3_star_and_passes_handoffs(tmp_path: Path):
    _seed_approved_macro(tmp_path)
    (tmp_path / ".env").write_text("TEST_SUITE_ZONE=Asia/Ho_Chi_Minh\n", encoding="utf-8")
    seen_zones = []
    ra_calls, mas_calls = [], []
    profiles = {"T1": [1, 1, 1, 1], "T2": [3, 2, 4, 3]}

    async def fake_ra(workspace, task_id, **kwargs):
        ra_calls.append(task_id)
        store = RaArtifacts(workspace)
        data = store.read_json("requirement_profile.json") or {"profiles": {}}
        data["profiles"][task_id] = {"task_id": task_id, "profile": profiles[task_id], "summary": f"Profile {task_id}", "inputs": {}}
        store.write_json("requirement_profile.json", data)
        return {"status": "done", "profile": profiles[task_id]}

    async def fake_mas(workspace, requirement, topology="chain", approval_handler=None, *, level="L3", hub=None, **kwargs):
        mas_calls.append({"level": level, "topology": topology, "hub": hub, "prompt": requirement,
                          "criteria": kwargs.get("acceptance_criteria"),
                          "task_artifact": kwargs.get("task_artifact"),
                          "requirement_profile": kwargs.get("requirement_profile")})
        idx = len(mas_calls)
        seen_zones.append(os.environ["TEST_SUITE_ZONE"])
        (workspace / ".env").write_text(f"TEST_SUITE_ZONE=next-task-{idx}\n", encoding="utf-8")
        (workspace / f"src_t{idx}.py").write_text("x=1\n", encoding="utf-8")
        return {
            "run_id": f"chain-{idx}", "status": "completed", "verdict": "PASS",
            "diff": f"--- /dev/null\n+++ b/src_t{idx}.py\n@@ -0,0 +1 @@\n+x=1\n",
            "usage": {"prompt_tokens": 100, "completion_tokens": 40, "calls": 2},
        }

    async def fake_gate(workspace, runtime_contract, **kwargs):
        assert kwargs["env"]["TEST_SUITE_ZONE"] == seen_zones[-1]
        return TaskGateResult(passed=True, command=["pytest", "-q"], exit_code=0, status="completed", summary="ok")

    result = asyncio.run(run_pipeline(tmp_path, run_ra=fake_ra, run_mas=fake_mas, run_gate=fake_gate))
    assert result["status"] == "completed"
    assert seen_zones == ["Asia/Ho_Chi_Minh", "next-task-1"]
    assert ra_calls == ["T1", "T2"]
    assert mas_calls[0]["level"] == "L1"
    assert mas_calls[0]["criteria"] == []  # T1 không có AC
    assert [item["id"] for item in mas_calls[1]["criteria"]] == ["FR-1.AC1"]  # AC Macro của T2 đi thẳng xuống Micro
    assert mas_calls[1]["level"] == "L3" and mas_calls[1]["topology"] == "star" and mas_calls[1]["hub"] == "llm"
    assert "src_t1.py" in mas_calls[1]["prompt"] and "T1" in mas_calls[1]["prompt"]
    assert mas_calls[0]["task_artifact"]["id"] == "T1"
    assert mas_calls[1]["task_artifact"]["id"] == "T2"
    assert [ac["id"] for ac in mas_calls[1]["task_artifact"]["acceptance_criteria"]] == ["FR-1.AC1"]
    assert mas_calls[1]["task_artifact"]["dependency_handoffs"][0]["task_id"] == "T1"
    assert mas_calls[1]["requirement_profile"]["summary"] == "Profile T2"

    state = OrchestrationArtifacts(tmp_path).load_state()
    assert state.tasks["T1"].status == "passed" and state.tasks["T2"].status == "passed"
    assert state.provenance["registry_version"]


def test_pipeline_stops_without_auto_escalation_on_gate_failure_and_supports_manual_retry(tmp_path: Path):
    _seed_approved_macro(tmp_path)
    attempts = []

    async def fake_ra(workspace, task_id, **kwargs):
        store = RaArtifacts(workspace)
        data = store.read_json("requirement_profile.json") or {"profiles": {}}
        data["profiles"][task_id] = {"task_id": task_id, "profile": [1, 1, 1, 1], "summary": "Simple", "inputs": {}}
        store.write_json("requirement_profile.json", data)
        return {"status": "done", "profile": [1, 1, 1, 1]}

    async def fake_mas(workspace, requirement, topology="chain", approval_handler=None, *, level="L3", **kwargs):
        attempts.append((level, topology))
        return {"run_id": f"chain-{len(attempts)}", "status": "completed", "verdict": "PASS", "diff": "", "usage": {}}

    gate_outcomes = [False, True, True]

    async def fake_gate(workspace, runtime_contract, **kwargs):
        passed = gate_outcomes.pop(0)
        return TaskGateResult(
            passed=passed, command=["pytest"], exit_code=0 if passed else 1,
            status="completed", summary="ok" if passed else "test failed",
        )

    first = asyncio.run(run_pipeline(tmp_path, run_ra=fake_ra, run_mas=fake_mas, run_gate=fake_gate))
    assert first["status"] == "failed" and first["failed_task"] == "T1"
    assert attempts == [("L1", "chain")]

    stopped = asyncio.run(run_pipeline(tmp_path, run_ra=fake_ra, run_mas=fake_mas, run_gate=fake_gate))
    assert stopped["status"] == "failed" and stopped["failed_task"] == "T1"
    assert len(attempts) == 1

    resumed = asyncio.run(run_single_task(tmp_path, "T1", force_level="L3", run_ra=fake_ra, run_mas=fake_mas, run_gate=fake_gate))
    assert resumed["status"] == "passed"
    final = asyncio.run(run_pipeline(tmp_path, run_ra=fake_ra, run_mas=fake_mas, run_gate=fake_gate))
    assert final["status"] == "completed"
    assert attempts == [("L1", "chain"), ("L3", "star"), ("L1", "chain")]


def test_cancelled_mid_task_preserves_completed_tasks_and_resumes_cleanly(tmp_path: Path):
    _seed_approved_macro(tmp_path)
    mas_calls = []

    async def fake_ra(workspace, task_id, **kwargs):
        store = RaArtifacts(workspace)
        data = store.read_json("requirement_profile.json") or {"profiles": {}}
        data["profiles"][task_id] = {"task_id": task_id, "profile": [2, 2, 2, 1], "summary": "Mod", "inputs": {}}
        store.write_json("requirement_profile.json", data)
        return {"status": "done", "profile": [2, 2, 2, 1]}

    should_cancel = {"T2": True}

    async def fake_mas(workspace, requirement, topology="chain", approval_handler=None, *, level="L3", **kwargs):
        tid = "T1" if "Init project" in requirement else "T2"
        mas_calls.append(tid)
        if tid == "T2" and should_cancel["T2"]:
            should_cancel["T2"] = False
            raise asyncio.CancelledError()
        return {"run_id": f"chain-{len(mas_calls)}", "status": "completed", "verdict": "PASS", "diff": "", "usage": {}}

    async def fake_gate(workspace, runtime_contract, **kwargs):
        return TaskGateResult(passed=True, command=["pytest"], exit_code=0, status="completed", summary="ok")

    with pytest.raises(asyncio.CancelledError):
        asyncio.run(run_pipeline(tmp_path, run_ra=fake_ra, run_mas=fake_mas, run_gate=fake_gate))

    state = OrchestrationArtifacts(tmp_path).load_state()
    assert state.tasks["T1"].status == "passed"
    assert state.tasks["T2"].status == "failed" and state.tasks["T2"].error == "cancelled"

    resumed = asyncio.run(run_pipeline(tmp_path, retry_failed=True, run_ra=fake_ra, run_mas=fake_mas, run_gate=fake_gate))
    assert resumed["status"] == "completed"
    assert mas_calls == ["T1", "T2", "T2"]


def test_mas_cli_run_local_forwards_optional_l3_and_model_kwargs(monkeypatch, tmp_path: Path):
    from raac import mas_cli

    seen = {}

    async def fake_execute(args, **kwargs):
        seen["args"] = args
        seen["kwargs"] = kwargs
        return {"status": "completed"}

    monkeypatch.setattr(mas_cli, "execute", fake_execute)
    res = asyncio.run(mas_cli.run_local(
        tmp_path,
        "req",
        topology="star",
        level="L3",
        model="m1",
        hub="rules",
        max_rounds=2,
        max_review_rounds=1,
        max_dispatches=6,
        task_artifact={"id": "T1", "goal": "demo"},
        requirement_profile={"security": {"score": 2, "confidence": 0.9}},
    ))
    assert res == {"status": "completed"}
    args = seen["args"]
    assert args.model == "m1"
    assert args.hub == "rules"
    assert args.max_rounds == 2
    assert args.max_review_rounds == 1
    assert args.max_dispatches == 6
    assert args.task_artifact == {"id": "T1", "goal": "demo"}
    assert args.requirement_profile["security"]["score"] == 2


def test_unhandled_mas_exception_marks_task_failed_and_ra_usage_not_double_counted(tmp_path: Path):
    artifacts = _seed_approved_macro(tmp_path)
    artifacts.add_usage("clarify", "run-1", {"prompt_tokens": 500, "completion_tokens": 100, "calls": 1})
    # Mirror real raac.ra.cli dual write of "analyze" usage into both stores.
    artifacts.add_usage("analyze", "run-1", {"prompt_tokens": 80, "completion_tokens": 20, "calls": 1})
    RaArtifacts(tmp_path).add_usage("analyze", "run-1", {"prompt_tokens": 80, "completion_tokens": 20, "calls": 1})

    async def fake_ra(workspace, task_id, **kwargs):
        store = RaArtifacts(workspace)
        data = store.read_json("requirement_profile.json") or {"profiles": {}}
        data["profiles"][task_id] = {"task_id": task_id, "profile": [1, 1, 1, 1], "summary": "Simple", "inputs": {}}
        store.write_json("requirement_profile.json", data)
        return {"status": "done", "profile": [1, 1, 1, 1]}

    async def exploding_mas(workspace, requirement, topology="chain", approval_handler=None, *, level="L3", **kwargs):
        raise RuntimeError("provider 502 [/boom]")

    custom_cfg = tmp_path / "custom_orch.yaml"
    custom_cfg.write_text("version: custom-v1\nmodel: ''\n", encoding="utf-8")

    with pytest.raises(RuntimeError, match="provider 502"):
        asyncio.run(run_pipeline(tmp_path, config_path=custom_cfg, run_ra=fake_ra, run_mas=exploding_mas))

    orch = OrchestrationArtifacts(tmp_path)
    state = orch.load_state()
    assert state.tasks["T1"].status == "failed"
    assert "RuntimeError" in (state.tasks["T1"].error or "")
    assert len(state.tasks["T1"].attempts) == 1
    assert any(k.endswith("custom_orch.yaml") for k in state.provenance["configs"])

    summary_md = orch.path(orch.SUMMARY_FILE).read_text(encoding="utf-8")
    assert "prompt 500 / completion 100 (1 calls)" in summary_md
    assert "prompt 80 / completion 20 (1 calls)" in summary_md


def test_pipeline_handoff_captures_non_coder_test_file_and_deletion(tmp_path: Path):
    _seed_approved_macro(tmp_path)
    (tmp_path / "obsolete.py").write_text("legacy = True\n", encoding="utf-8")
    prompts: list[str] = []

    async def fake_ra(workspace, task_id, **kwargs):
        store = RaArtifacts(workspace)
        data = store.read_json("requirement_profile.json") or {"profiles": {}}
        data["profiles"][task_id] = {"task_id": task_id, "profile": [1, 1, 1, 1], "summary": "Simple", "inputs": {}}
        store.write_json("requirement_profile.json", data)
        return {"status": "done", "profile": [1, 1, 1, 1]}

    async def fake_mas(workspace, requirement, topology="chain", approval_handler=None, *, level="L3", **kwargs):
        prompts.append(requirement)
        if len(prompts) == 1:
            (workspace / "tests").mkdir(exist_ok=True)
            (workspace / "tests/t1_generated.py").write_text("assert True\n", encoding="utf-8")
            (workspace / "obsolete.py").unlink()
            return {
                "run_id": "chain-t1", "status": "completed", "verdict": "PASS",
                "diff": "", "coder_summary": "Created tests and removed obsolete helper", "usage": {},
            }
        return {"run_id": "chain-t2", "status": "completed", "verdict": "PASS", "diff": "", "usage": {}}

    async def fake_gate(workspace, runtime_contract, **kwargs):
        return TaskGateResult(passed=True, command=["pytest"], exit_code=0, status="completed", summary="ok")

    res = asyncio.run(run_pipeline(tmp_path, run_ra=fake_ra, run_mas=fake_mas, run_gate=fake_gate))
    assert res["status"] == "completed"
    handoff = OrchestrationArtifacts(tmp_path).load_handoff("T1")
    assert handoff is not None
    assert handoff.changed_files == ["tests/t1_generated.py"]
    assert handoff.deleted_files == ["obsolete.py"]
    assert "Created tests" in handoff.notes
    assert "tests/t1_generated.py" in prompts[1] and "obsolete.py" in prompts[1]


def test_pipeline_supports_run_mas_callable_without_task_artifact_kwarg(tmp_path: Path):
    _seed_approved_macro(tmp_path)

    async def fake_ra(workspace, task_id, **kwargs):
        store = RaArtifacts(workspace)
        data = store.read_json("requirement_profile.json") or {"profiles": {}}
        data["profiles"][task_id] = {"task_id": task_id, "profile": [1, 1, 1, 1], "summary": "Simple", "inputs": {}}
        store.write_json("requirement_profile.json", data)
        return {"status": "done", "profile": [1, 1, 1, 1]}

    async def strict_fake_mas(workspace, requirement, topology="chain", approval_handler=None, *, level="L3",
                              stream=False, event_handler=None, model=None, hub=None):
        return {"run_id": f"chain-{level}", "status": "completed", "verdict": "PASS", "diff": "", "usage": {}}

    async def fake_gate(workspace, runtime_contract, **kwargs):
        return TaskGateResult(passed=True, command=["pytest"], exit_code=0, status="completed", summary="ok")

    res = asyncio.run(run_pipeline(tmp_path, run_ra=fake_ra, run_mas=strict_fake_mas, run_gate=fake_gate))
    assert res["status"] == "completed"


def test_pipeline_reuses_passed_tester_and_forces_gate_on_final_task(tmp_path: Path):
    from raac.orchestration.context import workspace_digest_hash, workspace_digests

    _seed_approved_macro(tmp_path)
    gate_calls: list[dict] = []

    async def fake_ra(workspace, task_id, **kwargs):
        store = RaArtifacts(workspace)
        data = store.read_json("requirement_profile.json") or {"profiles": {}}
        data["profiles"][task_id] = {"task_id": task_id, "profile": [1, 1, 1, 1], "summary": "Simple", "inputs": {}}
        store.write_json("requirement_profile.json", data)
        return {"status": "done", "profile": [1, 1, 1, 1]}

    step = {"count": 0}

    async def fake_mas(workspace, requirement, topology="chain", approval_handler=None, *, level="L3", **kwargs):
        step["count"] += 1
        (workspace / f"mod_{step['count']}.py").write_text("ok = True\n", encoding="utf-8")
        digest = workspace_digest_hash(workspace_digests(workspace))
        # Cả T1 và T2 Tester đều chỉ chạy scoped test (extends_contract=False):
        # T1 (không phải task cuối, không sửa file cũ) -> Gate tái sử dụng kết quả Tester.
        # T2 (task cuối pipeline) -> bắt buộc chạy full gate thật.
        return {
            "run_id": f"chain-{step['count']}",
            "status": "completed",
            "verdict": "PASS",
            "diff": "",
            "usage": {},
            "last_passed_test": {
                "command": ["pytest", f"tests/test_{step['count']}.py"],
                "cwd": ".",
                "matches_contract": False,
                "extends_contract": False,
                "tests_run": 3,
                "workspace_sha256": digest,
            },
        }

    async def fake_gate(workspace, runtime_contract, **kwargs):
        gate_calls.append({"task_id": kwargs.get("task_id"), "full_regression": kwargs.get("full_regression")})
        return TaskGateResult(passed=True, command=["pytest", "-q"], exit_code=0, status="completed", summary="ok")

    res = asyncio.run(run_pipeline(tmp_path, run_ra=fake_ra, run_mas=fake_mas, run_gate=fake_gate))
    assert res["status"] == "completed"
    assert gate_calls == [{"task_id": "T2", "full_regression": True}]
    state = OrchestrationArtifacts(tmp_path).load_state()
    assert state.tasks["T1"].gate_result["status"] == "reused_from_tester"
    assert state.tasks["T2"].gate_result["status"] == "completed"


def test_dirty_files_since_last_full_gate_stops_at_full_gate_and_collects_scoped_tasks(tmp_path: Path):
    from raac.orchestration.runner import _dirty_files_since_last_full_gate
    from raac.orchestration.store import HandoffNote

    store = OrchestrationArtifacts(tmp_path)
    tasks_data = {
        "execution_order": ["T1", "T2", "T3"],
        "tasks": [
            {"id": "T1", "title": "BE", "kind": "feature", "depends_on": []},
            {"id": "T2", "title": "FE1", "kind": "feature", "depends_on": ["T1"]},
            {"id": "T3", "title": "FE2", "kind": "feature", "depends_on": ["T2"]},
        ],
    }
    state = store.init_or_load(tasks_data, "sha", {"registry_version": "0.28.2"})
    state.tasks["T1"].status = "passed"
    state.tasks["T2"].status = "passed"
    store.save_handoff(HandoffNote(
        task_id="T1", title="BE", level="L1", changed_files=["backend/A.java"], created_at="now",
    ))
    store.save_handoff(HandoffNote(
        task_id="T2", title="FE1", level="L1", changed_files=["frontend/App.tsx"], created_at="now",
    ))

    # T1 đã chạy full gate không bỏ qua gói nào, T2 chỉ chạy frontend -> sang T3 chỉ còn frontend dirty.
    state.tasks["T1"].gate_result = {"passed": True, "status": "completed", "summary": "Task Gate passed (exit 0): ..."}
    state.tasks["T2"].gate_result = {"passed": True, "status": "completed", "summary": "Task Gate passed (exit 0; bỏ qua gói không đổi: backend): ..."}
    assert _dirty_files_since_last_full_gate(store, state, "T3", ["frontend/Page.tsx"]) == [
        "frontend/App.tsx", "frontend/Page.tsx",
    ]

    # Nếu T1 chỉ reuse scoped test (chưa chạy full gate) -> T3 gom cả backend/A.java để chạy đủ.
    state.tasks["T1"].gate_result = {"passed": True, "status": "reused_from_tester", "summary": "Task Gate reused passed Tester run (5 test(s), workspace unchanged)"}
    assert _dirty_files_since_last_full_gate(store, state, "T3", ["frontend/Page.tsx"]) == [
        "backend/A.java", "frontend/App.tsx", "frontend/Page.tsx",
    ]
