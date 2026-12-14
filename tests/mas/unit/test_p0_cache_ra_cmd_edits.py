"""Kiểm chứng 4 hạng mục P0:
1. Đóng băng 100% tools_schema, msg[0], msg[1] (sort_keys), đẩy immutable_contract lên đầu, chuyển trạng thái động xuống cuối (bỏ seconds_left).
2. Bỏ gọi RA khi force_level đang bật (trừ always_run_ra=True).
3. Hiệu chỉnh bộ ước lượng token theo model (cắt output run_command đã gỡ cùng context compaction).
4. Gỡ apply_patch khỏi Coder, nâng cấp replace_text (multi-edit) và thêm batch JSON edit_files / replace_texts.
"""

import asyncio
import json
import time
from pathlib import Path
from types import SimpleNamespace

import httpx
import pytest

from raac.collaboration.levels.l3_collaboration.chain_handoff import (
    IMMUTABLE_CONTRACT_HEADING,
    extract_immutable_contract,
    prepare_role_request,
)
from raac.harness.layer1_lifecycle import AgentRunner
from raac.harness.layer2_core.context_metrics import (
    chars_per_token_for_model,
    common_prefix_length,
    estimate_tokens,
    request_metrics,
)
from raac.harness.layer2_core.prompt_hydrator import hydrate_messages, serialize_task_message
from raac.harness.layer3_execution.tool_orchestrator import ToolOrchestrator
from raac.harness.layer3_execution.tools.workspace import WorkspaceTools
from raac.llm.client import LLMClient
from raac.llm.config import LLMConfig
from raac.orchestration.context import build_micro_prompt
from raac.orchestration.controller import ControllerRules, decide
from raac.orchestration.gate import TaskGateResult
from raac.orchestration.runner import run_pipeline, run_single_task
from raac.orchestration.store import OrchestrationArtifacts
from raac.pre_executor import gate as macro_gate
from raac.pre_executor.artifacts import Artifacts
from raac.pre_executor.flows import project_manager
from raac.ra.cli import RaArtifacts
from raac.registry.loader import load_registry

ROOT = Path(__file__).resolve().parents[3]


def _make_workspace(tmp_path: Path) -> WorkspaceTools:
    project = tmp_path / "proj"
    (project / "repo").mkdir(parents=True)
    (project / "requirement").mkdir()
    (project / "requirement/user_chat.txt").write_text("Fix app", encoding="utf-8")
    (project / "repo/app.py").write_text("a = 1\nb = 2\nc = 3\n", encoding="utf-8")
    (project / "repo/util.py").write_text("x = 10\ny = 20\n", encoding="utf-8")
    return WorkspaceTools(project, SimpleNamespace())


# ---------------------------------------------------------------- 1. Prefix freeze & immutable_contract hoisting


def test_task_message_puts_stable_fields_before_round_state_so_rounds_share_a_prefix():
    task = {"id": "T1", "global_contract": {"files": [{"path": "a.py"}]}, "acceptance_criteria": [{"id": "AC1"}]}
    def round_request(number, report):
        return {"run_id": "r", "task_id": "T1", "round": number, "incoming_message": {"from": "Tester"},
                "repository_files": ["a.py", f"t{number}.py"], "output_schema": {"type": "object"},
                "artifacts": {"coder_evidence": [{"round": number}], "task": task, "spec": {"s": 1},
                              "plan": {"steps": []}, "test_report": report}}
    first = serialize_task_message(round_request(1, None))
    second = serialize_task_message(round_request(2, {"failed": 1}))
    assert list(json.loads(first)) == ["run_id", "task_id", "output_schema", "artifacts",
                                       "incoming_message", "repository_files", "round"]
    assert list(json.loads(first)["artifacts"]) == ["task", "spec", "plan", "coder_evidence", "test_report"]
    shared = common_prefix_length(first, second)
    # Everything up to the first round-specific artifact is byte-identical between rounds.
    assert first[:shared].endswith('"plan":{"steps":[]},"coder_evidence":[{"round":')


