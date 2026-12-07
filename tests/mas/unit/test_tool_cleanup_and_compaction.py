"""Tests for tool cleanup, compaction-gated update_memory, list_files glob pattern, and run_tests compaction."""

import json
from pathlib import Path
from types import SimpleNamespace

import httpx
import pytest

from raac.harness.layer1_lifecycle import AgentRunner
from raac.harness.layer2_core.command_output import compact_test_observation, strip_spring_boot_noise
from raac.harness.layer2_core.context_manager import RoleContextPolicy, compact_test_messages, prepare_messages
from raac.harness.layer3_execution.tool_orchestrator import DESCRIPTIONS, SCHEMAS, ToolOrchestrator
from raac.harness.layer3_execution.tools.workspace import WorkspaceTools
from raac.llm.client import LLMClient
from raac.llm.config import LLMConfig
from raac.orchestration.context import machine_environment_section
from raac.registry.loader import load_registry

ROOT = Path(__file__).resolve().parents[3]


def _make_workspace(tmp_path: Path, executor=None) -> WorkspaceTools:
    project = tmp_path / "project"
    (project / "repo" / "backend" / "src" / "main" / "java" / "vn" / "clinic" / "service").mkdir(parents=True)
    (project / "repo" / "backend" / "src" / "main" / "java" / "vn" / "clinic" / "model").mkdir(parents=True)
    (project / "repo" / "backend" / "src" / "test" / "java" / "vn" / "clinic").mkdir(parents=True)
    (project / "repo" / "frontend" / "src" / "customer").mkdir(parents=True)
    (project / "requirement").mkdir(parents=True)
    (project / "requirement" / "user_chat.txt").write_text("Test project", encoding="utf-8")
    (project / "repo" / "README.md").write_text("# Demo\n", encoding="utf-8")
    (project / "repo" / "backend" / "pom.xml").write_text("<project/>\n", encoding="utf-8")
    (project / "repo" / "backend" / "src" / "main" / "java" / "vn" / "clinic" / "service" / "BookingService.java").write_text(
        "class BookingService {}\n", encoding="utf-8"
    )
    (project / "repo" / "backend" / "src" / "main" / "java" / "vn" / "clinic" / "service" / "ClinicService.java").write_text(
        "class ClinicService {}\n", encoding="utf-8"
    )
    (project / "repo" / "backend" / "src" / "main" / "java" / "vn" / "clinic" / "model" / "Slot.java").write_text(
        "class Slot {}\n", encoding="utf-8"
    )
    (project / "repo" / "backend" / "src" / "test" / "java" / "vn" / "clinic" / "BookingServiceTest.java").write_text(
        "class BookingServiceTest {}\n", encoding="utf-8"
    )
    (project / "repo" / "frontend" / "src" / "App.jsx").write_text("export default function App() {}\n", encoding="utf-8")
    (project / "repo" / "frontend" / "src" / "customer" / "Cart.jsx").write_text("export function Cart() {}\n", encoding="utf-8")
    (project / "repo" / "frontend" / "src" / "customer" / "cart.js").write_text("export const x = 1;\n", encoding="utf-8")
    return WorkspaceTools(project, executor or SimpleNamespace())


@pytest.mark.asyncio
async def test_removed_tools_and_coder_run_tests_are_absent_and_blocked(tmp_path: Path):
    registry = load_registry(ROOT / "registry")
    workspace = _make_workspace(tmp_path)
    tools = ToolOrchestrator(workspace)

    # 1) apply_patch, configure_environment, provision_environment bị gỡ hoàn toàn khỏi registry và ToolOrchestrator.
    for removed in ("apply_patch", "configure_environment", "provision_environment"):
        assert removed not in registry.tools
        assert removed not in SCHEMAS
        assert removed not in DESCRIPTIONS
        for role in registry.roles.values():
            assert removed not in role.tools

    # 2) Coder và Tester đều giữ run_tests trong registry 0.27.2; environment bị gỡ hoàn toàn.
    coder = registry.get("Coder")
    tester = registry.get("Tester")
    assert "environment" not in registry.roles
    assert "run_tests" in coder.spec.tools
    assert "run_tests" in tester.spec.tools
    assert "run_tests" in [d["function"]["name"] for d in tools.declarations(coder)]
    assert "run_tests" in [d["function"]["name"] for d in tools.declarations(tester)]

    # 3) Gọi các tool đã gỡ đều bị từ chối với ToolNotAllowed.
    for role, tool_name, args in (
        (coder, "apply_patch", {"patch": "--- a/x\n+++ b/x\n@@ -1 +1 @@\n-a\n+b\n"}),
        (coder, "configure_environment", {"python_executable": "python", "test_command": ["pytest"], "check_command": ["python", "-V"]}),
        (coder, "provision_environment", {"apply": False}),
    ):
        res = await tools.execute(role, tool_name, args)
        assert res["ok"] is False and res["error_kind"] == "ToolNotAllowed", (role.spec.id, tool_name)

    # 4) machine_environment_section không còn nhắc gọi configure_environment.
    section = "\n".join(machine_environment_section({
        "selected": {"java": {"version": "21", "required": "21", "matches": True, "home": "C:/jdk"}},
        "env": {"JAVA_HOME": "C:/jdk"},
        "path_prepend": ["C:/jdk/bin"],
        "commands": {"test_command": "mvn test"},
    }))
    assert "configure_environment" not in section


