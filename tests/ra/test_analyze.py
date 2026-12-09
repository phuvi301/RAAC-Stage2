"""Requirement Analyzer (raac.ra): Macro gate, gom ngữ cảnh chung với PM, 1 lượt LLM, CLI, AgentRunner thật."""

import asyncio
import json
from copy import deepcopy
from pathlib import Path

import httpx
import pytest

from raac.pre_executor import gate
from raac.pre_executor.artifacts import FLOWS, Artifacts
from raac.pre_executor.flows import project_manager
from raac.pre_executor.flows.base import FlowError
from raac.ra import analyze, cli
from raac.ra.context import ContextError, build_ra_context, prompt_in_sync, rubric_text, select_task, sync_prompt
from raac.ra.contracts import PROMPT_FILE, RUBRIC_FILE, RUBRIC_MARKER
from raac.ra.render import render_profiles

ROOT = Path(__file__).resolve().parents[2]
CONFIG = cli.RaConfig(max_flow_retries=1)


def _ac(frid: str, number: int) -> dict:
    return {"id": f"{frid}.AC{number}", "given": f"bối cảnh {frid}.AC{number}", "when": "thao tác",
            "then": f"kết quả {frid}.AC{number}"}


def sample_ba_spec() -> dict:
    return {
        "overview": {"summary": "Cửa hàng online", "product_goal": "Bán hàng", "target_users": ["khách hàng"]},
        "features": [
            {"id": "F-1", "name": "Tài khoản", "description": "quản lý tài khoản", "priority": "high"},
            {"id": "F-2", "name": "Giỏ hàng", "description": "thêm món", "priority": "medium"},
            {"id": "F-3", "name": "Thanh toán", "description": "thanh toán đơn", "priority": "low"},
        ],
        "non_functional_requirements": [
            {"id": "NFR-1", "category": "security", "requirement": "xác thực đổi email", "metric": "100% route",
             "feature_ids": ["F-1"]},
            {"id": "NFR-2", "category": "performance_efficiency", "requirement": "phản hồi nhanh", "metric": "p95 < 1 s",
             "feature_ids": []},
            {"id": "NFR-3", "category": "security", "requirement": "mã hóa thanh toán", "metric": "TLS 1.3",
             "feature_ids": ["F-3"]},
        ],
        "external_integrations": [
            {"id": "INT-1", "name": "Email SMTP", "purpose": "gửi mã xác nhận", "feature_ids": ["F-1"],
             "failure_behavior": "retry"},
            {"id": "INT-2", "name": "Payment Gateway", "purpose": "thu tiền", "feature_ids": ["F-3"],
             "failure_behavior": "báo lỗi"},
        ],
        "key_entities": [
            {"id": "ENT-1", "name": "Account", "description": "tài khoản người dùng", "attributes": ["email"]},
        ],
        "user_flows": [
            {"id": "UF-1", "name": "Đổi email", "actor": "khách hàng", "feature_ids": ["F-1"],
             "steps": ["nhập email mới", "xác nhận qua mã"]},
            {"id": "UF-2", "name": "Mua hàng", "actor": "khách hàng", "feature_ids": ["F-2", "F-3"],
             "steps": ["thêm món vào giỏ", "thanh toán"]},
        ],
        "constraints": ["chỉ hỗ trợ VND"],
        "out_of_scope": ["app mobile"],
        "functional_requirements": [
            {"id": "FR-1", "feature_id": "F-1", "description": "đổi email có xác nhận", "priority": "high",
             "acceptance_criteria": [_ac("FR-1", 1), _ac("FR-1", 2)]},
            {"id": "FR-2", "feature_id": "F-2", "description": "thêm món vào giỏ", "priority": "medium",
             "acceptance_criteria": [_ac("FR-2", 1)]},
            {"id": "FR-3", "feature_id": "F-3", "description": "tạo giao dịch thanh toán", "priority": "low",
             "acceptance_criteria": [_ac("FR-3", 1)]},
        ],
        "open_questions": [{"id": "OQ-1", "text": "hỗ trợ OTP SMS?", "feature_ids": ["F-3"]}],
    }


