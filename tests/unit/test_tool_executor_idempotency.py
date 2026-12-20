from unittest.mock import AsyncMock

import pytest

from execution.core.executor import ToolExecutor
from execution.models import ToolCategory, ToolResult, ToolStatus
from execution.tools.base import BaseTool


class SideEffectTool(BaseTool):
    def __init__(self, *, idempotent: bool):
        super().__init__(
            name="side_effect",
            description="test",
            category=ToolCategory.INTEGRATION,
            idempotent=idempotent,
            read_only=True,
        )
        self.calls = 0

    async def execute(self, params, context=None):
        self.calls += 1
        return ToolResult(
            tool_name=self.name,
            status=ToolStatus.SUCCESS,
            data={},
            execution_time_ms=0,
        )

    def get_parameter_schema(self):
        return {"type": "object"}


class AlwaysAllow:
    async def can_execute(self, *_):
        return True

    async def record_success(self, *_):
        return None

    async def record_failure(self, *_):
        return None

    async def acquire(self, *_):
        return True

    async def validate_params(self, *_):
        return type("Validation", (), {"is_valid": True, "warnings": []})()

    async def execute_with_timeout(self, *, func, **kwargs):
        kwargs.pop("tool_name", None)
        return await func(**kwargs)


@pytest.mark.asyncio
async def test_non_idempotent_tool_is_not_retried():
    retry_strategy = type("Retry", (), {})()
    retry_strategy.execute_with_result = AsyncMock()
    capability = object()
    executor = ToolExecutor(
        circuit_breaker=AlwaysAllow(),
        retry_strategy=retry_strategy,
        rate_limiter=AlwaysAllow(),
        timeout_handler=AlwaysAllow(),
        validator=AlwaysAllow(),
        dispatcher_capability=capability,
    )
    tool = SideEffectTool(idempotent=False)

    result = await executor.execute(
        tool, {}, write_approved=True, dispatcher_capability=capability
    )

    assert result.success
    assert tool.calls == 1
    retry_strategy.execute_with_result.assert_not_awaited()


@pytest.mark.asyncio
async def test_tool_executor_rejects_direct_execution():
    retry_strategy = type("Retry", (), {})()
    retry_strategy.execute_with_result = AsyncMock()
    executor = ToolExecutor(
        circuit_breaker=AlwaysAllow(),
        retry_strategy=retry_strategy,
        rate_limiter=AlwaysAllow(),
        timeout_handler=AlwaysAllow(),
        validator=AlwaysAllow(),
    )
    tool = SideEffectTool(idempotent=False)

    result = await executor.execute(tool, {}, dispatcher_capability=object())

    assert not result.success
    assert result.metadata["error_code"] == "DISPATCHER_REQUIRED"
    assert tool.calls == 0


@pytest.mark.asyncio
async def test_idempotent_tool_retries_when_enabled():
    retry_strategy = type("Retry", (), {})()

    async def execute_with_result(*, func, **kwargs):
        kwargs.pop("tool_name", None)
        return await func(**kwargs), 2

    retry_strategy.execute_with_result = AsyncMock(
        side_effect=execute_with_result
    )
    capability = object()
    executor = ToolExecutor(
        circuit_breaker=AlwaysAllow(),
        retry_strategy=retry_strategy,
        rate_limiter=AlwaysAllow(),
        timeout_handler=AlwaysAllow(),
        validator=AlwaysAllow(),
        dispatcher_capability=capability,
    )
    tool = SideEffectTool(idempotent=True)

    response = await executor.execute(
        tool, {}, write_approved=True, dispatcher_capability=capability
    )

    assert response.success
    assert response.retry_count == 1
    retry_strategy.execute_with_result.assert_awaited_once()
