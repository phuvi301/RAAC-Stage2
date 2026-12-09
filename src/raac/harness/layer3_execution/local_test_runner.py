"""Collect development test results in a separate process on the laptop."""

import contextlib
import io
import json
import os
import re
import shlex
import shutil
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


def go_test_report(text):
    """Đọc kết quả từ `go test` (cả chế độ `-v` từng test lẫn chế độ tóm tắt theo package)."""
    clean = _ANSI_RE.sub("", text or "")
    case_matches = re.findall(r"^\s*--- (PASS|FAIL|SKIP):\s+(\S+)\s+\(", clean, re.M)
    pkg_matches = re.findall(r"^(ok|FAIL)\s+(\S+)\b(.*)$", clean, re.M)
    if case_matches:
        failed = sum(1 for status, _ in case_matches if status == "FAIL")
        skipped = sum(1 for status, _ in case_matches if status == "SKIP")
        cases = list(dict.fromkeys(name for _, name in case_matches))
        # Nếu có package fail (vd. lỗi biên dịch/setup) mà không có dòng `--- FAIL:` tương ứng, vẫn tính là lỗi.
        pkg_fails = [pkg for status, pkg, _ in pkg_matches if status == "FAIL"]
        extra_fail = len(pkg_fails) if (pkg_fails and failed == 0) else 0
        total = len(case_matches) + extra_fail
        if total > 0:
            return {
                "tests_run": total,
                "failed": failed + extra_fail,
                "skipped": skipped,
                "expected_failures": 0,
                "test_cases": cases + ([f"{p} [package FAIL]" for p in pkg_fails] if extra_fail else []),
            }
    executed_pkgs = [
        (status, pkg)
        for status, pkg, rest in pkg_matches
        if "[no tests to run]" not in rest and "[no test files]" not in rest
    ]
    if executed_pkgs:
        failed = sum(1 for status, _ in executed_pkgs if status == "FAIL")
        return {
            "tests_run": len(executed_pkgs),
            "failed": failed,
            "skipped": 0,
            "expected_failures": 0,
            "test_cases": list(dict.fromkeys(pkg for _, pkg in executed_pkgs)),
        }
    return None


def cargo_test_report(text):
    """Đọc và cộng gộp các dòng `test result: ...` của Rust `cargo test` (unit + integration + doc tests)."""
    clean = _ANSI_RE.sub("", text or "")
    summary_re = re.compile(
        r"^test result:\s+(ok|FAILED)\.\s+(\d+)\s+passed;\s+(\d+)\s+failed;\s+(\d+)\s+ignored;"
        r"\s+(\d+)\s+measured;\s+(\d+)\s+filtered out\b",
        re.M,
    )
    matches = list(summary_re.finditer(clean))
    if not matches:
        return None
    passed = sum(int(m.group(2)) for m in matches)
    failed = sum(int(m.group(3)) for m in matches)
    ignored = sum(int(m.group(4)) for m in matches)
    total = passed + failed + ignored
    if total <= 0:
        return None
    names = re.findall(r"^test\s+(\S+)\s+\.\.\.\s+(?:ok|FAILED|ignored)\b", clean, re.M)
    return {
        "tests_run": total,
        "failed": failed,
        "skipped": ignored,
        "expected_failures": 0,
        "test_cases": list(dict.fromkeys(names)) or ["<cargo test suite>"],
    }


def dotnet_test_report(text):
    """Đọc và cộng gộp tổng kết của `dotnet test` (xUnit, NUnit, MSTest)."""
    clean = _ANSI_RE.sub("", text or "")
    modern = re.findall(
        r"^(?:Passed|Failed)!\s*-\s*Failed:\s*(\d+),\s*Passed:\s*(\d+),\s*Skipped:\s*(\d+),\s*Total:\s*(\d+)\b",
        clean,
        re.M,
    )
    if modern:
        failed = sum(int(f) for f, _, _, _ in modern)
        skipped = sum(int(s) for _, _, s, _ in modern)
        total = sum(int(t) for _, _, _, t in modern)
        if total > 0:
            return {
                "tests_run": total,
                "failed": failed,
                "skipped": skipped,
                "expected_failures": 0,
                "test_cases": ["<dotnet test suite>"],
            }
    legacy_totals = re.findall(r"^\s*Total tests:\s*(\d+)\s*$", clean, re.M)
    if legacy_totals:
        total = sum(int(v) for v in legacy_totals)
        if total > 0:
            failed = sum(int(v) for v in re.findall(r"^\s*Failed:\s*(\d+)\s*$", clean, re.M))
            skipped = sum(int(v) for v in re.findall(r"^\s*Skipped:\s*(\d+)\s*$", clean, re.M))
            return {
                "tests_run": total,
                "failed": failed,
                "skipped": skipped,
                "expected_failures": 0,
                "test_cases": ["<dotnet test suite>"],
            }
    return None