def sample_sa_data() -> dict:
    return {
        "summary": "Modular monolith FastAPI",
        "tech_stack": {
            "language": {"name": "Python", "version_constraint": ">=3.11", "reason": "đội quen"},
            "backend_framework": {"name": "FastAPI", "version_constraint": "", "reason": "nhẹ"},
            "frontend_framework": None,
            "database": {"name": "SQLite", "version_constraint": "", "reason": "gọn"},
            "libraries": [{"name": "pydantic", "version_constraint": "", "reason": "schema"}],
        },
        "modules": [
            {"id": "MOD-1", "name": "core", "path": "app/core", "responsibility": "cấu hình",
             "feature_ids": [], "depends_on": []},
            {"id": "MOD-2", "name": "accounts", "path": "app/accounts", "responsibility": "tài khoản",
             "feature_ids": ["F-1"], "depends_on": ["MOD-1"]},
            {"id": "MOD-3", "name": "cart", "path": "app/cart", "responsibility": "giỏ hàng",
             "feature_ids": ["F-2"], "depends_on": ["MOD-1"]},
            {"id": "MOD-4", "name": "payments", "path": "app/payments", "responsibility": "thanh toán",
             "feature_ids": ["F-3"], "depends_on": ["MOD-1"]},
        ],
        "data_models": [
            {"id": "DM-1", "name": "PaymentTx", "module_id": "MOD-4", "description": "giao dịch",
             "fields": [{"name": "id", "field_type": "int", "constraints": "pk"}], "relations": []},
            {"id": "DM-2", "name": "EmailChangeRequest", "module_id": "MOD-2", "description": "đổi email",
             "fields": [{"name": "id", "field_type": "int", "constraints": "pk"}], "relations": []},
        ],
        "api_contracts": [
            {"id": "API-1", "module_id": "MOD-2", "kind": "http", "signature": "POST /accounts/email",
             "purpose": "đổi email", "fr_ids": ["FR-1"]},
            {"id": "API-2", "module_id": "MOD-3", "kind": "http", "signature": "POST /cart",
             "purpose": "thêm món", "fr_ids": ["FR-2"]},
        ],
        "security_architecture": {"auth_strategy": "JWT", "authorization_model": "RBAC",
                                  "sensitive_data_rules": ["mã hóa token"], "trust_boundaries": ["public/api"],
                                  "nfr_ids": ["NFR-1", "NFR-3"]},
        "runtime_contract": {"runtime_versions": {"python": ">=3.11"}, "package_manager": "pip",
                             "install_command": "pip install -e .", "test_framework": "pytest",
                             "test_command": "python -m pytest -q", "env_vars": {}},
        "global_constraints": [
            {"id": "CON-1", "category": "architecture", "rule": "module gọi nhau qua API"},
            {"id": "CON-2", "category": "security", "rule": "kiểm quyền route nhạy cảm"},
        ],
        "decisions": [{"id": "ADR-1", "topic": "Kiến trúc", "decision": "modular monolith", "rationale": "đơn giản"}],
        "open_assumptions": [],
    }


