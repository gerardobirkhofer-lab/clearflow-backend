"""Local auth security repair tests. Never point at production."""
from __future__ import annotations

import base64
import hashlib
import os
import uuid
from contextlib import contextmanager

# Configure BEFORE importing the app.
_ASYNC_URL = (
    "postgresql+asyncpg://clearflow:authfix-local-only@127.0.0.1:54330/clearflow_auth_repair"
)
os.environ["DATABASE_URL"] = _ASYNC_URL
os.environ["JWT_SECRET_KEY"] = "auth-repair-jwt-secret-key-32byte"
os.environ["CLEARFLOW_DATA_KEY"] = "auth-repair-data-key-32bytes-ok"
os.environ["ENVIRONMENT"] = "test"
os.environ["CLEARFLOW_STRICT_SECRETS"] = "0"
os.environ.pop("JWT_SECRET_PREVIOUS", None)

import psycopg2
import pytest
from cryptography.fernet import Fernet
from fastapi.testclient import TestClient

from app.core import auth as auth_core
from app.core.config import get_settings
from app.main import app
from app.services import secret_box

_SYNC_DSN = (
    "host=127.0.0.1 port=54330 dbname=clearflow_auth_repair "
    "user=clearflow password=authfix-local-only"
)


def _sync_dsn() -> str:
    return _SYNC_DSN


def _count(table: str) -> int:
    with psycopg2.connect(_sync_dsn()) as conn:
        with conn.cursor() as cur:
            cur.execute(f"SELECT count(*) FROM {table}")
            return int(cur.fetchone()[0])


def _legacy_fernet(raw: str) -> Fernet:
    key = base64.urlsafe_b64encode(hashlib.sha256(raw.encode("utf-8")).digest())
    return Fernet(key)


@contextmanager
def _env(**kwargs):
    previous: dict[str, str | None] = {}
    for key, value in kwargs.items():
        previous[key] = os.environ.get(key)
        if value is None:
            os.environ.pop(key, None)
        else:
            os.environ[key] = value
    get_settings.cache_clear()
    try:
        yield
    finally:
        for key, value in previous.items():
            if value is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = value
        get_settings.cache_clear()


@pytest.fixture(scope="module")
def client():
    with TestClient(app) as c:
        yield c


def test_missing_jwt_secret_refuses_signing():
    with _env(JWT_SECRET_KEY=None):
        with pytest.raises(RuntimeError):
            auth_core.require_signing_secret()


def test_weak_jwt_secret_detected():
    assert auth_core.is_weak_jwt_secret("")
    assert auth_core.is_weak_jwt_secret("short")
    assert auth_core.is_weak_jwt_secret("clearflow-secret-key-change-in-production")
    assert not auth_core.is_weak_jwt_secret("auth-repair-jwt-secret-key-32byte")


def test_production_boot_rejects_missing_jwt():
    import asyncio
    from app.main import lifespan

    async def _run():
        with _env(
            ENVIRONMENT="production",
            CLEARFLOW_STRICT_SECRETS="0",
            JWT_SECRET_KEY=None,
            CLEARFLOW_DATA_KEY="auth-repair-data-key-32bytes-ok",
        ):
            with pytest.raises(RuntimeError, match="JWT_SECRET_KEY"):
                async with lifespan(app):
                    pass

    asyncio.run(_run())


def test_strict_boot_rejects_missing_data_key():
    import asyncio
    from app.main import lifespan

    async def _run():
        with _env(
            ENVIRONMENT="test",
            CLEARFLOW_STRICT_SECRETS="1",
            JWT_SECRET_KEY="auth-repair-jwt-secret-key-32byte",
            CLEARFLOW_DATA_KEY=None,
        ):
            with pytest.raises(RuntimeError, match="CLEARFLOW_DATA_KEY"):
                async with lifespan(app):
                    pass

    asyncio.run(_run())


def test_wrong_signature_rejected(client: TestClient):
    suffix = uuid.uuid4().hex[:8]
    email = f"sig-{suffix}@example.com"
    password = "correct-horse-auth-1"
    assert client.post(
        "/api/v1/auth/register",
        json={"email": email, "password": password, "name": "Sig"},
    ).status_code == 201

    forged = auth_core.jwt.encode(
        {
            "sub": "1",
            "user_id": 1,
            "email": email,
            "tenant_id": str(uuid.uuid4()),
            "ver": 0,
        },
        "totally-different-signing-key-32bxx",
        algorithm="HS256",
    )
    res = client.get(
        "/api/v1/tenants/",
        headers={"Authorization": f"Bearer {forged}"},
    )
    assert res.status_code == 401


