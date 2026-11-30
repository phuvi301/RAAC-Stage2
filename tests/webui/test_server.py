"""raac.webui: API cục bộ (Host, chỉ nhận JSON), chạy flow/MAS nền với runtime và MAS giả, duyệt lệnh qua web."""

import asyncio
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
    assert detail["requirement"].startswith("# Task T2:") and not detail["requirement_sent"] and "context_slice" not in detail["task"]
    assert client.get("/api/task", params={"id": "T9"}).status_code == 404
    assert "Level phải là" in client.post("/api/micro/run", json={"task": "T1", "level": "L9"}).json()["error"]

    client.post("/api/micro/run", json={"task": "T1", "level": "L2", "gate": False})
    job = wait_job(client)
    assert job["status"] == "done" and mas.calls == ["L2"] and any("PASSED" in line for line in job["lines"])
    rows = {t["id"]: t for t in client.get("/api/tasks").json()["tasks"]}
    assert rows["T1"]["micro"]["status"] == "passed" and rows["T1"]["micro"]["level"] == "L2"
    assert client.get("/api/task", params={"id": "T1"}).json()["requirement_sent"]
    assert client.get("/api/overview").json()["micro_usage"]["prompt_tokens"] == 50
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


def test_manual_l3_uses_the_chosen_topology_not_the_config_default(server, tmp_path):
    seen = []

    class TopologyMas(FakeMas):
        async def __call__(self, ws, requirement, topology="chain", approval_handler=None, *, level="L3", **kwargs):
            seen.append((level, topology, kwargs.get("hub")))
            return await super().__call__(ws, requirement, topology, approval_handler, level=level, **kwargs)
    client = server(WebState(plan_workspace(tmp_path), mas=TopologyMas(), run_ra=fake_ra))
    assert "Topology phải là" in client.post("/api/micro/run", json={"task": "T1", "level": "L3",
                                                                     "topology": "ring"}).json()["error"]
    client.post("/api/micro/run", json={"task": "T1", "level": "L3", "topology": "chain", "gate": False})
    assert wait_job(client)["status"] == "done"
    client.post("/api/micro/run", json={"task": "T2", "level": "L3", "topology": "star", "gate": False})
    assert wait_job(client)["status"] == "done"
    assert seen == [("L3", "chain", None), ("L3", "star", "llm")]  # chain không kèm hub; star dùng hub của cấu hình
