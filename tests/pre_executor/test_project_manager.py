"""Flow project_manager (PM, tầng Macro): DAG task T1..Tn, kiểm phủ, execution_order + context_slice bằng code."""

import asyncio
import json
import random
import shutil
from copy import deepcopy
from pathlib import Path

import httpx
import pytest
from pe_helpers import (
    BA_SPEC,
    REQUEST,
    approve_ba_spec,
    pm_output,
    pm_tasks,
    sa_output,
    task,
    with_coverage,
)

from raac.pre_executor import cli, gate
from raac.pre_executor.artifacts import Artifacts
from raac.pre_executor.config import PreExecutorConfig
from raac.pre_executor.contracts import ProjectManagerOutput
from raac.pre_executor.flows import project_manager, solution_architect
from raac.pre_executor.flows.base import FlowError

ROOT = Path(__file__).resolve().parents[2]
CONFIG = PreExecutorConfig(max_flow_retries=1, max_clarify_rounds=2)


class FakeRuntime:
    def __init__(self, *outputs):
        self.outputs, self.requests = list(outputs), []
        self.run_id, self.task_id = "chain-fake", "task-fake"

    async def run(self, role_name, request):
        self.requests.append((role_name, request))
        return with_coverage(self.outputs.pop(0))

    async def aclose(self, *, status="completed"):
        pass


def run(coro):
    return asyncio.run(coro)


def ready(tmp_path, spec=None, architecture=None) -> Artifacts:
    artifacts = approve_ba_spec(Artifacts(tmp_path), spec)
    run(solution_architect.run(artifacts, FakeRuntime(architecture or sa_output()), CONFIG))
    gate.approve(artifacts, "solution_architect")
    return artifacts


def tasks_with(index, **changes):
    items = pm_tasks()
    items[index].update(changes)
    return items


# ---------------------------------------------------------------- gate

def test_needs_an_approved_architecture_and_loses_approval_when_it_is_revised(tmp_path):
    artifacts = approve_ba_spec(Artifacts(tmp_path))
    with pytest.raises(gate.GateError):  # solution_architect missing
        run(project_manager.run(artifacts, FakeRuntime(pm_output()), CONFIG))
    run(solution_architect.run(artifacts, FakeRuntime(sa_output()), CONFIG))
    with pytest.raises(gate.GateError):  # draft
        run(project_manager.run(artifacts, FakeRuntime(pm_output()), CONFIG))
    gate.approve(artifacts, "solution_architect")
    run(project_manager.run(artifacts, FakeRuntime(pm_output()), CONFIG))
    gate.approve(artifacts, "project_manager")
    assert gate.state(artifacts, "project_manager") == "approved"

    data = artifacts.read_json("solution_architecture.json")
    artifacts.write_json("solution_architecture.json", {**data, "summary": "sửa tay"})  # stale
    with pytest.raises(gate.GateError):
        run(project_manager.run(artifacts, FakeRuntime(pm_output()), CONFIG))
    run(solution_architect.run(artifacts, FakeRuntime(sa_output()), CONFIG, note="viết lại kiến trúc"))
    assert gate.state(artifacts, "project_manager") == "draft"


# ---------------------------------------------------------------- schema: không lấn quyền Analyzer/Controller

@pytest.mark.parametrize("field, value", [("suggested_level", "L2"), ("level", "L1"), ("risk", "high"),
                                          ("complexity", 3), ("ambiguity", 2), ("architecture_impact", 1),
                                          ("security", 4)])
def test_schema_rejects_analyzer_and_controller_fields(tmp_path, field, value):
    with pytest.raises(FlowError):
        run(project_manager.run(ready(tmp_path), FakeRuntime(pm_output(tasks_with(1, **{field: value}))), CONFIG))


@pytest.mark.parametrize("bad", [pm_output(tasks=[]), pm_output(tasks_with(0, id="Task1")),
                                 pm_output(tasks_with(0, kind="setup")), pm_output(tasks_with(0, module_ids=[])),
                                 pm_output(tasks_with(0, target_paths=[])), pm_output(execution_order=["T1"])])
def test_schema_errors_fail_the_flow(tmp_path, bad):
    with pytest.raises(FlowError):
        run(project_manager.run(ready(tmp_path), FakeRuntime(bad), CONFIG))


