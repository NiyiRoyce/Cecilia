"""Redis-backed tenant request quotas and usage accounting."""

import asyncio
from contextlib import asynccontextmanager
from datetime import datetime, timezone
import hashlib
from typing import Any
from uuid import uuid4

from redis.exceptions import RedisError

from config.settings import settings
from domain.tenants import Tenant


class TenantUsageLimitExceeded(Exception):
    """Raised when a tenant exceeds a configured usage limit."""

    def __init__(self, limit_name: str):
        self.limit_name = limit_name
        super().__init__(f"Tenant has exceeded the {limit_name} usage limit")


class TenantUsageUnavailable(Exception):
    """Raised when quota state cannot be safely read or updated."""


class TenantConcurrencyLimitExceeded(Exception):
    """Raised when global or tenant-level active request capacity is full."""

    def __init__(self, scope: str):
        self.scope = scope
        super().__init__(f"{scope} LLM request capacity is full")


_ACQUIRE_CONCURRENCY_SCRIPT = """
local now = tonumber(ARGV[1])
local expiry = tonumber(ARGV[2])
local global_limit = tonumber(ARGV[3])
local tenant_limit = tonumber(ARGV[4])
redis.call("ZREMRANGEBYSCORE", KEYS[1], "-inf", now)
redis.call("ZREMRANGEBYSCORE", KEYS[2], "-inf", now)
if redis.call("ZCARD", KEYS[1]) >= global_limit then
    return {0, "global"}
end
if tenant_limit > 0 and redis.call("ZCARD", KEYS[2]) >= tenant_limit then
    return {0, "tenant"}
end
redis.call("ZADD", KEYS[1], expiry, ARGV[5])
redis.call("PEXPIRE", KEYS[1], ARGV[6])
if tenant_limit > 0 then
    redis.call("ZADD", KEYS[2], expiry, ARGV[5])
    redis.call("PEXPIRE", KEYS[2], ARGV[6])
end
return {1, "ok"}
"""

_RELEASE_CONCURRENCY_SCRIPT = """
redis.call("ZREM", KEYS[1], ARGV[1])
redis.call("ZREM", KEYS[2], ARGV[1])
return 1
"""

_RESERVE_SCRIPT = """
local requests = tonumber(redis.call("GET", KEYS[1]) or "0")
local tokens = tonumber(redis.call("GET", KEYS[2]) or "0")
local cost_micros = tonumber(redis.call("GET", KEYS[3]) or "0")
local request_limit = tonumber(ARGV[1])
local token_limit = tonumber(ARGV[2])
local cost_limit_micros = tonumber(ARGV[3])
if request_limit > 0 and requests >= request_limit then
    return {0, "requests_per_day"}
end
if token_limit > 0 and tokens >= token_limit then
    return {0, "monthly_tokens"}
end
if cost_limit_micros > 0 and cost_micros >= cost_limit_micros then
    return {0, "monthly_cost_usd"}
end
requests = redis.call("INCR", KEYS[1])
redis.call("EXPIRE", KEYS[1], ARGV[4])
return {1, requests}
"""

_RECORD_USAGE_SCRIPT = """
local tokens = redis.call("INCRBY", KEYS[1], ARGV[1])
local cost = redis.call("INCRBY", KEYS[2], ARGV[2])
redis.call("EXPIRE", KEYS[1], ARGV[3])
redis.call("EXPIRE", KEYS[2], ARGV[3])
return {tokens, cost}
"""


def _tenant_digest(tenant_id: str) -> str:
    return hashlib.sha256(tenant_id.encode("utf-8")).hexdigest()


def _periods() -> tuple[str, str]:
    now = datetime.now(timezone.utc)
    return now.strftime("%Y-%m-%d"), now.strftime("%Y-%m")


