"""The standalone helper runs under project Python, including Python 3.8."""

import json
import os
from pathlib import Path
import subprocess
import sys

import pytest

from raac.harness.layer3_execution import local_test_runner


RUNTIMES = list(dict.fromkeys([sys.executable, *filter(None, [os.getenv("RAAC_TEST_PYTHON38")])]))


def helper_run(tmp_path, python, *, command, cwd="nested", env=None, report_path=None, **extra):
    root = tmp_path / "repo"
    (root / "nested").mkdir(parents=True, exist_ok=True)
    report = tmp_path / "observed.json"
    config = {"workspace_root": str(root), "command": command, "cwd": cwd,
              "env": env or {}, "report_path": report_path,
              "default_report_path": str(tmp_path / "junit.xml"),
              "observed_report_path": str(report), **extra}
    process = subprocess.run([python, "-I", "-B", str(Path(local_test_runner.__file__)), json.dumps(config)],
                             capture_output=True, text=True, timeout=20)
    assert report.is_file(), process.stderr
    return process, json.loads(report.read_text(encoding="utf-8"))


@pytest.mark.parametrize("python", RUNTIMES)
def test_unittest_helper_uses_nested_cwd_and_only_inside_pythonpath(tmp_path, python):
    nested = tmp_path / "repo/nested"
    (nested / "src").mkdir(parents=True)
    (nested / "src/legacy_fixture.py").write_text("VALUE = 42\n", encoding="utf-8")
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "forbidden_import.py").write_text("VALUE = 99\n", encoding="utf-8")
    (nested / "test_case.py").write_text(
        "import unittest, importlib.util, legacy_fixture\n"
        "class Case(unittest.TestCase):\n"
        " def test_ok(self):\n"
        "  self.assertEqual(legacy_fixture.VALUE, 42)\n"
        "  self.assertIsNone(importlib.util.find_spec('forbidden_import'))\n", encoding="utf-8")
    process, report = helper_run(tmp_path, python, command=[python, "-m", "unittest", "discover"],
                                 env={"PYTHONPATH": os.pathsep.join(["src", str(outside)])})
    assert process.returncode == 0, report
    assert report["status"] == "passed" and report["tests_run"] == 1


@pytest.mark.parametrize("python", RUNTIMES)
def test_custom_junit_report_with_project_python(tmp_path, python):
    nested = tmp_path / "repo/nested"
    nested.mkdir(parents=True)
    (nested / "checks.py").write_text(
        "from pathlib import Path\nPath('result.xml').write_text("
        "'<testsuite><testcase name=\"fixture\"/></testsuite>')\n", encoding="utf-8")
    process, report = helper_run(tmp_path, python, command=[python, "checks.py"], report_path="result.xml")
    assert process.returncode == 0, report
    assert report["test_cases"] == ["fixture"] and report["tests_run"] == 1


@pytest.mark.parametrize("python", RUNTIMES)
@pytest.mark.parametrize("escape", ("cwd", "report"))
def test_legacy_helper_preserves_path_boundaries(tmp_path, python, escape):
    cwd = "../../outside" if escape == "cwd" else "nested"
    process, report = helper_run(tmp_path, python, command=[python, "-c", "raise AssertionError('must not run')"],
                                 cwd=cwd, report_path="../../escape.xml" if escape == "report" else None)
    assert process.returncode == 1
    assert report["status"] == "error" and report["tests_run"] == 0
    assert "Invalid test directory" in report["summary"] if escape == "cwd" else "Invalid report path" in report["summary"]
    assert not (tmp_path / "escape.xml").exists()