@pytest.mark.asyncio
async def test_update_memory_is_only_exposed_when_compaction_is_enabled(tmp_path: Path):
    registry = load_registry(ROOT / "registry")
    notes = {
        "conclusions": [{"statement": "README exists", "evidence": ["README.md:1"]}],
        "ruled_out": [],
        "next_steps": ["Done"],
    }

    async def run_with_compaction(enabled: bool):
        sub = tmp_path / f"compaction-{enabled}"
        workspace = _make_workspace(sub)
        tools = ToolOrchestrator(workspace)
        seen_tool_names: list[list[str]] = []
        seen_tool_results: list[dict] = []
        responses = [
            {
                "role": "assistant",
                "content": None,
                "tool_calls": [{
                    "id": "call-mem",
                    "type": "function",
                    "function": {"name": "update_memory", "arguments": json.dumps(notes)},
                }],
            },
            {"role": "assistant", "content": json.dumps({"summary": "checked", "blockers": []})},
        ]

        def handler(request: httpx.Request) -> httpx.Response:
            body = json.loads(request.content)
            seen_tool_names.append([t["function"]["name"] for t in body.get("tools", [])])
            for msg in body.get("messages", []):
                if msg.get("role") == "tool" and msg.get("tool_call_id") == "call-mem":
                    seen_tool_results.append(json.loads(msg["content"]))
            msg = responses.pop(0)
            return httpx.Response(200, json={
                "model": "mock",
                "choices": [{"finish_reason": "tool_calls" if msg.get("tool_calls") else "stop", "message": msg}],
                "usage": {"prompt_tokens": 10, "completion_tokens": 5},
            })

        client = LLMClient(
            LLMConfig(model="mock", profiles={key: {"model": "mock"} for key in registry.roles}),
            log_path=sub / "llm.jsonl",
            transport=httpx.MockTransport(handler),
            trace_content=True,
        )
        req = {
            "run_id": f"run-{enabled}", "task_id": "t1", "work_id": "t1", "scope": "task",
            "round": 1, "baseline_ref": workspace.baseline_ref, "output_schema": {},
        }
        try:
            runner = AgentRunner(
                registry, client, tools, provenance={},
                context_policy=RoleContextPolicy(enabled=enabled),
            )
            await runner("Coder", req)
        finally:
            await client.aclose()
        return seen_tool_names[0], seen_tool_results

    tools_off, results_off = await run_with_compaction(False)
    assert "update_memory" not in tools_off
    assert results_off and results_off[0]["ok"] is False and results_off[0]["error_kind"] == "ToolNotAllowed"

    tools_on, results_on = await run_with_compaction(True)
    assert "update_memory" not in tools_on
    assert results_on and results_on[0]["ok"] is False and results_on[0]["error_kind"] == "ToolNotAllowed"