def sample_tasks_doc(ba_spec: dict, sa_data: dict) -> dict:
    raw = {
        "summary": "Kế hoạch 5 task",
        "tasks": [
            {"id": "T1", "title": "Dựng khung dự án", "kind": "bootstrap", "goal": "tạo khung app và pytest",
             "depends_on": [], "feature_ids": [], "fr_ids": [], "acceptance_criteria_ids": [], "nfr_ids": [], "module_ids": ["MOD-1"], "api_contract_ids": [], "data_model_ids": [],
             "constraint_ids": ["CON-1"], "target_paths": ["app/core"], "verification_scope": "pytest khung",
             "integration_notes": "", "open_assumptions": []},
            {"id": "T2", "title": "Thêm món vào giỏ", "kind": "feature", "goal": "thêm món vào giỏ",
             "depends_on": ["T1"], "feature_ids": ["F-2"], "fr_ids": ["FR-2"], "acceptance_criteria_ids": ["FR-2.AC1"],
             "nfr_ids": [], "module_ids": ["MOD-3"], "api_contract_ids": ["API-2"],
             "data_model_ids": [], "constraint_ids": [], "target_paths": ["app/cart"],
             "verification_scope": "pytest cart", "integration_notes": "", "open_assumptions": []},
            {"id": "T3", "title": "Đổi email có xác nhận", "kind": "feature", "goal": "đổi email với token xác thực",
             "depends_on": ["T1"], "feature_ids": ["F-1"], "fr_ids": ["FR-1"], "acceptance_criteria_ids": ["FR-1.AC1"],
             "nfr_ids": ["NFR-1"], "module_ids": ["MOD-2"], "api_contract_ids": ["API-1"],
             "data_model_ids": ["DM-2"], "constraint_ids": ["CON-2"], "target_paths": ["app/accounts"],
             "verification_scope": "pytest accounts", "integration_notes": "", "open_assumptions": []},
            {"id": "T4", "title": "Lưu bản ghi", "kind": "feature", "goal": "lưu bản ghi",
             "depends_on": ["T1"], "feature_ids": ["F-3"], "fr_ids": ["FR-3"], "acceptance_criteria_ids": ["FR-3.AC1"],
             "nfr_ids": ["NFR-3"], "module_ids": ["MOD-4"], "api_contract_ids": [],
             "data_model_ids": ["DM-1"], "constraint_ids": [], "target_paths": ["app/payments"],
             "verification_scope": "pytest", "integration_notes": "", "open_assumptions": []},
            {"id": "T10", "title": "Hoàn tất xác nhận email", "kind": "feature", "goal": "xử lý token hết hạn",
             "depends_on": ["T3"], "feature_ids": ["F-1"], "fr_ids": ["FR-1"], "acceptance_criteria_ids": ["FR-1.AC2"],
             "nfr_ids": ["NFR-1"], "module_ids": ["MOD-2"], "api_contract_ids": ["API-1"],
             "data_model_ids": ["DM-2"], "constraint_ids": [], "target_paths": ["app/accounts"],
             "verification_scope": "pytest edge case", "integration_notes": "", "open_assumptions": []},
        ],
        "open_questions": [],
    }
    return project_manager.hydrate(raw, ba_spec, sa_data, "greenfield")


def workspace(tmp_path: Path, *, approve_all: bool = True) -> Path:
    ws = tmp_path / "ws"
    ws.mkdir(parents=True, exist_ok=True)
    ba_spec = sample_ba_spec()
    sa_data = sample_sa_data()
    tasks_doc = sample_tasks_doc(ba_spec, sa_data)
    sources = Artifacts(ws)
    sources.save_request("Làm cửa hàng online")
    sources.write_text("answers.md", "# Làm rõ yêu cầu\n")
    sources.write_json("clarification.json", [])
    sources.write_json("ba_spec.json", ba_spec)
    sources.write_json("solution_architecture.json", sa_data)
    sources.write_json("tasks.json", tasks_doc)
    for flow in (FLOWS if approve_all else FLOWS[:-1]):
        gate.approve(sources, flow)
    return ws


def axis(score: int, *factors: str, evidence: str = "bằng chứng cụ thể") -> dict:
    return {"score": score, "factors": list(factors), "evidence": evidence, "confidence": 0.8}


def profile(**changes) -> dict:
    data = {
        "complexity": axis(3, "business_logic", "dependencies"),
        "testability": axis(2, "acceptance_criteria"),
        "security": axis(4, "authentication", "data_sensitivity"),
        "architecture_impact": axis(2, "system_structure"),
        "summary": "Đổi email chạm tới định danh tài khoản.",
    }
    data.update(changes)
    return data


class FakeRuntime:
    def __init__(self, *outputs):
        self.outputs, self.requests = list(outputs), []
        self.run_id, self.task_id = "chain-fake", "task-fake"

    async def run(self, role_name, request):
        self.requests.append((role_name, request))
        return self.outputs.pop(0)

    async def aclose(self, *, status="completed"):
        pass


def run(coro):
    return asyncio.run(coro)


def analyze_task(ws: Path, runtime, task_id: str = "T3") -> dict:
    return run(analyze.run(Artifacts(ws), cli.RaArtifacts(ws), runtime, CONFIG, task_id))


# ---------------------------------------------------------------- gom ngữ cảnh bằng code (khớp PM)

