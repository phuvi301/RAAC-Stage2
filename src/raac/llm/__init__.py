"""Shared LLM package: Reasoning & Decision clients, config, providers, usage and protocol."""

from .base import (
    BaseModelClient,
    ClientRuntime,
    Completion,
    CompletionFormatError,
    LLMError,
    has_dsml_tool_call,
)
from .client import DELTA_INTERVAL_SECONDS, LLMClient
from .config import (
    DECISION_ROLES,
    NACE_DEFAULT_BASE_URL,
    SUPPORTED_PROVIDERS,
    EffectiveTierConfig,
    LLMConfig,
    ModelKind,
    ModelProfile,
    ModelTierConfig,
    ResolvedModel,
    infer_model_kind,
    load_dotenv,
    load_llm_config,
)
from .decision import DecisionClient
from .providers import (
    PROVIDERS,
    LLMProvider,
    NaceAIProvider,
    NineRouterProvider,
    create_provider,
)
from .reasoning import ReasoningClient
from .usage import UsageTracker, cached_tokens, logged_usage

__all__ = [
    "DECISION_ROLES",
    "DELTA_INTERVAL_SECONDS",
    "NACE_DEFAULT_BASE_URL",
    "PROVIDERS",
    "SUPPORTED_PROVIDERS",
    "BaseModelClient",
    "ClientRuntime",
    "Completion",
    "CompletionFormatError",
    "DecisionClient",
    "EffectiveTierConfig",
    "LLMClient",
    "LLMConfig",
    "LLMError",
    "LLMProvider",
    "ModelKind",
    "ModelProfile",
    "ModelTierConfig",
    "NaceAIProvider",
    "NineRouterProvider",
    "ReasoningClient",
    "ResolvedModel",
    "UsageTracker",
    "cached_tokens",
    "create_provider",
    "has_dsml_tool_call",
    "infer_model_kind",
    "load_dotenv",
    "load_llm_config",
    "logged_usage",
]
