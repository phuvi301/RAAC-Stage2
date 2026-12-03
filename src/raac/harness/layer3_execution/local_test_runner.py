"""Collect development test results in a separate process on the laptop."""

import contextlib
import io
import json
import os
import re
import shlex
import site
import subprocess
import sys
import time
import unittest
import xml.etree.ElementTree as ET
from pathlib import Path


def is_pytest(command):
    if not isinstance(command, list) or not command or not all(isinstance(arg, str) for arg in command):
        return False
    executable = command[0].replace("\\", "/").rsplit("/", 1)[-1]
    return executable.lower() in {"pytest", "pytest.exe"} or (
        re.fullmatch(r"python(?:3(?:\.\d+)?)?(?:\.exe)?", executable, re.IGNORECASE) is not None
        and command[1:3] == ["-m", "pytest"])


def normalize_pytest_report(command, report_path):
    """The harness owns pytest reports; never let a model overwrite repository files."""
    if not is_pytest(command):
        return command, report_path
    selected, index = [], 0
    while index < len(command):
        argument = command[index]
        if argument == "--":
            selected.extend(command[index:])
            break
        if argument in {"--junitxml", "--junit-xml"}:
            if index + 1 >= len(command):
                raise ValueError("JUnit option requires a path")
            index += 2
            continue
        if not argument.startswith(("--junitxml=", "--junit-xml=")):
            selected.append(argument)
        index += 1
    return selected, None


def _split_shell_string(raw, *, windows=False):
    try:
        parts = shlex.split(raw, posix=not windows)
    except ValueError:
        parts = raw.split()
    return [tok.strip('"') for tok in parts] if windows else parts


def _unwrap_shell_segments(command):
    """Bóc lớp vỏ `cmd [/d ...] /c`, `powershell -Command` hoặc `sh -c` thành các đoạn argv (tách theo `&&` / `;`)."""
    if not isinstance(command, list) or not command or not all(isinstance(arg, str) for arg in command):
        return []
    head = Path(command[0].replace("\\", "/")).name.lower()
    tokens = list(command)
    if head in {"cmd", "cmd.exe"}:
        # cmd cho phép nhiều cờ trước /c như: cmd.exe /d /s /c "..."
        idx = next((i for i in range(1, len(tokens)) if tokens[i].lower() in {"/c", "/k"}), None)
        if idx is not None and idx + 1 < len(tokens):
            rest = tokens[idx + 1:]
            tokens = _split_shell_string(rest[0], windows=True) if len(rest) == 1 and any(ch.isspace() for ch in rest[0]) else rest
    elif head in {"powershell", "powershell.exe", "pwsh", "pwsh.exe"}:
        idx = next((i for i in range(1, len(tokens)) if tokens[i].lower() in {"-c", "-command"}), None)
        if idx is not None and idx + 1 < len(tokens):
            rest = tokens[idx + 1:]
            tokens = _split_shell_string(rest[0], windows=True) if len(rest) == 1 and any(ch.isspace() for ch in rest[0]) else rest
    elif head in {"sh", "bash", "zsh"}:
        idx = next((i for i in range(1, len(tokens)) if tokens[i] in {"-c", "-lc"}), None)
        if idx is not None and idx + 1 < len(tokens):
            rest = tokens[idx + 1:]
            tokens = _split_shell_string(rest[0], windows=False) if len(rest) == 1 else rest
    segments, current = [], []
    for tok in tokens:
        if tok in {"&&", ";"}:
            if current:
                segments.append(current)
                current = []
        else:
            current.append(tok)
    if current:
        segments.append(current)
    cleaned = []
    for seg in segments:
        # Bỏ tiền tố `call` (Windows batch `call mvnw.cmd ...`) hoặc `&` (PowerShell)
        while len(seg) > 1 and seg[0].lower() in {"call", "&"}:
            seg = seg[1:]
        if seg:
            cleaned.append(seg)
    return cleaned


def _join_rel(base, sub):
    clean_base = (base or "").replace("\\", "/").strip("/")
    clean_sub = (sub or "").replace("\\", "/").strip("/")
    if not clean_base or clean_base == ".":
        return clean_sub
    return f"{clean_base}/{clean_sub}"


