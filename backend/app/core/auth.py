"""
JWT helpers and authenticated user dependency.

Signing requires JWT_SECRET_KEY (no insecure fallback).
Validation accepts JWT_SECRET_KEY and optional JWT_SECRET_PREVIOUS for rotation.
Tenant, is_active, and token_version always come from the database row.
"""
from __future__ import annotations

import os
import uuid
from datetime import datetime, timedelta, timezone
from typing import Optional

import jwt
from fastapi import Depends, HTTPException, status
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from sqlalchemy import select

security = HTTPBearer(auto_error=False)

ALGORITHM = "HS256"
MFA_TOKEN_EXPIRE_MINUTES = 10

# Known-weak values rejected for signing and for production boot checks.
_WEAK_JWT_VALUES = frozenset(
    {
        "",
        "clearflow-secret-key-change-in-production",
        "change-me-in-production",
        "dev-secret-key",
        "dev-secret-key-change-in-production",
    }
)


def jwt_access_token_hours() -> int:
    raw = (os.getenv("JWT_ACCESS_TOKEN_HOURS") or "").strip()
    if raw:
        try:
            hours = int(raw)
            if hours > 0:
                return hours
        except ValueError:
            pass
    return 24 * 7  # default seven days; override with JWT_ACCESS_TOKEN_HOURS


def is_weak_jwt_secret(value: str | None) -> bool:
    text = (value or "").strip()
    if text in _WEAK_JWT_VALUES:
        return True
    if len(text) < 32:
        return True
    return False


def require_signing_secret() -> str:
    """Return the current signing secret or raise if missing/weak."""
    current = (os.getenv("JWT_SECRET_KEY") or "").strip()
    if is_weak_jwt_secret(current):
        raise RuntimeError(
            "JWT_SECRET_KEY is missing or too weak — set a strong secret before issuing tokens"
        )
    return current


def verification_secrets() -> list[str]:
    """Secrets accepted when validating tokens (current, then previous).

    Previous may be a legacy weak value during rotation away from the old
    hardcoded default; it is accepted for verify only, never for signing.
    """
    secrets: list[str] = []
    current = (os.getenv("JWT_SECRET_KEY") or "").strip()
    previous = (os.getenv("JWT_SECRET_PREVIOUS") or "").strip()
    if current:
        secrets.append(current)
    if previous and previous not in secrets:
        secrets.append(previous)
    return secrets


def create_access_token(
    *,
    user_id: int,
    email: str,
    tenant_id: uuid.UUID,
    token_version: int = 0,
) -> str:
    now = datetime.now(timezone.utc)
    payload = {
        "sub": str(user_id),
        "user_id": user_id,
        "email": email,
        "tenant_id": str(tenant_id),
        "ver": int(token_version or 0),
        "iat": now,
        "exp": now + timedelta(hours=jwt_access_token_hours()),
    }
    return jwt.encode(payload, require_signing_secret(), algorithm=ALGORITHM)


def create_mfa_token(*, user_id: int, email: str) -> str:
    now = datetime.now(timezone.utc)
    payload = {
        "sub": str(user_id),
        "user_id": user_id,
        "email": email,
        "purpose": "mfa_pending",
        "iat": now,
        "exp": now + timedelta(minutes=MFA_TOKEN_EXPIRE_MINUTES),
    }
    return jwt.encode(payload, require_signing_secret(), algorithm=ALGORITHM)


def decode_token(token: str) -> dict:
    """Decode with current or previous secret. Raises jwt.InvalidTokenError."""
    secrets = verification_secrets()
    if not secrets:
        raise jwt.InvalidTokenError("No JWT verification secrets configured")
    last_error: Exception | None = None
    for secret in secrets:
        try:
            return jwt.decode(token, secret, algorithms=[ALGORITHM])
        except Exception as exc:  # noqa: BLE001
            last_error = exc
            continue
    assert last_error is not None
    raise last_error


def decode_mfa_token(token: str) -> dict:
    try:
        payload = decode_token(token)
    except Exception as e:
        raise HTTPException(
            status_code=401, detail="MFA session expired — login again"
        ) from e
    if payload.get("purpose") != "mfa_pending":
        raise HTTPException(status_code=401, detail="Invalid MFA token")
    return payload


class CurrentUser:
    def __init__(
        self,
        id,
        email: str,
        tenant_id: uuid.UUID,
        role: str = "OWNER",
        token_version: int = 0,
    ):
        self.id = id
        self.email = email
        self.tenant_id = tenant_id
        self.role = role
        self.token_version = token_version


def _unauthorized() -> None:
    raise HTTPException(
        status_code=status.HTTP_401_UNAUTHORIZED,
        detail="Not authenticated",
        headers={"WWW-Authenticate": "Bearer"},
    )


async def get_current_user(
    credentials: Optional[HTTPAuthorizationCredentials] = Depends(security),
) -> CurrentUser:
    """Decode JWT, load the user, and take tenant_id from the database."""
    if credentials is None:
        _unauthorized()

    token = credentials.credentials
    if not token or token in ("null", "undefined", ""):
        _unauthorized()

    try:
        payload = decode_token(token)
    except Exception:
        _unauthorized()

    if payload.get("purpose") == "mfa_pending":
        _unauthorized()

    user_id = payload.get("sub") or payload.get("user_id")
    try:
        user_id_int = int(user_id)
    except (TypeError, ValueError):
        _unauthorized()

    claim_version = payload.get("ver", 0)
    try:
        claim_version_int = int(claim_version or 0)
    except (TypeError, ValueError):
        _unauthorized()

    from app.core.database import SharedSessionLocal
    from app.models.local_auth_user import LocalAuthUser

    async with SharedSessionLocal() as session:
        result = await session.execute(
            select(LocalAuthUser).where(LocalAuthUser.id == user_id_int)
        )
        user = result.scalar_one_or_none()

    if user is None or user.tenant_id is None:
        _unauthorized()

    if not int(getattr(user, "is_active", 0) or 0):
        _unauthorized()

    row_version = int(getattr(user, "token_version", 0) or 0)
    if claim_version_int != row_version:
        _unauthorized()

    tenant_id = user.tenant_id
    if not isinstance(tenant_id, uuid.UUID):
        tenant_id = uuid.UUID(str(tenant_id))

    return CurrentUser(
        id=user.id,
        email=user.email,
        tenant_id=tenant_id,
        role=user.role.upper() if user.role else "OWNER",
        token_version=row_version,
    )


def require_role(allowed_roles: list[str]):
    """Dependency factory that checks if the current user has an allowed role."""

    async def role_checker(
        current_user: CurrentUser = Depends(get_current_user),
    ) -> CurrentUser:
        if current_user.role.upper() not in [r.upper() for r in allowed_roles]:
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="Insufficient permissions",
            )
        return current_user

    return role_checker