@pytest.mark.parametrize("python", RUNTIMES)
@pytest.mark.parametrize("scenario,expected_status,expected_failures", (
    ("pass_xfail", "passed", 1), ("only_xfail", "failed", 1),
    ("pass_skip", "passed", 0), ("strict_xpass", "failed", 0),
    ("pass_fail", "failed", 0),
))
def test_pytest_expected_failures_do_not_hide_skips_or_real_failures(
        tmp_path, python, scenario, expected_status, expected_failures):
    nested = tmp_path / "repo/nested"
    nested.mkdir(parents=True)
    source = "import pytest\n"
    if scenario != "only_xfail":
        source += "def test_pass(): assert True\n"
    if "xfail" in scenario:
        source += "@pytest.mark.xfail(reason='known baseline failure', strict=True)\ndef test_known(): assert False\n"
    elif scenario == "pass_skip":
        source += "@pytest.mark.skip(reason='not executed')\ndef test_skipped(): assert False\n"
    elif scenario == "strict_xpass":
        source += "@pytest.mark.xfail(reason='unexpected success', strict=True)\ndef test_xpass(): assert True\n"
    else:
        source += "def test_failed(): assert False\n"
    (nested / "test_case.py").write_text(source, encoding="utf-8")
    process, report = helper_run(tmp_path, python, command=[python, "-m", "pytest", "test_case.py", "-q"],
                                 env={"PYTEST_DISABLE_PLUGIN_AUTOLOAD": "1"})
    assert report["status"] == expected_status, report
    assert (process.returncode == 0) == (expected_status == "passed")
    assert report["expected_failures"] == expected_failures
    if expected_failures:
        assert report["skipped"] == 1
        assert any(item["status"] == "skipped" and "Expected failure" in item["details"]
                   for item in report["results"])
    if scenario in {"strict_xpass", "pass_fail"}:
        assert report["failed"] == 1


@pytest.mark.parametrize("python", RUNTIMES)
@pytest.mark.parametrize("unexpected", (False, True))
def test_unittest_expected_failures_and_unexpected_successes(tmp_path, python, unexpected):
    nested = tmp_path / "repo/nested"
    nested.mkdir(parents=True)
    (nested / "test_case.py").write_text(
        "import unittest\nclass Case(unittest.TestCase):\n"
        " def test_pass(self): self.assertTrue(True)\n"
        " @unittest.expectedFailure\n def test_known(self): self.assertTrue(" + str(unexpected) + ")\n",
        encoding="utf-8")
    process, report = helper_run(tmp_path, python, command=[python, "-m", "unittest", "discover"])
    assert report["status"] == ("failed" if unexpected else "passed"), report
    assert report["failed"] == int(unexpected)
    assert report["expected_failures"] == int(not unexpected)
    assert process.returncode == int(unexpected)


def test_expected_failure_counts_are_framework_metadata():
    from raac.collaboration.levels.l3_collaboration.chain_state import execution_report
    output = {"tests_to_run": ["passed", "known_xfail"], "results": [
        {"test": "passed", "status": "passed", "details": ""},
        {"test": "known_xfail", "status": "skipped", "details": "Expected failure"}],
        "verdict": "pass", "covered_ac_ids": ["AC1"], "blocking_issues": []}
    report = execution_report(output, {"status": "passed", "tests_run": 2, "failed": 0,
                                      "skipped": 1, "expected_failures": 1}, "patch-hash")
    assert report.status == "passed" and report.expected_failures == report.skipped == 1


@pytest.mark.parametrize("python", RUNTIMES)
@pytest.mark.parametrize("allow,expected", ((True, "passed"), (False, "failed")))
def test_skipped_tests_follow_the_allow_skipped_tests_setting(tmp_path, python, allow, expected):
    nested = tmp_path / "repo/nested"
    nested.mkdir(parents=True)
    (nested / "test_case.py").write_text(
        "import pytest\ndef test_pass(): assert True\n"
        "@pytest.mark.skip(reason='optional dependency missing')\ndef test_optional(): assert False\n", encoding="utf-8")
    process, report = helper_run(tmp_path, python, command=[python, "-m", "pytest", "test_case.py", "-q"],
                                 env={"PYTEST_DISABLE_PLUGIN_AUTOLOAD": "1"}, allow_skipped_tests=allow)
    assert report["status"] == expected, report
    assert (report["tests_run"], report["failed"], report["skipped"]) == (2, 0, 1)


@pytest.mark.parametrize("python", RUNTIMES)
def test_a_suite_where_nothing_ran_never_passes_even_when_skips_are_allowed(tmp_path, python):
    nested = tmp_path / "repo/nested"
    nested.mkdir(parents=True)
    (nested / "test_case.py").write_text(
        "import pytest\n@pytest.mark.skip(reason='nothing runs')\ndef test_only(): assert True\n", encoding="utf-8")
    process, report = helper_run(tmp_path, python, command=[python, "-m", "pytest", "test_case.py", "-q"],
                                 env={"PYTEST_DISABLE_PLUGIN_AUTOLOAD": "1"}, allow_skipped_tests=True)
    assert report["status"] == "failed", report


