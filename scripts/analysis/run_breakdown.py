"""Per-run / per-activation breakdown of RAAC MAS runs for one project (reads results/*/llm.jsonl).

Usage: python -I -X utf8 scripts/analysis/run_breakdown.py <results_dir> <project_dir_name> [<orchestration_state.json>] > out.json

Outputs JSON: {"runs": [...], "activations": [...], "events": {...}}.
- runs: one row per chain run (task label, wall time, status, rounds, tokens per role, tool counts, failures).
- activations: one row per role activation (agent_call_id): turns, first/last/max prompt, prompt growth.
"""
import collections
import datetime as dt
import glob
import json
import os
import sys

C = collections.Counter


def ts(s):
    try:
        return dt.datetime.fromisoformat(s)
    except (TypeError, ValueError):
        return None


def load(path, project):
    events = []
    with open(path, encoding="utf-8") as fh:
        for line in fh:
            try:
                e = json.loads(line)
            except ValueError:
                continue
            if e.get("event") == "run_started":
                p = os.path.basename(((e.get("workspace") or {}).get("project_dir") or "").rstrip("\\/"))
                if p != project:
                    return None
            # drop heavy fields we never use
            for k in ("provenance", "llm_output_delta"):
                e.pop(k, None)
            if e.get("event") in ("llm_output_delta", "llm_tool_call_delta", "checkpoint_timing"):
                continue
            events.append(e)
    return events


def main(results, project, state_path=None):
    run_to_label, task_to_label = {}, {}
    if state_path and os.path.exists(state_path):
        st = json.load(open(state_path, encoding="utf-8"))
        for label, t in (st.get("tasks") or {}).items():
            if t.get("mas_run_id"):
                run_to_label[t["mas_run_id"]] = label
    runs, acts = [], []
    files = sorted(glob.glob(os.path.join(results, "*", "llm.jsonl")))
    for f in files:
        size = os.path.getsize(f)
        events = load(f, project)
        if not events:
            continue
        run_id = os.path.basename(os.path.dirname(f))
        start = next((e for e in events if e.get("event") == "run_started"), {})
        task_id = start.get("task_id")
        if run_id in run_to_label:
            task_to_label[task_id] = run_to_label[run_id]
        end = next((e for e in events if e.get("event") == "run_completed"), None)
        t0, t1 = ts(start.get("timestamp")), ts((end or events[-1]).get("timestamp"))
        row = dict(run=run_id, task_id=task_id, file_mb=round(size / 1e6, 1), start=start.get("timestamp"),
                   minutes=round((t1 - t0).total_seconds() / 60, 1) if t0 and t1 else None,
                   status=(end or {}).get("status", "NO_RUN_COMPLETED"), stop_reason=(end or {}).get("stop_reason"),
                   error=str((end or {}).get("error"))[:300] if (end or {}).get("error") else None)
        role_tok, role_calls, role_compl, models = C(), C(), C(), {}
        tools, tool_fail, invalid, agent_err, approvals = C(), C(), C(), [], []
        llm_ms, max_prompt, rounds = 0.0, 0, set()
        act = {}
        last_ts = None
        approval_wait = 0.0
        pending_approval = None
        for e in events:
            ev = e.get("event")
            et = ts(e.get("timestamp"))
            if pending_approval and et and ev not in ("approval_requested", "lifecycle_paused"):
                approval_wait += (et - pending_approval).total_seconds()
                pending_approval = None
            role = e.get("agent_id")
            if e.get("round") is not None and role:
                rounds.add(e.get("round"))
            if ev == "llm_call":
                u = e.get("usage") or {}
                pt, ct = u.get("prompt_tokens") or 0, u.get("completion_tokens") or 0
                role_tok[role] += pt
                role_compl[role] += ct
                role_calls[role] += 1
                models[role] = (e.get("model_settings") or {}).get("model")
                llm_ms += e.get("latency_ms") or 0
                max_prompt = max(max_prompt, pt)
                a = act.setdefault(e.get("agent_call_id"), dict(run=run_id, role=role, round=e.get("round"),
                                                                 prompts=[], completion=0, invalid=0, tools=C()))
                a["prompts"].append(pt)
                a["completion"] += ct
            elif ev == "tool_call_completed":
                name = e.get("tool_name")
                tools[f"{role}:{name}"] += 1
                obs = e.get("observation") or {}
                if not obs.get("ok", True):
                    err = obs.get("error")
                    tool_fail[f"{role}:{name}:{str(err)[:80]}"] += 1
                if e.get("agent_call_id") in act:
                    act[e["agent_call_id"]]["tools"][name] += 1
            elif ev == "output_invalid":
                invalid[role] += 1
                if e.get("agent_call_id") in act:
                    act[e["agent_call_id"]]["invalid"] += 1
            elif ev == "agent_error":
                agent_err.append(f"{role}: {str(e.get('error'))[:200]}")
            elif ev == "approval_requested":
                req = e.get("request") or {}
                approvals.append(f"{req.get('role')}:{req.get('tool')}:{json.dumps(req.get('arguments'), ensure_ascii=False)[:120]}")
                pending_approval = et
        row.update(rounds=max(rounds) if rounds else 0, calls=sum(role_calls.values()),
                   prompt=sum(role_tok.values()), completion=sum(role_compl.values()), max_prompt=max_prompt,
                   llm_minutes=round(llm_ms / 60000, 1), approval_wait_min=round(approval_wait / 60, 1),
                   role_prompt=dict(role_tok), role_calls=dict(role_calls), role_completion=dict(role_compl),
                   models=models, tools=dict(tools), tool_fail=dict(tool_fail), output_invalid=dict(invalid),
                   agent_error=agent_err, approvals=approvals)
        res_path = os.path.join(os.path.dirname(f), "result.json")
        if os.path.exists(res_path):
            try:
                r = json.load(open(res_path, encoding="utf-8"))
                tr = r.get("test_report") or {}
                rv = r.get("review_report") or {}
                row.update(verdict=r.get("verdict"), tests_run=tr.get("tests_run"), failed=tr.get("failed"),
                           review=rv.get("decision"), patch_chars=len(r.get("patch") or ""),
                           rounds_completed=r.get("rounds_completed"))
            except ValueError:
                pass
        runs.append(row)
        for aid, a in act.items():
            p = a.pop("prompts")
            a.update(agent_call=aid, turns=len(p), first=p[0], last=p[-1], max=max(p), total=sum(p),
                     growth_per_turn=round((p[-1] - p[0]) / max(len(p) - 1, 1)), tools=dict(a["tools"]))
            acts.append(a)
    for r in runs:
        r["label"] = run_to_label.get(r["run"]) or (task_to_label.get(r["task_id"], "?") + "*")
    for a in acts:
        a["label"] = next((r["label"] for r in runs if r["run"] == a["run"]), "?")
    runs.sort(key=lambda r: r["start"] or "")
    return {"runs": runs, "activations": acts}


if __name__ == "__main__":
    print(json.dumps(main(*sys.argv[1:4]), ensure_ascii=False, indent=1))