def test_immutable_contract_hoisted_first_across_all_roles_and_tasks():
    registry = load_registry(ROOT / "registry")
    tasks_data = {
        "global_tech_stack": {"language": {"name": "Java", "version_constraint": "21"}},
        "global_runtime_contract": {"test_framework": "maven", "test_command": "mvnw test"},
    }
    t1 = {
        "id": "T1", "title": "Auth", "kind": "bootstrap", "goal": "Auth backend",
        "depends_on": [], "target_paths": ["backend/"], "verification_scope": "auth tests",
        "context_slice": {
            "global_constraints": [{"id": "CON-1", "category": "architecture", "rule": "Separate FE/BE"}],
            "api_contracts": [{"id": "API-1", "signature": "POST /api/login"}],
            "data_models": [{"id": "DM-1", "name": "User"}],
            "modules": [{"id": "MOD-1", "name": "accounts"}],
            "files": [{"path": "backend/Auth.java"}],
            "functional_requirements": [],
        },
    }
    t2 = {
        "id": "T2", "title": "Courses", "kind": "feature", "goal": "Course backend",
        "depends_on": ["T1"], "target_paths": ["backend/courses/"], "verification_scope": "course tests",
        "context_slice": {
            "global_constraints": [{"id": "CON-1", "category": "architecture", "rule": "Separate FE/BE"}],
            "api_contracts": [{"id": "API-2", "signature": "POST /api/courses"}],
            "data_models": [{"id": "DM-2", "name": "Course"}],
            "modules": [{"id": "MOD-2", "name": "courses"}],
            "files": [{"path": "backend/Course.java"}],
            "functional_requirements": [],
        },
    }
    dec = decide(None, ControllerRules(), force_level="L3")
    p1 = build_micro_prompt(t1, tasks_data, repo_snapshot={}, dependency_handoffs=[], decision=dec)
    p2 = build_micro_prompt(t2, tasks_data, repo_snapshot={}, dependency_handoffs=[], decision=dec)

    assert p1.startswith(IMMUTABLE_CONTRACT_HEADING)
    assert p2.startswith(IMMUTABLE_CONTRACT_HEADING)
    # Phần hợp đồng toàn dự án (global_tech_stack, global_runtime_contract, global_constraints) trùng nhau từng byte giữa T1 và T2.
    shared_prefix_len = 0
    for ch1, ch2 in zip(p1, p2):
        if ch1 != ch2:
            break
        shared_prefix_len += 1
    assert '"global_tech_stack"' in p1[:shared_prefix_len]
    assert '"global_runtime_contract"' in p1[:shared_prefix_len]
    assert '"global_constraints"' in p1[:shared_prefix_len]

    extracted = extract_immutable_contract(p1)
    assert extracted is not None and "# Task T1:" not in extracted and '"API-1"' in extracted

    # Khi hydrate cho mọi role (Analyst dùng requirement, Planner/Coder/Tester/Reviewer dùng artifacts.immutable_contract),
    # khóa đầu tiên ở byte 0 của msg[1] luôn là `{"immutable_contract":...}` và trùng khớp chính xác!
    base_req = {
        "run_id": "r1", "task_id": "t1", "work_id": "w1", "scope": "task",
        "requirement": p1,
        "artifacts": {"spec": {"product_goal": "g"}, "ac_catalog": {"AC1": "x"}},
    }
    prefixes = {}
    for role_name in ("Analyst", "Planner", "Coder", "Tester", "Reviewer"):
        role_req = prepare_role_request(base_req, role=role_name)
        msgs = hydrate_messages(registry.get(role_name), role_req)
        raw = msgs[1]["content"]
        assert raw.startswith('{"immutable_contract":'), f"{role_name} did not hoist immutable_contract first"
        parsed = json.loads(raw)
        assert parsed["immutable_contract"] == extracted
        prefixes[role_name] = json.dumps(parsed["immutable_contract"], ensure_ascii=False, separators=(",", ":"))
    assert len(set(prefixes.values())) == 1

    # Tính tất định: đổi thứ tự khóa đầu vào không làm đổi chuỗi msg[1].
    s1 = serialize_task_message({"z": 1, "a": {"k2": 2, "k1": 1}})
    s2 = serialize_task_message({"a": {"k1": 1, "k2": 2}, "z": 1})
    assert s1 == s2 == '{"a":{"k1":1,"k2":2},"z":1}'


