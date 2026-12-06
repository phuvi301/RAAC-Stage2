"""Environment artifacts must not enter source snapshots or hide source errors."""

import asyncio
import json
import sys
from pathlib import Path

import httpx
import pytest

from raac.collaboration.levels.l3_collaboration import ChainLimits, ChainNodes, WorkItem, initial_chain_state
from raac.common.errors import WorkspaceSnapshotError
from raac.harness.layer1_lifecycle import AgentRunner
from raac.harness.layer2_core.context_manager import RoleContextPolicy
from raac.harness.layer3_execution.local_executor import LocalExecutionPolicy, LocalExecutor
from raac.harness.layer3_execution.tool_orchestrator import ToolOrchestrator
from raac.harness.layer3_execution.tools.paths import repo_path, test_path as is_test_path
from raac.harness.layer3_execution.tools.workspace import WorkspaceTools
from raac.llm.client import LLMClient
from raac.llm.config import LLMConfig
from raac.registry.loader import load_registry


ROOT = Path(__file__).resolve().parents[3]
RUNTIME_FILES = (
    "xarray/.venv38/Lib/site-packages/numpy/core.pyd",
    "xarray/.venv39/Lib/site-packages/numpy/core.pyd",
    "xarray/.venv-3.12/Lib/site-packages/numpy/core.pyd",
    "xarray/.python38/python38.dll",
    "xarray/.python39/python39.dll",
    "xarray/.python-3.9.13/python.exe",
    "xarray/.python-3.8.10-installer.exe",
    "xarray/.python-3.9.13-installer.exe",
    "xarray/node_modules.pre-t2/@esbuild/esbuild.exe",
    "xarray/node_modules.backup/pkg/index.js",
)


@pytest.fixture
def project(tmp_path):
    (tmp_path / "repo/xarray").mkdir(parents=True)
    (tmp_path / "requirement").mkdir()
    (tmp_path / "requirement/user_chat.txt").write_text("Fix the weighted mean", encoding="utf-8")
    (tmp_path / "repo/xarray/app.py").write_text("value = 1\n", encoding="utf-8")
    return tmp_path


def large_file(path):
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("wb") as stream:
        stream.seek(WorkspaceTools.max_file_bytes)
        stream.write(b"x")


@pytest.mark.parametrize("relative", RUNTIME_FILES)
def test_runtime_excluded_before_and_after_environment_setup(project, relative):
    workspace = WorkspaceTools(project, None)
    baseline_ref = workspace.baseline_ref
    artifact = workspace.root / relative
    large_file(artifact)
    # The Environment creates these after the baseline, before Coder lists files.
    assert list(workspace._snapshot()) == ["xarray/app.py"]
    assert workspace.list_files()["files"] == [
        {"path": "xarray/app.py", "bytes": len(workspace.baseline_files["xarray/app.py"])}]
    assert workspace.search_repo("value")["matches"][0]["path"] == "xarray/app.py"
    # A later run must also work with the installed runtimes still present.
    assert WorkspaceTools(project, None).baseline_ref == baseline_ref
    assert artifact.exists()  # Exclusion never removes an installed environment.
    with pytest.raises(ValueError, match="excluded path"):
        repo_path(relative)
    with pytest.raises(ValueError, match="excluded path"):
        workspace.edit_file(role="Coder", path=relative, content="overwrite runtime")
    workspace.edit_file(role="Coder", path="xarray/app.py", content="value = 2\n")
    patch = workspace.current_patch()
    assert "+value = 2" in patch and relative not in patch


@pytest.mark.parametrize("relative", (
    "xarray/.python-tools/helper.py", "xarray/.venv_config/settings.py",
    "xarray/.venv39_notes.py", "xarray/python39/helper.py", "xarray/venv_helpers.py",
    "xarray/node_modules.helpers/source.js",
))
def test_similarly_named_source_is_preserved(project, relative):
    source = project / "repo" / relative
    source.parent.mkdir(parents=True, exist_ok=True)
    source.write_text("source_marker = True\n", encoding="utf-8")
    workspace = WorkspaceTools(project, None)
    assert relative in workspace.baseline_files
    assert workspace.read_file(relative)["content"] == "source_marker = True\n"


def test_real_large_source_still_fails_with_specific_code(project):
    large_file(project / "repo/xarray/large_source.dat")
    with pytest.raises(WorkspaceSnapshotError) as caught:
        WorkspaceTools(project, None)
    assert caught.value.code == "workspace_file_too_large"


