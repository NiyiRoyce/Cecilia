"""Redis-backed retry and dead-letter helpers for webhook consumers."""

import json
from typing import Any

from redis.exceptions import RedisError

from app.auth.tenant_resolver import get_redis_client

WEBHOOK_RETRY_QUEUE_KEY = "support:webhooks:retry"
WEBHOOK_DEAD_LETTER_QUEUE_KEY = "support:webhooks:dead-letter"


class ReplayQueueError(RuntimeError):
    """Raised when replay queue persistence fails."""


async def enqueue_retry(
    stream_id: str,
    payload: dict[str, Any],
    retry_at_epoch_seconds: int,
) -> None:
    """Schedule a failed webhook entry for redelivery."""
    try:
        client = await get_redis_client()
        member = json.dumps(
            {"stream_id": stream_id, "payload": payload},
            sort_keys=True,
            separators=(",", ":"),
        )
        await client.zadd(
            WEBHOOK_RETRY_QUEUE_KEY,
            {member: retry_at_epoch_seconds},
        )
    except (RedisError, RuntimeError) as exc:
        raise ReplayQueueError("Unable to schedule webhook retry") from exc


async def move_to_dead_letter(
    stream_id: str,
    payload: dict[str, Any],
    error: str,
) -> None:
    """Persist a webhook that exhausted its retry policy."""
    try:
        client = await get_redis_client()
        await client.hset(
            WEBHOOK_DEAD_LETTER_QUEUE_KEY,
            key=stream_id,
            value=json.dumps(
                {"payload": payload, "error": error},
                sort_keys=True,
                separators=(",", ":"),
            ),
        )
    except (RedisError, RuntimeError) as exc:
        raise ReplayQueueError("Unable to move webhook to dead-letter queue") from exc