@pytest.mark.parametrize("python", RUNTIMES)
@pytest.mark.parametrize("body, status, tests_run, failed, skipped", [
    ("class Case(unittest.TestCase):\n def test_a(self): pass\n @unittest.skip('db')\n def test_b(self): pass\n",
     "passed", 2, 0, 1),
    ("class Case(unittest.TestCase):\n def test_a(self): pass\n def test_b(self): self.fail('x')\n", "failed", 2, 1, 0),
])
def test_custom_unittest_runner_summary_is_read_without_junit(tmp_path, python, body, status, tests_run, failed, skipped):
    """Django's runtests.py is not `-m unittest`: its printed summary is the only report it gives."""
    nested = tmp_path / "repo/nested"
    nested.mkdir(parents=True)
    (nested / "runtests.py").write_text(
        "import sys, unittest\n" + body + "\n"
        "suite = unittest.defaultTestLoader.loadTestsFromTestCase(Case)\n"
        "result = unittest.TextTestRunner(verbosity=2).run(suite)\n"
        "sys.exit(0 if result.wasSuccessful() else 1)\n", encoding="utf-8")
    process, report = helper_run(tmp_path, python, command=[python, "runtests.py"])
    assert (report["status"], report["tests_run"], report["failed"], report["skipped"]) == (status, tests_run, failed, skipped)


def test_unittest_summary_parser_never_invents_counts():
    parse = local_test_runner.unittest_text_report
    assert parse("no summary here\n") is None
    assert parse("Ran 5 tests in 0.1s\n") is None
    assert parse("Ran 127 tests in 9s\n\nFAILED (failures=3, skipped=23)\n")["failed"] == 3
    assert parse("Ran 3 tests in 1s\n\nFAILED (errors=1, expected failures=1)\n")["expected_failures"] == 1

def test_node_tap_report_accepts_plain_and_informational_summaries():
    parse = local_test_runner.node_tap_report
    plain = "# tests 4\n# pass 4\n# fail 0\n# skipped 0\n"
    informational = "\u2139 tests 4\n\u2139 pass 4\n\u2139 fail 0\n\u2139 skipped 0\n"
    for text in (plain, informational):
        report = parse(text)
        assert report["tests_run"] == 4
        assert report["failed"] == 0
        assert report["test_cases"] == ["<node:test suite>"]


def test_configure_js_test_report_supports_playwright_vitest_and_jest(tmp_path):
    default_xml = tmp_path / "junit.xml"

    # Playwright via npm test
    (tmp_path / "package.json").write_text(
        json.dumps({"scripts": {"test": "playwright test"}}), encoding="utf-8"
    )
    cmd, env, report, kind = local_test_runner.configure_js_test_report(
        ["npm", "test"], tmp_path, {}, str(default_xml)
    )
    assert cmd == ["npm", "test", "--", "--reporter=line,junit"]
    assert env["PLAYWRIGHT_JUNIT_OUTPUT_NAME"] == str(default_xml)
    assert env["CI"] == "true"
    assert report == default_xml and kind == "junit"

    # Direct npx playwright test does not add extra --
    cmd, _env, report, kind = local_test_runner.configure_js_test_report(
        ["npx", "playwright", "test"], tmp_path, {}, str(default_xml)
    )
    assert cmd == ["npx", "playwright", "test", "--reporter=line,junit"]
    assert report == default_xml and kind == "junit"

    # Vitest via npm test
    (tmp_path / "package.json").write_text(
        json.dumps({"scripts": {"test": "vitest run"}}), encoding="utf-8"
    )
    cmd, _env, report, kind = local_test_runner.configure_js_test_report(
        ["npm", "test"], tmp_path, {}, str(default_xml)
    )
    assert cmd == ["npm", "test", "--", "--reporter=junit", f"--outputFile={default_xml}"]
    assert report == default_xml and kind == "junit"

    # Jest via npm test
    (tmp_path / "package.json").write_text(
        json.dumps({"scripts": {"test": "jest"}}), encoding="utf-8"
    )
    cmd, _env, report, kind = local_test_runner.configure_js_test_report(
        ["npm", "test"], tmp_path, {}, str(default_xml)
    )
    assert cmd == ["npm", "test", "--", "--json", f"--outputFile={default_xml.with_suffix('.jest.json')}"]
    assert report == default_xml.with_suffix(".jest.json") and kind == "jest_json"

    # Compound npm script is left untouched
    (tmp_path / "package.json").write_text(
        json.dumps({"scripts": {"test": "eslint . && playwright test"}}), encoding="utf-8"
    )
    cmd, _env, report, kind = local_test_runner.configure_js_test_report(
        ["npm", "test"], tmp_path, {}, str(default_xml)
    )
    assert cmd == ["npm", "test"] and report is None and kind is None


