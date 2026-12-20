from types import SimpleNamespace

import pytest

from execution.core.dispatcher import ApprovalDecision, ExecutionDispatcher
from execution.idempotency import IdempotencyConflict, IdempotencyInProgress
from execution.core.registry import ToolRegistry
from execution.models import (
    ExecutionRequest,
    ToolCall,
    ToolCategory,
    ToolResult,
    ToolStatus,
)
from execution.tools.base import BaseTool


class SensitiveTool(BaseTool):
    def __init__(self, *, read_only: bool, requires_auth: bool):
        super().__init__(
            name="test_tool",
            description="Test tool",
            category=ToolCategory.INTEGRATION,
            read_only=read_only,
            requires_auth=requires_auth,
        )
        self.executed = False
        self.calls = 0

    async def execute(self, params, context=None):
        self.executed = True
        self.calls += 1
        return ToolResult(
            tool_name=self.name,
            status=ToolStatus.SUCCESS,
            data={"ok": True},
            execution_time_ms=0,
        )

    def get_parameter_schema(self):
        return {"type": "object"}


def build_dispatcher(
    tool: SensitiveTool,
    *,
    authorization_policy=None,
    approval_policy=None,
    idempotency_store=None,
) -> ExecutionDispatcher:
    registry = ToolRegistry()
    registry.register(tool)
    return ExecutionDispatcher(
        registry,
        authorization_policy=authorization_policy,
        approval_policy=approval_policy,
        idempotency_store=idempotency_store,
    )


class MemoryIdempotencyStore:
    def __init__(self):
        self.records = {}

    async def claim(self, tenant_id, tool_name, idempotency_key, params):
        key = (tenant_id, tool_name, idempotency_key)
        if key not in self.records:
            self.records[key] = {"params": params, "result": None}
            return None
        record = self.records[key]
        if record["params"] != params:
            raise IdempotencyConflict("Idempotency key conflict")
        if record["result"] is None:
            raise IdempotencyInProgress("Operation in progress")
        return record["result"].model_copy(deep=True)

    async def complete(self, tenant_id, tool_name, idempotency_key, params, result):
        key = (tenant_id, tool_name, idempotency_key)
        self.records[key]["result"] = result.model_copy(deep=True)


def make_request(*, tenant_id="tenant-1", idempotency_key=None) -> ExecutionRequest:
    return ExecutionRequest(
        user_id="user-1",
        tenant_id=tenant_id,
        tool_calls=[
            ToolCall(
                tool_name="test_tool",
                idempotency_key=idempotency_key,
            )
        ],
    )


@pytest.mark.asyncio
async def test_dispatcher_requires_tenant_context():
    tool = SensitiveTool(read_only=True, requires_auth=False)
    response = await build_dispatcher(tool).dispatch(make_request(tenant_id=None))

    assert not tool.executed
    assert response.errors[0].error_code == "TENANT_REQUIRED"
    assert "Tenant identity" in response.errors[0].message


@pytest.mark.asyncio
async def test_sensitive_read_fails_closed_without_authorization_policy():
    tool = SensitiveTool(read_only=True, requires_auth=True)
    response = await build_dispatcher(tool).dispatch(make_request())

    assert not tool.executed
    assert response.results[0].metadata["error_code"] == (
        "AUTHORIZATION_POLICY_UNCONFIGURED"
    )


@pytest.mark.asyncio
async def test_sensitive_read_rejects_cross_tenant_authorization():
    tool = SensitiveTool(read_only=True, requires_auth=True)

    async def authorize(tool, params, context):
        return context.tenant_id == "tenant-a"

    response = await build_dispatcher(
        tool, authorization_policy=authorize
    ).dispatch(make_request(tenant_id="tenant-b"))

    assert not tool.executed
    assert response.results[0].metadata["error_code"] == "AUTHORIZATION_DENIED"


@pytest.mark.asyncio
async def test_write_requires_approval_even_for_unauthenticated_tool():
    tool = SensitiveTool(read_only=False, requires_auth=False)
    response = await build_dispatcher(tool).dispatch(make_request())

    assert not tool.executed
    assert response.results[0].status == ToolStatus.APPROVAL_REQUIRED
    assert response.results[0].metadata["approval_required"] is True


