"""Central LLM settings for Reasoning and Decision models; secrets come from environment only."""

from __future__ import annotations

import os
import re
from pathlib import Path
from typing import Annotated, Literal
from urllib.parse import urlsplit

import yaml
from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    SecretStr,
    StringConstraints,
    field_validator,
    model_validator,
)

ProfileRef = Annotated[str, StringConstraints(pattern=r"^[a-z][a-z0-9_]*$")]
ModelID = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1)]
ModelKind = Literal["reasoning", "decision"]

SUPPORTED_PROVIDERS: frozenset[str] = frozenset({"9router", "naceai"})
PROVIDER_ALIASES: dict[str, str] = {
    "nace": "naceai",
    "nace-ai": "naceai",
    "nace_ai": "naceai",
}
DECISION_ROLES: frozenset[str] = frozenset({
    "router",
    "hub",
    "requirement_analyzer",
    "team_manager",
    "coordinator",
})
DEFAULT_BASE_URL = "http://127.0.0.1:20128/v1"
NACE_DEFAULT_BASE_URL = "https://console.nace.ai/v1"


def infer_model_kind(role_id: str | None = None, *, model_kind: str | None = None) -> ModelKind:
    """Resolve explicit model_kind or infer it from a role identifier."""
    if model_kind is not None:
        normalized = str(model_kind).strip().lower()
        if normalized not in {"reasoning", "decision"}:
            raise ValueError(f"Unknown model kind {model_kind!r}; expected 'reasoning' or 'decision'")
        return normalized  # type: ignore[return-value]
    if role_id is not None:
        normalized_role = str(role_id).strip().lower()
        if normalized_role in DECISION_ROLES:
            return "decision"
    return "reasoning"


def _validate_base_url(value: str, env_name: str = "LLM_BASE_URL") -> str:
    url = urlsplit(value)
    if url.scheme not in ("http", "https") or not url.hostname:
        raise ValueError(f"{env_name} must be an HTTP(S) API base URL")
    if url.username or url.password or url.query or url.fragment:
        raise ValueError("Credentials/query parameters are not allowed in the API URL")
    return value.rstrip("/")


def _validate_provider(value: str) -> str:
    provider = PROVIDER_ALIASES.get(value.strip().lower(), value.strip().lower())
    if provider not in SUPPORTED_PROVIDERS:
        raise ValueError(f"Unsupported LLM provider {value!r}; supported: {sorted(SUPPORTED_PROVIDERS)}")
    return provider


def _default_url_for_provider(provider: str) -> str:
    return NACE_DEFAULT_BASE_URL if provider == "naceai" else DEFAULT_BASE_URL


# Omitted from dumps when unset, so requests, provenance and batch fingerprints stay as they were without it.
ReasoningEffort = Annotated[
    Literal["low", "medium", "high"] | None, Field(exclude_if=lambda value: value is None)]


class ModelProfile(BaseModel):
    """Per-role request overrides; endpoint/auth/retry stay on the tier client."""
    model_config = ConfigDict(extra="forbid", strict=True, frozen=True)

    model: ModelID
    temperature: float | None = Field(default=None, ge=0, le=2, allow_inf_nan=False)
    max_tokens: int | None = Field(default=None, ge=1)
    reasoning_effort: ReasoningEffort = None


class ResolvedModel(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, frozen=True)

    model: ModelID
    temperature: float = Field(ge=0, le=2, allow_inf_nan=False)
    max_tokens: int = Field(ge=1)
    reasoning_effort: ReasoningEffort = None


class ModelTierConfig(BaseModel):
    """Optional configuration overrides for a specific model tier (reasoning or decision)."""
    model_config = ConfigDict(extra="forbid", strict=True)

    provider: str | None = None
    base_url: str | None = None
    model: str | None = None
    temperature: float | None = Field(default=None, ge=0, le=2, allow_inf_nan=False)
    max_tokens: int | None = Field(default=None, ge=1)
    timeout_seconds: float | None = Field(default=None, gt=0)
    max_retries: int | None = Field(default=None, ge=0, le=5)
    backoff_seconds: float | None = Field(default=None, ge=0, le=10)
    invalid_stream_max_retries: int | None = Field(default=None, ge=0, le=10)
    invalid_stream_retry_delay_seconds: float | None = Field(default=None, ge=0, le=300)
    profiles: dict[ProfileRef, ModelProfile] = Field(default_factory=dict)
    api_key: SecretStr | None = Field(default=None, exclude=True, repr=False)

    @field_validator("base_url", mode="before")
    @classmethod
    def _normalize_optional_url(cls, value):
        if isinstance(value, str) and not value.strip():
            return None
        return value

    @field_validator("provider", mode="before")
    @classmethod
    def _normalize_optional_provider(cls, value):
        if isinstance(value, str) and not value.strip():
            return None
        return value

    @model_validator(mode="after")
    def _validate_tier(self):
        if "default" in self.profiles:
            raise ValueError("default is reserved; configure it with top-level model/temperature/max_tokens")
        if self.provider is not None:
            self.provider = _validate_provider(self.provider)
        if self.base_url is not None:
            self.base_url = _validate_base_url(self.base_url)
        return self


