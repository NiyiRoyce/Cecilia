"""Tests for the default read-only tool execution policy."""

import pytest

from execution.core.dispatcher import ExecutionDispatcher
from execution.core.registry import ToolRegistry
from execution.models import (
    ExecutionRequest,
    ToolCall,
    ToolCategory,
    ToolResult,
    ToolStatus,
)
from execution.tools.base import BaseTool


class ExampleTool(BaseTool):
    def __init__(self, *, read_only: bool):
        self.executed = False
        super().__init__(
            name="example_tool",
            description="Test tool",
            category=ToolCategory.INTEGRATION,
            requires_auth=False,
            read_only=read_only,
        )

    async def execute(self, params, context=None):
        self.executed = True
        return ToolResult(
            tool_name=self.name,
            status=ToolStatus.SUCCESS,
            data={"ok": True},
            execution_time_ms=0,
        )

    def get_parameter_schema(self):
        return {"type": "object"}


async def execute_tool(tool: ExampleTool):
    registry = ToolRegistry()
    registry.register(tool)
    dispatcher = ExecutionDispatcher(registry)
    return await dispatcher.dispatch(
        ExecutionRequest(
            user_id="test-user",
            tenant_id="test-tenant",
            tool_calls=[ToolCall(tool_name=tool.name)],
        )
    )


@pytest.mark.asyncio
async def test_write_capable_tool_is_blocked_before_execution():
    tool = ExampleTool(read_only=False)

    response = await execute_tool(tool)

    assert not tool.executed
    assert response.results[0].status == ToolStatus.APPROVAL_REQUIRED
    assert response.results[0].metadata["error_code"] == "APPROVAL_REQUIRED"


@pytest.mark.asyncio
async def test_explicitly_read_only_tool_executes():
    tool = ExampleTool(read_only=True)

    response = await execute_tool(tool)

    assert tool.executed
    assert response.results[0].success
