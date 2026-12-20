"""Tenant domain models and helpers.

Provides a Pydantic `Tenant` model, a request-scoped `TenantContext` dataclass,
and tenant-related exceptions. Includes secure API key hashing and verification
helpers.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Literal, Optional
import hashlib
import hmac
from uuid import UUID, uuid4

from pydantic import BaseModel, Field


class TenantNotFoundError(Exception):
    """Raised when a tenant cannot be located."""


class TenantUnauthorizedError(Exception):
    """Raised when an operation is not authorized for the tenant (e.g. bad API key)."""


def hash_api_key(api_key: str) -> str:
    """Hash an API key using SHA-256 and return the hex digest.

    Always store and compare the hashed value, never the raw key.
    """
    if not isinstance(api_key, str):
        raise TypeError("api_key must be a string")
    return hashlib.sha256(api_key.encode("utf-8")).hexdigest()


class Tenant(BaseModel):
    """Pydantic model representing a tenant.

    Fields:
      - tenant_id: UUID unique identifier
      - name: human-readable tenant name
      - created_at: UTC creation timestamp
      - is_active: enabled flag
      - api_key_hash: SHA-256 hex digest of tenant API key
      - plan: subscription plan used to select request and usage limits
    """

    tenant_id: UUID = Field(default_factory=uuid4)
    name: str
    created_at: datetime = Field(default_factory=lambda: datetime.now(timezone.utc))
    is_active: bool = True
    api_key_hash: str
    plan: Literal["free", "paid", "enterprise"] = "free"

    model_config = {"extra": "forbid"}

    def verify_api_key(self, api_key: str) -> bool:
        """Verify a raw API key against the stored hash using constant-time compare.

        Returns True when the provided key matches the stored hash.
        """
        hashed = hash_api_key(api_key)
        return hmac.compare_digest(hashed, self.api_key_hash)


@dataclass
class TenantContext:
    """Lightweight request-scoped tenant context stored on request.state.

    Prefer constructing from an authoritative `Tenant` instance via
    `TenantContext.from_tenant`.
    """

    tenant_id: UUID
    name: str
    is_active: bool
    api_key_hash: Optional[str] = None

    @classmethod
    def from_tenant(cls, tenant: Tenant) -> "TenantContext":
        return cls(
            tenant_id=tenant.tenant_id,
            name=tenant.name,
            is_active=tenant.is_active,
            api_key_hash=tenant.api_key_hash,
        )
