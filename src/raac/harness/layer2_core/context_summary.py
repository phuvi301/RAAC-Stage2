"""T4 summary fallback: replace the old middle of a long role conversation with one LLM-written summary.

When a role's request (messages + tool schemas) exceeds `trigger_tokens`, the harness keeps the system prompt, the
task message and the last `keep_recent_turns` assistant turns (each with its tool results), and replaces everything
in between with one `[Context summary]` message. The summary is written by the role's own model from the unchanged
conversation plus one instruction appended at the end, so the provider's prompt cache covers the whole history and
only the instruction and the summary are new tokens. A later summary sees the earlier one in the history and updates
it instead of starting over. See docs/context_compaction_design.md (T4).
"""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from typing import Any

from raac.registry.loader import default_registry_dir

SUMMARY_HEADER = "[Context summary]"
SUMMARY_NOTE = (
    "The earlier part of this conversation was replaced by the summary below to keep the request small. "
    "Tool results before this point are no longer shown: read files again when you need their exact content."
)
PROMPT_PATH = Path("prompts") / "harness" / "context_summary.md"
HEAD_MESSAGES = 2  # system prompt + task message, never summarized


@dataclass(frozen=True)
class SummaryPolicy:
    trigger_tokens: int = 300_000
    keep_recent_turns: int = 3


def summary_policy(config: dict[str, Any] | None) -> SummaryPolicy | None:
    """Policy from harness `context.summary`; None when the section is absent or `enabled: false`."""
    if not config or not config.get("enabled", True):
        return None
    policy = SummaryPolicy(
        trigger_tokens=int(config.get("trigger_tokens", SummaryPolicy.trigger_tokens)),
        keep_recent_turns=int(config.get("keep_recent_turns", SummaryPolicy.keep_recent_turns)),
    )
    if policy.trigger_tokens <= 0 or policy.keep_recent_turns < 1:
        raise ValueError("context.summary needs trigger_tokens > 0 and keep_recent_turns >= 1")
    return policy


def summary_cut(messages: list[dict], keep_recent_turns: int) -> int | None:
    """Index where the kept recent part starts, or None when there is nothing older to summarize.

    The cut always lands on an assistant message, so a tool call is never separated from its results."""
    turns = [index for index, message in enumerate(messages)
             if index >= HEAD_MESSAGES and message.get("role") == "assistant"]
    if len(turns) <= keep_recent_turns:
        return None
    cut = turns[-keep_recent_turns]
    return cut if cut > HEAD_MESSAGES else None


def summary_message(text: str) -> dict:
    return {"role": "user", "content": f"{SUMMARY_HEADER}\n{SUMMARY_NOTE}\n\n{text.strip()}"}


def load_summary_prompt(registry_dir: Path | str | None = None) -> str:
    root = Path(registry_dir) if registry_dir else default_registry_dir()
    return (root / PROMPT_PATH).read_text(encoding="utf-8").strip()
