"""Kiểm thử hỗ trợ đa ngôn ngữ & đa framework: test parsers, exit-code fallback an toàn,
test_path mở rộng, toolchains data-driven và Cargo manifest subdir trong Task Gate."""

import asyncio
import sys
from pathlib import Path

import pytest

from raac import toolchains as tc
from raac.harness.layer3_execution import local_test_runner as ltr
from raac.harness.layer3_execution.local_executor import LocalExecutionPolicy, LocalExecutor
from raac.harness.layer3_execution.tools.paths import test_path as is_test_path
from raac.harness.layer3_execution.tools.workspace import WorkspaceTools
from raac.orchestration import gate as gate_mod


def test_go_test_report_parsers():
    verbose_ok = (
        "=== RUN   TestAdd\n"
        "--- PASS: TestAdd (0.00s)\n"
        "=== RUN   TestSkip\n"
        "--- SKIP: TestSkip (0.00s)\n"
        "PASS\n"
        "ok  \texample.com/app/math\t0.012s\n"
    )
    assert ltr.go_test_report(verbose_ok) == {
        "tests_run": 2,
        "failed": 0,
        "skipped": 1,
        "expected_failures": 0,
        "test_cases": ["TestAdd", "TestSkip"],
    }

    verbose_fail = (
        "=== RUN   TestAuth\n"
        "--- FAIL: TestAuth (0.01s)\n"
        "FAIL\texample.com/app/auth\t0.020s\n"
    )
    rep = ltr.go_test_report(verbose_fail)
    assert rep["tests_run"] == 1 and rep["failed"] == 1 and rep["test_cases"] == ["TestAuth"]

    pkg_summary = (
        "?   \texample.com/app/cmd\t[no test files]\n"
        "ok  \texample.com/app/pkg/a\t0.010s\n"
        "FAIL\texample.com/app/pkg/b\t0.015s\n"
    )
    rep_pkg = ltr.go_test_report(pkg_summary)
    assert rep_pkg["tests_run"] == 2 and rep_pkg["failed"] == 1
    assert rep_pkg["test_cases"] == ["example.com/app/pkg/a", "example.com/app/pkg/b"]

    assert ltr.go_test_report("?   \texample.com/app/cmd\t[no test files]\n") is None
    assert ltr.go_test_report("ok  \texample.com/app/cmd\t0.001s [no tests to run]\n") is None


def test_cargo_test_report_sums_multiple_targets():
    out = (
        "running 2 tests\n"
        "test math::add_ok ... ok\n"
        "test math::ignored_case ... ignored\n"
        "test result: ok. 1 passed; 0 failed; 1 ignored; 0 measured; 0 filtered out; finished in 0.00s\n\n"
        "running 1 test\n"
        "test integration::flow_fail ... FAILED\n"
        "test result: FAILED. 0 passed; 1 failed; 0 ignored; 0 measured; 0 filtered out; finished in 0.02s\n"
    )
    rep = ltr.cargo_test_report(out)
    assert rep == {
        "tests_run": 3,
        "failed": 1,
        "skipped": 1,
        "expected_failures": 0,
        "test_cases": ["math::add_ok", "math::ignored_case", "integration::flow_fail"],
    }
    zero = "test result: ok. 0 passed; 0 failed; 0 ignored; 0 measured; 0 filtered out\n"
    assert ltr.cargo_test_report(zero) is None


def test_dotnet_test_report_modern_and_legacy():
    modern = (
        "Passed!  - Failed:     0, Passed:    12, Skipped:     1, Total:    13, Duration: 85 ms\n"
        "Failed!  - Failed:     2, Passed:     3, Skipped:     0, Total:     5, Duration: 40 ms\n"
    )
    assert ltr.dotnet_test_report(modern) == {
        "tests_run": 18,
        "failed": 2,
        "skipped": 1,
        "expected_failures": 0,
        "test_cases": ["<dotnet test suite>"],
    }
    legacy = "Total tests: 7\n     Passed: 6\n     Failed: 1\n    Skipped: 0\n"
    assert ltr.dotnet_test_report(legacy)["tests_run"] == 7
    assert ltr.dotnet_test_report(legacy)["failed"] == 1
    assert ltr.dotnet_test_report("Passed! - Failed: 0, Passed: 0, Skipped: 0, Total: 0\n") is None


def test_phpunit_and_rspec_reports():
    assert ltr.phpunit_text_report("PHPUnit 11.1\n\nOK (14 tests, 29 assertions)\n") == {
        "tests_run": 14,
        "failed": 0,
        "skipped": 0,
        "expected_failures": 0,
        "test_cases": ["<phpunit suite>"],
    }
    php_fail = "FAILURES!\nTests: 10, Assertions: 18, Errors: 1, Failures: 2, Skipped: 1.\n"
    assert ltr.phpunit_text_report(php_fail) == {
        "tests_run": 10,
        "failed": 3,
        "skipped": 1,
        "expected_failures": 0,
        "test_cases": ["<phpunit suite>"],
    }
    assert ltr.rspec_text_report(".....F*\n\n7 examples, 1 failure, 1 pending\n") == {
        "tests_run": 7,
        "failed": 1,
        "skipped": 1,
        "expected_failures": 0,
        "test_cases": ["<rspec suite>"],
    }
    assert ltr.rspec_text_report("0 examples, 0 failures\n") is None


