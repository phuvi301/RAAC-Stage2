"""Reasoning model client for deep analysis, planning, coding, testing and review."""

from __future__ import annotations

from .base import BaseModelClient


class ReasoningClient(BaseModelClient):
    """LLM client configured for reasoning workloads (9router provider by default)."""

    model_kind = "reasoning"
