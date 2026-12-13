"""Phase A checks against a local empty database. No production data."""
from __future__ import annotations

import base64
import hashlib
import hmac
import json
import os
import uuid
from urllib.parse import urlparse

os.environ["DATABASE_URL"] = (
    "postgresql+asyncpg://clearflow:fasea-local-only@127.0.0.1:54329/clearflow_fase_a"
)
os.environ["JWT_SECRET_KEY"] = "fase-a-test-jwt-secret-key-32b-min"
os.environ["CLEARFLOW_DATA_KEY"] = "fase-a-test-data-key-32bytes-min"
os.environ["ENVIRONMENT"] = "test"
os.environ["GOCARDLESS_WEBHOOK_SECRET"] = "gocardless-fase-a-test"
os.environ["REDSYS_SECRET_KEY"] = base64.b64encode(b"1234567890123456").decode()

import psycopg2
import pytest
from fastapi.testclient import TestClient

from app.core.config import get_settings
from app.main import app
from app.services.redsys import _order_diversified_key


def _token(prefix: str) -> str:
    """Unique per call so a previous run cannot collide with this one."""
    return f"{prefix}{uuid.uuid4().hex[:12]}"


def _sync_dsn() -> str:
    parsed = urlparse(get_settings().DATABASE_URL.replace("+asyncpg", ""))
    return (
        f"host={parsed.hostname} port={parsed.port or 5432} "
        f"dbname={parsed.path.lstrip('/')} user={parsed.username} password={parsed.password}"
    )


def _redsys_body(order: str, merchant: str, signature: str | None) -> dict[str, str]:
    params = {
        "Ds_Order": order,
        "Ds_Amount": "1234",
        "Ds_Currency": "978",
        "Ds_MerchantCode": merchant,
        "Ds_Response": "0000",
    }
    raw = json.dumps(params, separators=(",", ":")).encode()
    encoded = base64.b64encode(raw).decode()
    if signature is None:
        divers = _order_diversified_key(os.environ["REDSYS_SECRET_KEY"], order)
        digest = hmac.new(divers, encoded.encode(), hashlib.sha256).digest()
        signature = base64.b64encode(digest).decode()
    return {
        "Ds_SignatureVersion": "HMAC_SHA256_V1",
        "Ds_MerchantParameters": encoded,
        "Ds_Signature": signature,
    }


def _count_reference(reference: str) -> int:
    with psycopg2.connect(_sync_dsn()) as conn:
        with conn.cursor() as cur:
            cur.execute(
                "SELECT count(*) FROM provider_transactions WHERE reference = %s",
                (reference,),
            )
            return int(cur.fetchone()[0])


def _link_merchant(tenant_id: str, merchant: str) -> None:
    with psycopg2.connect(_sync_dsn()) as conn:
        with conn.cursor() as cur:
            cur.execute(
                """
                INSERT INTO provider_connections
                    (tenant_id, provider_name, account_id, status, extra_data)
                VALUES (%s, 'redsys', %s, 'connected', %s::json)
                """,
                (tenant_id, merchant, json.dumps({"merchant_code": merchant})),
            )
        conn.commit()


@pytest.fixture(scope="module")
def client():
    with TestClient(app) as test_client:
        yield test_client


def test_gocardless_valid_signature(client: TestClient):
    body = json.dumps({"events": [{"id": "EV1", "resource_type": "payments", "action": "confirmed"}]}).encode()
    signature = hmac.new(
        os.environ["GOCARDLESS_WEBHOOK_SECRET"].encode(),
        body,
        hashlib.sha256,
    ).hexdigest()
    response = client.post(
        "/api/v1/webhooks/gocardless",
        content=body,
        headers={"Content-Type": "application/json", "Webhook-Signature": signature},
    )
    assert response.status_code == 200
    assert response.json()["events_processed"] == 1


def test_gocardless_invalid_signature(client: TestClient):
    body = b'{"events":[]}'
    response = client.post(
        "/api/v1/webhooks/gocardless",
        content=body,
        headers={"Content-Type": "application/json", "Webhook-Signature": "deadbeef"},
    )
    assert response.status_code == 401


