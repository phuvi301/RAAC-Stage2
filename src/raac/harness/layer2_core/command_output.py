"""Conservative command stdout/stderr filtering and bounded clipping on model-bound copies only."""

import json
import re
from collections import Counter
from copy import deepcopy

ANSI = re.compile(r"\x1b\[[0-?]*[ -/]*[@-~]")
PROGRESS = re.compile(r"[.s]+(?:\s+\[\s*\d+%\])?")
_MAVEN_NOISE = re.compile(
    r"^(?:\[INFO\]\s+(?:Download(?:ing|ed) from |Progress \(\d+\):)|Progress \(\d+\):)"
)
_JVM_MOCKITO_NOISE = re.compile(
    r"^(?:Mockito is currently self-attaching\b"
    r"|OpenJDK 64-Bit Server VM warning: Sharing is only supported\b"
    r"|WARNING: A Java agent has been loaded dynamically\b"
    r"|WARNING: If a serviceability tool is in use, please run with -XX:\+EnableDynamicAgentLoading\b"
    r"|WARNING: If a serviceability tool is not in use, please run with -Djdk\.instrument\.traceUsage\b"
    r"|WARNING: Dynamic loading of agents will be disallowed by default\b)"
)
_SPRING_BANNER = re.compile(
    r"^(?::: Spring Boot ::|\.\s+____\s+_\s+__ _ _|/\\\\ / ___'_|\( \( \)\\___|"
    r"\\\\/\s+___\)|'\s+\|____\||=+\|_\|=+)"
)
_SPRING_INFO = re.compile(
    r"^\d{4}-\d{2}-\d{2}[T ]\d{2}:\d{2}:\d{2}(?:\.\d+)?(?:Z|[+-]\d{2}:?\d{2})?\s+INFO\s+\d+\s+---"
)
_DIAGNOSTIC_LINE = re.compile(
    r"(?:ERROR|FAIL(?:ED|URE)?|Exception|Traceback|AssertionError|Caused by:|Tests run:|BUILD (?:FAILURE|SUCCESS)|ERR!|✗|×|\[ERROR\]|Test Files\s+\d+|Tests\s+\d+)"
)


def _command_kind(argv) -> str:
    if not isinstance(argv, list) or not argv or not all(isinstance(part, str) for part in argv):
        return "other"
    joined = " ".join(argv).lower()
    executable = argv[0].replace("\\", "/").rsplit("/", 1)[-1].lower()
    if executable in {"pytest", "pytest.exe"} or (
        re.fullmatch(r"python(?:\d+(?:\.\d+)*)?(?:\.exe)?", executable)
        and argv[1:3] == ["-m", "pytest"]
    ):
        return "pytest"
    if executable in {"mvn", "mvn.cmd", "mvnw", "mvnw.cmd"} or re.search(r"\bmvnw?(?:\.cmd)?\b", joined):
        return "maven"
    if executable in {"npm", "npm.cmd", "npx", "npx.cmd", "pnpm", "pnpm.cmd", "vitest", "jest"} or re.search(
        r"\b(?:vitest|jest|npm(?:\.cmd)?\s+(?:run\s+)?test)\b", joined
    ):
        return "js_test"
    return "other"


def _strip_maven_noise(text: str) -> str:
    clean = ANSI.sub("", text)
    lines = clean.splitlines(keepends=True)
    output: list[str] = []
    skipped = 0
    for line in lines:
        if _MAVEN_NOISE.match(line.strip()):
            skipped += 1
            continue
        if skipped:
            output.append(f"[... {skipped} Maven download/progress lines omitted ...]\n")
            skipped = 0
        output.append(line)
    if skipped:
        output.append(f"[... {skipped} Maven download/progress lines omitted ...]\n")
    return "".join(output)


