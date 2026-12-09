import uuid

import pytest

from rag_lab.cli import build_parser
from rag_lab.provisioning import (
    ProvisioningError,
    validate_email_metadata,
    validate_issuer,
    validate_role,
    validate_subject,
)


def test_validators_require_exact_safe_identity_inputs() -> None:
    issuer = "https://tenant.auth0.com/"
    subject = "auth0|synthetic-user"

    assert validate_issuer(issuer) == issuer
    assert validate_subject(subject) == subject
    assert validate_email_metadata("synthetic@example.invalid") == "synthetic@example.invalid"
    assert validate_role("member") == "member"

    with pytest.raises(ProvisioningError):
        validate_issuer("http://tenant.auth0.com/")
    with pytest.raises(ProvisioningError):
        validate_issuer("https://tenant.auth0.com/?tenant=other")
    with pytest.raises(ProvisioningError):
        validate_subject(" auth0|synthetic-user")
    with pytest.raises(ProvisioningError):
        validate_role("owner")


def test_provision_command_requires_explicit_role_and_tenant() -> None:
    tenant_id = str(uuid.uuid4())
    args = build_parser().parse_args(
        [
            "provision-user",
            "--issuer",
            "https://tenant.auth0.com/",
            "--subject",
            "auth0|synthetic-user",
            "--tenant-id",
            tenant_id,
            "--email",
            "synthetic@example.invalid",
            "--role",
            "member",
        ]
    )

    assert args.tenant_id == uuid.UUID(tenant_id)
    assert args.role == "member"

    with pytest.raises(SystemExit):
        build_parser().parse_args(
            [
                "provision-user",
                "--issuer",
                "https://tenant.auth0.com/",
                "--subject",
                "auth0|synthetic-user",
                "--tenant-id",
                tenant_id,
                "--email",
                "synthetic@example.invalid",
            ]
        )

    reactivation = build_parser().parse_args(
        [
            "reactivate-user",
            "--issuer",
            "https://tenant.auth0.com/",
            "--subject",
            "auth0|synthetic-user",
            "--tenant-id",
            tenant_id,
        ]
    )
    assert reactivation.tenant_id == uuid.UUID(tenant_id)
