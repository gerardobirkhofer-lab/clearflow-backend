"""Fernet helper for encrypting BYO credentials at rest.

New ciphertext is sealed only with CLEARFLOW_DATA_KEY.
Decrypt still accepts legacy material derived from older env fallbacks so
existing rows remain readable during rotation.

Pending (not implemented here — needs a migration plan):
- provider_connections.access_token / refresh_token are still plaintext.
- LocalAuthUser.totp_secret is still plaintext.
Those must NOT reuse JWT_SECRET_KEY; use CLEARFLOW_DATA_KEY (or a future
dedicated key) with an explicit re-encrypt job before flipping readers.
"""
from __future__ import annotations

import base64
import hashlib
import os


def _fernet_from_raw(raw: str):
    from cryptography.fernet import Fernet

    key = base64.urlsafe_b64encode(hashlib.sha256(raw.encode("utf-8")).digest())
    return Fernet(key)


def _primary_raw() -> str:
    raw = (os.getenv("CLEARFLOW_DATA_KEY") or "").strip()
    if not raw:
        raise RuntimeError(
            "CLEARFLOW_DATA_KEY is required to encrypt credentials at rest"
        )
    return raw


def _decrypt_candidates() -> list[str]:
    """Ordered key material for decrypt: primary first, then legacy sources."""
    seen: set[str] = set()
    out: list[str] = []

    def _add(value: str | None) -> None:
        text = (value or "").strip()
        if not text or text in seen:
            return
        seen.add(text)
        out.append(text)

    _add(os.getenv("CLEARFLOW_DATA_KEY"))
    # Legacy order used before CLEARFLOW_DATA_KEY existed.
    _add(os.getenv("JWT_SECRET_KEY"))
    _add(os.getenv("SECRET_KEY"))
    _add("change-me-in-production")
    return out


def encrypt_str(value: str | None) -> str | None:
    if value is None or value == "":
        return None
    return _fernet_from_raw(_primary_raw()).encrypt(value.encode("utf-8")).decode("utf-8")


def decrypt_str(token: str | None) -> str | None:
    if not token:
        return None
    last_error: Exception | None = None
    for raw in _decrypt_candidates():
        try:
            return _fernet_from_raw(raw).decrypt(token.encode("utf-8")).decode("utf-8")
        except Exception as exc:  # noqa: BLE001 — try next candidate
            last_error = exc
            continue
    raise RuntimeError("Unable to decrypt credential with configured data keys") from last_error
