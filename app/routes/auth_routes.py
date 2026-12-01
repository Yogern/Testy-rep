"""Authentication, 2FA (TOTP), and active session management routes."""

from __future__ import annotations

import secrets
import time
from typing import Any

from fastapi import APIRouter, HTTPException, Request, Response
from pydantic import BaseModel, Field

from ..database import Database
from ..security import (
    RATE_LIMITER,
    build_totp_uri,
    check_service_switch,
    clear_session_cookies,
    generate_recovery_codes,
    generate_totp_secret,
    get_client_ip,
    get_current_user_optional,
    hash_password,
    require_user,
    set_session_cookies,
    sha256_token,
    verify_password,
    verify_totp,
)

router = APIRouter(prefix="/auth", tags=["auth"])


class LoginPayload(BaseModel):
    username: str = Field(..., min_length=1, max_length=64)
    password: str = Field(..., min_length=1, max_length=256)
    totp_code: str = Field(default="", max_length=32)


class TotpVerifyPayload(BaseModel):
    code: str = Field(..., min_length=6, max_length=32)


class TotpDisablePayload(BaseModel):
    password: str = Field(..., min_length=1, max_length=256)
    code: str = Field(..., min_length=6, max_length=32)


class PasswordChangePayload(BaseModel):
    current_password: str = Field(..., min_length=1, max_length=256)
    new_password: str = Field(..., min_length=8, max_length=256)


def _db(request: Request) -> Database:
    return request.app.state.db


@router.get("/status")
async def auth_status(request: Request) -> dict[str, Any]:
    db = _db(request)
    web_on, web_rem = check_service_switch(db, "web")
    api_on, api_rem = check_service_switch(db, "api")
    user, session = get_current_user_optional(request, db)
    return {
        "site_title": db.get_setting("site_title", "VoxGlass TTS"),
        "web_enabled": web_on,
        "web_remaining_sec": round(web_rem, 1) if web_rem is not None else None,
        "api_enabled": api_on,
        "api_remaining_sec": round(api_rem, 1) if api_rem is not None else None,
        "web_access_mode": db.get_setting("web_access_mode", "auth_required"),
        "api_prefix": db.get_setting("api_prefix", "/api/v1"),
        "has_superadmin": db.count_superadmins() > 0,
        "authenticated": user is not None,
        "user": (
            {
                "id": user["id"],
                "username": user["username"],
                "role": user["role"],
                "permissions": user["permissions"],
                "totp_enabled": user["totp_enabled"],
                "csrf_token": session["csrf_token"] if session else "",
            }
            if user
            else None
        ),
    }


@router.post("/login")
async def login(payload: LoginPayload, request: Request, response: Response) -> dict[str, Any]:
    db = _db(request)
    trust_proxy = db.get_setting("trust_proxy_headers", "true").lower() == "true"
    ip = get_client_ip(request, trust_proxy=trust_proxy)
    ua = request.headers.get("user-agent", "")

    allowed, _, retry = RATE_LIMITER.check(f"login:{ip}", limit_rpm=15)
    if not allowed:
        raise HTTPException(status_code=429, detail=f"Слишком много попыток входа. Повторите через {retry} сек.")

    user = db.get_user_by_username(payload.username.strip())
    now = time.time()
    if user and float(user.get("locked_until", 0)) > now:
        wait = int(float(user["locked_until"]) - now) + 1
        db.log_audit(payload.username, "auth.login_locked", ip_address=ip, user_agent=ua, status="blocked")
        raise HTTPException(status_code=423, detail=f"Аккаунт временно заблокирован. Подождите {wait} сек.")

    if not user or not user["is_active"] or not verify_password(payload.password, user["password_hash"]):
        if user:
            fails = int(user.get("failed_attempts", 0)) + 1
            lock_until = 0.0
            if fails >= 5:
                lock_sec = min(900, 30 * (2 ** (fails - 5)))
                lock_until = now + lock_sec
            db.update_user(user["id"], failed_attempts=fails, locked_until=lock_until)
        db.log_audit(payload.username, "auth.login_failed", ip_address=ip, user_agent=ua, status="denied")
        raise HTTPException(status_code=401, detail="Неверный логин или пароль")

    # Check 2FA if enabled
    if user["totp_enabled"]:
        code = payload.totp_code.strip()
        if not code:
            return {"status": "2fa_required", "message": "Введите 6-значный код Google Authenticator или резервный код."}
        totp_ok = verify_totp(user.get("totp_secret") or "", code)
        if not totp_ok:
            # Check one-time recovery codes
            code_hash = sha256_token(code.upper())
            rec_codes: list[str] = list(user.get("recovery_codes") or [])
            if code_hash in rec_codes:
                rec_codes.remove(code_hash)
                db.update_user(user["id"], recovery_codes=rec_codes)
                totp_ok = True
        if not totp_ok:
            db.log_audit(user["username"], "auth.2fa_failed", ip_address=ip, user_agent=ua, status="denied")
            raise HTTPException(status_code=401, detail="Неверный код двухфакторной аутентификации")

    # Reset brute-force counters & create fresh 256-bit opaque session
    db.update_user(user["id"], failed_attempts=0, locked_until=0.0, last_login_at=now)
    ttl_hours = max(1, int(db.get_setting("session_ttl_hours", "24") or 24))
    ttl_sec = ttl_hours * 3600
    raw_sid = secrets.token_urlsafe(32)
    csrf_token = secrets.token_urlsafe(24)
    db.create_session(sha256_token(raw_sid), user["id"], csrf_token, ip, ua, ttl_sec)
    set_session_cookies(response, request, raw_sid, csrf_token, ttl_sec)
    db.log_audit(user["username"], "auth.login", ip_address=ip, user_agent=ua, status="ok")

    return {
        "status": "ok",
        "user": {
            "id": user["id"],
            "username": user["username"],
            "role": user["role"],
            "permissions": user["permissions"],
            "totp_enabled": user["totp_enabled"],
            "csrf_token": csrf_token,
        },
    }


