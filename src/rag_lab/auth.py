"""Verified HTTP principals and tenant authorization."""

import json
import threading
import time
from dataclasses import dataclass
from typing import Any
from uuid import UUID

import httpx
import jwt
from fastapi import Depends, HTTPException, status
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from sqlalchemy import select
from sqlalchemy.orm import Session

from rag_lab.config import Settings, settings
from rag_lab.db import get_session
from rag_lab.documents import DEV_TENANT_ID, DEV_USER_ID
from rag_lab.models import User


@dataclass(frozen=True, slots=True)
class Principal:
    subject: str
    issuer: str
    user_id: UUID
    tenant_id: UUID
    role: str


class AuthenticationFailure(ValueError):
    """Raised when a bearer token cannot be verified."""


class AuthorizationFailure(PermissionError):
    """Raised when a verified subject has no authorized local membership."""


class _JwksCache:
    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._entries: dict[str, tuple[float, dict[str, dict[str, Any]]]] = {}

    def _fetch(self, url: str, timeout: float) -> dict[str, dict[str, Any]]:
        try:
            with httpx.Client(timeout=timeout, follow_redirects=False) as client:
                response = client.get(url)
                response.raise_for_status()
                if len(response.content) > 1_000_000:
                    raise AuthenticationFailure("trusted signing keys response is too large")
                payload = response.json()
        except (httpx.HTTPError, ValueError) as exc:
            raise AuthenticationFailure("trusted signing keys are unavailable") from exc
        keys = payload.get("keys") if isinstance(payload, dict) else None
        if not isinstance(keys, list):
            raise AuthenticationFailure("trusted signing keys are invalid")
        result: dict[str, dict[str, Any]] = {}
        for key in keys:
            if isinstance(key, dict) and isinstance(key.get("kid"), str):
                result[key["kid"]] = key
        if not result or len(result) > 100:
            raise AuthenticationFailure("trusted signing keys are empty")
        return result

    def get(self, config: Settings, *, force_refresh: bool = False) -> dict[str, dict[str, Any]]:
        assert config.auth_jwks_url is not None
        now = time.monotonic()
        with self._lock:
            cached = self._entries.get(config.auth_jwks_url)
            if not force_refresh and cached is not None and cached[0] > now:
                return cached[1]
            keys = self._fetch(config.auth_jwks_url, config.auth_timeout_seconds)
            self._entries[config.auth_jwks_url] = (
                now + config.auth_jwks_cache_seconds,
                keys,
            )
            return keys


_jwks_cache = _JwksCache()


def _allowed_algorithms(config: Settings) -> list[str]:
    return [value.strip() for value in config.auth_allowed_algorithms.split(",")]


def _jwk_key(jwk: dict[str, Any], algorithm: str) -> Any:
    try:
        if algorithm.startswith("RS"):
            return jwt.algorithms.RSAAlgorithm.from_jwk(json.dumps(jwk))
        if algorithm.startswith("ES"):
            return jwt.algorithms.ECAlgorithm.from_jwk(json.dumps(jwk))
    except (KeyError, TypeError, ValueError) as exc:
        raise AuthenticationFailure("trusted signing key is invalid") from exc
    raise AuthenticationFailure("unsupported signing algorithm")


def verify_access_token(token: str, config: Settings = settings) -> dict[str, Any]:
    """Verify a JWT against configured issuer, audience, and cached JWKS keys."""
    if config.auth_mode != "jwt":
        raise AuthenticationFailure("JWT authentication is not enabled")
    try:
        header = jwt.get_unverified_header(token)
    except jwt.InvalidTokenError as exc:
        raise AuthenticationFailure("bearer token is malformed") from exc
    algorithm = header.get("alg")
    key_id = header.get("kid")
    allowed = _allowed_algorithms(config)
    if not isinstance(algorithm, str) or algorithm not in allowed:
        raise AuthenticationFailure("bearer token uses an unsupported algorithm")
    if not isinstance(key_id, str) or not key_id:
        raise AuthenticationFailure("bearer token has no signing key identifier")

    keys = _jwks_cache.get(config)
    jwk = keys.get(key_id)
    if jwk is None:
        keys = _jwks_cache.get(config, force_refresh=True)
        jwk = keys.get(key_id)
    if jwk is None:
        raise AuthenticationFailure("bearer token signing key is unknown")
    if jwk.get("alg") not in {None, algorithm}:
        raise AuthenticationFailure("bearer token signing key algorithm is invalid")

    try:
        claims = jwt.decode(
            token,
            _jwk_key(jwk, algorithm),
            algorithms=allowed,
            issuer=config.auth_issuer,
            audience=config.auth_audience,
            options={"require": ["exp", "iss", "aud", "sub"]},
            leeway=config.auth_clock_skew_seconds,
        )
    except jwt.InvalidTokenError as exc:
        raise AuthenticationFailure("bearer token validation failed") from exc
    issued_at = claims.get("iat")
    if isinstance(issued_at, (int, float)) and issued_at > (
        time.time() + config.auth_clock_skew_seconds
    ):
        raise AuthenticationFailure("bearer token was issued in the future")
    if not isinstance(claims.get("sub"), str) or not claims["sub"].strip():
        raise AuthenticationFailure("bearer token subject is invalid")
    return claims


def resolve_principal(session: Session, claims: dict[str, Any]) -> Principal:
    issuer = claims.get("iss")
    subject = claims.get("sub")
    user = session.scalar(
        select(User).where(
            User.external_issuer == issuer,
            User.external_subject == subject,
            User.external_identity_status == "active",
        )
    )
    if user is None:
        raise AuthorizationFailure("verified subject has no tenant membership")
    return Principal(
        subject=subject,
        issuer=issuer,
        user_id=user.id,
        tenant_id=user.tenant_id,
        role=user.role,
    )


def _http_authentication_failure() -> HTTPException:
    return HTTPException(
        status_code=status.HTTP_401_UNAUTHORIZED,
        detail="authentication required",
        headers={"WWW-Authenticate": "Bearer"},
    )


_bearer = HTTPBearer(auto_error=False)


def _resolve_request_principal(
    credentials: HTTPAuthorizationCredentials | None = Depends(_bearer),  # noqa: B008
    session: Session = Depends(get_session, use_cache=False),  # noqa: B008
    config: Settings = settings,
) -> Principal:
    """Resolve a request principal using the supplied application settings."""
    if config.auth_mode == "development":
        if config.environment == "production":
            raise _http_authentication_failure()
        return Principal(
            subject="development-user",
            issuer="local-development",
            user_id=DEV_USER_ID,
            tenant_id=DEV_TENANT_ID,
            role="member",
        )
    if credentials is None or credentials.scheme.lower() != "bearer":
        raise _http_authentication_failure()
    try:
        claims = verify_access_token(credentials.credentials, config)
        return resolve_principal(session, claims)
    except AuthenticationFailure as exc:
        raise _http_authentication_failure() from exc
    except AuthorizationFailure as exc:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN, detail="tenant access denied"
        ) from exc


def get_current_principal(
    credentials: HTTPAuthorizationCredentials | None = Depends(_bearer),  # noqa: B008
    session: Session = Depends(get_session, use_cache=False),  # noqa: B008
) -> Principal:
    """FastAPI dependency that resolves a trusted principal."""
    return _resolve_request_principal(credentials, session, settings)
