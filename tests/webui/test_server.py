"""raac.webui: API cục bộ (Host, chỉ nhận JSON), chạy flow/MAS nền với runtime và MAS giả, duyệt lệnh qua web."""

import asyncio
import json
import sys
import threading
import time
from pathlib import Path

import httpx
import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "pre_executor"))
from pe_helpers import BA_SPEC, pm_output, sa_output, with_coverage  # noqa: E402

from raac.pre_executor.artifacts import Artifacts  # noqa: E402
from raac.pre_executor.contracts import (BusinessAnalystOutput, ProjectManagerOutput,  # noqa: E402
                                         SolutionArchitectureOutput)
from raac.pre_executor.flows.project_manager import hydrate  # noqa: E402
from raac.webui.jobs import JobBusy, JobRunner  # noqa: E402
from raac.webui.server import WebState, create_server  # noqa: E402


class FakeRuntime:
    def __init__(self, *outputs):
        self.outputs, self.requests = list(outputs), []
        self.run_id, self.task_id = "chain-fake", "task-fake"

    async def run(self, role_name, request):
        self.requests.append((role_name, request))
        return with_coverage(self.outputs.pop(0))

    def usage(self):
        return {"prompt_tokens": 10, "completion_tokens": 2, "calls": 1}

    async def aclose(self, *, status="completed"):
        pass


class FakeMas:
    def __init__(self):
        self.calls = []

    async def __call__(self, ws, requirement, topology="chain", approval_handler=None, *, level="L3", **_kwargs):
        self.calls.append(level)
        return {"run_id": "chain-mas", "status": "completed", "verdict": "PASS", "diff": "+++ b/app.py\n",
                "usage": {"prompt_tokens": 50, "completion_tokens": 5}}


async def fake_ra(workspace, task_id, **_kwargs):
    from raac.ra.cli import RaArtifacts

    store = RaArtifacts(workspace)
    data = store.read_json("requirement_profile.json") or {"profiles": {}}
    data["profiles"][task_id] = {"task_id": task_id, "profile": [1, 1, 1, 1], "summary": "Simple", "inputs": {}}
    store.write_json("requirement_profile.json", data)
    return {"status": "done", "profile": [1, 1, 1, 1]}


@pytest.fixture
def server(tmp_path):
    started = []

    def start(state):
        instance = create_server(state, port=0)
        threading.Thread(target=instance.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True).start()
        started.append(instance)
        return httpx.Client(base_url=f"http://127.0.0.1:{instance.server_address[1]}", timeout=10)
    yield start
    for instance in started:
        instance.shutdown()
        instance.server_close()


def wait_job(client):
    for _ in range(200):
        job = client.get("/api/job").json()
        if job["status"] != "running":
            return job
        time.sleep(0.05)
    raise AssertionError("job không xong")


def runtime_factory(runtime):
    async def open_runtime(workspace, request_text, flow, model=None, **kwargs):
        return runtime
    return open_runtime


def test_assets_host_check_and_json_only(server, tmp_path):
    client = server(WebState(tmp_path))
    page = client.get("/")
    assert page.status_code == 200 and "RAAC Studio" in page.text and "script-src 'self'" in page.headers[
        "content-security-policy"]
    assert client.get("/app.js").status_code == 200
    assert client.get("/api/overview", headers={"Host": "evil.example:80"}).status_code == 403
    assert client.post("/api/request", content="text=x", headers={"Content-Type": "text/plain"}).status_code == 415
    assert client.get("/api/nope").status_code == 404


def test_request_then_clarify_rounds_until_done(server, tmp_path):
    runtime = FakeRuntime(
        {"complete": False, "questions": [{"id": "Q1", "text": "Ai dùng?", "options": ["Cá nhân", "Nhóm"],
                                           "default_answer": "Nhóm"}]},
        {"complete": True, "questions": []})
    client = server(WebState(tmp_path, open_runtime=runtime_factory(runtime)))
    assert client.get("/api/overview").json()["request"] is None
    assert client.post("/api/flow/run", json={"flow": "clarify"}).json()["error"].startswith("Chưa có yêu cầu")
    assert client.post("/api/request", json={"text": "Làm app việc nhóm"}).json()["request"] == "Làm app việc nhóm"
    assert "đã có yêu cầu" in client.post("/api/request", json={"text": "khác"}).json()["error"]

    assert client.post("/api/flow/run", json={"flow": "clarify"}).status_code == 200
    job = wait_job(client)
    assert job["status"] == "done" and any("clarify" in line for line in job["lines"])
    view = client.get("/api/clarify").json()
    assert view["rounds"][0]["questions"][0]["id"] == "Q1" and view["answers"]["Q1"] == "Nhóm"
    assert client.post("/api/clarify/answers", json={"answers": {"Q1": "Cá nhân"}}).json()["answers"]["Q1"] == "Cá nhân"

    client.post("/api/flow/run", json={"flow": "clarify"})
    assert wait_job(client)["status"] == "done"
    overview = client.get("/api/overview").json()
    assert overview["flows"]["clarify"]["state"] == "approved" and overview["usage_total"]["calls"] == 2
    assert Artifacts(tmp_path).read_json("clarification.json")[0]["answer"] == "Cá nhân"


def test_flow_errors_are_reported(server, tmp_path):
    Artifacts(tmp_path).save_request("Làm app")
    client = server(WebState(tmp_path, open_runtime=runtime_factory(FakeRuntime())))
    client.post("/api/flow/run", json={"flow": "business_analyst"})
    job = wait_job(client)
    assert job["status"] == "failed" and "clarify" in job["error"]  # gate: phải chốt clarify trước
    assert client.post("/api/flow/run", json={"flow": "x"}).json()["error"].startswith("Flow không hợp lệ")
    assert "quá ngắn" in client.post("/api/flow/run", json={"flow": "clarify", "note": "a"}).json()["error"]
    assert "không có" in client.post("/api/flow/approve", json={"flow": "clarify"}).json()["error"]


