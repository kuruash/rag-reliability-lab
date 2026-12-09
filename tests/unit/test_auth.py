import json
import time

import jwt
import pytest
from cryptography.hazmat.primitives.asymmetric import rsa

import rag_lab.auth as auth_module
from rag_lab.auth import (
    AuthenticationFailure,
    _resolve_request_principal,
    verify_access_token,
)
from rag_lab.config import Settings


@pytest.fixture()
def jwt_material(monkeypatch):
    private_key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    public_jwk = jwt.algorithms.RSAAlgorithm.to_jwk(private_key.public_key())
    key = {
        **json.loads(public_jwk),
        "kid": "test-key-1",
        "alg": "RS256",
        "use": "sig",
    }
    monkeypatch.setattr(auth_module._jwks_cache, "_fetch", lambda url, timeout: {"test-key-1": key})
    config = Settings(
        environment="test",
        auth_mode="jwt",
        auth_issuer="https://issuer.example.test",
        auth_audience="rag-lab-api",
        auth_jwks_url="https://issuer.example.test/.well-known/jwks.json",
    )

    def token(**overrides):
        claims = {
            "iss": config.auth_issuer,
            "aud": config.auth_audience,
            "sub": "subject-123",
            "iat": int(time.time()),
            "exp": int(time.time()) + 300,
            **overrides,
        }
        return jwt.encode(claims, private_key, algorithm="RS256", headers={"kid": "test-key-1"})

    return config, token, private_key


def test_valid_token_is_verified(jwt_material):
    config, token, _ = jwt_material

    claims = verify_access_token(token(), config)

    assert claims["sub"] == "subject-123"


@pytest.mark.parametrize(
    "overrides",
    [
        {"exp": int(time.time()) - 1},
        {"iss": "https://wrong.example.test"},
        {"aud": "wrong-audience"},
        {"iat": int(time.time()) + 120},
    ],
)
def test_invalid_claims_are_rejected(jwt_material, overrides):
    config, token, _ = jwt_material

    with pytest.raises(AuthenticationFailure):
        verify_access_token(token(**overrides), config)


def test_invalid_signature_is_rejected(jwt_material):
    config, token, other_private_key = jwt_material
    claims_token = jwt.encode(
        {
            "iss": config.auth_issuer,
            "aud": config.auth_audience,
            "sub": "x",
            "exp": int(time.time()) + 300,
        },
        other_private_key,
        algorithm="RS256",
        headers={"kid": "test-key-1"},
    )

    with pytest.raises(AuthenticationFailure):
        verify_access_token(claims_token, config)


def test_unsupported_algorithm_and_malformed_token_are_rejected(jwt_material):
    config, token, _ = jwt_material
    unsupported = jwt.encode(
        {
            "iss": config.auth_issuer,
            "aud": config.auth_audience,
            "sub": "x",
            "exp": int(time.time()) + 300,
        },
        "not-a-trusted-key-that-is-at-least-32-bytes-long",
        algorithm="HS256",
    )

    with pytest.raises(AuthenticationFailure):
        verify_access_token(unsupported, config)
    with pytest.raises(AuthenticationFailure):
        verify_access_token("not.a.jwt", config)


def test_unknown_signing_key_id_is_rejected(jwt_material):
    config, token, private_key = jwt_material
    unknown_key_token = jwt.encode(
        {
            "iss": config.auth_issuer,
            "aud": config.auth_audience,
            "sub": "x",
            "exp": int(time.time()) + 300,
        },
        private_key,
        algorithm="RS256",
        headers={"kid": "unknown-key"},
    )

    with pytest.raises(AuthenticationFailure, match="unknown"):
        verify_access_token(unknown_key_token, config)


def test_production_rejects_development_identity_mode():
    with pytest.raises(ValueError, match="production requires auth_mode=jwt"):
        Settings(environment="production", auth_mode="development")


def test_default_settings_fail_closed_without_environment_configuration():
    config = Settings(_env_file=None)

    assert config.environment == "production"
    assert config.auth_mode == "jwt"


def test_production_rejects_non_https_jwks_configuration():
    with pytest.raises(ValueError, match="JWKS URL must use HTTPS"):
        Settings(
            environment="production",
            auth_mode="jwt",
            auth_issuer="https://issuer.example.test",
            auth_audience="rag-lab-api",
            auth_jwks_url="http://issuer.example.test/.well-known/jwks.json",
        )


def test_cors_configuration_rejects_wildcards_and_http_production_origins():
    with pytest.raises(ValueError, match="non-wildcard"):
        Settings(cors_allowed_origins="*")
    with pytest.raises(ValueError, match="HTTPS"):
        Settings(
            _env_file=None,
            environment="production",
            auth_mode="jwt",
            cors_allowed_origins="http://localhost:5173",
        )


def test_cors_configuration_requires_the_bearer_request_contract():
    with pytest.raises(ValueError, match="cors_allowed_methods"):
        Settings(cors_allowed_methods="GET,POST")
    with pytest.raises(ValueError, match="cors_allowed_headers"):
        Settings(cors_allowed_headers="Content-Type")


def test_missing_bearer_token_returns_401():
    config = Settings(
        environment="test",
        auth_mode="jwt",
        auth_issuer="https://issuer.example.test",
        auth_audience="rag-lab-api",
        auth_jwks_url="https://issuer.example.test/.well-known/jwks.json",
    )

    with pytest.raises(Exception) as error:
        _resolve_request_principal(credentials=None, session=None, config=config)

    assert getattr(error.value, "status_code", None) == 401
