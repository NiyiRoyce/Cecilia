"""Session management endpoints."""

from fastapi import APIRouter, Depends, HTTPException, status, Path, Header
from redis.exceptions import RedisError
from typing import List
import logging
import hashlib
import json

from app.schemas.request import CreateSessionRequest, UpdateSessionRequest
from app.schemas.response import SessionResponse, ConversationHistoryResponse
from app.schemas.error import ErrorResponse, NotFoundError
from app.dependencies import get_memory_manager, verify_api_key
from domain.tenants import Tenant
from memory.store import SessionLockUnavailable, SessionOwnershipError
from memory import MemoryManager
from app.api.session_idempotency import (
    IdempotencyConflict,
    IdempotencyStoreUnavailable,
    reserve_session_id,
)

router = APIRouter()
logger = logging.getLogger(__name__)


@router.post(
    "/sessions",
    response_model=SessionResponse,
    status_code=status.HTTP_201_CREATED,
    responses={
        201: {"description": "Session created successfully"},
        400: {"model": ErrorResponse},
        401: {"model": ErrorResponse},
        409: {"model": ErrorResponse, "description": "Idempotency key conflict"},
        503: {"model": ErrorResponse, "description": "Idempotency storage unavailable"},
        500: {"model": ErrorResponse},
    },
    summary="Create new session",
    description=(
        "Create a new conversation session. Repeating a request with the same "
        "Idempotency-Key and payload returns the original session."
    ),
)
async def create_session(
    request: CreateSessionRequest,
    idempotency_key: str | None = Header(
        None, alias="Idempotency-Key", min_length=1, max_length=255
    ),
    memory: MemoryManager = Depends(get_memory_manager),
    api_key: Tenant = Depends(verify_api_key),
) -> SessionResponse:
    """
    Create a new conversation session.

    Args:
        request: Session creation request
        idempotency_key: Optional key used to safely replay session creation
        memory: Memory manager
        api_key: Verified API key

    Returns:
        SessionResponse with new session details
    """
    try:
        tenant_id = str(api_key.tenant_id)
        metadata = request.metadata or {}
        session_id = None

        if idempotency_key is not None:
            fingerprint = hashlib.sha256(
                json.dumps(
                    {"user_id": request.user_id, "metadata": metadata},
                    sort_keys=True,
                    separators=(",", ":"),
                ).encode("utf-8")
            ).hexdigest()
            try:
                session_id, _ = await reserve_session_id(
                    tenant_id, idempotency_key, fingerprint
                )
            except IdempotencyConflict as exc:
                raise HTTPException(
                    status_code=status.HTTP_409_CONFLICT, detail=str(exc)
                ) from exc
            except IdempotencyStoreUnavailable as exc:
                raise HTTPException(
                    status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
                    detail=str(exc),
                ) from exc

            session = await memory.get_session(session_id, tenant_id=tenant_id)
            if session is None:
                session = await memory.create_session(
                    user_id=request.user_id,
                    session_id=session_id,
                    metadata=metadata,
                    tenant_id=tenant_id,
                )
        else:
            session = await memory.create_session(
                user_id=request.user_id,
                metadata=metadata,
                tenant_id=tenant_id,
            )

        logger.info(f"Created session {session.session_id} for user {request.user_id}")

        return SessionResponse(
            success=True,
            session_id=session.session_id,
            user_id=session.user_id,
            created_at=session.created_at.isoformat(),
            updated_at=session.updated_at.isoformat(),
            message_count=len(session.messages),
            metadata=session.metadata,
        )

    except HTTPException:
        raise
    except RedisError as exc:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Session storage is temporarily unavailable",
            headers={"Retry-After": "1"},
        ) from exc
    except Exception as e:
        logger.error(f"Error creating session: {e}", exc_info=True)
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail=f"Failed to create session: {str(e)}",
        )


@router.get(
    "/sessions/{session_id}",
    response_model=SessionResponse,
    responses={
        200: {"description": "Session found"},
        404: {"model": NotFoundError, "description": "Session not found"},
        401: {"model": ErrorResponse},
    },
    summary="Get session",
    description="Retrieve session details",
)
async def get_session(
    session_id: str = Path(..., description="Session identifier"),
    memory: MemoryManager = Depends(get_memory_manager),
    api_key: Tenant = Depends(verify_api_key),
) -> SessionResponse:
    """
    Get session details.

    Args:
        session_id: Session identifier
        memory: Memory manager
        api_key: Verified API key

    Returns:
        SessionResponse with session details
    """
    try:
        session = await memory.get_session(session_id, tenant_id=str(api_key.tenant_id))
    except SessionOwnershipError:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Forbidden")

    if not session:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"Session {session_id} not found",
        )

    return SessionResponse(
        success=True,
        session_id=session.session_id,
        user_id=session.user_id,
        created_at=session.created_at.isoformat(),
        updated_at=session.updated_at.isoformat(),
        message_count=len(session.messages),
        metadata=session.metadata,
    )


