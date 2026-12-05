"""Kiểm thử cơ chế Reviewer đề xuất task tiên quyết (prerequisite_task) khi gặp lỗi ngoài phạm vi."""

import asyncio
from pathlib import Path
from typing import Any

import pytest
from pydantic import ValidationError

from raac.collaboration.levels.l1_fixed import L1Config, outcome
from raac.collaboration.levels.l3_collaboration.chain_nodes import ChainNodes
from raac.collaboration.levels.l3_collaboration.chain_state import (
    ChainLimits,
    ReviewReport,
    WorkItem,
    initial_chain_state,
)
from raac.collaboration.levels.l3_collaboration.hub_policy import hub_options
from raac.common.agent_contracts import PrerequisiteTaskProposal, ReviewerOutput, RoleHandoff
from raac.orchestration import runner
from raac.orchestration.config import OrchestrationConfig
from raac.orchestration.gate import TaskGateResult
from raac.orchestration.prerequisite import (
    MAX_PREREQUISITES_PER_TASK,
    PrerequisiteTaskError,
    insert_prerequisite_task,
)
from raac.orchestration.store import OrchestrationArtifacts, sha256_file
from raac.pre_executor import gate as macro_gate
from raac.pre_executor.artifacts import Artifacts
from raac.registry.loader import load_registry
from raac.webui.server import WebState

PROJECT_ROOT = Path(__file__).resolve().parents[2]


def _sample_proposal(**overrides: Any) -> dict[str, Any]:
    data = {
        "title": "Backend: Bổ sung route /staff và /staff/menu vào PageController",
        "goal": "Map GET /staff và /staff/menu sang forward:/index.html trong PageController.java, giữ nguyên HTTP Basic.",
        "target_paths": [
            "backend/src/main/java/vn/cafe/controller/PageController.java",
            "backend/src/test/java/vn/cafe/StaffMenuPageRoutingTest.java",
        ],
        "verification_scope": "mvn -f backend/pom.xml -Dtest=StaffMenuPageRoutingTest test",
        "reason": "T2 là task frontend-only nên không được sửa backend; route /staff/menu đang trả 404 sau khi đăng nhập.",
    }
    data.update(overrides)
    return data