@router.post("/logout")
async def logout(request: Request, response: Response) -> dict[str, Any]:
    db = _db(request)
    user, session = get_current_user_optional(request, db)
    if session:
        db.delete_session(session["token_hash"])
    clear_session_cookies(response, request)
    if user:
        db.log_audit(user["username"], "auth.logout", ip_address=get_client_ip(request))
    return {"status": "ok"}


@router.get("/sessions")
async def list_sessions(request: Request) -> dict[str, Any]:
    db = _db(request)
    user, current_session = require_user(request, db, check_csrf=False)
    sessions = db.list_user_sessions(user["id"])
    return {
        "sessions": [
            {
                "id": s["token_hash"][:16],
                "ip_address": s["ip_address"],
                "user_agent": s["user_agent"],
                "created_at": s["created_at"],
                "last_seen_at": s["last_seen_at"],
                "expires_at": s["expires_at"],
                "is_current": s["token_hash"] == current_session["token_hash"],
            }
            for s in sessions
        ]
    }


@router.post("/sessions/revoke-others")
async def revoke_other_sessions(request: Request) -> dict[str, Any]:
    db = _db(request)
    user, current_session = require_user(request, db)
    removed = db.delete_user_sessions(user["id"], keep_hash=current_session["token_hash"])
    db.log_audit(user["username"], "auth.sessions_revoked", details={"count": removed})
    return {"status": "ok", "revoked": removed}


@router.post("/2fa/setup")
async def setup_2fa(request: Request) -> dict[str, Any]:
    db = _db(request)
    user, _ = require_user(request, db)
    secret = generate_totp_secret()
    plain_codes, hashed_codes = generate_recovery_codes(8)
    db.update_user(user["id"], totp_secret=secret, totp_enabled=False, recovery_codes=hashed_codes)
    uri = build_totp_uri(user["username"], secret)
    return {
        "secret": secret,
        "otpauth_uri": uri,
        "recovery_codes": plain_codes,
    }


@router.post("/2fa/enable")
async def enable_2fa(payload: TotpVerifyPayload, request: Request) -> dict[str, Any]:
    db = _db(request)
    user, _ = require_user(request, db)
    secret = user.get("totp_secret") or ""
    if not secret:
        raise HTTPException(status_code=400, detail="Сначала запустите настройку 2FA")
    if not verify_totp(secret, payload.code):
        raise HTTPException(status_code=400, detail="Неверный 6-значный код")
    db.update_user(user["id"], totp_enabled=True)
    db.log_audit(user["username"], "auth.2fa_enabled", ip_address=get_client_ip(request))
    return {"status": "ok", "totp_enabled": True}


@router.post("/2fa/disable")
async def disable_2fa(payload: TotpDisablePayload, request: Request) -> dict[str, Any]:
    db = _db(request)
    user, _ = require_user(request, db)
    if not verify_password(payload.password, user["password_hash"]):
        raise HTTPException(status_code=401, detail="Неверный текущий пароль")
    if not verify_totp(user.get("totp_secret") or "", payload.code):
        raise HTTPException(status_code=401, detail="Неверный 6-значный код")
    db.update_user(user["id"], totp_secret=None, totp_enabled=False, recovery_codes=[])
    db.log_audit(user["username"], "auth.2fa_disabled", ip_address=get_client_ip(request))
    return {"status": "ok", "totp_enabled": False}


@router.post("/password")
async def change_password(payload: PasswordChangePayload, request: Request) -> dict[str, Any]:
    db = _db(request)
    user, current_session = require_user(request, db)
    if not verify_password(payload.current_password, user["password_hash"]):
        raise HTTPException(status_code=401, detail="Неверный текущий пароль")
    db.update_user(user["id"], password_hash=hash_password(payload.new_password))
    db.delete_user_sessions(user["id"], keep_hash=current_session["token_hash"])
    db.log_audit(user["username"], "auth.password_changed", ip_address=get_client_ip(request))
    return {"status": "ok"}
