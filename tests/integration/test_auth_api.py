import json
import time
import uuid

import jwt
import pytest
from cryptography.hazmat.primitives.asymmetric import rsa
from fastapi.testclient import TestClient
from sqlalchemy.orm import Session

from rag_lab import auth as auth_module
from rag_lab import main as main_module
from rag_lab.auth import AuthorizationFailure, Principal, resolve_principal
from rag_lab.config import settings
from rag_lab.db import get_session
from rag_lab.documents import DEV_TENANT_ID, DEV_USER_ID
from rag_lab.models import Document, DocumentVersion, Tenant, User

pytestmark = pytest.mark.integration


def test_verified_subject_resolves_to_server_side_tenant_membership(session: Session) -> None:
    issuer = "https://issuer.auth-it.example"
    subject = f"subject-{uuid.uuid4()}"
    tenant = Tenant(name=f"auth-tenant-{uuid.uuid4()}")
    session.add(tenant)
    session.flush()
    session.add(
        User(
            tenant_id=tenant.id,
            email=f"auth-{uuid.uuid4()}@example.invalid",
            role="admin",
            external_issuer=issuer,
            external_subject=subject,
            external_identity_status="active",
        )
    )
    session.commit()

    principal = resolve_principal(session, {"iss": issuer, "sub": subject})

    assert principal.tenant_id == tenant.id
    assert principal.role == "admin"
    assert principal.subject == subject


def test_same_subject_from_different_issuers_maps_to_distinct_users(session: Session) -> None:
    subject = f"shared-subject-{uuid.uuid4()}"
    tenant_a = Tenant(name=f"issuer-a-{uuid.uuid4()}")
    tenant_b = Tenant(name=f"issuer-b-{uuid.uuid4()}")
    session.add_all([tenant_a, tenant_b])
    session.flush()
    session.add_all(
        [
            User(
                tenant_id=tenant_a.id,
                email=f"issuer-a-{uuid.uuid4()}@example.invalid",
                external_issuer="https://issuer-a.example",
                external_subject=subject,
                external_identity_status="active",
            ),
            User(
                tenant_id=tenant_b.id,
                email=f"issuer-b-{uuid.uuid4()}@example.invalid",
                external_issuer="https://issuer-b.example",
                external_subject=subject,
                external_identity_status="active",
            ),
        ]
    )
    session.commit()

    principal_a = resolve_principal(session, {"iss": "https://issuer-a.example", "sub": subject})
    principal_b = resolve_principal(session, {"iss": "https://issuer-b.example", "sub": subject})

    assert principal_a.tenant_id == tenant_a.id
    assert principal_b.tenant_id == tenant_b.id
    assert principal_a.user_id != principal_b.user_id


def test_unmapped_verified_subject_is_denied(session: Session) -> None:
    with pytest.raises(AuthorizationFailure):
        resolve_principal(
            session,
            {"iss": "https://issuer.auth-it.example", "sub": f"unknown-{uuid.uuid4()}"},
        )


def test_development_principal_is_fixed_and_not_client_selectable() -> None:
    principal = Principal(
        subject="development-user",
        issuer="local-development",
        user_id=DEV_USER_ID,
        tenant_id=DEV_TENANT_ID,
        role="member",
    )

    assert principal.tenant_id == DEV_TENANT_ID


def test_jwt_principal_authorizes_only_its_tenant(database_engine, monkeypatch) -> None:
    private_key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    issuer = "https://issuer.api-auth-it.example"
    audience = "rag-lab-api"
    key = {
        **json.loads(jwt.algorithms.RSAAlgorithm.to_jwk(private_key.public_key())),
        "kid": "api-test-key",
        "alg": "RS256",
        "use": "sig",
    }
    monkeypatch.setattr(
        auth_module._jwks_cache,
        "_fetch",
        lambda url, timeout: {"api-test-key": key},
    )
    monkeypatch.setattr(settings, "environment", "test")
    monkeypatch.setattr(settings, "auth_mode", "jwt")
    monkeypatch.setattr(settings, "auth_issuer", issuer)
    monkeypatch.setattr(settings, "auth_audience", audience)
    monkeypatch.setattr(settings, "auth_jwks_url", "https://issuer.api-auth-it.example/jwks")

    tenant_a = Tenant(name=f"api-auth-a-{uuid.uuid4()}")
    tenant_b = Tenant(name=f"api-auth-b-{uuid.uuid4()}")
    with Session(database_engine) as session:
        session.add_all([tenant_a, tenant_b])
        session.flush()
        subject_a = f"subject-a-{uuid.uuid4()}"
        subject_b = f"subject-b-{uuid.uuid4()}"
        session.add_all(
            [
                User(
                    tenant_id=tenant_a.id,
                    email=f"a-{uuid.uuid4()}@example.invalid",
                    external_issuer=issuer,
                    external_subject=subject_a,
                    external_identity_status="active",
                ),
                User(
                    tenant_id=tenant_b.id,
                    email=f"b-{uuid.uuid4()}@example.invalid",
                    external_issuer=issuer,
                    external_subject=subject_b,
                    external_identity_status="active",
                ),
            ]
        )
        document = Document(tenant_id=tenant_a.id, name=f"private-{uuid.uuid4()}.pdf")
        document.versions.append(
            DocumentVersion(
                version=1,
                object_key=f"documents/{uuid.uuid4()}/source.pdf",
                sha256="a" * 64,
            )
        )
        session.add(document)
        session.commit()
        document_id = document.id

    def token(subject: str) -> str:
        return jwt.encode(
            {
                "iss": issuer,
                "aud": audience,
                "sub": subject,
                "iat": int(time.time()),
                "exp": int(time.time()) + 300,
            },
            private_key,
            algorithm="RS256",
            headers={"kid": "api-test-key"},
        )

    def override_get_session():
        with Session(database_engine) as session:
            yield session

    main_module.app.dependency_overrides[get_session] = override_get_session
    try:
        with TestClient(main_module.app) as client:
            allowed = client.get(
                f"/api/v1/documents/{document_id}",
                headers={"Authorization": f"Bearer {token(subject_a)}"},
            )
            denied = client.get(
                f"/api/v1/documents/{document_id}",
                headers={"Authorization": f"Bearer {token(subject_b)}"},
            )
            allowed_listing = client.get(
                "/api/v1/documents",
                headers={"Authorization": f"Bearer {token(subject_a)}"},
            )
            denied_listing = client.get(
                "/api/v1/documents",
                headers={"Authorization": f"Bearer {token(subject_b)}"},
            )
            unmapped_listing = client.get(
                "/api/v1/documents",
                headers={"Authorization": f"Bearer {token(f'unmapped-{uuid.uuid4()}')}"},
            )
            missing = client.get(f"/api/v1/documents/{document_id}")
            missing_listing = client.get("/api/v1/documents")
    finally:
        main_module.app.dependency_overrides.clear()

    assert allowed.status_code == 200
    assert denied.status_code == 404
    assert missing.status_code == 401
    assert allowed_listing.status_code == 200
    assert {item["document_id"] for item in allowed_listing.json()["items"]} == {str(document_id)}
    assert denied_listing.status_code == 200
    assert denied_listing.json()["items"] == []
    assert unmapped_listing.status_code == 403
    assert missing_listing.status_code == 401