def test_select_task_and_build_ra_context_matches_pm_slice():
    ba_spec, sa_data = sample_ba_spec(), sample_sa_data()
    tasks_doc = sample_tasks_doc(ba_spec, sa_data)
    task, dependencies = select_task(tasks_doc, "T3")
    assert task.title == "Đổi email có xác nhận" and dependencies == [{"id": "T1", "title": "Dựng khung dự án"}]

    spec_ctx, arch_ctx = build_ra_context(ba_spec, sa_data, task)
    t3_pm_slice = next(item["context_slice"] for item in tasks_doc["tasks"] if item["id"] == "T3")

    assert spec_ctx["functional_requirements"] == t3_pm_slice["functional_requirements"]
    assert [ac["id"] for ac in spec_ctx["functional_requirements"][0]["acceptance_criteria"]] == ["FR-1.AC1"]
    assert [u["id"] for u in spec_ctx["user_flows"]] == ["UF-1"]
    assert spec_ctx["manual_checks"] == t3_pm_slice["manual_checks"] == []
    assert set(spec_ctx) == {"features", "functional_requirements", "user_flows", "manual_checks",
                             "non_functional_requirements", "external_integrations", "key_entities",
                             "constraints", "open_questions"}
    assert spec_ctx["non_functional_requirements"] == t3_pm_slice["non_functional_requirements"]
    assert [n["id"] for n in spec_ctx["non_functional_requirements"]] == ["NFR-1"]
    assert [i["id"] for i in spec_ctx["external_integrations"]] == ["INT-1"]
    assert [e["id"] for e in spec_ctx["key_entities"]] == ["ENT-1"]
    assert spec_ctx["constraints"] == ["chỉ hỗ trợ VND"]
    assert spec_ctx["open_questions"] == []
    assert [m["id"] for m in arch_ctx["modules"]] == ["MOD-2"]
    assert [a["id"] for a in arch_ctx["api_contracts"]] == ["API-1"]
    assert arch_ctx["security_architecture"] == sa_data["security_architecture"]


def test_clear_errors_for_unknown_task_and_unknown_ba_or_sa_ids():
    ba_spec, sa_data = sample_ba_spec(), sample_sa_data()
    with pytest.raises(ContextError, match="Không có task T9"):
        select_task({"tasks": [{"id": "T1", "title": "a", "goal": "b"}]}, "T9")
    for bad_fields, match in (
        ({"acceptance_criteria_ids": ["FR-1.AC1", "FR-9.AC1"]}, "AC không có trong ba_spec.json: FR-9.AC1"),
        ({"feature_ids": ["F-9"]}, "feature không có trong ba_spec.json: F-9"),
        ({"module_ids": ["MOD-9"]}, "module không có trong solution_architecture.json: MOD-9"),
        ({"data_model_ids": ["DM-9"]}, "data model không có trong solution_architecture.json: DM-9"),
    ):
        task, _ = select_task({"tasks": [{"id": "T1", "title": "a", "goal": "b", **bad_fields}]}, "T1")
        with pytest.raises(ContextError, match=match):
            build_ra_context(ba_spec, sa_data, task)
    with pytest.raises(ContextError, match="thiếu hoặc sai trường"):
        select_task({"tasks": [{"id": "T1"}]}, "T1")


def test_rubric_text_and_sync_with_role_prompt(tmp_path):
    text = rubric_text(ROOT / RUBRIC_FILE)
    assert text.startswith("# 2.") and "# 6. Architecture Impact" in text and "# 7. Ví dụ" in text
    assert "Tài liệu tham khảo" not in text and "# 8." not in text
    assert prompt_in_sync(ROOT / PROMPT_FILE, ROOT / RUBRIC_FILE)
    prompt = tmp_path / "prompt.md"
    prompt.write_text("Hướng dẫn riêng.\n\n" + RUBRIC_MARKER + "\n\nrubric cũ\n", encoding="utf-8")
    assert not prompt_in_sync(prompt, ROOT / RUBRIC_FILE)
    assert sync_prompt(prompt, ROOT / RUBRIC_FILE) and not sync_prompt(prompt, ROOT / RUBRIC_FILE)
    updated = prompt.read_text(encoding="utf-8")
    assert updated.startswith("Hướng dẫn riêng.") and "rubric cũ" not in updated and text in updated