def strip_spring_boot_noise(text: str) -> tuple[str, bool]:
    """Lọc banner Spring Boot, log INFO Hibernate/Hikari/Tomcat/Testcontainers, cảnh báo Mockito/JVM và Maven download."""
    if not isinstance(text, str):
        return text, False
    clean = ANSI.sub("", text)
    lines = clean.splitlines(keepends=True)
    output: list[str] = []
    skipped = 0
    in_spring_info = False
    removed_any = clean != text
    for line in lines:
        stripped = line.strip()
        is_noise = False
        if _JVM_MOCKITO_NOISE.match(stripped) or _MAVEN_NOISE.match(stripped) or _SPRING_BANNER.match(stripped):
            is_noise = True
            in_spring_info = False
        elif _SPRING_INFO.match(stripped) and not _DIAGNOSTIC_LINE.search(stripped):
            is_noise = True
            in_spring_info = True
        elif in_spring_info and line.startswith("\t") and not _DIAGNOSTIC_LINE.search(stripped):
            is_noise = True
        else:
            in_spring_info = False
        if is_noise:
            skipped += 1
            removed_any = True
            continue
        if skipped:
            output.append(f"[... {skipped} Spring Boot/Maven INFO lines omitted ...]\n")
            skipped = 0
        output.append(line)
    if skipped:
        output.append(f"[... {skipped} Spring Boot/Maven INFO lines omitted ...]\n")
    result = "".join(output)
    return (result, True) if removed_any else (text, False)


def _compact_json_len(value) -> int:
    return len(json.dumps(value, ensure_ascii=False, separators=(",", ":"), sort_keys=True))


def _clip_detail(text: str, limit: int) -> str:
    if not isinstance(text, str) or len(text) <= limit:
        return text
    marker = "\n[... shortened; inspect observation_ref via read_tool_result ...]\n"
    if limit <= len(marker) + 20:
        return text[:limit]
    avail = limit - len(marker)
    head = avail * 2 // 3
    tail = avail - head
    return text[:head] + marker + (text[-tail:] if tail else "")