# ---------------------------------------------------------------- luật kiểm bằng code

def _extra_task(**fields):
    return [*pm_tasks(), task("T5", deps=["T1"], **fields)]


def test_missing_setup_owners_and_task_handoff():
    from raac.orchestration.context import macro_acceptance_criteria

    architecture = sa_output()
    architecture["runtime_contract"]["env_vars"]["PUBLIC_BASE_URL"] = "Frontend URL for generated QR links"
    architecture["runtime_contract"]["runnable_components"] = ["frontend"]
    check = project_manager.check_against(BA_SPEC, architecture)
    output = ProjectManagerOutput.model_validate(pm_output())
    assert any("PUBLIC_BASE_URL" in error for error in check(output))
    assert any("frontend" in error for error in check(output))
    output.tasks[0].startup_guides["frontend"] = "frontend/README.md"
    output.tasks[2].env_examples["PUBLIC_BASE_URL"] = ".env.example"
    assert check(output) == []
    plan = project_manager.hydrate(output.model_dump(), BA_SPEC, architecture, "greenfield")
    frontend, _, backend, _ = plan["tasks"]
    assert "frontend/README.md" in frontend["target_paths"]
    assert ".env.example" in backend["target_paths"]
    assert any("clean setup" in ac["description"] for ac in macro_acceptance_criteria(frontend, plan))
    assert any("PUBLIC_BASE_URL" in ac["description"] for ac in macro_acceptance_criteria(backend, plan))


@pytest.mark.parametrize("bad, problem", [
    (pm_output([*pm_tasks(), task("T2", deps=["T1"], title="Khác")]), "duplicate task id T2"),
    (pm_output(_extra_task(title="task t2")), "duplicate task title task t2"),
    (pm_output(tasks_with(1, depends_on=["T1", "T9"])), "task T2 depends on unknown tasks ['T9']"),
    (pm_output(tasks_with(1, depends_on=["T1", "T2"])), "task T2 depends on itself"),
    (pm_output(tasks_with(1, depends_on=["T1", "T3"])), "task dependency cycle T2 -> T3 -> T2"),
    (pm_output(tasks_with(1, depends_on=["T1", "T4"])), "task dependency cycle T2 -> T4 -> T3 -> T2"),
    (pm_output(tasks_with(0, depends_on=["T4"])), "at least one task must have no dependencies"),
    (pm_output(tasks_with(1, target_paths=["../x"])), "task T2 target_paths: path '../x' must not contain '..'"),
    (pm_output(tasks_with(1, target_paths=["/etc"])), "task T2 target_paths: path '/etc' must be relative"),
    (pm_output(_extra_task(acceptance_criteria_ids=["FR-1.AC9"])),
     "task T5 refers to unknown acceptance criteria ['FR-1.AC9']"),
    (pm_output(_extra_task(nfr_ids=["NFR-9"])), "task T5 refers to unknown NFRs ['NFR-9']"),
    (pm_output(_extra_task(module_ids=["MOD-9"])), "task T5 refers to unknown modules ['MOD-9']"),
    (pm_output(_extra_task(api_contract_ids=["API-9"])), "task T5 refers to unknown API contracts ['API-9']"),
    (pm_output(_extra_task(data_model_ids=["DM-9"])), "task T5 refers to unknown data models ['DM-9']"),
    (pm_output(_extra_task(constraint_ids=["CON-9"])), "task T5 refers to unknown global constraints ['CON-9']"),
    (pm_output(tasks_with(1, acceptance_criteria_ids=["FR-1.AC1", "FR-2.AC1"])),
     "acceptance criterion FR-1.AC2 is not covered by any task"),
    (pm_output(_extra_task(acceptance_criteria_ids=["FR-1.AC1"])),
     "acceptance criterion FR-1.AC1 is assigned to several tasks ['T2', 'T5']: keep it in exactly one"),
    (pm_output(tasks_with(1, acceptance_criteria_ids=["FR-1.AC1", "FR-1.AC2", "FR-2.AC1", "FR-2.AC2"])),
     "acceptance criterion FR-2.AC2 is manual-only"),
    (pm_output(tasks_with(1, module_ids=["MOD-1"])), "module MOD-2 is not covered by any task"),
    (pm_output(tasks_with(0, extra="x")), None),  # schema: extra field
])
def test_rule_violations_are_sent_back_then_fixed(tmp_path, bad, problem):
    artifacts = ready(tmp_path)
    runtime = FakeRuntime(bad, pm_output())
    if problem is None:
        with pytest.raises(FlowError):
            run(project_manager.run(artifacts, runtime, CONFIG))
        return
    run(project_manager.run(artifacts, runtime, CONFIG))
    violations = runtime.requests[1][1]["artifacts"]["rule_violations"]
    assert any(problem in item for item in violations), violations


