"""Was the repo map used, and did it save exploration? One workspace's MAS runs.

For every role activation: whether it read `repo_map.txt`, which source files it opened afterwards (read_file,
outline, read_symbol) without editing them, whether each was listed in the map it read, whether a ranged read started
at a line range the map showed, and how many tokens the map added (its size x later calls of that activation).

Usage: python -X utf8 scripts/analysis/repo_map_usefulness.py <workspace>
"""
from __future__ import annotations

import collections
import json
import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
SOURCE = re.compile(r"\.(java|tsx?|jsx?|mjs|cjs|py)$")
FILE_LINE = re.compile(r"^(\S[^ ]*\.\w+)(?:\s|$)")
RANGE = re.compile(r"^\s+(\d+)-(\d+) ")


def runs_of(workspace: Path) -> list[tuple[str, str]]:
    state = json.loads((workspace / ".raac/orchestration/state.json").read_text(encoding="utf-8"))
    out = []
    for tid, task in state["tasks"].items():
        for item in task.get("attempts") or []:
            rid = item.get("mas_run_id") if isinstance(item, dict) else item
            if rid and (ROOT / "results" / rid / "llm.jsonl").is_file():
                out.append((tid, rid))
    return out


def parse_map(text: str) -> dict[str, set[int]]:
    files: dict[str, set[int]] = {}
    current = None
    for line in text.splitlines()[1:]:
        m = FILE_LINE.match(line)
        if m and not line.startswith(" "):
            current = m.group(1); files[current] = set(); continue
        r = RANGE.match(line)
        if r and current:
            files[current].add(int(r.group(1)))
    return files


def analyse(workspace: Path):
    acts = []
    refresh = collections.Counter()
    for tid, rid in runs_of(workspace):
        by_act: dict[str, dict] = {}
        pending: dict[str, dict] = {}
        for raw in (ROOT / "results" / rid / "llm.jsonl").open(encoding="utf-8"):
            e = json.loads(raw)
            ev = e.get("event")
            if ev == "repo_map_refreshed":
                refresh["events"] += 1; refresh["changed"] += bool(e.get("changed"))
            aid = e.get("agent_call_id")
            if not aid:
                continue
            a = by_act.setdefault(aid, {"task": tid, "run": rid, "role": e.get("agent_id"), "map": None,
                                         "map_chars": 0, "calls_after_map": 0, "calls": 0, "prompt": 0,
                                         "reads": [], "edited": set(), "explore": collections.Counter()})
            if ev == "llm_call":
                a["calls"] += 1; a["prompt"] += (e.get("usage") or {}).get("prompt_tokens", 0)
                if a["map"] is not None:
                    a["calls_after_map"] += 1
            elif ev == "tool_call_started":
                pending[e.get("tool_call_id") or str(e.get("sequence"))] = e
                name, args = e.get("tool_name"), e.get("arguments") or {}
                if name in ("list_files", "search_repo"):
                    a["explore"][name] += 1
                if name in ("edit_file", "replace_text", "delete_file"):
                    a["edited"].add(str(args.get("path")))
            elif ev == "tool_call_completed":
                name = e.get("tool_name")
                start = pending.pop(e.get("tool_call_id") or "", None)
                args = (start or {}).get("arguments") or e.get("arguments") or {}
                path = str(args.get("path") or "")
                result = (e.get("observation") or {}).get("result") or {}
                if name == "read_file" and path.endswith("repo_map.txt"):
                    a["map"] = parse_map(result.get("content") or ""); a["map_chars"] = len(result.get("content") or "")
                    continue
                if name in ("read_file", "outline", "read_symbol") and SOURCE.search(path) and not path.startswith(".raac"):
                    s = args.get("start_line")
                    ranged = name == "read_file" and ((s and s != 1) or args.get("end_line"))
                    a["reads"].append({"tool": name, "path": path, "start": s if ranged else None,
                                       "after_map": a["map"] is not None, "map": a["map"]})
        acts.extend(by_act.values())
    return acts, refresh


def report(workspace: Path) -> None:
    acts, refresh = analyse(workspace)
    roles = ("analyst", "planner", "coder", "tester", "reviewer")
    print(f"# {workspace.name}: {len(acts)} activations, repo_map_refreshed events {refresh['events']} "
          f"(content changed {refresh['changed']})")
    print(f"{'role':9} {'acts':>4} {'read map':>8} | after map: {'reads':>5} {'in map':>6} {'hit%':>5} "
          f"{'whole-in-map':>12} {'range@map':>9} | explore/act map vs no-map | map tokens")
    total = collections.Counter()
    for role in roles:
        rs = [a for a in acts if a["role"] == role]
        if not rs:
            continue
        with_map = [a for a in rs if a["map"] is not None]
        c = collections.Counter()
        for a in with_map:
            for r in a["reads"]:
                if not r["after_map"] or r["path"] in a["edited"]:
                    continue
                c["reads"] += 1
                if r["path"] in r["map"]:
                    c["in_map"] += 1
                    if r["tool"] == "read_file" and r["start"] is None:
                        c["whole_in_map"] += 1
                    if r["start"] is not None and any(abs(r["start"] - x) <= 2 for x in r["map"][r["path"]]):
                        c["range_at_map"] += 1
            c["map_tokens"] += a["map_chars"] / 3.5 * max(a["calls_after_map"], 1)
        def explore(group):
            return (sum(sum(a["explore"].values()) + sum(1 for r in a["reads"] if r["path"] not in a["edited"])
                        for a in group) / len(group)) if group else float("nan")
        no_map = [a for a in rs if a["map"] is None]
        hit = 100 * c["in_map"] / c["reads"] if c["reads"] else 0
        print(f"{role:9} {len(rs):4} {len(with_map):8} | {c['reads']:16} {c['in_map']:6} {hit:4.0f}% "
              f"{c['whole_in_map']:12} {c['range_at_map']:9} | {explore(with_map):5.1f} vs {explore(no_map):5.1f} "
              f"(n={len(no_map)}) | {c['map_tokens'] / 1000:6.0f}k")
        total.update(c)
    prompt = sum(a["prompt"] for a in acts)
    print(f"total prompt {prompt / 1e6:.2f}M, map carried ~{total['map_tokens'] / 1e6:.2f}M "
          f"({100 * total['map_tokens'] / max(prompt, 1):.1f}%), hit {total['in_map']}/{total['reads']}, "
          f"ranged reads at a map line {total['range_at_map']}, whole reads of mapped files {total['whole_in_map']}")


if __name__ == "__main__":
    for arg in sys.argv[1:]:
        report(Path(arg))
