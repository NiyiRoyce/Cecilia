# Main execution dispatcher (executes plans)
"""Main execution dispatcher"""

from typing import List, Optional, Dict, Any, Awaitable, Callable
from datetime import datetime
import asyncio
import logging
import uuid
from dataclasses import dataclass

from execution.core.registry import ToolRegistry
from execution.core.executor import ToolExecutor
from execution.core.context import ExecutionContext
from execution.core.result import ResultAggregator
from execution.tools.base import BaseTool
from execution.models import (
    ExecutionRequest,
    ExecutionResponse,
    ExecutionPlan,
    ToolCall,
    ToolResult,
    ExecutionStatus,
    ExecutionMode,
    ToolStatus,
    ExecutionError,
)
from execution.safety import (
    CircuitBreaker,
    RetryStrategy,
    MultiRateLimiter,
    TimeoutHandler,
    ExecutionValidator,
)
from execution.idempotency import (
    IdempotencyConflict,
    IdempotencyInProgress,
    IdempotencyStore,
    IdempotencyStoreError,
)

logger = logging.getLogger(__name__)

AuthorizationPolicy = Callable[
    [BaseTool, Dict[str, Any], ExecutionContext], Awaitable[bool]
]


@dataclass(frozen=True)
class ApprovalDecision:
    """Verified approval issued by the configured human-approval service."""

    approved: bool
    approval_id: str
    approver_id: str


ApprovalPolicy = Callable[
    [BaseTool, Dict[str, Any], ExecutionContext], Awaitable[ApprovalDecision]
]