@pytest.mark.parametrize("removed", ["feature_ids", "fr_ids", "edge_case_ids", "milestones"])
def test_fields_derived_by_code_are_not_accepted_from_the_model(tmp_path, removed):
    bad = pm_output(milestones=[]) if removed == "milestones" else pm_output(tasks_with(1, **{removed: []}))
    with pytest.raises(FlowError):
        run(project_manager.run(ready(tmp_path), FakeRuntime(bad), CONFIG))


def test_one_task_for_a_whole_project_is_fine(tmp_path):
    everything = task("T1", acceptance_criteria_ids=["FR-1.AC1", "FR-1.AC2", "FR-2.AC1", "FR-3.AC1", "FR-4.AC1"],
                      nfr_ids=["NFR-2"], module_ids=["MOD-1", "MOD-2", "MOD-3"])
    runtime = FakeRuntime(pm_output([everything]))
    everything["env_examples"] = {name: ".env.example" for name in sa_output()["runtime_contract"]["env_vars"]}
    run(project_manager.run(ready(tmp_path), runtime, CONFIG))
    assert len(runtime.requests) == 1


def test_no_bootstrap_task_is_required(tmp_path):
    items = pm_tasks()[1:]
    items[0]["env_examples"] = {"SHOP_DB": ".env.example"}
    items[0]["depends_on"], items[0]["module_ids"] = [], ["MOD-1", "MOD-2"]
    runtime = FakeRuntime(pm_output(items))
    run(project_manager.run(ready(tmp_path), runtime, CONFIG))
    assert len(runtime.requests) == 1


def test_brownfield_mode_is_detected(tmp_path):
    (tmp_path / "pyproject.toml").write_text("[project]\nname='shop'\n", encoding="utf-8")
    artifacts = ready(tmp_path)
    runtime = FakeRuntime(pm_output())
    run(project_manager.run(artifacts, runtime, CONFIG))
    assert runtime.requests[0][1]["artifacts"]["workspace_mode"] == "brownfield"
    assert artifacts.read_json("tasks.json")["workspace_mode"] == "brownfield"


# ---------------------------------------------------------------- hydrate bằng code

