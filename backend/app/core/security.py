from __future__ import annotations

import base64
import binascii
import hashlib
import hmac
import json
import secrets
import threading
import time
from datetime import datetime, timezone
from typing import Any

from fastapi import Depends, HTTPException, Request, Response, status
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from sqlalchemy.orm import Session

from app.core.config import settings
from app.db.dependencies import get_db
from app.models import AdminAuditLog, AdminUser

SESSION_COOKIE_NAME = "admin_session"
CSRF_COOKIE_NAME = "csrf_token"
CSRF_HEADER_NAME = "X-CSRF-Token"
MUTATING_METHODS = {"POST", "PUT", "PATCH", "DELETE"}


def hash_password(password: str) -> str:
    salt = secrets.token_bytes(16)
    digest = hashlib.pbkdf2_hmac("sha256", password.encode(), salt, 310_000)
    return f"pbkdf2_sha256$310000${base64.urlsafe_b64encode(salt).decode()}${base64.urlsafe_b64encode(digest).decode()}"


def verify_password(password: str, encoded: str) -> bool:
    try:
        algorithm, rounds, salt, expected = encoded.split("$")
        actual = hashlib.pbkdf2_hmac("sha256", password.encode(), base64.urlsafe_b64decode(salt), int(rounds))
        return algorithm == "pbkdf2_sha256" and hmac.compare_digest(
            base64.urlsafe_b64encode(actual).decode(), expected
        )
    except (ValueError, TypeError):
        return False


def _b64(value: bytes) -> str:
    return base64.urlsafe_b64encode(value).decode().rstrip("=")


def _unb64(value: str) -> bytes:
    return base64.urlsafe_b64decode(value + "=" * (-len(value) % 4))


def _accepted_signing_keys() -> list[str]:
    """Return active signing key followed by any rotated previous keys."""
    keys = [settings.secret_key]
    raw_prev = getattr(settings, "jwt_previous_secret_keys", "") or ""
    for candidate in raw_prev.split(","):
        cleaned = candidate.strip()
        if cleaned and cleaned not in keys:
            keys.append(cleaned)
    return keys


def create_access_token(
    subject: str,
    *,
    expires_delta_seconds: int | None = None,
    signing_key: str | None = None,
) -> str:
    now = int(time.time())
    ttl = (
        int(expires_delta_seconds)
        if expires_delta_seconds is not None
        else settings.access_token_expire_minutes * 60
    )
    key = signing_key or settings.secret_key
    header = _b64(json.dumps({"alg": "HS256", "typ": "JWT"}, separators=(",", ":")).encode())
    payload = _b64(
        json.dumps(
            {
                "sub": subject,
                "iss": settings.jwt_issuer,
                "aud": settings.jwt_audience,
                "iat": now,
                "exp": now + ttl,
                "jti": secrets.token_hex(12),
            },
            separators=(",", ":"),
        ).encode()
    )
    signature = _b64(hmac.new(key.encode(), f"{header}.{payload}".encode(), hashlib.sha256).digest())
    return f"{header}.{payload}.{signature}"


def decode_access_token(token: str) -> str:
    try:
        parts = token.split(".")
        if len(parts) != 3:
            raise ValueError("Invalid JWT segment count")
        header, payload, signature = parts

        header_data = json.loads(_unb64(header))
        if header_data.get("alg") != "HS256" or header_data.get("typ") != "JWT":
            raise ValueError("Unsupported JWT header")

        sig_valid = False
        for key in _accepted_signing_keys():
            expected = _b64(hmac.new(key.encode(), f"{header}.{payload}".encode(), hashlib.sha256).digest())
            if hmac.compare_digest(signature, expected):
                sig_valid = True
                break
        if not sig_valid:
            raise ValueError("Signature mismatch")

        data = json.loads(_unb64(payload))
        if data.get("iss") != settings.jwt_issuer or data.get("aud") != settings.jwt_audience:
            raise ValueError("Invalid issuer or audience")

        exp = int(data["exp"])
        if exp <= int(time.time()):
            raise ValueError("Token expired")

        subject = str(data["sub"]).strip()
        if not subject:
            raise ValueError("Missing subject")
        return subject
    except (ValueError, KeyError, TypeError, json.JSONDecodeError, UnicodeDecodeError, binascii.Error):
        raise HTTPException(status.HTTP_401_UNAUTHORIZED, detail="Invalid or expired token") from None


def generate_csrf_token() -> str:
    return secrets.token_urlsafe(32)


def set_admin_session_cookies(response: Response, token: str, csrf_token: str) -> None:
    is_secure = settings.app_env.lower() == "production"
    max_age = max(60, settings.access_token_expire_minutes * 60)
    response.set_cookie(
        key=SESSION_COOKIE_NAME,
        value=token,
        httponly=True,
        secure=is_secure,
        samesite="lax",
        max_age=max_age,
        path="/",
    )
    response.set_cookie(
        key=CSRF_COOKIE_NAME,
        value=csrf_token,
        httponly=False,
        secure=is_secure,
        samesite="lax",
        max_age=max_age,
        path="/",
    )