def plan_workspace(path: Path) -> Path:
    from raac.pre_executor import gate as macro_gate

    sources = Artifacts(path)
    ba = BusinessAnalystOutput.model_validate(BA_SPEC).model_dump()
    sa = SolutionArchitectureOutput.model_validate(sa_output()).model_dump()
    plan = hydrate(ProjectManagerOutput.model_validate(pm_output()).model_dump(), ba, sa, "greenfield")
    sources.write_text("answers.md", "# Answers\n")
    sources.write_json("clarification.json", [{"id": "Q1", "answer": "ok"}])
    sources.write_json("ba_spec.json", ba)
    sources.write_json("solution_architecture.json", sa)
    sources.write_json("tasks.json", plan)
    for flow in ("clarify", "business_analyst", "solution_architect", "project_manager"):
        macro_gate.approve(sources, flow)
    return path


def test_tasks_detail_and_mas_run(server, tmp_path):
    mas = FakeMas()
    client = server(WebState(plan_workspace(tmp_path), mas=mas, run_ra=fake_ra))
    tasks = client.get("/api/tasks").json()
    assert [t["id"] for t in tasks["tasks"]] == ["T1", "T2", "T3", "T4"] and tasks["test_command"] == "python -m pytest -q"
    detail = client.get("/api/task", params={"id": "T2"}).json()
    assert (
        detail["requirement"].startswith("## Immutable Global Contract (READ-ONLY)")
        and "# Task T2:" in detail["requirement"]
        and not detail["requirement_sent"]
        and "context_slice" not in detail["task"]
    )
    assert client.get("/api/task", params={"id": "T9"}).status_code == 404
    assert "Level phải là" in client.post("/api/micro/run", json={"task": "T1", "level": "L9"}).json()["error"]

    client.post("/api/micro/run", json={"task": "T1", "level": "L2", "gate": False})
    job = wait_job(client)
    assert job["status"] == "done" and mas.calls == ["L2"] and any("PASSED" in line for line in job["lines"])
    rows = {t["id"]: t for t in client.get("/api/tasks").json()["tasks"]}
    assert rows["T1"]["micro"]["status"] == "passed" and rows["T1"]["micro"]["level"] == "L2"
    assert client.get("/api/task", params={"id": "T1"}).json()["requirement_sent"]
    assert client.get("/api/overview").json()["micro_usage"]["prompt_tokens"] == 50
    assert "L4" in client.get("/api/tasks").json()["levels"]
    client.post("/api/micro/run", json={"task": "T3", "level": "L1", "gate": False})
    assert "T3 phụ thuộc T2" in wait_job(client)["error"]


def test_workspace_switch_and_trace_validation(server, tmp_path):
    client = server(WebState(None))
    assert client.get("/api/overview").json() == {"workspace": None}
    assert "không tồn tại" in client.post("/api/workspace", json={"path": str(tmp_path / "nope")}).json()["error"]
    assert client.post("/api/workspace", json={"path": str(tmp_path)}).json()["workspace"] == str(tmp_path.resolve())
    assert client.get("/api/trace", params={"run_id": "../etc"}).json()["error"] == "run_id không hợp lệ"
    assert client.get("/api/mas_live", params={"run_id": "chain-..x"}).json()["error"] == "run_id không hợp lệ"
    assert client.get("/api/mas_live", params={"run_id": "chain-khong-co"}).status_code == 404
    assert client.get("/api/mas_handoffs", params={"run_id": "chain-x", "agent": "../a"}).json()["error"] == "Tên role không hợp lệ"


def test_toolchain_endpoint_resolves_the_runtime_contract(server, tmp_path, monkeypatch):
    from raac import toolchains

    monkeypatch.setattr(toolchains, "detect_all", lambda max_age=0: {"detected_at": "now", "platform": "t", "tools": {
        "python": [{"bin": "/py", "version": "3.12.0", "source": "PATH"}]}})
    client = server(WebState(plan_workspace(tmp_path), mas=FakeMas()))
    data = client.get("/api/toolchain").json()
    assert data["selected"]["python"]["matches"] and data["path_prepend"] == ["/py"]


def test_approval_waits_for_the_web_answer_and_only_one_job_runs():
    runner = JobRunner()
    request = {"invocation_id": "i", "revision": 1, "operation_id": "o", "arguments_hash": "h", "role": "Tester",
               "tool": "run_tests", "arguments": {"command": "pytest"}}

    async def work(job):
        decision = await job.approve(request)
        return {"approved": decision.approve}

    job = runner.start("task", "MAS", work)
    for _ in range(100):
        if job.snapshot()["approvals"]:
            break
        time.sleep(0.02)
    pending = job.snapshot()["approvals"]
    assert pending[0]["request"]["tool"] == "run_tests" and pending[0]["request"]["arguments"] == {"command": "pytest"}
    with pytest.raises(JobBusy):
        runner.start("task", "khác", work)
    assert not job.answer("sai-id", True) and job.answer(pending[0]["id"], True)
    for _ in range(100):
        if job.status != "running":
            break
        time.sleep(0.02)
    assert job.status == "done" and job.result == {"approved": True}
    assert any("Đã cho phép" in line for line in job.lines)


def test_failed_job_keeps_the_error():
    runner = JobRunner()

    async def boom(job):
        await asyncio.sleep(0)
        raise ValueError("hỏng")

    job = runner.start("flow", "x", boom)
    for _ in range(100):
        if job.status != "running":
            break
        time.sleep(0.02)
    assert job.status == "failed" and job.error == "hỏng"


