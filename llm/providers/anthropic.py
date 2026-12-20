"""Anthropic (Claude) LLM provider implementation."""

from typing import List, Optional, Dict, Any
import logging

from anthropic import AsyncAnthropic, AnthropicError
from anthropic.types import MessageParam, TextBlock

from llm.providers.base import (
    BaseLLMProvider,
    LLMConfig,
    LLMMessage,
    LLMResponse,
    LLMProvider,
)

logger = logging.getLogger(__name__)


class AnthropicProvider(BaseLLMProvider):
    """Anthropic Claude API provider."""

    # Pricing per 1M tokens
    PRICING = {
        "claude-sonnet-4-5-20250929": {"input": 3.00, "output": 15.00},
        "claude-haiku-4-5-20251001": {"input": 0.80, "output": 4.00},
        "claude-3-5-sonnet-20241022": {"input": 3.00, "output": 15.00},
        "claude-3-5-haiku-20241022": {"input": 0.80, "output": 4.00},
        "claude-3-opus": {"input": 15.00, "output": 75.00},
        "claude-3-sonnet": {"input": 3.00, "output": 15.00},
        "claude-3-haiku": {"input": 0.25, "output": 1.25},
    }

    def __init__(self, api_key: str, default_model: str = "claude-sonnet-4-5-20250929"):
        super().__init__(api_key, default_model)
        self.client = AsyncAnthropic(api_key=api_key)
        self.provider_name = LLMProvider.ANTHROPIC

    async def complete(
        self,
        messages: List[LLMMessage],
        config: Optional[LLMConfig] = None,
    ) -> LLMResponse:
        """Generate completion using Anthropic Claude."""
        cfg = self._create_default_config(config)

        try:
            system_message: Optional[str] = None
            conversation_messages: List[MessageParam] = []

            for msg in messages:
                if msg.role == "system":
                    system_message = msg.content
                elif msg.role == "assistant":
                    conversation_messages.append(
                        {"role": "assistant", "content": msg.content}
                    )
                else:
                    conversation_messages.append(
                        {"role": "user", "content": msg.content}
                    )

            # Build request args safely (no None fields)
            kwargs: Dict[str, Any] = {
                "model": cfg.model,
                "messages": conversation_messages,
                "max_tokens": cfg.max_tokens,
            }

            if cfg.temperature is not None:
                kwargs["temperature"] = cfg.temperature

            if cfg.top_p is not None:
                kwargs["top_p"] = cfg.top_p

            if cfg.timeout is not None:
                kwargs["timeout"] = cfg.timeout

            if system_message:
                kwargs["system"] = system_message

            if cfg.stop_sequences:
                kwargs["stop_sequences"] = cfg.stop_sequences

            response = await self.client.messages.create(**kwargs)

            # Usage
            input_tokens = response.usage.input_tokens
            output_tokens = response.usage.output_tokens
            tokens_used = input_tokens + output_tokens

            # Cost
            cost = self._calculate_cost(
                input_tokens=input_tokens,
                output_tokens=output_tokens,
                model=cfg.model,
            )

            # Extract text safely
            content = ""
            if response.content:
                block = response.content[0]
                if isinstance(block, TextBlock):
                    content = block.text

            return LLMResponse(
                content=content,
                model=cfg.model,
                provider=self.provider_name,
                tokens_used=tokens_used,
                cost_usd=cost,
                metadata={
                    "input_tokens": input_tokens,
                    "output_tokens": output_tokens,
                    "cost_pricing_available": cfg.model in self.PRICING,
                    "stop_reason": response.stop_reason,
                },
                success=True,
            )

        except AnthropicError as e:
            return self._create_error_response(cfg.model, e)

        except Exception as e:
            return self._create_error_response(cfg.model, e)

    def _calculate_cost(
        self, input_tokens: int, output_tokens: int, model: str
    ) -> float:
        """Calculate cost based on token usage."""
        pricing = self.PRICING.get(model)
        if pricing is None:
            logger.warning("No cost rates found for anthropic/%s", model)
            return 0.0

        input_cost = (input_tokens / 1_000_000) * pricing["input"]
        output_cost = (output_tokens / 1_000_000) * pricing["output"]
        return input_cost + output_cost

    def estimate_cost(self, tokens: int, model: str) -> float:
        """Estimate cost for given token count."""
        pricing = self.PRICING.get(model)
        if pricing is None:
            logger.warning("No cost rates found for anthropic/%s", model)
            return 0.0
        return (tokens / 1_000_000) * (pricing["input"] + pricing["output"]) / 2

    def count_tokens(self, text: str, model: str) -> int:
        """Approximate token count for Claude (~4 chars per token)."""
        return len(text) // 4
