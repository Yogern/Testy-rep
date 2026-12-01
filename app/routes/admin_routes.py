"""Full-featured RBAC Admin Panel API routes with Real-Time SSE notifications."""

from __future__ import annotations

import asyncio
import shutil
import time
from typing import Any

from fastapi import APIRouter, HTTPException, Request
from pydantic import BaseModel, Field

from ..config import ALL_PERMISSIONS, DATA_DIR
from ..database import Database
from ..events import EVENTS, TELEMETRY
from ..security import (
    check_service_switch,
    generate_api_key,
    get_client_ip,
    hash_password,
    require_user,
)
from ..tts.manager import TTSManager

router = APIRouter(prefix="/admin/api", tags=["admin"])

CONSOLE_ONLY_SETTINGS = {"web_enabled", "web_disable_at", "api_enabled", "api_disable_at"}


class SettingsUpdatePayload(BaseModel):
    settings: dict[str, Any]


class AdminCreatePayload(BaseModel):
    username: str = Field(..., min_length=2, max_length=64)
    password: str = Field(..., min_length=8, max_length=256)
    permissions: list[str] = Field(default_factory=lambda: ["tts.use"])


class AdminUpdatePayload(BaseModel):
    password: str | None = Field(default=None, min_length=8, max_length=256)
    permissions: list[str] | None = None
    is_active: bool | None = None
    reset_2fa: bool = False


class ApiKeyCreatePayload(BaseModel):
    name: str = Field(..., min_length=1, max_length=100)
    password: str | None = Field(default=None, max_length=256)
    rate_limit_rpm: int = Field(default=60, ge=0, le=100000)
    daily_char_limit: int = Field(default=0, ge=0, le=100_000_000)
    allowed_engines: list[str] = Field(default_factory=lambda: ["*"])
    ip_allowlist: list[str] = Field(default_factory=list)
    expires_in_days: int | None = Field(default=None, ge=1, le=3650)


class ApiKeyUpdatePayload(BaseModel):
    name: str | None = Field(default=None, min_length=1, max_length=100)
    password: str | None = None
    clear_password: bool = False
    is_active: bool | None = None
    rate_limit_rpm: int | None = Field(default=None, ge=0, le=100000)
    daily_char_limit: int | None = Field(default=None, ge=0, le=100_000_000)
    allowed_engines: list[str] | None = None
    ip_allowlist: list[str] | None = None


class CustomRoutePayload(BaseModel):
    name: str = Field(..., min_length=1, max_length=100)
    path: str = Field(..., min_length=2, max_length=200)
    enabled: bool = True
    auth_mode: str = Field(default="none")
    password: str | None = None
    clear_password: bool = False
    api_key_id: int | None = None
    default_engine: str = "edge"
    default_voice: str = "ru-RU-SvetlanaNeural"
    default_speed: float = Field(default=1.0, ge=0.01, le=10.0)
    default_pitch: float = Field(default=0.0, ge=-24.0, le=24.0)
    default_volume: float = Field(default=1.0, ge=0.0, le=3.0)
    default_format: str = "mp3"
    allow_overrides: bool = True
    allowed_methods: list[str] = Field(default_factory=lambda: ["GET", "POST"])
    rate_limit_rpm: int = Field(default=60, ge=0, le=100000)
    max_text_length: int = Field(default=5000, ge=1, le=50000)


class BanPayload(BaseModel):
    ip: str = Field(..., min_length=3, max_length=64)
    reason: str = Field(default="", max_length=256)
    duration_minutes: int | None = Field(default=None, ge=1, le=525600)


class ModelActionPayload(BaseModel):
    model_id: str = Field(..., min_length=1, max_length=512)


def _dump_model(model: BaseModel, exclude: set[str] | None = None) -> dict[str, Any]:
    if hasattr(model, "model_dump"):
        return model.model_dump(exclude=exclude) if exclude else model.model_dump()
    return model.dict(exclude=exclude) if exclude else model.dict()


def _db(request: Request) -> Database:
    return request.app.state.db


def _tts(request: Request) -> TTSManager:
    return request.app.state.tts_manager