def test_run_all_from_the_web(server, tmp_path):
    mas = FakeMas()
    client = server(WebState(plan_workspace(tmp_path), mas=mas, run_ra=fake_ra))
    assert "Level phải là" in client.post("/api/micro/run", json={"level": "L9"}).json()["error"]
    client.post("/api/micro/run", json={"level": "auto", "gate": False})  # cả chuỗi qua RAAC v1 controller
    job = wait_job(client)
    assert job["status"] == "done" and job["result"]["tasks"] == ["T1", "T2", "T3", "T4"] and mas.calls == ["L1"] * 4


def test_run_all_preserves_passed_task_after_config_change(server, tmp_path):
    from raac.orchestration.store import OrchestrationArtifacts

    workspace = plan_workspace(tmp_path)
    mas = FakeMas()
    client = server(WebState(workspace, mas=mas, run_ra=fake_ra))
    options = {"level": "L3", "gate": False}
    assert client.post("/api/micro/run", json={"task": "T1", **options}).status_code == 200
    assert wait_job(client)["status"] == "done"

    store = OrchestrationArtifacts(workspace)
    saved = store.load_state()
    first_task = saved.tasks["T1"]
    saved.provenance["configs"]["configs/llm.yaml"]["sha256"] = "0" * 64
    store.save_state(saved)

    assert client.post("/api/micro/run", json=options).status_code == 200
    job = wait_job(client)
    assert job["status"] == "done", job["error"]
    assert job["result"]["tasks"] == ["T1", "T2", "T3", "T4"]
    assert mas.calls == ["L3"] * 4
    state = store.load_state()
    assert state.tasks["T1"] == first_task
    assert state.provenance == saved.provenance


def test_env_card_blocks_mas_until_values_are_saved(server, tmp_path, monkeypatch):
    monkeypatch.delenv("DB_PASSWORD", raising=False)
    ws = plan_workspace(tmp_path)
    (ws / "src/main/resources").mkdir(parents=True)
    (ws / "src/main/resources/application.yml").write_text("pw: ${DB_PASSWORD}\n", encoding="utf-8")
    client = server(WebState(ws, mas=FakeMas(), run_ra=fake_ra))
    status = client.get("/api/env").json()
    assert status["missing"] == ["DB_PASSWORD"] and status["secret"]["DB_PASSWORD"] and "values" not in status
    assert "Thiếu biến môi trường bắt buộc: DB_PASSWORD" in client.post(
        "/api/micro/run", json={"task": "T1", "level": "L2", "gate": False}).json()["error"]
    assert client.post("/api/env", json={"values": {"DB_PASSWORD": "pw"}}).json()["missing"] == []
    assert "pw" not in client.get("/api/env").text.replace("DB_PASSWORD", "")
    client.post("/api/micro/run", json={"task": "T1", "level": "L2", "gate": False})
    assert wait_job(client)["status"] == "done"


def test_manual_l3_topology_and_no_context_compaction_toggle(server, tmp_path):
    seen = []

    class InspectMas(FakeMas):
        async def __call__(self, ws, requirement, topology="chain", approval_handler=None, *, level="L3", **kwargs):
            seen.append((level, topology, kwargs.get("hub"), "context_enabled" in kwargs))
            return await super().__call__(ws, requirement, topology, approval_handler, level=level, **kwargs)
    client = server(WebState(plan_workspace(tmp_path), mas=InspectMas(), run_ra=fake_ra))
    assert "context_compaction" not in client.get("/api/tasks").json()
    assert "Topology phải là" in client.post("/api/micro/run", json={"task": "T1", "level": "L3",
                                                                     "topology": "ring"}).json()["error"]
    client.post("/api/micro/run", json={"task": "T1", "level": "L3", "topology": "chain", "gate": False})
    assert wait_job(client)["status"] == "done"
    # A stale client may still send "context"; it is ignored and never reaches MAS.
    client.post("/api/micro/run", json={"task": "T2", "level": "L3", "topology": "star", "gate": False, "context": True})
    assert wait_job(client)["status"] == "done"
    assert seen == [("L3", "chain", None, False), ("L3", "star", "llm", False)]


def test_rerun_gate_button_and_endpoint_after_gate_failure(server, tmp_path):
    ws = plan_workspace(tmp_path)
    flag = ws / "ok.flag"
    tasks_path = ws / ".raac/pre_executor/tasks.json"
    tasks_data = json.loads(tasks_path.read_text(encoding="utf-8"))
    tasks_data["global_runtime_contract"]["test_command"] = (
        f'"{sys.executable}" -c "import pathlib, sys; sys.exit(0 if pathlib.Path(\'ok.flag\').exists() else 1)"'
    )
    tasks_path.write_text(json.dumps(tasks_data), encoding="utf-8")
    from raac.pre_executor import gate as pe_gate
    pe_gate.approve(Artifacts(ws), "project_manager")

    client = server(WebState(ws, mas=FakeMas(), run_ra=fake_ra))
    client.post("/api/micro/run", json={"task": "T1", "level": "L1", "gate": True, "approve": "all"})
    job = wait_job(client)
    assert job["status"] == "done" and job["result"]["status"] == "failed"
    row = next(t for t in client.get("/api/tasks").json()["tasks"] if t["id"] == "T1")
    assert row["micro"]["gate_retry"] is True and row["micro"]["error"]

    flag.write_text("1", encoding="utf-8")
    client.post("/api/orch/gate", json={"task": "T1", "approve": "all"})
    gate_job = wait_job(client)
    assert gate_job["status"] == "done" and gate_job["result"]["status"] == "passed"
    row_after = next(t for t in client.get("/api/tasks").json()["tasks"] if t["id"] == "T1")
    assert row_after["micro"]["status"] == "passed" and row_after["micro"]["gate_retry"] is False


