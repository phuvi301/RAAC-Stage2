"""Decision model client for routing, hub dispatch, RA classification and team formation."""

from __future__ import annotations

import json
import uuid
from typing import Any

from .base import BaseModelClient


class DecisionClient(BaseModelClient):
    """LLM client configured for decision workloads; falls back to reasoning when no decision model is set."""

    model_kind = "decision"

    async def evaluate(
        self,
        state: Any,
        questions: dict[str, dict[str, Any]],
        *,
        context: dict[str, Any] | None = None,
        model_ref: str = "default",
    ) -> dict[str, Any]:
        """Evaluate typed SystemOne questions (`noul`/`choice`/`score`) against a state.

        On `naceai`, calls `POST /v1/systemone` directly and returns the calibrated `answers` map.
        On chat-completions fallback (`9router`), prompts the model to answer the questions as JSON.
        """
        call_context = {
            "run_id": f"decision-{uuid.uuid4().hex}",
            "task_id": "decision-eval",
            "level": "decision",
            "agent_id": "decision",
            "registry_version": "decision-v1",
            "prompt_version": "decision-v1",
            "provenance": {},
            **(context or {}),
            "nace_questions": questions,
        }
        if self.provider.provider_name == "naceai":
            user_content = state if isinstance(state, str) else json.dumps(state, ensure_ascii=False)
            messages = [{"role": "user", "content": user_content}]
        else:
            messages = [
                {
                    "role": "system",
                    "content": "Answer each question in JSON matching the requested types (noul probability 0..1, choice label, or 0-based score index).",
                },
                {
                    "role": "user",
                    "content": json.dumps({"state": state, "questions": questions}, ensure_ascii=False),
                },
            ]
        completion = await self.complete(messages, context=call_context, model_ref=model_ref)
        raw = completion.message.get("content") or "{}"
        parsed = json.loads(raw)
        return parsed if isinstance(parsed, dict) else {"result": parsed}
