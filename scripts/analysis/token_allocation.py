"""Token allocation, usefulness and waste for RAAC MAS runs (reads results/*/llm.jsonl).

Usage: python -I scripts/analysis/token_allocation.py <results_dir> <project_name> [<project_name> ...] > out.json
Each llm_call's real prompt_tokens is split over the parts of its request in proportion to their characters.
"""
import collections
import glob
import json
import os
import sys

C = collections.Counter


def parts_of(request):
    """chars per category for one request."""
    out = C()
    msgs = request.get("messages") or []
    out["tool_schemas"] += len(json.dumps(request.get("tools") or [], ensure_ascii=False))
    names, args_of = {}, {}
    for m in msgs:
        for tc in m.get("tool_calls") or []:
            names[tc["id"]] = tc["function"]["name"]
            try:
                args_of[tc["id"]] = json.loads(tc["function"]["arguments"] or "{}")
            except ValueError:
                args_of[tc["id"]] = {}
    seen_reads = {}  # path -> list of contents already in this request
    for i, m in enumerate(msgs):
        role, content = m.get("role"), m.get("content") or ""
        if isinstance(content, list):
            content = json.dumps(content, ensure_ascii=False)
        if role == "system":
            out["system"] += len(content)
        elif role == "user" and i == 1:
            try:
                task = json.loads(content)
            except ValueError:
                out["task:other"] += len(content)
                continue
            for k, v in task.items():
                size = len(json.dumps(v, ensure_ascii=False))
                if k == "artifacts" and isinstance(v, dict):
                    for ak, av in v.items():
                        out["artifact:" + ak] += len(json.dumps(av, ensure_ascii=False))
                else:
                    out["task:" + k] += size
        elif role == "user":
            out["user:later" if not content.startswith("[Context summary]") else "summary"] += len(content)
        elif role == "assistant":
            out["assistant:text"] += len(content)
            for tc in m.get("tool_calls") or []:
                out["assistant:call:" + tc["function"]["name"]] += len(tc["function"]["arguments"] or "")
        elif role == "tool":
            tool = names.get(m.get("tool_call_id"), "?")
            size = len(content)
            try:
                obs = json.loads(content)
            except ValueError:
                obs = {}
            if not obs.get("ok", True):
                out["tool_failed:" + tool] += size
                continue
            if tool == "read_file":
                res = obs.get("result") or {}
                path = (res.get("path") or "").replace("\\", "/")
                text = res.get("content") or ""
                earlier = seen_reads.setdefault(path, [])
                if text and any(text in prev for prev in earlier):
                    out["tool_dup:read_file"] += size
                else:
                    kind = "context_file" if path.startswith(".raac/context") else "repo"
                    out[f"tool:read_file:{kind}"] += size
                earlier.append(text)
            else:
                out["tool:" + tool] += size
    return out


def analyse(results, projects):
    runs = []
    for f in sorted(glob.glob(os.path.join(results, "*", "llm.jsonl"))):
        events = []
        project = None
        with open(f, encoding="utf-8") as fh:
            for line in fh:
                try:
                    e = json.loads(line)
                except ValueError:
                    continue
                if e.get("event") == "run_started":
                    project = os.path.basename(((e.get("workspace") or {}).get("project_dir") or "").rstrip("\\/"))
                    if project not in projects:
                        break
                events.append(e)
        if project in projects:
            runs.append((f, project, events))

    agg = collections.defaultdict(C)  # key -> counter of tokens
    calls_info = []
    totals = collections.defaultdict(C)
    for f, project, events in runs:
        run_id = os.path.basename(os.path.dirname(f))
        req = {}
        status = None
        invalid_turns = set()
        for e in events:
            ev = e.get("event")
            if ev == "llm_request" and isinstance(e.get("request"), dict):
                req[e["llm_call_id"]] = e
            elif ev == "run_completed":
                status = (e.get("status"), e.get("stop_reason"))
            elif ev == "output_invalid":
                invalid_turns.add((e.get("agent_call_id"), e.get("turn")))
        task_id = next((e.get("task_id") for e in events if e.get("task_id")), None)
        for e in events:
            if e.get("event") != "llm_call" or not e.get("usage"):
                continue
            u = e["usage"]
            pt, ct = u.get("prompt_tokens") or 0, u.get("completion_tokens") or 0
            r = req.get(e.get("llm_call_id"))
            parts = parts_of(r["request"]) if r else C({"unknown": 1})
            total_chars = sum(parts.values()) or 1
            role = e.get("agent_id")
            rnd = e.get("round") or 0
            model = (e.get("model_settings") or {}).get("model")
            after_invalid = any((e.get("agent_call_id"), t) in invalid_turns for t in range(0, (e.get("turn") or 0)))
            info = dict(run=run_id, project=project, task=task_id, role=role, round=rnd, turn=e.get("turn"),
                        model=model, prompt=pt, completion=ct, cached=u.get("cached_tokens"),
                        status=status, after_invalid=after_invalid, agent_call=e.get("agent_call_id"))
            calls_info.append(info)
            for k, v in parts.items():
                tok = pt * v / total_chars
                agg[project][k] += tok
                agg["role:" + project + ":" + str(role)][k] += tok
            totals[project]["prompt"] += pt
            totals[project]["completion"] += ct
            totals[project]["calls"] += 1
            if u.get("cached_tokens") is not None:
                totals[project]["cached_reported_calls"] += 1
                totals[project]["cached"] += u.get("cached_tokens") or 0
        totals[project]["runs"] += 1
    return {"agg": {k: dict(v) for k, v in agg.items()}, "totals": {k: dict(v) for k, v in totals.items()},
            "calls": calls_info}


if __name__ == "__main__":
    print(json.dumps(analyse(sys.argv[1], set(sys.argv[2:])), ensure_ascii=False))