def test_models_api_persists_per_component_overrides_and_forwards_to_macro_ra_and_mas(server, tmp_path):
    ws = plan_workspace(tmp_path)
    Artifacts(ws).save_request("demo request")
    seen_runtime = []
    seen_ra = []
    seen_mas = []

    async def recording_runtime(workspace, req, flow, *, model=None, **kwargs):
        seen_runtime.append((flow, model))
        raise RuntimeError("stop-after-model-check")

    async def recording_ra(workspace, task_id, *, model=None, **kwargs):
        seen_ra.append((task_id, model))
        await fake_ra(workspace, task_id)

    class RecordingMas(FakeMas):
        async def __call__(self, workspace, requirement, topology="chain", approval_handler=None, *, level="L3", **kwargs):
            seen_mas.append((kwargs.get("model"), kwargs.get("role_models")))
            return await super().__call__(workspace, requirement, topology, approval_handler, level=level, **kwargs)

    state = WebState(ws, mas=RecordingMas(), open_runtime=recording_runtime, run_ra=recording_ra,
                     list_models=lambda: ["cc/claude-opus-5-5", "ds/deepseek-v4-pro"])
    client = server(state)

    # 1. GET /api/models & /api/models/available
    initial = client.get("/api/models").json()
    assert initial["custom_count"] == 0 and initial["overrides"] == {}
    avail = client.get("/api/models/available").json()
    assert avail["error"] is None and avail["models"] == ["cc/claude-opus-5-5", "ds/deepseek-v4-pro"]

    micro = next(group for group in initial["groups"] if group["id"] == "micro")
    assert {"team_lead", "advisor", "specialist_reviewer", "security_reviewer"} <= {i["id"] for i in micro["items"]}

    # 2. Validate bad key
    assert client.post("/api/models", json={"overrides": {"unknown_role": "x"}}).status_code == 400

    # 3. Save per-component overrides -> persisted to .raac/webui_models.json
    saved = client.post("/api/models", json={"overrides": {
        "default": "ds/deepseek-v4-pro",
        "business_analyst": "cc/claude-opus-5-5",
        "requirement_analyzer": "ds/deepseek-v4.1-flash",
        "coder": "cx/gpt-6-astra",
        "reviewer": "cc/claude-opus-5-5",
    }}).json()
    assert saved["custom_count"] == 5
    assert saved["effective"]["clarifier"] == "ds/deepseek-v4-pro"  # kế thừa default
    assert saved["effective"]["business_analyst"] == "cc/claude-opus-5-5"
    assert saved["effective"]["coder"] == "cx/gpt-6-astra"
    assert (ws / ".raac/webui_models.json").is_file()
    assert client.get("/api/overview").json()["models"]["custom_count"] == 5

    # 4. Macro flow receives its specific override
    assert client.post("/api/flow/run", json={"flow": "business_analyst", "note": "sửa chút"}).status_code == 200
    wait_job(client)
    assert seen_runtime[-1] == ("business_analyst", "cc/claude-opus-5-5")

    # 5. Direct RA analyze receives requirement_analyzer override
    assert client.post("/api/ra/analyze", json={"task": "T1"}).status_code == 200
    wait_job(client)
    assert seen_runtime[-1] == ("analyze", "ds/deepseek-v4.1-flash")

    # 6a. Forced level L3 skips RA (saves tokens) while forwarding default model and per-role role_models
    assert client.post("/api/micro/run", json={"task": "T1", "level": "L3", "topology": "chain", "gate": False}).status_code == 200
    assert wait_job(client)["status"] == "done"
    assert seen_ra == []
    assert seen_mas[-1] == ("ds/deepseek-v4-pro", {"coder": "cx/gpt-6-astra", "reviewer": "cc/claude-opus-5-5"})

    # 6b. Auto level invokes RA with its requirement_analyzer override
    assert client.post("/api/micro/run", json={"task": "T1", "level": "auto", "topology": "chain", "gate": False}).status_code == 200
    assert wait_job(client)["status"] == "done"
    assert seen_ra[-1] == ("T1", "ds/deepseek-v4.1-flash")

    # 7. Reloading state from same workspace restores overrides; reset clears file
    reloaded = WebState(ws)
    assert reloaded.models_status()["overrides"]["coder"] == "cx/gpt-6-astra"
    reset = client.post("/api/models", json={"reset": True}).json()
    assert reset["custom_count"] == 0 and not (ws / ".raac/webui_models.json").exists()


def test_mas_context_endpoint_returns_live_turns_and_validates_params(server, tmp_path, monkeypatch):
    from raac.webui import server as srv_mod

    monkeypatch.setattr(srv_mod, "RESULTS", tmp_path)
    run_dir = tmp_path / "chain-livectx"
    run_dir.mkdir()
    (run_dir / "llm.jsonl").write_text("\n".join([
        json.dumps({"event": "llm_request", "agent_id": "coder", "agent_call_id": "a1", "llm_call_id": "c1",
                    "round": 1, "turn": 1, "request": {"model": "m1", "messages": [
                        {"role": "system", "content": "S"}, {"role": "user", "content": "U"}]}}),
        json.dumps({"event": "llm_call", "agent_id": "coder", "agent_call_id": "a1", "llm_call_id": "c1",
                    "round": 1, "turn": 1, "status": 200, "usage": {"prompt_tokens": 50, "completion_tokens": 10}}),
    ]) + "\n", encoding="utf-8")

    client = server(WebState(None))
    assert client.get("/api/mas_context", params={"run_id": "chain-livectx", "agent": "../x"}).status_code == 400
    assert client.get("/api/mas_context", params={"run_id": "chain-livectx", "agent": "coder", "turn": "abc"}).status_code == 400
    resp = client.get("/api/mas_context", params={"run_id": "chain-livectx", "agent": "coder"})
    assert resp.status_code == 200
    body = resp.json()
    assert body["turn_count"] == 1 and body["turns"][0]["prompt_tokens"] == 50
    assert [m["role"] for m in body["messages"]] == ["system", "user"]