def test_key_rotation_accepts_previous_secret(client: TestClient):
    suffix = uuid.uuid4().hex[:8]
    email = f"rot-{suffix}@example.com"
    password = "correct-horse-auth-1"
    reg = client.post(
        "/api/v1/auth/register",
        json={"email": email, "password": password, "name": "Rot"},
    )
    assert reg.status_code == 201
    old_token = reg.json()["token"]

    previous = os.environ["JWT_SECRET_KEY"]
    new_secret = "auth-repair-rotated-jwt-secret-32b"
    with _env(JWT_SECRET_KEY=new_secret, JWT_SECRET_PREVIOUS=previous):
        # Old token still validates via previous.
        ok = client.get(
            "/api/v1/tenants/",
            headers={"Authorization": f"Bearer {old_token}"},
        )
        assert ok.status_code == 200
        assert len(ok.json()["items"]) == 1

        # New login signs with the new secret.
        login = client.post(
            "/api/v1/auth/login",
            json={"email": email, "password": password},
        )
        assert login.status_code == 200
        new_token = login.json()["token"]
        assert client.get(
            "/api/v1/tenants/",
            headers={"Authorization": f"Bearer {new_token}"},
        ).status_code == 200


def test_user_with_company_login_and_logout(client: TestClient):
    suffix = uuid.uuid4().hex[:8]
    email = f"ok-{suffix}@example.com"
    password = "correct-horse-auth-1"
    tenants_before = _count("tenants")
    users_before = _count("cf_local_users")

    reg = client.post(
        "/api/v1/auth/register",
        json={"email": email, "password": password, "name": "Ok"},
    )
    assert reg.status_code == 201
    token = reg.json()["token"]
    assert "token" in reg.json()
    assert reg.json()["user"]["tenant_id"]

    login = client.post(
        "/api/v1/auth/login",
        json={"email": email, "password": password},
    )
    assert login.status_code == 200
    token = login.json()["token"]
    assert login.json()["mfa_required"] is False

    listed = client.get(
        "/api/v1/tenants/",
        headers={"Authorization": f"Bearer {token}"},
    )
    assert listed.status_code == 200
    assert len(listed.json()["items"]) == 1

    out = client.post(
        "/api/v1/auth/logout",
        headers={"Authorization": f"Bearer {token}"},
    )
    assert out.status_code == 200
    assert out.json()["revoked"] is True

    denied = client.get(
        "/api/v1/tenants/",
        headers={"Authorization": f"Bearer {token}"},
    )
    assert denied.status_code == 401

    assert _count("tenants") == tenants_before + 1
    assert _count("cf_local_users") == users_before + 1


def test_revoked_token_rejected_after_version_bump(client: TestClient):
    suffix = uuid.uuid4().hex[:8]
    email = f"rev-{suffix}@example.com"
    password = "correct-horse-auth-1"
    reg = client.post(
        "/api/v1/auth/register",
        json={"email": email, "password": password, "name": "Rev"},
    )
    token = reg.json()["token"]
    assert client.post(
        "/api/v1/auth/logout",
        headers={"Authorization": f"Bearer {token}"},
    ).status_code == 200
    assert client.get(
        "/api/v1/auth/mfa/status",
        headers={"Authorization": f"Bearer {token}"},
    ).status_code == 401


def test_inactive_user_rejected(client: TestClient):
    suffix = uuid.uuid4().hex[:8]
    email = f"off-{suffix}@example.com"
    password = "correct-horse-auth-1"
    reg = client.post(
        "/api/v1/auth/register",
        json={"email": email, "password": password, "name": "Off"},
    )
    assert reg.status_code == 201
    token = reg.json()["token"]

    with psycopg2.connect(_sync_dsn()) as conn:
        with conn.cursor() as cur:
            cur.execute(
                "UPDATE cf_local_users SET is_active = 0 WHERE email = %s",
                (email,),
            )
        conn.commit()

    assert client.post(
        "/api/v1/auth/login",
        json={"email": email, "password": password},
    ).status_code == 401
    assert client.get(
        "/api/v1/tenants/",
        headers={"Authorization": f"Bearer {token}"},
    ).status_code == 401


def test_user_without_tenant_login_does_not_write(client: TestClient):
    suffix = uuid.uuid4().hex[:8]
    email = f"orphan-{suffix}@example.com"
    password = "correct-horse-auth-1"
    from app.api.v1.auth import _hash_password

    with psycopg2.connect(_sync_dsn()) as conn:
        with conn.cursor() as cur:
            cur.execute(
                """
                INSERT INTO cf_local_users
                    (email, password_hash, name, role, is_active, token_version)
                VALUES (%s, %s, %s, %s, 1, 0)
                """,
                (email, _hash_password(password), "Orphan", "self_owner"),
            )
        conn.commit()

    tenants_before = _count("tenants")
    users_before = _count("cf_local_users")

    res = client.post(
        "/api/v1/auth/login",
        json={"email": email, "password": password},
    )
    assert res.status_code == 403
    assert "not linked" in res.json()["detail"].lower()
    assert _count("tenants") == tenants_before
    assert _count("cf_local_users") == users_before


def test_secret_box_independent_of_jwt():
    plaintext = "vault-access-key-example"
    token = secret_box.encrypt_str(plaintext)
    assert token
    assert secret_box.decrypt_str(token) == plaintext

    with _env(JWT_SECRET_KEY="completely-different-jwt-secret-key32"):
        assert secret_box.decrypt_str(token) == plaintext


