"""Tenant-scoped idempotency records for side-effecting tool calls."""

from __future__ import annotations

import hashlib
import json
from typing import Optional, Protocol

from redis.exceptions import RedisError

from config.settings import settings
from execution.models import ToolResult


class IdempotencyConflict(Exception):
    """An idempotency key was reused for a different operation."""


class IdempotencyInProgress(Exception):
    """The operation for this idempotency key is still running."""


class IdempotencyStoreError(Exception):
    """The idempotency store could not safely process the operation."""


class IdempotencyStore(Protocol):
    async def claim(
        self,
        tenant_id: str,
        tool_name: str,
        idempotency_key: str,
        params: dict,
    ) -> Optional[ToolResult]:
        """Claim a new operation or return its completed result."""

    async def complete(
        self,
        tenant_id: str,
        tool_name: str,
        idempotency_key: str,
        params: dict,
        result: ToolResult,
    ) -> None:
        """Persist the completed operation result."""


class RedisToolIdempotencyStore:
    """Redis-backed idempotency store with fail-closed reservation semantics."""

    def __init__(self, ttl_seconds: Optional[int] = None):
        self.ttl_seconds = (
            ttl_seconds or settings.execution_idempotency_ttl_seconds
        )

    async def claim(
        self,
        tenant_id: str,
        tool_name: str,
        idempotency_key: str,
        params: dict,
    ) -> Optional[ToolResult]:
        redis_key, fingerprint = self._key_and_fingerprint(
            tenant_id, tool_name, idempotency_key, params
        )
        processing_record = json.dumps(
            {"fingerprint": fingerprint, "status": "processing"},
            separators=(",", ":"),
            sort_keys=True,
        )
        try:
            from app.auth.tenant_resolver import get_redis_client

            client = await get_redis_client()
            created = await client.set(
                redis_key,
                processing_record,
                ex=self.ttl_seconds,
                nx=True,
            )
            if created:
                return None
            stored = await client.get(redis_key)
        except (RedisError, RuntimeError) as exc:
            raise IdempotencyStoreError(
                "Tool idempotency storage is unavailable"
            ) from exc

        if stored is None:
            raise IdempotencyStoreError(
                "Tool idempotency record expired during execution"
            )
        try:
            record = json.loads(stored)
            stored_fingerprint = record["fingerprint"]
            status = record["status"]
        except (TypeError, ValueError, KeyError, UnicodeDecodeError) as exc:
            raise IdempotencyStoreError(
                "Tool idempotency record is invalid"
            ) from exc

        if stored_fingerprint != fingerprint:
            raise IdempotencyConflict(
                "Idempotency key was already used for a different operation"
            )
        if status == "processing":
            raise IdempotencyInProgress(
                "An operation with this idempotency key is already in progress"
            )
        if status != "completed" or not isinstance(record.get("result"), str):
            raise IdempotencyStoreError("Tool idempotency record is invalid")
        try:
            return ToolResult.model_validate_json(record["result"])
        except ValueError as exc:
            raise IdempotencyStoreError(
                "Stored tool idempotency result is invalid"
            ) from exc

    async def complete(
        self,
        tenant_id: str,
        tool_name: str,
        idempotency_key: str,
        params: dict,
        result: ToolResult,
    ) -> None:
        redis_key, fingerprint = self._key_and_fingerprint(
            tenant_id, tool_name, idempotency_key, params
        )
        completed_record = json.dumps(
            {
                "fingerprint": fingerprint,
                "status": "completed",
                "result": result.model_dump_json(),
            },
            separators=(",", ":"),
            sort_keys=True,
        )
        compare_and_set = """
        local current = redis.call('GET', KEYS[1])
        if not current then return 0 end
        local record = cjson.decode(current)
        if record.fingerprint ~= ARGV[1] then return 0 end
        redis.call('SET', KEYS[1], ARGV[2], 'EX', ARGV[3])
        return 1
        """
        try:
            from app.auth.tenant_resolver import get_redis_client

            client = await get_redis_client()
            completed = await client.eval(
                compare_and_set,
                1,
                redis_key,
                fingerprint,
                completed_record,
                self.ttl_seconds,
            )
        except (RedisError, RuntimeError) as exc:
            raise IdempotencyStoreError(
                "Tool idempotency result could not be persisted"
            ) from exc
        if not completed:
            raise IdempotencyStoreError(
                "Tool idempotency reservation was lost before completion"
            )

    @staticmethod
    def _key_and_fingerprint(
        tenant_id: str,
        tool_name: str,
        idempotency_key: str,
        params: dict,
    ) -> tuple[str, str]:
        try:
            fingerprint_payload = json.dumps(
                {"tool_name": tool_name, "params": params},
                separators=(",", ":"),
                sort_keys=True,
            )
        except (TypeError, ValueError) as exc:
            raise IdempotencyStoreError(
                "Tool parameters cannot be fingerprinted"
            ) from exc
        fingerprint = hashlib.sha256(fingerprint_payload.encode("utf-8")).hexdigest()
        key_digest = hashlib.sha256(
            f"{tenant_id}:{tool_name}:{idempotency_key}".encode("utf-8")
        ).hexdigest()
        return f"support:tool:idempotency:{key_digest}", fingerprint