def test_mas_context_returns_diff_response_tool_schemas_and_raw_payload(server, tmp_path, monkeypatch):
    from raac.webui import server as srv_mod
    from raac.webui.mas_live import MAX_MSG_DISPLAY_CHARS

    monkeypatch.setattr(srv_mod, "RESULTS", tmp_path)
    run_dir = tmp_path / "chain-ctxfull"
    run_dir.mkdir()
    big_text = "A" * (MAX_MSG_DISPLAY_CHARS + 500)
    tool_def = {
        "type": "function",
        "function": {
            "name": "read_file",
            "description": "Read a file",
            "parameters": {"type": "object", "properties": {"path": {"type": "string"}}},
        },
    }
    (run_dir / "llm.jsonl").write_text("\n".join([
        json.dumps({
            "event": "llm_request", "agent_id": "coder", "agent_call_id": "a1", "llm_call_id": "c1",
            "round": 1, "turn": 1,
            "request": {
                "model": "m1", "temperature": 0.0, "max_tokens": 4096, "tool_choice": "auto",
                "tools": [tool_def],
                "messages": [{"role": "system", "content": "SYS"}, {"role": "user", "content": "TASK"}],
            },
        }),
        json.dumps({
            "event": "llm_call", "agent_id": "coder", "agent_call_id": "a1", "llm_call_id": "c1",
            "round": 1, "turn": 1, "status": 200,
            "usage": {"prompt_tokens": 100, "completion_tokens": 20, "cached_tokens": 0},
        }),
        json.dumps({
            "event": "llm_response", "agent_id": "coder", "agent_call_id": "a1", "llm_call_id": "c1",
            "round": 1, "turn": 1, "finish_reason": "tool_calls", "served_model": "m1-served",
            "message": {
                "role": "assistant", "content": "",
                "tool_calls": [{"id": "tc1", "type": "function", "function": {"name": "read_file", "arguments": "{\"path\":\"app.py\"}"}}],
            },
        }),
        json.dumps({
            "event": "llm_request", "agent_id": "coder", "agent_call_id": "a1", "llm_call_id": "c2",
            "round": 1, "turn": 2,
            "request": {
                "model": "m1", "temperature": 0.0, "max_tokens": 4096, "tool_choice": "auto",
                "tools": [tool_def],
                "messages": [
                    {"role": "system", "content": "SYS"},
                    {"role": "user", "content": "TASK"},
                    {"role": "assistant", "content": "", "tool_calls": [{"id": "tc1", "type": "function", "function": {"name": "read_file", "arguments": "{\"path\":\"app.py\"}"}}]},
                    {"role": "tool", "tool_call_id": "tc1", "content": big_text},
                ],
            },
        }),
        json.dumps({
            "event": "llm_call", "agent_id": "coder", "agent_call_id": "a1", "llm_call_id": "c2",
            "round": 1, "turn": 2, "status": 200,
            "usage": {"prompt_tokens": 240, "completion_tokens": 35, "cached_tokens": 80},
        }),
        json.dumps({
            "event": "llm_response", "agent_id": "coder", "agent_call_id": "a1", "llm_call_id": "c2",
            "round": 1, "turn": 2, "finish_reason": "stop", "served_model": "m1-served",
            "message": {"role": "assistant", "content": "{\"summary\":\"done\"}"},
        }),
    ]) + "\n", encoding="utf-8")

    client = server(WebState(None))
    resp = client.get("/api/mas_context", params={"run_id": "chain-ctxfull", "agent": "coder"})
    assert resp.status_code == 200
    body = resp.json()
    assert body["turn_count"] == 2 and body["selected_index"] == 1
    assert body["turns"][1]["cached_tokens"] == 80
    assert body["request_meta"]["tool_choice"] == "auto"
    assert len(body["tool_schemas"]) == 1 and body["tool_schemas"][0]["name"] == "read_file"
    assert body["response"]["finish_reason"] == "stop" and body["response"]["content"] == "{\"summary\":\"done\"}"
    assert body["diff_summary"]["has_prev"] is True
    assert body["diff_summary"]["prefix_unchanged"] == 2
    assert body["diff_summary"]["added_count"] == 2
    assert body["diff_summary"]["prefix_broken"] is False
    assert [m["diff_status"] for m in body["messages"]] == ["same", "same", "added", "added"]
    assert body["messages"][3]["truncated"] is True

    full_body = client.get("/api/mas_context", params={"run_id": "chain-ctxfull", "agent": "coder", "full": "1"}).json()
    assert full_body["messages"][3]["truncated"] is False
    assert full_body["messages"][3]["content"] == big_text

    raw_resp = client.get("/api/mas_context_raw", params={"run_id": "chain-ctxfull", "agent": "coder", "turn": "0"})
    assert raw_resp.status_code == 200
    raw = raw_resp.json()
    assert raw["selected_index"] == 0
    assert raw["request"]["tools"][0]["function"]["name"] == "read_file"
    assert raw["response"]["finish_reason"] == "tool_calls"
    assert raw["response"]["message"]["tool_calls"][0]["id"] == "tc1"