class EffectiveTierConfig(BaseModel):
    """Concrete resolved settings for a Reasoning or Decision client/provider."""
    model_config = ConfigDict(extra="forbid", strict=True, frozen=True)

    kind: ModelKind
    provider: str
    base_url: str
    model: str
    temperature: float = Field(ge=0, le=2, allow_inf_nan=False)
    max_tokens: int = Field(ge=1)
    timeout_seconds: float = Field(gt=0)
    max_retries: int = Field(ge=0, le=5)
    backoff_seconds: float = Field(ge=0, le=10)
    invalid_stream_max_retries: int = Field(default=3, ge=0, le=10)
    invalid_stream_retry_delay_seconds: float = Field(default=15.0, ge=0, le=300)
    profiles: dict[ProfileRef, ModelProfile] = Field(default_factory=dict)
    api_key: SecretStr = Field(default=SecretStr(""), exclude=True, repr=False)
    fallback_to_reasoning: bool = False

    def resolve_model(self, ref: str = "default") -> ResolvedModel:
        data = {"model": self.model, "temperature": self.temperature, "max_tokens": self.max_tokens}
        if ref != "default":
            profile = self.profiles.get(ref)
            if profile is None:
                raise ValueError(f"Unknown model profile '{ref}' in configs/llm.yaml")
            data.update(profile.model_dump(exclude_none=True))
        if not data["model"].strip():
            raise ValueError("Fill LLM_MODEL in .env or pass --model for roles using model.ref: default")
        return ResolvedModel.model_validate(data)


