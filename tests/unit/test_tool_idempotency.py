import json

import pytest

from execution.idempotency import (
    IdempotencyConflict,
    IdempotencyInProgress,
    RedisToolIdempotencyStore,
)
from execution.models import ToolResult, ToolStatus


class FakeRedis:
    def __init__(self):
        self.records = {}

    async def set(self, key, value, ex, nx):
        if nx and key in self.records:
            return None
        self.records[key] = value
        return True

    async def get(self, key):
        return self.records.get(key)

    async def eval(self, script, number_of_keys, key, fingerprint, value, ttl):
        record = json.loads(self.records[key])
        if record["fingerprint"] != fingerprint:
            return 0
        self.records[key] = value
        return 1


@pytest.mark.asyncio
async def test_redis_tool_idempotency_claim_replay_and_conflict(monkeypatch):
    from app.auth import tenant_resolver

    redis = FakeRedis()

    async def get_redis_client():
        return redis

    monkeypatch.setattr(tenant_resolver, "get_redis_client", get_redis_client)
    store = RedisToolIdempotencyStore(ttl_seconds=60)
    params = {"ticket_id": "ticket-1"}
    result = ToolResult(
        tool_name="create_ticket",
        status=ToolStatus.SUCCESS,
        data={"created": True},
        execution_time_ms=12,
    )

    assert await store.claim("tenant-1", "create_ticket", "key-1", params) is None
    with pytest.raises(IdempotencyInProgress):
        await store.claim("tenant-1", "create_ticket", "key-1", params)

    await store.complete("tenant-1", "create_ticket", "key-1", params, result)
    replay = await store.claim("tenant-1", "create_ticket", "key-1", params)
    assert replay is not None
    assert replay.data == {"created": True}

    with pytest.raises(IdempotencyConflict):
        await store.claim(
            "tenant-1", "create_ticket", "key-1", {"ticket_id": "ticket-2"}
        )