class TenantUsageStore:
    """Store tenant-scoped usage outside high-cardinality Prometheus labels."""

    def __init__(self, ttl_days: int = 45):
        self.ttl_seconds = ttl_days * 86400
        self._local_global_semaphore = asyncio.Semaphore(
            settings.llm_max_concurrent_requests
        )
        self._local_tenant_semaphores: dict[str, asyncio.Semaphore] = {}

    @asynccontextmanager
    async def llm_slot(self, tenant: Tenant):
        """Bound active chat orchestration globally and per tenant."""
        limits = settings.tenant_plan_limits(tenant.plan)
        tenant_limit = int(limits["concurrent_requests"])
        if not settings.redis_url:
            await self._acquire_local(self._local_global_semaphore, "global")
            tenant_semaphore = None
            try:
                if tenant_limit:
                    tenant_semaphore = self._local_tenant_semaphores.setdefault(
                        str(tenant.tenant_id), asyncio.Semaphore(tenant_limit)
                    )
                    await self._acquire_local(tenant_semaphore, "tenant")
                yield
            finally:
                if tenant_semaphore is not None:
                    tenant_semaphore.release()
                self._local_global_semaphore.release()
            return

        token = uuid4().hex
        digest = _tenant_digest(str(tenant.tenant_id))
        global_key = "support:llm:concurrency:global"
        tenant_key = f"support:llm:concurrency:tenant:{digest}"
        now_ms = int(datetime.now(timezone.utc).timestamp() * 1000)
        lease_ms = settings.llm_concurrency_lease_seconds * 1000
        try:
            from app.auth.tenant_resolver import get_redis_client

            client = await get_redis_client()
            acquired, scope = await client.eval(
                _ACQUIRE_CONCURRENCY_SCRIPT,
                2,
                global_key,
                tenant_key,
                now_ms,
                now_ms + lease_ms,
                settings.llm_max_concurrent_requests,
                tenant_limit,
                token,
                lease_ms * 2,
            )
        except (RedisError, RuntimeError) as exc:
            raise TenantUsageUnavailable(
                "LLM concurrency store is unavailable"
            ) from exc
        if not acquired:
            raise TenantConcurrencyLimitExceeded(str(scope))
        try:
            yield
        finally:
            try:
                await client.eval(
                    _RELEASE_CONCURRENCY_SCRIPT,
                    2,
                    global_key,
                    tenant_key,
                    token,
                )
            except RedisError as exc:
                raise TenantUsageUnavailable(
                    "LLM concurrency reservation could not be released"
                ) from exc

    @staticmethod
    async def _acquire_local(semaphore: asyncio.Semaphore, scope: str) -> None:
        try:
            await asyncio.wait_for(semaphore.acquire(), timeout=0.1)
        except asyncio.TimeoutError as exc:
            raise TenantConcurrencyLimitExceeded(scope) from exc

    async def reserve_request(self, tenant: Tenant) -> int:
        day, month = _periods()
        digest = _tenant_digest(str(tenant.tenant_id))
        limits = settings.tenant_plan_limits(tenant.plan)
        cost_limit_micros = round(float(limits["monthly_cost_usd"]) * 1_000_000)
        try:
            from app.auth.tenant_resolver import get_redis_client

            client = await get_redis_client()
            allowed, result = await client.eval(
                _RESERVE_SCRIPT,
                3,
                f"support:usage:{digest}:requests:{day}",
                f"support:usage:{digest}:tokens:{month}",
                f"support:usage:{digest}:cost-micros:{month}",
                int(limits["requests_per_day"]),
                int(limits["monthly_tokens"]),
                cost_limit_micros,
                self.ttl_seconds,
            )
        except (RedisError, RuntimeError) as exc:
            raise TenantUsageUnavailable("Tenant usage store is unavailable") from exc
        if not allowed:
            raise TenantUsageLimitExceeded(str(result))
        return int(result)

    async def record_usage(
        self, tenant: Tenant, *, tokens: int, cost_usd: float
    ) -> dict[str, int | float]:
        day, month = _periods()
        digest = _tenant_digest(str(tenant.tenant_id))
        cost_micros = max(0, round(cost_usd * 1_000_000))
        try:
            from app.auth.tenant_resolver import get_redis_client

            client = await get_redis_client()
            monthly_tokens, monthly_cost_micros = await client.eval(
                _RECORD_USAGE_SCRIPT,
                2,
                f"support:usage:{digest}:tokens:{month}",
                f"support:usage:{digest}:cost-micros:{month}",
                max(0, tokens),
                cost_micros,
                self.ttl_seconds,
            )
            daily_requests = await client.get(f"support:usage:{digest}:requests:{day}")
        except (RedisError, RuntimeError) as exc:
            raise TenantUsageUnavailable("Tenant usage store is unavailable") from exc
        return {
            "requests_today": int(daily_requests or 0),
            "tokens_this_month": int(monthly_tokens),
            "cost_usd_this_month": int(monthly_cost_micros) / 1_000_000,
        }

    async def get_usage(self, tenant: Tenant) -> dict[str, Any]:
        day, month = _periods()
        digest = _tenant_digest(str(tenant.tenant_id))
        try:
            from app.auth.tenant_resolver import get_redis_client

            client = await get_redis_client()
            requests, tokens, cost_micros = await client.mget(
                f"support:usage:{digest}:requests:{day}",
                f"support:usage:{digest}:tokens:{month}",
                f"support:usage:{digest}:cost-micros:{month}",
            )
        except (RedisError, RuntimeError) as exc:
            raise TenantUsageUnavailable("Tenant usage store is unavailable") from exc
        return {
            "plan": tenant.plan,
            "limits": settings.tenant_plan_limits(tenant.plan),
            "requests_today": int(requests or 0),
            "tokens_this_month": int(tokens or 0),
            "cost_usd_this_month": int(cost_micros or 0) / 1_000_000,
        }


usage_store = TenantUsageStore()
