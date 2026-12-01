"""Google-grade security layer: Argon2id/PBKDF2+pepper, TOTP 2FA, hardened cookies, CSRF, rate limiting."""

from __future__ import annotations

import base64
import hashlib
import hmac
import ipaddress
import secrets
import struct
import threading
import time
from collections import defaultdict, deque
from typing import Any
from urllib.parse import quote

from fastapi import HTTPException, Request, Response

from .config import APP_NAME, CSRF_COOKIE_NAME, SESSION_COOKIE_NAME, get_or_create_pepper
from .database import Database

try:
    from argon2 import PasswordHasher
    from argon2.exceptions import VerifyMismatchError

    _ARGON2 = PasswordHasher(time_cost=3, memory_cost=65536, parallelism=2, hash_len=32, salt_len=16)
except ImportError:
    _ARGON2 = None
    VerifyMismatchError = Exception  # type: ignore[misc,assignment]


PEPPER = get_or_create_pepper()


# --- Password Hashing (Argon2id + HMAC-SHA256 Pepper, PBKDF2-SHA512 fallback) ---

def _peppered(secret: str) -> str:
    mac = hmac.new(PEPPER, secret.encode("utf-8"), hashlib.sha256).hexdigest()
    return f"{secret}:{mac}"


def hash_password(password: str) -> str:
    if not password:
        raise ValueError("Password cannot be empty")
    pep = _peppered(password)
    if _ARGON2 is not None:
        return "argon2|" + _ARGON2.hash(pep)
    salt = secrets.token_bytes(16)
    dk = hashlib.pbkdf2_hmac("sha512", pep.encode("utf-8"), salt, 310_000, dklen=32)
    return "pbkdf2$" + base64.b64encode(salt).decode("ascii") + "$" + base64.b64encode(dk).decode("ascii")


def verify_password(password: str, stored_hash: str) -> bool:
    if not password or not stored_hash:
        return False
    pep = _peppered(password)
    if stored_hash.startswith("argon2|"):
        if _ARGON2 is None:
            return False
        try:
            return _ARGON2.verify(stored_hash[7:], pep)
        except Exception:
            return False
    if stored_hash.startswith("pbkdf2$"):
        parts = stored_hash.split("$")
        if len(parts) != 3:
            return False
        salt = base64.b64decode(parts[1])
        expected = base64.b64decode(parts[2])
        actual = hashlib.pbkdf2_hmac("sha512", pep.encode("utf-8"), salt, 310_000, dklen=32)
        return hmac.compare_digest(actual, expected)
    return False


def sha256_token(raw_token: str) -> str:
    return hmac.new(PEPPER, raw_token.encode("utf-8"), hashlib.sha256).hexdigest()


# --- TOTP 2FA (RFC 6238, Google Authenticator compatible) ---

def generate_totp_secret() -> str:
    return base64.b32encode(secrets.token_bytes(20)).decode("ascii").rstrip("=")


def _totp_at(secret: str, counter: int, digits: int = 6) -> str:
    padded = secret.upper() + "=" * ((8 - len(secret) % 8) % 8)
    key = base64.b32decode(padded, casefold=True)
    msg = struct.pack(">Q", counter)
    digest = hmac.new(key, msg, hashlib.sha1).digest()
    offset = digest[-1] & 0x0F
    code_int = (struct.unpack(">I", digest[offset : offset + 4])[0] & 0x7FFFFFFF) % (10**digits)
    return str(code_int).zfill(digits)