class ExecutionDispatcher:
    """
    Main dispatcher for executing tools
    Coordinates between registry, executor, and strategies
    """

    def __init__(
        self,
        registry: ToolRegistry,
        circuit_breaker: Optional[CircuitBreaker] = None,
        retry_strategy: Optional[RetryStrategy] = None,
        rate_limiter: Optional[MultiRateLimiter] = None,
        timeout_handler: Optional[TimeoutHandler] = None,
        validator: Optional[ExecutionValidator] = None,
        max_concurrent: int = 10,
        authorization_policy: Optional[AuthorizationPolicy] = None,
        approval_policy: Optional[ApprovalPolicy] = None,
        idempotency_store: Optional[IdempotencyStore] = None,
    ):
        self.registry = registry
        self.authorization_policy = authorization_policy
        self.approval_policy = approval_policy
        self.idempotency_store = idempotency_store

        # Initialize safety components
        self.circuit_breaker = circuit_breaker or CircuitBreaker()
        self.retry_strategy = retry_strategy or RetryStrategy()
        self.rate_limiter = rate_limiter or MultiRateLimiter()
        self.timeout_handler = timeout_handler or TimeoutHandler()
        self.validator = validator or ExecutionValidator()

        # Executor
        self._dispatcher_capability = object()
        self.executor = ToolExecutor(
            circuit_breaker=self.circuit_breaker,
            retry_strategy=self.retry_strategy,
            rate_limiter=self.rate_limiter,
            timeout_handler=self.timeout_handler,
            validator=self.validator,
            dispatcher_capability=self._dispatcher_capability,
        )

        # Concurrency control
        self.semaphore = asyncio.Semaphore(max_concurrent)

    async def dispatch(
        self,
        request: ExecutionRequest,
    ) -> ExecutionResponse:
        """
        Dispatch execution request

        Args:
            request: Execution request

        Returns:
            Execution response
        """
        # Generate request ID if not provided
        request_id = request.request_id or str(uuid.uuid4())

        # Create execution context
        context = ExecutionContext(
            request_id=request_id,
            user_id=request.user_id,
            tenant_id=request.tenant_id,
            session_id=request.session_id,
            metadata=request.metadata,
            shared_context=request.context,
        )

        logger.info(
            f"Starting execution {request_id}: "
            f"{len(request.tool_calls)} tool(s), mode={request.execution_mode.value}"
        )

        try:
            # Validate tool calls
            validation_errors = self.registry.validate_tool_calls(
                [call.model_dump() for call in request.tool_calls]
            )
            if not request.tenant_id:
                validation_errors.append(
                    "Tenant identity is required to dispatch tool calls"
                )
            if validation_errors:
                logger.error(f"Tool call validation failed: {validation_errors}")
                context.complete(ExecutionStatus.FAILED)
                return ResultAggregator.aggregate(
                    request_id=request_id,
                    results=[],
                    errors=[
                        ExecutionError(
                            message=error,
                            error_type="ValidationError",
                            error_code=(
                                "TENANT_REQUIRED"
                                if error.startswith("Tenant identity")
                                else "INVALID_TOOL_CALL"
                            ),
                        )
                        for error in validation_errors
                    ],
                    start_time=context.start_time,
                    end_time=datetime.utcnow(),
                    metadata=request.metadata,
                )

            # Execute based on mode
            if request.execution_mode == ExecutionMode.SEQUENTIAL:
                results = await self._execute_sequential(
                    tool_calls=request.tool_calls,
                    context=context,
                    stop_on_error=request.stop_on_error,
                )
            elif request.execution_mode == ExecutionMode.PARALLEL:
                results = await self._execute_parallel(
                    tool_calls=request.tool_calls,
                    context=context,
                )
            else:
                raise ValueError(
                    f"Unsupported execution mode: {request.execution_mode}"
                )

            # Determine final status
            if all(r.success for r in results):
                context.complete(ExecutionStatus.SUCCESS)
            elif any(r.success for r in results):
                context.complete(ExecutionStatus.PARTIAL)
            else:
                context.complete(ExecutionStatus.FAILED)

            logger.info(
                f"Completed execution {request_id}: "
                f"status={context.status.value}, "
                f"duration={context.duration_ms:.2f}ms"
            )

            # Aggregate results
            return ResultAggregator.aggregate(
                request_id=request_id,
                results=results,
                errors=context.errors,
                start_time=context.start_time,
                end_time=context.end_time,
                metadata=request.metadata,
            )

        except Exception as e:
            logger.error(f"Execution {request_id} failed: {e}", exc_info=True)
            context.complete(ExecutionStatus.FAILED)

            return ResultAggregator.aggregate(
                request_id=request_id,
                results=context.results,
                errors=[
                    ExecutionError(
                        message=str(e),
                        error_type=type(e).__name__,
                        error_code="EXECUTION_ERROR",
                    )
                ],
                start_time=context.start_time,
                end_time=datetime.utcnow(),
                metadata=request.metadata,
            )

    async def dispatch_plan(
        self,
        plan: ExecutionPlan,
        user_id: str,
        session_id: Optional[str] = None,
        tenant_id: Optional[str] = None,
    ) -> ExecutionResponse:
        """
        Dispatch execution plan from orchestration layer

        Args:
            plan: Execution plan
            user_id: User ID
            session_id: Session ID

        Returns:
            Execution response
        """
        request = ExecutionRequest(
            request_id=plan.plan_id,
            user_id=user_id,
            tenant_id=tenant_id,
            session_id=session_id,
            tool_calls=plan.tool_calls,
            execution_mode=plan.execution_mode,
            metadata=plan.metadata,
        )

        return await self.dispatch(request)

    async def _execute_sequential(
        self,
        tool_calls: List[ToolCall],
        context: ExecutionContext,
        stop_on_error: bool = False,
    ) -> List[ToolResult]:
        """Execute tools sequentially"""
        results = []

        for i, tool_call in enumerate(tool_calls):
            tool = self.registry.get(tool_call.tool_name)
            if not tool:
                error = ExecutionError(
                    message=f"Tool not found: {tool_call.tool_name}",
                    tool_name=tool_call.tool_name,
                    error_type="ToolNotFoundError",
                    error_code="TOOL_NOT_FOUND",
                )
                context.add_error(error)
                if stop_on_error:
                    break
                continue

            logger.debug(
                f"Executing tool {i + 1}/{len(tool_calls)}: {tool_call.tool_name}"
            )

            result = await self._execute_authorized(
                tool=tool,
                call=tool_call,
                params=tool_call.params,
                context=context,
                retry_on_failure=tool_call.retry_on_failure,
            )

            context.add_result(result)
            results.append(result)

            # Stop on error if configured
            if stop_on_error and not result.success:
                logger.warning(
                    f"Stopping execution after failed tool: {tool_call.tool_name}"
                )
                break

        return results

    async def _execute_parallel(
        self,
        tool_calls: List[ToolCall],
        context: ExecutionContext,
    ) -> List[ToolResult]:
        """Execute tools in parallel"""

        async def execute_single(tool_call: ToolCall) -> ToolResult:
            """Execute single tool with semaphore"""
            async with self.semaphore:
                tool = self.registry.get(tool_call.tool_name)
                if not tool:
                    error = ExecutionError(
                        message=f"Tool not found: {tool_call.tool_name}",
                        tool_name=tool_call.tool_name,
                        error_type="ToolNotFoundError",
                        error_code="TOOL_NOT_FOUND",
                    )
                    context.add_error(error)
                    # Return failed result
                    return ToolResult(
                        tool_name=tool_call.tool_name,
                        status=ToolStatus.FAILED,
                        error=error.message,
                        execution_time_ms=0,
                    )

                return await self._execute_authorized(
                    tool=tool,
                    call=tool_call,
                    params=tool_call.params,
                    context=context,
                    retry_on_failure=tool_call.retry_on_failure,
                )

        # Execute all tools concurrently
        tasks = [execute_single(call) for call in tool_calls]
        results = await asyncio.gather(*tasks, return_exceptions=False)

        # Add all results to context
        for result in results:
            context.add_result(result)

        return results

    async def _execute_authorized(
        self,
        tool: BaseTool,
        call: ToolCall,
        params: Dict[str, Any],
        context: ExecutionContext,
        retry_on_failure: bool,
    ) -> ToolResult:
        if not context.tenant_id:
            return self._policy_denial(
                tool,
                "Tenant identity is required to execute tools",
                "TENANT_REQUIRED",
            )

        if tool.requires_auth:
            if self.authorization_policy is None:
                return self._policy_denial(
                    tool,
                    "No tenant authorization policy is configured",
                    "AUTHORIZATION_POLICY_UNCONFIGURED",
                )
            try:
                authorized = await self.authorization_policy(tool, params, context)
            except Exception:
                logger.exception("Tool authorization failed for %s", tool.name)
                return self._policy_denial(
                    tool,
                    "Tool authorization could not be verified",
                    "AUTHORIZATION_CHECK_FAILED",
                )
            if not authorized:
                return self._policy_denial(
                    tool,
                    "Tenant is not authorized to execute this tool",
                    "AUTHORIZATION_DENIED",
                )

        approval: Optional[ApprovalDecision] = None
        if not tool.read_only:
            if self.approval_policy is None:
                return self._approval_denial(
                    tool, "No human approval policy is configured"
                )
            try:
                approval = await self.approval_policy(tool, params, context)
            except Exception:
                logger.exception("Write approval check failed for %s", tool.name)
                return self._approval_denial(
                    tool, "Human approval could not be verified"
                )
            if (
                not isinstance(approval, ApprovalDecision)
                or not approval.approved
                or not isinstance(approval.approval_id, str)
                or not approval.approval_id.strip()
                or not isinstance(approval.approver_id, str)
                or not approval.approver_id.strip()
            ):
                return self._approval_denial(
                    tool, "Human approval is required for this operation"
                )

        if approval is not None:
            return await self._execute_idempotently(
                tool=tool,
                call=call,
                params=params,
                context=context,
                retry_on_failure=retry_on_failure,
                approval=approval,
            )
        return await self.executor.execute(
            tool=tool,
            params=params,
            context=context,
            retry_on_failure=retry_on_failure,
            dispatcher_capability=self._dispatcher_capability,
        )

    async def _execute_idempotently(
        self,
        tool: BaseTool,
        call: ToolCall,
        params: Dict[str, Any],
        context: ExecutionContext,
        retry_on_failure: bool,
        approval: ApprovalDecision,
    ) -> ToolResult:
        idempotency_key = call.idempotency_key
        if idempotency_key is None or not idempotency_key:
            return self._policy_denial(
                tool,
                "An Idempotency-Key is required for write operations",
                "IDEMPOTENCY_KEY_REQUIRED",
            )
        tenant_id = context.tenant_id
        if tenant_id is None:
            return self._policy_denial(
                tool,
                "Tenant identity is required for idempotent operations",
                "TENANT_REQUIRED",
            )
        if self.idempotency_store is None:
            return self._policy_denial(
                tool,
                "Tool idempotency storage is not configured",
                "IDEMPOTENCY_STORE_UNCONFIGURED",
            )

        try:
            cached_result = await self.idempotency_store.claim(
                tenant_id,
                tool.name,
                idempotency_key,
                params,
            )
        except IdempotencyConflict as exc:
            return self._policy_denial(tool, str(exc), "IDEMPOTENCY_KEY_CONFLICT")
        except IdempotencyInProgress as exc:
            return self._policy_denial(tool, str(exc), "IDEMPOTENCY_IN_PROGRESS")
        except IdempotencyStoreError as exc:
            logger.error("Tool idempotency claim failed for %s: %s", tool.name, exc)
            return self._policy_denial(tool, str(exc), "IDEMPOTENCY_STORE_UNAVAILABLE")

        if cached_result is not None:
            cached_result.metadata["idempotency_replayed"] = True
            return cached_result

        result = await self.executor.execute(
            tool=tool,
            params=params,
            context=context,
            retry_on_failure=retry_on_failure,
            write_approved=True,
            dispatcher_capability=self._dispatcher_capability,
        )
        result.metadata["approval_id"] = approval.approval_id
        result.metadata["approved_by"] = approval.approver_id
        try:
            await self.idempotency_store.complete(
                tenant_id,
                tool.name,
                idempotency_key,
                params,
                result,
            )
        except IdempotencyStoreError as exc:
            logger.error(
                "Tool idempotency result persistence failed for %s: %s",
                tool.name,
                exc,
            )
            return ToolResult(
                tool_name=tool.name,
                status=ToolStatus.FAILED,
                data=result.data,
                error="Tool execution outcome could not be safely recorded",
                execution_time_ms=result.execution_time_ms,
                retry_count=result.retry_count,
                metadata={
                    **result.metadata,
                    "error_code": "IDEMPOTENCY_STORE_UNAVAILABLE",
                    "side_effect_outcome_unknown": True,
                },
            )
        return result

    @staticmethod
    def _policy_denial(tool: BaseTool, message: str, error_code: str) -> ToolResult:
        return ToolResult(
            tool_name=tool.name,
            status=ToolStatus.FAILED,
            error=message,
            execution_time_ms=0,
            metadata={"error_code": error_code},
        )

    @staticmethod
    def _approval_denial(tool: BaseTool, message: str) -> ToolResult:
        return ToolResult(
            tool_name=tool.name,
            status=ToolStatus.APPROVAL_REQUIRED,
            error=message,
            execution_time_ms=0,
            metadata={"approval_required": True, "error_code": "APPROVAL_REQUIRED"},
        )

    def get_status(self) -> Dict[str, Any]:
        """Get dispatcher status"""
        return {
            "registry": self.registry.get_statistics(),
            "circuit_breakers": self.circuit_breaker.get_status(),
            "rate_limiters": self.rate_limiter.get_status(),
        }
