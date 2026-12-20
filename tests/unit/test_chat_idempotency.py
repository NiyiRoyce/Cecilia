import json

import pytest

from app.api import chat_idempotency
from app.schemas.response import ChatResponse


class FakeRedis:
    def __init__(self):
        self.values = {}

    async def set(self, key, value, *, ex, nx):
        if nx and key in self.values:
            return None
        self.values[key] = value
        return True

    async def get(self, key):
        return self.values.get(key)

    async def eval(self, script, key_count, key, fingerprint, record, ttl):
        current = self.values.get(key)
        if current is None:
            return 0
        existing = json.loads(current)
        if existing["fingerprint"] != fingerprint or existing["status"] != "processing":
            return 0
        self.values[key] = record
        return 1


@pytest.mark.asyncio
async def test_chat_idempotency_returns_original_response_on_replay(monkeypatch):
    redis = FakeRedis()

    async def get_client():
        return redis

    from app.auth import tenant_resolver

    monkeypatch.setattr(tenant_resolver, "get_redis_client", get_client)
    tenant_id = "tenant-a"
    key = "chat-request-1"
    fingerprint = "request-fingerprint"

    session_id, replay = await chat_idempotency.reserve_chat_request(
        tenant_id, key, fingerprint, None
    )
    assert replay is None

    response = ChatResponse(
        success=True,
        message="answer",
        request_id="request-1",
        metadata={"session_id": session_id},
    )
    await chat_idempotency.complete_chat_request(
        tenant_id, key, fingerprint, session_id, response
    )

    replay_session_id, replay_response = await chat_idempotency.reserve_chat_request(
        tenant_id, key, fingerprint, None
    )
    assert replay_session_id == session_id
    assert replay_response == response


@pytest.mark.asyncio
async def test_chat_idempotency_rejects_reuse_with_different_payload(monkeypatch):
    redis = FakeRedis()

    async def get_client():
        return redis

    from app.auth import tenant_resolver

    monkeypatch.setattr(tenant_resolver, "get_redis_client", get_client)
    await chat_idempotency.reserve_chat_request("tenant-a", "key", "first", None)

    with pytest.raises(chat_idempotency.ChatIdempotencyConflict):
        await chat_idempotency.reserve_chat_request(
            "tenant-a", "key", "different", None
        )


@pytest.mark.asyncio
async def test_chat_idempotency_keeps_inflight_request_reserved(monkeypatch):
    redis = FakeRedis()

    async def get_client():
        return redis

    from app.auth import tenant_resolver

    monkeypatch.setattr(tenant_resolver, "get_redis_client", get_client)
    await chat_idempotency.reserve_chat_request("tenant-a", "key", "same", None)

    with pytest.raises(chat_idempotency.ChatIdempotencyInProgress):
        await chat_idempotency.reserve_chat_request("tenant-a", "key", "same", None)