def test_parse_text_report_dispatches_all_registered_runners():
    assert ltr.parse_text_report("ok  \texample.com/pkg\t0.01s\n")["tests_run"] == 1
    assert ltr.parse_text_report("OK (3 tests, 5 assertions)\n")["tests_run"] == 3
    assert ltr.parse_text_report("4 examples, 0 failures\n")["tests_run"] == 4
    assert ltr.parse_text_report("just some random log line\n") is None


def test_unparsed_runner_output_reports_exit_code_and_leaves_counting_to_the_tester(tmp_path: Path):
    """Runner lạ (không có báo cáo): harness chỉ báo exit code ở chế độ raw_stdout, không đoán số test từ văn bản.

    Số test do Tester đọc từ stdout (stdout_counts, xem test_role_verdicts); harness chỉ báo lỗi khi có bằng
    chứng rõ ràng như exit 0 mà không in gì.
    """
    (tmp_path / "custom_ok.py").write_text("print('All checks green')\n", encoding="utf-8")
    (tmp_path / "custom_version.py").write_text("print('npm notice run app@1.0.0 test')\n", encoding="utf-8")
    (tmp_path / "custom_silent.py").write_text("pass\n", encoding="utf-8")
    (tmp_path / "custom_fail.py").write_text("import sys; print('Assertion failed'); sys.exit(1)\n", encoding="utf-8")

    executor = LocalExecutor(LocalExecutionPolicy(timeout_seconds=30.0))
    ws = WorkspaceTools(tmp_path, executor, requirement="Test multi-language fallback")

    ok_res = asyncio.run(ws.run_tests(command=[sys.executable, "custom_ok.py"], cwd="."))
    assert ok_res["status"] == "passed" and ok_res["report_mode"] == "raw_stdout"

    # Không còn regex "0 test": chuỗi version "1.0.0 test" không bị hiểu là 0 test chạy.
    version_res = asyncio.run(ws.run_tests(command=[sys.executable, "custom_version.py"], cwd="."))
    assert version_res["status"] == "passed" and version_res["report_mode"] == "raw_stdout"

    silent_res = asyncio.run(ws.run_tests(command=[sys.executable, "custom_silent.py"], cwd="."))
    assert silent_res["status"] == "error" and silent_res["tests_run"] == 0

    fail_res = asyncio.run(ws.run_tests(command=[sys.executable, "custom_fail.py"], cwd="."))
    assert fail_res["status"] == "failed" and fail_res["failed"] == 1
    assert fail_res["report_mode"] == "raw_stdout"

    # run_tests({}) lặp lại lệnh hợp đồng kèm env Tester đã thêm, nhưng không thay bằng lệnh khác.
    ws.contract_test_spec = {"command": [sys.executable, "custom_ok.py"], "cwd": ".", "env": {}, "report_path": None}
    ws.test_spec = dict(ws.contract_test_spec)
    asyncio.run(ws.run_tests(command=[sys.executable, "custom_ok.py"], cwd=".",
                             env={"JAVA_TOOL_OPTIONS": "-Duser.timezone=UTC"}))
    replay = asyncio.run(ws.run_tests())
    assert replay["matches_contract"] is False and ws.test_spec["env"] == {"JAVA_TOOL_OPTIONS": "-Duser.timezone=UTC"}
    asyncio.run(ws.run_tests(command=[sys.executable, "custom_fail.py"], cwd="."))
    verified = asyncio.run(ws.run_tests())
    assert verified["matches_contract"] and verified["status"] == "passed"


@pytest.mark.parametrize(
    "path,expected",
    [
        ("OrderService.Tests/CreateOrder.cs", True),
        ("backend/src/OrderTests.cs", True),
        ("backend/src/UserTest.php", True),
        ("backend/src/UserTest.java", True),
        ("backend/spec/cart_spec.rb", True),
        ("backend/auth/cart_spec.rb", True),
        ("backend/pkg/auth_test.go", True),
        ("frontend/src/Button.test.tsx", True),
        ("backend/src/Contest.java", False),
        ("backend/src/Inspect.py", False),
        ("backend/src/OrderService.cs", False),
        ("backend/src/Test.java", False),
    ],
)
def test_extended_test_path_conventions(path: str, expected: bool):
    assert is_test_path(path) is expected