def test_tasks_json_is_hydrated_by_code(tmp_path):
    artifacts = ready(tmp_path)
    runtime = FakeRuntime(pm_output())
    result = run(project_manager.run(artifacts, runtime, CONFIG))
    role, request = runtime.requests[0]
    assert role == "ProjectManager" and request["output_schema"]["title"] == "ProjectManagerOutput"
    assert set(request["artifacts"]) == {"request", "ba_spec", "solution_architecture", "workspace_mode",
                                         "user_feedback"}
    sa_data = artifacts.read_json("solution_architecture.json")
    data = artifacts.read_json("tasks.json")
    assert data["schema_version"] == "tasks-v3" and data["workspace_mode"] == "greenfield"
    assert data["execution_order"] == ["T1", "T2", "T3", "T4"] == result["execution_order"]
    assert data["global_tech_stack"] == sa_data["tech_stack"]
    assert data["global_runtime_contract"] == sa_data["runtime_contract"]
    assert [t["id"] for t in data["tasks"]] == data["execution_order"]
    t2_task = data["tasks"][1]
    assert t2_task["fr_ids"] == ["FR-1", "FR-2"] and t2_task["feature_ids"] == ["F-1"]  # suy từ AC
    assert data["tasks"][0]["fr_ids"] == [] and data["tasks"][0]["feature_ids"] == []

    t2 = t2_task["context_slice"]
    frs = BA_SPEC["functional_requirements"]
    assert t2["features"] == [BA_SPEC["features"][0]]
    assert t2["functional_requirements"] == [frs[0], {**frs[1], "acceptance_criteria": frs[1]["acceptance_criteria"][:1]}]
    assert t2["user_flows"] == BA_SPEC["user_flows"]
    assert t2["manual_checks"] == [frs[1]["acceptance_criteria"][1]]
    assert t2["non_functional_requirements"] == []
    assert t2["modules"] == [sa_data["modules"][1]] and t2["api_contracts"] == [sa_data["api_contracts"][0]]
    assert t2["data_models"] == []
    assert t2["global_constraints"] == [sa_data["global_constraints"][0]]  # chỉ CON architecture dùng chung
    assert t2["security_architecture"] is None
    assert t2["constraints"] == BA_SPEC["constraints"]
    assert t2["relevant_assumptions"] == ["giới hạn 10 món áp dụng mỗi giỏ"]
    assert t2["relevant_open_questions"] == ["có voucher?"]  # OQ-2 toàn cục; OQ-1 chỉ thuộc F-3
    assert t2["external_integrations"] == []  # INT-1 chỉ thuộc F-2
    assert t2["external_integration_specs"] == []
    for removed in ("business_rules", "edge_cases", "related_features"):
        assert removed not in t2

    t3 = data["tasks"][2]["context_slice"]
    assert t3["external_integrations"] == BA_SPEC["external_integrations"]
    assert t3["external_integration_specs"] == sa_data["external_integrations"]
    assert t3["user_flows"] == BA_SPEC["user_flows"]
    assert t3["relevant_assumptions"] == [] and t3["security_architecture"] is None
    t4 = data["tasks"][3]["context_slice"]
    assert t4["user_flows"] == []
    assert t4["relevant_assumptions"] == []
    assert t4["relevant_open_questions"] == ["admin có cần xuất báo cáo?", "có voucher?"]
    assert t4["security_architecture"] == sa_data["security_architecture"]
    assert t4["global_constraints"] == [sa_data["global_constraints"][0], sa_data["global_constraints"][1]]
    assert t4["non_functional_requirements"] == [BA_SPEC["non_functional_requirements"][1]]
    t1 = data["tasks"][0]["context_slice"]
    assert t1["global_constraints"] == [sa_data["global_constraints"][0], sa_data["global_constraints"][2]]
    assert t1["features"] == [] and t1["functional_requirements"] == [] and t1["manual_checks"] == []
    assert t1["user_flows"] == []


def test_shared_migration_receives_models_from_other_modules():
    migration = "backend/src/main/resources/db/migration/V1__schema.sql"
    architecture = sa_output()
    architecture["files"].append({"path": migration})
    tasks = tasks_with(0, target_paths=[migration])
    output = ProjectManagerOutput.model_validate(pm_output(tasks=tasks))

    data = project_manager.hydrate(output.model_dump(), BA_SPEC, architecture, "greenfield")

    assert data["tasks"][0]["context_slice"]["data_models"] == architecture["data_models"]
    assert data["tasks"][1]["context_slice"]["data_models"] == []


def test_nfrs_reach_a_task_only_through_its_nfr_ids(tmp_path):
    items = tasks_with(3, nfr_ids=[])
    items[1]["nfr_ids"] = ["NFR-1"]
    artifacts = ready(tmp_path)
    run(project_manager.run(artifacts, FakeRuntime(pm_output(items)), CONFIG))
    tasks = artifacts.read_json("tasks.json")["tasks"]
    assert [n["id"] for n in tasks[1]["context_slice"]["non_functional_requirements"]] == ["NFR-1"]
    assert tasks[3]["context_slice"]["non_functional_requirements"] == []
    # task chạm feature có NFR security vẫn nhận security_architecture làm bối cảnh
    assert tasks[3]["context_slice"]["security_architecture"] == sa_output()["security_architecture"] | {
        "sensitive_data_rules": [], "trust_boundaries": []}