def test_python_candidates_are_hints_and_do_not_scan_runtime_packages(project):
    workspace = WorkspaceTools(project, None)
    runtimes = ("xarray/.python38/python.exe", "xarray/.venv39/Scripts/python.exe")
    for relative in (*runtimes, ".git/cache/.venv/Scripts/python.exe", "xarray/python39/python.exe"):
        executable = workspace.root / relative
        executable.parent.mkdir(parents=True, exist_ok=True)
        executable.write_text("unverified executable fixture", encoding="utf-8")
    large_file(workspace.root / "xarray/.venv39/Lib/site-packages/large.dll")
    candidates = workspace.python_candidates()
    assert set(candidates) == {str((workspace.root / name).absolute()) for name in runtimes}
    assert len(workspace.python_candidates(limit=1)) == 1
    assert not workspace.environment.ready
    assert all(".venv39" not in name for name in workspace._snapshot())


def test_python_candidates_do_not_follow_runtime_symlinks(project, monkeypatch):
    workspace = WorkspaceTools(project, None)
    executable = workspace.root / "xarray/.venv39/Scripts/python.exe"
    executable.parent.mkdir(parents=True)
    executable.write_text("unverified executable fixture", encoding="utf-8")
    monkeypatch.setattr(Path, "is_symlink", lambda path: path.name == ".venv39")
    assert workspace.python_candidates() == []


@pytest.mark.parametrize("limit", ("max_files", "max_repo_bytes"))
def test_aggregate_snapshot_limits_are_preserved(project, monkeypatch, limit):
    (project / "repo/xarray/second.py").write_text("second = True\n", encoding="utf-8")
    monkeypatch.setattr(WorkspaceTools, limit, 1)
    with pytest.raises(WorkspaceSnapshotError) as caught:
        WorkspaceTools(project, None)
    assert caught.value.code == "workspace_snapshot_limit"


def coder_state(workspace):
    return initial_chain_state(
        WorkItem(run_id="runtime-regression", task_id="task", work_id="task", scope="task",
                 requirement="Fix weighted mean", baseline_ref=workspace.baseline_ref),
        ChainLimits(max_rounds=1, hard_max_rounds=4, timeout_seconds=30.0, agent_timeout_seconds=10.0))


def runner_for(workspace, tmp_path, handler):
    registry = load_registry(ROOT / "registry")
    for key, spec in registry.roles.items():
        registry.roles[key] = spec.model_copy(update={"model": spec.model.model_copy(update={"ref": "default"})})
    client = LLMClient(LLMConfig(model="test-model"), log_path=tmp_path / "trace.jsonl",
                       trace_content=True, transport=httpx.MockTransport(handler))
    runner = AgentRunner(registry, client, ToolOrchestrator(workspace), provenance={},
                             context_policy=RoleContextPolicy(enabled=False))
    return runner, client


def test_coder_starts_after_environment_artifacts_with_full_context(project, tmp_path):
    workspace = WorkspaceTools(project, None)
    for relative in RUNTIME_FILES:
        large_file(workspace.root / relative)
    payloads = []

    def handler(request):
        payloads.append(json.loads(request.content))
        return httpx.Response(200, json={"choices": [{"message": {"role": "assistant",
                                                     "content": json.dumps({"summary": "No changes", "blockers": []})},
                                                     "finish_reason": "stop"}],
                                         "usage": {"prompt_tokens": 10, "completion_tokens": 1}})

    runner, client = runner_for(workspace, tmp_path, handler)

    async def run():
        try:
            return await ChainNodes(runner).coder(coder_state(workspace))
        finally:
            await client.aclose()

    result = asyncio.run(run())
    assert result["next_node"] == "tester"
    assert len(payloads) == 1
    request = json.loads(payloads[0]["messages"][1]["content"])
    assert request["repository_files"] == ["xarray/app.py"]
    assert client.usage.snapshot(run_id="runtime-regression")["calls"] == 1


@pytest.mark.parametrize("code", ("workspace_file_too_large", "workspace_snapshot_limit"))
def test_preflight_errors_are_logged_without_calling_model_or_claiming_invalid_output(
        project, tmp_path, monkeypatch, code):
    workspace = WorkspaceTools(project, None)
    if code == "workspace_file_too_large":
        large_file(workspace.root / "xarray/large_source.dat")
    else:
        monkeypatch.setattr(workspace, "max_repo_bytes", 1)

    def handler(request):
        pytest.fail("Model must not be called after a workspace preflight failure")

    runner, client = runner_for(workspace, tmp_path, handler)

    async def run():
        try:
            return await ChainNodes(runner).coder(coder_state(workspace))
        finally:
            await client.aclose()

    result = asyncio.run(run())
    assert result["stop_reason"] == code
    assert result["error"] == {"node": "coder", "kind": code}
    events = [json.loads(line) for line in client.log_path.read_text(encoding="utf-8").splitlines()]
    failure = next(event for event in events if event["event"] == "agent_failed")
    assert failure["code"] == code and failure["stage"] == "workspace_preflight"
    assert not any(event["event"] == "llm_request" for event in events)


