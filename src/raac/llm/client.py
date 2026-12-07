"""Unified LLMClient facade routing calls between ReasoningClient and DecisionClient."""

from __future__ import annotations

from pathlib import Path

from .base import (
    BaseModelClient,
    Completion,
    CompletionFormatError,
    LLMError,
    build_runtime,
    has_dsml_tool_call,
)
from .config import EffectiveTierConfig, LLMConfig, ModelKind, infer_model_kind
from .decision import DecisionClient
from .providers import DEFAULT_DELTA_INTERVAL_SECONDS
from .reasoning import ReasoningClient
from .usage import UsageTracker

__all__ = [
    "DELTA_INTERVAL_SECONDS",
    "Completion",
    "CompletionFormatError",
    "LLMClient",
    "LLMError",
    "has_dsml_tool_call",
]

DELTA_INTERVAL_SECONDS = DEFAULT_DELTA_INTERVAL_SECONDS


def _same_endpoint(a: EffectiveTierConfig, b: EffectiveTierConfig) -> bool:
    return (
        a.provider == b.provider
        and a.base_url == b.base_url
        and a.api_key.get_secret_value() == b.api_key.get_secret_value()
        and a.timeout_seconds == b.timeout_seconds
    )


class LLMClient:
    """Facade routing LLM requests to ReasoningClient or DecisionClient with shared usage/trace."""

    def __init__(
        self,
        config: LLMConfig,
        *,
        log_path: Path,
        transport=None,
        decision_transport=None,
        usage: UsageTracker | None = None,
        trace_content: bool = False,
        stream: bool = False,
    ) -> None:
        self.config = config
        self._runtime = build_runtime(
            config,
            log_path=log_path,
            usage=usage,
            trace_content=trace_content,
            stream=stream,
        )
        interval = lambda: DELTA_INTERVAL_SECONDS
        self.reasoning = ReasoningClient(
            config,
            log_path=log_path,
            transport=transport,
            runtime=self._runtime,
            delta_interval=interval,
        )
        reasoning_ep = config.effective_reasoning()
        decision_ep = config.effective_decision()
        shared_provider = self.reasoning.provider if (
            decision_transport is None and _same_endpoint(reasoning_ep, decision_ep)
        ) else None
        self.decision = DecisionClient(
            config,
            log_path=log_path,
            transport=decision_transport if decision_transport is not None else transport,
            provider=shared_provider,
            runtime=self._runtime,
            delta_interval=interval,
        )

    @property
    def log_path(self) -> Path:
        return self._runtime.log_path

    @property
    def usage(self) -> UsageTracker:
        return self._runtime.usage

    @property
    def trace(self):
        return self._runtime.trace

    @trace.setter
    def trace(self, value) -> None:
        self._runtime.trace = value

    @property
    def trace_content(self) -> bool:
        return self._runtime.trace_content

    @trace_content.setter
    def trace_content(self, value: bool) -> None:
        self._runtime.trace_content = value

    @property
    def stream(self) -> bool:
        return self._runtime.stream

    @stream.setter
    def stream(self, value: bool) -> None:
        self._runtime.stream = value

    @property
    def upstream_errors(self) -> dict:
        return self._runtime.upstream_errors

    @property
    def _seen_context(self) -> dict:
        return self._runtime.seen_context

    @property
    def _activation(self) -> dict:
        return self._runtime.activation

    @property
    def _http(self):
        return self.reasoning._http

    @_http.setter
    def _http(self, value) -> None:
        self.reasoning._http = value
        if self.decision.provider is not self.reasoning.provider:
            self.decision._http = value

    def client_for(self, kind: ModelKind) -> BaseModelClient:
        return self.decision if kind == "decision" else self.reasoning

    def resolve_kind(self, context: dict | None = None, *, model_kind: str | None = None) -> ModelKind:
        ctx = context or {}
        explicit = model_kind if model_kind is not None else ctx.get("model_kind")
        role_id = ctx.get("agent_id") or ctx.get("role")
        return infer_model_kind(role_id, model_kind=explicit)

    async def aclose(self) -> None:
        await self.reasoning.aclose()
        if self.decision.provider is not self.reasoning.provider:
            await self.decision.aclose()

    def _log(self, context, **record) -> None:
        self.reasoning._log(context, **record)

    def trace_event(self, context, event: str, **record) -> None:
        self.reasoning.trace_event(context, event, **record)

    def _require_complete_usage(self, context) -> None:
        self.reasoning._require_complete_usage(context)

    @staticmethod
    def _visible_message(message):
        return BaseModelClient._visible_message(message)

    async def list_models(self, kind: ModelKind = "reasoning") -> list[str]:
        return await self.client_for(kind).list_models()

    async def probe_tools(self, kind: ModelKind = "reasoning"):
        return await self.client_for(kind).probe_tools()

    async def complete(
        self,
        messages: list[dict],
        *,
        context: dict,
        tools: list[dict] | None = None,
        tool_choice: str = "auto",
        allow_empty: bool = False,
        model_ref: str = "default",
        model_kind: ModelKind | None = None,
    ) -> Completion:
        kind = self.resolve_kind(context, model_kind=model_kind)
        return await self.client_for(kind).complete(
            messages,
            context=context,
            tools=tools,
            tool_choice=tool_choice,
            allow_empty=allow_empty,
            model_ref=model_ref,
        )