@router.get("/stats")
async def admin_stats(request: Request) -> dict[str, Any]:
    db = _db(request)
    require_user(request, db, check_csrf=False)
    tts = _tts(request)
    web_on, web_rem = check_service_switch(db, "web")
    api_on, api_rem = check_service_switch(db, "api")
    disk = shutil.disk_usage(DATA_DIR)
    keys = db.list_api_keys()
    routes = db.list_custom_routes()
    tel = TELEMETRY.sample()
    return {
        "web_enabled": web_on,
        "web_remaining_sec": round(web_rem, 1) if web_rem is not None else None,
        "api_enabled": api_on,
        "api_remaining_sec": round(api_rem, 1) if api_rem is not None else None,
        "web_access_mode": db.get_setting("web_access_mode", "auth_required"),
        "api_prefix": db.get_setting("api_prefix", "/api/v1"),
        "users_count": len(db.list_users()),
        "api_keys_count": len(keys),
        "api_total_requests": sum(int(k.get("total_requests", 0)) for k in keys),
        "custom_routes_count": len(routes),
        "custom_routes_hits": sum(int(r.get("total_requests", 0)) for r in routes),
        "loaded_ram_models": tts.cache.loaded_keys,
        "audio_cache": tts.audio_cache.stats(),
        "cpu_percent": tel["cpu_percent"],
        "ram_rss_mb": tel["ram_rss_mb"],
        "disk_free_mb": round(disk.free / (1024 * 1024), 1),
        "disk_total_mb": round(disk.total / (1024 * 1024), 1),
        "all_permissions": ALL_PERMISSIONS,
    }


@router.post("/cache/clear")
async def clear_audio_cache(request: Request) -> dict[str, Any]:
    db = _db(request)
    actor, _ = require_user(request, db, permission="settings.manage")
    removed = _tts(request).audio_cache.clear()
    db.log_audit(actor["username"], "cache.clear", details={"removed": removed})
    EVENTS.publish("stats_updated", {"cache_cleared": removed})
    return {"status": "ok", "removed": removed}


@router.get("/settings")
async def get_settings(request: Request) -> dict[str, Any]:
    db = _db(request)
    require_user(request, db, permission="settings.manage", check_csrf=False)
    return {"settings": db.get_all_settings(), "console_only": sorted(CONSOLE_ONLY_SETTINGS)}


@router.put("/settings")
async def update_settings(payload: SettingsUpdatePayload, request: Request) -> dict[str, Any]:
    db = _db(request)
    user, _ = require_user(request, db, permission="settings.manage")
    filtered: dict[str, Any] = {}
    for k, v in payload.settings.items():
        if k in CONSOLE_ONLY_SETTINGS:
            raise HTTPException(status_code=403, detail=f"Параметр '{k}' управляется ТОЛЬКО через консоль Wispbyte!")
        if k == "web_access_mode" and user["role"] != "superadmin":
            raise HTTPException(status_code=403, detail="Режим доступа (public/auth) может менять только Суперадмин")
        if k == "api_prefix":
            clean = "/" + str(v).strip().lstrip("/").rstrip("/")
            if clean in ("/", "/admin", "/auth", "/internal", "/static", "/events", "/studio", "/api", "/account"):
                raise HTTPException(status_code=400, detail="Зарезервированный системный путь для api_prefix")
            v = clean
        filtered[k] = v

    db.set_settings_bulk(filtered)
    _tts(request).refresh_cache_policy()
    db.log_audit(user["username"], "settings.update", ip_address=get_client_ip(request), details={"keys": list(filtered)})
    EVENTS.publish("settings_updated", {"keys": list(filtered)})
    return {"status": "ok", "settings": db.get_all_settings()}


@router.get("/users")
async def list_users(request: Request) -> dict[str, Any]:
    db = _db(request)
    require_user(request, db, permission="admins.manage", check_csrf=False)
    users = db.list_users()
    return {
        "users": [
            {
                "id": u["id"],
                "username": u["username"],
                "role": u["role"],
                "permissions": u["permissions"],
                "is_active": u["is_active"],
                "totp_enabled": u["totp_enabled"],
                "created_by": u["created_by"],
                "created_at": u["created_at"],
                "last_login_at": u["last_login_at"],
            }
            for u in users
        ]
    }


@router.post("/users")
async def create_admin(payload: AdminCreatePayload, request: Request) -> dict[str, Any]:
    db = _db(request)
    actor, _ = require_user(request, db, permission="admins.manage")
    if db.get_user_by_username(payload.username.strip()):
        raise HTTPException(status_code=409, detail="Пользователь с таким логином уже существует")
    perms = [p for p in payload.permissions if p in ALL_PERMISSIONS]
    created = db.create_user(
        username=payload.username.strip(),
        password_hash=hash_password(payload.password),
        role="admin",
        permissions=perms,
        created_by=actor["username"],
    )
    db.log_audit(actor["username"], "admin.create", target=created["username"], ip_address=get_client_ip(request))
    EVENTS.publish("users_updated", {})
    return {"status": "ok", "user": {"id": created["id"], "username": created["username"], "role": created["role"], "permissions": created["permissions"]}}