def test_old_ba_spec_without_feature_scopes_still_slices(tmp_path):
    spec = deepcopy(BA_SPEC)
    spec["open_questions"] = ["có voucher?"]  # dạng chuỗi của workspace cũ
    for nfr in spec["non_functional_requirements"]:
        nfr.pop("feature_ids")
    spec.pop("external_integrations")
    spec.pop("user_flows")
    spec.pop("constraints")
    artifacts = ready(tmp_path, spec, sa_output(external_integrations=[]))
    run(project_manager.run(artifacts, FakeRuntime(pm_output()), CONFIG))
    t2 = artifacts.read_json("tasks.json")["tasks"][1]["context_slice"]
    assert t2["relevant_open_questions"] == ["có voucher?"] and t2["external_integrations"] == []
    assert t2["external_integration_specs"] == [] and t2["user_flows"] == [] and t2["constraints"] == []
    assert t2["relevant_assumptions"] == ["giới hạn 10 món áp dụng mỗi giỏ"]


def test_execution_order_is_reproducible_when_the_model_shuffles_tasks(tmp_path):
    branching = [task("T1", "bootstrap", env_examples={name: ".env.example" for name in sa_output()["runtime_contract"]["env_vars"]}),
                 task("T10", deps=["T1"], acceptance_criteria_ids=["FR-4.AC1"], nfr_ids=["NFR-2"], module_ids=["MOD-3"]),
                 task("T3", deps=["T1"], acceptance_criteria_ids=["FR-3.AC1"], module_ids=["MOD-3"]),
                 task("T2", deps=["T1"], module_ids=["MOD-2"],
                      acceptance_criteria_ids=["FR-1.AC1", "FR-1.AC2", "FR-2.AC1"]),
                 task("T4", "integration", deps=["T3", "T2"], constraint_ids=["CON-1"])]
    orders = []
    for seed in range(4):
        items = deepcopy(branching)
        random.Random(seed).shuffle(items)
        workspace = tmp_path / f"w{seed}"
        workspace.mkdir()
        artifacts = ready(workspace)
        run(project_manager.run(artifacts, FakeRuntime(pm_output(items)), CONFIG))
        orders.append(artifacts.read_json("tasks.json")["execution_order"])
    assert orders == [["T1", "T2", "T3", "T4", "T10"]] * 4


def test_revise_sends_only_the_model_part_and_reports_changes(tmp_path):
    artifacts = ready(tmp_path)
    run(project_manager.run(artifacts, FakeRuntime(pm_output()), CONFIG))
    revised = FakeRuntime(pm_output(tasks_with(2, title="Đặt hàng COD")))
    result = run(project_manager.run(artifacts, revised, CONFIG, note="đặt tên rõ cho T3"))
    sent = revised.requests[0][1]["artifacts"]
    assert sent["user_feedback"] == ["đặt tên rõ cho T3"]
    assert set(sent["current_draft"]) == {"summary", "tasks", "open_questions"}
    assert all("context_slice" not in item and "fr_ids" not in item and "feature_ids" not in item
               for item in sent["current_draft"]["tasks"])
    assert "execution_order" not in sent["current_draft"] and "global_tech_stack" not in sent["current_draft"]
    assert result["changes"] == ["~ task T3 Đặt hàng COD"]


def test_tasks_markdown_has_the_order_table_details_and_coverage_matrix(tmp_path):
    artifacts = ready(tmp_path)
    run(project_manager.run(artifacts, FakeRuntime(pm_output(open_questions=["cần SSO?"])), CONFIG))
    markdown = artifacts.read_text("tasks.md")
    for text in ("**Lệnh test chuẩn:** `python -m pytest -q`", "T1 → T2 → T3 → T4",
                 "| T2 | chức năng | Task T2 | T1 | MOD-2 | 3 |", "### T4 · Task T4 (chức năng)",
                 "- **Ràng buộc:** CON-2", "**Vùng đường dẫn:** `src/shop/cart`", "| FR-1.AC2 | T2 |",
                 "- **Yêu cầu:** FR-1, FR-2", "| FR-4.AC1 | T4 |", "## Câu hỏi mở", "- cần SSO?"):
        assert text in markdown, text
    assert "Milestone" not in markdown


# ---------------------------------------------------------------- CLI và TUI