@pytest.mark.asyncio
async def test_prefix_stays_100_percent_frozen_across_coder_turns_and_no_seconds_left(tmp_path):
    workspace = _make_workspace(tmp_path)
    tools = ToolOrchestrator(workspace)
    registry = load_registry(ROOT / "registry")
    contract = f"{IMMUTABLE_CONTRACT_HEADING}\n```json\n{{\"global_tech_stack\": {{\"language\": \"Python\"}}}}\n```"
    notes = {
        "conclusions": [{"statement": "Found app.py", "evidence": ["app.py:1"]}],
        "ruled_out": [],
        "next_steps": ["Update app.py"],
    }

    def tc(cid, name, args):
        return {
            "role": "assistant", "content": None,
            "tool_calls": [{"id": cid, "type": "function", "function": {"name": name, "arguments": json.dumps(args)}}],
        }

    replies = [
        tc("c1", "read_file", {"path": "app.py"}),
        tc("c2", "update_memory", notes),
        tc("c3", "replace_text", {"path": "app.py", "old_text": "a = 1", "new_text": "a = 9"}),
        {"role": "assistant", "content": json.dumps({"summary": "updated a", "blockers": []})},
    ]
    seen = []

    def handler(req):
        seen.append(json.loads(req.content))
        msg = replies.pop(0)
        return httpx.Response(200, json={
            "model": "cx/gpt-6.2-sol",
            "choices": [{"finish_reason": "tool_calls" if msg.get("tool_calls") else "stop", "message": msg}],
            "usage": {"prompt_tokens": 100, "completion_tokens": 20},
        })

    client = LLMClient(
        LLMConfig(model="cx/gpt-6.2-sol", profiles={k: {"model": "cx/gpt-6.2-sol"} for k in registry.roles}),
        log_path=tmp_path / "llm.jsonl",
        transport=httpx.MockTransport(handler),
        trace_content=True,
    )
    req = {
        "run_id": "freeze-run", "task_id": "t1", "work_id": "w1", "scope": "task", "round": 1,
        "baseline_ref": workspace.baseline_ref,
        "artifacts": {"immutable_contract": contract, "plan": {"steps": [{"id": 1, "description": "edit"}]}},
        "deadline_at": time.time() + 3600,  # còn rất nhiều thời gian -> không báo deadline near
        "output_schema": {},
    }
    try:
        runner = AgentRunner(registry, client, tools, provenance={})
        await runner("Coder", req)
    finally:
        await client.aclose()

    assert len(seen) == 4
    # tools_schema, msg[0], msg[1] bất biến 100% giữa mọi lượt gọi!
    assert len({json.dumps(call["tools"], sort_keys=True) for call in seen}) == 1
    assert len({call["messages"][0]["content"] for call in seen}) == 1
    assert len({call["messages"][1]["content"] for call in seen}) == 1
    assert seen[0]["messages"][1]["content"].startswith('{"immutable_contract":')

    # Không có seconds_left hay Deadline is near ở bất kỳ đâu; các lượt thường không chèn Harness note làm vỡ prefix!
    for idx, call in enumerate(seen):
        assert "seconds_left" not in json.dumps(call)
        assert "Runtime progress: {" not in call["messages"][0]["content"]
        assert "Deadline is near" not in call["messages"][-1]["content"]
        if idx > 0:
            prev_msgs = seen[idx - 1]["messages"]
            assert call["messages"][:len(prev_msgs)] == prev_msgs
    # update_memory đã bị gỡ (trả ToolNotAllowed), prefix bất biến 100% giữa mọi lượt gọi.
    assert "ToolNotAllowed" in seen[2]["messages"][-1]["content"]
    assert "apply_patch" not in [t["function"]["name"] for t in seen[0]["tools"]]


# ---------------------------------------------------------------- 2. Skip RA when force_level is set