def phpunit_text_report(text):
    """Đọc dòng tổng kết của PHPUnit (`OK (N tests, ...)` hoặc `Tests: N, Assertions: M, Failures: F`)."""
    clean = _ANSI_RE.sub("", text or "")
    ok_matches = re.findall(r"^OK\s+\((\d+)\s+tests?,\s*\d+\s+assertions?\)\s*$", clean, re.M)
    if ok_matches:
        total = int(ok_matches[-1])
        if total > 0:
            return {
                "tests_run": total,
                "failed": 0,
                "skipped": 0,
                "expected_failures": 0,
                "test_cases": ["<phpunit suite>"],
            }
    detail_matches = re.findall(r"^Tests:\s*(\d+),\s*Assertions:\s*\d+(.*)$", clean, re.M)
    if detail_matches:
        total_str, tail = detail_matches[-1]
        total = int(total_str)
        if total > 0:
            def _pnum(label):
                m = re.search(rf"\b{label}:\s*(\d+)\b", tail)
                return int(m.group(1)) if m else 0
            failed = _pnum("Errors") + _pnum("Failures")
            skipped = _pnum("Skipped") + _pnum("Incomplete")
            return {
                "tests_run": total,
                "failed": failed,
                "skipped": skipped,
                "expected_failures": 0,
                "test_cases": ["<phpunit suite>"],
            }
    return None


def rspec_text_report(text):
    """Đọc dòng tổng kết của Ruby RSpec (`N examples, F failures[, P pending]`)."""
    clean = _ANSI_RE.sub("", text or "")
    matches = re.findall(r"^(\d+)\s+examples?,\s*(\d+)\s+failures?(?:,\s*(\d+)\s+pending)?\b", clean, re.M)
    if not matches:
        return None
    examples, failures, pending = matches[-1]
    total = int(examples)
    if total <= 0:
        return None
    return {
        "tests_run": total,
        "failed": int(failures),
        "skipped": int(pending or 0),
        "expected_failures": 0,
        "test_cases": ["<rspec suite>"],
    }


TEXT_REPORT_PARSERS = (
    node_tap_report,
    unittest_text_report,
    maven_text_report,
    vitest_jest_text_report,
    go_test_report,
    cargo_test_report,
    dotnet_test_report,
    phpunit_text_report,
    rspec_text_report,
)


def parse_text_report(text):
    """Thử lần lượt các bộ đọc báo cáo chuẩn trong TEXT_REPORT_PARSERS."""
    for parser in TEXT_REPORT_PARSERS:
        parsed = parser(text)
        if parsed and parsed.get("tests_run", 0) > 0:
            return parsed
    return None


_ZERO_TESTS_RE = re.compile(
    r"(?:\b0\s+tests?\b|\b0\s+examples?\b|\bno\s+test\s+files?\b|\bno\s+tests?\s+(?:to\s+run|found|ran|executed)\b"
    r"|\bcollected\s+0\s+items?\b|\bran\s+0\s+tests?\b|\b0\s+passed,\s*0\s+failed\b|\b0\s+total\b)",
    re.I,
)


def exit_code_fallback_report(text, exit_code):
    """Fallback an toàn theo exit_code cho lệnh test thuộc hợp đồng runtime dùng runner chưa có parser riêng.

    Từ chối đầu ra rỗng hoặc có dấu hiệu 0 test chạy để tránh pass giả.
    """
    clean = _ANSI_RE.sub("", text or "").strip()
    if exit_code != 0:
        return {
            "tests_run": 1,
            "failed": 1,
            "skipped": 0,
            "expected_failures": 0,
            "test_cases": ["<contract test suite>"],
            "report_mode": "exit_code_fallback",
        }
    if not clean or _ZERO_TESTS_RE.search(clean):
        return None
    return {
        "tests_run": 1,
        "failed": 0,
        "skipped": 0,
        "expected_failures": 0,
        "test_cases": ["<contract test suite>"],
        "report_mode": "exit_code_fallback",
    }


