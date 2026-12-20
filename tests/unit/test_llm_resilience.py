import asyncio
from unittest.mock import AsyncMock

import pytest

from execution.circuit_breaker import (
    CircuitBreaker,
    CircuitBreakerConfig,
    CircuitState,
)
from llm import LLMConfig, LLMErrorCategory, LLMMessage, LLMProvider, LLMResponse
from llm.providers.base import classify_provider_error
from llm.providers.mock import MockLLMProvider
from llm.router import LLMRouter, RouteConfig
from observability import cost_tracker
from llm.guardrails import retry as retry_module


def failed_response(
    category: LLMErrorCategory,
    retry_after: float | None = None,
) -> LLMResponse:
    return LLMResponse(
        content="",
        model="mock-model",
        provider="mock",
        tokens_used=0,
        cost_usd=0.0,
        metadata={"error_type": "test"},
        success=False,
        error="provider failed",
        error_category=category,
        retry_after=retry_after,
    )


@pytest.mark.asyncio
async def test_router_retries_transient_failures_then_succeeds():
    provider = MockLLMProvider()
    success = LLMResponse(
        content="ok",
        model="mock-model",
        provider="mock",
        tokens_used=5,
        cost_usd=0.01,
        metadata={"input_tokens": 2, "output_tokens": 3},
    )
    provider.complete = AsyncMock(
        side_effect=[
            failed_response(LLMErrorCategory.RATE_LIMIT),
            success,
        ]
    )
    router = LLMRouter(
        {LLMProvider.OPENAI: provider},
        RouteConfig(
            max_retries=1,
            retry_initial_delay=0,
            retry_max_delay=0,
        ),
    )

    response = await router.complete([LLMMessage("user", "hello")])

    assert response.success
    assert provider.complete.await_count == 2


@pytest.mark.asyncio
async def test_router_honors_bounded_provider_retry_after(monkeypatch):
    provider = MockLLMProvider()
    success = LLMResponse(
        content="ok",
        model="mock-model",
        provider="mock",
        tokens_used=0,
        cost_usd=0.0,
        metadata={},
    )
    provider.complete = AsyncMock(
        side_effect=[
            failed_response(LLMErrorCategory.RATE_LIMIT, retry_after=10),
            success,
        ]
    )
    delays = []

    async def record_sleep(delay):
        delays.append(delay)

    monkeypatch.setattr(retry_module.asyncio, "sleep", record_sleep)
    router = LLMRouter(
        {LLMProvider.OPENAI: provider},
        RouteConfig(
            max_retries=1,
            retry_initial_delay=0.01,
            retry_max_delay=0.01,
        ),
    )

    response = await router.complete([LLMMessage("user", "hello")])

    assert response.success
    assert delays == [0.01]


@pytest.mark.asyncio
async def test_router_does_not_retry_permanent_provider_errors():
    provider = MockLLMProvider()
    provider.complete = AsyncMock(
        return_value=failed_response(LLMErrorCategory.AUTHENTICATION)
    )
    router = LLMRouter(
        {LLMProvider.OPENAI: provider},
        RouteConfig(max_retries=3, retry_initial_delay=0),
    )

    response = await router.complete([LLMMessage("user", "hello")])

    assert not response.success
    assert provider.complete.await_count == 1


def test_provider_specific_error_classification():
    class OverloadedError(Exception):
        pass

    class RateLimitError(Exception):
        status_code = 429
        response = type("Response", (), {"headers": {"retry-after": "4.5"}})()

    anthropic_category, _ = classify_provider_error(
        "anthropic", OverloadedError("busy")
    )
    openai_category, _ = classify_provider_error("openai", OverloadedError("busy"))
    rate_category, retry_after = classify_provider_error(
        "openai", RateLimitError("rate limited")
    )

    assert anthropic_category == LLMErrorCategory.TRANSIENT
    assert openai_category == LLMErrorCategory.UNKNOWN
    assert rate_category == LLMErrorCategory.RATE_LIMIT
    assert retry_after == 4.5


@pytest.mark.asyncio
async def test_router_applies_total_timeout_to_provider_calls():
    provider = MockLLMProvider()

    async def slow_call(*args, **kwargs):
        await asyncio.sleep(0.1)
        return await MockLLMProvider.complete(provider, *args, **kwargs)

    provider.complete = AsyncMock(side_effect=slow_call)
    router = LLMRouter(
        {LLMProvider.OPENAI: provider},
        RouteConfig(timeout=1, max_retries=0),
    )

    response = await router.complete(
        [LLMMessage("user", "hello")],
        LLMConfig(model="mock-model", timeout=0.01),
    )

    assert not response.success
    assert response.error_category == LLMErrorCategory.TIMEOUT


@pytest.mark.asyncio
async def test_router_opens_provider_circuit_after_threshold():
    provider = MockLLMProvider()
    provider.complete = AsyncMock(
        return_value=failed_response(LLMErrorCategory.AUTHENTICATION)
    )
    router = LLMRouter(
        {LLMProvider.OPENAI: provider},
        RouteConfig(
            max_retries=0,
            circuit_failure_threshold=2,
            circuit_recovery_timeout=60,
        ),
    )
    messages = [LLMMessage("user", "hello")]

    await router.complete(messages)
    await router.complete(messages)
    result = await router.complete(messages)

    assert provider.complete.await_count == 2
    assert router.get_provider_stats()["openai"]["state"] == CircuitState.OPEN.value
    assert "Circuit breaker" in result.error


@pytest.mark.asyncio
async def test_circuit_breaker_allows_recovery_probe():
    breaker = CircuitBreaker(
        "test",
        CircuitBreakerConfig(failure_threshold=1, success_threshold=1, timeout=0.01),
    )

    async def fail():
        raise RuntimeError("unavailable")

    with pytest.raises(RuntimeError):
        await breaker.call(fail)

    await asyncio.sleep(0.02)
    assert await breaker.call(asyncio.sleep, 0) is None
    assert breaker.get_state() == CircuitState.CLOSED


def test_cost_tracking_uses_exact_usage_and_reported_cost(monkeypatch):
    token_counts = []
    costs = []
    monkeypatch.setattr(
        cost_tracker,
        "increment_llm_token_count",
        lambda provider, model, token_type, count: token_counts.append(
            (token_type, count)
        ),
    )
    monkeypatch.setattr(
        cost_tracker,
        "increment_llm_cost",
        lambda provider, model, cost: costs.append(cost),
    )
    response = LLMResponse(
        content="ok",
        model="mock-model",
        provider="mock",
        tokens_used=10,
        cost_usd=0.42,
        metadata={"input_tokens": 7, "output_tokens": 3},
    )

    cost_tracker.track_llm_response("mock", "mock-model", response)

    assert token_counts == [("input", 7), ("output", 3)]
    assert costs == [0.42]


def test_cost_tracking_does_not_record_unknown_pricing_as_zero(monkeypatch):
    costs = []
    monkeypatch.setattr(
        cost_tracker,
        "increment_llm_token_count",
        lambda *args: None,
    )
    monkeypatch.setattr(
        cost_tracker,
        "increment_llm_cost",
        lambda provider, model, cost: costs.append(cost),
    )
    response = LLMResponse(
        content="ok",
        model="unknown-model",
        provider="openai",
        tokens_used=10,
        cost_usd=0.0,
        metadata={
            "input_tokens": 7,
            "output_tokens": 3,
            "cost_pricing_available": False,
        },
    )

    cost_tracker.track_llm_response("openai", "unknown-model", response)

    assert costs == []
