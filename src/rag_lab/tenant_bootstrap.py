"""Operator-only tenant bootstrap helpers."""

from dataclasses import dataclass
from uuid import UUID

from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from rag_lab.models import Tenant


class TenantBootstrapError(ValueError):
    """Raised when a tenant cannot be created safely."""


@dataclass(frozen=True, slots=True)
class TenantBootstrapResult:
    tenant_id: UUID
    name: str


def validate_tenant_name(value: str) -> str:
    if (
        not value
        or value != value.strip()
        or len(value) > 255
        or any(ord(character) < 32 for character in value)
    ):
        raise TenantBootstrapError(
            "tenant name must be non-blank, trimmed, and at most 255 characters"
        )
    return value


def create_tenant(session: Session, *, tenant_id: UUID, name: str) -> TenantBootstrapResult:
    """Create one tenant inside the caller's transaction.

    The caller owns commit and rollback. Database uniqueness constraints remain
    the final protection against concurrent duplicate requests.
    """

    name = validate_tenant_name(name)
    if session.get(Tenant, tenant_id) is not None:
        raise TenantBootstrapError("tenant ID already exists")
    if session.scalar(select(Tenant.id).where(Tenant.name == name)) is not None:
        raise TenantBootstrapError("tenant name already exists")

    tenant = Tenant(id=tenant_id, name=name)
    session.add(tenant)
    try:
        session.flush()
    except IntegrityError as exc:
        raise TenantBootstrapError("tenant ID or name already exists") from exc
    return TenantBootstrapResult(tenant_id=tenant.id, name=tenant.name)