def default_junit_report_dir(command):
    """Tự suy ra thư mục JUnit XML chuẩn của Maven/Gradle (kể cả khi bọc `cmd /c` / `sh -c`)."""
    segments = _unwrap_shell_segments(command)
    cur_dir = Path(".")
    for seg in segments:
        if not seg:
            continue
        name = Path(seg[0].replace("\\", "/")).name.lower()
        if name == "cd":
            args = [a for a in seg[1:] if a.lower() != "/d"]
            if args:
                cur_dir = Path(os.path.normpath((cur_dir / args[0].replace("\\", "/")).as_posix()))
            continue
        prefix = "" if cur_dir.as_posix() in {"", "."} else cur_dir.as_posix()
        if name in {"mvn", "mvn.cmd", "mvnw", "mvnw.cmd"}:
            pom = None
            custom_dir = None
            for i, arg in enumerate(seg[1:]):
                if arg in {"-f", "--file"} and i + 2 < len(seg):
                    pom = seg[i + 2]
                elif arg.startswith("--file="):
                    pom = arg.split("=", 1)[1]
                elif arg.startswith("-DreportsDirectory="):
                    custom_dir = arg.split("=", 1)[1].strip('"')
            rel_report = custom_dir or "target/surefire-reports"
            if pom:
                clean = pom.replace("\\", "/")
                base = Path(clean).parent.as_posix() if clean.lower().endswith(".xml") else clean
                base = _join_rel(prefix, "" if base in {"", "."} else base)
                return _join_rel(base, rel_report)
            return _join_rel(prefix, rel_report)
        if name in {"gradle", "gradle.bat", "gradlew", "gradlew.bat"}:
            proj = None
            for i, arg in enumerate(seg[1:]):
                if arg in {"-p", "--project-dir"} and i + 2 < len(seg):
                    proj = seg[i + 2]
                    break
                if arg.startswith("--project-dir="):
                    proj = arg.split("=", 1)[1]
                    break
            if proj:
                base = _join_rel(prefix, proj.replace("\\", "/"))
                return _join_rel(base, "build/test-results/test")
            return _join_rel(prefix, "build/test-results/test")
    return None


def is_within(path, root):
    """Containment check compatible with the project's Python 3.8 runtime."""
    try:
        path.relative_to(root)
    except ValueError:
        return False
    return True


class RecordingResult(unittest.TextTestResult):
    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.test_ids = []

    def startTest(self, test):
        self.test_ids.append(test.id())
        super().startTest(test)

    def failed_method_ids(self):
        # unittest may record hundreds of failed subTest blocks under one method.
        # Report methods consistently with testsRun and keep subtest detail separately.
        return {getattr(test, "test_case", test).id() for test, _ in self.failures + self.errors}


def junit_report(path):
    if not path.exists() or path.stat().st_size > 2097152:
        return None
    cases = list(ET.parse(path).getroot().iter("testcase"))
    if not cases:
        return None
    results, expected_failures = [], 0
    for case in cases:
        name = (case.get("classname", "") + "." + case.get("name", "")).strip(".") or "<unnamed JUnit case>"
        status, details = "passed", ""
        for tag, outcome in (("error", "error"), ("failure", "failed"), ("skipped", "skipped")):
            element = case.find(tag)
            if element is not None:
                status = outcome
                details = ((element.get("message", "") + "\n" + (element.text or "")).strip())[:2000]
                if tag == "skipped" and element.get("type") == "pytest.xfail":
                    expected_failures += 1
                    details = "Expected failure (pytest.xfail): " + details
                break
        results.append({"test": name, "status": status, "details": details})
    return {"results": results, "tests_run": len(cases),
            "failed": sum(case.find("failure") is not None or case.find("error") is not None for case in cases),
            "skipped": sum(case.find("skipped") is not None for case in cases),
            "expected_failures": expected_failures,
            "test_cases": [(case.get("classname", "") + "." + case.get("name", "")).strip(".") for case in cases]}


