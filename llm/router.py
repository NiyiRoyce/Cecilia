# LLM router
"""LLM router with provider fallbacks and resilience controls."""

import asyncio
from dataclasses import dataclass, replace
from typing import Dict, List, Optional, Union
from enum import Enum

from execution.circuit_breaker import (
    CircuitBreaker,
    CircuitBreakerConfig,
    CircuitBreakerOpen,
)
from llm.providers.base import (
    BaseLLMProvider,
    LLMErrorCategory,
    LLMConfig,
    LLMMessage,
    LLMResponse,
    LLMProvider,
    classify_provider_error,
)
from llm.guardrails.retry import RetryConfig, RetryError, RetryHandler

from observability.cost_tracker import track_llm_response
from observability.metrics import increment_llm_request_count


class RoutingStrategy(str, Enum):
    """Routing strategies for LLM selection."""

    COST = "cost"  # Choose cheapest option
    LATENCY = "latency"  # Choose fastest option
    QUALITY = "quality"  # Choose most capable model
    PRIMARY = "primary"  # Always use primary provider


@dataclass
class RouteConfig:
    """Configuration for LLM routing."""

    strategy: RoutingStrategy = RoutingStrategy.PRIMARY
    primary_provider: LLMProvider = LLMProvider.OPENAI
    fallback_providers: Optional[List[LLMProvider]] = None
    max_retries: int = 2
    timeout: int = 30
    retry_initial_delay: float = 0.25
    retry_max_delay: float = 5.0
    circuit_failure_threshold: int = 5
    circuit_recovery_timeout: float = 30.0


class _ProviderResponseError(Exception):
    """Internal wrapper allowing failed responses to pass through retry policy."""

    def __init__(self, response: LLMResponse):
        self.response = response
        self.retry_after = response.retry_after
        super().__init__(response.error or "Provider request failed")


