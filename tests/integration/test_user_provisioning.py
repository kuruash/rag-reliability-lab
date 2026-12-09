import uuid
from concurrent.futures import ThreadPoolExecutor
from threading import Barrier

import pytest
from fastapi import HTTPException
from fastapi.security import HTTPAuthorizationCredentials
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session, sessionmaker

from rag_lab import auth as auth_module
from rag_lab.auth import AuthorizationFailure, resolve_principal
from rag_lab.config import Settings
from rag_lab.models import ExternalIdentityStatus, Tenant, User
from rag_lab.provisioning import (
    ProvisioningError,
    provision_external_identity,
    reactivate_external_identity,
    revoke_external_identity,
)

pytestmark = pytest.mark.integration


def test_provisioning_is_idempotent_for_exact_identity_and_metadata(session: Session) -> None:
    tenant = Tenant(name=f"provision-tenant-{uuid.uuid4()}")
    subject = f"auth0|synthetic-provisioned-{uuid.uuid4()}"
    session.add(tenant)
    session.commit()

    first = provision_external_identity(
        session,
        issuer="https://tenant.auth0.example/",
        subject=subject,
        tenant_id=tenant.id,
        email="synthetic@example.invalid",
        role="member",
    )
    session.commit()
    second = provision_external_identity(
        session,
        issuer="https://tenant.auth0.example/",
        subject=subject,
        tenant_id=tenant.id,
        email="synthetic@example.invalid",
        role="member",
    )
    session.commit()

    assert first.created is True
    assert second.created is False
    assert first.user_id == second.user_id
    assert session.scalar(select(User.id).where(User.external_subject == subject)) == first.user_id


def test_provisioning_rejects_cross_tenant_reassignment_and_metadata_changes(
    session: Session,
) -> None:
    tenant_a = Tenant(name=f"provision-a-{uuid.uuid4()}")
    tenant_b = Tenant(name=f"provision-b-{uuid.uuid4()}")
    subject = f"auth0|protected-user-{uuid.uuid4()}"
    session.add_all([tenant_a, tenant_b])
    session.commit()
    provision_external_identity(
        session,
        issuer="https://tenant.auth0.example/",
        subject=subject,
        tenant_id=tenant_a.id,
        email="protected@example.invalid",
        role="member",
    )
    session.commit()

    with pytest.raises(ProvisioningError, match="another tenant"):
        provision_external_identity(
            session,
            issuer="https://tenant.auth0.example/",
            subject=subject,
            tenant_id=tenant_b.id,
            email="attacker@example.invalid",
            role="admin",
        )
    session.rollback()
    with pytest.raises(ProvisioningError, match="metadata"):
        provision_external_identity(
            session,
            issuer="https://tenant.auth0.example/",
            subject=subject,
            tenant_id=tenant_a.id,
            email="changed@example.invalid",
            role="member",
        )


def test_revocation_preserves_mapping_and_is_idempotent(session: Session) -> None:
    tenant = Tenant(name=f"revoke-tenant-{uuid.uuid4()}")
    subject = f"auth0|revocable-user-{uuid.uuid4()}"
    session.add(tenant)
    session.commit()
    provisioned = provision_external_identity(
        session,
        issuer="https://tenant.auth0.example/",
        subject=subject,
        tenant_id=tenant.id,
        email="revocable@example.invalid",
        role="admin",
    )
    session.commit()

    revoked = revoke_external_identity(
        session,
        issuer="https://tenant.auth0.example/",
        subject=subject,
    )
    session.commit()
    user = session.get(User, provisioned.user_id)
    repeated = revoke_external_identity(
        session,
        issuer="https://tenant.auth0.example/",
        subject=subject,
    )

    assert revoked.revoked is True
    assert repeated.revoked is False
    assert user is not None
    assert user.tenant_id == tenant.id
    assert user.email == "revocable@example.invalid"
    assert user.role == "admin"
    assert user.external_issuer == "https://tenant.auth0.example/"
    assert user.external_subject == subject
    assert user.external_identity_status == ExternalIdentityStatus.REVOKED
    with pytest.raises(AuthorizationFailure):
        resolve_principal(session, {"iss": user.external_issuer, "sub": subject})

    with pytest.raises(ProvisioningError, match="reactivate-user"):
        provision_external_identity(
            session,
            issuer=user.external_issuer,
            subject=subject,
            tenant_id=tenant.id,
            email=user.email,
            role=user.role,
        )

    reactivated = reactivate_external_identity(
        session,
        issuer=user.external_issuer,
        subject=subject,
        tenant_id=tenant.id,
    )
    session.commit()
    assert reactivated.revoked is True
    assert (
        resolve_principal(session, {"iss": user.external_issuer, "sub": subject}).user_id == user.id
    )


