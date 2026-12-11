"""Owner cookie and Bearer token authentication helpers."""

from __future__ import annotations

import hashlib
import hmac
import time
from collections.abc import Callable
from urllib.parse import urlparse

from fastapi import Request

from bgstats_nfc.config import SecretResolver, Settings

COOKIE_NAME = "bgstats_nfc_auth"
DEFAULT_COOKIE_TTL_SECONDS = 365 * 24 * 60 * 60


class AuthRequiredError(Exception):
    """Raised when a request lacks a valid owner cookie or Bearer token."""


def _sign_payload(payload: str, secret: str) -> str:
    return hmac.new(secret.encode("utf-8"), payload.encode("utf-8"), hashlib.sha256).hexdigest()


def _cookie_signing_key(secret: str, session_version: str = "") -> str:
    return f"{secret}:{session_version}" if session_version else secret


def create_auth_cookie(
    secret: str,
    ttl_seconds: int = DEFAULT_COOKIE_TTL_SECONDS,
    now: int | None = None,
    session_version: str = "",
) -> str:
    """Create a signed cookie string (`owner.<exp>.<sig>`)."""
    issued_now = int(time.time()) if now is None else now
    exp = issued_now + ttl_seconds
    payload = f"owner.{exp}"
    sig = _sign_payload(payload, _cookie_signing_key(secret, session_version))
    return f"{payload}.{sig}"


def verify_auth_cookie(
    cookie_val: str,
    secret: str,
    now: int | None = None,
    session_version: str = "",
) -> bool:
    """Verify cookie signature and expiration in constant time."""
    if not cookie_val or not secret:
        return False
    parts = cookie_val.split(".")
    if len(parts) != 3:
        return False
    subject, exp_str, sig = parts
    if subject != "owner":
        return False
    try:
        exp = int(exp_str)
    except ValueError:
        return False
    current = int(time.time()) if now is None else now
    if exp <= current:
        return False
    expected_sig = _sign_payload(
        f"{subject}.{exp_str}",
        _cookie_signing_key(secret, session_version),
    )
    return hmac.compare_digest(sig, expected_sig)


def verify_bearer_or_token(candidate: str, secret: str) -> bool:
    """Constant-time token verification."""
    if not candidate or not secret:
        return False
    return hmac.compare_digest(candidate, secret)


def is_safe_redirect(target: str) -> bool:
    """Allow only local relative paths such as `/` or `/games/123`."""
    if not target:
        return False
    if any(ch in target for ch in ("\r", "\n", "\\")):
        return False
    if not target.startswith("/") or target.startswith("//"):
        return False
    parsed = urlparse(target)
    return parsed.scheme == "" and parsed.netloc == ""


def verify_owner_request(
    request: Request,
    settings: Settings,
    resolver: SecretResolver | None = None,
    session_version_provider: Callable[[], str] | None = None,
) -> bool:
    """Return True if the request is authorized for the single owner."""
    if settings.auth_disabled:
        return True

    secret = settings.get_owner_api_token(resolver)
    if not secret:
        return False

    cookie_val = request.cookies.get(COOKIE_NAME)
    if cookie_val:
        version = session_version_provider() if session_version_provider is not None else ""
        if verify_auth_cookie(cookie_val, secret, session_version=version):
            return True

    auth_header = request.headers.get("authorization", "")
    if auth_header.lower().startswith("bearer "):
        token = auth_header[7:].strip()
        if verify_bearer_or_token(token, secret):
            return True

    return False