# ---------------------------------------------------------------- Macro gate + flow analyze

def test_requires_macro_flows_approved_and_rejects_stale(tmp_path):
    ws = workspace(tmp_path, approve_all=False)
    with pytest.raises(gate.GateError, match="project_manager"):
        analyze_task(ws, FakeRuntime(profile()))

    async def unused_runtime(*a, **k):
        return FakeRuntime(profile())

    assert cli.main(["analyze", "--workspace", str(ws), "--task", "T3", "--observe", "none"],
                    open_runtime=unused_runtime) == 2

    gate.approve(Artifacts(ws), "project_manager")
    path = Artifacts(ws).path("tasks.json")
    path.write_text(path.read_text(encoding="utf-8").replace("Dựng khung dự án", "Dựng khung"), encoding="utf-8")
    with pytest.raises(gate.GateError, match="stale"):
        analyze_task(ws, FakeRuntime(profile()))


def test_payload_has_architecture_context_and_writes_profile(tmp_path):
    ws = workspace(tmp_path)
    runtime = FakeRuntime(profile())
    result = analyze_task(ws, runtime)
    role, request = runtime.requests[0]
    sent = request["artifacts"]
    assert role == "RequirementAnalyzer" and request["level"] == "RA"
    assert request["output_schema"]["title"] == "RequirementProfileOutput"
    assert "architecture" not in sent and "architecture_context" in sent
    assert [m["id"] for m in sent["architecture_context"]["modules"]] == ["MOD-2"]
    assert "context_slice" not in sent["task"] and ":analyze:T3:" in request["work_id"]
    again = FakeRuntime(profile())
    analyze_task(ws, again)
    assert again.requests[0][1]["work_id"] != request["work_id"]
    assert "rubric" not in sent and sent["axis_factors"]["security"][0] == "data_sensitivity"
    assert result["profile"] == [3, 2, 4, 2]
    stored = cli.RaArtifacts(ws).read_json("requirement_profile.json")["profiles"]["T3"]
    assert stored["task_id"] == "T3" and stored["profile"] == [3, 2, 4, 2]
    assert set(stored["inputs"]) == {"task", "spec_context", "architecture_context", "rubric_version", "prompt"}
    assert "| T3 | 3 | 2 | 4 | 2 |" in cli.RaArtifacts(ws).read_text("requirement_profile.md")


def test_each_task_gets_its_own_entry_and_numeric_order(tmp_path, capsys):
    ws = workspace(tmp_path)
    analyze_task(ws, FakeRuntime(profile()), "T10")
    analyze_task(ws, FakeRuntime(profile(security=axis(1, "data_sensitivity"))), "T2")
    profiles = cli.RaArtifacts(ws).read_json("requirement_profile.json")["profiles"]
    assert sorted(profiles) == ["T10", "T2"] and profiles["T2"]["profile"][2] == 1
    md = cli.RaArtifacts(ws).read_text("requirement_profile.md")
    assert md.index("| T2 |") < md.index("| T10 |")
    assert cli.main(["show", "--workspace", str(ws)]) == 0
    out = capsys.readouterr().out
    assert out.index("T2:") < out.index("T10:")


def test_rule_violations_are_sent_back_then_fixed(tmp_path):
    runtime = FakeRuntime(profile(security=axis(4, "business_logic")), profile())
    analyze_task(workspace(tmp_path), runtime)
    assert any("security.factors ['business_logic'] are not security factors" in item
               for item in runtime.requests[1][1]["artifacts"]["rule_violations"])
    assert runtime.requests[0][1]["work_id"] == runtime.requests[1][1]["work_id"]


def test_schema_rejects_out_of_range_and_extra_fields(tmp_path):
    ws = workspace(tmp_path)
    for bad in (
        profile(security=axis(6, "authentication")),
        profile(task_id="T3"),
        profile(architecture_sections_read=["MOD-2"]),
    ):
        with pytest.raises(FlowError):
            analyze_task(ws, FakeRuntime(bad))