def junit_directory_report(directory, since):
    """Gộp các file JUnit XML trong một thư mục (vd. Maven target/surefire-reports, Gradle build/test-results/test).
    Chỉ lấy file ghi trong lần chạy này (mtime >= since) để không đếm báo cáo cũ."""
    merged = {"results": [], "tests_run": 0, "failed": 0, "skipped": 0, "expected_failures": 0, "test_cases": []}
    if not directory.is_dir():
        return None
    for path in sorted(directory.rglob("*.xml")):
        try:
            if path.stat().st_mtime < since:
                continue
            stats = junit_report(path)
        except (OSError, ET.ParseError):
            continue
        if stats is None:
            continue
        for key in ("results", "test_cases"):
            merged[key] += stats[key]
        for key in ("tests_run", "failed", "skipped", "expected_failures"):
            merged[key] += stats[key]
    return merged if merged["tests_run"] else None


def unittest_text_report(text):
    """Counts from the summary a unittest-based runner prints (Django's runtests.py, for one).

    Only an explicit "Ran N test(s)" line followed by its OK/FAILED verdict counts; anything else returns None so
    counts are never invented.
    """
    ran = re.findall(r"^Ran (\d+) tests? in ", text, re.M)
    verdict = re.findall(r"^(OK|FAILED)(?: \((.*)\))?\s*$", text, re.M)
    if not ran or not verdict:
        return None
    status, details = verdict[-1]
    counts = {key.strip(): int(value) for key, value in re.findall(r"([a-z ]+)=(\d+)", details or "")}
    failed = counts.get("failures", 0) + counts.get("errors", 0) + counts.get("unexpected successes", 0)
    if status == "FAILED" and not failed:
        failed = 1
    names = re.findall(r"^(\w+ \([\w.]+\))(?:\n.*?)? \.\.\. ", text, re.M)
    return {"tests_run": int(ran[-1]), "failed": failed, "skipped": counts.get("skipped", 0),
            "expected_failures": counts.get("expected failures", 0), "test_cases": list(dict.fromkeys(names))}

def node_tap_report(text):
    """Read summary counts from Node's TAP reporter across supported formats.

    Node versions differ between the plain ``#`` TAP diagnostics and the
    informational ``\u2139`` diagnostics. Counts are authoritative; subtest names
    are useful evidence but are not required for a valid non-empty report.
    """
    def values(label):
        pattern = rf"^(?:#|\u2139)\s+{label}\s+(\d+)\s*$"
        return re.findall(pattern, text, re.M)

    tests = values("tests")
    if not tests:
        return None
    fails = values("fail")
    skips = values("skipped")
    todos = values("todo")
    names = re.findall(r"^\s*# Subtest: (.+)$", text, re.M)
    return {
        "tests_run": int(tests[-1]),
        "failed": int(fails[-1]) if fails else 0,
        "skipped": int(skips[-1]) if skips else 0,
        "expected_failures": 0,
        "test_cases": names or ["<node:test suite>"],
        "todo": int(todos[-1]) if todos else 0,
    }


_ANSI_RE = re.compile(r"\x1b\[[0-9;]*[A-Za-z]")


def maven_text_report(text):
    """Đọc dòng tổng kết `Tests run: N, Failures: F, Errors: E, Skipped: S` của Maven Surefire/Failsafe."""
    clean = _ANSI_RE.sub("", text or "")
    pattern = re.compile(
        r"^(?:\[(?:INFO|ERROR|WARNING)\]\s+)?Tests run:\s*(\d+),\s*Failures:\s*(\d+),\s*Errors:\s*(\d+),\s*Skipped:\s*(\d+)\s*$",
        re.M,
    )
    matches = list(pattern.finditer(clean))
    if not matches:
        return None
    last = matches[-1]
    run, fails, errs, skips = (int(last.group(i)) for i in (1, 2, 3, 4))
    if run <= 0:
        return None
    classes = re.findall(r"-- in ([A-Za-z0-9_.$]+)\s*$", clean, re.M)
    return {
        "tests_run": run,
        "failed": fails + errs,
        "skipped": skips,
        "expected_failures": 0,
        "test_cases": list(dict.fromkeys(classes)) or ["<maven surefire suite>"],
    }