def test_stop_job_cancels_running_job_and_records_run_id(server, tmp_path):
    ws = plan_workspace(tmp_path)
    started = threading.Event()

    class BlockingMas:
        async def __call__(self, workspace, requirement, topology="chain", approval_handler=None, *,
                           level="L3", run_handler=None, **_kwargs):
            if run_handler:
                run_handler({"run_id": "chain-stopped-1", "level": level, "topology": topology})
            started.set()
            if approval_handler:
                await approval_handler({
                    "invocation_id": "i1", "revision": 1, "operation_id": "o1", "arguments_hash": "h1",
                    "role": "Tester", "tool": "run_tests", "arguments": {"command": "pytest"},
                })
            await asyncio.sleep(30)
            return {"run_id": "chain-stopped-1", "status": "completed", "verdict": "PASS"}

    client = server(WebState(ws, mas=BlockingMas(), run_ra=fake_ra))
    # Idle -> 400
    assert client.post("/api/job/stop", json={}).status_code == 400

    assert client.post("/api/micro/run", json={"task": "T1", "level": "L3", "topology": "chain",
                                               "approve": "ask", "gate": False}).status_code == 200
    assert started.wait(timeout=5)
    # Wait until approval is pending or job is clearly running inside MAS
    for _ in range(50):
        j = client.get("/api/job").json()
        if j and j.get("approvals"):
            break
        time.sleep(0.02)

    stop_resp = client.post("/api/job/stop", json={})
    assert stop_resp.status_code == 200 and stop_resp.json()["cancel_requested"] is True
    job = wait_job(client)
    assert job["status"] == "cancelled"

    tasks = {t["id"]: t for t in client.get("/api/tasks").json()["tasks"]}
    assert tasks["T1"]["micro"]["status"] == "failed"
    assert tasks["T1"]["micro"]["run_id"] == "chain-stopped-1"


def test_mas_live_resume_metadata_and_resume_role_endpoint(server, tmp_path, monkeypatch):
    from raac.orchestration.store import OrchestrationArtifacts, TaskAttempt, TaskRecord
    from raac.webui import server as srv_mod

    ws = plan_workspace(tmp_path / "ws")
    results_dir = tmp_path / "results"
    run_dir = results_dir / "chain-stopped-l3"
    run_dir.mkdir(parents=True)
    # Simulate an L3 run stopped mid-Tester (only llm.jsonl, NO result.json)
    (run_dir / "llm.jsonl").write_text("\n".join([
        json.dumps({"event": "run_started", "level": "L3", "decision": {"topology": "chain"}}),
        json.dumps({"event": "agent_completed", "agent_id": "analyst", "output": {
            "summary": "s", "acceptance_criteria": ["ac1"]}}),
        json.dumps({"event": "agent_completed", "agent_id": "planner", "output": {
            "summary": "p", "steps": ["step1"]}}),
        json.dumps({"event": "agent_completed", "agent_id": "coder", "output": {
            "summary": "c", "patch": "diff --git a/a.py b/a.py\n+ok\n", "evidence": ["e1"]}}),
        json.dumps({"event": "agent_started", "agent_id": "tester"}),
        json.dumps({"event": "run_cancelled", "stop_reason": "cancelled"}),
    ]) + "\n", encoding="utf-8")
    monkeypatch.setattr(srv_mod, "RESULTS", results_dir)

    # Seed state.json linking T1 to chain-stopped-l3
    from raac.orchestration import runner as orch_runner
    _, _, _, _, store, state_obj = orch_runner._prepare(
        ws, config=None, config_path=None, force_level=None, project=orch_runner.PROJECT, enforce_provenance=False,
    )
    state_obj.tasks["T1"].status = "failed"
    state_obj.tasks["T1"].mas_run_id = "chain-stopped-l3"
    state_obj.tasks["T1"].attempts.append(TaskAttempt(
        attempt=1, started_at="2026-12-01T00:00:00Z", finished_at="2026-12-01T00:01:00Z",
        profile=[2, 2, 2, 2], decision={"level": "L3", "topology": "chain", "profile": [2, 2, 2, 2]},
        mas_run_id="chain-stopped-l3", mas_status="cancelled", error="cancelled",
    ))
    store.save_state(state_obj)

    captured = []

    class ResumeInspectMas(FakeMas):
        async def __call__(self, workspace, requirement, topology="chain", approval_handler=None, *,
                           level="L3", resume_from=None, **kwargs):
            captured.append((level, topology, resume_from))
            return {"run_id": "chain-resumed-1", "status": "completed", "verdict": "PASS",
                    "diff": "+++ b/a.py\n", "usage": {"prompt_tokens": 12, "completion_tokens": 3}}

    client = server(WebState(ws, mas=ResumeInspectMas(), run_ra=fake_ra))

    live = client.get("/api/mas_live", params={"run_id": "chain-stopped-l3"})
    assert live.status_code == 200
    snap = live.json()
    assert snap["task_id"] == "T1"
    assert snap["resumable_roles"] == ["analyst", "planner", "coder", "tester"]
    assert snap["recommended_resume"] == "tester"

    # Missing prerequisite (reviewer needs tester report) -> immediate 400
    bad = client.post("/api/orch/resume_role", json={
        "task": "T1", "run_id": "chain-stopped-l3", "role": "reviewer", "gate": False,
    })
    assert bad.status_code == 400 and "Tester" in bad.json()["error"]

    # Valid resume from tester with user note
    ok = client.post("/api/orch/resume_role", json={
        "task": "T1", "run_id": "chain-stopped-l3", "role": "tester",
        "gate": False, "note": "Chỉ chạy unit test",
    })
    assert ok.status_code == 200
    job = wait_job(client)
    assert job["status"] == "done" and job["result"]["status"] == "passed"
    assert len(captured) == 1
    lvl, topo, rf = captured[0]
    assert lvl == "L3" and topo == "chain"
    assert rf["entry_node"] == "tester" and rf["source_run_id"] == "chain-stopped-l3"
    assert rf["state"]["spec"]["summary"] == "s"
    assert rf["state"]["plan"]["summary"] == "p"
    assert rf["state"]["hub_note"] == "Chỉ chạy unit test"
    tasks = {t["id"]: t for t in client.get("/api/tasks").json()["tasks"]}
    assert tasks["T1"]["micro"]["status"] == "passed" and tasks["T1"]["micro"]["run_id"] == "chain-resumed-1"


