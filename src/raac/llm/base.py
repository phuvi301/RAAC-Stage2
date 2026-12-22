"""Shared LLM client core (retries, usage accounting, tracing, DSML normalization)."""

from __future__ import annotations

import asyncio
import hashlib
import json
import time
import uuid
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path

import httpx

from raac.common.errors import RunGuardError
from raac.common.tracing import JSONLTrace

from .config import EffectiveTierConfig, LLMConfig, ModelKind
from .protocol import normalize_message
from .providers import DEFAULT_DELTA_INTERVAL_SECONDS, LLMProvider, create_provider
from .streaming import StreamFormatError
from .usage import UsageTracker, logged_usage


class LLMError(RuntimeError):
    """Safe error without response bodies, auth headers or provider credentials."""


def has_dsml_tool_call(content):
    text = (content or "").replace("\uff5c", "|").lower()
    return "invoke" in text and any(marker in text for marker in ("<|dsml|", "<||dsml||", "<dsml"))


class CompletionFormatError(LLMError):
    """A received completion needs correction; only public content crosses to lifecycle."""

    def __init__(self, code, content, call_id):
        super().__init__(code)
        self.code, self.content, self.call_id = code, content, call_id


@dataclass
class Completion:
    message: dict
    model: str
    usage: dict | None
    call_id: str | None = None


@dataclass
class ClientRuntime:
    """Mutable per-run state shared across ReasoningClient and DecisionClient."""

    log_path: Path
    usage: UsageTracker
    trace: JSONLTrace
    trace_content: bool = False
    stream: bool = False
    seen_context: dict = field(default_factory=dict)
    upstream_errors: dict = field(default_factory=dict)
    activation: dict = field(default_factory=dict)


def build_runtime(
    config: LLMConfig | EffectiveTierConfig,
    *,
    log_path: Path,
    usage: UsageTracker | None = None,
    trace_content: bool = False,
    stream: bool = False,
) -> ClientRuntime:
    resolved_path = Path(log_path)
    secrets = config.all_secrets() if isinstance(config, LLMConfig) else (
        (config.api_key.get_secret_value(),) if config.api_key.get_secret_value() else ()
    )
    return ClientRuntime(
        log_path=resolved_path,
        usage=usage or UsageTracker(),
        trace=JSONLTrace(resolved_path, secrets=secrets),
        trace_content=trace_content,
        stream=stream,
    )