def vitest_jest_text_report(text):
    """Đọc dòng tổng kết của Vitest (`Tests  25 passed (25)`) hoặc Jest (`Tests: 25 passed, 25 total`)."""
    clean = _ANSI_RE.sub("", text or "")
    # Vitest: "      Tests  2 failed | 23 passed (25)" hoặc "      Tests  25 passed (25)"
    vitest_lines = re.findall(r"^\s*Tests\s+([^\n]+?)\s+\((\d+)\)\s*$", clean, re.M)
    if vitest_lines:
        detail, total_str = vitest_lines[-1]
        total = int(total_str)
        if total > 0:
            def _num(label):
                m = re.search(rf"(\d+)\s+{label}\b", detail)
                return int(m.group(1)) if m else 0
            failed = _num("failed")
            skipped = _num("skipped") + _num("todo")
            return {
                "tests_run": total,
                "failed": failed,
                "skipped": skipped,
                "expected_failures": 0,
                "test_cases": ["<vitest suite>"],
            }
    # Jest: "Tests:       1 failed, 24 passed, 25 total"
    jest_lines = re.findall(r"^\s*Tests:\s+([^\n]+?),\s*(\d+)\s+total\s*$", clean, re.M)
    if jest_lines:
        detail, total_str = jest_lines[-1]
        total = int(total_str)
        if total > 0:
            def _jnum(label):
                m = re.search(rf"(\d+)\s+{label}\b", detail)
                return int(m.group(1)) if m else 0
            return {
                "tests_run": total,
                "failed": _jnum("failed"),
                "skipped": _jnum("skipped") + _jnum("pending") + _jnum("todo"),
                "expected_failures": 0,
                "test_cases": ["<jest suite>"],
            }
    return None


def emit_report(report, config):
    destination = config.get("observed_report_path")
    if destination:
        Path(destination).write_text(json.dumps(report, ensure_ascii=False), encoding="utf-8")
        # The complete report is read from a parent-selected temporary file;
        # hundreds of cases/failure traces must not overflow the pipe budget.
        print("RAAC_TEST_REPORT_STORED=" + json.dumps({key: report.get(key) for key in
              ("status", "tests_run", "failed", "skipped", "expected_failures", "exit_code")}))
    else:
        print("RAAC_TEST_REPORT=" + json.dumps(report))