@router.put("/users/{user_id}")
async def update_admin(user_id: int, payload: AdminUpdatePayload, request: Request) -> dict[str, Any]:
    db = _db(request)
    actor, _ = require_user(request, db, permission="admins.manage")
    target = db.get_user_by_id(user_id)
    if not target:
        raise HTTPException(status_code=404, detail="Пользователь не найден")
    if target["role"] == "superadmin":
        raise HTTPException(status_code=403, detail="Управлять Суперадминистратором можно только через консоль Wispbyte!")

    updates: dict[str, Any] = {}
    if payload.password:
        updates["password_hash"] = hash_password(payload.password)
        db.delete_user_sessions(user_id)
    if payload.permissions is not None:
        updates["permissions"] = [p for p in payload.permissions if p in ALL_PERMISSIONS]
    if payload.is_active is not None:
        updates["is_active"] = payload.is_active
        if not payload.is_active:
            db.delete_user_sessions(user_id)
    if payload.reset_2fa:
        updates["totp_secret"] = None
        updates["totp_enabled"] = False
        updates["recovery_codes"] = []

    db.update_user(user_id, **updates)
    db.log_audit(actor["username"], "admin.update", target=target["username"], ip_address=get_client_ip(request))
    EVENTS.publish("users_updated", {})
    return {"status": "ok"}


@router.delete("/users/{user_id}")
async def delete_admin(user_id: int, request: Request) -> dict[str, Any]:
    db = _db(request)
    actor, _ = require_user(request, db, permission="admins.manage")
    target = db.get_user_by_id(user_id)
    if not target:
        raise HTTPException(status_code=404, detail="Пользователь не найден")
    if target["role"] == "superadmin":
        raise HTTPException(status_code=403, detail="Удалить Суперадминистратора можно только через консоль Wispbyte!")
    db.delete_user(user_id)
    db.log_audit(actor["username"], "admin.delete", target=target["username"], ip_address=get_client_ip(request))
    EVENTS.publish("users_updated", {})
    return {"status": "ok"}


@router.get("/keys")
async def list_keys(request: Request) -> dict[str, Any]:
    db = _db(request)
    require_user(request, db, permission="keys.manage", check_csrf=False)
    keys = db.list_api_keys()
    for k in keys:
        k.pop("key_hash", None)
        k.pop("password_hash", None)
    return {"keys": keys}


@router.post("/keys")
async def create_key(payload: ApiKeyCreatePayload, request: Request) -> dict[str, Any]:
    db = _db(request)
    actor, _ = require_user(request, db, permission="keys.manage")
    raw, prefix, khash = generate_api_key()
    exp = (time.time() + payload.expires_in_days * 86400) if payload.expires_in_days else None
    pwd_hash = hash_password(payload.password) if payload.password else None
    rec = db.create_api_key(
        name=payload.name,
        key_prefix=prefix,
        key_hash=khash,
        password_hash=pwd_hash,
        rate_limit_rpm=payload.rate_limit_rpm,
        daily_char_limit=payload.daily_char_limit,
        allowed_engines=payload.allowed_engines or ["*"],
        ip_allowlist=payload.ip_allowlist,
        expires_at=exp,
        created_by=actor["username"],
    )
    rec.pop("key_hash", None)
    rec.pop("password_hash", None)
    db.log_audit(actor["username"], "apikey.create", target=payload.name, ip_address=get_client_ip(request))
    EVENTS.publish("keys_updated", {})
    return {"status": "ok", "plaintext_key": raw, "key": rec}


