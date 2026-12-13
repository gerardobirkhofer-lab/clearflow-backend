"""Ana and Luis do not share money, and the dashboard requires a real token.

Uses a dedicated local Postgres on 127.0.0.1:54331 (see container
clearflow-ana-luis-test). Never points at production.
"""
from __future__ import annotations

import os
import uuid
from datetime import datetime, timezone
from decimal import Decimal
from urllib.parse import urlparse

# Configure BEFORE importing the app.
_ASYNC_URL = (
    "postgresql+asyncpg://clearflow:analuis-local-only@127.0.0.1:54331/clearflow_tenant_test"
)
os.environ["DATABASE_URL"] = _ASYNC_URL
os.environ["JWT_SECRET_KEY"] = "test-tenant-isolation-secret-32b"
os.environ["CLEARFLOW_DATA_KEY"] = "test-tenant-isolation-data-key32"
os.environ["ENVIRONMENT"] = "test"
os.environ["CLEARFLOW_STRICT_SECRETS"] = "0"
os.environ.pop("JWT_SECRET_PREVIOUS", None)

import jwt
import psycopg2
import pytest
from fastapi.testclient import TestClient

from app.core.config import get_settings
from app.main import app

_SYNC_DSN = (
    "host=127.0.0.1 port=54331 dbname=clearflow_tenant_test "
    "user=clearflow password=analuis-local-only"
)


def _sync_dsn() -> str:
    return _SYNC_DSN


def _count(table: str) -> int:
    with psycopg2.connect(_sync_dsn()) as conn:
        with conn.cursor() as cur:
            cur.execute(f"SELECT count(*) FROM {table}")
            return int(cur.fetchone()[0])


def _insert_luis_money(tenant_id: str) -> None:
    now = datetime.now(timezone.utc)
    with psycopg2.connect(_sync_dsn()) as conn:
        with conn.cursor() as cur:
            cur.execute(
                """
                INSERT INTO bank_transactions
                    (tenant_id, amount, balance, matched, match_status, tx_kind,
                     transaction_date, concept)
                VALUES (%s, %s, %s, 0, 'pending', 'bank_movement', %s, 'Nomina de Luis')
                """,
                (tenant_id, 4200, 4200, now),
            )
            cur.execute(
                """
                INSERT INTO provider_transactions
                    (tenant_id, provider_name, amount, matched, match_status, tx_kind,
                     contract_audit_status, transaction_date, concept)
                VALUES (%s, 'stripe', %s, 0, 'pending', 'sale_detail',
                        'pending_audit', %s, 'Ventas de Luis')
                """,
                (tenant_id, 1800, now),
            )
        conn.commit()


def _money(payload: dict, field: str) -> Decimal:
    return Decimal(str(payload[field]))


@pytest.fixture(scope="module")
def client():
    get_settings.cache_clear()
    with TestClient(app) as test_client:
        yield test_client


def test_health_marks_tenant_auth(client: TestClient):
    response = client.get("/health")
    assert response.status_code == 200
    # Deployed Phase A / auth-repair health tag (no economics).
    assert response.json()["deploy"] == "tink-default-v1"