def _make_workspace(tmp_path: Path) -> Path:
    ws = tmp_path / "ws"
    ws.mkdir()
    pre = Artifacts(ws)
    pre.save_request("App đặt cà phê QR gồm backend Spring Boot và frontend React.")
    pre.write_text("answers.md", "# Answers\n")
    pre.write_json("clarification.json", [])

    ba_spec = {
        "overview": {"summary": "Cafe QR", "product_goal": "Đặt món qua QR", "target_users": ["khách", "quầy"], "scope": ""},
        "features": [
            {"id": "F-1", "name": "Catalog", "description": "Menu", "priority": "high"},
            {"id": "F-2", "name": "Editor", "description": "Sửa menu", "priority": "medium"},
        ],
        "functional_requirements": [
            {
                "id": "FR-1", "feature_id": "F-1", "description": "Xem menu", "priority": "high",
                "source": {"ref": "request", "quote": "App đặt cà phê QR"},
                "acceptance_criteria": [{"id": "FR-1.AC1", "given": "a", "when": "b", "then": "c", "verification": "automated"}],
            },
            {
                "id": "FR-2", "feature_id": "F-2", "description": "Sửa menu", "priority": "medium",
                "source": {"ref": "request", "quote": "App đặt cà phê QR"},
                "acceptance_criteria": [{"id": "FR-2.AC1", "given": "a", "when": "b", "then": "c", "verification": "automated"}],
            },
        ],
        "non_functional_requirements": [],
        "external_integrations": [],
        "assumptions": [],
        "out_of_scope": [],
        "open_questions": [],
    }
    sa_data = {
        "summary": "Spring Boot + React",
        "tech_stack": {
            "language": {"name": "Java + JS", "version_constraint": "21", "reason": "ok"},
            "backend_framework": {"name": "Spring Boot", "version_constraint": "3.5.x", "reason": "ok"},
            "frontend_framework": {"name": "React", "version_constraint": "19.x", "reason": "ok"},
            "database": None,
            "libraries": [],
        },
        "files": [
            {"path": "backend/src/main/java/vn/cafe/controller/PageController.java", "purpose": "SPA routes", "module_id": "MOD-1", "kind": "source"},
            {"path": "frontend/src/staff/MenuEditor.jsx", "purpose": "Menu editor", "module_id": "MOD-2", "kind": "source"},
        ],
        "modules": [
            {"id": "MOD-1", "name": "backend", "path": "backend/src/main/java/vn/cafe", "responsibility": "Backend API", "feature_ids": ["F-1"], "depends_on": []},
            {"id": "MOD-2", "name": "frontend", "path": "frontend/src", "responsibility": "Frontend UI", "feature_ids": ["F-2"], "depends_on": ["MOD-1"]},
        ],
        "data_models": [],
        "api_contracts": [],
        "external_integrations": [],
        "security_architecture": {},
        "runtime_contract": {
            "runtime_versions": {"java": "21"},
            "package_manager": "maven/npm",
            "install_command": "echo install",
            "test_framework": "junit/playwright",
            "test_command": "echo test",
            "env_vars": {},
        },
        "global_constraints": [
            {"id": "CON-1", "category": "architecture", "rule": "Tách backend và frontend", "basis": "request"},
        ],
        "decisions": [],
        "open_assumptions": [],
    }
    tasks_data = {
        "schema_version": "tasks-v3",
        "summary": "2 task backend/frontend",
        "workspace_mode": "greenfield",
        "execution_order": ["T1", "T2"],
        "global_tech_stack": sa_data["tech_stack"],
        "global_runtime_contract": sa_data["runtime_contract"],
        "tasks": [
            {
                "id": "T1", "title": "Backend: Catalog", "kind": "feature", "goal": "Tạo backend",
                "depends_on": [], "acceptance_criteria_ids": ["FR-1.AC1"], "fr_ids": ["FR-1"], "feature_ids": ["F-1"],
                "nfr_ids": [], "module_ids": ["MOD-1"], "api_contract_ids": [], "data_model_ids": [],
                "constraint_ids": ["CON-1"],
                "target_paths": ["backend/src/main/java/vn/cafe/controller/PageController.java"],
                "verification_scope": "mvn test", "integration_notes": "", "open_assumptions": [],
                "context_slice": {
                    "features": [ba_spec["features"][0]],
                    "functional_requirements": [ba_spec["functional_requirements"][0]],
                    "manual_checks": [], "non_functional_requirements": [],
                    "modules": [sa_data["modules"][0]], "files": [sa_data["files"][0]],
                    "api_contracts": [], "data_models": [], "global_constraints": sa_data["global_constraints"],
                    "security_architecture": None, "external_integrations": [], "external_integration_specs": [],
                    "relevant_assumptions": [], "relevant_open_questions": [],
                },
            },
            {
                "id": "T2", "title": "Frontend: Menu editor", "kind": "feature", "goal": "Sửa menu trên giao diện",
                "depends_on": ["T1"], "acceptance_criteria_ids": ["FR-2.AC1"], "fr_ids": ["FR-2"], "feature_ids": ["F-2"],
                "nfr_ids": [], "module_ids": ["MOD-2"], "api_contract_ids": [], "data_model_ids": [],
                "constraint_ids": ["CON-1"],
                "target_paths": ["frontend/src/staff/MenuEditor.jsx"],
                "verification_scope": "playwright test", "integration_notes": "", "open_assumptions": [],
                "context_slice": {
                    "features": [ba_spec["features"][1]],
                    "functional_requirements": [ba_spec["functional_requirements"][1]],
                    "manual_checks": [], "non_functional_requirements": [],
                    "modules": [sa_data["modules"][1]], "files": [sa_data["files"][1]],
                    "api_contracts": [], "data_models": [], "global_constraints": sa_data["global_constraints"],
                    "security_architecture": None, "external_integrations": [], "external_integration_specs": [],
                    "relevant_assumptions": [], "relevant_open_questions": [],
                },
            },
        ],
        "open_questions": [],
    }
    pre.write_json("ba_spec.json", ba_spec)
    pre.write_json("solution_architecture.json", sa_data)
    pre.write_json("tasks.json", tasks_data)
    for flow in ("clarify", "business_analyst", "solution_architect", "project_manager"):
        macro_gate.approve(pre, flow)
    return ws