@router.patch(
    "/sessions/{session_id}",
    response_model=SessionResponse,
    responses={
        200: {"description": "Session updated"},
        404: {"model": NotFoundError},
        401: {"model": ErrorResponse},
    },
    summary="Update session",
    description="Update session metadata",
)
async def update_session(
    request: UpdateSessionRequest,
    session_id: str = Path(..., description="Session identifier"),
    memory: MemoryManager = Depends(get_memory_manager),
    api_key: Tenant = Depends(verify_api_key),
) -> SessionResponse:
    """
    Update session metadata.

    Args:
        request: Update request
        session_id: Session identifier
        memory: Memory manager
        api_key: Verified API key

    Returns:
        SessionResponse with updated session
    """
    # Check if session exists and belongs to tenant
    try:
        session = await memory.get_session(session_id, tenant_id=str(api_key.tenant_id))
    except SessionOwnershipError:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Forbidden")

    if not session:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"Session {session_id} not found",
        )

    try:
        await memory.update_session_metadata(
            session_id=session_id,
            metadata=request.metadata,
            merge=request.merge,
            tenant_id=str(api_key.tenant_id),
        )

        # Fetch updated session
        updated_session = await memory.get_session(
            session_id, tenant_id=str(api_key.tenant_id)
        )

        # Guard against None session
        if not updated_session:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail="Session not found after update",
            )

        return SessionResponse(
            success=True,
            session_id=updated_session.session_id,
            user_id=updated_session.user_id,
            created_at=updated_session.created_at.isoformat()
            if updated_session.created_at
            else None,
            updated_at=updated_session.updated_at.isoformat()
            if updated_session.updated_at
            else None,
            message_count=len(updated_session.messages),
            metadata=updated_session.metadata,
        )

    except SessionLockUnavailable as exc:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail=str(exc),
            headers={"Retry-After": "1"},
        ) from exc
    except RedisError as exc:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Session storage is temporarily unavailable",
            headers={"Retry-After": "1"},
        ) from exc
    except Exception as e:
        logger.error(f"Error updating session: {e}", exc_info=True)
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail=f"Failed to update session: {str(e)}",
        )


@router.delete(
    "/sessions/{session_id}",
    status_code=status.HTTP_204_NO_CONTENT,
    responses={
        204: {"description": "Session deleted"},
        404: {"model": NotFoundError},
        401: {"model": ErrorResponse},
    },
    summary="Delete session",
    description="Delete a conversation session",
)
async def delete_session(
    session_id: str = Path(..., description="Session identifier"),
    memory: MemoryManager = Depends(get_memory_manager),
    api_key: Tenant = Depends(verify_api_key),
):
    """
    Delete a conversation session.

    Args:
        session_id: Session identifier
        memory: Memory manager
        api_key: Verified API key
    """
    try:
        deleted = await memory.delete_session(
            session_id, tenant_id=str(api_key.tenant_id)
        )
    except SessionOwnershipError:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Forbidden")
    except SessionLockUnavailable as exc:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail=str(exc),
            headers={"Retry-After": "1"},
        ) from exc

    if not deleted:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"Session {session_id} not found",
        )

    logger.info(f"Deleted session {session_id}")


@router.get(
    "/sessions/{session_id}/history",
    response_model=ConversationHistoryResponse,
    responses={
        200: {"description": "Conversation history"},
        404: {"model": NotFoundError},
        401: {"model": ErrorResponse},
    },
    summary="Get conversation history",
    description="Retrieve conversation history for a session",
)
async def get_conversation_history(
    session_id: str = Path(..., description="Session identifier"),
    limit: int = 50,
    memory: MemoryManager = Depends(get_memory_manager),
    api_key: Tenant = Depends(verify_api_key),
) -> ConversationHistoryResponse:
    """
    Get conversation history.

    Args:
        session_id: Session identifier
        limit: Maximum messages to return
        memory: Memory manager
        api_key: Verified API key

    Returns:
        ConversationHistoryResponse with messages
    """
    try:
        session = await memory.get_session(session_id, tenant_id=str(api_key.tenant_id))
    except SessionOwnershipError:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Forbidden")

    if not session:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"Session {session_id} not found",
        )

    messages = await memory.get_conversation_history(
        session_id=session_id,
        limit=limit,
        include_summary=True,
        tenant_id=str(api_key.tenant_id),
    )

    return ConversationHistoryResponse(
        success=True,
        session_id=session_id,
        messages=[
            {
                "role": msg.role,
                "content": msg.content,
                "timestamp": msg.timestamp.isoformat(),
                "metadata": msg.metadata,
            }
            for msg in messages
        ],
        total_count=len(session.messages),
        has_summary=session.summary is not None,
    )


@router.get(
    "/users/{user_id}/sessions",
    response_model=List[SessionResponse],
    responses={
        200: {"description": "User sessions"},
        401: {"model": ErrorResponse},
    },
    summary="List user sessions",
    description="List all sessions for a user",
)
async def list_user_sessions(
    user_id: str = Path(..., description="User identifier"),
    limit: int = 10,
    memory: MemoryManager = Depends(get_memory_manager),
    api_key: Tenant = Depends(verify_api_key),
) -> List[SessionResponse]:
    """
    List sessions for a user.

    Args:
        user_id: User identifier
        limit: Maximum sessions to return
        memory: Memory manager
        api_key: Verified API key

    Returns:
        List of SessionResponse
    """
    sessions = await memory.list_user_sessions(
        user_id=user_id, limit=limit, tenant_id=str(api_key.tenant_id)
    )

    return [
        SessionResponse(
            success=True,
            session_id=session.session_id,
            user_id=session.user_id,
            created_at=session.created_at.isoformat(),
            updated_at=session.updated_at.isoformat(),
            message_count=len(session.messages),
            metadata=session.metadata,
        )
        for session in sessions
    ]