NODE_EXECUTABLES = {"npm", "npx", "pnpm", "yarn", "node", "playwright", "vitest", "jest", "mocha"}
_SHELL_NODE_RE = re.compile(r"\b(?:npm|npx|pnpm|yarn|node|playwright|vitest|jest|mocha)\b", re.IGNORECASE)


def _command_executable_stem(command):
    if not isinstance(command, list) or not command or not isinstance(command[0], str):
        return ""
    name = command[0].replace("\\", "/").rsplit("/", 1)[-1].lower()
    for suffix in (".cmd", ".bat", ".exe"):
        if name.endswith(suffix):
            return name[:-len(suffix)]
    return name


def _is_node_command(command):
    stem = _command_executable_stem(command)
    if stem in NODE_EXECUTABLES:
        return True
    if stem in {"cmd", "sh", "bash"}:
        for index, arg in enumerate(command[1:], start=1):
            if arg.lower() in {"/c", "-c"} and index + 1 < len(command):
                return _SHELL_NODE_RE.search(command[index + 1]) is not None
    return False


def _read_package_json(cwd):
    pkg_path = Path(cwd) / "package.json"
    if not pkg_path.is_file():
        return None
    try:
        data = json.loads(pkg_path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return data if isinstance(data, dict) else None


def _package_has_dependencies(pkg_data):
    if not isinstance(pkg_data, dict):
        return False
    for key in ("dependencies", "devDependencies"):
        section = pkg_data.get(key)
        if isinstance(section, dict) and section:
            return True
    return False


def ensure_node_dependencies(command, cwd, env, enabled=True):
    """Install Node dependencies into cwd/node_modules when package.json declares them and node_modules is missing."""
    if not enabled or str(env.get("RAAC_AUTO_INSTALL_DEPS", "")).strip().lower() in {"0", "false", "no"}:
        return None
    if not _is_node_command(command):
        return None
    cwd_path = Path(cwd)
    pkg_data = _read_package_json(cwd_path)
    if not _package_has_dependencies(pkg_data):
        return None
    node_modules = cwd_path / "node_modules"
    try:
        if node_modules.is_dir() and any(node_modules.iterdir()):
            return None
    except OSError:
        return None

    path_env = env.get("PATH")
    pnpm_bin = shutil.which("pnpm", path=path_env)
    yarn_bin = shutil.which("yarn", path=path_env)
    npm_bin = shutil.which("npm", path=path_env)
    if (cwd_path / "pnpm-lock.yaml").is_file() and pnpm_bin:
        candidates = [[pnpm_bin, "install", "--frozen-lockfile"], [pnpm_bin, "install"]]
    elif (cwd_path / "yarn.lock").is_file() and yarn_bin:
        candidates = [[yarn_bin, "install", "--frozen-lockfile"], [yarn_bin, "install"]]
    elif npm_bin:
        if (cwd_path / "package-lock.json").is_file():
            candidates = [[npm_bin, "ci", "--no-audit", "--no-fund"], [npm_bin, "install", "--no-audit", "--no-fund"]]
        else:
            candidates = [[npm_bin, "install", "--no-audit", "--no-fund"]]
    else:
        return {"ok": False, "note": "Missing node_modules and no npm/pnpm/yarn executable found in PATH", "output": ""}

    last_output = ""
    for install_cmd in candidates:
        completed = subprocess.run(
            install_cmd,
            cwd=cwd_path,
            check=False,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
            encoding="utf-8",
            errors="replace",
            env=env,
        )
        last_output = completed.stdout or ""
        if completed.returncode == 0:
            display = " ".join([Path(install_cmd[0]).name, *install_cmd[1:]])
            return {"ok": True, "note": "Auto-installed Node dependencies via " + display, "output": last_output}
    return {"ok": False, "note": "Auto-install Node dependencies failed", "output": last_output}


def detect_js_test_runner(command, cwd):
    """Detect Playwright, Vitest, or Jest directly or via npm/pnpm/yarn scripts.

    Returns ``(runner_name, needs_dashdash)`` or ``(None, False)``.
    """
    if not isinstance(command, list) or not command or not all(isinstance(arg, str) for arg in command):
        return None, False
    stem = _command_executable_stem(command)
    args = command[1:]
    if stem == "playwright" and "test" in args:
        return "playwright", False
    if stem == "vitest":
        return "vitest", False
    if stem == "jest":
        return "jest", False
    if stem == "npx":
        non_flags = [arg for arg in args if not arg.startswith("-")]
        if non_flags:
            target = non_flags[0].lower()
            if target == "playwright" and "test" in non_flags[1:]:
                return "playwright", False
            if target == "vitest":
                return "vitest", False
            if target == "jest":
                return "jest", False
        return None, False

    if stem in {"npm", "pnpm", "yarn"}:
        script_name = None
        if args:
            first = args[0].lower()
            if first in {"test", "t", "tst"}:
                script_name = "test"
            elif first in {"run", "run-script"} and len(args) >= 2:
                script_name = args[1]
        if not script_name:
            return None, False
        pkg_data = _read_package_json(cwd)
        scripts = pkg_data.get("scripts") if isinstance(pkg_data, dict) else None
        script = scripts.get(script_name) if isinstance(scripts, dict) else None
        if not isinstance(script, str) or not script.strip():
            return None, False
        # Do not append CLI flags when the npm script chains multiple commands.
        if any(op in script for op in ("&&", "||", ";", "|")):
            return None, False
        needs_dashdash = stem == "npm"
        if re.search(r"\bplaywright\s+test\b", script):
            return "playwright", needs_dashdash
        if re.search(r"\bvitest\b", script):
            return "vitest", needs_dashdash
        if re.search(r"\bjest\b", script):
            return "jest", needs_dashdash
    return None, False


def _has_flag(command, flag_names):
    for arg in command:
        if arg in flag_names:
            return True
        for flag in flag_names:
            if flag.startswith("--") and arg.startswith(flag + "="):
                return True
    return False


def configure_js_test_report(command, cwd, env, default_report_path):
    """Attach structured report flags for Playwright/Vitest/Jest in a temporary directory outside the repo."""
    runner, needs_dashdash = detect_js_test_runner(command, cwd)
    if runner is None or not default_report_path:
        return list(command), dict(env), None, None

    cmd = list(command)
    run_env = dict(env)
    run_env.setdefault("CI", "true")

    def append_flags(flags):
        if not flags:
            return
        if needs_dashdash and "--" not in cmd:
            cmd.append("--")
        cmd.extend(flags)

    if runner == "playwright":
        report_file = Path(default_report_path)
        run_env["PLAYWRIGHT_JUNIT_OUTPUT_NAME"] = str(report_file)
        if not _has_flag(cmd, {"--reporter"}):
            append_flags(["--reporter=line,junit"])
        return cmd, run_env, report_file, "junit"

    if runner == "vitest":
        report_file = Path(default_report_path)
        flags = []
        if not _has_flag(cmd, {"--reporter"}):
            flags.append("--reporter=junit")
        if not _has_flag(cmd, {"--outputFile"}):
            flags.append("--outputFile=" + str(report_file))
        append_flags(flags)
        return cmd, run_env, report_file, "junit"

    if runner == "jest":
        report_file = Path(default_report_path).with_suffix(".jest.json")
        flags = []
        if not _has_flag(cmd, {"--json"}):
            flags.append("--json")
        if not _has_flag(cmd, {"--outputFile"}):
            flags.append("--outputFile=" + str(report_file))
        append_flags(flags)
        return cmd, run_env, report_file, "jest_json"

    return cmd, run_env, None, None


def jest_json_report(path):
    if not path.exists() or path.stat().st_size > 2097152:
        return None
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if not isinstance(data, dict) or not isinstance(data.get("testResults"), list):
        return None
    results = []
    for suite in data["testResults"]:
        if not isinstance(suite, dict):
            continue
        for case in suite.get("assertionResults") or []:
            if not isinstance(case, dict):
                continue
            name = str(case.get("fullName") or case.get("title") or "<unnamed Jest case>")
            raw_status = str(case.get("status") or "").lower()
            if raw_status == "passed":
                status = "passed"
            elif raw_status == "failed":
                status = "failed"
            else:
                status = "skipped"
            messages = case.get("failureMessages") or []
            details = "\n".join(str(msg) for msg in messages).strip()[:2000] if isinstance(messages, list) else ""
            results.append({"test": name, "status": status, "details": details})
    if not results:
        return None
    return {
        "results": results,
        "tests_run": len(results),
        "failed": sum(item["status"] == "failed" for item in results),
        "skipped": sum(item["status"] == "skipped" for item in results),
        "expected_failures": 0,
        "test_cases": [item["test"] for item in results],
    }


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
    bootstrap = None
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
        run_env = os.environ.copy()
        bootstrap = ensure_node_dependencies(
            command, cwd, run_env, enabled=config.get("auto_install_dependencies", True)
        )
        report = Path(config["default_report_path"]) if pytest else None
        report_kind = "junit" if pytest else None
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
            report_kind = "junit"
        elif not pytest and inferred_dir is not None:
            report = inferred_dir
            report_kind = "junit"
        if not pytest and report is None:
            command, run_env, report, report_kind = configure_js_test_report(
                command, cwd, run_env, config.get("default_report_path")
            )
        if report and report.is_file():
            report.unlink()
        started = time.time() - 1  # report_path là thư mục: chỉ gộp file JUnit ghi sau thời điểm này
        if pytest:
            command, _ = normalize_pytest_report(command, None)
            position = command.index("--") if "--" in command else len(command)
            command.insert(position, "--junitxml=" + str(report))
        completed = subprocess.run(command, cwd=cwd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                                   text=True, encoding="utf-8", errors="replace", env=run_env)
        exit_code, text = completed.returncode, completed.stdout
        if bootstrap and not bootstrap.get("ok"):
            prefix = "[auto-install failed: " + str(bootstrap.get("note", "")) + "]\n"
            install_out = str(bootstrap.get("output") or "").strip()
            if install_out:
                prefix += install_out[-4000:] + "\n"
            text = prefix + text
        if report_kind == "jest_json" and report:
            stats = jest_json_report(report)
        else:
            stats = (junit_directory_report(report, started) if report and report.is_dir()
                     else junit_report(report) if report else None)
        if stats is None and inferred_dir is not None and inferred_dir != report and inferred_dir.is_dir():
            stats = junit_directory_report(inferred_dir, started)
        if stats is None:
            stats = node_tap_report(text) or unittest_text_report(text)
    if not stats or stats["tests_run"] <= 0:
        # Không có báo cáo có cấu trúc: harness không đoán số test từ văn bản (mỗi runner một định dạng, regex dễ
        # khớp nhầm như "pkg@1.0.0 test"). Sự thật cứng duy nhất là exit code; Tester đọc stdout và tự báo số test
        # qua stdout_counts (role_verdicts.build_test_report). Chỉ báo lỗi khi có bằng chứng rõ: báo cáo có cấu
        # trúc ghi 0 test, hoặc lệnh exit 0 mà không in gì.
        clean = _ANSI_RE.sub("", text or "").strip()
        reason = None
        if exit_code == 0 and stats is not None:
            reason = "The structured test report lists 0 executed tests."
        elif exit_code == 0 and not clean:
            reason = "The test command exited 0 with empty output: no evidence that any test ran."
        if reason:
            report = {
                "status": "error", "tests_run": 0, "failed": 0, "skipped": 0,
                "test_cases": [], "report_mode": "raw_stdout",
                "summary": reason + "\n" + text[-14000:],
            }
        else:
            report = {
                "status": "passed" if exit_code == 0 else "failed",
                "tests_run": 1, "failed": 0 if exit_code == 0 else 1, "skipped": 0,
                "expected_failures": 0, "test_cases": [],
                "report_mode": "raw_stdout",
                "summary": text[-16000:],
            }
    else:
        skips_ok = config.get("allow_skipped_tests", True) or stats["skipped"] == stats.get("expected_failures", 0)
        passed = (exit_code == 0 and stats["failed"] == 0 and skips_ok
                  and stats["tests_run"] > stats["skipped"])
        report = {**stats, "status": "passed" if passed else "failed", "summary": text[-16000:]}
    report["command"] = command
    report["exit_code"] = exit_code
    if bootstrap and bootstrap.get("note"):
        report["bootstrap_note"] = bootstrap["note"]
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