class LLMRouter:
    """
    Routes LLM requests to appropriate providers with fallback support.
    """

    def __init__(
        self,
        providers: Dict[LLMProvider, BaseLLMProvider],
        route_config: Optional[RouteConfig] = None,
    ):
        self.providers = providers
        self.config = route_config or RouteConfig()
        self._circuit_breakers: Dict[LLMProvider, CircuitBreaker] = {
            provider: CircuitBreaker(
                name=f"llm:{provider.value}",
                config=CircuitBreakerConfig(
                    failure_threshold=self.config.circuit_failure_threshold,
                    timeout=self.config.circuit_recovery_timeout,
                    success_threshold=1,
                ),
            )
            for provider in providers
        }

    async def complete(
        self,
        messages: List[LLMMessage],
        llm_config: Optional[LLMConfig] = None,
        route_config: Optional[RouteConfig] = None,
    ) -> LLMResponse:
        """
        Route completion request to appropriate provider with fallbacks.
        """
        cfg = route_config or self.config
        deadline = min(
            cfg.timeout,
            llm_config.timeout if llm_config is not None else cfg.timeout,
        )
        try:
            return await asyncio.wait_for(
                self._complete_with_fallback(messages, llm_config, cfg),
                timeout=deadline,
            )
        except asyncio.TimeoutError:
            return LLMResponse(
                content="",
                model="unknown",
                provider="none",
                tokens_used=0,
                cost_usd=0.0,
                metadata={"all_providers_failed": True},
                success=False,
                error=f"LLM request timeout: exceeded its {deadline}s deadline",
                error_category=LLMErrorCategory.TIMEOUT,
            )

    async def _complete_with_fallback(
        self,
        messages: List[LLMMessage],
        llm_config: Optional[LLMConfig],
        config: RouteConfig,
    ) -> LLMResponse:
        last_response: Optional[LLMResponse] = None
        provider_order = self._determine_provider_order(config)

        for provider_name in provider_order:
            provider = self.providers.get(provider_name)
            if provider is None:
                continue

            provider_config = replace(
                llm_config or LLMConfig(model=provider.default_model),
                timeout=min(
                    config.timeout,
                    llm_config.timeout if llm_config is not None else config.timeout,
                ),
            )
            response = await self._complete_with_provider(
                provider_name, provider, messages, provider_config, config
            )
            if response.success:
                increment_llm_request_count(provider_name.value, response.model)
                track_llm_response(provider_name.value, response.model, response)
                return response
            last_response = response

        if last_response is None:
            error = "No configured providers were available"
            metadata = {"all_providers_failed": True}
        else:
            error = f"All providers failed. Last error: {last_response.error}"
            metadata = {
                **last_response.metadata,
                "all_providers_failed": True,
            }
        return LLMResponse(
            content="",
            model="unknown",
            provider="none",
            tokens_used=0,
            cost_usd=0.0,
            metadata=metadata,
            success=False,
            error=error,
            error_category=(
                last_response.error_category if last_response is not None else None
            ),
        )

    async def _complete_with_provider(
        self,
        provider_name: LLMProvider,
        provider: BaseLLMProvider,
        messages: List[LLMMessage],
        llm_config: LLMConfig,
        route_config: RouteConfig,
    ) -> LLMResponse:
        breaker = self._circuit_breakers.setdefault(
            provider_name,
            CircuitBreaker(
                name=f"llm:{provider_name.value}",
                config=CircuitBreakerConfig(
                    failure_threshold=route_config.circuit_failure_threshold,
                    timeout=route_config.circuit_recovery_timeout,
                    success_threshold=1,
                ),
            ),
        )

        async def call_provider() -> LLMResponse:
            response = await provider.complete(messages, llm_config)
            if not response.success:
                raise _ProviderResponseError(response)
            return response

        def should_retry(error: Exception) -> bool:
            if isinstance(error, _ProviderResponseError):
                category = error.response.error_category
                if isinstance(category, str):
                    try:
                        category = LLMErrorCategory(category)
                    except ValueError:
                        return False
                return bool(category and category.retryable)
            category, _ = classify_provider_error(provider_name.value, error)
            return category.retryable

        retry_handler = RetryHandler(
            RetryConfig(
                max_attempts=max(1, route_config.max_retries + 1),
                initial_delay=route_config.retry_initial_delay,
                max_delay=route_config.retry_max_delay,
                jitter=True,
                retry_predicate=should_retry,
            )
        )
        try:
            return await retry_handler.execute(
                breaker.call, call_provider
            )
        except RetryError as exc:
            return self._failure_response(
                provider_name, provider, llm_config.model, exc.last_error
            )
        except CircuitBreakerOpen as exc:
            return LLMResponse(
                content="",
                model=llm_config.model,
                provider=provider_name,
                tokens_used=0,
                cost_usd=0.0,
                metadata={"circuit_open": True},
                success=False,
                error=str(exc),
                error_category=LLMErrorCategory.TRANSIENT,
            )
        except Exception as exc:
            return self._failure_response(
                provider_name, provider, llm_config.model, exc
            )

    @staticmethod
    def _failure_response(
        provider_name: LLMProvider,
        provider: BaseLLMProvider,
        model: str,
        error: Optional[Union[Exception, BaseException]],
    ) -> LLMResponse:
        if isinstance(error, _ProviderResponseError):
            return error.response
        if isinstance(error, Exception):
            return provider._create_error_response(model, error)
        return LLMResponse(
            content="",
            model=model,
            provider=provider_name,
            tokens_used=0,
            cost_usd=0.0,
            metadata={"error_type": "unknown"},
            success=False,
            error=str(error or "Provider request failed"),
            error_category=LLMErrorCategory.UNKNOWN,
        )

    def _determine_provider_order(self, config: RouteConfig) -> List[LLMProvider]:
        """Determine provider order based on routing strategy."""
        if config.strategy == RoutingStrategy.PRIMARY:
            order = [config.primary_provider]
            if config.fallback_providers:
                order.extend(config.fallback_providers)
            return order

        elif config.strategy == RoutingStrategy.COST:
            # Order by cost (cheapest first)
            return [
                LLMProvider.OPENAI,  # gpt-4o-mini is cheapest
                LLMProvider.ANTHROPIC,
            ]

        elif config.strategy == RoutingStrategy.QUALITY:
            # Order by quality
            return [
                LLMProvider.ANTHROPIC,  # Claude Sonnet 4.5 is best
                LLMProvider.OPENAI,
            ]

        else:  # LATENCY
            return [
                LLMProvider.OPENAI,  # Generally faster
                LLMProvider.ANTHROPIC,
            ]

    async def complete_with_retry(
        self,
        messages: List[LLMMessage],
        llm_config: Optional[LLMConfig] = None,
        max_retries: int = 3,
    ) -> LLMResponse:
        """Complete with bounded, jittered retries for retryable failures."""
        retry_count = max(0, max_retries - 1)
        config = replace(self.config, max_retries=retry_count)
        return await self.complete(messages, llm_config, route_config=config)

    def get_provider_stats(self) -> Dict:
        """Get circuit state and counters for monitoring."""
        return {
            provider.value: {
                "state": breaker.get_state().value,
                "failed_calls": breaker.get_metrics().failed_calls,
                "rejected_calls": breaker.get_metrics().rejected_calls,
            }
            for provider in LLMProvider
            if (breaker := self._circuit_breakers.get(provider)) is not None
        }
