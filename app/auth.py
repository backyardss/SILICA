"""Authentication and session management.

A single operator token (from the environment) is exchanged for a signed,
HTTP-only session cookie. No passwords are stored, no secrets are returned to
the client, and comparisons are constant-time.
"""
from __future__ import annotations

import base64
import hashlib
import hmac
import secrets
import time
from typing import Any

from fastapi import HTTPException, Request, status

from .config import Settings

SESSION_COOKIE = "operator_session"
SESSION_TTL_SECONDS = 60 * 60 * 24 * 30  # 30 days


class AuthError(HTTPException):
    def __init__(self, detail: str = "Not authenticated"):
        super().__init__(status_code=status.HTTP_401_UNAUTHORIZED, detail=detail)


def _sign(secret: bytes, payload: bytes) -> str:
    return base64.urlsafe_b64encode(hmac.new(secret, payload, hashlib.sha256).digest()).decode()


def issue_session(settings: Settings) -> str:
    issued = str(int(time.time()))
    nonce = secrets.token_urlsafe(16)
    payload = f"{issued}.{nonce}".encode()
    return f"{issued}.{nonce}.{_sign(settings.operator_token.encode(), payload)}"


def verify_session(settings: Settings, token: str | None) -> bool:
    if not token or not settings.operator_token:
        return False
    parts = token.split(".")
    if len(parts) != 3:
        return False
    issued, nonce, sig = parts
    try:
        issued_ts = int(issued)
    except ValueError:
        return False
    if time.time() - issued_ts > SESSION_TTL_SECONDS:
        return False
    expected = _sign(settings.operator_token.encode(), f"{issued}.{nonce}".encode())
    return hmac.compare_digest(expected, sig)


def check_operator_token(settings: Settings, supplied: str) -> bool:
    if not settings.operator_token:
        return False
    return hmac.compare_digest(settings.operator_token, supplied or "")


def require_session(request: Request) -> str:
    """FastAPI dependency: returns the operator identity or raises 401."""
    settings: Settings = request.app.state.settings
    token = request.cookies.get(SESSION_COOKIE)
    if not token:
        header = request.headers.get("authorization", "")
        if header.lower().startswith("bearer "):
            token = header[7:].strip()
    if not verify_session(settings, token):
        raise AuthError()
    return "operator"


def session_payload(settings: Settings) -> dict[str, Any]:
    return {"authenticated": True, "ttl_seconds": SESSION_TTL_SECONDS,
            "secure_cookie": settings.cookie_secure}