def test_jest_json_report_parses_passed_failed_and_skipped(tmp_path):
    payload = {
        "testResults": [
            {
                "assertionResults": [
                    {"fullName": "math adds", "status": "passed", "failureMessages": []},
                    {"fullName": "math divides", "status": "failed", "failureMessages": ["Expected 2"]},
                    {"fullName": "math todo", "status": "pending", "failureMessages": []},
                ]
            }
        ]
    }
    report_file = tmp_path / "jest.json"
    report_file.write_text(json.dumps(payload), encoding="utf-8")
    stats = local_test_runner.jest_json_report(report_file)
    assert stats["tests_run"] == 3
    assert stats["failed"] == 1
    assert stats["skipped"] == 1
    assert stats["test_cases"] == ["math adds", "math divides", "math todo"]
    assert stats["results"][1]["details"] == "Expected 2"


def test_ensure_node_dependencies_skips_when_not_needed(tmp_path):
    # Non-node command
    (tmp_path / "package.json").write_text(
        json.dumps({"devDependencies": {"@playwright/test": "^1.0.0"}}), encoding="utf-8"
    )
    assert local_test_runner.ensure_node_dependencies([sys.executable, "-m", "pytest"], tmp_path, {}) is None

    # Disabled via env
    assert local_test_runner.ensure_node_dependencies(
        ["npm", "test"], tmp_path, {"RAAC_AUTO_INSTALL_DEPS": "0"}
    ) is None

    # Empty dependencies
    (tmp_path / "package.json").write_text(json.dumps({"name": "zero-dep"}), encoding="utf-8")
    assert local_test_runner.ensure_node_dependencies(["npm", "test"], tmp_path, {}) is None

    # Already installed node_modules
    (tmp_path / "package.json").write_text(
        json.dumps({"devDependencies": {"@playwright/test": "^1.0.0"}}), encoding="utf-8"
    )
    (tmp_path / "node_modules" / "pkg").mkdir(parents=True)
    assert local_test_runner.ensure_node_dependencies(["npm", "test"], tmp_path, {}) is None