def _seed_macro(workspace: Path) -> None:
    artifacts = Artifacts(workspace)
    artifacts.save_request("Build service")
    artifacts.write_text("answers.md", "Q1: Stack?\nA: Python\n")
    macro_gate.approve(artifacts, "clarify")
    ba_spec = {
        "overview": "Service", "features": [{"id": "F-1", "name": "Core", "priority": "high"}],
        "functional_requirements": [{
            "id": "FR-1", "feature_id": "F-1", "description": "Run",
            "acceptance_criteria": [{"id": "FR-1.AC1", "given": "a", "when": "b", "then": "c"}],
        }],
        "non_functional_requirements": [], "external_integrations": [], "assumptions": [],
        "out_of_scope": [], "open_questions": [],
    }
    artifacts.write_json("ba_spec.json", ba_spec)
    macro_gate.approve(artifacts, "business_analyst")
    sa_data = {
        "summary": "Python",
        "tech_stack": {"language": {"name": "Python", "version": "3.11"}},
        "modules": [{"id": "MOD-1", "name": "core", "path": "src", "responsibility": "base", "depends_on": []}],
        "files": [{"path": "src/app.py", "purpose": "main", "module_id": "MOD-1", "kind": "source"}],
        "data_models": [], "api_contracts": [], "security_architecture": {},
        "runtime_contract": {
            "runtime_versions": {"python": ">=3.11"}, "package_manager": "pip",
            "install_command": "pip install -e .", "test_framework": "pytest", "test_command": "pytest -q",
        },
        "global_constraints": [], "decisions": [], "open_assumptions": [],
    }
    artifacts.write_json("solution_architecture.json", sa_data)
    macro_gate.approve(artifacts, "solution_architect")
    pm_output = {
        "summary": "1 task",
        "tasks": [{
            "id": "T1", "title": "Core", "kind": "bootstrap", "goal": "Build core",
            "depends_on": [], "acceptance_criteria_ids": ["FR-1.AC1"], "nfr_ids": [],
            "module_ids": ["MOD-1"], "api_contract_ids": [], "data_model_ids": [],
            "constraint_ids": [], "target_paths": ["src/"], "verification_scope": "pytest",
            "integration_notes": "", "open_assumptions": [],
        }],
        "open_questions": [],
    }
    artifacts.write_json("tasks.json", project_manager.hydrate(pm_output, ba_spec, sa_data, "greenfield"))
    macro_gate.approve(artifacts, "project_manager")


def test_force_level_skips_ra_by_default_and_honors_always_run_ra(tmp_path):
    ws1 = tmp_path / "skip_ra"
    ws1.mkdir()
    _seed_macro(ws1)
    ra_calls, events = [], []

    async def fake_ra(workspace, task_id, **kwargs):
        ra_calls.append(task_id)
        store = RaArtifacts(workspace)
        data = store.read_json("requirement_profile.json") or {"profiles": {}}
        data["profiles"][task_id] = {"task_id": task_id, "profile": [2, 2, 2, 2], "summary": "RA", "inputs": {}}
        store.write_json("requirement_profile.json", data)
        return {"status": "done"}

    async def fake_mas(workspace, requirement, topology="chain", approval_handler=None, *, level="L3", **kwargs):
        assert requirement.startswith(IMMUTABLE_CONTRACT_HEADING)
        return {"run_id": "chain-skip", "status": "completed", "verdict": "PASS", "diff": "", "usage": {}}

    async def fake_gate(workspace, runtime_contract, **kwargs):
        return TaskGateResult(passed=True, command=["pytest"], exit_code=0, status="completed", summary="ok")

    res = asyncio.run(run_pipeline(
        ws1, force_level="L3", run_ra=fake_ra, run_mas=fake_mas, run_gate=fake_gate,
        on_task_event=events.append,
    ))
    assert res["status"] == "completed"
    assert ra_calls == []
    assert any(ev["event"] == "task_ra_skipped" and ev["force_level"] == "L3" for ev in events)
    state = OrchestrationArtifacts(ws1).load_state()
    assert state.tasks["T1"].profile is None
    assert state.tasks["T1"].decision["level"] == "L3"
    assert state.tasks["T1"].decision["forced"] is True

    # Khi bật always_run_ra=True (benchmark thu thập profile), RA vẫn chạy dù đang ép level.
    ws2 = tmp_path / "always_ra"
    ws2.mkdir()
    _seed_macro(ws2)
    res2 = asyncio.run(run_single_task(
        ws2, "T1", force_level="L3", always_run_ra=True,
        run_ra=fake_ra, run_mas=fake_mas, run_gate=fake_gate,
    ))
    assert res2["status"] == "passed"
    assert ra_calls == ["T1"]


def _ra_fakes(ra_error=None, save=True, profile=(2, 2, 2, 2)):
    """RA/MAS/gate doubles that record what they were called with."""
    calls = {"ra": [], "mas": []}

    async def ra(workspace, task_id, **kwargs):
        calls["ra"].append(task_id)
        if ra_error is not None:
            raise ra_error
        if save:
            store = RaArtifacts(workspace)
            data = store.read_json("requirement_profile.json") or {"profiles": {}}
            data["profiles"][task_id] = {"task_id": task_id, "profile": list(profile), "summary": "RA", "inputs": {}}
            store.write_json("requirement_profile.json", data)
        return {"status": "done"}

    async def mas(workspace, requirement, topology="chain", approval_handler=None, *, level="L3", **kwargs):
        calls["mas"].append((level, kwargs.get("requirement_profile")))
        return {"run_id": "chain-ra", "status": "completed", "verdict": "PASS", "diff": "", "usage": {}}

    async def gate(workspace, runtime_contract, **kwargs):
        return TaskGateResult(passed=True, command=["pytest"], exit_code=0, status="completed", summary="ok")

    return calls, {"run_ra": ra, "run_mas": mas, "run_gate": gate}