class BaseModelClient:
    """Common execution engine parameterized by model kind (reasoning/decision) and provider."""

    model_kind: ModelKind = "reasoning"

    def __init__(
        self,
        config: LLMConfig | EffectiveTierConfig,
        *,
        log_path: Path,
        transport=None,
        provider: LLMProvider | None = None,
        usage: UsageTracker | None = None,
        trace_content: bool = False,
        stream: bool = False,
        runtime: ClientRuntime | None = None,
        delta_interval: float | Callable[[], float] = DEFAULT_DELTA_INTERVAL_SECONDS,
    ) -> None:
        self.config = config
        self._runtime = runtime or build_runtime(
            config,
            log_path=log_path,
            usage=usage,
            trace_content=trace_content,
            stream=stream,
        )
        endpoint = self.effective_config()
        self.provider: LLMProvider = provider or create_provider(
            endpoint,
            transport=transport,
            delta_interval=delta_interval,
        )

    def effective_config(self) -> EffectiveTierConfig:
        if isinstance(self.config, LLMConfig):
            return self.config.effective_for(self.model_kind)
        return self.config

    @property
    def log_path(self) -> Path:
        return self._runtime.log_path

    @property
    def usage(self) -> UsageTracker:
        return self._runtime.usage

    @property
    def trace(self) -> JSONLTrace:
        return self._runtime.trace

    @trace.setter
    def trace(self, value: JSONLTrace) -> None:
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
        return getattr(self.provider, "_http", None)

    @_http.setter
    def _http(self, value) -> None:
        if hasattr(self.provider, "_http"):
            self.provider._http = value

    async def aclose(self):
        await self.provider.aclose()

    def _log(self, context, **record):
        if record.get("event") == "llm_call":
            if record.get("error"):
                self._runtime.upstream_errors[context["run_id"]] = {
                    key: value
                    for key, value in {**context, **record}.items()
                    if key
                    in {
                        "agent_id",
                        "role",
                        "turn",
                        "attempt",
                        "status",
                        "error",
                        "llm_call_id",
                        "retry_scheduled",
                        "retry_blocked_reason",
                        "response_error",
                        "finish_reason",
                        "model_kind",
                        "provider",
                    }
                }
            else:
                self._runtime.upstream_errors.pop(context["run_id"], None)
        self._runtime.trace.emit(context, **record)

    def trace_event(self, context, event: str, **record):
        if self._runtime.trace_content:
            self._log(context, event=event, **record)

    def _require_complete_usage(self, context):
        # A later successful attempt cannot account for a timed-out request.
        # Apply the same run-wide rule as the adapter before spending again.
        if not self._runtime.usage.can_continue(context["run_id"]):
            raise RunGuardError("usage_unavailable")

    @staticmethod
    def _visible_message(message):
        # Only protocol messages, never provider-specific hidden reasoning fields.
        if not isinstance(message, dict):
            return None
        return {key: message[key] for key in ("role", "content", "tool_calls") if key in message}

    async def list_models(self) -> list[str]:
        try:
            return await self.provider.list_models()
        except (httpx.HTTPError, ValueError, KeyError, TypeError):
            raise LLMError(
                f"Cannot list {self.provider.provider_name} models; check endpoint/authentication"
            ) from None

    async def probe_tools(self):
        """Two harmless protocol turns; no repository tools or hidden reasoning are logged."""
        context = {
            "run_id": "tool-probe-" + uuid.uuid4().hex,
            "task_id": "protocol-probe",
            "level": "probe",
            "agent_id": "probe",
            "registry_version": "probe-v1",
            "prompt_version": "probe-v1",
            "provenance": {},
        }
        declaration = {
            "type": "function",
            "function": {
                "name": "echo_probe",
                "description": "Echo a fixed probe value.",
                "parameters": {
                    "type": "object",
                    "properties": {"value": {"type": "string", "enum": ["raac-probe"]}},
                    "required": ["value"],
                    "additionalProperties": False,
                },
            },
        }
        messages = [
            {
                "role": "user",
                "content": 'Call echo_probe with value "raac-probe" exactly once. After its result, reply exactly RAAC_PROBE_OK.',
            }
        ]
        stage = "tool_call"
        result = {"status": "failed", "reason": "invalid_tool_call"}
        try:
            first = await self.complete(messages, context=context, tools=[declaration])
            if has_dsml_tool_call(first.message.get("content")):
                result["reason"] = "invalid_tool_call_format"
            else:
                calls = first.message.get("tool_calls")
                if (
                    isinstance(calls, list)
                    and len(calls) == 1
                    and isinstance(calls[0], dict)
                    and calls[0].get("type") == "function"
                    and isinstance(calls[0].get("id"), str)
                    and calls[0]["id"]
                    and isinstance(calls[0].get("function"), dict)
                    and calls[0]["function"].get("name") == "echo_probe"
                    and json.loads(calls[0]["function"].get("arguments", "null")) == {"value": "raac-probe"}
                ):
                    stage = "tool_result"
                    messages.extend(
                        [
                            self._visible_message(first.message),
                            {"role": "tool", "tool_call_id": calls[0]["id"], "content": "raac-probe"},
                        ]
                    )
                    second = await self.complete(messages, context=context)
                    if has_dsml_tool_call(second.message.get("content")):
                        result["reason"] = "invalid_tool_call_format"
                    elif not second.message.get("tool_calls") and (second.message.get("content") or "").strip() == "RAAC_PROBE_OK":
                        result = {"status": "passed", "reason": None}
                    else:
                        result["reason"] = "invalid_tool_result_response"
        except CompletionFormatError as exc:
            result["reason"] = exc.code
        except RunGuardError as exc:
            result["reason"] = exc.reason
        except LLMError:
            result["reason"] = "api_error"
        except (ValueError, TypeError):
            result["reason"] = "invalid_tool_arguments"
        report = {
            **result,
            "stage": stage,
            "model_settings": self.effective_config().resolve_model().model_dump(),
            "usage": self._runtime.usage.snapshot(run_id=context["run_id"]),
        }
        self._log(context, event="tool_protocol_probe", **report)
        return report

    async def complete(
        self,
        messages: list[dict],
        *,
        context: dict,
        tools: list[dict] | None = None,
        tool_choice: str = "auto",
        allow_empty: bool = False,
        model_ref: str = "default",
    ) -> Completion:
        required = {"run_id", "task_id", "level", "agent_id", "registry_version", "prompt_version", "provenance"}
        if not required.issubset(context):
            raise ValueError("LLM call context is missing run/agent/version provenance")
        tier = self.effective_config()
        try:
            settings = tier.resolve_model(model_ref)
        except ValueError as exc:
            raise LLMError(str(exc)) from None
        activation = context.get("agent_call_id", context.get("agent_id"))
        if self._runtime.activation.get(context["run_id"]) != activation:
            self._runtime.upstream_errors.pop(context["run_id"], None)
            self._runtime.activation[context["run_id"]] = activation
        self._require_complete_usage(context)
        context = {
            **context,
            "llm_call_id": uuid.uuid4().hex,
            "model_ref": model_ref,
            "model_kind": self.model_kind,
            "provider": self.provider.provider_name,
            "fallback_to_reasoning": tier.fallback_to_reasoning,
            "model_settings": settings.model_dump(),
        }
        if self._runtime.stream:
            context.setdefault("agent_call_id", activation)
        metrics = context.pop("context_metrics", None)
        if metrics is not None:
            # Track exact repeated message/schema representations within this run only.
            seen = self._runtime.seen_context.setdefault(context["run_id"], set())
            repeated_bytes = 0
            current = set()
            from raac.harness.layer2_core.context_metrics import encoded

            for item in [*messages, *(tools or [])]:
                raw = encoded(item).encode("utf-8")
                fingerprint = hashlib.sha256(raw).digest()
                if fingerprint in seen:
                    repeated_bytes += len(raw)
                current.add(fingerprint)
            seen.update(current)
            self._log(
                context,
                event="context_metrics",
                **metrics,
                repeated_representation_bytes=repeated_bytes,
                repetition_scope="prior requests in this client session and run; exact messages/schemas",
            )
        payload = {
            **settings.model_dump(),
            "messages": messages,
            "stream": self._runtime.stream,
        }
        if self._runtime.stream:
            payload["stream_options"] = {"include_usage": True}
        if tools:
            payload["tools"] = tools
            payload["tool_choice"] = tool_choice
        self.trace_event(context, "llm_request", request=payload)
        attempt = 0
        http_retries = 0
        invalid_stream_retries = 0
        while True:
            self._require_complete_usage(context)
            self._runtime.usage.record_attempt(context)
            started = time.perf_counter()
            response = None
            if self._runtime.stream:
                self._log(context, event="llm_attempt_started", attempt=attempt + 1)
            else:
                self.trace_event(context, "llm_attempt_started", attempt=attempt + 1)
            data = None
            message = None
            try:
                response = await self.provider.send_chat(
                    payload,
                    context=context,
                    attempt=attempt + 1,
                    stream=self._runtime.stream,
                    trace_content=self._runtime.trace_content,
                    trace=self._runtime.trace,
                    log_event=self._log,
                    trace_event=self.trace_event,
                )
                status = response.status_code
                if response.is_error:
                    raise httpx.HTTPStatusError(
                        "API request failed",
                        request=response.request,
                        response=response,
                    )
            except asyncio.CancelledError:
                self._runtime.usage.add(context, None, count_call=False)
                self._log(
                    context,
                    event="llm_call",
                    attempt=attempt + 1,
                    requested_model=settings.model,
                    status=None,
                    usage=None,
                    latency_ms=round((time.perf_counter() - started) * 1000, 3),
                    error="Cancelled",
                )
                raise
            except (StreamFormatError, httpx.ReadError, httpx.RemoteProtocolError) as exc:
                # A connection broken mid-reply is the same outage as a broken stream: same retries.
                dropped = isinstance(exc, httpx.HTTPError)
                code = "connection_dropped" if dropped else exc.code
                usage_complete = self._runtime.usage.can_continue(context["run_id"])
                retry_scheduled = usage_complete and invalid_stream_retries < tier.invalid_stream_max_retries
                delay = tier.invalid_stream_retry_delay_seconds if retry_scheduled else None
                blocked_reason = (
                    None if retry_scheduled
                    else ("usage_unavailable" if not usage_complete else "max_retries_exceeded")
                )
                self._log(
                    context,
                    event="llm_call",
                    attempt=attempt + 1,
                    requested_model=settings.model,
                    status=None if dropped else 200,
                    latency_ms=round((time.perf_counter() - started) * 1000, 3),
                    usage=None,
                    error=type(exc).__name__ if dropped else "InvalidStream",
                    response_error=code,
                    retry_scheduled=retry_scheduled,
                    retry_delay_seconds=delay,
                    invalid_stream_retry=invalid_stream_retries + 1 if retry_scheduled else invalid_stream_retries,
                    retry_blocked_reason=blocked_reason,
                )
                if retry_scheduled:
                    if dropped:
                        self._runtime.usage.record_dropped(context)
                    invalid_stream_retries += 1
                    attempt += 1
                    await asyncio.sleep(tier.invalid_stream_retry_delay_seconds)
                    continue
                if not getattr(exc, "retryable", False):
                    self._runtime.usage.add(context, None, count_call=False)
                raise LLMError(f"Invalid or incomplete completion stream ({code})") from None
            except httpx.HTTPError as exc:
                if isinstance(exc, httpx.HTTPStatusError):
                    response = exc.response
                status = response.status_code if response is not None else None
                if status is None or status in (408, 504, 524):
                    self._runtime.usage.add(context, None, count_call=False)
                usage_complete = self._runtime.usage.can_continue(context["run_id"])
                retryable = status is None or status in (408, 429) or status >= 500
                retry_scheduled = usage_complete and retryable and http_retries < tier.max_retries
                self._log(
                    context,
                    event="llm_call",
                    attempt=attempt + 1,
                    requested_model=settings.model,
                    status=status,
                    latency_ms=round((time.perf_counter() - started) * 1000, 3),
                    usage=None,
                    error=type(exc).__name__,
                    retry_scheduled=retry_scheduled,
                    retry_blocked_reason=None if usage_complete else "usage_unavailable",
                )
                self._require_complete_usage(context)
                if retry_scheduled:
                    await asyncio.sleep(tier.backoff_seconds * 2**http_retries)
                    http_retries += 1
                    attempt += 1
                    continue
                raise LLMError(
                    f"{self.provider.provider_name} call failed (HTTP {status or 'connection'})"
                ) from None
            finish_reason, response_error = None, None
            try:
                data = response.json()
                message = data["choices"][0]["message"]
                finish_reason = data["choices"][0].get("finish_reason")
                if not isinstance(message, dict):
                    raise TypeError("Missing assistant message")
                if message.get("content") is not None and not isinstance(message["content"], str):
                    raise ValueError("Unsupported assistant content")
                explicit_noop = allow_empty and message.get("content") == "" and finish_reason == "stop"
                if finish_reason == "length":
                    response_error = "truncated_completion"
                elif not message.get("content") and not message.get("tool_calls") and not explicit_noop:
                    response_error = "empty_completion"
            except (ValueError, KeyError, IndexError, TypeError):
                response_error = "invalid_response"
            usage = data.get("usage") if isinstance(data, dict) else None
            if observed_usage := getattr(self.provider, "observed_usage", None):
                usage = await observed_usage(usage, settings.model, stream=self._runtime.stream)
            supports_usage = getattr(self.provider, "supports_token_usage", True)
            if usage is not None or supports_usage:
                self._runtime.usage.add(context, usage, count_call=False)
            if self._runtime.stream and not self._runtime.usage.can_continue(context["run_id"]):
                self._log(
                    context,
                    event="llm_call",
                    attempt=attempt + 1,
                    status=response.status_code,
                    usage=logged_usage(usage),
                    error="UsageUnavailable",
                    retry_scheduled=False,
                    retry_blocked_reason="usage_unavailable",
                )
                self._require_complete_usage(context)
            if response_error:
                self._log(
                    context,
                    event="llm_call",
                    attempt=attempt + 1,
                    requested_model=settings.model,
                    status=response.status_code,
                    latency_ms=round((time.perf_counter() - started) * 1000, 3),
                    usage=logged_usage(usage),
                    error="InvalidResponse",
                    response_error=response_error,
                    finish_reason=finish_reason,
                )
                self.trace_event(
                    context,
                    "llm_response",
                    attempt=attempt + 1,
                    message=self._visible_message(message),
                    error="InvalidResponse",
                    response_error=response_error,
                    finish_reason=finish_reason,
                )
                if response_error in {"empty_completion", "truncated_completion"}:
                    raise CompletionFormatError(
                        response_error,
                        message.get("content") or "",
                        context["llm_call_id"],
                    )
                raise LLMError(f"{self.provider.provider_name} returned an invalid completion") from None
            try:
                message, protocol = normalize_message(message, tools, context["llm_call_id"])
            except ValueError:
                self._log(
                    context,
                    event="llm_call",
                    attempt=attempt + 1,
                    status=response.status_code,
                    usage=logged_usage(usage),
                    error="InvalidResponse",
                    response_error="invalid_tool_call_format",
                    finish_reason=finish_reason,
                )
                self.trace_event(
                    context,
                    "llm_response",
                    attempt=attempt + 1,
                    message=self._visible_message(message),
                    error="InvalidResponse",
                    response_error="invalid_tool_call_format",
                    finish_reason=finish_reason,
                )
                raise CompletionFormatError(
                    "invalid_tool_call_format",
                    message.get("content") or "",
                    context["llm_call_id"],
                ) from None
            if protocol == "dsml":
                self._log(context, event="tool_protocol_normalized", protocol=protocol)
            self._log(
                context,
                event="llm_call",
                attempt=attempt + 1,
                requested_model=settings.model,
                served_model=data.get("model"),
                status=response.status_code,
                latency_ms=round((time.perf_counter() - started) * 1000, 3),
                usage=logged_usage(usage),
            )
            self.trace_event(
                context,
                "llm_response",
                attempt=attempt + 1,
                message=self._visible_message(message),
                finish_reason=data["choices"][0].get("finish_reason"),
                served_model=data.get("model"),
            )
            return Completion(message, data.get("model", settings.model), usage, context["llm_call_id"])
        raise LLMError("Retry limit reached")
