"""Operator-only management of verified external identity mappings."""

from dataclasses import dataclass
from urllib.parse import urlsplit
from uuid import UUID

from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from rag_lab.models import Tenant, User

VALID_ROLES = frozenset({"member", "admin"})
ACTIVE = "active"
REVOKED = "revoked"


class ProvisioningError(ValueError):
    """Raised when an operator request cannot be applied safely."""


@dataclass(frozen=True, slots=True)
class ProvisioningResult:
    user_id: UUID
    tenant_id: UUID
    created: bool


@dataclass(frozen=True, slots=True)
class RevocationResult:
    user_id: UUID | None
    revoked: bool


def validate_issuer(value: str) -> str:
    if not value or value != value.strip() or len(value) > 1024:
        raise ProvisioningError("issuer must be a non-empty exact URL")
    parsed = urlsplit(value)
    if (
        parsed.scheme != "https"
        or not parsed.netloc
        or parsed.username is not None
        or parsed.password is not None
        or parsed.query
        or parsed.fragment
        or parsed.path not in {"", "/"}
    ):
        raise ProvisioningError(
            "issuer must be an HTTPS issuer URL without credentials or query data"
        )
    return value


def validate_subject(value: str) -> str:
    if (
        not value
        or value != value.strip()
        or len(value) > 512
        or any(ord(character) < 32 for character in value)
    ):
        raise ProvisioningError("subject must be a non-empty external identity value")
    return value


def validate_email_metadata(value: str) -> str:
    if (
        not value
        or value != value.strip()
        or len(value) > 320
        or any(ord(character) < 32 for character in value)
    ):
        raise ProvisioningError("email must be valid local metadata")
    return value


def validate_role(value: str) -> str:
    if value not in VALID_ROLES:
        raise ProvisioningError("role must be member or admin")
    return value


def provision_external_identity(
    session: Session,
    *,
    issuer: str,
    subject: str,
    tenant_id: UUID,
    email: str,
    role: str,
) -> ProvisioningResult:
    """Create one external mapping, or safely return the existing identical mapping."""

    issuer = validate_issuer(issuer)
    subject = validate_subject(subject)
    email = validate_email_metadata(email)
    role = validate_role(role)

    if session.get(Tenant, tenant_id) is None:
        raise ProvisioningError("target tenant does not exist")

    existing = session.scalar(
        select(User)
        .where(User.external_issuer == issuer, User.external_subject == subject)
        .with_for_update()
    )
    if existing is not None:
        if existing.tenant_id != tenant_id:
            raise ProvisioningError("external identity is already assigned to another tenant")
        if existing.external_identity_status == REVOKED:
            raise ProvisioningError("external identity is revoked; use reactivate-user explicitly")
        if existing.external_identity_status != ACTIVE:
            raise ProvisioningError("external identity has an invalid status")
        if existing.email != email or existing.role != role:
            raise ProvisioningError("existing identity mapping metadata does not match")
        return ProvisioningResult(user_id=existing.id, tenant_id=existing.tenant_id, created=False)

    user = User(
        tenant_id=tenant_id,
        email=email,
        role=role,
        external_issuer=issuer,
        external_subject=subject,
        external_identity_status=ACTIVE,
    )
    session.add(user)
    try:
        session.flush()
    except IntegrityError as exc:
        session.rollback()
        raise ProvisioningError("external identity could not be assigned safely") from exc
    return ProvisioningResult(user_id=user.id, tenant_id=tenant_id, created=True)


def revoke_external_identity(
    session: Session,
    *,
    issuer: str,
    subject: str,
) -> RevocationResult:
    """Disable an external mapping while retaining the local user and tenant record."""

    issuer = validate_issuer(issuer)
    subject = validate_subject(subject)
    user = session.scalar(
        select(User)
        .where(User.external_issuer == issuer, User.external_subject == subject)
        .with_for_update()
    )
    if user is None:
        return RevocationResult(user_id=None, revoked=False)
    if user.external_identity_status == REVOKED:
        return RevocationResult(user_id=user.id, revoked=False)
    user.external_identity_status = REVOKED
    session.flush()
    return RevocationResult(user_id=user.id, revoked=True)


def reactivate_external_identity(
    session: Session,
    *,
    issuer: str,
    subject: str,
    tenant_id: UUID,
) -> RevocationResult:
    """Reactivate only the original revoked mapping and tenant ownership."""

    issuer = validate_issuer(issuer)
    subject = validate_subject(subject)
    if session.get(Tenant, tenant_id) is None:
        raise ProvisioningError("target tenant does not exist")
    user = session.scalar(
        select(User)
        .where(User.external_issuer == issuer, User.external_subject == subject)
        .with_for_update()
    )
    if user is None:
        raise ProvisioningError("no durable external identity mapping exists")
    if user.tenant_id != tenant_id:
        raise ProvisioningError("external identity is owned by another tenant")
    if user.external_identity_status == ACTIVE:
        return RevocationResult(user_id=user.id, revoked=False)
    if user.external_identity_status != REVOKED:
        raise ProvisioningError("external identity has an invalid status")
    user.external_identity_status = ACTIVE
    session.flush()
    return RevocationResult(user_id=user.id, revoked=True)
