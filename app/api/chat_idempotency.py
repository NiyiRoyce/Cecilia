"""Redis-backed idempotency for complete chat requests."""

import hashlib
import hmac
import json
import uuid
from typing import Optional, Tuple

from redis.exceptions import RedisError

from app.schemas.response import ChatResponse
from config.settings import settings


class ChatIdempotencyConflict(Exception):
    """A chat idempotency key was reused with a different request."""


class ChatIdempotencyInProgress(Exception):
    """A request with this idempotency key is still processing."""


class ChatIdempotencyUnavailable(Exception):
    """Chat idempotency could not be safely checked or persisted."""


_COMPLETE_SCRIPT = """
local current = redis.call("GET", KEYS[1])
if not current then return 0 end
local record = cjson.decode(current)
if record.fingerprint ~= ARGV[1] or record.status ~= "processing" then return 0 end
redis.call("SET", KEYS[1], ARGV[2], "EX", ARGV[3])
return 1
"""

_CANCEL_SCRIPT = """
local current = redis.call("GET", KEYS[1])
if not current then return 0 end
local record = cjson.decode(current)
if record.fingerprint ~= ARGV[1] or record.status ~= "processing" then return 0 end
return redis.call("DEL", KEYS[1])
"""


def _redis_key(tenant_id: str, idempotency_key: str) -> str:
    digest = hashlib.sha256(
        f"{tenant_id}:{idempotency_key}".encode("utf-8")
    ).hexdigest()
    return f"support:chat:idempotency:{digest}"


async def reserve_chat_request(
    tenant_id: str,
    idempotency_key: str,
    fingerprint: str,
    requested_session_id: Optional[str],
) -> Tuple[str, Optional[ChatResponse]]:
    """Reserve a request, or return the original response on replay."""
    session_id = requested_session_id or f"session_{uuid.uuid4().hex}"
    record = {
        "fingerprint": fingerprint,
        "session_id": session_id,
        "status": "processing",
    }
    key = _redis_key(tenant_id, idempotency_key)

    try:
        from app.auth.tenant_resolver import get_redis_client

        client = await get_redis_client()
        created = await client.set(
            key,
            json.dumps(record, separators=(",", ":"), sort_keys=True),
            ex=settings.chat_idempotency_ttl_seconds,
            nx=True,
        )
        if created:
            return session_id, None
        stored = await client.get(key)
    except (RedisError, RuntimeError) as exc:
        raise ChatIdempotencyUnavailable(
            "Chat idempotency storage is unavailable"
        ) from exc

    if stored is None:
        raise ChatIdempotencyUnavailable(
            "Chat idempotency record expired during request"
        )
    try:
        previous = json.loads(stored)
        stored_fingerprint = previous["fingerprint"]
        status = previous["status"]
        previous_session_id = previous["session_id"]
    except (TypeError, ValueError, KeyError, UnicodeDecodeError) as exc:
        raise ChatIdempotencyUnavailable("Chat idempotency record is invalid") from exc

    if not isinstance(stored_fingerprint, str) or not isinstance(
        previous_session_id, str
    ):
        raise ChatIdempotencyUnavailable("Chat idempotency record is invalid")
    if not hmac.compare_digest(stored_fingerprint, fingerprint):
        raise ChatIdempotencyConflict(
            "Idempotency-Key was already used with a different chat request"
        )
    if status == "processing":
        raise ChatIdempotencyInProgress(
            "A chat request with this Idempotency-Key is still processing"
        )
    if status != "completed" or not isinstance(previous.get("response"), str):
        raise ChatIdempotencyUnavailable("Chat idempotency record is invalid")

    try:
        response = ChatResponse.model_validate_json(previous["response"])
    except ValueError as exc:
        raise ChatIdempotencyUnavailable(
            "Stored chat idempotency response is invalid"
        ) from exc
    return previous_session_id, response


async def complete_chat_request(
    tenant_id: str,
    idempotency_key: str,
    fingerprint: str,
    session_id: str,
    response: ChatResponse,
) -> None:
    """Persist the response so retries return the same result."""
    key = _redis_key(tenant_id, idempotency_key)
    record = json.dumps(
        {
            "fingerprint": fingerprint,
            "session_id": session_id,
            "status": "completed",
            "response": response.model_dump_json(),
        },
        separators=(",", ":"),
        sort_keys=True,
    )
    try:
        from app.auth.tenant_resolver import get_redis_client

        client = await get_redis_client()
        completed = await client.eval(
            _COMPLETE_SCRIPT,
            1,
            key,
            fingerprint,
            record,
            settings.chat_idempotency_ttl_seconds,
        )
    except (RedisError, RuntimeError) as exc:
        raise ChatIdempotencyUnavailable(
            "Chat idempotency result could not be persisted"
        ) from exc
    if not completed:
        raise ChatIdempotencyUnavailable(
            "Chat idempotency reservation was lost before completion"
        )


async def cancel_chat_request(
    tenant_id: str, idempotency_key: str, fingerprint: str
) -> None:
    """Release a request reservation when it was rejected before processing."""
    try:
        from app.auth.tenant_resolver import get_redis_client

        client = await get_redis_client()
        await client.eval(
            _CANCEL_SCRIPT,
            1,
            _redis_key(tenant_id, idempotency_key),
            fingerprint,
        )
    except (RedisError, RuntimeError) as exc:
        raise ChatIdempotencyUnavailable(
            "Chat idempotency reservation could not be released"
        ) from exc
