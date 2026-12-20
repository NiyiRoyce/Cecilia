"""Redis-backed idempotency keys for session creation."""

import hashlib
import hmac
import json
import uuid
from typing import Tuple

from redis.exceptions import RedisError

from config.settings import settings


class IdempotencyConflict(Exception):
    """Raised when an idempotency key is reused for a different request."""


class IdempotencyStoreUnavailable(Exception):
    """Raised when idempotency state cannot be safely read or written."""


async def reserve_session_id(
    tenant_id: str, idempotency_key: str, request_fingerprint: str
) -> Tuple[str, bool]:
    """Reserve or retrieve the stable session ID associated with a request."""
    digest = hashlib.sha256(
        f"{tenant_id}:{idempotency_key}".encode("utf-8")
    ).hexdigest()
    redis_key = f"support:session:idempotency:{digest}"
    record = {
        "request_fingerprint": request_fingerprint,
        "session_id": str(uuid.uuid4()),
    }

    try:
        from app.auth.tenant_resolver import get_redis_client

        client = await get_redis_client()
        created = await client.set(
            redis_key,
            json.dumps(record, separators=(",", ":"), sort_keys=True),
            ex=settings.session_idempotency_ttl_seconds,
            nx=True,
        )
        if created:
            return record["session_id"], True

        stored = await client.get(redis_key)
    except (RedisError, RuntimeError) as exc:
        raise IdempotencyStoreUnavailable(
            "Session idempotency storage is unavailable"
        ) from exc

    if stored is None:
        raise IdempotencyStoreUnavailable(
            "Session idempotency record expired during request"
        )

    try:
        stored_record = json.loads(stored)
        stored_fingerprint = stored_record["request_fingerprint"]
        session_id = stored_record["session_id"]
    except (TypeError, ValueError, KeyError, UnicodeDecodeError) as exc:
        raise IdempotencyStoreUnavailable(
            "Session idempotency record is invalid"
        ) from exc

    if not isinstance(stored_fingerprint, str) or not isinstance(session_id, str):
        raise IdempotencyStoreUnavailable(
            "Session idempotency record is invalid"
        )

    if not hmac.compare_digest(stored_fingerprint, request_fingerprint):
        raise IdempotencyConflict(
            "Idempotency-Key was already used with a different request"
        )

    return session_id, False