def test_env_missing_structured_error_contract_and_custom_keys(server, tmp_path, monkeypatch):
    for key in ("APP_SECRET", "ESMS_API_KEY", "EXTRA_KEY"):
        monkeypatch.delenv(key, raising=False)
    ws = plan_workspace(tmp_path)
    # Add contract env_vars descriptions to tasks.json
    tasks_path = ws / ".raac/pre_executor/tasks.json"
    tasks_data = json.loads(tasks_path.read_text(encoding="utf-8"))
    tasks_data["global_runtime_contract"]["env_vars"] = {
        "APP_SECRET": "Bí mật ký HMAC phía máy chủ.",
        "ESMS_API_KEY": "Khóa API eSMS.vn.",
        "JAVA_HOME": "Thư mục JDK",
    }
    tasks_path.write_text(json.dumps(tasks_data), encoding="utf-8")
    from raac.pre_executor import gate as pe_gate
    pe_gate.approve(Artifacts(ws), "project_manager")
    (ws / "backend/src/main/resources").mkdir(parents=True)
    (ws / "backend/src/main/resources/application.yml").write_text("secret: ${APP_SECRET}\n", encoding="utf-8")

    client = server(WebState(ws, mas=FakeMas(), run_ra=fake_ra))

    ov = client.get("/api/overview").json()
    assert ov["env"]["missing_count"] == 1 and ov["env"]["missing"] == ["APP_SECRET"]
    assert ov["env"]["contract_count"] == 2  # JAVA_HOME excluded

    # Starting MAS returns structured code=missing_env so the frontend can immediately open the Env modal
    blocked = client.post("/api/micro/run", json={"task": "T1", "level": "L1", "gate": False})
    assert blocked.status_code == 400
    payload = blocked.json()
    assert payload["code"] == "missing_env"
    assert payload["missing"] == ["APP_SECRET"]
    assert payload["env"]["descriptions"]["APP_SECRET"] == "Bí mật ký HMAC phía máy chủ."

    # Reject invalid env key name
    bad = client.post("/api/env", json={"values": {"123BAD": "x"}})
    assert bad.status_code == 400

    # Save required + contract + custom key -> no secret values ever returned in API
    saved = client.post("/api/env", json={"values": {
        "APP_SECRET": "sec-abc-999",
        "ESMS_API_KEY": "esms-xyz-888",
        "EXTRA_KEY": "val-777",
    }})
    assert saved.status_code == 200
    body = saved.json()
    assert body["missing"] == []
    assert body["provided"]["APP_SECRET"] == ".env"
    assert body["contract_provided"]["ESMS_API_KEY"] == ".env"
    assert body["custom_keys"] == ["EXTRA_KEY"]
    assert "sec-abc-999" not in saved.text and "esms-xyz-888" not in saved.text and "val-777" not in saved.text

    # Delete custom key
    after_del = client.post("/api/env", json={"delete": ["EXTRA_KEY"]}).json()
    assert after_del["custom_keys"] == []
    assert after_del["provided"]["APP_SECRET"] == ".env"


def test_mid_pipeline_env_request_pauses_job_and_resumes_after_web_submit(server, tmp_path, monkeypatch):
    import os

    for key in ("APP_SECRET", "ESMS_API_KEY"):
        monkeypatch.delenv(key, raising=False)
    ws = plan_workspace(tmp_path)
    observed = []

    class MidEnvMas:
        async def __call__(self, workspace, requirement, topology="chain", approval_handler=None, *,
                           level="L3", **_kwargs):
            cfg_file = workspace / "backend/src/main/resources/application.yml"
            if not cfg_file.exists():
                cfg_file.parent.mkdir(parents=True, exist_ok=True)
                cfg_file.write_text("app:\n  secret: ${APP_SECRET}\n  esms: ${ESMS_API_KEY}\n", encoding="utf-8")
            else:
                observed.append((os.environ.get("APP_SECRET"), os.environ.get("ESMS_API_KEY")))
            return {"run_id": "chain-mid", "status": "completed", "verdict": "PASS",
                    "diff": "+++ b/a.py\n", "usage": {"prompt_tokens": 10, "completion_tokens": 2}}

    client = server(WebState(ws, mas=MidEnvMas(), run_ra=fake_ra))
    resp = client.post("/api/micro/run", json={"level": "L1", "gate": False, "approve": "all"})
    assert resp.status_code == 200

    # Wait for pipeline to pause before T2 waiting for APP_SECRET & ESMS_API_KEY
    env_req = None
    for _ in range(100):
        j = client.get("/api/job").json()
        if j and j.get("env_requests"):
            env_req = j["env_requests"][0]
            break
        time.sleep(0.05)
    assert env_req is not None
    assert env_req["request"]["task_id"] == "T2"
    assert env_req["request"]["missing"] == ["APP_SECRET", "ESMS_API_KEY"]

    # Partial submission keeps the job paused and reports the remaining missing key
    partial = client.post("/api/env/submit", json={"id": env_req["id"], "values": {"APP_SECRET": "top-secret-1"}})
    assert partial.status_code == 400 and "ESMS_API_KEY" in partial.json()["error"]
    still = client.get("/api/job").json()
    assert still["status"] == "running" and still["env_requests"][0]["request"]["missing"] == ["ESMS_API_KEY"]

    # Submitting the remaining key resumes the pipeline and never leaks secrets into job logs
    complete = client.post("/api/env/submit", json={"id": env_req["id"], "values": {"ESMS_API_KEY": "top-secret-2"}})
    assert complete.status_code == 200 and complete.json()["ok"] is True
    job = wait_job(client)
    assert job["status"] == "done" and job["result"]["status"] == "completed"
    assert job["result"]["tasks"] == ["T1", "T2", "T3", "T4"]
    assert observed == [("top-secret-1", "top-secret-2")] * 3
    assert "top-secret-1" not in "\n".join(job["lines"]) and "top-secret-2" not in "\n".join(job["lines"])


