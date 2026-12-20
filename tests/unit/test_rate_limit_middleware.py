from types import SimpleNamespace

import pytest
from starlette.requests import Request
from starlette.responses import Response

from app.middleware.rate_limit import RateLimitMiddleware
from config import settings


def make_request(tenant_id="tenant-a"):
    request = Request(
        {
            "type": "http",
            "method": "GET",
            "path": "/api/v1/sessions",
            "headers": [],
            "client": ("127.0.0.1", 1234),
            "server": ("testserver", 80),
            "scheme": "http",
            "query_string": b"",
            "http_version": "1.1",
        }
    )
    request.state.tenant = SimpleNamespace(tenant_id=tenant_id)
    return request


@pytest.mark.asyncio
async def test_redis_rate_limit_uses_tenant_scoped_hashed_key(monkeypatch):
    observed = {}

    class FakeRedis:
        async def eval(self, script, key_count, key, *args):
            observed.update(key=key, args=args)
            return [1, 1, 0]

    async def get_client():
        return FakeRedis()

    from app.auth import tenant_resolver

    monkeypatch.setattr(tenant_resolver, "get_redis_client", get_client)
    monkeypatch.setattr(settings, "redis_url", "redis://test")
    middleware = RateLimitMiddleware(None)
    response = await middleware.dispatch(make_request(), lambda request: _response())

    assert response.status_code == 200
    assert observed["key"].startswith("support:rate-limit:")
    assert "tenant-a" not in observed["key"]
    assert response.headers["X-RateLimit-Remaining"] == str(
        settings.rate_limit_requests_per_minute - 1
    )


@pytest.mark.asyncio
async def test_redis_rate_limit_fails_closed_when_store_is_unavailable(monkeypatch):
    from redis.exceptions import RedisError
    from app.auth import tenant_resolver

    async def get_client():
        raise RedisError("offline")

    monkeypatch.setattr(tenant_resolver, "get_redis_client", get_client)
    monkeypatch.setattr(settings, "redis_url", "redis://test")
    middleware = RateLimitMiddleware(None)

    response = await middleware.dispatch(make_request(), lambda request: _response())

    assert response.status_code == 503


async def _response():
    return Response(status_code=200)