def test_cli_project_manager_revise_approve(tmp_path, capsys):
    artifacts = ready(tmp_path)
    runtime = FakeRuntime(pm_output(), pm_output(summary="bản sửa"))

    async def open_runtime(workspace, request_text, flow, model=None, **kwargs):
        return runtime

    assert cli.main(["project_manager", "--workspace", str(tmp_path), "--observe", "none"],
                    open_runtime=open_runtime) == 0
    assert "project_manager: bản nháp 4 task (greenfield). Thứ tự: T1 → T2 → T3 → T4" in \
        capsys.readouterr().out
    assert cli.main(["revise", "project_manager", "--workspace", str(tmp_path), "--note", "x"],
                    open_runtime=open_runtime) == 2
    assert cli.main(["revise", "project_manager", "--workspace", str(tmp_path), "--note", "đổi tóm tắt",
                     "--observe", "none"], open_runtime=open_runtime) == 0
    assert cli.main(["approve", "project_manager", "--workspace", str(tmp_path)]) == 0
    assert gate.state(artifacts, "project_manager") == "approved"
    assert artifacts.read_json("tasks.json")["summary"] == "bản sửa"


def test_tui_goes_from_clarify_to_the_task_plan(tmp_path):
    pytest.importorskip("textual")
    from raac.pre_executor.tui import DraftScreen, MessageScreen, PreExecutorApp

    artifacts = Artifacts(tmp_path)
    artifacts.save_request(REQUEST)
    runtime = FakeRuntime({"complete": True, "questions": []}, BA_SPEC, sa_output(), pm_output())

    async def open_runtime(workspace, request_text, flow, model=None, **kwargs):
        return runtime

    app = PreExecutorApp(artifacts, open_runtime=open_runtime)

    async def wait_for(pilot, screen_type, text=None):
        for _ in range(80):
            await pilot.pause()
            screen = pilot.app.screen
            if isinstance(screen, screen_type) and (text is None or text in getattr(screen, "markdown", "")
                                                     + getattr(screen, "message", "")):
                return screen
        raise AssertionError(type(pilot.app.screen).__name__)

    async def scenario():
        async with app.run_test(size=(120, 40)) as pilot:
            for draft_text in ("FR-1.AC1", "MOD-3 · orders", "T1 → T2 → T3 → T4"):
                await wait_for(pilot, DraftScreen, draft_text)
                await pilot.click("#approve")
            await wait_for(pilot, MessageScreen, "Đã duyệt kế hoạch công việc (pm): 4 task, 5 AC")
            await pilot.click("#close")
            await pilot.pause()

    asyncio.run(scenario())
    assert all(state == "approved" for state in gate.status(artifacts).values())
    assert app.ba_spec["functional_requirements"][0]["id"] == "FR-1"
    assert app.solution_architecture["modules"][2]["name"] == "orders"
    assert app.project_manager["execution_order"] == ["T1", "T2", "T3", "T4"]
    assert app.return_value == app.project_manager
    assert artifacts.read_text("tasks.md").startswith("# Kế hoạch công việc (Project Manager)")


# ---------------------------------------------------------------- hạ tầng MAS thật

def test_runs_through_the_real_agent_runner_with_a_viewable_log(tmp_path):
    from raac.llm.config import LLMConfig
    from raac.pre_executor.runtime import open_runtime

    registry = tmp_path / "registry"
    shutil.copytree(ROOT / "registry", registry)
    seen = []

    def respond(http_request):
        seen.append(json.loads(http_request.content))
        return httpx.Response(200, json={"choices": [{"message": {"content": json.dumps(pm_output(), ensure_ascii=False)}}],
                                         "usage": {"prompt_tokens": 90, "completion_tokens": 60}})

    repo = tmp_path / "shop"
    repo.mkdir()
    artifacts = ready(repo)

    async def scenario():
        runtime = await open_runtime(repo, artifacts.request(), "project_manager", stream=False,
                                     registry_dir=registry, results_dir=tmp_path / "results",
                                     llm_config=LLMConfig(model="fixture"), transport=httpx.MockTransport(respond))
        try:
            result = await project_manager.run(artifacts, runtime, CONFIG)
        finally:
            await runtime.aclose()
        return runtime, result

    runtime, result = run(scenario())
    assert result["execution_order"] == ["T1", "T2", "T3", "T4"]
    assert artifacts.read_json("tasks.json")["tasks"][0]["context_slice"]["modules"][0]["id"] == "MOD-1"
    system = seen[0]["messages"][0]["content"]
    assert "Project Manager" in system and "suggested_level" in system
    assert "solution_architecture" in json.dumps(seen[0], ensure_ascii=False)
    events = [json.loads(line)["event"] for line in runtime.log_path.read_text(encoding="utf-8").splitlines()]
    assert events[:2] == ["run_started", "flow_started"] and "llm_request" in events and events[-1] == "flow_completed"


