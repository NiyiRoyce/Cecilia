"""Chat endpoint for processing user messages."""

from fastapi import APIRouter, Depends, Header, HTTPException, status
from redis.exceptions import RedisError
import hashlib
import json
import logging

from app.api.chat_idempotency import (
    ChatIdempotencyConflict,
    ChatIdempotencyInProgress,
    ChatIdempotencyUnavailable,
    cancel_chat_request,
    complete_chat_request,
    reserve_chat_request,
)
from app.schemas.request import ChatRequest
from app.schemas.response import ChatResponse
from app.schemas.error import ErrorResponse
from config.settings import settings
from app.dependencies import (
    get_orchestration_router,
    get_memory_manager,
    verify_api_key,
    get_request_context,
)
from domain.tenants import Tenant
from app.tenant_usage import (
    TenantConcurrencyLimitExceeded,
    TenantUsageLimitExceeded,
    TenantUsageUnavailable,
    usage_store,
)
from memory.store import SessionLockUnavailable, SessionOwnershipError
from orchestration import OrchestrationRouter
from memory import MemoryManager

router = APIRouter()
logger = logging.getLogger(__name__)


@router.post(
    "/chat",
    response_model=ChatResponse,
    responses={
        200: {"description": "Successful response"},
        400: {"model": ErrorResponse, "description": "Invalid request"},
        401: {"model": ErrorResponse, "description": "Unauthorized"},
        409: {
            "model": ErrorResponse,
            "description": "Idempotency key conflict or in progress",
        },
        429: {"model": ErrorResponse, "description": "Tenant limit exceeded"},
        503: {
            "model": ErrorResponse,
            "description": "Dependency or concurrency limit unavailable",
        },
        500: {"model": ErrorResponse, "description": "Internal server error"},
    },
    summary="Process chat message",
    description="Process a user message through Cecilia's customer support system",
)
async def chat(
    request: ChatRequest,
    orchestrator: OrchestrationRouter = Depends(get_orchestration_router),
    memory: MemoryManager = Depends(get_memory_manager),
    api_key: Tenant = Depends(verify_api_key),
    context: dict = Depends(get_request_context),
    idempotency_key: str | None = Header(
        None, alias="Idempotency-Key", min_length=1, max_length=200
    ),
) -> ChatResponse:
    """
    Process user message through orchestration pipeline.

    Args:
        request: Chat request with user message
        orchestrator: Orchestration router
        memory: Memory manager
        api_key: Verified API key
        context: Request context

    Returns:
        ChatResponse with AI-generated response
    """
    try:
        # Extract context
        user_id = request.user_id or context.get("user_id")
        session_id = request.session_id or context.get("session_id")
        tenant_id = str(api_key.tenant_id)
        request_fingerprint = hashlib.sha256(
            json.dumps(
                {
                    "message": request.message,
                    "user_id": user_id,
                    "session_id": session_id,
                    "metadata": request.metadata or {},
                },
                sort_keys=True,
                separators=(",", ":"),
            ).encode("utf-8")
        ).hexdigest()

        async def cancel_idempotency_reservation() -> None:
            if idempotency_key is None:
                return
            try:
                await cancel_chat_request(
                    tenant_id, idempotency_key, request_fingerprint
                )
            except ChatIdempotencyUnavailable as exc:
                raise HTTPException(status_code=503, detail=str(exc)) from exc

        if idempotency_key is not None:
            try:
                session_id, replay = await reserve_chat_request(
                    tenant_id=tenant_id,
                    idempotency_key=idempotency_key,
                    fingerprint=request_fingerprint,
                    requested_session_id=session_id,
                )
            except ChatIdempotencyConflict as exc:
                raise HTTPException(status_code=409, detail=str(exc)) from exc
            except ChatIdempotencyInProgress as exc:
                raise HTTPException(
                    status_code=409,
                    detail=str(exc),
                    headers={"Retry-After": "1"},
                ) from exc
            except ChatIdempotencyUnavailable as exc:
                raise HTTPException(status_code=503, detail=str(exc)) from exc
            if replay is not None:
                return replay

        try:
            async with usage_store.llm_slot(api_key):
                if settings.redis_url:
                    await usage_store.reserve_request(api_key)

                if not session_id:
                    session = await memory.create_session(
                        user_id=user_id,
                        metadata=request.metadata or {},
                        tenant_id=tenant_id,
                    )
                    session_id = session.session_id
                    logger.info(f"Created new session: {session_id}")
                elif idempotency_key is not None and request.session_id is None:
                    await memory.create_session(
                        user_id=user_id,
                        session_id=session_id,
                        metadata=request.metadata or {},
                        tenant_id=tenant_id,
                    )

                conversation_history = await memory.get_context_for_llm(
                    session_id=session_id,
                    max_messages=10,
                    tenant_id=tenant_id,
                )
                await memory.add_message(
                    session_id=session_id,
                    role="user",
                    content=request.message,
                    metadata=request.metadata,
                    tenant_id=tenant_id,
                )

                result = await orchestrator.process_request(
                    user_message=request.message,
                    user_id=user_id,
                    session_id=session_id,
                    tenant_id=tenant_id,
                    idempotency_key=idempotency_key,
                    conversation_history=conversation_history,
                    user_metadata=request.metadata or {},
                )
                if result["success"] and not result.get("requires_clarification"):
                    await memory.add_message(
                        session_id=session_id,
                        role="assistant",
                        content=result["message"],
                        metadata={
                            "intent": result.get("intent"),
                            "confidence": result.get("confidence"),
                            "request_id": result["metadata"]["request_id"],
                        },
                        tenant_id=tenant_id,
                    )
        except TenantConcurrencyLimitExceeded as exc:
            await cancel_idempotency_reservation()
            raise HTTPException(
                status_code=429 if exc.scope == "tenant" else 503,
                detail=str(exc),
                headers={"Retry-After": "1"},
            ) from exc
        except TenantUsageLimitExceeded as exc:
            await cancel_idempotency_reservation()
            raise HTTPException(
                status_code=429,
                detail=str(exc),
                headers={"Retry-After": "60"},
            ) from exc
        except TenantUsageUnavailable as exc:
            await cancel_idempotency_reservation()
            raise HTTPException(status_code=503, detail=str(exc)) from exc

        if settings.redis_url:
            result_metadata = result.get("metadata") or {}
            metrics = result_metadata.get("metrics") or {}
            try:
                await usage_store.record_usage(
                    api_key,
                    tokens=int(metrics.get("total_tokens", 0) or 0),
                    cost_usd=float(metrics.get("total_cost_usd", 0) or 0),
                )
            except TenantUsageUnavailable as exc:
                raise HTTPException(status_code=503, detail=str(exc)) from exc

        # Build response
        response = ChatResponse(
            success=result["success"],
            message=result["message"],
            request_id=result["metadata"]["request_id"],
            intent=result.get("intent"),
            confidence=result["metadata"].get("metrics", {}).get("overall_confidence"),
            requires_clarification=result.get("requires_clarification", False),
            escalated=result.get("escalated", False),
            escalation_reason=result.get("escalation_reason"),
            approval_required=result.get("approval_required", False),
            metadata={
                **result.get("metadata", {}),
                "session_id": session_id,
            },
        )
        if idempotency_key is not None:
            try:
                await complete_chat_request(
                    tenant_id=tenant_id,
                    idempotency_key=idempotency_key,
                    fingerprint=request_fingerprint,
                    session_id=session_id,
                    response=response,
                )
            except ChatIdempotencyUnavailable as exc:
                raise HTTPException(status_code=503, detail=str(exc)) from exc
        return response

    except SessionOwnershipError as e:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN, detail="Forbidden"
        ) from e
    except SessionLockUnavailable as e:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail=str(e),
            headers={"Retry-After": "1"},
        ) from e
    except HTTPException:
        raise
    except RedisError as e:
        logger.error("Redis dependency unavailable during chat", exc_info=True)
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Conversation storage is temporarily unavailable",
            headers={"Retry-After": "1"},
        ) from e
    except Exception as e:
        logger.error(f"Error processing chat request: {e}", exc_info=True)
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail=f"Failed to process message: {str(e)}",
        )


@router.post(
    "/chat/stream",
    summary="Process chat message with streaming",
    description="Process a user message with streaming response (future implementation)",
)
async def chat_stream(
    request: ChatRequest,
    api_key: str = Depends(verify_api_key),
):
    """
    Stream chat response (placeholder for future implementation).

    This endpoint will support streaming responses using Server-Sent Events (SSE)
    or WebSocket for real-time AI responses.
    """
    raise HTTPException(
        status_code=status.HTTP_501_NOT_IMPLEMENTED,
        detail="Streaming chat is not yet implemented",
    )
