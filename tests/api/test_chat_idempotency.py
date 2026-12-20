import json

import pytest
from fastapi import HTTPException

from app.api.chat import chat
from app.schemas.request import ChatRequest
from config.settings import settings
from domain.tenants import Tenant, hash_api_key
from memory.manager import MemoryManager
from memory.store import InMemoryStore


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
        previous = json.loads(current)
        if previous["fingerprint"] != fingerprint or previous["status"] != "processing":
            return 0
        self.values[key] = record
        return 1


class FakeOrchestrator:
    def __init__(self):
        self.calls = 0

    async def process_request(self, **kwargs):
        self.calls += 1
        return {
            "success": True,
            "message": "answer",
            "intent": "general",
            "metadata": {
                "request_id": "request-1",
                "metrics": {"overall_confidence": 0.9},
            },
        }


@pytest.mark.asyncio
async def test_chat_retry_replays_response_without_adding_duplicate_messages(
    monkeypatch,
):
    redis = FakeRedis()

    async def get_client():
        return redis

    from app.auth import tenant_resolver

    monkeypatch.setattr(tenant_resolver, "get_redis_client", get_client)
    monkeypatch.setattr(settings, "redis_url", None)
    tenant = Tenant(name="Tenant", api_key_hash=hash_api_key("key"))
    memory = MemoryManager(
        store=InMemoryStore(), llm_router=None, enable_summarization=False
    )
    orchestrator = FakeOrchestrator()
    request = ChatRequest(message="Hello")

    first = await chat(
        request,
        orchestrator,
        memory,
        tenant,
        {"app_name": "test", "app_env": "test"},
        "chat-idem-1",
    )
    replay = await chat(
        request,
        orchestrator,
        memory,
        tenant,
        {"app_name": "test", "app_env": "test"},
        "chat-idem-1",
    )

    assert replay == first
    assert orchestrator.calls == 1
    session_id = first.metadata["session_id"]
    session = await memory.get_session(session_id, tenant_id=str(tenant.tenant_id))
    assert [message.role for message in session.messages] == ["user", "assistant"]


@pytest.mark.asyncio
async def test_chat_idempotency_key_conflict_returns_409(monkeypatch):
    redis = FakeRedis()

    async def get_client():
        return redis

    from app.auth import tenant_resolver

    monkeypatch.setattr(tenant_resolver, "get_redis_client", get_client)
    monkeypatch.setattr(settings, "redis_url", None)
    tenant = Tenant(name="Tenant", api_key_hash=hash_api_key("key"))
    memory = MemoryManager(
        store=InMemoryStore(), llm_router=None, enable_summarization=False
    )
    orchestrator = FakeOrchestrator()
    args = (
        orchestrator,
        memory,
        tenant,
        {"app_name": "test", "app_env": "test"},
        "chat-idem-2",
    )
    await chat(ChatRequest(message="first"), *args)

    with pytest.raises(HTTPException) as exc_info:
        await chat(ChatRequest(message="different"), *args)

    assert exc_info.value.status_code == 409
    assert orchestrator.calls == 1