@router.put("/keys/{key_id}")
async def update_key(key_id: int, payload: ApiKeyUpdatePayload, request: Request) -> dict[str, Any]:
    db = _db(request)
    actor, _ = require_user(request, db, permission="keys.manage")
    if not db.get_api_key_by_id(key_id):
        raise HTTPException(status_code=404, detail="API ключ не найден")
    updates: dict[str, Any] = {}
    if payload.name is not None:
        updates["name"] = payload.name
    if payload.clear_password:
        updates["password_hash"] = None
    elif payload.password:
        updates["password_hash"] = hash_password(payload.password)
    if payload.is_active is not None:
        updates["is_active"] = payload.is_active
    if payload.rate_limit_rpm is not None:
        updates["rate_limit_rpm"] = payload.rate_limit_rpm
    if payload.daily_char_limit is not None:
        updates["daily_char_limit"] = payload.daily_char_limit
    if payload.allowed_engines is not None:
        updates["allowed_engines"] = payload.allowed_engines
    if payload.ip_allowlist is not None:
        updates["ip_allowlist"] = payload.ip_allowlist
    db.update_api_key(key_id, **updates)
    db.log_audit(actor["username"], "apikey.update", target=str(key_id), ip_address=get_client_ip(request))
    EVENTS.publish("keys_updated", {})
    return {"status": "ok"}


@router.delete("/keys/{key_id}")
async def delete_key(key_id: int, request: Request) -> dict[str, Any]:
    db = _db(request)
    actor, _ = require_user(request, db, permission="keys.manage")
    if not db.delete_api_key(key_id):
        raise HTTPException(status_code=404, detail="API ключ не найден")
    db.log_audit(actor["username"], "apikey.delete", target=str(key_id), ip_address=get_client_ip(request))
    EVENTS.publish("keys_updated", {})
    return {"status": "ok"}


RESERVED_PREFIXES = ("/admin", "/auth", "/internal", "/static", "/health", "/events", "/studio", "/api", "/account")


def _validate_custom_path(path: str) -> str:
    norm = Database.normalize_route_path(path)
    if norm == "/" or any(norm == p or norm.startswith(p + "/") for p in RESERVED_PREFIXES):
        raise HTTPException(status_code=400, detail=f"Путь '{norm}' зарезервирован системой.")
    return norm


@router.get("/routes")
async def list_routes(request: Request) -> dict[str, Any]:
    db = _db(request)
    require_user(request, db, permission="routes.manage", check_csrf=False)
    routes = db.list_custom_routes()
    for r in routes:
        r.pop("password_hash", None)
    return {"routes": routes}


@router.post("/routes")
async def create_route(payload: CustomRoutePayload, request: Request) -> dict[str, Any]:
    db = _db(request)
    actor, _ = require_user(request, db, permission="routes.manage")
    norm_path = _validate_custom_path(payload.path)
    if db.get_custom_route_by_path(norm_path):
        raise HTTPException(status_code=409, detail=f"Маршрут '{norm_path}' уже существует")
    if payload.auth_mode not in ("none", "password", "key", "key_password"):
        raise HTTPException(status_code=400, detail="auth_mode должен быть: none, password, key или key_password")
    data = _dump_model(payload)
    data["path"] = norm_path
    data["password_hash"] = hash_password(payload.password) if payload.password else None
    data["created_by"] = actor["username"]
    rec = db.create_custom_route(data)
    rec.pop("password_hash", None)
    db.log_audit(actor["username"], "route.create", target=norm_path, ip_address=get_client_ip(request))
    EVENTS.publish("routes_updated", {})
    return {"status": "ok", "route": rec}


@router.put("/routes/{route_id}")
async def update_route(route_id: int, payload: CustomRoutePayload, request: Request) -> dict[str, Any]:
    db = _db(request)
    actor, _ = require_user(request, db, permission="routes.manage")
    existing = db.get_custom_route_by_id(route_id)
    if not existing:
        raise HTTPException(status_code=404, detail="Маршрут не найден")
    norm_path = _validate_custom_path(payload.path)
    conflict = db.get_custom_route_by_path(norm_path)
    if conflict and conflict["id"] != route_id:
        raise HTTPException(status_code=409, detail=f"Путь '{norm_path}' уже занят другим маршрутом")

    updates = _dump_model(payload, {"password", "clear_password"})
    updates["path"] = norm_path
    if payload.clear_password:
        updates["password_hash"] = None
    elif payload.password:
        updates["password_hash"] = hash_password(payload.password)
    rec = db.update_custom_route(route_id, **updates)
    if rec:
        rec.pop("password_hash", None)
    db.log_audit(actor["username"], "route.update", target=norm_path, ip_address=get_client_ip(request))
    EVENTS.publish("routes_updated", {})
    return {"status": "ok", "route": rec}


@router.delete("/routes/{route_id}")
async def delete_route(route_id: int, request: Request) -> dict[str, Any]:
    db = _db(request)
    actor, _ = require_user(request, db, permission="routes.manage")
    if not db.delete_custom_route(route_id):
        raise HTTPException(status_code=404, detail="Маршрут не найден")
    db.log_audit(actor["username"], "route.delete", target=str(route_id), ip_address=get_client_ip(request))
    EVENTS.publish("routes_updated", {})
    return {"status": "ok"}


