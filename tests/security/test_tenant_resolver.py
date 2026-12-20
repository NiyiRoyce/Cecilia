import json

import pytest
from uuid import uuid4

import app.auth.tenant_resolver as tr
from domain.tenants import TenantUnauthorizedError


class FakeRedis:
    def __init__(self):
        self.store = {}
        self.sets = {}

    async def set(self, key, value):
        self.store[key] = value

    async def get(self, key):
        return self.store.get(key)

    async def delete(self, key):
        return 1 if self.store.pop(key, None) is not None else 0

    async def persist(self, key):
        return key in self.store

    async def eval(
        self, script, key_count, tenant_key, mapping_key, payload, key_hash, tenant_id
    ):
        current = self.store.get(tenant_key)
        if current:
            previous_hash = json.loads(current).get("api_key_hash")
            if previous_hash and previous_hash != key_hash:
                self.store.pop(f"tenant:apikey:{previous_hash}", None)
        self.store[tenant_key] = payload
        self.store[mapping_key] = tenant_id
        return 1

    async def sadd(self, key, member):
        self.sets.setdefault(key, set()).add(member)

    async def srem(self, key, member):
        s = self.sets.get(key)
        if s and member in s:
            s.remove(member)

    async def smembers(self, key):
        return set(self.sets.get(key, set()))


@pytest.mark.asyncio
async def test_add_and_resolve_tenant_api_key(monkeypatch):
    fake = FakeRedis()

    async def _get_client():
        return fake

    monkeypatch.setattr(tr, "get_redis_client", _get_client)

    tenant_id = uuid4()
    api_key = "s3cr3t"

    await tr.add_tenant_api_key_mapping(tenant_id=tenant_id, name="T", api_key=api_key)

    tenant = await tr.resolve_tenant_from_api_key(api_key)
    assert str(tenant.tenant_id) == str(tenant_id)
    assert f"tenant:apikey:{tr.hash_api_key(api_key)}" in fake.store
    assert f"tenant:{tenant_id}" in fake.store


@pytest.mark.asyncio
async def test_revoke_tenant_api_key_preserves_tenant_record(monkeypatch):
    fake = FakeRedis()

    async def _get_client():
        return fake

    monkeypatch.setattr(tr, "get_redis_client", _get_client)
    tenant_id = uuid4()
    api_key = "revocable-key"
    await tr.add_tenant_api_key_mapping(tenant_id, "Tenant", api_key)

    assert await tr.revoke_tenant_api_key(api_key)
    assert f"tenant:{tenant_id}" in fake.store
    with pytest.raises(TenantUnauthorizedError):
        await tr.resolve_tenant_from_api_key(api_key)


@pytest.mark.asyncio
async def test_tenant_plan_can_be_updated(monkeypatch):
    fake = FakeRedis()

    async def _get_client():
        return fake

    monkeypatch.setattr(tr, "get_redis_client", _get_client)
    tenant_id = uuid4()
    await tr.add_tenant_api_key_mapping(
        tenant_id=tenant_id,
        name="Tenant",
        api_key="plan-key",
        plan="paid",
    )

    updated = await tr.update_tenant_plan(tenant_id, "enterprise")
    resolved = await tr.resolve_tenant_from_api_key("plan-key")
    assert updated.plan == "enterprise"
    assert resolved.plan == "enterprise"


@pytest.mark.asyncio
async def test_rotating_tenant_api_key_revokes_the_previous_key(monkeypatch):
    fake = FakeRedis()

    async def _get_client():
        return fake

    monkeypatch.setattr(tr, "get_redis_client", _get_client)
    tenant_id = uuid4()
    await tr.add_tenant_api_key_mapping(tenant_id, "Tenant", "old-key")
    await tr.add_tenant_api_key_mapping(tenant_id, "Tenant", "new-key")

    with pytest.raises(TenantUnauthorizedError):
        await tr.resolve_tenant_from_api_key("old-key")
    assert str((await tr.resolve_tenant_from_api_key("new-key")).tenant_id) == str(
        tenant_id
    )


@pytest.mark.asyncio
async def test_invalid_api_key_raises(monkeypatch):
    fake = FakeRedis()

    async def _get_client():
        return fake

    monkeypatch.setattr(tr, "get_redis_client", _get_client)

    with pytest.raises(TenantUnauthorizedError):
        await tr.resolve_tenant_from_api_key("nope")