def test_reviewer_output_prerequisite_task_schema_rules():
    valid = ReviewerOutput.model_validate({
        "decision": "reject_final",
        "stop": True,
        "completion_status": "failed",
        "summary": "Blocked by missing /staff/menu route in backend PageController.",
        "blocking_failures": ["GET /staff/menu returns 404"],
        "comments": [{
            "file": "backend/src/main/java/vn/cafe/controller/PageController.java",
            "line": 8,
            "category": "runtime_entrypoint",
            "severity": "blocker",
            "message": "Map /staff and /staff/menu to forward:/index.html.",
        }],
        "covered_ac_ids": [],
        "prerequisite_task": _sample_proposal(),
    })
    assert valid.prerequisite_task is not None
    assert valid.prerequisite_task.target_paths[0].endswith("PageController.java")

    report = ReviewReport.model_validate({**valid.model_dump(), "patch_hash": "abc", "verdict": "REJECT", "blocking_issues": ["x"]})
    assert report.prerequisite_task is not None

    # Must not allow prerequisite_task on approve or request_changes
    with pytest.raises(ValidationError, match="decision=='reject_final'"):
        ReviewerOutput.model_validate({
            "decision": "request_changes",
            "stop": False,
            "completion_status": "needs_changes",
            "summary": "Need change",
            "blocking_failures": ["x"],
            "comments": [],
            "covered_ac_ids": [],
            "prerequisite_task": _sample_proposal(),
        })
    with pytest.raises(ValidationError, match="decision=='reject_final'"):
        ReviewerOutput.model_validate({
            "decision": "approve",
            "stop": True,
            "completion_status": "completed",
            "summary": "OK",
            "blocking_failures": [],
            "comments": [],
            "covered_ac_ids": [],
            "prerequisite_task": _sample_proposal(),
        })

    # Path traversal / absolute / .raac rejected
    for bad_path in ("../escape.java", "/etc/passwd", "C:\\win\\a.java", ".raac/pre_executor/tasks.json"):
        with pytest.raises(ValidationError):
            PrerequisiteTaskProposal.model_validate(_sample_proposal(target_paths=[bad_path]))


def test_reviewer_prompt_documents_prerequisite_task():
    reg = load_registry(PROJECT_ROOT / "registry")
    assert reg.get_role("reviewer").prompt_version == "chain-v10"
    prompt = " ".join(reg.prompts["reviewer"].split())
    assert "Out-of-scope upstream blocker (`prerequisite_task`)" in prompt
    assert 'decision: "reject_final"' in prompt
    assert "Always leave `prerequisite_task` as `null` for approvals" in prompt


def test_l3_chain_nodes_star_hub_and_l1_outcome_respect_prerequisite_task():
    proposal = _sample_proposal()
    review_payload = {
        "decision": "reject_final",
        "stop": True,
        "completion_status": "failed",
        "summary": "Blocked by out-of-scope backend route",
        "blocking_failures": ["GET /staff/menu returns 404"],
        "comments": [{
            "file": "backend/src/main/java/vn/cafe/controller/PageController.java",
            "line": 8,
            "category": "runtime_entrypoint",
            "severity": "blocker",
            "message": "Map /staff and /staff/menu",
        }],
        "covered_ac_ids": [],
        "prerequisite_task": proposal,
    }

    class _FakeRunner:
        async def __call__(self, role, req):
            assert role == "Reviewer"
            return RoleHandoff(review_payload, {"patch_hash": "h0"})

    state = initial_chain_state(
        WorkItem(run_id="r1", task_id="t1", work_id="t1", scope="task", requirement="Do T2", baseline_ref="base"),
        ChainLimits(max_rounds=2, hard_max_rounds=3, max_review_rounds=2, max_dispatches=10, timeout_seconds=30.0, agent_timeout_seconds=10.0),
        "chain_review_loop",
    )
    state.update({
        "spec": {"product_goal": "g"},
        "plan": {"steps": []},
        "patch": "",
        "patch_hash": "h0",
        "coder_evidence": [],
        "coder_summary": "blocked",
        "ac_catalog": {"FR-2.AC1": "desc"},
        "test_report": {
            "tests_to_run": ["t"], "results": [{"test": "t", "status": "failed", "details": "404"}],
            "verdict": "fail", "patch_hash": "h0", "status": "failed", "tests_run": 1, "failed": 1,
            "skipped": 0, "expected_failures": 0, "test_cases": ["t"], "summary": "failed",
            "covered_ac_ids": [], "blocking_issues": ["404"],
        },
        "rounds_completed": 1,
    })

    out = asyncio.run(ChainNodes(_FakeRunner()).reviewer(state))
    assert out["review_feedback"]["prerequisite_task"]["title"] == proposal["title"]
    assert out["verdict"] is None
    state["review_rounds"] = state["limits"]["max_review_rounds"]
    out = asyncio.run(ChainNodes(_FakeRunner()).reviewer(state))
    assert out["verdict"] == "REJECT"
    assert out["stop_reason"] == "prerequisite_task_requested"
    assert out["next_node"] == "result"
    assert out["review_report"]["prerequisite_task"]["title"] == proposal["title"]

    # Star hub finishes immediately even if tests_passed=False and coder rounds remain
    star_state = {
        "limits": {"max_rounds": 2, "max_review_rounds": 2},
        "round_number": 1,
        "rounds_completed": 1,
        "review_rounds": 0,
        "spec": {"x": 1},
        "plan": {"x": 1},
        "patch": "",
        "test_report": state["test_report"],
        "review_report": out["review_report"],
        "ac_catalog": {"FR-2.AC1": "desc"},
    }
    assert hub_options(star_state, tests_passed=False) == (["finish"], "finish")

    # L1 outcome also reports prerequisite_task_requested
    l1_out = outcome(
        {"rounds": 1, "test_results": {"verdict": "fail", "results": [{"test": "t", "status": "failed"}]}, "review": review_payload},
        L1Config(),
    )
    assert l1_out == {"status": "rejected", "verdict": "REJECT", "stop_reason": "prerequisite_task_requested"}


