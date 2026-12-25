"""Reconciling llm.jsonl with the 9router usage log."""
import asyncio
import json
import runpy
import sqlite3
from datetime import UTC, datetime
from pathlib import Path

import pytest

from raac.llm.router_log import with_router_usage
from raac.llm.usage import logged_usage

SCRIPT = runpy.run_path(str(Path(__file__).parents[2] / "scripts" / "analysis" / "router_usage.py"))


def test_removes_padding_and_double_counted_cache_and_lists_unknown_calls(tmp_path):
    db, log = tmp_path / "data.sqlite", tmp_path / "llm.jsonl"
    with sqlite3.connect(db) as connection:
        connection.execute("create table usageHistory (timestamp text, provider text, model text, tokens text)")
        connection.execute("insert into usageHistory values (?, 'claude', 'claude-sonnet-5-5', ?)", (
            "2026-12-22T05:00:00.000Z",
            json.dumps({"prompt_tokens": 1900, "completion_tokens": 100, "cached_tokens": 600,
                        "cache_creation_input_tokens": 300})))
    connection.close()
    call = {"event": "llm_call", "llm_call_id": "c1", "agent_id": "coder", "requested_model": "cc/claude-sonnet-5-5",
            "timestamp": "2026-12-22T05:00:00.100000+00:00",
            "usage": {"prompt_tokens": 3000, "completion_tokens": 100, "cached_tokens": None}}
    calls = [call, call,  # one router row serves one call only
             {**call, "timestamp": "2026-12-22T06:00:00+00:00"}, {**call, "usage": None}]
    started = {"event": "llm_stream_started", "llm_call_id": "c1"}
    log.write_text("".join(json.dumps(item) + "\n" for item in [started, *calls]), encoding="utf-8")

    result = SCRIPT["reconcile"](log, SCRIPT["router_rows"](db))

    assert result["calls"] == 4 and len(result["unmatched"]) == 3
    # 100 fresh x $2 + 600 read x $0.10 + 300 written x $2.50 + 100 output x $10, per 1M tokens
    assert result["roles"]["coder"] == {"calls": 1, "input_tokens": 1000, "cache_read_tokens": 600,
                                        "cache_write_tokens": 300, "output_tokens": 100,
                                        "cost_usd": pytest.approx(0.0020, abs=1e-4)}
    assert result["roles"]["total"] == result["roles"]["coder"]


def test_live_usage_is_corrected_per_mode_and_left_as_replied_without_a_match(tmp_path):
    db = tmp_path / "data.sqlite"
    connection = sqlite3.connect(db)
    connection.execute("create table usageHistory (timestamp text, provider text, model text, tokens text)")
    connection.execute("insert into usageHistory values (?, 'claude', 'claude-opus-5-5', ?)", (
        datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%S.000Z"),
        json.dumps({"prompt_tokens": 1900, "completion_tokens": 100, "cached_tokens": 600,
                    "cache_creation_input_tokens": 300})))
    connection.commit()
    connection.close()
    reply = {"prompt_tokens": 3000, "completion_tokens": 100}
    unknown = {**reply, "cached_tokens": None}

    def observed(usage=reply, model="cc/claude-opus-5-5", path=db, stream=True):
        return logged_usage(asyncio.run(with_router_usage(usage, model, path, stream=stream)))

    assert observed() == {"prompt_tokens": 1000, "completion_tokens": 100, "cached_tokens": 600}
    assert observed(stream=False) == {"prompt_tokens": 1900, "completion_tokens": 100, "cached_tokens": 600}
    assert observed({**reply, "prompt_tokens": 3001})["cached_tokens"] is None
    assert observed(model="cx/gpt-6.2-astra") == unknown
    assert observed(path=tmp_path / "missing.sqlite") == unknown