def clear_admin_session_cookies(response: Response) -> None:
    response.delete_cookie(key=SESSION_COOKIE_NAME, path="/")
    response.delete_cookie(key=CSRF_COOKIE_NAME, path="/")


def get_client_ip(request: Request | None) -> str:
    if request is None:
        return "unknown"
    forwarded = request.headers.get("x-forwarded-for")
    if forwarded:
        return forwarded.split(",")[0].strip()
    if request.client and request.client.host:
        return request.client.host
    return "unknown"


def record_admin_audit(
    db: Session,
    *,
    action: str,
    admin_email: str | None = None,
    request: Request | None = None,
    target_type: str | None = None,
    target_id: str | None = None,
    details: dict[str, Any] | None = None,
) -> AdminAuditLog:
    entry = AdminAuditLog(
        admin_email=admin_email,
        ip_address=get_client_ip(request),
        action=action,
        target_type=target_type,
        target_id=target_id,
        details=details or {},
    )
    db.add(entry)
    return entry


class LoginRateLimiter:
    """In-memory progressive backoff limiter keyed by client IP + email and IP."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._failures: dict[str, tuple[int, float]] = {}

    def reset(self) -> None:
        with self._lock:
            self._failures.clear()

    def _keys(self, ip: str, email: str) -> tuple[str, str]:
        norm_email = email.strip().lower()
        return f"ip_email:{ip}|{norm_email}", f"ip:{ip}"

    def check_allowed(self, ip: str, email: str, *, now: float | None = None) -> int | None:
        current = now if now is not None else time.monotonic()
        with self._lock:
            for key in self._keys(ip, email):
                entry = self._failures.get(key)
                if entry is not None:
                    _, blocked_until = entry
                    if blocked_until > current:
                        return max(1, int(blocked_until - current + 0.999))
        return None

    def record_failure(self, ip: str, email: str, *, now: float | None = None) -> int | None:
        current = now if now is not None else time.monotonic()
        max_attempts = max(1, int(getattr(settings, "login_rate_limit_max_attempts", 5)))
        base_sec = max(1, int(getattr(settings, "login_rate_limit_base_seconds", 15)))
        max_sec = max(base_sec, int(getattr(settings, "login_rate_limit_max_backoff_seconds", 900)))

        retry_after: int | None = None
        with self._lock:
            for idx, key in enumerate(self._keys(ip, email)):
                threshold = max_attempts if idx == 0 else max_attempts * 2
                prev_count, _ = self._failures.get(key, (0, 0.0))
                new_count = prev_count + 1
                blocked_until = 0.0
                if new_count >= threshold:
                    exponent = min(new_count - threshold, 10)
                    backoff = min(max_sec, base_sec * (2**exponent))
                    blocked_until = current + backoff
                    retry_after = max(retry_after or 0, int(backoff))
                self._failures[key] = (new_count, blocked_until)
        return retry_after

    def record_success(self, ip: str, email: str) -> None:
        with self._lock:
            k1, k2 = self._keys(ip, email)
            self._failures.pop(k1, None)
            self._failures.pop(k2, None)


login_rate_limiter = LoginRateLimiter()

bearer = HTTPBearer(auto_error=False)


def get_current_admin(
    request: Request,
    credentials: HTTPAuthorizationCredentials | None = Depends(bearer),
    db: Session = Depends(get_db),
) -> AdminUser:
    """
    Authenticate admin via either:
    1) Explicit `Authorization: Bearer <jwt>` header (non-browser API clients), OR
    2) HttpOnly `admin_session` cookie (browser admin console) with double-submit CSRF
       validation (`X-CSRF-Token` header matching `csrf_token` cookie) on mutating verbs.
    """
    token: str | None = None
    using_cookie_auth = False

    if credentials and credentials.credentials:
        token = credentials.credentials
    elif SESSION_COOKIE_NAME in request.cookies:
        token = request.cookies.get(SESSION_COOKIE_NAME)
        using_cookie_auth = True

    if not token:
        raise HTTPException(status.HTTP_401_UNAUTHORIZED, detail="Authentication required")

    if using_cookie_auth and request.method.upper() in MUTATING_METHODS:
        cookie_csrf = request.cookies.get(CSRF_COOKIE_NAME) or ""
        header_csrf = request.headers.get(CSRF_HEADER_NAME) or ""
        if not cookie_csrf or not header_csrf or not hmac.compare_digest(cookie_csrf, header_csrf):
            raise HTTPException(status.HTTP_403_FORBIDDEN, detail="CSRF validation failed")

    email = decode_access_token(token)
    admin = db.query(AdminUser).filter(AdminUser.email == email, AdminUser.is_active.is_(True)).first()
    if not admin:
        raise HTTPException(status.HTTP_401_UNAUTHORIZED, detail="Authentication required")
    return admin
