"""Real Claude token, cache and cost figures of a run, read from the local 9router log.

9router 0.6.5 replies with a wrong prompt_tokens and without Claude's cache counters, see raac.llm.router_log.
Both sources are only read.

Usage: python scripts/analysis/router_usage.py results/<run_id>/llm.jsonl [--db ~/.9router/db/data.sqlite]
"""
import argparse
import json
from collections import defaultdict
from datetime import datetime
from pathlib import Path

from raac.llm.router_log import (
    DEFAULT_DB,
    MATCH_SECONDS,
    input_tokens,
    router_rows,
    same_call,
)

# USD per 1M tokens (input, output, cache read), Claude API list price checked 2026-12-22.
PRICES = {"claude-opus-5-5": (4, 20, 0.2), "claude-sonnet-5-5": (2, 10, 0.1)}
# shortcut: every cache write is priced at the 5-minute rate, use 2x for 1-hour writes once 9router logs them apart.
CACHE_WRITE = 1.25


def reconcile(log, rows):
    """Per-role totals of the calls found in both logs; every other call is listed, never estimated."""
    rows, roles, unmatched = list(rows), defaultdict(lambda: defaultdict(float)), []
    with open(log, encoding="utf-8") as stream:
        events = [json.loads(line) for line in stream]
    calls = [event for event in events if event.get("event") == "llm_call"]
    streamed = {event.get("llm_call_id") for event in events if event.get("event") == "llm_stream_started"}
    for call in calls:
        model, usage = str(call.get("requested_model")).removeprefix("cc/"), call.get("usage") or {}
        at = datetime.fromisoformat(call["timestamp"])
        is_stream = call.get("llm_call_id") in streamed
        row = next((row for row in rows if model in PRICES and same_call(row, model, usage, is_stream)
                    and abs((row["at"] - at).total_seconds()) <= MATCH_SECONDS), None)
        if row is None:
            unmatched.append({"role": call.get("agent_id"), "model": model, "timestamp": call["timestamp"]})
            continue
        rows.remove(row)
        price_in, price_out, price_read = PRICES[model]
        prompt = input_tokens(row, is_stream)
        fresh = prompt - row["read"] - row["write"]
        cost = (fresh * price_in + row["read"] * price_read + row["write"] * price_in * CACHE_WRITE
                + row["output"] * price_out) / 1e6
        for role in (call["agent_id"], "total"):
            for key, value in (("calls", 1), ("input_tokens", prompt), ("cache_read_tokens", row["read"]),
                               ("cache_write_tokens", row["write"]), ("output_tokens", row["output"]),
                               ("cost_usd", cost)):
                roles[role][key] += value
    return {"roles": {role: {key: round(value, 4) if key == "cost_usd" else int(value)
                             for key, value in totals.items()} for role, totals in roles.items()},
            "calls": len(calls), "unmatched": unmatched}


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("log", type=Path)
    parser.add_argument("--db", type=Path, default=DEFAULT_DB)
    args = parser.parse_args()
    print(json.dumps(reconcile(args.log, router_rows(args.db)), indent=2))