@pytest.mark.asyncio
async def test_list_files_glob_pattern_filtering(tmp_path: Path):
    workspace = _make_workspace(tmp_path)
    tools = ToolOrchestrator(workspace)
    registry = load_registry(ROOT / "registry")
    analyst = registry.get("Analyst")

    # Không truyền pattern: giữ nguyên behavior cũ (không có key 'pattern').
    all_files = workspace.list_files()
    assert "pattern" not in all_files and all_files["total"] == 9

    # Basename glob không có '/': khớp đệ quy mọi file đuôi .java.
    java_only = workspace.list_files(pattern="*.java")
    assert java_only["pattern"] == "*.java"
    assert sorted(item["path"] for item in java_only["files"]) == [
        "backend/src/main/java/vn/clinic/model/Slot.java",
        "backend/src/main/java/vn/clinic/service/BookingService.java",
        "backend/src/main/java/vn/clinic/service/ClinicService.java",
        "backend/src/test/java/vn/clinic/BookingServiceTest.java",
    ]

    # Path glob với **: chỉ khớp service/*.java.
    svc_java = workspace.list_files(pattern="backend/**/service/*.java")
    assert sorted(item["path"] for item in svc_java["files"]) == [
        "backend/src/main/java/vn/clinic/service/BookingService.java",
        "backend/src/main/java/vn/clinic/service/ClinicService.java",
    ]

    # Single * không vượt dấu '/': chỉ lấy App.jsx ngay trong frontend/src, không lấy customer/Cart.jsx.
    top_jsx = workspace.list_files(path="frontend", pattern="src/*.jsx")
    assert [item["path"] for item in top_jsx["files"]] == ["frontend/src/App.jsx"]

    # **/*.jsx khớp cả tầng gốc lẫn thư mục con.
    all_jsx = workspace.list_files(path="frontend", pattern="**/*.jsx")
    assert sorted(item["path"] for item in all_jsx["files"]) == [
        "frontend/src/App.jsx",
        "frontend/src/customer/Cart.jsx",
    ]

    # Hỗ trợ cả pattern mang sẵn prefix thư mục `path`.
    prefixed = workspace.list_files(path="backend", pattern="backend/**/service/[BC]*.java")
    assert len(prefixed["files"]) == 2

    # Qua ToolOrchestrator (schema mới có `pattern`) và chặn pattern nguy hiểm.
    via_orch = await tools.execute(analyst, "list_files", {"path": "backend", "pattern": "*Test.java"})
    assert via_orch["ok"] is True
    assert [item["path"] for item in via_orch["result"]["files"]] == [
        "backend/src/test/java/vn/clinic/BookingServiceTest.java"
    ]
    bad = await tools.execute(analyst, "list_files", {"pattern": "../outside/*.py"})
    assert bad["ok"] is False


