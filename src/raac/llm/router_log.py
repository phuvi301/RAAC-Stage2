"""Claude input and cache tokens from the local 9router log; the usage 9router 0.6.5 sends back has neither right."""

import asyncio
import json
import sqlite3
from contextlib import closing
from datetime import UTC, datetime, timedelta
from pathlib import Path

from .usage import cached_tokens

# shortcut: Linux/macOS data folder of a router on this machine, add the Windows folder once its path is confirmed.
DEFAULT_DB = Path.home() / ".9router" / "db" / "data.sqlite"
ROUTER_PADDING = 2000  # 9router adds this to every prompt_tokens it returns.
MATCH_SECONDS = 5


def router_rows(db: Path, since: str = "") -> list[dict]:
    """Claude calls logged from ``since`` on (UTC, ISO 8601), oldest first; the log is only read."""
    with closing(sqlite3.connect(f"{Path(db).resolve().as_uri()}?mode=ro", uri=True, timeout=0.1)) as connection:
        found = connection.execute(
            "select timestamp, model, tokens from usageHistory where provider = 'claude' and timestamp >= ? "
            "order by timestamp", (since,)).fetchall()
    rows = []
    for timestamp, model, raw in found:
        tokens = json.loads(raw or "{}")
        read, write = tokens.get("cached_tokens") or 0, tokens.get("cache_creation_input_tokens") or 0
        logged = tokens.get("prompt_tokens") or 0
        rows.append({"at": datetime.fromisoformat(timestamp), "model": model, "logged": logged,
                     "replied": logged - read - write + ROUTER_PADDING, "read": read, "write": write,
                     "output": tokens.get("completion_tokens")})
    return rows


def input_tokens(row: dict, stream: bool) -> int:
    """Whole input of a call: a streamed call is logged with its cached input counted twice, any other call once."""
    return row["logged"] - row["read"] - row["write"] if stream else row["logged"]


def same_call(row: dict, model: str, usage: dict, stream: bool) -> bool:
    """Match the usage as the router replied it, or as with_router_usage corrected it."""
    return (row["model"] == model.removeprefix("cc/") and row["output"] == usage.get("completion_tokens")
            and usage.get("prompt_tokens") in (row["replied"], input_tokens(row, stream)))


async def with_router_usage(usage, model: str, db: Path, *, stream: bool):
    """Put the logged input and cache reads into a Claude usage; without a matching row it is left as replied."""
    if not isinstance(usage, dict) or not model.startswith("cc/") or cached_tokens(usage) is not None:
        return usage
    since = (datetime.now(UTC) - timedelta(seconds=MATCH_SECONDS)).strftime("%Y-%m-%dT%H:%M:%S")
    for _ in range(5):  # The router may write its row just after the reply ends.
        try:
            row = next((row for row in reversed(router_rows(db, since)) if same_call(row, model, usage, stream)),
                       None)
        except (sqlite3.Error, ValueError, TypeError, AttributeError):
            return usage  # Another router version or a busy log must never break a model call.
        if row:
            prompt = input_tokens(row, stream)
            return {**usage, "prompt_tokens": prompt, "total_tokens": prompt + row["output"],
                    "prompt_tokens_details": {**(usage.get("prompt_tokens_details") or {}),
                                              "cached_tokens": row["read"]}}
        await asyncio.sleep(0.1)
    return usage
