"""What a role sees of a test run: counts, failing tests and the output tail.

A run_tests result (and the `test_report` handed to later roles) can carry every test case, every passing result and
16k characters of runner output; each of those tokens is resent on every later call of the role. Above a small size
the role gets this view instead, with the full report kept as a read-only file it can open with read_file
(`full_report.path`), the way Cursor turns long tool output into files. Execution state, verdicts, Task Gate and the
trace keep the full report: only the model-facing copy changes.
"""

from __future__ import annotations

import json
from copy import deepcopy
from typing import Any

COMPACT_ABOVE_CHARS = 2000
MAX_FAILURES = 8
# A failure's message is at the start of its details (JUnit) and the failing assertion often at the end (pytest).
DETAIL_HEAD_CHARS = 500
DETAIL_TAIL_CHARS = 300
OUTPUT_TAIL_CHARS = 2000
EXECUTION_TAIL_CHARS = 1500
FAILING = frozenset({"failed", "error"})
# Replaced by the view's own fields below.
_VIEW_DROPPED = frozenset({"results", "test_cases", "summary", "execution"})
FULL_REPORT_NOTE = "Every result, passed test names and the full output: read_file this path."


def tail(text: Any, limit: int) -> str:
    value = str(text or "")
    return value if len(value) <= limit else "…" + value[-limit:]


def head_tail(text: Any, head: int, end: int) -> str:
    value = str(text or "")
    return value if len(value) <= head + end + 1 else value[:head] + "\n…\n" + value[-end:]


def needs_compaction(report: Any) -> bool:
    return isinstance(report, dict) and len(
        json.dumps(report, ensure_ascii=False, sort_keys=True, default=str)) > COMPACT_ABOVE_CHARS


def compact_test_report(report: dict[str, Any], full_report: dict[str, Any]) -> dict[str, Any]:
    """Counts and verdict fields as they are, up to MAX_FAILURES failing results, and the end of the output.

    The output tail stays when the run did not pass, or when the runner had no structured report (`raw_stdout`: the
    Tester reads its counts from that output)."""
    view = {key: deepcopy(value) for key, value in report.items() if key not in _VIEW_DROPPED}
    results = [item for item in report.get("results") or [] if isinstance(item, dict)]
    failing = [item for item in results if item.get("status") in FAILING]
    if failing:
        view["failed_results"] = [
            {**{key: deepcopy(value) for key, value in item.items() if key != "details"},
             "details": head_tail(item.get("details"), DETAIL_HEAD_CHARS, DETAIL_TAIL_CHARS)}
            for item in failing[:MAX_FAILURES]
        ]
        if len(failing) > MAX_FAILURES:
            view["failed_results_omitted"] = len(failing) - MAX_FAILURES
    cases = report.get("test_cases")
    if isinstance(cases, list) and cases:
        view["test_cases_count"] = len(cases)
    summary = report.get("summary")
    if summary and (report.get("status") != "passed" or report.get("report_mode") == "raw_stdout"):
        view["summary"] = tail(summary, OUTPUT_TAIL_CHARS)
    execution = report.get("execution")
    if isinstance(execution, dict) and report.get("status") == "error":
        view["execution"] = {key: execution[key] for key in ("status", "exit_code") if key in execution}
        for key in ("stdout", "stderr"):
            if execution.get(key):
                view["execution"][key] = tail(execution[key], EXECUTION_TAIL_CHARS)
    view["full_report"] = {**full_report, "note": FULL_REPORT_NOTE}
    return view