@pytest.mark.asyncio
async def test_run_tests_compaction_keeps_all_failures_strips_spring_noise_and_preserves_full_observation_ref(tmp_path: Path):
    spring_log = (
        "[INFO] Scanning for projects...\n"
        "[INFO] --- surefire:3.5.4:test ---\n"
        "  .   ____          _            __ _ _\n"
        " /\\\\ / ___'_ __ _ _(_)_ __  __ _ \\ \\ \\ \\\n"
        "( ( )\\___ | '_ | '_| | '_ \\/ _` | \\ \\ \\ \\\n"
        " \\\\/  ___)| |_)| | | | | || (_| |  ) ) ) )\n"
        "  '  |____| .__|_| |_|_| |_\\__, | / / / /\n"
        " =========|_|==============|___/=/_/_/_/\n"
        " :: Spring Boot ::                (v3.5.8)\n"
        + (
            "2026-12-03T17:56:18.521Z  INFO 27656 --- [           main] com.zaxxer.hikari.HikariDataSource       : HikariPool-2 - Starting...\n"
            "2026-12-03T17:56:18.724Z  INFO 27656 --- [           main] org.hibernate.orm.connections.pooling    : HHH10001005: Database info:\n"
            "\tDatabase JDBC URL [Connecting through datasource 'HikariPool-2']\n"
            "\tDatabase version: 17.12\n"
        ) * 80
        + "2026-12-03T17:56:19.000Z ERROR 27656 --- [           main] vn.clinic.BookingTest : AssertionError expected 400 got 201\n"
        + "[INFO] Tests run: 40, Failures: 5, Errors: 1, Skipped: 0\n"
        + "[INFO] BUILD FAILURE\n"
    )
    cleaned_log, filtered = strip_spring_boot_noise(spring_log)
    assert filtered is True
    assert "HikariPool-2 - Starting" not in cleaned_log
    assert "Database JDBC URL" not in cleaned_log
    assert ":: Spring Boot ::" not in cleaned_log
    assert "AssertionError expected 400 got 201" in cleaned_log
    assert "Tests run: 40, Failures: 5, Errors: 1, Skipped: 0" in cleaned_log
    assert "BUILD FAILURE" in cleaned_log

    # Tạo report thật với 40 ca: 5 failed + 1 error + 34 passed, kèm execution.stdout trùng lặp 25KB & Mockito warning.
    all_results = []
    for i in range(40):
        if i < 5:
            all_results.append({"test": f"vn.clinic.TestClass.failCase{i}", "status": "failed",
                                "details": f"AssertionError: mismatch #{i}\n" + "at vn.clinic.Svc.call(Svc.java:42)\n" * 40})
        elif i == 5:
            all_results.append({"test": "vn.clinic.TestClass.errorCase", "status": "error",
                                "details": "NullPointerException: repo was null"})
        else:
            all_results.append({"test": f"vn.clinic.TestClass.passCase{i}", "status": "passed", "details": ""})

    full_report = {
        "status": "failed",
        "tests_run": 40,
        "failed": 6,
        "skipped": 0,
        "expected_failures": 0,
        "exit_code": 1,
        "test_cases": [item["test"] for item in all_results],
        "results": all_results,
        "summary": spring_log,
        "execution": {
            "command": ["mvn", "-f", "backend/pom.xml", "test"],
            "exit_code": 1,
            "stdout": "RAAC_TEST_REPORT=" + ("Z" * 25000),
            "stderr": (
                "Mockito is currently self-attaching to enable the inline-mock-maker.\n"
                "WARNING: A Java agent has been loaded dynamically (byte-buddy.jar)\n"
                "WARNING: Dynamic loading of agents will be disallowed by default in a future release\n"
            ),
        },
    }

    class FakeExecutor:
        async def run_tests(self, root, **kwargs):
            return full_report

    workspace = _make_workspace(tmp_path, executor=FakeExecutor())
    tools = ToolOrchestrator(workspace)
    registry = load_registry(ROOT / "registry")
    tester = registry.get("Tester")

    raw_obs = await tools.execute(
        tester, "run_tests", {"command": ["mvn", "-f", "backend/pom.xml", "test"], "cwd": "."},
        context={"run_id": "run-spring"},
    )
    assert raw_obs["ok"] is True
    obs_ref = raw_obs["result"]["observation_ref"]
    assert obs_ref

    messages = [
        {"role": "system", "content": "sys"},
        {"role": "user", "content": "{}"},
        {"role": "assistant", "content": None, "tool_calls": [
            {"id": "t1", "type": "function", "function": {"name": "run_tests", "arguments": "{}"}}
        ]},
        {"role": "tool", "tool_call_id": "t1", "content": json.dumps(raw_obs)},
    ]

    # Kiểm tra cả hai chế độ compaction OFF và ON đều nén tốt và giữ đủ mọi ca failed/error.
    for enabled in (False, True):
        prepared, _ = prepare_messages(messages, RoleContextPolicy(enabled=enabled, max_tool_output_chars=8000))
        tool_msg = next(m for m in prepared if m.get("role") == "tool")
        compacted_obs = json.loads(tool_msg["content"])
        assert len(tool_msg["content"]) < 8000
        res = compacted_obs["result"]
        assert res["tests_run"] == 40 and res["failed"] == 6 and res["skipped"] == 0
        assert res["observation_ref"] == obs_ref
        assert "stdout" not in res["execution"]
        assert "Mockito is currently self-attaching" not in res["execution"]["stderr"]
        assert "HikariPool-2 - Starting" not in res["summary"]
        assert "BUILD FAILURE" in res["summary"]
        # Mọi ca failed/error (cả 6 ca) đều phải được giữ nguyên vẹn không sót ca nào!
        kept_bad = [item for item in res["results"] if item["status"] in {"failed", "error"}]
        assert {item["test"] for item in kept_bad} == {
            *(f"vn.clinic.TestClass.failCase{i}" for i in range(5)),
            "vn.clinic.TestClass.errorCase",
        }
        # Danh sách ca passed đã được rút gọn và ghi rõ số lượng bị lược.
        assert res["report_context"]["passed_cases_omitted"] > 0
        assert res["report_context"]["result_status_counts"] == {"failed": 5, "error": 1, "passed": 34}
        assert res["report_context"]["spring_boot_logs_filtered"] is True

    # Kiểm tra bản đầy đủ lưu trong observation_ref vẫn còn nguyên vẹn cả 40 kết quả & full summary qua read_tool_result!
    from raac.registry.loader import LoadedRole
    tester_with_read = LoadedRole(
        spec=tester.spec.model_copy(update={"tools": [*tester.spec.tools, "read_tool_result"]}),
        system_prompt=tester.system_prompt,
        prompt_hash=tester.prompt_hash,
    )
    stored_results = await tools.execute(
        tester_with_read, "read_tool_result",
        {"observation_ref": obs_ref, "path": ["results"], "offset": 35, "limit": 10},
        context={"run_id": "run-spring"},
    )
    assert stored_results["ok"] is True
    assert stored_results["result"]["total"] == 40
    assert len(stored_results["result"]["value"]) == 5
    stored_summary = await tools.execute(
        tester_with_read, "read_tool_result",
        {"observation_ref": obs_ref, "path": ["summary"], "offset": 0, "limit": 500},
        context={"run_id": "run-spring"},
    )
    assert stored_summary["ok"] is True
    assert ":: Spring Boot ::" in stored_summary["result"]["value"]
