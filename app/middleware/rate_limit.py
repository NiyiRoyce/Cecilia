"""Shared request rate limiting."""

import hashlib
import math
import time
import uuid
from collections import defaultdict, deque
from typing import Deque, Dict

from redis.exceptions import RedisError
from starlette.middleware.base import BaseHTTPMiddleware
from starlette.requests import Request
from starlette.responses import JSONResponse, Response

from config import settings


_SLIDING_WINDOW_SCRIPT = """
local now = tonumber(ARGV[1])
local window = tonumber(ARGV[2])
local limit = tonumber(ARGV[3])
redis.call("ZREMRANGEBYSCORE", KEYS[1], 0, now - window)
local count = redis.call("ZCARD", KEYS[1])
if count >= limit then
    local oldest = redis.call("ZRANGE", KEYS[1], 0, 0, "WITHSCORES")
    local retry_after = math.max(1, math.ceil((tonumber(oldest[2]) + window - now) / 1000))
    redis.call("PEXPIRE", KEYS[1], window)
    return {0, count, retry_after}
end
redis.call("ZADD", KEYS[1], now, ARGV[4])
redis.call("PEXPIRE", KEYS[1], window)
return {1, count + 1, 0}
"""


class RateLimitMiddleware(BaseHTTPMiddleware):
    """Apply a shared sliding-window limit when Redis is configured."""

    def __init__(self, app, requests_per_minute: int | None = None):
        super().__init__(app)
        self.requests_per_minute = (
            settings.rate_limit_requests_per_minute
            if requests_per_minute is None
            else requests_per_minute
        )
        self._local_requests: Dict[str, Deque[float]] = defaultdict(deque)

    async def dispatch(self, request: Request, call_next) -> Response:
        identity = self._identity(request)

        if settings.redis_url:
            try:
                from app.auth.tenant_resolver import get_redis_client

                client = await get_redis_client()
                now_ms = int(time.time() * 1000)
                digest = hashlib.sha256(identity.encode("utf-8")).hexdigest()
                allowed, count, retry_after = await client.eval(
                    _SLIDING_WINDOW_SCRIPT,
                    1,
                    f"support:rate-limit:{digest}",
                    now_ms,
                    60_000,
                    self.requests_per_minute,
                    f"{now_ms}:{uuid.uuid4().hex}",
                )
            except (RedisError, RuntimeError):
                return JSONResponse(
                    status_code=503,
                    content={"error": "RateLimitStoreUnavailable"},
                    headers={"Retry-After": "1"},
                )
            remaining = max(0, self.requests_per_minute - int(count))
            retry_after = int(retry_after)
        else:
            allowed, remaining, retry_after = self._check_local(identity)

        if not allowed:
            return JSONResponse(
                status_code=429,
                content={
                    "error": "RateLimitError",
                    "message": "Too many requests",
                    "retry_after": retry_after,
                },
                headers={"Retry-After": str(retry_after)},
            )

        response = await call_next(request)
        response.headers["X-RateLimit-Limit"] = str(self.requests_per_minute)
        response.headers["X-RateLimit-Remaining"] = str(remaining)
        return response

    def _identity(self, request: Request) -> str:
        tenant = getattr(request.state, "tenant", None)
        if tenant is not None:
            return f"tenant:{tenant.tenant_id}"

        # Health and webhook routes run without tenant resolution.
        client = request.client.host if request.client else "unknown"
        return f"ip:{client}"

    def _check_local(self, identity: str) -> tuple[bool, int, int]:
        now = time.monotonic()
        requests = self._local_requests[identity]
        while requests and requests[0] <= now - 60:
            requests.popleft()

        if len(requests) >= self.requests_per_minute:
            return False, 0, max(1, math.ceil(60 - (now - requests[0])))

        requests.append(now)
        return True, self.requests_per_minute - len(requests), 0
