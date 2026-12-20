"""Redis Stream consumer with pending recovery and dead-letter handling."""

import asyncio
import importlib
import json
import logging
import os
import socket
from typing import Any, Awaitable, Callable, Optional
from uuid import uuid4

from redis.exceptions import RedisError

from app.auth.tenant_resolver import get_redis_client
from config.settings import settings
from events.redis_streams import WEBHOOK_STREAM_KEY
from execution.workflows.replay_queue import move_to_dead_letter

logger = logging.getLogger(__name__)

WEBHOOK_CONSUMER_GROUP = "support:webhook-workers"
WEBHOOK_ATTEMPTS_PREFIX = "support:webhook:attempts:"
MAX_DELIVERY_ATTEMPTS = 5
PENDING_MIN_IDLE_MS = 30_000
CONSUMER_BATCH_SIZE = 20

WebhookHandler = Callable[[dict[str, Any]], Awaitable[None]]


class WebhookConsumerError(RuntimeError):
    """Raised when the consumer cannot safely initialize or acknowledge work."""


class WebhookStreamConsumer:
    """Process webhook stream entries with at-least-once delivery semantics."""

    def __init__(
        self,
        handler: WebhookHandler,
        *,
        consumer_name: Optional[str] = None,
        max_attempts: int = MAX_DELIVERY_ATTEMPTS,
        min_idle_ms: int = PENDING_MIN_IDLE_MS,
        batch_size: int = CONSUMER_BATCH_SIZE,
    ):
        self.handler = handler
        self.consumer_name = consumer_name or (
            f"{socket.gethostname()}-{os.getpid()}-{uuid4().hex[:8]}"
        )
        self.max_attempts = max_attempts
        self.min_idle_ms = min_idle_ms
        self.batch_size = batch_size
        self._claim_cursor = "0-0"

    async def ensure_group(self) -> None:
        """Create the consumer group, retaining events already in the stream."""
        client = await get_redis_client()
        try:
            await client.xgroup_create(
                WEBHOOK_STREAM_KEY,
                WEBHOOK_CONSUMER_GROUP,
                id="0-0",
                mkstream=True,
            )
        except RedisError as exc:
            if "BUSYGROUP" not in str(exc):
                raise WebhookConsumerError(
                    "Unable to initialize webhook consumer group"
                ) from exc

    async def run_once(self) -> int:
        """Recover pending entries or read a batch of new entries."""
        client = await get_redis_client()
        try:
            cursor, pending, _ = await client.xautoclaim(
                WEBHOOK_STREAM_KEY,
                WEBHOOK_CONSUMER_GROUP,
                self.consumer_name,
                min_idle_time=self.min_idle_ms,
                start_id=self._claim_cursor,
                count=self.batch_size,
            )
            self._claim_cursor = cursor
            entries = pending
            if not entries:
                batches = await client.xreadgroup(
                    WEBHOOK_CONSUMER_GROUP,
                    self.consumer_name,
                    {WEBHOOK_STREAM_KEY: ">"},
                    count=self.batch_size,
                    block=1000,
                )
                entries = [
                    entry for _, stream_entries in batches for entry in stream_entries
                ]
        except RedisError as exc:
            raise WebhookConsumerError("Unable to read webhook stream") from exc

        for stream_id, fields in entries:
            await self._process_entry(client, stream_id, fields)
        return len(entries)

    async def run_forever(self) -> None:
        """Run continuously until cancelled by the process supervisor."""
        await self.ensure_group()
        while True:
            await self.run_once()

    async def _process_entry(self, client, stream_id: str, fields: dict) -> None:
        attempt_key = f"{WEBHOOK_ATTEMPTS_PREFIX}{stream_id}"
        attempt = int(await client.incr(attempt_key))
        await client.expire(attempt_key, settings.webhook_idempotency_ttl_seconds)
        event = None
        try:
            event = self._decode_event(stream_id, fields)
            await self.handler(event)
        except Exception as exc:
            logger.exception(
                "Webhook processing failed",
                extra={"stream_id": stream_id, "attempt": attempt},
            )
            if attempt >= self.max_attempts:
                await move_to_dead_letter(
                    stream_id,
                    event
                    if event is not None
                    else {
                        "stream_id": stream_id,
                        "fields": self._decode_fields(fields),
                    },
                    str(exc),
                )
                await self._ack(client, stream_id)
                await client.delete(attempt_key)
            return

        await self._ack(client, stream_id)
        await client.delete(attempt_key)

    async def _ack(self, client, stream_id: str) -> None:
        try:
            acknowledged = await client.xack(
                WEBHOOK_STREAM_KEY,
                WEBHOOK_CONSUMER_GROUP,
                stream_id,
            )
        except RedisError as exc:
            raise WebhookConsumerError(
                f"Unable to acknowledge webhook {stream_id}"
            ) from exc
        if not acknowledged:
            raise WebhookConsumerError(f"Webhook {stream_id} was not acknowledged")

    @staticmethod
    def _decode_fields(fields: dict) -> dict[str, str]:
        return {
            key.decode() if isinstance(key, bytes) else key: (
                value.decode() if isinstance(value, bytes) else value
            )
            for key, value in fields.items()
        }

    @classmethod
    def _decode_event(cls, stream_id: str, fields: dict) -> dict[str, Any]:
        decoded = cls._decode_fields(fields)
        try:
            payload = json.loads(decoded["payload"])
        except (KeyError, TypeError, ValueError) as exc:
            raise ValueError(f"Webhook stream entry {stream_id} is invalid") from exc
        if not isinstance(payload, dict):
            raise ValueError(
                f"Webhook stream entry {stream_id} payload must be an object"
            )
        return {
            "stream_id": stream_id,
            "event_id": decoded.get("event_id"),
            "source": decoded.get("source"),
            "event_type": decoded.get("event_type"),
            "payload": payload,
        }


def _load_handler(path: Optional[str]) -> WebhookHandler:
    """Load a configured `module:function` event handler."""
    if not path or ":" not in path:
        raise RuntimeError(
            "WEBHOOK_HANDLER must be configured as 'package.module:function'"
        )
    module_name, function_name = path.split(":", 1)
    handler = getattr(importlib.import_module(module_name), function_name, None)
    if not callable(handler):
        raise RuntimeError(f"Configured webhook handler {path!r} is not callable")
    return handler


async def _run_configured_consumer() -> None:
    await WebhookStreamConsumer(_load_handler(settings.webhook_handler)).run_forever()


if __name__ == "__main__":
    asyncio.run(_run_configured_consumer())