def main():
    config = json.loads(sys.argv[1])
    command = config["command"]
    root = Path(config["workspace_root"]).resolve()
    cwd = (root / config.get("cwd", ".")).resolve()
    if not is_within(cwd, root):
        raise ValueError("Invalid test directory")
    # -I protects bootstrap imports, but installed user dependencies must remain available.
    if sys.prefix == sys.base_prefix:
        user_site = Path(site.getusersitepackages()).resolve()
        if user_site.is_dir() and not is_within(user_site, root):
            site.addsitedir(str(user_site))
    os.chdir(cwd)
    os.environ.update(config.get("env", {}))
    sys.path[:0] = [str(cwd), str(root)]
    for entry in os.environ.get("PYTHONPATH", "").split(os.pathsep):
        if entry:
            candidate = (cwd / entry).resolve()
            if is_within(candidate, root):
                sys.path.insert(0, str(candidate))
    is_python = re.fullmatch(r"python(?:3(?:\.\d+)?)?(?:\.exe)?", Path(command[0]).name, re.I) is not None
    output = io.StringIO()
    if is_python and command[1:3] == ["-m", "unittest"]:
        arguments = command[3:] or ["discover"]
        with contextlib.redirect_stdout(output), contextlib.redirect_stderr(output):
            program = unittest.TestProgram(module=None, argv=["unittest", *arguments], exit=False,
                testRunner=unittest.TextTestRunner(stream=output, resultclass=RecordingResult))
        result = program.result
        details = {}
        for status, entries in (("failed", result.failures), ("error", result.errors)):
            for test, traceback in entries:
                name = getattr(test, "test_case", test).id()
                previous = details.get(name, {})
                details[name] = {"status": status, "details": (previous.get("details", "") + "\n" + traceback)[-2000:]}
        for test, reason in result.skipped:
            details[test.id()] = {"status": "skipped", "details": reason}
        for test, traceback in result.expectedFailures:
            details[test.id()] = {"status": "skipped", "details": ("Expected failure (unittest): " + traceback)[-2000:]}
        for test in result.unexpectedSuccesses:
            details[test.id()] = {"status": "failed", "details": "Unexpected success"}
        results = [{"test": name, **details.get(name, {"status": "passed", "details": ""})} for name in result.test_ids]
        stats = {"results": results, "tests_run": result.testsRun,
                 "failed": len(result.failed_method_ids()) + len(result.unexpectedSuccesses),
                 "subtest_failures": sum(hasattr(test, "test_case") for test, _ in result.failures + result.errors),
                 "skipped": len(result.skipped) + len(result.expectedFailures),
                 "expected_failures": len(result.expectedFailures), "test_cases": result.test_ids}
        exit_code = 0 if result.wasSuccessful() else 1
        text = output.getvalue()
    else:
        pytest = is_pytest(command)
        report = Path(config["default_report_path"]) if pytest else None
        inferred_dir = None
        if not pytest:
            inferred = default_junit_report_dir(command)
            if inferred:
                candidate = (cwd / inferred).resolve()
                if is_within(candidate, root):
                    inferred_dir = candidate
        if config.get("report_path") and not pytest:
            report = (cwd / config["report_path"]).resolve()
            if not is_within(report, root):
                raise ValueError("Invalid report path")
        elif not pytest:
            report = inferred_dir
        if report and report.is_file():
            report.unlink()
        started = time.time() - 1  # report_path là thư mục: chỉ gộp file JUnit ghi sau thời điểm này
        if pytest:
            command, _ = normalize_pytest_report(command, None)
            position = command.index("--") if "--" in command else len(command)
            command.insert(position, "--junitxml=" + str(report))
        completed = subprocess.run(command, cwd=cwd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                                   text=True, errors="replace", env=os.environ.copy())
        exit_code, text = completed.returncode, completed.stdout
        stats = (junit_directory_report(report, started) if report and report.is_dir()
                 else junit_report(report) if report else None)
        if stats is None and inferred_dir is not None and inferred_dir != report and inferred_dir.is_dir():
            # Fallback khi model đoán sai report_path nhưng Maven/Gradle vừa ghi XML mới ở thư mục chuẩn.
            stats = junit_directory_report(inferred_dir, started)
        if stats is None:
            # Fallback sang các bộ đọc tóm tắt rõ ràng (Node TAP, unittest, Maven Surefire, Vitest/Jest).
            stats = (node_tap_report(text) or unittest_text_report(text)
                     or maven_text_report(text) or vitest_jest_text_report(text))
    if not stats or stats["tests_run"] <= 0:
        report = {"status": "error", "tests_run": 0, "failed": 0, "test_cases": [],
                  "summary": "No reliable test report. Select unittest, pytest, Node TAP or a JUnit report_path.\n" + text[-14000:]}
    else:
        # An observed expected failure is different from an unexecuted skip. Skipped totals stay in the report.
        # Skips are tolerated by default (large suites skip tests for optional dependencies); with
        # allow_skipped_tests=false every skip other than an expected failure fails the suite. Either way at least
        # one test must really have run and passed.
        skips_ok = config.get("allow_skipped_tests", True) or stats["skipped"] == stats.get("expected_failures", 0)
        passed = (exit_code == 0 and stats["failed"] == 0 and skips_ok
                  and stats["tests_run"] > stats["skipped"])
        report = {**stats, "status": "passed" if passed else "failed", "summary": text[-16000:]}
    report["command"] = command
    report["exit_code"] = exit_code
    if is_pytest(config["command"]):
        report["report_note"] = "Pytest JUnit output is managed in a temporary directory outside the repository."
    emit_report(report, config)
    return 0 if report["status"] == "passed" else 1


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except Exception as error:
        emit_report({"status": "error", "tests_run": 0, "failed": 0,
            "test_cases": [], "summary": "Test command unavailable or invalid: " + type(error).__name__ + ": " + str(error)},
            json.loads(sys.argv[1]))
        raise SystemExit(1)
