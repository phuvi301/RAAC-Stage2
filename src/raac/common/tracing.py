"""Append-only JSONL events with redaction applied before serialization."""

import json
import logging
import re
from copy import deepcopy
from datetime import UTC, datetime
from pathlib import Path

SECRET_FIELDS = {"apikey", "authorization", "password", "passwd", "accesstoken",
                 "refreshtoken", "clientsecret", "privatekey", "secret"}

# High-frequency / sub-lifecycle events that link back to run_started / agent_started / llm_call
# via run_id, agent_call_id, and llm_call_id instead of repeating the ~10 KB provenance snapshot.
SLIM_PROVENANCE_EVENTS = frozenset({
    "checkpoint_timing",
    "lifecycle_transition",
    "tool_call_started",
    "tool_call_completed",
    "llm_stream_started",
    "llm_stream_ended",
    "llm_public_summary",
    "llm_request",
    "llm_response",
    "llm_output_delta",
    "llm_tool_call_delta",
    "context_compacted",
    "context_metrics",
})

_NON_ALPHA_RE = re.compile(r"[^a-z]")
_PRIVATE_KEY_RE = re.compile(
    r"-----BEGIN [^-]*PRIVATE KEY-----.*?(?:-----END [^-]*PRIVATE KEY-----|$)",
    flags=re.DOTALL,
)
_BEARER_RE = re.compile(r"\bBearer\s+[A-Za-z0-9._~+/=-]+", flags=re.IGNORECASE)
_SK_RE = re.compile(r"\bsk-[A-Za-z0-9_-]{8,}")
_KV_SECRET_RE = re.compile(
    r"\b(api[_-]?key|authorization|password|passwd|access[_-]?token|refresh[_-]?token|client[_-]?secret)\b"
    r"(\s*[\"']?\s*[:=]\s*)(?:\"[^\"\r\n]*\"|'[^'\r\n]*'|[^\s,;]+)",
    flags=re.IGNORECASE,
)


class JSONLTrace:
    def __init__(self, path: Path, *, secrets=(), subscriber=None):
        self.path = Path(path)
        self.secrets = tuple(secret for secret in secrets if secret)
        self.sequence = 0
        self.subscriber = subscriber
        self._dir_ready = False

    def _text(self, value: str) -> str:
        for secret in self.secrets:
            if secret in value:
                value = value.replace(secret, "[REDACTED]")
        if "-----BEGIN " in value:
            value = _PRIVATE_KEY_RE.sub("[REDACTED PRIVATE KEY]", value)
        if " " in value and len(value) >= 8 and "bearer" in value.lower():
            value = _BEARER_RE.sub("Bearer [REDACTED]", value)
        if "sk-" in value:
            value = _SK_RE.sub("[REDACTED]", value)
        if ":" in value or "=" in value:
            value = _KV_SECRET_RE.sub(r"\1\2[REDACTED]", value)
        return value

    def redact_checked(self, value):
        """Redact secrets in a single pass and report whether any value changed."""
        if isinstance(value, dict):
            changed = False
            out = {}
            for key, item in value.items():
                key_str = str(key)
                redacted_key = self._text(key_str)
                if redacted_key != key_str:
                    changed = True
                if _NON_ALPHA_RE.sub("", key_str.lower()) in SECRET_FIELDS:
                    out[redacted_key] = "[REDACTED]"
                    if item != "[REDACTED]":
                        changed = True
                else:
                    redacted_item, item_changed = self.redact_checked(item)
                    out[redacted_key] = redacted_item
                    if item_changed:
                        changed = True
            return out, changed
        if isinstance(value, (list, tuple)):
            changed = False
            out = []
            for item in value:
                redacted_item, item_changed = self.redact_checked(item)
                out.append(redacted_item)
                if item_changed:
                    changed = True
            return out, changed
        if isinstance(value, str):
            # Tool arguments and user messages often contain nested JSON strings.
            stripped = value.lstrip()
            if stripped.startswith(("{", "[")):
                try:
                    nested = json.loads(value)
                except (ValueError, RecursionError):
                    pass
                else:
                    redacted_nested, nested_changed = self.redact_checked(nested)
                    if not nested_changed:
                        return value, False
                    return json.dumps(redacted_nested, ensure_ascii=False), True
            redacted = self._text(value)
            return redacted, redacted != value
        return value, False

    def redact(self, value):
        if isinstance(value, dict):
            return {self._text(str(key)): (
                "[REDACTED]" if _NON_ALPHA_RE.sub("", str(key).lower()) in SECRET_FIELDS
                else self.redact(item)
            ) for key, item in value.items()}
        if isinstance(value, (list, tuple)):
            return [self.redact(item) for item in value]
        if isinstance(value, str):
            # Tool arguments and user messages often contain nested JSON strings.
            if value.lstrip().startswith(("{", "[")):
                try:
                    nested = json.loads(value)
                except (ValueError, RecursionError):
                    pass
                else:
                    return json.dumps(self.redact(nested), ensure_ascii=False)
            return self._text(value)
        return value

    def emit(self, context: dict, **event):
        self.sequence += 1
        if event.get("event") in SLIM_PROVENANCE_EVENTS and "provenance" not in event and "provenance" in context:
            base = {key: value for key, value in context.items() if key != "provenance"}
        else:
            base = context
        record, _ = self.redact_checked({
            **base,
            **event,
            "timestamp": datetime.now(UTC).isoformat(),
            "sequence": self.sequence,
            "trace_version": "1",
        })
        if not self._dir_ready:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            self._dir_ready = True
        with self.path.open("a", encoding="utf-8") as stream:
            stream.write(json.dumps(record, ensure_ascii=False) + "\n")
        if self.subscriber is not None:
            try:
                self.subscriber(deepcopy(record))
            except Exception:  # noqa: BLE001 -- subscribers cannot affect the runtime
                # A display failure must never change execution or expose payloads.
                logging.getLogger(__name__).warning("Trace subscriber failed")