@router.get("/engines")
async def admin_engines(request: Request) -> dict[str, Any]:
    db = _db(request)
    require_user(request, db, permission="engines.manage", check_csrf=False)
    return {"engines": _tts(request).get_engines_status(), "loaded_ram": _tts(request).cache.loaded_keys}


@router.post("/engines/{engine_id}/install")
async def install_engine(engine_id: str, request: Request, reinstall: bool = False) -> dict[str, Any]:
    db = _db(request)
    actor, _ = require_user(request, db, permission="engines.manage")
    res = await asyncio.to_thread(_tts(request).install_engine_package, engine_id, reinstall)
    db.log_audit(actor["username"], "engine.reinstall" if reinstall else "engine.install", target=engine_id, ip_address=get_client_ip(request), details=res)
    if not res.get("ok"):
        raise HTTPException(status_code=500, detail=res.get("message", "Ошибка установки"))
    return res


@router.post("/engines/{engine_id}/uninstall")
async def uninstall_engine(engine_id: str, request: Request) -> dict[str, Any]:
    db = _db(request)
    actor, _ = require_user(request, db, permission="engines.manage")
    res = await asyncio.to_thread(_tts(request).uninstall_engine, engine_id, True)
    db.log_audit(actor["username"], "engine.uninstall", target=engine_id, ip_address=get_client_ip(request), details=res)
    return res


@router.post("/engines/{engine_id}/models/download")
async def download_engine_model(engine_id: str, payload: ModelActionPayload, request: Request) -> dict[str, Any]:
    db = _db(request)
    actor, _ = require_user(request, db, permission="engines.manage")
    res = await asyncio.to_thread(_tts(request).download_model, engine_id, payload.model_id)
    db.log_audit(actor["username"], "engine.model_download", target=f"{engine_id}:{payload.model_id}", details=res)
    if not res.get("ok"):
        raise HTTPException(status_code=500, detail=res.get("message", "Ошибка загрузки модели"))
    return res


@router.post("/engines/{engine_id}/models/remove")
async def remove_engine_model(engine_id: str, payload: ModelActionPayload, request: Request) -> dict[str, Any]:
    db = _db(request)
    actor, _ = require_user(request, db, permission="engines.manage")
    res = await asyncio.to_thread(_tts(request).remove_model, engine_id, payload.model_id)
    db.log_audit(actor["username"], "engine.model_remove", target=f"{engine_id}:{payload.model_id}", details=res)
    return res


@router.post("/engines/unload-ram")
async def unload_ram(request: Request) -> dict[str, Any]:
    db = _db(request)
    actor, _ = require_user(request, db, permission="engines.manage")
    n = _tts(request).unload_ram_cache()
    db.log_audit(actor["username"], "engine.unload_ram", details={"evicted": n})
    return {"status": "ok", "evicted": n}


@router.get("/bans")
async def list_bans(request: Request) -> dict[str, Any]:
    db = _db(request)
    require_user(request, db, permission="security.manage", check_csrf=False)
    return {"bans": db.list_ip_bans()}


@router.post("/bans")
async def create_ban(payload: BanPayload, request: Request) -> dict[str, Any]:
    db = _db(request)
    actor, _ = require_user(request, db, permission="security.manage")
    dur = (payload.duration_minutes * 60) if payload.duration_minutes else None
    db.ban_ip(payload.ip, reason=payload.reason, banned_by=actor["username"], duration_sec=dur)
    db.log_audit(actor["username"], "ip.ban", target=payload.ip, ip_address=get_client_ip(request))
    EVENTS.publish("security_updated", {})
    return {"status": "ok"}


@router.delete("/bans/{ip:path}")
async def delete_ban(ip: str, request: Request) -> dict[str, Any]:
    db = _db(request)
    actor, _ = require_user(request, db, permission="security.manage")
    db.unban_ip(ip)
    db.log_audit(actor["username"], "ip.unban", target=ip, ip_address=get_client_ip(request))
    EVENTS.publish("security_updated", {})
    return {"status": "ok"}


@router.get("/audit")
async def get_audit(request: Request, limit: int = 100, offset: int = 0) -> dict[str, Any]:
    db = _db(request)
    require_user(request, db, permission="audit.view", check_csrf=False)
    return {"logs": db.list_audit_logs(limit=limit, offset=offset)}
