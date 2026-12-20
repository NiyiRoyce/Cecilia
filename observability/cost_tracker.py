"""LLM cost tracking utilities."""

from typing import Any
from observability.metrics import increment_llm_cost, increment_llm_token_count
import logging

logger = logging.getLogger(__name__)

# Cost per 1K tokens (USD), aligned with provider pricing tables.
COST_RATES = {
    "openai": {
        "gpt-4o": {"input": 0.0025, "output": 0.01},
        "gpt-4o-mini": {"input": 0.00015, "output": 0.0006},
        "gpt-4-turbo": {"input": 0.01, "output": 0.03},
        "gpt-3.5-turbo": {"input": 0.0005, "output": 0.0015},
    },
    "anthropic": {
        "claude-3-opus": {"input": 0.015, "output": 0.075},
        "claude-3-sonnet": {"input": 0.003, "output": 0.015},
        "claude-3-haiku": {"input": 0.00025, "output": 0.00125},
        "claude-sonnet-4-5-20250929": {"input": 0.003, "output": 0.015},
        "claude-haiku-4-5-20251001": {"input": 0.0008, "output": 0.004},
        "claude-3-5-sonnet-20241022": {"input": 0.003, "output": 0.015},
        "claude-3-5-haiku-20241022": {"input": 0.0008, "output": 0.004},
    },
}


def calculate_llm_cost(
    provider: str, model: str, input_tokens: int, output_tokens: int
) -> float:
    """
    Calculate the cost of an LLM request.

    Args:
        provider: LLM provider (openai, anthropic)
        model: Model name
        input_tokens: Number of input tokens
        output_tokens: Number of output tokens

    Returns:
        Cost in USD
    """
    rates = COST_RATES.get(provider, {}).get(model, {})
    if not rates:
        logger.warning(f"No cost rates found for {provider}/{model}, using zero cost")
        return 0.0

    input_cost = (input_tokens / 1000) * rates.get("input", 0)
    output_cost = (output_tokens / 1000) * rates.get("output", 0)
    total_cost = input_cost + output_cost

    return total_cost


def track_llm_cost(
    provider: str, model: str, input_tokens: int, output_tokens: int
) -> None:
    """
    Track LLM cost and update metrics.

    Args:
        provider: LLM provider
        model: Model name
        input_tokens: Input token count
        output_tokens: Output token count
    """
    cost = calculate_llm_cost(provider, model, input_tokens, output_tokens)

    # Update metrics
    increment_llm_token_count(provider, model, "input", input_tokens)
    increment_llm_token_count(provider, model, "output", output_tokens)
    if model in COST_RATES.get(provider, {}):
        increment_llm_cost(provider, model, cost)

    logger.info(
        f"LLM cost tracked provider={provider} model={model} input_tokens={input_tokens} output_tokens={output_tokens} cost={cost}"
    )


def extract_tokens_from_response(response: Any) -> tuple[int, int]:
    """
    Extract token counts from LLM response.

    Args:
        response: LLM response object

    Returns:
        Tuple of (input_tokens, output_tokens)
    """
    # This depends on the LLM provider response structure
    # For OpenAI: response.usage.prompt_tokens, response.usage.completion_tokens
    # For Anthropic: response.usage.input_tokens, response.usage.output_tokens

    usage = getattr(response, "usage", None)
    if usage is None:
        return 0, 0

    def usage_value(*names: str) -> int:
        for name in names:
            value = (
                usage.get(name)
                if isinstance(usage, dict)
                else getattr(usage, name, None)
            )
            if isinstance(value, int) and value >= 0:
                return value
        return 0

    input_tokens = usage_value("prompt_tokens", "input_tokens")
    output_tokens = usage_value("completion_tokens", "output_tokens")

    return input_tokens, output_tokens


def track_llm_response(provider: str, model: str, response: Any) -> None:
    """
    Track cost and metrics from LLM response.

    Args:
        provider: LLM provider
        model: Model name
        response: LLM response object (LLMResponse or raw response)
    """
    metadata = getattr(response, "metadata", None)
    metadata = metadata if isinstance(metadata, dict) else {}
    input_tokens = metadata.get("input_tokens")
    output_tokens = metadata.get("output_tokens")

    if (
        isinstance(input_tokens, int)
        and input_tokens >= 0
        and isinstance(output_tokens, int)
        and output_tokens >= 0
    ):
        increment_llm_token_count(provider, model, "input", input_tokens)
        increment_llm_token_count(provider, model, "output", output_tokens)
    elif hasattr(response, "usage"):
        input_tokens, output_tokens = extract_tokens_from_response(response)
        increment_llm_token_count(provider, model, "input", input_tokens)
        increment_llm_token_count(provider, model, "output", output_tokens)
    elif isinstance(getattr(response, "tokens_used", None), int):
        # A total cannot safely be split into input/output without provider usage.
        increment_llm_token_count(provider, model, "total", response.tokens_used)

    cost = getattr(response, "cost_usd", None)
    if metadata.get("cost_pricing_available") is False:
        logger.warning(
            "LLM cost not tracked because pricing is unavailable for %s/%s",
            provider,
            model,
        )
    elif isinstance(cost, (int, float)) and cost >= 0:
        increment_llm_cost(provider, model, float(cost))
    elif isinstance(input_tokens, int) and isinstance(output_tokens, int):
        track_llm_cost(provider, model, input_tokens, output_tokens)