def test_run_pipeline_inserts_prerequisite_task_runs_it_then_retries_blocked_task(tmp_path: Path):
    ws = _make_workspace(tmp_path)
    events: list[dict[str, Any]] = []
    executed: list[str] = []
    prompts_by_call: list[tuple[str, str]] = []
    t2_calls = 0
    retry_check = "Open the staff menu from the authenticated frontend."

    async def fake_mas(workspace, prompt, **kwargs):
        nonlocal t2_calls
        # Xác định task hiện tại từ dòng "# Task Tn:"
        tid = next(line.split()[2].rstrip(":") for line in prompt.splitlines() if line.startswith("# Task "))
        executed.append(tid)
        prompts_by_call.append((tid, prompt))
        if tid == "T1":
            return {"run_id": "chain-t1", "status": "completed", "verdict": "PASS", "diff": "", "usage": {"calls": 1}}
        if tid == "T2" and t2_calls == 0:
            t2_calls += 1
            return {
                "run_id": "chain-t2-blocked",
                "status": "rejected",
                "verdict": "REJECT",
                "stop_reason": "prerequisite_task_requested",
                "review_report": {
                    "decision": "reject_final",
                    "stop": True,
                    "completion_status": "failed",
                    "summary": "Backend thiếu route /staff/menu",
                    "blocking_failures": ["GET /staff/menu -> 404"],
                    "comments": [],
                    "covered_ac_ids": [],
                    "prerequisite_task": _sample_proposal(retry_verification=retry_check),
                },
                "usage": {"calls": 3},
            }
        if tid == "T3":
            assert retry_check not in prompt
            assert kwargs["acceptance_criteria"] == [
                {"id": "AC-LOCAL", "description": _sample_proposal()["verification_scope"]}
            ]
            # Task tiên quyết sửa PageController.java
            return {
                "run_id": "chain-t3-fix",
                "status": "completed",
                "verdict": "PASS",
                "diff": "--- a/backend/src/main/java/vn/cafe/controller/PageController.java\n+++ b/backend/src/main/java/vn/cafe/controller/PageController.java\n@@ -1 +1 @@\n-old\n+new\n",
                "coder_summary": "Mapped /staff and /staff/menu",
                "usage": {"calls": 2},
            }
        # Lượt 2 của T2 sau khi T3 đã PASS
        assert tid == "T2" and t2_calls == 1
        assert retry_check in prompt
        assert {"id": "AC-RETRY-T3", "description": retry_check} in kwargs["acceptance_criteria"]
        return {"run_id": "chain-t2-pass", "status": "completed", "verdict": "PASS", "diff": "", "usage": {"calls": 2}}

    async def fake_gate(workspace, runtime_contract, **kwargs):
        return TaskGateResult(passed=True, exit_code=0, status="completed", summary="ok")

    cfg = OrchestrationConfig()
    res = asyncio.run(runner.run_pipeline(
        ws,
        config=cfg,
        force_level="L3",
        topology="chain_review_loop",
        auto_approve=True,
        allow_missing_env=True,
        on_task_event=events.append,
        run_mas=fake_mas,
        run_gate=fake_gate,
        detect=lambda: {},
        project=PROJECT_ROOT,
    ))

    assert res["status"] == "completed"
    assert executed == ["T1", "T2", "T3", "T2"]
    assert res["completed_tasks"] == ["T1", "T3", "T2"]

    # Kiểm tra sự kiện tạo task tiên quyết
    created_events = [e for e in events if e.get("event") == "task_prerequisite_created"]
    assert len(created_events) == 1
    assert created_events[0]["task_id"] == "T2"
    assert created_events[0]["prerequisite_task_id"] == "T3"

    # Kiểm tra prompt lượt 2 của T2 có nhận handoff của T3
    second_t2_prompt = prompts_by_call[-1][1]
    assert "chain-t3-fix" in second_t2_prompt and "Mapped /staff and /staff/menu" in second_t2_prompt

    # Kiểm tra tasks.json, approvals.json và state.json hoàn toàn đồng bộ
    pre = Artifacts(ws)
    assert macro_gate.state(pre, "project_manager") == "approved"
    tasks_doc = pre.read_json("tasks.json")
    assert tasks_doc["execution_order"] == ["T1", "T3", "T2"]
    t3_doc = next(item for item in tasks_doc["tasks"] if item["id"] == "T3")
    t2_doc = next(item for item in tasks_doc["tasks"] if item["id"] == "T2")
    assert t3_doc["prerequisite_for"] == "T2"
    assert t3_doc["module_ids"] == ["MOD-1"]
    assert t3_doc["depends_on"] == ["T1"]
    assert t3_doc["acceptance_criteria_ids"] == []
    assert t2_doc["depends_on"] == ["T1", "T3"]

    store = OrchestrationArtifacts(ws)
    state = store.load_state()
    assert state is not None
    assert state.tasks_sha256 == sha256_file(pre.path("tasks.json"))
    assert state.execution_order == ["T1", "T3", "T2"]
    assert len(state.tasks["T2"].attempts) == 2
    assert state.tasks["T3"].status == "passed"
    assert state.tasks["T3"].prerequisite_for == "T2"

    # Kiểm tra WebUI /api/tasks lộ đúng thứ tự và prerequisite_for
    web = WebState(ws, project=PROJECT_ROOT)
    view = web.tasks()
    assert [row["id"] for row in view["tasks"]] == ["T1", "T3", "T2"]
    assert view["tasks"][1]["prerequisite_for"] == "T2"