@pytest.mark.parametrize("level", ["L2", "L4"])
def test_forced_profile_levels_always_run_ra(tmp_path, level):
    _seed_macro(tmp_path)
    calls, fakes = _ra_fakes()
    res = asyncio.run(run_single_task(tmp_path, "T1", force_level=level, **fakes))
    assert res["status"] == "passed" and calls["ra"] == ["T1"]
    assert calls["mas"][0][0] == level and calls["mas"][0][1]["profile"] == [2, 2, 2, 2]
    assert OrchestrationArtifacts(tmp_path).load_state().tasks["T1"].decision["level"] == level


def test_forced_profile_level_reuses_fresh_profile(tmp_path, monkeypatch):
    _seed_macro(tmp_path)
    RaArtifacts(tmp_path).write_json("requirement_profile.json", {"profiles": {"T1": {
        "task_id": "T1", "profile": [3, 3, 3, 3], "summary": "saved", "inputs": {}}}})
    monkeypatch.setattr("raac.orchestration.runner.ra_analyze.stale", lambda *a, **k: False)
    calls, fakes = _ra_fakes()
    res = asyncio.run(run_single_task(tmp_path, "T1", force_level="L2", **fakes))
    assert res["status"] == "passed" and calls["ra"] == []
    assert calls["mas"][0][1]["profile"] == [3, 3, 3, 3]


@pytest.mark.parametrize("ra", ["raises", "saves_nothing"])
def test_ra_failure_fails_the_task_without_calling_agents(tmp_path, ra):
    _seed_macro(tmp_path)
    calls, fakes = _ra_fakes(RuntimeError("boom") if ra == "raises" else None, save=False)
    events = []
    res = asyncio.run(run_single_task(tmp_path, "T1", force_level="L4", on_task_event=events.append, **fakes))
    assert res["status"] == "failed" and res["error"].startswith("requirement_profile_missing")
    assert calls["mas"] == []
    rec = OrchestrationArtifacts(tmp_path).load_state().tasks["T1"]
    assert rec.status == "failed" and rec.error.startswith("requirement_profile_missing")
    assert any(e["event"] == "task_failed" and e["error"].startswith("requirement_profile_missing") for e in events)


def test_retry_after_ra_failure_calls_ra_again(tmp_path):
    _seed_macro(tmp_path)
    failed_calls, failing = _ra_fakes(RuntimeError("boom"))
    assert asyncio.run(run_single_task(tmp_path, "T1", force_level="L2", **failing))["status"] == "failed"
    calls, fakes = _ra_fakes()
    assert asyncio.run(run_single_task(tmp_path, "T1", force_level="L2", **fakes))["status"] == "passed"
    assert failed_calls["ra"] == ["T1"] and calls["ra"] == ["T1"]


def test_auto_mode_ra_failure_is_a_failed_task(tmp_path):
    _seed_macro(tmp_path)
    calls, fakes = _ra_fakes(RuntimeError("boom"))
    res = asyncio.run(run_pipeline(tmp_path, **fakes))
    assert res["status"] == "failed" and str(res.get("reason")).startswith("requirement_profile_missing")
    assert calls["mas"] == []


def test_auto_mode_picks_l4_for_two_high_axes(tmp_path):
    _seed_macro(tmp_path)
    calls, fakes = _ra_fakes(profile=(4, 2, 4, 2))
    res = asyncio.run(run_single_task(tmp_path, "T1", **fakes))
    assert res["status"] == "passed"
    assert calls["mas"][0][0] == "L4" and calls["mas"][0][1]["profile"] == [4, 2, 4, 2]
    decision = OrchestrationArtifacts(tmp_path).load_state().tasks["T1"].decision
    assert (decision["level"], decision["rule_matched"], decision["forced"]) == ("L4", "l4_multi_axis", False)


def test_cancel_during_ra_is_still_cancelled(tmp_path):
    _seed_macro(tmp_path)
    _, fakes = _ra_fakes(asyncio.CancelledError())
    with pytest.raises(asyncio.CancelledError):
        asyncio.run(run_single_task(tmp_path, "T1", force_level="L2", **fakes))
    assert OrchestrationArtifacts(tmp_path).load_state().tasks["T1"].error == "cancelled"