def test_manual_nfrs_become_manual_checks_not_task_requirements(tmp_path):
    spec = deepcopy(BA_SPEC)
    spec["non_functional_requirements"][0]["verification"] = "manual"
    items = pm_tasks()
    items[1]["nfr_ids"] = ["NFR-1"]
    artifacts = ready(tmp_path, spec)
    run(project_manager.run(artifacts, FakeRuntime(pm_output(items)), CONFIG))
    t2 = artifacts.read_json("tasks.json")["tasks"][1]["context_slice"]
    assert t2["non_functional_requirements"] == []
    assert [item["id"] for item in t2["manual_checks"]] == ["FR-2.AC2", "NFR-1"]


def test_greenfield_root_task_must_include_manifest_for_test_command(tmp_path):
    arch = sa_output(
        files=[{"path": "package.json", "purpose": "npm manifest", "kind": "config"}, *sa_output()["files"][1:]],
        runtime_contract={**sa_output()["runtime_contract"], "test_command": "npm test"},
    )
    bad = pm_output(tasks_with(0, target_paths=["src/shop/core", "tests"]))
    fixed = pm_output(tasks_with(0, target_paths=["src/shop/core", "tests", "package.json"]))
    runtime = FakeRuntime(bad, fixed)
    run(project_manager.run(ready(tmp_path, architecture=arch), runtime, CONFIG))
    violations = runtime.requests[1][1]["artifacts"]["rule_violations"]
    assert any("package.json" in item and "T1" in item for item in violations), violations


def test_brownfield_root_task_does_not_require_manifest_in_target_paths(tmp_path):
    (tmp_path / "existing.js").write_text("export const x = 1;\n", encoding="utf-8")
    arch = sa_output(
        files=[{"path": "package.json", "purpose": "npm manifest", "kind": "config"}, *sa_output()["files"][1:]],
        runtime_contract={**sa_output()["runtime_contract"], "test_command": "npm test"},
    )
    runtime = FakeRuntime(pm_output(tasks_with(0, target_paths=["src/shop/core", "tests"])))
    run(project_manager.run(ready(tmp_path, architecture=arch), runtime, CONFIG))
    assert len(runtime.requests) == 1


def test_cross_cutting_fr_ac_cannot_be_assigned_only_before_its_api_exists(tmp_path):
    arch = sa_output()
    # FR-1 is served by API-1 (in T2) AND API-2 (in T3). If T1 hoards FR-1.AC1 + FR-1.AC2 without API-1/API-2,
    # check_against must flag the DAG testability violation.
    arch["api_contracts"][1]["fr_ids"] = [*arch["api_contracts"][1].get("fr_ids", []), "FR-1"]
    bad_tasks = pm_tasks()
    # Move FR-1 ACs to T1 (which has no API-1 or API-2)
    bad_tasks[0]["acceptance_criteria_ids"] = ["FR-1.AC1", "FR-1.AC2"]
    bad_tasks[1]["acceptance_criteria_ids"] = ["FR-2.AC1"]
    check = project_manager.check_against(BA_SPEC, arch)
    problems = check(ProjectManagerOutput.model_validate(pm_output(bad_tasks)))
    assert any("FR-1" in p and "API-1" in p for p in problems), problems

    # Placing FR-1.AC1 on T2 (has API-1) and FR-1.AC2 on T3 (depends on T2, has API-2) satisfies DAG testability
    good_tasks = pm_tasks()
    good_tasks[1]["acceptance_criteria_ids"] = ["FR-1.AC1", "FR-2.AC1"]
    good_tasks[2]["acceptance_criteria_ids"] = [*good_tasks[2]["acceptance_criteria_ids"], "FR-1.AC2"]
    assert check(ProjectManagerOutput.model_validate(pm_output(good_tasks))) == []
