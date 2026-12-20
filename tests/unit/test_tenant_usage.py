import pytest

from app.tenant_usage import (
    TenantConcurrencyLimitExceeded,
    TenantUsageLimitExceeded,
    TenantUsageStore,
)
from config.settings import settings
from domain.tenants import Tenant, hash_api_key


class FakeRedis:
    def __init__(self):
        self.values = {}

    async def eval(self, script, key_count, *args):
        keys, values = args[:key_count], args[key_count:]
        if key_count == 3:
            request_key, token_key, cost_key = keys
            request_limit, token_limit, cost_limit, ttl = values
            requests = int(self.values.get(request_key, 0))
            tokens = int(self.values.get(token_key, 0))
            cost = int(self.values.get(cost_key, 0))
            if request_limit > 0 and requests >= request_limit:
                return [0, "requests_per_day"]
            if token_limit > 0 and tokens >= token_limit:
                return [0, "monthly_tokens"]
            if cost_limit > 0 and cost >= cost_limit:
                return [0, "monthly_cost_usd"]
            self.values[request_key] = requests + 1
            return [1, requests + 1]

        token_key, cost_key = keys
        token_delta, cost_delta, ttl = values
        self.values[token_key] = int(self.values.get(token_key, 0)) + int(token_delta)
        self.values[cost_key] = int(self.values.get(cost_key, 0)) + int(cost_delta)
        return [self.values[token_key], self.values[cost_key]]

    async def get(self, key):
        return self.values.get(key)

    async def mget(self, *keys):
        return [self.values.get(key) for key in keys]


@pytest.mark.asyncio
async def test_tenant_request_quota_and_usage_are_isolated(monkeypatch):
    redis = FakeRedis()

    async def get_client():
        return redis

    from app.auth import tenant_resolver

    monkeypatch.setattr(tenant_resolver, "get_redis_client", get_client)
    monkeypatch.setattr(settings, "free_plan_requests_per_day", 1)
    tenant = Tenant(name="Free", api_key_hash=hash_api_key("key"))
    store = TenantUsageStore()

    assert await store.reserve_request(tenant) == 1
    with pytest.raises(TenantUsageLimitExceeded, match="requests_per_day"):
        await store.reserve_request(tenant)

    await store.record_usage(tenant, tokens=125, cost_usd=0.25)
    usage = await store.get_usage(tenant)
    assert usage["requests_today"] == 1
    assert usage["tokens_this_month"] == 125
    assert usage["cost_usd_this_month"] == 0.25
    assert usage["plan"] == "free"


@pytest.mark.asyncio
async def test_monthly_usage_quota_blocks_new_requests(monkeypatch):
    redis = FakeRedis()

    async def get_client():
        return redis

    from app.auth import tenant_resolver

    monkeypatch.setattr(tenant_resolver, "get_redis_client", get_client)
    monkeypatch.setattr(settings, "free_plan_monthly_tokens", 5)
    tenant = Tenant(name="Free", api_key_hash=hash_api_key("key"))
    store = TenantUsageStore()
    await store.record_usage(tenant, tokens=5, cost_usd=0)

    with pytest.raises(TenantUsageLimitExceeded, match="monthly_tokens"):
        await store.reserve_request(tenant)


@pytest.mark.asyncio
async def test_local_llm_concurrency_is_bounded(monkeypatch):
    monkeypatch.setattr(settings, "redis_url", None)
    monkeypatch.setattr(settings, "llm_max_concurrent_requests", 1)
    tenant = Tenant(name="Free", api_key_hash=hash_api_key("key"))
    store = TenantUsageStore()

    async with store.llm_slot(tenant):
        with pytest.raises(TenantConcurrencyLimitExceeded, match="global"):
            async with store.llm_slot(tenant):
                raise AssertionError("slot should have been rejected")


@pytest.mark.asyncio
async def test_shared_llm_concurrency_rejects_full_tenant(monkeypatch):
    class FullTenantRedis:
        async def eval(self, *args):
            return [0, "tenant"]

    async def get_client():
        return FullTenantRedis()

    from app.auth import tenant_resolver

    monkeypatch.setattr(tenant_resolver, "get_redis_client", get_client)
    monkeypatch.setattr(settings, "redis_url", "redis://test")
    tenant = Tenant(name="Free", api_key_hash=hash_api_key("key"))

    with pytest.raises(TenantConcurrencyLimitExceeded, match="tenant"):
        async with TenantUsageStore().llm_slot(tenant):
            raise AssertionError("slot should have been rejected")
