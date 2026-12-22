"""LLM provider abstractions: 9router (Chat Completions) and NaceAI (SystemOne)."""

from __future__ import annotations

import time
from collections.abc import Callable
from typing import Any, Protocol

import httpx

from .config import EffectiveTierConfig
from .naceai import (
    NACE_CLIENT_HEADER,
    answers_to_completion_payload,
    build_systemone_request,
)
from .router_log import DEFAULT_DB, with_router_usage
from .streaming import PublicText, assemble

DEFAULT_DELTA_INTERVAL_SECONDS = 0.04


class LLMProvider(Protocol):
    """Transport/wire adapter for a configured LLM endpoint."""

    provider_name: str
    supports_token_usage: bool

    async def aclose(self) -> None: ...

    async def list_models(self) -> list[str]: ...

    async def send_chat(
        self,
        payload: dict,
        *,
        context: dict,
        attempt: int,
        stream: bool,
        trace_content: bool,
        trace,
        log_event: Callable[..., None],
        trace_event: Callable[..., None],
    ) -> httpx.Response: ...


class NineRouterProvider:
    """OpenAI-compatible Chat Completions provider for 9router."""

    provider_name = "9router"
    supports_token_usage = True

    def __init__(
        self,
        endpoint: EffectiveTierConfig,
        *,
        transport=None,
        delta_interval: float | Callable[[], float] = DEFAULT_DELTA_INTERVAL_SECONDS,
    ) -> None:
        key = endpoint.api_key.get_secret_value()
        self._http = httpx.AsyncClient(
            base_url=endpoint.base_url + "/",
            timeout=endpoint.timeout_seconds,
            headers={"Authorization": f"Bearer {key}"} if key else {},
            transport=transport,
            trust_env=False,
        )
        self._delta_interval = delta_interval
        # The router log is readable only next to the router itself.
        self._log_db = (DEFAULT_DB if transport is None and DEFAULT_DB.is_file()
                        and self._http.base_url.host in {"localhost", "127.0.0.1", "::1"} else None)

    def _interval(self) -> float:
        return float(self._delta_interval() if callable(self._delta_interval) else self._delta_interval)

    async def observed_usage(self, usage, model: str, *, stream: bool):
        return await with_router_usage(usage, model, self._log_db, stream=stream) if self._log_db else usage

    async def aclose(self) -> None:
        await self._http.aclose()

    async def list_models(self) -> list[str]:
        response = await self._http.get("models")
        response.raise_for_status()
        return sorted(item["id"] for item in response.json()["data"])

    async def send_chat(
        self,
        payload: dict,
        *,
        context: dict,
        attempt: int,
        stream: bool,
        trace_content: bool,
        trace,
        log_event: Callable[..., None],
        trace_event: Callable[..., None],
    ) -> httpx.Response:
        if not stream:
            return await self._http.post(
                "chat/completions",
                json=payload,
                **({"timeout": None} if context.get("unlimited_timeout") else {}),
            )

        text, tool_text = PublicText(trace), PublicText(trace)
        chunk = 1
        completed = False
        # Deltas are the hot path: join them to the attempt by llm_call_id instead of
        # repeating the provenance snapshot (~7 KB) on every few characters.
        slim = {key: value for key, value in context.items() if key not in ("provenance", "model_settings")}
        pending = {"llm_output_delta": "", "llm_tool_call_delta": ""}
        flushed = float("-inf")
        interval = self._interval()

        def publish(delta="", *, final=False, tool=False):
            nonlocal chunk, flushed
            if not trace_content:
                return
            pending["llm_tool_call_delta" if tool else "llm_output_delta"] += (
                tool_text if tool else text
            ).feed(delta, final=final)
            # The first delta goes out at once; later ones are batched per interval.
            if not final and time.monotonic() - flushed < interval:
                return
            for event, safe in pending.items():
                if safe:
                    chunk += 1
                    trace_event(slim, event, attempt=attempt, chunk=chunk, text=safe)
                    pending[event] = ""
                    flushed = time.monotonic()

        log_event(context, event="llm_stream_started", attempt=attempt, chunk=chunk)
        chunk += 1
        # shortcut: no documented public-summary mapping for 9router; add only with provider evidence.
        trace_event(
            context,
            "llm_public_summary",
            attempt=attempt,
            chunk=chunk,
            text="Summary unavailable",
            supported=False,
        )
        try:
            async with self._http.stream(
                "POST",
                "chat/completions",
                json=payload,
                **({"timeout": None} if context.get("unlimited_timeout") else {}),
            ) as response:
                response.raise_for_status()
                data = await assemble(response, publish)
                publish(final=True, tool=True)
                publish(final=True)
                completed = True
                return httpx.Response(response.status_code, json=data, request=response.request)
        finally:
            # Incomplete buffered text is discarded on errors/cancellation.
            log_event(context, event="llm_stream_ended", attempt=attempt, chunk=chunk + 1, completed=completed)