class LLMConfig(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    version: str = "llm-v3"
    provider: str = "9router"
    base_url: str = DEFAULT_BASE_URL
    model: str = ""
    temperature: float = Field(default=0.0, ge=0, le=2)
    max_tokens: int = Field(default=4096, ge=1)
    timeout_seconds: float = Field(default=60.0, gt=0)
    max_retries: int = Field(default=2, ge=0, le=5)
    backoff_seconds: float = Field(default=0.5, ge=0, le=10)
    invalid_stream_max_retries: int = Field(default=3, ge=0, le=10)
    invalid_stream_retry_delay_seconds: float = Field(default=15.0, ge=0, le=300)
    profiles: dict[ProfileRef, ModelProfile] = Field(default_factory=dict)
    api_key: SecretStr = Field(default=SecretStr(""), exclude=True, repr=False)
    reasoning: ModelTierConfig | None = None
    decision: ModelTierConfig | None = None

    @model_validator(mode="after")
    def valid_endpoint(self):
        if "default" in self.profiles:
            raise ValueError("default is reserved; configure it with top-level model/temperature/max_tokens")
        self.provider = _validate_provider(self.provider)
        self.base_url = _validate_base_url(self.base_url)
        return self

    def all_secrets(self) -> tuple[str, ...]:
        keys: list[str] = []
        for secret in (
            self.api_key,
            self.reasoning.api_key if self.reasoning else None,
            self.decision.api_key if self.decision else None,
        ):
            val = secret.get_secret_value() if secret is not None else ""
            if val and val not in keys:
                keys.append(val)
        return tuple(keys)

    def effective_reasoning(self) -> EffectiveTierConfig:
        r = self.reasoning
        return EffectiveTierConfig(
            kind="reasoning",
            provider=r.provider if r and r.provider else self.provider,
            base_url=r.base_url if r and r.base_url else self.base_url,
            model=r.model.strip() if r and r.model and r.model.strip() else self.model,
            temperature=r.temperature if r and r.temperature is not None else self.temperature,
            max_tokens=r.max_tokens if r and r.max_tokens is not None else self.max_tokens,
            timeout_seconds=r.timeout_seconds if r and r.timeout_seconds is not None else self.timeout_seconds,
            max_retries=r.max_retries if r and r.max_retries is not None else self.max_retries,
            backoff_seconds=r.backoff_seconds if r and r.backoff_seconds is not None else self.backoff_seconds,
            invalid_stream_max_retries=(
                r.invalid_stream_max_retries
                if r and r.invalid_stream_max_retries is not None
                else self.invalid_stream_max_retries
            ),
            invalid_stream_retry_delay_seconds=(
                r.invalid_stream_retry_delay_seconds
                if r and r.invalid_stream_retry_delay_seconds is not None
                else self.invalid_stream_retry_delay_seconds
            ),
            profiles={**self.profiles, **(r.profiles if r else {})},
            api_key=(r.api_key if r and r.api_key is not None and r.api_key.get_secret_value() else self.api_key),
            fallback_to_reasoning=False,
        )

    def effective_decision(self) -> EffectiveTierConfig:
        """Resolve decision model settings; falls back to reasoning if model or separate-provider secret is missing."""
        reasoning = self.effective_reasoning()
        d = self.decision
        provider = d.provider if d and d.provider else reasoning.provider
        same_provider = provider == reasoning.provider
        has_decision_secret = bool(d and d.api_key is not None and d.api_key.get_secret_value())
        has_decision_model = bool(d and d.model and d.model.strip())
        if not has_decision_model or (not same_provider and not has_decision_secret):
            return EffectiveTierConfig(
                kind="decision",
                provider=reasoning.provider,
                base_url=reasoning.base_url,
                model=reasoning.model,
                temperature=reasoning.temperature,
                max_tokens=reasoning.max_tokens,
                timeout_seconds=d.timeout_seconds if d and d.timeout_seconds is not None else reasoning.timeout_seconds,
                max_retries=d.max_retries if d and d.max_retries is not None else reasoning.max_retries,
                backoff_seconds=d.backoff_seconds if d and d.backoff_seconds is not None else reasoning.backoff_seconds,
                invalid_stream_max_retries=(
                    d.invalid_stream_max_retries
                    if d and d.invalid_stream_max_retries is not None
                    else reasoning.invalid_stream_max_retries
                ),
                invalid_stream_retry_delay_seconds=(
                    d.invalid_stream_retry_delay_seconds
                    if d and d.invalid_stream_retry_delay_seconds is not None
                    else reasoning.invalid_stream_retry_delay_seconds
                ),
                profiles={**reasoning.profiles, **(d.profiles if d else {})},
                api_key=reasoning.api_key,
                fallback_to_reasoning=True,
            )
        assert d is not None and d.model is not None
        base_url = d.base_url or (reasoning.base_url if same_provider else _default_url_for_provider(provider))
        api_key = d.api_key if has_decision_secret else reasoning.api_key
        assert api_key is not None
        return EffectiveTierConfig(
            kind="decision",
            provider=provider,
            base_url=base_url,
            model=d.model.strip(),
            temperature=d.temperature if d.temperature is not None else reasoning.temperature,
            max_tokens=d.max_tokens if d.max_tokens is not None else reasoning.max_tokens,
            timeout_seconds=d.timeout_seconds if d.timeout_seconds is not None else reasoning.timeout_seconds,
            max_retries=d.max_retries if d.max_retries is not None else reasoning.max_retries,
            backoff_seconds=d.backoff_seconds if d.backoff_seconds is not None else reasoning.backoff_seconds,
            invalid_stream_max_retries=(
                d.invalid_stream_max_retries
                if d.invalid_stream_max_retries is not None
                else reasoning.invalid_stream_max_retries
            ),
            invalid_stream_retry_delay_seconds=(
                d.invalid_stream_retry_delay_seconds
                if d.invalid_stream_retry_delay_seconds is not None
                else reasoning.invalid_stream_retry_delay_seconds
            ),
            profiles={**reasoning.profiles, **d.profiles},
            api_key=api_key,
            fallback_to_reasoning=False,
        )

    def effective_for(self, kind: ModelKind) -> EffectiveTierConfig:
        return self.effective_decision() if kind == "decision" else self.effective_reasoning()

    def resolve_model(
        self,
        ref: str = "default",
        *,
        kind: ModelKind | None = None,
        role_id: str | None = None,
    ) -> ResolvedModel:
        target_kind = infer_model_kind(role_id, model_kind=kind)
        return self.effective_for(target_kind).resolve_model(ref)

    def role_ref(self, role_id: str, ref: str) -> str:
        """Role còn `ref: default` mà llm.yaml có profile trùng id role thì dùng profile đó."""
        return role_id if ref == "default" and role_id in self.profiles else ref

    def resolve_role_models(self, refs: dict[str, str]) -> dict[str, ResolvedModel]:
        """Preflight every declared role before workspace access or model calls."""
        resolved = {}
        errors = []
        for role_id, ref in refs.items():
            try:
                resolved[role_id] = self.resolve_model(self.role_ref(role_id, ref), role_id=role_id)
            except ValueError as exc:
                errors.append(f"{role_id}: {exc}")
        if errors:
            raise ValueError("Invalid role models: " + "; ".join(errors))
        return resolved

    def with_role_overrides(self, role_models: dict[str, str] | None) -> tuple[LLMConfig, dict[str, str]]:
        """Trả bản sao LLMConfig bổ sung profile tạm `override_<role_id>` cho các role có model riêng và map
        `{role_id: profile_ref}` để truyền vào AgentRunner. Không sửa đối tượng config gốc."""
        cleaned = {
            str(role_id).strip(): str(model_id).strip()
            for role_id, model_id in (role_models or {}).items()
            if str(role_id).strip() and str(model_id or "").strip()
        }
        if not cleaned:
            return self, {}
        profiles = dict(self.profiles)
        refs: dict[str, str] = {}
        for role_id, model_id in cleaned.items():
            if not re.fullmatch(r"[a-z][a-z0-9_]*", role_id):
                raise ValueError(f"Invalid role id for model override: {role_id!r}")
            ref = f"override_{role_id}"
            profiles[ref] = ModelProfile(model=model_id)
            refs[role_id] = ref
        return self.model_copy(update={"profiles": profiles}), refs


def load_dotenv(path: Path) -> None:
    """Load simple KEY=VALUE lines without expansion or overriding the environment."""
    if not path.exists():
        return
    allowed = {
        "LLM_API_KEY",
        "LLM_BASE_URL",
        "LLM_MODEL",
        "REASONING_LLM_API_KEY",
        "REASONING_LLM_BASE_URL",
        "REASONING_LLM_MODEL",
        "DECISION_LLM_API_KEY",
        "DECISION_LLM_BASE_URL",
        "DECISION_LLM_MODEL",
        "NACE_API_KEY",
    }
    for line in path.read_text(encoding="utf-8-sig").splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        if key.strip() in allowed:
            os.environ.setdefault(key.strip(), value.strip().strip("\"'"))


def _check_no_yaml_secret(section: dict, label: str) -> None:
    if "api_key" in section:
        raise ValueError(f"Set LLM_API_KEY in .env/environment, never in YAML ({label})")


def load_llm_config(
    path: Path,
    *,
    model=None,
    base_url=None,
    decision_model=None,
    decision_base_url=None,
) -> LLMConfig:
    data = yaml.safe_load(path.read_text(encoding="utf-8-sig")) or {}
    _check_no_yaml_secret(data, "top-level")
    for tier_name in ("reasoning", "decision"):
        tier_raw = data.get(tier_name)
        if isinstance(tier_raw, dict):
            _check_no_yaml_secret(tier_raw, tier_name)

    env_reasoning_model = os.getenv("REASONING_LLM_MODEL") or os.getenv("LLM_MODEL")
    env_reasoning_url = os.getenv("REASONING_LLM_BASE_URL") or os.getenv("LLM_BASE_URL")
    env_reasoning_key = os.getenv("REASONING_LLM_API_KEY") or os.getenv("LLM_API_KEY", "")

    reasoning_raw = dict(data.get("reasoning")) if isinstance(data.get("reasoning"), dict) else None
    if reasoning_raw is not None:
        if model or env_reasoning_model:
            reasoning_raw["model"] = model or env_reasoning_model
        if base_url or env_reasoning_url:
            reasoning_raw["base_url"] = base_url or env_reasoning_url
        data["reasoning"] = reasoning_raw

    data["model"] = model or env_reasoning_model or (reasoning_raw.get("model") if reasoning_raw else None) or data.get("model", "")
    data["base_url"] = base_url or env_reasoning_url or (reasoning_raw.get("base_url") if reasoning_raw else None) or data.get(
        "base_url", DEFAULT_BASE_URL,
    )
    data["api_key"] = SecretStr(env_reasoning_key)

    env_decision_model = os.getenv("DECISION_LLM_MODEL")
    env_decision_url = os.getenv("DECISION_LLM_BASE_URL")
    decision_raw = dict(data.get("decision")) if isinstance(data.get("decision"), dict) else None
    raw_dec_provider = decision_raw.get("provider") if decision_raw else None
    dec_provider = _validate_provider(raw_dec_provider) if isinstance(raw_dec_provider, str) and raw_dec_provider.strip() else None
    env_decision_key = os.getenv("DECISION_LLM_API_KEY") or (os.getenv("NACE_API_KEY", "") if dec_provider == "naceai" else "")
    if decision_raw is not None or decision_model or decision_base_url or env_decision_model or env_decision_url or env_decision_key:
        decision_data = dict(decision_raw or {})
        if decision_model or env_decision_model:
            decision_data["model"] = decision_model or env_decision_model
        if decision_base_url or env_decision_url:
            decision_data["base_url"] = decision_base_url or env_decision_url
        if env_decision_key:
            decision_data["api_key"] = SecretStr(env_decision_key)
        data["decision"] = decision_data

    return LLMConfig.model_validate(data)