# ---------------------------------------------------------------- 3. Calibrated token estimator


def test_token_estimator_calibrates_by_model_family():
    assert chars_per_token_for_model(None) == (4.0, "json-chars-div4-v1")
    assert chars_per_token_for_model("mock") == (4.0, "json-chars-div4-v1")
    assert chars_per_token_for_model("cc/claude-sonnet-5-5") == (2.1, "model-calibrated-chars-div2.1-v1")
    assert chars_per_token_for_model("anthropic/claude-opus-5-5") == (2.1, "model-calibrated-chars-div2.1-v1")
    assert chars_per_token_for_model("cx/gpt-6.2-sol") == (3.5, "model-calibrated-chars-div3.5-v1")
    assert chars_per_token_for_model("gemini-2.5-pro") == (3.2, "model-calibrated-chars-div3.2-v1")

    sample = "x" * 2100
    assert estimate_tokens(sample, model="cc/claude-sonnet-5-5") == 1000
    assert estimate_tokens(sample, model="cx/gpt-6.2-sol") == 600
    assert estimate_tokens(sample, model=None) == 525

    msgs = [{"role": "system", "content": sample}]
    m_claude = request_metrics(msgs, [], model="cc/claude-sonnet-5-5")
    m_gpt = request_metrics(msgs, [], model="cx/gpt-6.2-sol")
    assert m_claude["estimator"] == "model-calibrated-chars-div2.1-v1"
    assert m_gpt["estimator"] == "model-calibrated-chars-div3.5-v1"
    assert m_claude["total"]["estimated_tokens"] > m_gpt["total"]["estimated_tokens"]


# ---------------------------------------------------------------- 4. No apply_patch + multi-edit replace_text + batch JSON tools


@pytest.mark.asyncio
async def test_apply_patch_removed_from_coder_and_batch_json_edit_tools_work(tmp_path):
    workspace = _make_workspace(tmp_path)
    tools = ToolOrchestrator(workspace)
    registry = load_registry(ROOT / "registry")
    coder = registry.get("Coder")
    tester = registry.get("Tester")

    # 1) apply_patch và các batch tools (read_files, run_commands, edit_files, replace_texts) đã bị gỡ khỏi Coder.
    removed_tools = {"apply_patch", "read_files", "run_commands", "edit_files", "replace_texts"}
    assert not (removed_tools & set(coder.spec.tools))
    decl_names = {d["function"]["name"] for d in tools.declarations(coder)}
    assert not (removed_tools & decl_names)

    for forbidden in ("apply_patch", "read_files", "run_commands", "edit_files", "replace_texts"):
        denied = await tools.execute(coder, forbidden, {})
        assert denied["ok"] is False and denied["error_kind"] == "ToolNotAllowed"

    # 2) replace_text hỗ trợ nhiều đoạn sửa `edits` trong cùng 1 file (atomic nếu 1 đoạn lệch).
    conflict = await tools.execute(coder, "replace_text", {
        "path": "app.py",
        "edits": [
            {"old_text": "a = 1", "new_text": "a = 10"},
            {"old_text": "missing_line", "new_text": "nope"},
        ],
    })
    assert conflict["ok"] is False and conflict["error_kind"] == "EditConflict" and conflict["edit_index"] == 1
    assert (workspace.root / "app.py").read_text(encoding="utf-8") == "a = 1\nb = 2\nc = 3\n"  # atomic: chưa ghi!

    multi_ok = await tools.execute(coder, "replace_text", {
        "path": "app.py",
        "edits": [
            {"old_text": "a = 1", "new_text": "a = 10"},
            {"old_text": "c = 3", "new_text": "c = 30"},
        ],
    })
    assert multi_ok["ok"] is True and multi_ok["result"]["edits_applied"] == 2 and multi_ok["result"]["replacements"] == 2
    assert (workspace.root / "app.py").read_text(encoding="utf-8") == "a = 10\nb = 2\nc = 30\n"

    # 3) Tester dùng edit_file bị chặn khi đụng file implementation của Coder, nhưng tạo file test bình thường.
    blocked_impl = await tools.execute(tester, "edit_file", {"path": "app.py", "content": "hack = 1\n"})
    allowed_test = await tools.execute(tester, "edit_file", {"path": "tests/test_app.py", "content": "def test_ok(): assert True\n"})
    assert blocked_impl["ok"] is False
    assert allowed_test["ok"] is True
    assert (workspace.root / "tests/test_app.py").is_file()