def test_soft_checks_flag_suspicious_scores_including_data_model_ids(tmp_path):
    ws = workspace(tmp_path)
    # T4 không chứa từ khóa kiến trúc trong text nhưng có data_model_ids=["DM-1"] và security NFR-3
    result = analyze_task(ws, FakeRuntime(profile(security=axis(1, "data_sensitivity"),
                                                  architecture_impact=axis(1, "system_structure"))), "T4")
    assert any("architecture_impact 1" in note and "DM-1" in note for note in result["checks"])
    boot = analyze_task(ws, FakeRuntime(profile(testability=axis(2, "acceptance_criteria"))), "T1")
    assert not any("acceptance criteria" in note for note in boot["checks"])


def test_stale_detects_architecture_rubric_prompt_and_gate_changes(tmp_path, monkeypatch):
    ws = workspace(tmp_path)
    prompt_copy = tmp_path / "ra.md"
    prompt_copy.write_text((ROOT / PROMPT_FILE).read_text(encoding="utf-8"), encoding="utf-8")
    run(analyze.run(Artifacts(ws), cli.RaArtifacts(ws), FakeRuntime(profile()), CONFIG, "T3", prompt_path=prompt_copy))
    entry = cli.RaArtifacts(ws).read_json("requirement_profile.json")["profiles"]["T3"]
    sources = Artifacts(ws)
    assert not analyze.stale(sources, entry, "T3", prompt_path=prompt_copy)

    # 1) đổi prompt
    prompt_copy.write_text(prompt_copy.read_text(encoding="utf-8") + "\n", encoding="utf-8")
    assert analyze.stale(sources, entry, "T3", prompt_path=prompt_copy)
    prompt_copy.write_text((ROOT / PROMPT_FILE).read_text(encoding="utf-8"), encoding="utf-8")
    assert not analyze.stale(sources, entry, "T3", prompt_path=prompt_copy)

    # 2) đổi rubric_version
    monkeypatch.setattr(analyze, "RUBRIC_VERSION", "RAAC-4Axis-v9.9")
    assert analyze.stale(sources, entry, "T3", prompt_path=prompt_copy)
    monkeypatch.undo()

    # 3) đổi solution_architecture.json (kèm duyệt lại để tách riêng tác động đổi nội dung)
    sa_path = sources.path("solution_architecture.json")
    sa_data = json.loads(sa_path.read_text(encoding="utf-8"))
    sa_data["summary"] = "Kiến trúc mới"
    sa_path.write_text(json.dumps(sa_data, ensure_ascii=False), encoding="utf-8")
    assert analyze.stale(sources, entry, "T3", prompt_path=prompt_copy)  # stale ngay lập tức


def test_missing_inputs_are_reported(tmp_path):
    ws = workspace(tmp_path)
    (ws / ".raac/pre_executor/tasks.json").unlink()
    with pytest.raises(gate.GateError):
        analyze_task(ws, FakeRuntime(profile()))


# ---------------------------------------------------------------- CLI

def test_cli_analyze_and_show(tmp_path, capsys):
    ws = workspace(tmp_path)
    runtime = FakeRuntime(profile())
    opened = {}

    async def open_runtime(workspace_dir, request_text, flow, model=None, **kwargs):
        opened.update(flow=flow, kwargs=kwargs)
        return runtime

    assert cli.main(["analyze", "--workspace", str(ws), "--task", "T3", "--observe", "none"],
                    open_runtime=open_runtime) == 0
    assert opened["flow"] == "analyze" and opened["kwargs"]["level"] == "RA"
    assert opened["kwargs"]["topology"] == "requirement_analyzer"
    extra_names = {Path(p).name for p in opened["kwargs"]["extra_config_paths"]}
    assert "ra.yaml" in extra_names
    assert opened["kwargs"]["extra_effective"]["rubric_version"] == "RAAC-4Axis-v1.0"
    assert opened["kwargs"]["extra_effective"]["rubric_sha256"]
    assert "T3: (C=3, T=2, S=4, A=2)" in capsys.readouterr().out
    assert cli.main(["show", "--workspace", str(ws)]) == 0
    assert "T3: C=3 T=2 S=4 A=2" in capsys.readouterr().out
    assert cli.main(["analyze", "--workspace", str(ws), "--task", "T9", "--observe", "none"],
                    open_runtime=open_runtime) == 2
    assert "Không có task T9" in capsys.readouterr().err