@pytest.mark.parametrize("python", RUNTIMES)
def test_helper_auto_installs_node_modules_and_collects_playwright_junit(tmp_path, python):
    nested = tmp_path / "repo/nested"
    nested.mkdir(parents=True)
    (nested / "package.json").write_text(
        json.dumps(
            {
                "name": "demo-app",
                "scripts": {"test": "playwright test"},
                "devDependencies": {"@playwright/test": "^1.50.0"},
            }
        ),
        encoding="utf-8",
    )

    fake_bin = tmp_path / "fake_bin"
    fake_bin.mkdir()
    driver = fake_bin / "fake_npm.py"
    driver.write_text(
        "import os, sys\n"
        "from pathlib import Path\n"
        "args = sys.argv[1:]\n"
        "if args and args[0] == 'install':\n"
        "    (Path.cwd() / 'node_modules' / '@playwright').mkdir(parents=True, exist_ok=True)\n"
        "    print('added 1 package')\n"
        "    sys.exit(0)\n"
        "if args and args[0] == 'test':\n"
        "    if not (Path.cwd() / 'node_modules').is_dir():\n"
        "        print(\"'playwright' is not recognized\")\n"
        "        sys.exit(1)\n"
        "    assert '--reporter=line,junit' in args, args\n"
        "    out = Path(os.environ['PLAYWRIGHT_JUNIT_OUTPUT_NAME'])\n"
        "    out.write_text('<testsuite><testcase name=\"home\"/><testcase name=\"login\"/></testsuite>', encoding='utf-8')\n"
        "    print('2 passed')\n"
        "    sys.exit(0)\n"
        "sys.exit(2)\n",
        encoding="utf-8",
    )
    if os.name == "nt":
        npm_shim = fake_bin / "npm.cmd"
        npm_shim.write_text(f'@echo off\r\n"{python}" "{driver}" %*\r\n', encoding="utf-8")
    else:
        npm_shim = fake_bin / "npm"
        npm_shim.write_text(f'#!/bin/sh\nexec "{python}" "{driver}" "$@"\n', encoding="utf-8")
        npm_shim.chmod(0o755)

    env = {"PATH": str(fake_bin) + os.pathsep + os.environ.get("PATH", "")}
    process, report = helper_run(tmp_path, python, command=[str(npm_shim), "test"], env=env)
    assert process.returncode == 0, report
    assert report["status"] == "passed"
    assert report["tests_run"] == 2
    assert report["failed"] == 0
    assert report["test_cases"] == ["home", "login"]
    assert "Auto-installed Node dependencies" in report.get("bootstrap_note", "")
    assert (nested / "node_modules").is_dir()


PLAYWRIGHT_STDOUT = (
    "npm notice run kanban-board@1.0.0 test\n"
    "npm notice run vite build && playwright test\n"
    "Running 14 tests using 2 workers\n"
    "  ok   1 [chromium] tests/board.spec.js:38:1 FR-1.AC1 (255ms)\n"
    "  14 passed (4.1s)\n"
)


@pytest.mark.parametrize("python", [sys.executable])
def test_unparsed_output_is_not_guessed_as_zero_tests(tmp_path, python):
    # Regression: "kanban-board@1.0.0 test" used to match a "0 test" regex and abort a passing run.
    nested = tmp_path / "repo/nested"
    nested.mkdir(parents=True)
    (nested / "suite.py").write_text("import sys\nsys.stdout.write(" + repr(PLAYWRIGHT_STDOUT) + ")\n",
                                     encoding="utf-8")
    _, report = helper_run(tmp_path, python, command=[python, "suite.py"])
    assert report["report_mode"] == "raw_stdout"
    assert report["status"] == "passed" and report["exit_code"] == 0
    assert "kanban-board@1.0.0 test" in report["summary"]

    (nested / "suite.py").write_text("import sys\nsys.stdout.write(" + repr(PLAYWRIGHT_STDOUT) + ")\nsys.exit(1)\n",
                                     encoding="utf-8")
    _, failed = helper_run(tmp_path, python, command=[python, "suite.py"])
    assert failed["status"] == "failed" and failed["report_mode"] == "raw_stdout"


@pytest.mark.parametrize("python", [sys.executable])
def test_empty_output_with_exit_zero_is_an_error(tmp_path, python):
    nested = tmp_path / "repo/nested"
    nested.mkdir(parents=True)
    (nested / "silent.py").write_text("pass\n", encoding="utf-8")
    _, report = helper_run(tmp_path, python, command=[python, "silent.py"])
    assert report["status"] == "error" and report["tests_run"] == 0


@pytest.mark.parametrize("python", RUNTIMES)
def test_utf8_node_tap_output_decodes_cleanly(tmp_path, python):
    nested = tmp_path / "repo/nested"
    nested.mkdir(parents=True)
    tap_script = nested / "emit_tap.py"
    tap_script.write_text(
        "import sys\n"
        "sys.stdout.buffer.write('npm notice run kanban@0.1.0 test\\n"
        "\\u2139 tests 5\\n\\u2139 pass 5\\n\\u2139 fail 0\\n\\u2139 skipped 0\\n'.encode('utf-8'))\n",
        encoding="utf-8",
    )
    process, report = helper_run(tmp_path, python, command=[python, str(tap_script)])
    assert process.returncode == 0, report
    assert (report["status"], report["tests_run"], report["failed"]) == ("passed", 5, 0)