def test_toolchains_data_driven_multi_language_aliases_and_companions():
    for expected_tool in ("go", "cargo", "rustc", "dotnet", "php", "composer", "ruby", "bundle", "pnpm", "yarn", "bun", "uv"):
        assert expected_tool in tc.TOOLS
    assert tc._canonical("golang") == "go"
    assert tc._canonical("rust") == "rustc"
    assert tc._canonical("C#") == "dotnet"
    assert tc._canonical(".net") == "dotnet"

    detected = {
        "detected_at": "now",
        "platform": "test",
        "tools": {
            "go": [{"bin": "/go/bin", "version": "1.23.4", "source": "PATH"}],
            "cargo": [{"bin": "/cargo/bin", "version": "1.82.0", "source": "PATH"}],
            "rustc": [{"bin": "/cargo/bin", "version": "1.82.0", "source": "PATH"}],
            "dotnet": [],
        },
    }
    contract = {
        "runtime_versions": {"golang": ">=1.22", "dotnet": "8.x"},
        "package_manager": "cargo",
        "test_command": "cargo test",
    }
    resolved = tc.resolve(contract, detected)
    assert resolved["selected"]["go"]["matches"] is True
    assert resolved["selected"]["cargo"]["version"] == "1.82.0"
    assert resolved["selected"]["rustc"]["version"] == "1.82.0"
    assert resolved["missing"] == [{"tool": "dotnet", "required": "8.x"}]


def test_gate_recognizes_cargo_manifest_subdir():
    assert gate_mod._step_subdir(".", ["cargo", "test", "--manifest-path", "backend/Cargo.toml"]) == "backend"


def test_workspace_records_last_passed_test_and_matches_same_runner(tmp_path: Path):
    from raac.harness.layer3_execution.tools.paths import workspace_digest_hash, workspace_digests
    from raac.harness.layer3_execution.tools.workspace import same_test_runner

    (tmp_path / "run_one.py").write_text("print('scoped green')\n", encoding="utf-8")
    executor = LocalExecutor(LocalExecutionPolicy(timeout_seconds=30.0))
    ws = WorkspaceTools(tmp_path, executor, requirement="Scoped test tracking")
    ws.contract_test_spec = {"command": [sys.executable, "-m", "pytest"], "cwd": ".", "env": {}, "report_path": None}
    scoped_spec = {"command": [sys.executable, "run_one.py"], "cwd": ".", "env": {}, "report_path": None}
    assert same_test_runner(scoped_spec, ws.contract_test_spec) is True

    res = asyncio.run(ws.run_tests(command=[sys.executable, "run_one.py"], cwd="."))
    assert res["status"] == "passed"
    assert ws.last_passed_test is not None
    assert ws.last_passed_test["matches_contract"] is False
    assert ws.last_passed_test["extends_contract"] is False
    assert ws.last_passed_test["workspace_sha256"] == workspace_digest_hash(workspace_digests(tmp_path))


def test_extends_test_spec_allows_default_report_omission_and_quiet_flags_but_blocks_filters():
    from raac.harness.layer3_execution.tools.workspace import extends_test_spec

    mvn_base = {"command": ["mvn", "-B", "test"], "cwd": "backend", "env": {}, "report_path": "target/surefire-reports"}
    assert extends_test_spec({"command": ["mvn", "-B", "test"], "cwd": "backend", "env": {}, "report_path": None}, mvn_base)
    assert extends_test_spec({"command": ["mvn", "-B", "-q", "test"], "cwd": "backend", "env": {}, "report_path": None}, mvn_base)
    assert extends_test_spec({"command": ["mvn", "test"], "cwd": "backend", "env": {}, "report_path": None}, mvn_base)
    # Cờ lọc test hoặc report_path khác thư mục hợp đồng phải trả False.
    assert not extends_test_spec(
        {"command": ["mvn", "-B", "-q", "test", "-Dtest=OrderTest"], "cwd": "backend", "env": {}, "report_path": None},
        mvn_base,
    )
    assert not extends_test_spec(
        {"command": ["mvn", "-B", "test"], "cwd": "backend", "env": {}, "report_path": "other/reports"},
        mvn_base,
    )

    npm_base = {"command": ["npm", "test"], "cwd": "frontend", "env": {}, "report_path": None}
    assert extends_test_spec(
        {"command": ["npm", "test", "--silent", "--", "--reporter=junit", "--outputFile=r.xml"], "cwd": "frontend", "env": {}, "report_path": None},
        npm_base,
    )
    assert not extends_test_spec(
        {"command": ["npm", "test", "--", "Login.test.tsx"], "cwd": "frontend", "env": {}, "report_path": None},
        npm_base,
    )

    pytest_base = {"command": ["pytest", "-q"], "cwd": ".", "env": {}, "report_path": None}
    assert extends_test_spec({"command": ["pytest", "-v"], "cwd": ".", "env": {}, "report_path": None}, pytest_base)
    assert not extends_test_spec({"command": ["pytest", "-q", "-k", "login"], "cwd": ".", "env": {}, "report_path": None}, pytest_base)
    assert not extends_test_spec({"command": ["pytest", "-q", "tests/test_a.py"], "cwd": ".", "env": {}, "report_path": None}, pytest_base)