class NaceAIProvider:
    """NaceAI SystemOne decision provider (POST /v1/systemone, e.g. drex-max-v1.2)."""

    provider_name = "naceai"
    supports_token_usage = False

    def __init__(
        self,
        endpoint: EffectiveTierConfig,
        *,
        transport=None,
        delta_interval: float | Callable[[], float] = DEFAULT_DELTA_INTERVAL_SECONDS,
        client_header: str = NACE_CLIENT_HEADER,
    ) -> None:
        del delta_interval
        key = endpoint.api_key.get_secret_value()
        headers = {"X-Nace-Client": client_header}
        if key:
            headers["Authorization"] = f"Bearer {key}"
        self._default_model = endpoint.model
        self._http = httpx.AsyncClient(
            base_url=endpoint.base_url + "/",
            timeout=endpoint.timeout_seconds,
            headers=headers,
            transport=transport,
            trust_env=False,
        )

    async def aclose(self) -> None:
        await self._http.aclose()

    async def list_models(self) -> list[str]:
        try:
            response = await self._http.get("models")
            response.raise_for_status()
            return sorted(item["id"] for item in response.json()["data"])
        except httpx.HTTPStatusError as exc:
            if exc.response.status_code in {404, 405} and self._default_model:
                return [self._default_model]
            raise

    async def evaluate(
        self,
        *,
        state: Any,
        questions: dict[str, dict[str, Any]],
        model: str | None = None,
        unlimited_timeout: bool = False,
    ) -> httpx.Response:
        body = {
            "model": model or self._default_model,
            "state": state,
            "questions": questions,
        }
        return await self._http.post(
            "systemone",
            json=body,
            **({"timeout": None} if unlimited_timeout else {}),
        )

    async def send_chat(
        self,
        payload: dict,
        *,
        context: dict,
        attempt: int,
        stream: bool,
        trace_content: bool,
        trace,
        log_event: Callable[..., None],
        trace_event: Callable[..., None],
    ) -> httpx.Response:
        del attempt, stream, trace_content, trace, log_event, trace_event
        systemone_body, mode, meta = build_systemone_request(payload, context)
        response = await self.evaluate(
            state=systemone_body["state"],
            questions=systemone_body["questions"],
            model=systemone_body["model"],
            unlimited_timeout=bool(context.get("unlimited_timeout")),
        )
        if response.is_error:
            return response
        try:
            raw = response.json()
            converted = answers_to_completion_payload(
                raw,
                model=systemone_body["model"],
                mode=mode,
                meta=meta,
            )
        except (ValueError, KeyError, TypeError):
            return httpx.Response(response.status_code, json={"invalid_naceai_response": True}, request=response.request)
        return httpx.Response(response.status_code, json=converted, request=response.request)


PROVIDERS: dict[str, type[NineRouterProvider | NaceAIProvider]] = {
    "9router": NineRouterProvider,
    "naceai": NaceAIProvider,
}


def create_provider(
    endpoint: EffectiveTierConfig,
    *,
    transport=None,
    delta_interval: float | Callable[[], float] = DEFAULT_DELTA_INTERVAL_SECONDS,
) -> LLMProvider:
    """Instantiate the configured provider adapter for a Reasoning or Decision endpoint."""
    cls = PROVIDERS.get(endpoint.provider)
    if cls is None:
        raise ValueError(f"Unsupported LLM provider {endpoint.provider!r}")
    return cls(endpoint, transport=transport, delta_interval=delta_interval)
