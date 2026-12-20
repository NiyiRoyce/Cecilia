from fastapi import Header
from fastapi.testclient import TestClient

from app.dependencies import get_memory_manager, verify_api_key
from app.main import create_app
from config.settings import settings
from domain.tenants import Tenant, hash_api_key
from memory.manager import MemoryManager
from memory.store import InMemoryStore


def test_rate_limit_is_partitioned_by_resolved_tenant(monkeypatch):
    application = create_app()
    tenants = {
        "key-a": Tenant(name="A", api_key_hash=hash_api_key("key-a")),
        "key-b": Tenant(name="B", api_key_hash=hash_api_key("key-b")),
    }

    async def resolve(api_key):
        return tenants[api_key]

    async def verify(x_api_key: str = Header(..., alias="X-API-Key")):
        return tenants[x_api_key]

    monkeypatch.setattr(settings, "redis_url", None)
    monkeypatch.setattr(settings, "rate_limit_requests_per_minute", 1)
    from app.middleware import tenant_context

    monkeypatch.setattr(tenant_context, "resolve_tenant_from_api_key", resolve)
    application.dependency_overrides[verify_api_key] = verify
    application.dependency_overrides[get_memory_manager] = lambda: MemoryManager(
        store=InMemoryStore(), llm_router=None, enable_summarization=False
    )
    client = TestClient(application)
    try:
        first = client.post(
            "/api/v1/sessions",
            json={"user_id": "user"},
            headers={"X-API-Key": "key-a"},
        )
        over_limit = client.post(
            "/api/v1/sessions",
            json={"user_id": "user"},
            headers={"X-API-Key": "key-a"},
        )
        other_tenant = client.post(
            "/api/v1/sessions",
            json={"user_id": "user"},
            headers={"X-API-Key": "key-b"},
        )
    finally:
        application.dependency_overrides.pop(verify_api_key, None)
        application.dependency_overrides.pop(get_memory_manager, None)

    assert first.status_code == 201
    assert over_limit.status_code == 429
    assert other_tenant.status_code == 201