def test_snapshot_skips_build_dirs_binary_artifacts_and_oversized_in_place_files(tmp_path):
    ws_dir = tmp_path / "app"
    ws_dir.mkdir()
    (ws_dir / "main.py").write_text("print('ok')\n", encoding="utf-8")
    (ws_dir / "backend/target").mkdir(parents=True)
    (ws_dir / "backend/target/app.jar").write_bytes(b"J" * (WorkspaceTools.max_file_bytes + 100))
    (ws_dir / "uploads").mkdir()
    (ws_dir / "uploads/demo.mp4").write_bytes(b"M" * (WorkspaceTools.max_file_bytes + 100))
    (ws_dir / "data.sqlite").write_bytes(b"S" * (WorkspaceTools.max_file_bytes + 100))
    # Even an oversized non-artifact text file in in_place mode is skipped safely instead of killing the run.
    (ws_dir / "huge_lock.json").write_bytes(b"x" * (WorkspaceTools.max_file_bytes + 100))

    ws = WorkspaceTools(ws_dir, None, requirement="Build demo app")
    snap = ws._snapshot()
    assert set(snap.keys()) == {"main.py"}
    assert "huge_lock.json" in ws._skipped_large_files
    assert "backend/target/app.jar" not in snap
    assert "uploads/demo.mp4" not in snap
    assert "data.sqlite" not in snap


@pytest.mark.asyncio
async def test_run_tests_allows_report_path_inside_excluded_target_dir(tmp_path):
    ws_dir = tmp_path / "maven_app"
    (ws_dir / "backend").mkdir(parents=True)
    (ws_dir / "backend/pom.xml").write_text("<project/>", encoding="utf-8")

    seen = []

    class FakeExecutor:
        async def run_tests(self, root, **spec):
            seen.append(spec)
            return {"status": "passed", "tests_run": 1, "failed": 0, "test_cases": ["ok"], "summary": "ok"}

    ws = WorkspaceTools(ws_dir, FakeExecutor(), requirement="Maven task")
    ws.contract_test_spec = {
        "command": ["mvn", "-f", "backend/pom.xml", "test"],
        "cwd": ".",
        "env": {},
        "report_path": "backend/target/surefire-reports",
    }
    res = await ws.run_tests()
    assert res["status"] == "passed"
    assert res["matches_contract"] is True
    assert seen and seen[0]["report_path"] == "backend/target/surefire-reports"

    # ToolOrchestrator schema validation also allows target/ report_path.
    tools = ToolOrchestrator(ws)
    tester = load_registry(ROOT / "registry").get("Tester")
    orch_res = await tools.execute(tester, "run_tests", {
        "command": ["mvn", "-f", "backend/pom.xml", "test"],
        "cwd": ".",
        "report_path": "backend/target/surefire-reports",
    })
    assert orch_res["ok"] is True and orch_res["result"]["status"] == "passed"


def test_contract_only_exit_code_fallback_preserves_strict_default(tmp_path):
    (tmp_path / "custom_ok.py").write_text("print('All checks green')\n", encoding="utf-8")
    (tmp_path / "custom_zero.py").write_text("print('Ran 0 tests')\n", encoding="utf-8")
    (tmp_path / "custom_fail.py").write_text("import sys; print('Assertion failed'); sys.exit(1)\n", encoding="utf-8")

    executor = LocalExecutor(LocalExecutionPolicy(timeout_seconds=30.0))
    ws = WorkspaceTools(tmp_path, executor, requirement="Test contract fallback")

    strict_res = asyncio.run(ws.run_tests(command=[sys.executable, "custom_ok.py"], cwd="."))
    assert strict_res["status"] == "error" and strict_res["tests_run"] == 0

    ws.contract_test_spec = {"command": [sys.executable, "custom_ok.py"], "cwd": ".", "env": {}, "report_path": None}
    ws.test_spec = dict(ws.contract_test_spec)
    ok_res = asyncio.run(ws.run_tests())
    assert ok_res["status"] == "passed" and ok_res["report_mode"] == "exit_code_fallback"
    assert ok_res["matches_contract"] is True

    trial = asyncio.run(ws.run_tests(command=[sys.executable, "custom_ok.py"], cwd=".",
                                     env={"JAVA_TOOL_OPTIONS": "-Duser.timezone=UTC"}))
    assert trial["matches_contract"] is False and trial["status"] == "error"
    verified = asyncio.run(ws.run_tests())
    assert verified["matches_contract"] is True and verified["status"] == "passed"

    ws.contract_test_spec = {"command": [sys.executable, "custom_zero.py"], "cwd": ".", "env": {}, "report_path": None}
    ws.test_spec = dict(ws.contract_test_spec)
    zero_res = asyncio.run(ws.run_tests())
    assert zero_res["status"] == "error" and zero_res["tests_run"] == 0

    ws.contract_test_spec = {"command": [sys.executable, "custom_fail.py"], "cwd": ".", "env": {}, "report_path": None}
    ws.test_spec = dict(ws.contract_test_spec)
    fail_res = asyncio.run(ws.run_tests())
    assert fail_res["status"] == "failed" and fail_res["failed"] == 1
    assert fail_res["report_mode"] == "exit_code_fallback"