def test_secret_box_decrypts_legacy_ciphertext():
    legacy_raw = "legacy-secret-key-material-32ch!"
    legacy_cipher = _legacy_fernet(legacy_raw).encrypt(b"old-s3-secret").decode("utf-8")

    with _env(
        CLEARFLOW_DATA_KEY="auth-repair-data-key-32bytes-ok",
        SECRET_KEY=legacy_raw,
        JWT_SECRET_KEY="auth-repair-jwt-secret-key-32byte",
    ):
        assert secret_box.decrypt_str(legacy_cipher) == "old-s3-secret"
        # New writes use only CLEARFLOW_DATA_KEY.
        fresh = secret_box.encrypt_str("new-s3-secret")
        assert secret_box.decrypt_str(fresh) == "new-s3-secret"

    # Without legacy SECRET_KEY, old ciphertext fails; new key still works for fresh.
    with _env(
        CLEARFLOW_DATA_KEY="auth-repair-data-key-32bytes-ok",
        SECRET_KEY="unrelated-secret-key-material-32b",
        JWT_SECRET_KEY="auth-repair-jwt-secret-key-32byte",
    ):
        with pytest.raises(RuntimeError):
            secret_box.decrypt_str(legacy_cipher)


def test_refresh_keeps_session(client: TestClient):
    suffix = uuid.uuid4().hex[:8]
    email = f"ref-{suffix}@example.com"
    password = "correct-horse-auth-1"
    reg = client.post(
        "/api/v1/auth/register",
        json={"email": email, "password": password, "name": "Ref"},
    )
    token = reg.json()["token"]
    refreshed = client.post(
        "/api/v1/auth/refresh",
        headers={"Authorization": f"Bearer {token}"},
    )
    assert refreshed.status_code == 200
    new_token = refreshed.json()["token"]
    assert new_token
    assert client.get(
        "/api/v1/tenants/",
        headers={"Authorization": f"Bearer {new_token}"},
    ).status_code == 200


def test_refresh_rejects_revoked_session(client: TestClient):
    suffix = uuid.uuid4().hex[:8]
    email = f"refrev-{suffix}@example.com"
    password = "correct-horse-auth-1"
    reg = client.post(
        "/api/v1/auth/register",
        json={"email": email, "password": password, "name": "RefRev"},
    )
    token = reg.json()["token"]
    assert client.post(
        "/api/v1/auth/logout",
        headers={"Authorization": f"Bearer {token}"},
    ).status_code == 200
    assert client.post(
        "/api/v1/auth/refresh",
        headers={"Authorization": f"Bearer {token}"},
    ).status_code == 401


def test_legacy_jwt_without_ver_claim(client: TestClient):
    """Old access tokens omitted ``ver``. Missing claim is treated as 0.

    Production strategy B does not set JWT_SECRET_PREVIOUS, so a token signed
    only with a retired key must be rejected. If PREVIOUS is temporarily set
    during a controlled migration, session version still applies.
    """
    import jwt as pyjwt

    suffix = uuid.uuid4().hex[:8]
    email = f"oldver-{suffix}@example.com"
    password = "correct-horse-auth-1"
    reg = client.post(
        "/api/v1/auth/register",
        json={"email": email, "password": password, "name": "OldVer"},
    )
    assert reg.status_code == 201
    user = reg.json()["user"]
    user_id = int(user["id"])
    tenant_id = user["tenant_id"]

    legacy_key = "retired-previous-jwt-secret-key32"
    payload_no_ver = {
        "sub": str(user_id),
        "user_id": user_id,
        "email": email,
        "tenant_id": tenant_id,
        # intentionally no "ver"
    }

    # Unsigned with an unknown retired key and PREVIOUS unset (strategy B) → 401.
    with _env(JWT_SECRET_PREVIOUS=None):
        forged = pyjwt.encode(
            payload_no_ver, legacy_key, algorithm="HS256"
        )
        assert client.get(
            "/api/v1/tenants/",
            headers={"Authorization": f"Bearer {forged}"},
        ).status_code == 401

    # With PREVIOUS authorized temporarily, missing ver == 0 matches fresh rows.
    with _env(JWT_SECRET_PREVIOUS=legacy_key):
        accepted = pyjwt.encode(payload_no_ver, legacy_key, algorithm="HS256")
        ok = client.get(
            "/api/v1/tenants/",
            headers={"Authorization": f"Bearer {accepted}"},
        )
        assert ok.status_code == 200
        assert len(ok.json()["items"]) == 1

        # Logout bumps token_version; same legacy token (ver default 0) must fail.
        current = os.environ["JWT_SECRET_KEY"]
        modern = auth_core.create_access_token(
            user_id=user_id,
            email=email,
            tenant_id=uuid.UUID(str(tenant_id)),
            token_version=0,
        )
        assert client.post(
            "/api/v1/auth/logout",
            headers={"Authorization": f"Bearer {modern}"},
        ).status_code == 200
        assert client.get(
            "/api/v1/tenants/",
            headers={"Authorization": f"Bearer {accepted}"},
        ).status_code == 401
        # Keep signing secret unchanged for later tests in this process.
        assert os.environ["JWT_SECRET_KEY"] == current