# ---------------------------------------------------------------- hạ tầng MAS thật: 1 lượt LLM duy nhất

def test_single_llm_call_via_real_agent_runner_and_provenance(tmp_path):
    from raac.llm.config import LLMConfig
    from raac.pre_executor.runtime import open_runtime
    from raac.ra import contracts

    ws = workspace(tmp_path)
    seen = []

    def respond(http_request):
        seen.append(json.loads(http_request.content))
        return httpx.Response(200, json={"choices": [{"message": {"content": json.dumps(profile(), ensure_ascii=False)}}],
                                         "usage": {"prompt_tokens": 100, "completion_tokens": 20}})

    async def scenario():
        contracts.register()
        runtime = await open_runtime(
            ws, "Đổi email", "analyze", stream=False, level="RA", topology="requirement_analyzer",
            extra_config_paths=(ROOT / "configs/ra.yaml",),
            extra_effective={"rubric_version": contracts.RUBRIC_VERSION, "rubric_sha256": "abc"},
            results_dir=tmp_path / "results", llm_config=LLMConfig(model="fixture"),
            transport=httpx.MockTransport(respond),
        )
        try:
            result = await analyze.run(Artifacts(ws), cli.RaArtifacts(ws), runtime, CONFIG, "T3")
            return result, runtime.log_path
        finally:
            await runtime.aclose()

    result, log_path = run(scenario())
    assert len(seen) == 1  # giảm từ 2 lượt xuống đúng 1 lượt gọi LLM
    assert not seen[0].get("tools")
    system = seen[0]["messages"][0]["content"]
    user = seen[0]["messages"][1]["content"]
    assert "Requirement Analyzer" in system and "# 2. Ranh giới giữa 4 trục" in system
    assert "# 2. Ranh giới giữa 4 trục" not in user and "EmailChangeRequest" in user
    assert result["profile"] == [3, 2, 4, 2]

    records = [json.loads(line) for line in log_path.read_text(encoding="utf-8").splitlines() if line.strip()]
    assert any(rec.get("event") == "run_started" and rec.get("level") == "RA" for rec in records)
    assert any(rec.get("event") == "flow_completed" and rec.get("level") == "RA" for rec in records)
    llm_call = next(rec for rec in records if rec.get("event") == "llm_call")
    assert any("ra.yaml" in key for key in llm_call["provenance"]["configs"])
    assert llm_call["provenance"]["effective_config"]["rubric_version"] == contracts.RUBRIC_VERSION
    assert llm_call["provenance"]["effective_config"]["rubric_sha256"] == "abc"


@pytest.mark.parametrize(
    "model, expected_provider, expected_model",
    [
        (None, "naceai", "drex-max-v1.2"),
        ("drex-max-v1.2", "naceai", "drex-max-v1.2"),
        ("cd/gpt-6.2-astra", "9router", "cd/gpt-6.2-astra"),
    ],
)
def test_ra_model_override_keeps_model_and_provider_together(
    tmp_path, monkeypatch, model, expected_provider, expected_model,
):
    from raac.pre_executor.runtime import open_runtime

    project = tmp_path / "project"
    configs = project / "configs"
    configs.mkdir(parents=True)
    (configs / "harness.yaml").write_bytes((ROOT / "configs/harness.yaml").read_bytes())
    (configs / "llm.yaml").write_text(
        "model: fixture\nreasoning:\n  provider: 9router\n"
        "decision:\n  provider: naceai\n  model: drex-max-v1.2\n",
        encoding="utf-8",
    )
    monkeypatch.delenv("DECISION_LLM_MODEL", raising=False)
    monkeypatch.setenv("DECISION_LLM_API_KEY", "test-only-key")
    ws = workspace(tmp_path)

    async def scenario():
        runtime = await open_runtime(
            ws, "Đổi email", "analyze", model=model, level="RA",
            project=project, registry_dir=ROOT / "registry",
        )
        try:
            return runtime.client.config.effective_decision()
        finally:
            await runtime.aclose()

    decision = run(scenario())
    assert decision.provider == expected_provider
    assert decision.model == expected_model