@pytest.mark.asyncio
async def test_list_files_glob_pattern_and_replace_text_atomic_edits(tmp_path):
    (tmp_path / "backend/service").mkdir(parents=True)
    (tmp_path / "frontend/src").mkdir(parents=True)
    (tmp_path / "backend/service/AuthService.java").write_text("class Auth {}\n", encoding="utf-8")
    (tmp_path / "backend/App.java").write_text("a = 1\nb = 2\nc = 3\n", encoding="utf-8")
    (tmp_path / "frontend/src/App.jsx").write_text("export default function App() {}\n", encoding="utf-8")

    ws = WorkspaceTools(tmp_path, None, requirement="Test glob and multi-edit")
    tools = ToolOrchestrator(ws)
    coder = load_registry(ROOT / "registry").get("Coder")

    java_files = await tools.execute(coder, "list_files", {"pattern": "*.java"})
    assert java_files["ok"] is True
    assert {f["path"] for f in java_files["result"]["files"]} == {
        "backend/App.java", "backend/service/AuthService.java"
    }
    assert java_files["result"]["pattern"] == "*.java"

    svc_files = await tools.execute(coder, "list_files", {"pattern": "backend/**/service/*.java"})
    assert svc_files["ok"] is True
    assert [f["path"] for f in svc_files["result"]["files"]] == ["backend/service/AuthService.java"]

    bad_glob = await tools.execute(coder, "list_files", {"pattern": "../secret/*"})
    assert bad_glob["ok"] is False

    conflict = await tools.execute(coder, "replace_text", {
        "path": "backend/App.java",
        "edits": [
            {"old_text": "a = 1", "new_text": "a = 10"},
            {"old_text": "missing_line", "new_text": "nope"},
        ],
    })
    assert conflict["ok"] is False and conflict["error_kind"] == "EditConflict" and conflict["edit_index"] == 1
    assert (ws.root / "backend/App.java").read_text(encoding="utf-8") == "a = 1\nb = 2\nc = 3\n"

    multi_ok = await tools.execute(coder, "replace_text", {
        "path": "backend/App.java",
        "edits": [
            {"old_text": "a = 1", "new_text": "a = 10"},
            {"old_text": "c = 3", "new_text": "c = 30"},
        ],
    })
    assert multi_ok["ok"] is True
    assert multi_ok["result"]["edits_applied"] == 2 and multi_ok["result"]["replacements"] == 2
    assert (ws.root / "backend/App.java").read_text(encoding="utf-8") == "a = 10\nb = 2\nc = 30\n"


@pytest.mark.parametrize(
    "path,expected",
    [
        ("OrderService.Tests/CreateOrder.cs", True),
        ("backend/src/OrderTests.cs", True),
        ("backend/src/UserTest.java", True),
        ("backend/spec/cart_spec.ts", True),
        ("backend/auth/cart_spec.js", True),
        ("frontend/src/Button.test.tsx", True),
        ("backend/src/Contest.java", False),
        ("backend/src/Inspect.py", False),
        ("backend/src/OrderService.java", False),
        ("backend/src/Test.java", False),
    ],
)
def test_extended_test_path_conventions(path, expected):
    assert is_test_path(path) is expected


def test_windows_java_defaults_applied_for_maven_and_cmd(monkeypatch):
    monkeypatch.setattr("raac.harness.layer3_execution.local_executor.sys.platform", "win32")
    env = {}
    LocalExecutor._apply_windows_java_defaults(env, ["cmd", "/c", "mvnw.cmd", "test"])
    assert "-Duser.timezone=UTC" in env["JAVA_TOOL_OPTIONS"]
    assert "-Dapi.version=1.44" in env["JAVA_TOOL_OPTIONS"]
    assert env["DOCKER_API_VERSION"] == "1.44"

    py_env = {}
    LocalExecutor._apply_windows_java_defaults(py_env, ["python", "-m", "pytest"])
    assert "JAVA_TOOL_OPTIONS" not in py_env