def test_prerequisite_task_guardrails_reject_in_scope_nested_and_exceeding_cap(tmp_path: Path):
    ws = _make_workspace(tmp_path)
    pre = Artifacts(ws)
    tasks_data = pre.read_json("tasks.json")
    store = OrchestrationArtifacts(ws)
    state = store.init_or_load(tasks_data, sha256_file(pre.path("tasks.json")), {"registry_version": "0.25.0"})

    # 1. Đề xuất đường dẫn nằm hoàn toàn trong phạm vi T2 -> từ chối
    with pytest.raises(PrerequisiteTaskError, match="nằm trong phạm vi task hiện tại"):
        insert_prerequisite_task(
            ws, pre, store, state, tasks_data, "T2",
            _sample_proposal(target_paths=["frontend/src/staff/MenuEditor.jsx"]),
        )

    # 2. Tạo thành công tối đa MAX_PREREQUISITES_PER_TASK lần cho T2
    for idx in range(MAX_PREREQUISITES_PER_TASK):
        created = insert_prerequisite_task(
            ws, pre, store, state, tasks_data, "T2",
            _sample_proposal(title=f"Fix {idx + 1}"),
        )
        assert created["prerequisite_for"] == "T2"

    # 3. Task tiên quyết (T3) không được phép sinh thêm task tiên quyết lồng nhau
    with pytest.raises(PrerequisiteTaskError, match="lồng nhau"):
        insert_prerequisite_task(
            ws, pre, store, state, tasks_data, "T3",
            _sample_proposal(target_paths=["backend/src/main/java/vn/cafe/config/SecurityConfig.java"]),
        )

    # 4. Vượt quá giới hạn MAX_PREREQUISITES_PER_TASK cho T2 -> từ chối
    with pytest.raises(PrerequisiteTaskError, match="giới hạn tối đa"):
        insert_prerequisite_task(
            ws, pre, store, state, tasks_data, "T2",
            _sample_proposal(title="Fix 3"),
        )