def compact_test_observation(observation, limit: int = 8000):
    """Nén kết quả `run_tests` gửi cho model mà KHÔNG sửa bản gốc lưu trong `observation_ref`:

    - Giữ nguyên đủ mọi bộ đếm (`tests_run`, `failed`, `skipped`, `expected_failures`, `status`, `exit_code`, `observation_ref`).
    - Giữ **mọi** ca `failed`/`error` (không làm rơi ca lỗi nào).
    - Rút gọn danh sách ca `passed`/`skipped` dài và `test_cases`.
    - Lọc log Spring Boot/Hibernate/Hikari/Maven/Mockito khỏi `summary` & `execution.stderr`, bỏ `execution.stdout` trùng lặp.
    """
    if not isinstance(observation, dict) or not observation.get("ok"):
        return observation
    data = observation.get("result")
    if not isinstance(data, dict):
        return observation

    obs_ref = data.get("observation_ref")
    raw_len = _compact_json_len(observation)
    updated = deepcopy(data)
    changed = False
    spring_filtered = False

    # 1) Gỡ execution.stdout trùng lặp (chứa bản JSON RAAC_TEST_REPORT thứ hai) và lọc/cắt execution.stderr.
    execution = updated.get("execution")
    if isinstance(execution, dict):
        if execution.get("stdout"):
            execution.pop("stdout", None)
            changed = True
        if isinstance(execution.get("stderr"), str) and execution["stderr"]:
            cleaned_err, err_filtered = strip_spring_boot_noise(execution["stderr"])
            spring_filtered |= err_filtered
            err_limit = min(1200, max(300, limit // 6))
            if len(cleaned_err) > err_limit:
                cleaned_err, _ = clip_command_output_text(cleaned_err, err_limit, observation_ref=obs_ref)
            if cleaned_err != execution["stderr"]:
                execution["stderr"] = cleaned_err
                changed = True

    # 2) Lọc log Spring Boot / Maven / Mockito trong summary ngay cả khi tổng dung lượng chưa vượt limit.
    summary_raw = updated.get("summary")
    cleaned_summary = summary_raw
    if isinstance(summary_raw, str) and summary_raw:
        cleaned_summary, sum_filtered = strip_spring_boot_noise(summary_raw)
        if sum_filtered:
            spring_filtered = True
            updated["summary"] = cleaned_summary
            changed = True

    # 3) Giữ MỌI ca failed/error; rút gọn danh sách ca passed/skipped khi dài hoặc tổng payload vượt limit.
    raw_cases = updated.get("results") if isinstance(updated.get("results"), list) else None
    failed_names: list[str] = []
    passed_omitted = 0
    status_counts: dict[str, int] = {}
    total_case_results = len(raw_cases) if raw_cases is not None else 0
    observed_failures = 0
    if raw_cases is not None:
        failed_cases = [
            item for item in raw_cases
            if isinstance(item, dict) and item.get("status") in {"failed", "error"}
        ]
        other_cases = [
            item for item in raw_cases
            if isinstance(item, dict) and item.get("status") not in {"failed", "error"}
        ]
        failed_names = [str(item.get("test", "")) for item in failed_cases if item.get("test")]
        observed_failures = len(failed_cases)
        status_counts = dict(Counter(item.get("status", "unknown") for item in raw_cases if isinstance(item, dict)))

        max_passed_keep = 5 if failed_cases else 8
        needs_results_compact = (
            len(other_cases) > max_passed_keep
            or any(len(str(item.get("details", ""))) > 240 for item in other_cases)
            or raw_len > limit
        )
        if needs_results_compact:
            # Bảo đảm mọi ca failed/error đều được giữ lại (chỉ co ngắn details nếu có quá nhiều lỗi).
            detail_budget = 800
            if failed_cases:
                detail_budget = max(160, min(800, max(1200, limit // 2) // len(failed_cases)))
            kept_failed = []
            for item in failed_cases:
                cleaned_det, det_filtered = strip_spring_boot_noise(str(item.get("details", "")))
                spring_filtered |= det_filtered
                kept_failed.append({
                    **item,
                    "test": _clip_detail(str(item.get("test", "")), 260),
                    "details": _clip_detail(cleaned_det, detail_budget),
                })
            kept_other = [
                {
                    "test": _clip_detail(str(item.get("test", "")), 200),
                    "status": item.get("status", "passed"),
                }
                for item in other_cases[:max_passed_keep]
            ]
            passed_omitted = max(0, len(other_cases) - len(kept_other))
            updated["results"] = [*kept_failed, *kept_other]
            changed = True

    # 4) Rút gọn test_cases: ưu tiên giữ mọi tên test failed/error + tối đa 8 tên test passed.
    tc_total = 0
    tc_omitted = 0
    if isinstance(updated.get("test_cases"), list):
        orig_tc = updated["test_cases"]
        tc_total = len(orig_tc)
        if tc_total > 12 or raw_len > limit:
            seen_tc: set[str] = set()
            kept_tc: list[str] = []
            for name in failed_names:
                if name not in seen_tc:
                    seen_tc.add(name)
                    kept_tc.append(_clip_detail(name, 260))
            passed_added = 0
            for name in orig_tc:
                name_str = str(name)
                if name_str in seen_tc:
                    continue
                if passed_added >= 8:
                    break
                seen_tc.add(name_str)
                kept_tc.append(_clip_detail(name_str, 200))
                passed_added += 1
            tc_omitted = max(0, tc_total - len(kept_tc))
            if tc_omitted > 0:
                updated["test_cases"] = kept_tc
                changed = True

    # 5) Cắt summary theo phần ngân sách còn lại (giữ đầu, dòng lỗi/chẩn đoán, đuôi và observation_ref).
    if isinstance(cleaned_summary, str) and cleaned_summary:
        without_summary = {k: v for k, v in updated.items() if k != "summary"}
        overhead = _compact_json_len({"ok": True, "result": without_summary})
        summary_budget = max(400, min(3200, limit - overhead - 260))
        if len(cleaned_summary) > summary_budget:
            clipped_sum, was_clipped = clip_command_output_text(
                cleaned_summary, summary_budget, observation_ref=obs_ref
            )
            if was_clipped:
                updated["summary"] = clipped_sum
                changed = True

    if not changed:
        return observation

    # Gắn report_context để model biết chính xác phần nào đã nén và cách tra bản đầy đủ qua observation_ref.
    ctx = dict(updated.get("report_context") or {})
    if raw_cases is not None:
        ctx["total_case_results"] = total_case_results
        ctx["observed_failure_results"] = observed_failures
        ctx["result_status_counts"] = status_counts
        if passed_omitted:
            ctx["passed_cases_omitted"] = passed_omitted
    if tc_omitted:
        ctx["test_cases_total"] = tc_total
        ctx["test_cases_omitted"] = tc_omitted
    if spring_filtered:
        ctx["spring_boot_logs_filtered"] = True
    ref_msg = (
        f"Full report is stored in observation_ref={obs_ref}; inspect via read_tool_result."
        if obs_ref
        else "Full report stays in the run audit."
    )
    ctx["note"] = (
        "All counts and every failed/error case are retained; passed cases and verbose logs were compacted. "
        + ref_msg
    )
    updated["report_context"] = ctx
    return {**observation, "result": updated}


def clip_command_output_text(text: str, limit: int, *, observation_ref: str | None = None) -> tuple[str, bool]:
    """Cắt cứng stdout/stderr dài cho model: giữ đầu, dòng lỗi/chẩn đoán quan trọng ở giữa và phần cuối."""
    if not isinstance(text, str):
        return text, False
    cleaned = ANSI.sub("", text)
    if len(cleaned) <= limit:
        return cleaned, cleaned != text
    ref_hint = (
        f" Full output saved in observation_ref={observation_ref}; use read_tool_result to inspect."
        if observation_ref
        else " Full output stays in the run audit."
    )
    if limit < 400:
        marker = "\n[... clipped ...]\n"
        avail = max(0, limit - len(marker))
        head = avail // 3
        tail = avail - head
        return cleaned[:head] + marker + (cleaned[-tail:] if tail else ""), True

    head_len = min(1200, max(250, limit // 6))
    tail_len = min(3600, max(500, limit // 2))
    middle_raw = cleaned[head_len: len(cleaned) - tail_len] if len(cleaned) > head_len + tail_len else ""
    diag_budget = max(0, limit - head_len - tail_len - 260)
    diag_lines: list[str] = []
    diag_used = 0
    if middle_raw and diag_budget >= 160:
        seen_diag: set[str] = set()
        for line in middle_raw.splitlines():
            stripped = line.strip()
            if not stripped or not _DIAGNOSTIC_LINE.search(stripped):
                continue
            clipped_line = line[:300]
            if clipped_line in seen_diag:
                continue
            need = len(clipped_line) + 1
            if diag_used + need > diag_budget:
                break
            seen_diag.add(clipped_line)
            diag_lines.append(clipped_line)
            diag_used += need

    omitted = max(0, len(cleaned) - head_len - tail_len - diag_used)
    if diag_lines:
        middle_block = (
            f"\n[... {omitted} chars omitted; extracted {len(diag_lines)} key diagnostic lines.{ref_hint} ...]\n"
            + "\n".join(diag_lines)
            + "\n[... tail of output ...]\n"
        )
    else:
        middle_block = f"\n[... {omitted} chars omitted.{ref_hint} ...]\n"

    # Bảo đảm tổng độ dài không vượt quá `limit`.
    overflow = (head_len + len(middle_block) + tail_len) - limit
    if overflow > 0:
        shrink_tail = min(overflow, max(0, tail_len - 300))
        tail_len -= shrink_tail
        overflow -= shrink_tail
        if overflow > 0:
            head_len = max(120, head_len - overflow)
    result = cleaned[:head_len] + middle_block + (cleaned[-tail_len:] if tail_len else "")
    if len(result) > limit:
        result = result[:limit]
    return result, True


def compact_command_observation(observation, name: str, limit: int):
    """Giới hạn cứng stdout/stderr của run_command/run_commands gửi cho LLM; giữ nguyên observation_ref & metadata."""
    if not isinstance(observation, dict) or not observation.get("ok"):
        return observation
    data = observation.get("result")
    if not isinstance(data, dict):
        return observation
    if name == "run_commands" and isinstance(data.get("results"), list):
        items = data["results"]
        if not items:
            return observation
        per_item = max(1200, (limit - 400) // len(items))
        changed = False
        new_items = []
        for item in items:
            child_obs = item.get("observation")
            compacted = compact_command_observation(child_obs, "run_command", per_item)
            if compacted is not child_obs:
                changed = True
                new_items.append({**item, "observation": compacted})
            else:
                new_items.append(item)
        if not changed:
            return observation
        return {**observation, "result": {**data, "results": new_items}}
    if name != "run_command":
        return observation

    kind = _command_kind(data.get("command"))
    obs_ref = data.get("observation_ref")
    stdout = data.get("stdout")
    stderr = data.get("stderr")
    out_raw_len = len(stdout) if isinstance(stdout, str) else 0
    err_raw_len = len(stderr) if isinstance(stderr, str) else 0

    new_stdout = _strip_maven_noise(stdout) if (kind == "maven" and isinstance(stdout, str)) else stdout
    new_stderr = _strip_maven_noise(stderr) if (kind == "maven" and isinstance(stderr, str)) else stderr
    if kind == "js_test":
        if isinstance(new_stdout, str):
            new_stdout = ANSI.sub("", new_stdout)
        if isinstance(new_stderr, str):
            new_stderr = ANSI.sub("", new_stderr)

    # Phân bổ ngân sách giữa stdout và stderr sao cho tổng không vượt quá `limit`.
    has_out = isinstance(new_stdout, str) and len(new_stdout) > 0
    has_err = isinstance(new_stderr, str) and len(new_stderr) > 0
    if has_out and has_err:
        err_limit = min(len(new_stderr), max(1000, limit // 3))
        out_limit = max(1000, limit - err_limit)
    else:
        out_limit = limit
        err_limit = limit

    clipped = False
    if isinstance(new_stdout, str) and len(new_stdout) > out_limit:
        new_stdout, c_out = clip_command_output_text(new_stdout, out_limit, observation_ref=obs_ref)
        clipped |= c_out
    if isinstance(new_stderr, str) and len(new_stderr) > err_limit:
        new_stderr, c_err = clip_command_output_text(new_stderr, err_limit, observation_ref=obs_ref)
        clipped |= c_err

    if new_stdout == stdout and new_stderr == stderr and not clipped:
        return observation
    updated = {**data}
    if isinstance(stdout, str):
        updated["stdout"] = new_stdout
        if clipped or len(new_stdout) < out_raw_len:
            updated["stdout_total_chars"] = out_raw_len
    if isinstance(stderr, str):
        updated["stderr"] = new_stderr
        if clipped or len(new_stderr) < err_raw_len:
            updated["stderr_total_chars"] = err_raw_len
    if clipped:
        updated["output_clipped"] = True
    return {**observation, "result": updated}


def filter_observation(observation, name):
    result = deepcopy(observation)
    if not isinstance(result, dict) or not result.get("ok"):
        return result
    data = result.get("result", {})
    if name == "run_commands":
        for item in data.get("results", []):
            item["observation"] = filter_observation(item.get("observation"), "run_command")
        return result
    if name != "run_command" or data.get("status") != "completed":
        return result
    kind = _command_kind(data.get("command"))
    if kind == "maven":
        for stream in ("stdout", "stderr"):
            if isinstance(data.get(stream), str):
                stripped = _strip_maven_noise(data[stream])
                if len(stripped) < len(data[stream]):
                    data[stream] = stripped
        return result
    if kind == "js_test":
        for stream in ("stdout", "stderr"):
            if isinstance(data.get(stream), str):
                clean = ANSI.sub("", data[stream])
                if len(clean) < len(data[stream]):
                    data[stream] = clean
        return result
    if data.get("exit_code") != 0 or kind != "pytest":
        return result
    text = data.get("stdout")
    if not isinstance(text, str) or data.get("stderr"):
        return result
    if any(marker in text for marker in ("Traceback", "traceback", "diff --git", "@@ ", "FAILED", "ERROR", "+++ ", "--- ")):
        return result
    clean = ANSI.sub("", text)
    if re.search(r"(?im)traceback|\b(?:failed|error)\b|^\s*(?:def |async def |class |from \S+ import |import |#include|function |public |const |let |var )", clean):
        return result
    lines, index = clean.splitlines(keepends=True), 0
    output = []
    while index < len(lines):
        line = lines[index]
        end = index + 1
        if not line.strip() or PROGRESS.fullmatch(line.strip()):
            while end < len(lines) and lines[end] == line:
                end += 1
        output.append(line)
        if end - index > 1:
            kind_label = "progress" if line.strip() else "blank"
            output.append(f"[previous {kind_label} line repeated {end - index - 1} more times]\n")
        index = end
    filtered = "".join(output)
    if len(filtered) < len(text):
        data["stdout"] = filtered
    return result


def filter_messages(messages):
    result, names = deepcopy(messages), {}
    for message in result:
        for call in message.get("tool_calls", []):
            names[call["id"]] = call.get("function", {}).get("name")
        if message.get("role") != "tool":
            continue
        try:
            observation = json.loads(message.get("content", ""))
        except (ValueError, TypeError):
            continue
        filtered = filter_observation(observation, names.get(message.get("tool_call_id")))
        if filtered != observation:
            message["content"] = json.dumps(filtered, ensure_ascii=False, separators=(",", ":"), sort_keys=True)
    return result