@pytest.mark.asyncio
async def test_authorized_and_approved_write_runs():
    tool = SensitiveTool(read_only=False, requires_auth=True)
    seen_tenant_ids = []

    async def authorize(tool, params, context):
        seen_tenant_ids.append(context.tenant_id)
        return context.tenant_id == "tenant-1"

    async def approve(tool, params, context):
        return ApprovalDecision(
            approved=True,
            approval_id="approval-1",
            approver_id="human-1",
        )

    store = MemoryIdempotencyStore()
    response = await build_dispatcher(
        tool,
        authorization_policy=authorize,
        approval_policy=approve,
        idempotency_store=store,
    ).dispatch(make_request(idempotency_key="request-1"))

    assert tool.executed
    assert response.results[0].success
    assert response.results[0].metadata["approval_id"] == "approval-1"
    assert response.results[0].metadata["approved_by"] == "human-1"
    assert seen_tenant_ids == ["tenant-1"]

    replay = await build_dispatcher(
        tool,
        authorization_policy=authorize,
        approval_policy=approve,
        idempotency_store=store,
    ).dispatch(make_request(idempotency_key="request-1"))
    assert replay.results[0].success
    assert replay.results[0].metadata["idempotency_replayed"] is True
    assert tool.calls == 1


@pytest.mark.asyncio
async def test_approved_write_requires_idempotency_key():
    tool = SensitiveTool(read_only=False, requires_auth=False)

    async def approve(tool, params, context):
        return ApprovalDecision(True, "approval-1", "human-1")

    response = await build_dispatcher(
        tool,
        approval_policy=approve,
        idempotency_store=MemoryIdempotencyStore(),
    ).dispatch(make_request())

    assert not tool.executed
    assert response.results[0].metadata["error_code"] == "IDEMPOTENCY_KEY_REQUIRED"


@pytest.mark.asyncio
async def test_orchestrator_does_not_report_unapproved_action_as_success():
    from llm import LLMRouter, LLMProvider
    from llm.providers.mock import MockLLMProvider
    from orchestration.router import OrchestrationRouter

    class PendingApprovalDispatcher:
        async def dispatch(self, request):
            return SimpleNamespace(
                results=[
                    ToolResult(
                        tool_name="gorgias_create_ticket",
                        status=ToolStatus.APPROVAL_REQUIRED,
                        error="Human approval is required",
                        execution_time_ms=0,
                        metadata={"approval_required": True},
                    )
                ],
                errors=[],
            )

    orchestrator = OrchestrationRouter(
        llm_router=LLMRouter({LLMProvider.OPENAI: MockLLMProvider()}),
        execution_dispatcher=PendingApprovalDispatcher(),
    )

    async def classify(context):
        context.current_intent = "ticket_creation"
        return {}

    async def no_clarification(context, intent_result):
        return {"requires_clarification": False}

    async def ticket_data(context, action):
        return {"success": True, "data": {"ticket_summary": "Help"}}

    orchestrator._classify_intent = classify
    orchestrator._check_ambiguity = no_clarification
    orchestrator._execute_agent = ticket_data

    response = await orchestrator.process_request(
        user_message="Create a ticket",
        user_id="user-1",
        tenant_id="tenant-1",
    )

    assert response["success"] is False
    assert response["approval_required"] is True
    assert "human approval" in response["message"].lower()


@pytest.mark.asyncio
async def test_orchestrator_routes_tool_actions_through_dispatcher():
    from llm import LLMRouter, LLMProvider
    from llm.providers.mock import MockLLMProvider
    from orchestration.context import ContextBuilder
    from orchestration.execution_plan import Action, ActionType
    from orchestration.router import OrchestrationRouter

    class CapturingDispatcher:
        def __init__(self):
            self.request = None

        async def dispatch(self, request):
            self.request = request
            return SimpleNamespace(
                results=[
                    ToolResult(
                        tool_name="gorgias_create_ticket",
                        status=ToolStatus.SUCCESS,
                        data={"ticket_id": "ticket-1"},
                        execution_time_ms=1,
                    )
                ],
                errors=[],
            )

    dispatcher = CapturingDispatcher()
    llm_router = LLMRouter({LLMProvider.OPENAI: MockLLMProvider()})
    orchestrator = OrchestrationRouter(
        llm_router=llm_router,
        execution_dispatcher=dispatcher,
    )
    context = ContextBuilder.from_request(
        user_message="Create a ticket",
        user_id="user-1",
        session_id="session-1",
        tenant_id="tenant-1",
        idempotency_key="chat-request-1",
    )
    action = Action(
        action_id="create_ticket",
        action_type=ActionType.TOOL_CALL,
        component="gorgias",
        description="Create ticket",
        parameters={"subject": "Help"},
    )

    result = await orchestrator._execute_action(context, action)

    assert result["success"]
    assert dispatcher.request.tenant_id == "tenant-1"
    assert dispatcher.request.tool_calls[0].tool_name == "gorgias_create_ticket"
    assert (
        dispatcher.request.tool_calls[0].idempotency_key
        == "chat-request-1:create_ticket"
    )