def test_ana_does_not_see_luis_money(client: TestClient):
    suffix = uuid.uuid4().hex[:8]
    ana_email = f"ana-{suffix}@example.com"
    luis_email = f"luis-{suffix}@example.com"

    anonymous = client.get("/api/v1/dashboard/summary")
    assert anonymous.status_code == 401

    forged = client.get(
        "/api/v1/dashboard/summary",
        headers={"Authorization": "Bearer not-a-valid-token"},
    )
    assert forged.status_code == 401

    ana_register = client.post(
        "/api/v1/auth/register",
        json={"email": ana_email, "password": "ana-pass", "full_name": "Ana"},
    )
    luis_register = client.post(
        "/api/v1/auth/register",
        json={"email": luis_email, "password": "luis-pass", "full_name": "Luis"},
    )
    assert ana_register.status_code == 201
    assert luis_register.status_code == 201

    ana_login = client.post(
        "/api/v1/auth/login",
        json={"email": ana_email, "password": "ana-pass"},
    )
    luis_login = client.post(
        "/api/v1/auth/login",
        json={"email": luis_email, "password": "luis-pass"},
    )
    assert ana_login.status_code == 200
    assert luis_login.status_code == 200

    ana = ana_login.json()
    luis = luis_login.json()
    assert ana["user"]["name"] == "Ana"
    assert luis["user"]["name"] == "Luis"
    assert ana["user"]["tenant_id"]
    assert ana["user"]["tenant_id"] == ana_register.json()["user"]["tenant_id"]
    assert luis["user"]["tenant_id"] == luis_register.json()["user"]["tenant_id"]
    assert ana["user"]["tenant_id"] != luis["user"]["tenant_id"]

    _insert_luis_money(luis["user"]["tenant_id"])

    ana_headers = {"Authorization": f"Bearer {ana['token']}"}
    luis_headers = {"Authorization": f"Bearer {luis['token']}"}

    ana_dashboard = client.get("/api/v1/dashboard/summary", headers=ana_headers)
    luis_dashboard = client.get("/api/v1/dashboard/summary", headers=luis_headers)
    assert ana_dashboard.status_code == 200
    assert luis_dashboard.status_code == 200

    ana_body = ana_dashboard.json()
    luis_body = luis_dashboard.json()
    assert _money(ana_body, "bank_balance") == 0
    assert _money(ana_body, "today_collections") == 0
    assert _money(ana_body, "yesterday_collections") == 0
    assert _money(luis_body, "bank_balance") == Decimal("4200")
    assert _money(luis_body, "today_collections") == Decimal("1800")
    assert _money(luis_body, "yesterday_collections") == Decimal("4200")

    spoofed = client.get(
        "/api/v1/dashboard/summary",
        params={"tenant_id": luis["user"]["tenant_id"]},
        headers=ana_headers,
    )
    assert spoofed.status_code == 200
    spoofed_body = spoofed.json()
    assert _money(spoofed_body, "bank_balance") == 0
    assert _money(spoofed_body, "today_collections") == 0
    assert _money(spoofed_body, "yesterday_collections") == 0

    claims = jwt.decode(ana["token"], options={"verify_signature": False})
    claims["tenant_id"] = luis["user"]["tenant_id"]
    swapped = jwt.encode(claims, os.environ["JWT_SECRET_KEY"], algorithm="HS256")
    swapped_dashboard = client.get(
        "/api/v1/dashboard/summary",
        headers={"Authorization": f"Bearer {swapped}"},
    )
    assert swapped_dashboard.status_code == 200
    swapped_body = swapped_dashboard.json()
    assert _money(swapped_body, "bank_balance") == 0
    assert _money(swapped_body, "today_collections") == 0
    assert _money(swapped_body, "yesterday_collections") == 0


def test_login_without_tenant_is_forbidden_and_writes_nothing(client: TestClient):
    """Legacy users without a company must not get a tenant created on login."""
    from app.api.v1.auth import _hash_password

    suffix = uuid.uuid4().hex[:8]
    email = f"legacy-{suffix}@example.com"
    with psycopg2.connect(_sync_dsn()) as conn:
        with conn.cursor() as cur:
            cur.execute(
                """
                INSERT INTO cf_local_users
                    (email, password_hash, name, role, is_active, token_version)
                VALUES (%s, %s, 'Legacy', 'self_owner', 1, 0)
                """,
                (email, _hash_password("legacy-pass")),
            )
        conn.commit()

    tenants_before = _count("tenants")
    users_before = _count("cf_local_users")

    first = client.post(
        "/api/v1/auth/login", json={"email": email, "password": "legacy-pass"}
    )
    second = client.post(
        "/api/v1/auth/login", json={"email": email, "password": "legacy-pass"}
    )
    assert first.status_code == 403
    assert second.status_code == 403
    assert "not linked" in first.json()["detail"].lower()
    assert _count("tenants") == tenants_before
    assert _count("cf_local_users") == users_before
