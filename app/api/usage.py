"""Tenant usage endpoint."""

from fastapi import APIRouter, Depends, HTTPException, status

from app.dependencies import verify_api_key
from app.tenant_usage import TenantUsageUnavailable, usage_store
from config.settings import settings
from domain.tenants import Tenant

router = APIRouter()


@router.get("/usage", summary="Get tenant usage")
async def get_tenant_usage(
    tenant: Tenant = Depends(verify_api_key),
) -> dict:
    """Return the authenticated tenant's current plan and usage."""
    if not settings.redis_url:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Tenant usage storage is not configured",
        )
    try:
        return await usage_store.get_usage(tenant)
    except TenantUsageUnavailable as exc:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail=str(exc),
        ) from exc
