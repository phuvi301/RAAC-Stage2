"""Offline estimate: what whole-file read_file calls would cost as outline (+ read_symbol) instead.

Usage: python -I -X utf8 scripts/analysis/outline_savings.py <results_dir> <project_name> > out.json
(run from the repository root with PYTHONPATH=src, or after `pip install -e .`)

Replays every successful whole-file `read_file` (no line range) of a TS/JS/Python file in the project's runs, using
the content recorded in the log at read time. A read's cost is its tokens times the number of model calls of the same
role activation that carried it (the call right after the read and every later one). Tokens per character come from
the run's own calls (prompt_tokens / request characters).

Scenarios (each read is replaced only when that activation never edits the file):
- outline_only: the read becomes `outline`.
- outline_plus_symbol: `outline` plus one `read_symbol` of the file's median top-level symbol.
- unused_only: like outline_only, but only for reads whose path the run never edits and the reading role never
  mentions in its output (the "unused" class of read_usefulness.py): a lower bound.
"""
import collections
import glob
import json
import os
import statistics
import sys

from raac.harness.layer3_execution.tools import code_outline


def norm(p):
    return (p or "").replace("\\", "/").lstrip("./")


def main(results, project):
    out = collections.Counter()
    by_role = collections.defaultdict(collections.Counter)
    by_file = collections.Counter()
    for f in sorted(glob.glob(os.path.join(results, "*", "llm.jsonl"))):
        events, keep = [], None
        with open(f, encoding="utf-8") as fh:
            for line in fh:
                try:
                    e = json.loads(line)
                except ValueError:
                    continue
                if e.get("event") == "run_started":
                    keep = os.path.basename(((e.get("workspace") or {}).get("project_dir") or "").rstrip("\\/")) == project
                    if not keep:
                        break
                if e.get("event") in ("llm_output_delta", "llm_tool_call_delta", "checkpoint_timing"):
                    continue
                e.pop("provenance", None)
                events.append(e)
        if not keep:
            continue
        calls = collections.defaultdict(list)  # agent_call -> [turn]
        ratio_num = ratio_den = 0
        req_chars = {}
        edited_by = collections.defaultdict(set)  # agent_call -> paths
        edited_run = set()
        outputs = {}
        args = {}
        for e in events:
            ev = e.get("event")
            if ev == "llm_request" and isinstance(e.get("request"), dict):
                req_chars[e.get("llm_call_id")] = len(json.dumps(e["request"], ensure_ascii=False))
            elif ev == "llm_call" and e.get("usage"):
                calls[e.get("agent_call_id")].append(e.get("turn") or 0)
                chars = req_chars.get(e.get("llm_call_id"))
                if chars:
                    ratio_num += e["usage"].get("prompt_tokens") or 0
                    ratio_den += chars
            elif ev == "tool_call_started":
                a = e.get("arguments") or {}
                args[e.get("tool_call_id")] = a
                if e.get("tool_name") in ("edit_file", "replace_text", "delete_file"):
                    edited_by[e.get("agent_call_id")].add(norm(a.get("path")))
                    edited_run.add(norm(a.get("path")))
            elif ev == "agent_completed":
                outputs[e.get("agent_call_id")] = json.dumps(e.get("output"), ensure_ascii=False)
        tpc = ratio_num / ratio_den if ratio_den else 0.33
        for e in events:
            if e.get("event") != "tool_call_completed" or e.get("tool_name") != "read_file":
                continue
            obs = e.get("observation") or {}
            res = obs.get("result") or {}
            a = args.get(e.get("tool_call_id"), {})
            path = norm(res.get("path"))
            if not obs.get("ok") or path.startswith("raac/") or res.get("truncated"):
                continue
            if a.get("start_line") not in (None, 1) or a.get("end_line") is not None:
                out["range_reads"] += 1
                continue
            text = res.get("content") or ""
            if code_outline.language_of(path) is None or not text:
                out["unsupported_reads"] += 1
                continue
            act, role = e.get("agent_call_id"), e.get("agent_id")
            carried = sum(1 for t in calls.get(act, []) if t > (e.get("turn") or 0))
            if carried == 0:
                continue
            full = len(json.dumps(obs, ensure_ascii=False))
            out["whole_reads"] += 1
            out["whole_tokens"] += full * tpc * carried
            if path in edited_by[act]:
                out["edited_by_reader_tokens"] += full * tpc * carried
                continue
            try:
                symbols, _, _ = code_outline.parse(path, text)
                outline_chars = len(json.dumps({"ok": True, "result": code_outline.outline(path, text)},
                                               ensure_ascii=False))
            except code_outline.OutlineUnavailable:
                out["parse_failed"] += 1
                continue
            lines = text.splitlines(keepends=True)
            sizes = [len("".join(lines[s.start - 1:s.end])) for s in symbols] or [0]
            symbol_chars = statistics.median(sizes) + 120
            base = full * tpc * carried
            o1 = outline_chars * tpc * carried
            o2 = (outline_chars + symbol_chars) * tpc * carried
            out["replaceable_reads"] += 1
            out["replaceable_tokens"] += base
            out["outline_only_tokens"] += o1
            out["outline_plus_symbol_tokens"] += min(o2, base)
            by_role[role]["replaceable_tokens"] += base
            by_role[role]["outline_plus_symbol_tokens"] += min(o2, base)
            by_file[path] += base - min(o2, base)
            unused = path not in edited_run and os.path.basename(path) not in outputs.get(act, "")
            if unused:
                out["unused_reads"] += 1
                out["unused_tokens"] += base
                out["unused_outline_tokens"] += o1
    result = {k: round(v) for k, v in out.items()}
    result["by_role"] = {r: {k: round(v) for k, v in c.items()} for r, c in by_role.items()}
    result["top_files_saved"] = [[p, round(v)] for p, v in by_file.most_common(12)]
    return result


if __name__ == "__main__":
    print(json.dumps(main(sys.argv[1], sys.argv[2]), ensure_ascii=False, indent=1))