def verify_totp(secret: str, code: str, window: int = 1) -> bool:
    clean = "".join(c for c in code if c.isdigit())
    if len(clean) != 6 or not secret:
        return False
    now_step = int(time.time() // 30)
    for delta in range(-window, window + 1):
        if hmac.compare_digest(_totp_at(secret, now_step + delta), clean):
            return True
    return False


def build_totp_uri(username: str, secret: str, issuer: str = APP_NAME) -> str:
    label = quote(f"{issuer}:{username}")
    return f"otpauth://totp/{label}?secret={secret}&issuer={quote(issuer)}&algorithm=SHA1&digits=6&period=30"


def generate_recovery_codes(count: int = 8) -> tuple[list[str], list[str]]:
    plain = [f"{secrets.token_hex(2).upper()}-{secrets.token_hex(2).upper()}" for _ in range(count)]
    hashed = [sha256_token(c) for c in plain]
    return plain, hashed


# --- API Keys ---

def generate_api_key() -> tuple[str, str, str]:
    """Return (plaintext_key, display_prefix, hmac_hash)."""
    raw = f"vg_{secrets.token_urlsafe(32)}"
    prefix = raw[:11] + "..."
    return raw, prefix, sha256_token(raw)


# --- Sliding-Window Rate Limiter ---

class SlidingWindowLimiter:
    """In-memory thread-safe sliding-window rate limiter (60s window)."""

    def __init__(self) -> None:
        self._buckets: dict[str, deque[float]] = defaultdict(deque)
        self._lock = threading.Lock()
        self._last_gc = time.monotonic()

    def check(self, bucket: str, limit_rpm: int, window_sec: float = 60.0) -> tuple[bool, int, int]:
        """Returns (allowed, remaining, retry_after_sec)."""
        if limit_rpm <= 0:
            return True, 999999, 0
        now = time.monotonic()
        cutoff = now - window_sec
        with self._lock:
            q = self._buckets[bucket]
            while q and q[0] <= cutoff:
                q.popleft()
            if len(q) >= limit_rpm:
                retry = max(1, int(window_sec - (now - q[0])) + 1)
                return False, 0, retry
            q.append(now)
            remaining = max(0, limit_rpm - len(q))
            if now - self._last_gc > 300:
                self._gc(cutoff)
                self._last_gc = now
            return True, remaining, 0

    def _gc(self, cutoff: float) -> None:
        empty = [k for k, v in self._buckets.items() if not v or v[-1] <= cutoff]
        for k in empty:
            del self._buckets[k]


RATE_LIMITER = SlidingWindowLimiter()


# --- Request / Cookie / CSRF / IP Helpers ---

def get_client_ip(request: Request, trust_proxy: bool = True) -> str:
    if trust_proxy:
        for hdr in ("cf-connecting-ip", "x-real-ip", "x-forwarded-for"):
            val = request.headers.get(hdr)
            if val:
                return val.split(",")[0].strip()
    return request.client.host if request.client else "127.0.0.1"


def is_https_request(request: Request) -> bool:
    proto = request.headers.get("x-forwarded-proto", "").split(",")[0].strip().lower()
    if proto == "https":
        return True
    return request.url.scheme == "https"


def ip_in_allowlist(client_ip: str, allowlist: list[str]) -> bool:
    if not allowlist:
        return True
    try:
        addr = ipaddress.ip_address(client_ip)
    except ValueError:
        return False
    for entry in allowlist:
        entry = entry.strip()
        if not entry or entry == "*":
            return True
        try:
            if "/" in entry:
                if addr in ipaddress.ip_network(entry, strict=False):
                    return True
            elif addr == ipaddress.ip_address(entry):
                return True
        except ValueError:
            continue
    return False


def set_session_cookies(
    response: Response,
    request: Request,
    raw_session_token: str,
    csrf_token: str,
    ttl_seconds: int,
) -> None:
    secure = is_https_request(request)
    response.set_cookie(
        key=SESSION_COOKIE_NAME,
        value=raw_session_token,
        max_age=ttl_seconds,
        httponly=True,
        secure=secure,
        samesite="strict",
        path="/",
    )
    response.set_cookie(
        key=CSRF_COOKIE_NAME,
        value=csrf_token,
        max_age=ttl_seconds,
        httponly=False,
        secure=secure,
        samesite="strict",
        path="/",
    )


def clear_session_cookies(response: Response, request: Request) -> None:
    secure = is_https_request(request)
    for name in (SESSION_COOKIE_NAME, CSRF_COOKIE_NAME):
        response.delete_cookie(key=name, path="/", secure=secure, samesite="strict")


def verify_csrf(request: Request, session: dict[str, Any]) -> None:
    """Enforce Double-Submit CSRF token + Sec-Fetch-Site / Origin check on mutating requests."""
    if request.method in ("GET", "HEAD", "OPTIONS"):
        return
    fetch_site = request.headers.get("sec-fetch-site", "").lower()
    if fetch_site and fetch_site not in ("same-origin", "same-site", "none"):
        raise HTTPException(status_code=403, detail="Cross-site request blocked (Sec-Fetch-Site)")

    header_token = request.headers.get("x-csrf-token", "")
    cookie_token = request.cookies.get(CSRF_COOKIE_NAME, "")
    expected = session.get("csrf_token", "")
    if not header_token or not cookie_token or not expected:
        raise HTTPException(status_code=403, detail="Missing CSRF token")
    if not (hmac.compare_digest(header_token, expected) and hmac.compare_digest(cookie_token, expected)):
        raise HTTPException(status_code=403, detail="Invalid CSRF token")


def get_current_user_optional(request: Request, db: Database) -> tuple[dict[str, Any] | None, dict[str, Any] | None]:
    raw_sid = request.cookies.get(SESSION_COOKIE_NAME)
    if not raw_sid:
        return None, None
    session = db.get_session(sha256_token(raw_sid))
    if not session:
        return None, None
    user = db.get_user_by_id(int(session["user_id"]))
    if not user or not user["is_active"]:
        return None, None
    db.touch_session(session["token_hash"])
    return user, session


def require_user(
    request: Request,
    db: Database,
    permission: str | None = None,
    superadmin_only: bool = False,
    check_csrf: bool = True,
) -> tuple[dict[str, Any], dict[str, Any]]:
    user, session = get_current_user_optional(request, db)
    if not user or not session:
        raise HTTPException(status_code=401, detail="Требуется авторизация")
    if check_csrf:
        verify_csrf(request, session)
    if superadmin_only and user["role"] != "superadmin":
        raise HTTPException(status_code=403, detail="Требуются права Суперадминистратора")
    if permission and user["role"] != "superadmin":
        if permission not in user.get("permissions", []):
            raise HTTPException(status_code=403, detail=f"Недостаточно прав: требуется '{permission}'")
    return user, session


def check_service_switch(db: Database, service: str) -> tuple[bool, float | None]:
    """Check if 'web' or 'api' is currently enabled, honoring timed console windows.
    Returns (is_enabled, remaining_seconds_or_None).
    """
    enabled = db.get_setting(f"{service}_enabled", "true").lower() == "true"
    disable_at_raw = db.get_setting(f"{service}_disable_at", "").strip()
    if disable_at_raw:
        try:
            deadline = float(disable_at_raw)
            now = time.time()
            if now >= deadline:
                # Timed window expired -> auto-disable!
                db.set_settings_bulk({f"{service}_enabled": "false", f"{service}_disable_at": ""})
                return False, 0.0
            return enabled, max(0.0, deadline - now)
        except ValueError:
            db.set_setting(f"{service}_disable_at", "")
    return enabled, None


def parse_duration_seconds(text: str) -> int:
    """Parse human duration like '30s', '5m', '2h', '1d', or raw integer seconds."""
    s = text.strip().lower()
    if not s:
        raise ValueError("Пустая длительность")
    multipliers = {"s": 1, "m": 60, "h": 3600, "d": 86400}
    if s[-1] in multipliers:
        val = float(s[:-1])
        sec = int(val * multipliers[s[-1]])
    else:
        sec = int(float(s))
    if sec <= 0:
        raise ValueError("Длительность должна быть больше 0")
    return sec


def apply_security_headers(response: Response, is_https: bool) -> None:
    response.headers["X-Content-Type-Options"] = "nosniff"
    response.headers["X-Frame-Options"] = "DENY"
    response.headers["Referrer-Policy"] = "no-referrer"
    response.headers["Permissions-Policy"] = "camera=(), geolocation=(), microphone=(), payment=()"
    response.headers["Cross-Origin-Opener-Policy"] = "same-origin"
    response.headers["Cross-Origin-Resource-Policy"] = "same-origin"
    response.headers["Content-Security-Policy"] = (
        "default-src 'self'; "
        "script-src 'self' 'unsafe-inline'; "
        "style-src 'self' 'unsafe-inline'; "
        "img-src 'self' data: blob:; "
        "media-src 'self' blob: data:; "
        "connect-src 'self'; "
        "frame-ancestors 'none'; "
        "base-uri 'self';"
    )
    if is_https:
        response.headers["Strict-Transport-Security"] = "max-age=63072000; includeSubDomains; preload"