def test_revoked_identity_receives_403_from_request_authentication(
    session: Session, monkeypatch
) -> None:
    tenant = Tenant(name=f"revoked-api-tenant-{uuid.uuid4()}")
    subject = f"auth0|revoked-api-user-{uuid.uuid4()}"
    session.add(tenant)
    session.commit()
    provision_external_identity(
        session,
        issuer="https://tenant.auth0.example/",
        subject=subject,
        tenant_id=tenant.id,
        email="revoked-api@example.invalid",
        role="member",
    )
    session.commit()
    revoke_external_identity(
        session,
        issuer="https://tenant.auth0.example/",
        subject=subject,
    )
    session.commit()

    monkeypatch.setattr(
        auth_module,
        "verify_access_token",
        lambda token, config: {"iss": "https://tenant.auth0.example/", "sub": subject},
    )
    config = Settings(
        _env_file=None,
        environment="test",
        auth_mode="jwt",
        auth_issuer="https://tenant.auth0.example/",
        auth_audience="https://api.example.invalid",
        auth_jwks_url="https://tenant.auth0.example/.well-known/jwks.json",
    )
    with pytest.raises(HTTPException) as error:
        auth_module._resolve_request_principal(
            credentials=HTTPAuthorizationCredentials(
                scheme="Bearer", credentials="synthetic-token"
            ),
            session=session,
            config=config,
        )

    assert error.value.status_code == 403


def test_reactivation_cannot_change_original_tenant(session: Session) -> None:
    tenant_a = Tenant(name=f"reactivate-a-{uuid.uuid4()}")
    tenant_b = Tenant(name=f"reactivate-b-{uuid.uuid4()}")
    session.add_all([tenant_a, tenant_b])
    session.commit()
    subject = f"auth0|reactivate-owner-{uuid.uuid4()}"
    provision_external_identity(
        session,
        issuer="https://tenant.auth0.example/",
        subject=subject,
        tenant_id=tenant_a.id,
        email="owner@example.invalid",
        role="member",
    )
    session.commit()
    revoke_external_identity(
        session,
        issuer="https://tenant.auth0.example/",
        subject=subject,
    )
    session.commit()

    with pytest.raises(ProvisioningError, match="owned by another tenant"):
        reactivate_external_identity(
            session,
            issuer="https://tenant.auth0.example/",
            subject=subject,
            tenant_id=tenant_b.id,
        )


def test_concurrent_provisioning_has_one_durable_owner(database_engine) -> None:
    factory = sessionmaker(bind=database_engine, expire_on_commit=False)
    tenant_id = uuid.uuid4()
    subject = f"auth0|concurrent-{uuid.uuid4()}"
    with Session(database_engine) as session:
        tenant = Tenant(id=tenant_id, name=f"concurrent-{uuid.uuid4()}")
        session.add(tenant)
        session.commit()

    barrier = Barrier(2)

    def provision() -> str:
        with factory() as worker_session:
            barrier.wait()
            try:
                result = provision_external_identity(
                    worker_session,
                    issuer="https://tenant.auth0.example/",
                    subject=subject,
                    tenant_id=tenant_id,
                    email="concurrent@example.invalid",
                    role="member",
                )
                worker_session.commit()
                return str(result.user_id)
            except ProvisioningError:
                worker_session.rollback()
                return "conflict"

    with ThreadPoolExecutor(max_workers=2) as executor:
        results = list(executor.map(lambda _: provision(), range(2)))

    with Session(database_engine) as session:
        owners = session.scalars(
            select(User).where(
                User.external_issuer == "https://tenant.auth0.example/",
                User.external_subject == subject,
            )
        ).all()
    assert len(owners) == 1
    assert results.count("conflict") <= 1


def test_provisioning_requires_an_existing_tenant(session: Session) -> None:
    with pytest.raises(ProvisioningError, match="tenant does not exist"):
        provision_external_identity(
            session,
            issuer="https://tenant.auth0.example/",
            subject="auth0|unknown-tenant",
            tenant_id=uuid.uuid4(),
            email="unknown@example.invalid",
            role="member",
        )


@pytest.mark.parametrize("status", [None, "pending"])
def test_database_rejects_untracked_external_identity_status(
    session: Session, status: str | None
) -> None:
    tenant = Tenant(name=f"status-constraint-{uuid.uuid4()}")
    session.add(tenant)
    session.flush()
    session.add(
        User(
            tenant_id=tenant.id,
            email=f"invalid-status-{uuid.uuid4()}@example.invalid",
            external_issuer="https://tenant.auth0.example/",
            external_subject=f"auth0|invalid-status-{uuid.uuid4()}",
            external_identity_status=status,
        )
    )
    with pytest.raises(IntegrityError):
        session.commit()
    session.rollback()