def test_mid_pipeline_env_request_cancel_stops_cleanly(server, tmp_path, monkeypatch):
    monkeypatch.delenv("APP_SECRET", raising=False)
    ws = plan_workspace(tmp_path)

    class MidEnvMas:
        async def __call__(self, workspace, requirement, topology="chain", approval_handler=None, *,
                           level="L3", **_kwargs):
            cfg_file = workspace / "backend/src/main/resources/application.yml"
            cfg_file.parent.mkdir(parents=True, exist_ok=True)
            cfg_file.write_text("app:\n  secret: ${APP_SECRET}\n", encoding="utf-8")
            return {"run_id": "chain-mid-cancel", "status": "completed", "verdict": "PASS",
                    "diff": "+++ b/a.py\n", "usage": {"prompt_tokens": 10, "completion_tokens": 2}}

    client = server(WebState(ws, mas=MidEnvMas(), run_ra=fake_ra))
    assert client.post("/api/micro/run", json={"level": "L1", "gate": False, "approve": "all"}).status_code == 200

    req_id = None
    for _ in range(100):
        j = client.get("/api/job").json()
        if j and j.get("env_requests"):
            req_id = j["env_requests"][0]["id"]
            break
        time.sleep(0.05)
    assert req_id is not None

    cancel_resp = client.post("/api/env/submit", json={"id": req_id, "cancel": True})
    assert cancel_resp.status_code == 200 and cancel_resp.json()["cancelled"] is True
    job = wait_job(client)
    assert job["status"] == "failed" and "APP_SECRET" in (job["error"] or "")


@pytest.mark.asyncio
@pytest.mark.parametrize("stream_options, expected_stream", [({}, True), ({"model_stream": False}, False)])
async def test_mas_runner_forwards_task_and_stream_options(tmp_path, monkeypatch, stream_options, expected_stream):
    from types import SimpleNamespace
    from raac import mas_cli

    captured = {}

    async def fake_run_local(workspace, requirement, **kwargs):
        captured["workspace"] = workspace
        captured["requirement"] = requirement
        captured.update(kwargs)
        return {"run_id": "chain-1", "status": "completed", "verdict": "PASS"}

    monkeypatch.setattr(mas_cli, "run_local", fake_run_local)
    state = WebState(tmp_path)
    job = SimpleNamespace(meta={}, log=lambda *_a, **_k: None, on_trace=lambda *_a, **_k: None, approve=None)
    run = state._mas_runner(job, "all", **stream_options)

    criteria = [{"id": "FR-1.AC1", "description": "Must work"}]
    task_art = {"id": "T1", "title": "Init"}
    # The orchestrator requests streaming when it passes a trace subscriber.
    # Studio independently chooses whether to stream model responses.
    await run(tmp_path, "Build it", stream=True, acceptance_criteria=criteria, task_artifact=task_art)

    assert captured["acceptance_criteria"] == criteria
    assert captured["task_artifact"] == task_art
    assert captured["stream"] is expected_stream
    assert captured["event_handler"] is job.on_trace


def test_model_stream_option_reaches_each_mas_entry_point(server, tmp_path, monkeypatch):
    state = WebState(tmp_path)

    def capture(*args, model_stream, context_summary=None):
        return {"model_stream": model_stream}

    monkeypatch.setattr(state, "start_task", capture)
    monkeypatch.setattr(state, "start_resume_role", capture)
    client = server(state)
    for path, body in (
        ("/api/micro/run", {"task": "T1"}),
        ("/api/micro/run", {}),
        ("/api/orch/resume_role", {"task": "T1", "run_id": "chain-1", "role": "tester"}),
    ):
        for options, expected in (({}, True), ({"model_stream": True}, True), ({"model_stream": False}, False)):
            response = client.post(path, json={**body, **options})
            assert response.status_code == 200
            assert response.json()["model_stream"] is expected


def test_context_summary_option_is_off_by_default_and_reaches_each_mas_entry_point(server, tmp_path, monkeypatch):
    state = WebState(tmp_path)

    def capture(*args, model_stream, context_summary=None):
        return {"context_summary": context_summary}

    monkeypatch.setattr(state, "start_task", capture)
    monkeypatch.setattr(state, "start_resume_role", capture)
    client = server(state)
    for path, body in (
        ("/api/micro/run", {}),
        ("/api/orch/resume_role", {"task": "T1", "run_id": "chain-1", "role": "coder"}),
    ):
        assert client.post(path, json=body).json()["context_summary"] == {"enabled": False, "trigger_tokens": 300000}
        on = client.post(path, json={**body, "context_summary": True, "summary_tokens": 150000}).json()
        assert on["context_summary"] == {"enabled": True, "trigger_tokens": 150000}
        too_small = client.post(path, json={**body, "context_summary": True, "summary_tokens": 10})
        assert too_small.status_code == 400


@pytest.mark.asyncio
async def test_mas_runner_forwards_the_context_summary_option(tmp_path, monkeypatch):
    from types import SimpleNamespace
    from raac import mas_cli

    captured = {}

    async def fake_run_local(workspace, requirement, **kwargs):
        captured.update(kwargs)
        return {"run_id": "chain-1", "status": "completed", "verdict": "PASS"}

    monkeypatch.setattr(mas_cli, "run_local", fake_run_local)
    job = SimpleNamespace(meta={}, log=lambda *_a, **_k: None, on_trace=lambda *_a, **_k: None, approve=None)
    option = {"enabled": True, "trigger_tokens": 200000}
    await WebState(tmp_path)._mas_runner(job, "all", context_summary=option)(tmp_path, "Build it")
    assert captured["context_summary"] == option



def test_model_defaults_show_role_named_profiles(tmp_path):
    from raac.webui.server import _read_model_defaults

    (tmp_path / "configs").mkdir()
    (tmp_path / "configs/llm.yaml").write_text(
        'model: "shared"\nprofiles:\n  coder:\n    model: "coder-model"\n', encoding="utf-8")
    defaults, _, _ = _read_model_defaults(tmp_path)
    assert defaults["coder"] == "coder-model" and defaults["tester"] == ""
