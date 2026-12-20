from __future__ import annotations

from uuid import UUID

import structlog
from redis.exceptions import RedisError
from starlette.middleware.base import BaseHTTPMiddleware
from starlette.requests import Request
from starlette.responses import JSONResponse

from app.auth.tenant_resolver import (
    resolve_tenant_from_api_key,
    TenantNotFoundError,
    TenantUnauthorizedError,
)
from domain.tenants import TenantContext


class TenantContextMiddleware(BaseHTTPMiddleware):
    """Attach tenant state to each authenticated request."""

    async def dispatch(self, request: Request, call_next):
        # Skip tenant resolution for health checks and inbound webhooks
        if request.url.path.startswith("/health") or request.url.path.startswith(
            "/api/v1/webhooks"
        ):
            return await call_next(request)

        api_key = request.headers.get("x-api-key")
        if not api_key:
            return JSONResponse(
                status_code=401,
                content={"detail": "API key is missing"},
            )

        try:
            tenant = await resolve_tenant_from_api_key(api_key)
        except TenantUnauthorizedError:
            return JSONResponse(
                status_code=401,
                content={"detail": "Invalid API key"},
            )
        except TenantNotFoundError:
            return JSONResponse(
                status_code=401,
                content={"detail": "Tenant not found"},
            )
        except (RedisError, RuntimeError):
            return JSONResponse(
                status_code=503,
                content={"detail": "Tenant authentication is temporarily unavailable"},
                headers={"Retry-After": "1"},
            )

        if not tenant.is_active:
            return JSONResponse(
                status_code=401,
                content={"detail": "Tenant is not active"},
            )

        request.state.tenant = TenantContext(
            tenant_id=UUID(str(tenant.tenant_id)),
            name=tenant.name,
            is_active=tenant.is_active,
            api_key_hash=tenant.api_key_hash,
        )
        structlog.contextvars.bind_contextvars(tenant_id=str(tenant.tenant_id))

        return await call_next(request)