def test_gocardless_missing_secret(client: TestClient, monkeypatch: pytest.MonkeyPatch):
    monkeypatch.delenv("GOCARDLESS_WEBHOOK_SECRET", raising=False)
    body = b'{"events":[{"id":"EV2"}]}'
    signature = hmac.new(b"anything", body, hashlib.sha256).hexdigest()
    response = client.post(
        "/api/v1/webhooks/gocardless",
        content=body,
        headers={"Webhook-Signature": signature},
    )
    assert response.status_code == 401


def test_redsys_invalid_signature_writes_nothing(client: TestClient):
    order = _token("bad")
    response = client.post(
        "/api/v1/webhooks/redsys",
        data=_redsys_body(order, _token("m"), "not-a-valid-signature"),
    )
    assert response.status_code == 401
    assert _count_reference(order) == 0


def test_redsys_missing_secret_writes_nothing(client: TestClient, monkeypatch: pytest.MonkeyPatch):
    order = _token("nosec")
    body = _redsys_body(order, _token("m"), None)
    monkeypatch.delenv("REDSYS_SECRET_KEY", raising=False)
    response = client.post("/api/v1/webhooks/redsys", data=body)
    assert response.status_code == 401
    assert _count_reference(order) == 0


def test_redsys_without_linked_company(client: TestClient):
    order = _token("unlink")
    response = client.post(
        "/api/v1/webhooks/redsys",
        data=_redsys_body(order, _token("m"), None),
    )
    assert response.status_code == 422
    assert _count_reference(order) == 0


def test_redsys_merchant_linked_to_two_companies_is_rejected(client: TestClient):
    suffix = uuid.uuid4().hex[:8]
    merchant = _token("m")
    order = _token("two")
    first = client.post(
        "/api/v1/auth/register",
        json={
            "email": f"uno-{suffix}@example.com",
            "password": "correct-horse-1",
            "full_name": "Uno",
        },
    )
    second = client.post(
        "/api/v1/auth/register",
        json={
            "email": f"dos-{suffix}@example.com",
            "password": "correct-horse-1",
            "full_name": "Dos",
        },
    )
    assert first.status_code == 201
    assert second.status_code == 201
    _link_merchant(first.json()["user"]["tenant_id"], merchant)
    _link_merchant(second.json()["user"]["tenant_id"], merchant)
    response = client.post(
        "/api/v1/webhooks/redsys",
        data=_redsys_body(order, merchant, None),
    )
    assert response.status_code == 422
    assert _count_reference(order) == 0


def test_redsys_repeat_does_not_duplicate(client: TestClient):
    suffix = uuid.uuid4().hex[:8]
    merchant = _token("m")
    order = _token("rep")
    registered = client.post(
        "/api/v1/auth/register",
        json={
            "email": f"comercio-{suffix}@example.com",
            "password": "correct-horse-1",
            "full_name": "Comercio",
        },
    )
    assert registered.status_code == 201
    tenant_id = registered.json()["user"]["tenant_id"]
    _link_merchant(tenant_id, merchant)
    body = _redsys_body(order, merchant, None)
    first = client.post("/api/v1/webhooks/redsys", data=body)
    second = client.post("/api/v1/webhooks/redsys", data=body)
    assert first.status_code == 200
    assert first.text == "OK"
    assert second.status_code == 200
    assert second.text == "OK"
    assert _count_reference(order) == 1


def test_company_a_cannot_list_company_b(client: TestClient):
    suffix = uuid.uuid4().hex[:8]
    ana = client.post(
        "/api/v1/auth/register",
        json={
            "email": f"ana-{suffix}@example.com",
            "password": "correct-horse-1",
            "full_name": "Ana",
        },
    )
    luis = client.post(
        "/api/v1/auth/register",
        json={
            "email": f"luis-{suffix}@example.com",
            "password": "correct-horse-1",
            "full_name": "Luis",
        },
    )
    assert ana.status_code == 201
    assert luis.status_code == 201
    ana_tenant = ana.json()["user"]["tenant_id"]
    luis_tenant = luis.json()["user"]["tenant_id"]
    listed = client.get(
        "/api/v1/tenants/",
        headers={"Authorization": f"Bearer {ana.json()['token']}"},
    )
    assert listed.status_code == 200
    ids = [item["id"] for item in listed.json()["items"]]
    assert ids == [ana_tenant]
    assert luis_tenant not in ids
