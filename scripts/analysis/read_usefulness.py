"""Usage: python -I scripts/analysis/read_usefulness.py results <project_name> [...]

Where read_file tokens go: first read vs re-read by another activation/role, and whether the read was used.

A read is "used" when its path is edited later in the run (any role), or appears in the reading activation's
final output, or in a later role's artifacts (spec/plan/patch...). Tokens are the read's share of each request's
prompt_tokens (carried over every later call of the same activation).
"""
import collections
import glob
import json
import os
import sys


def norm(p):
    return (p or "").replace("\\", "/").lstrip("./") if not (p or "").startswith(".raac") else p.replace("\\", "/")


def main(results, projects):
    out = collections.defaultdict(collections.Counter)
    per_path = collections.defaultdict(collections.Counter)
    for f in sorted(glob.glob(os.path.join(results, "*", "llm.jsonl"))):
        events, project = [], None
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
        if project not in projects:
            continue
        outputs = {}
        edited = set()
        reads = {}  # tool_call_id -> (agent_call, role, path)
        for e in events:
            ev = e.get("event")
            if ev == "agent_completed":
                outputs[e.get("agent_call_id")] = json.dumps(e.get("output"), ensure_ascii=False)
            elif ev == "tool_call_started":
                a = e.get("arguments") or {}
                if e.get("tool_name") in ("edit_file", "replace_text", "delete_file"):
                    edited.add(norm(a.get("path")))
                if e.get("tool_name") == "read_file":
                    reads[e["tool_call_id"]] = (e.get("agent_call_id"), e.get("agent_id"), norm(a.get("path")))
        all_outputs = " ".join(outputs.values())
        # first activation that read each path, in order
        first_reader = {}
        seq = sorted(((e.get("sequence") or 0), e["tool_call_id"]) for e in events
                     if e.get("event") == "tool_call_started" and e["tool_call_id"] in reads)
        klass = {}
        for _, tid in seq:
            ac, role, path = reads[tid]
            prev = first_reader.get(path)
            if prev is None:
                first_reader[path] = (ac, role)
                klass[tid] = "first_in_run"
            elif prev[0] == ac:
                klass[tid] = "same_activation"
            elif prev[1] == role:
                klass[tid] = "same_role_other_activation"
            else:
                klass[tid] = "other_role_already_read"
            first_reader.setdefault(path, (ac, role))
        # mark every reader set for usefulness
        reqs = {e["llm_call_id"]: e for e in events if e.get("event") == "llm_request" and isinstance(e.get("request"), dict)}
        for e in events:
            if e.get("event") != "llm_call" or not e.get("usage"):
                continue
            r = reqs.get(e.get("llm_call_id"))
            if not r:
                continue
            req = r["request"]
            total = len(json.dumps(req.get("tools") or [], ensure_ascii=False)) + sum(
                len(m.get("content") or "") + sum(len(tc["function"]["arguments"] or "") for tc in m.get("tool_calls") or [])
                for m in req["messages"])
            pt = e["usage"].get("prompt_tokens") or 0
            for m in req["messages"]:
                tid = m.get("tool_call_id")
                if m.get("role") != "tool" or tid not in reads:
                    continue
                ac, role, path = reads[tid]
                tok = pt * len(m.get("content") or "") / max(total, 1)
                context_file = path.startswith(".raac/")
                base = os.path.basename(path)
                used = (path in edited or path in outputs.get(ac, "") or base and base in outputs.get(ac, "")
                        or context_file)
                key = project
                out[key]["read_tokens"] += tok
                out[key]["class:" + klass.get(tid, "?")] += tok
                out[key][("used" if used else "unused") + ":" + role] += tok
                out[key]["role:" + role] += tok
                if not used:
                    per_path[project][path] += tok
    return out, per_path


if __name__ == "__main__":
    out, per_path = main(sys.argv[1], set(sys.argv[2:]))
    print(json.dumps({"out": {k: dict(v) for k, v in out.items()},
                      "top_unused": {k: v.most_common(15) for k, v in per_path.items()}}, ensure_ascii=False))
