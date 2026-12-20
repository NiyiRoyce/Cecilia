"""Base LLM provider interface."""

from abc import ABC, abstractmethod
from dataclasses import dataclass
from typing import Any, Dict, List, Optional
from enum import Enum


class LLMProvider(str, Enum):
    """Supported LLM providers."""

    OPENAI = "openai"
    ANTHROPIC = "anthropic"
    LOCAL = "local"


class LLMErrorCategory(str, Enum):
    """Normalized categories for provider errors."""

    TIMEOUT = "timeout"
    RATE_LIMIT = "rate_limit"
    TRANSIENT = "transient"
    AUTHENTICATION = "authentication"
    INVALID_REQUEST = "invalid_request"
    UNKNOWN = "unknown"

    @property
    def retryable(self) -> bool:
        return self in {
            LLMErrorCategory.TIMEOUT,
            LLMErrorCategory.RATE_LIMIT,
            LLMErrorCategory.TRANSIENT,
        }


def classify_provider_error(
    provider: str, error: Exception
) -> tuple[LLMErrorCategory, Optional[float]]:
    """Classify common OpenAI and Anthropic transport/API errors."""
    error_name = type(error).__name__.lower()
    message = str(error).lower()
    provider_error_types = {
        "openai": {
            LLMErrorCategory.TIMEOUT: {"apitimeouterror"},
            LLMErrorCategory.RATE_LIMIT: {"ratelimiterror"},
            LLMErrorCategory.TRANSIENT: {
                "apiconnectionerror",
                "internalservererror",
            },
            LLMErrorCategory.AUTHENTICATION: {
                "authenticationerror",
                "permissiondeniederror",
            },
            LLMErrorCategory.INVALID_REQUEST: {"badrequesterror"},
        },
        "anthropic": {
            LLMErrorCategory.TIMEOUT: {"apitimeouterror"},
            LLMErrorCategory.RATE_LIMIT: {"ratelimiterror"},
            LLMErrorCategory.TRANSIENT: {
                "apiconnectionerror",
                "internalservererror",
                "overloadederror",
            },
            LLMErrorCategory.AUTHENTICATION: {
                "authenticationerror",
                "permissiondeniederror",
            },
            LLMErrorCategory.INVALID_REQUEST: {"badrequesterror"},
        },
    }
    response = getattr(error, "response", None)
    status_code = getattr(error, "status_code", None) or getattr(
        response, "status_code", None
    )
    retry_after = None
    headers = getattr(response, "headers", None)
    if headers:
        try:
            retry_after_value = headers.get("retry-after")
            if retry_after_value is not None:
                retry_after = max(0.0, float(retry_after_value))
        except (TypeError, ValueError):
            retry_after = None

    provider_types = provider_error_types.get(provider.lower(), {})
    for category, error_types in provider_types.items():
        if error_name in error_types:
            return category, retry_after

    if (
        "timeout" in error_name
        or "timed out" in message
        or "timeout" in message
    ):
        return LLMErrorCategory.TIMEOUT, retry_after

    if (
        status_code == 429
        or "ratelimit" in error_name.replace("_", "")
        or "rate limit" in message
        or "too many requests" in message
    ):
        return LLMErrorCategory.RATE_LIMIT, retry_after

    if (
        "connection" in error_name
        or "network" in error_name
        or "connection reset" in message
        or "temporarily unavailable" in message
    ):
        return LLMErrorCategory.TRANSIENT, retry_after

    if status_code in {408, 425} or (
        isinstance(status_code, int) and status_code >= 500
    ):
        return LLMErrorCategory.TRANSIENT, retry_after

    if status_code in {401, 403} or any(
        name in error_name for name in ("authentication", "permissiondenied")
    ):
        return LLMErrorCategory.AUTHENTICATION, retry_after

    if status_code in {400, 404, 422} or any(
        name in error_name for name in ("badrequest", "invalidrequest")
    ):
        return LLMErrorCategory.INVALID_REQUEST, retry_after

    return LLMErrorCategory.UNKNOWN, retry_after


@dataclass
class LLMMessage:
    """Structured message for LLM conversations."""

    role: str  # "system", "user", "assistant"
    content: str


@dataclass
class LLMResponse:
    """Standardized LLM response."""

    content: str
    model: str
    provider: str
    tokens_used: int
    cost_usd: float
    metadata: Dict[str, Any]
    success: bool = True
    error: Optional[str] = None
    error_category: Optional[LLMErrorCategory] = None
    retry_after: Optional[float] = None


@dataclass
class LLMConfig:
    """Configuration for LLM calls."""

    model: str
    temperature: float = 0.7
    max_tokens: int = 1000
    top_p: float = 1.0
    frequency_penalty: float = 0.0
    presence_penalty: float = 0.0
    stop_sequences: Optional[List[str]] = None
    json_mode: bool = False
    timeout: int = 30


class BaseLLMProvider(ABC):
    """Abstract base class for LLM providers."""

    def __init__(self, api_key: str, default_model: str):
        self.api_key = api_key
        self.default_model = default_model

    @abstractmethod
    async def complete(
        self,
        messages: List[LLMMessage],
        config: Optional[LLMConfig] = None,
    ) -> LLMResponse:
        """Generate completion from messages."""
        pass

    @abstractmethod
    def estimate_cost(self, tokens: int, model: str) -> float:
        """Estimate cost in USD for token usage."""
        pass

    @abstractmethod
    def count_tokens(self, text: str, model: str) -> int:
        """Count tokens in text for given model."""
        pass

    def _create_default_config(
        self, overrides: Optional[LLMConfig] = None
    ) -> LLMConfig:
        """Create config with defaults and overrides."""
        if overrides:
            return overrides
        return LLMConfig(model=self.default_model)

    def _create_error_response(
        self, model: str, error: Exception
    ) -> LLMResponse:
        """Create a failed response with normalized provider error details."""
        category, retry_after = classify_provider_error(
            self.provider_name.value if hasattr(self, "provider_name") else "unknown",
            error,
        )
        return LLMResponse(
            content="",
            model=model,
            provider=getattr(self, "provider_name", "unknown"),
            tokens_used=0,
            cost_usd=0.0,
            metadata={
                "error_type": type(error).__name__,
                "error_category": category.value,
            },
            success=False,
            error=str(error),
            error_category=category,
            retry_after=retry_after,
        )
