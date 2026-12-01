"""FastAPI application factory: Pure ASGI security middleware (non-blocking SSE), strict auth gating, CORS, SPA URLs."""

from __future__ import annotations

import json
from typing import Any

from fastapi import FastAPI, HTTPException, Request, Response
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse, StreamingResponse
from fastapi.staticfiles import StaticFiles
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from .audio_dsp import MIME_TYPES, clamp
from .config import APP_NAME, APP_VERSION, STATIC_DIR
from .database import Database
from .events import EVENTS, TELEMETRY
from .routes import admin_routes, auth_routes, tts_routes
from .security import (
    RATE_LIMITER,
    check_service_switch,
    get_client_ip,
    get_current_user_optional,
    is_https_request,
    verify_password,
)
from .tts.base import SynthesisParams
from .tts.manager import TTSManager

SPA_UI_PATHS = {
    "/",
    "/studio",
    "/api",
    "/account",
    "/admin",
    "/admin/overview",
    "/admin/engines",
    "/admin/routes",
    "/admin/keys",
    "/admin/settings",
    "/admin/users",
    "/admin/security",
}


def _parse_float(val: Any, default: float) -> float:
    try:
        return float(val) if val is not None and val != "" else default
    except (TypeError, ValueError):
        return default


def _parse_int(val: Any, default: int | None) -> int | None:
    try:
        return int(val) if val is not None and val != "" else default
    except (TypeError, ValueError):
        return default


def _build_security_headers(is_https: bool, is_api: bool, cors_origin: str | None) -> list[tuple[bytes, bytes]]:
    hdrs: list[tuple[bytes, bytes]] = [
        (b"x-content-type-options", b"nosniff"),
        (b"x-frame-options", b"DENY"),
        (b"referrer-policy", b"no-referrer"),
        (b"permissions-policy", b"camera=(), geolocation=(), microphone=(), payment=()"),
        (b"cross-origin-opener-policy", b"same-origin"),
        (b"cross-origin-resource-policy", b"cross-origin" if is_api else b"same-origin"),
        (
            b"content-security-policy",
            (
                b"default-src 'self'; "
                b"script-src 'self' 'unsafe-inline'; "
                b"style-src 'self' 'unsafe-inline'; "
                b"img-src 'self' data: blob:; "
                b"media-src 'self' blob: data:; "
                b"connect-src 'self'; "
                b"frame-ancestors 'none'; "
                b"base-uri 'self';"
            ),
        ),
    ]
    if is_https:
        hdrs.append((b"strict-transport-security", b"max-age=63072000; includeSubDomains; preload"))
    if is_api and cors_origin:
        hdrs.append((b"access-control-allow-origin", cors_origin.encode("utf-8")))
        hdrs.append((b"access-control-allow-methods", b"GET, POST, OPTIONS"))
        hdrs.append((b"access-control-allow-headers", b"Authorization, Content-Type, X-API-Key, X-API-Password"))
        hdrs.append(
            (
                b"access-control-expose-headers",
                b"X-VoxGlass-Engine, X-VoxGlass-Voice, X-VoxGlass-Speed, X-VoxGlass-Time-Ms, X-VoxGlass-Cache",
            )
        )
    return hdrs


class PureASGISecurityMiddleware:
    """Zero-buffering pure ASGI middleware: never blocks StreamingResponse/SSE, ultra-low CPU."""

    def __init__(self, app: ASGIApp, db: Database) -> None:
        self.app = app
        self.db = db

    def _resolve_cors(self, req_origin: str) -> str | None:
        allowed = self.db.get_setting("cors_allowed_origins", "*").strip()
        if not allowed:
            return None
        if allowed == "*":
            return "*"
        if req_origin and req_origin in [o.strip() for o in allowed.split(",") if o.strip()]:
            return req_origin
        return None

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        request = Request(scope, receive=receive)
        path = request.url.path
        trust_proxy = self.db.get_setting("trust_proxy_headers", "true").lower() == "true"
        ip = get_client_ip(request, trust_proxy=trust_proxy)
        is_https = is_https_request(request)
        is_web_path = path in SPA_UI_PATHS or path.startswith(("/admin/", "/auth/", "/internal/", "/events/"))
        is_static = path.startswith("/static/")
        is_api = not is_web_path and not is_static
        cors_origin = self._resolve_cors(request.headers.get("origin", "")) if is_api else None

        # 0. CORS preflight
        if request.method == "OPTIONS":
            resp = Response(status_code=204)
            for k, v in _build_security_headers(is_https, True, self._resolve_cors(request.headers.get("origin", ""))):
                resp.headers[k.decode()] = v.decode()
            await resp(scope, receive, send)
            return

        # 1. IP Banlist check
        ban = self.db.is_ip_banned(ip)
        if ban:
            resp = JSONResponse({"detail": f"Доступ с IP {ip} заблокирован: {ban.get('reason', '')}"}, status_code=403)
            for k, v in _build_security_headers(is_https, False, None):
                resp.headers[k.decode()] = v.decode()
            await resp(scope, receive, send)
            return

        # 2. Global sliding-window rate limit
        global_rpm = int(self.db.get_setting("global_rate_limit_rpm", "120") or 120)
        if not is_static and not path.startswith("/events/"):
            ok, _, retry = RATE_LIMITER.check(f"global:{ip}", global_rpm)
            if not ok:
                resp = JSONResponse({"detail": f"Слишком много запросов. Повторите через {retry} сек."}, status_code=429)
                for k, v in _build_security_headers(is_https, is_api, cors_origin):
                    resp.headers[k.decode()] = v.decode()
                await resp(scope, receive, send)
                return

        # 3. Console Kill-Switch enforcement for Web UI & Admin routes
        if is_web_path and path != "/auth/status":
            web_on, _ = check_service_switch(self.db, "web")
            if not web_on:
                if path in SPA_UI_PATHS:
                    html = (
                        "<!doctype html><html lang='ru'><head><meta charset='utf-8'>"
                        "<meta name='viewport' content='width=device-width,initial-scale=1'>"
                        "<title>VoxGlass — Веб-доступ отключён</title>"
                        "<style>body{margin:0;min-height:100vh;display:grid;place-items:center;"
                        "background:#05070e;color:#e8eefc;font-family:-apple-system,BlinkMacSystemFont,sans-serif;}"
                        ".card{padding:32px;border-radius:28px;background:rgba(255,255,255,.06);"
                        "border:1px solid rgba(255,255,255,.15);backdrop-filter:blur(24px);max-width:420px;text-align:center;}"
                        "code{background:rgba(255,255,255,.1);padding:4px 8px;border-radius:8px;}</style></head>"
                        "<body><div class='card'><h2>Веб-интерфейс выключен</h2>"
                        "<p>Доступ закрыт администратором через консоль Wispbyte.</p>"
                        "<p>Для включения выполните в консоли:<br><code>web enable 5m</code></p></div></body></html>"
                    )
                    resp: Response = HTMLResponse(html, status_code=503)
                else:
                    resp = JSONResponse({"detail": "Веб-интерфейс отключён через консоль Wispbyte."}, status_code=503)
                for k, v in _build_security_headers(is_https, False, None):
                    resp.headers[k.decode()] = v.decode()
                await resp(scope, receive, send)
                return

        extra_headers = _build_security_headers(is_https, is_api, cors_origin)
        if is_static or path in SPA_UI_PATHS:
            extra_headers.append((b"cache-control", b"no-cache, no-store, must-revalidate"))

        async def send_with_headers(message: Message) -> None:
            if message["type"] == "http.response.start":
                headers = list(message.get("headers", []))
                existing_keys = {k.lower() for k, _ in headers}
                for k, v in extra_headers:
                    if k not in existing_keys:
                        headers.append((k, v))
                message["headers"] = headers
            await send(message)

        await self.app(scope, receive, send_with_headers)


async def _extract_request_params(request: Request) -> dict[str, Any]:
    params: dict[str, Any] = dict(request.query_params)
    if request.method in ("POST", "PUT", "PATCH"):
        ct = request.headers.get("content-type", "").lower()
        try:
            if "application/json" in ct:
                body = await request.json()
                if isinstance(body, dict):
                    params.update(body)
            elif "application/x-www-form-urlencoded" in ct or "multipart/form-data" in ct:
                form = await request.form()
                params.update({k: v for k, v in form.items() if isinstance(v, str)})
            else:
                raw = (await request.body()).decode("utf-8", errors="ignore").strip()
                if raw.startswith("{"):
                    body = json.loads(raw)
                    if isinstance(body, dict):
                        params.update(body)
                elif raw and "text" not in params:
                    params["text"] = raw
        except Exception:
            pass
    return params


def create_app(db: Database | None = None, tts_manager: TTSManager | None = None) -> FastAPI:
    app = FastAPI(
        title=f"{APP_NAME} TTS Gateway",
        version=APP_VERSION,
        docs_url=None,
        redoc_url=None,
        openapi_url=None,
    )
    db_inst = db or Database()
    tts_inst = tts_manager or TTSManager(db_inst)
    app.state.db = db_inst
    app.state.tts_manager = tts_inst

    app.add_middleware(PureASGISecurityMiddleware, db=db_inst)

    if STATIC_DIR.exists():
        app.mount("/static", StaticFiles(directory=str(STATIC_DIR)), name="static")

    app.include_router(auth_routes.router)
    app.include_router(tts_routes.router)
    app.include_router(admin_routes.router)

    @app.get("/health")
    async def health(request: Request) -> dict[str, Any]:
        db_i: Database = request.app.state.db
        web_on, _ = check_service_switch(db_i, "web")
        api_on, _ = check_service_switch(db_i, "api")
        tel = TELEMETRY.sample()
        return {
            "status": "ok",
            "version": APP_VERSION,
            "web_enabled": web_on,
            "api_enabled": api_on,
            "cpu_percent": tel["cpu_percent"],
            "ram_rss_mb": tel["ram_rss_mb"],
        }

    @app.get("/events/stream")
    async def events_stream(request: Request) -> StreamingResponse:
        db_i: Database = request.app.state.db
        mode = db_i.get_setting("web_access_mode", "auth_required")
        user, _ = get_current_user_optional(request, db_i)
        if mode != "public" and not user:
            raise HTTPException(status_code=401, detail="Требуется авторизация для потока событий")
        return StreamingResponse(
            EVENTS.subscribe(),
            media_type="text/event-stream",
            headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
        )

    def _serve_spa() -> FileResponse:
        return FileResponse(
            str(STATIC_DIR / "index.html"),
            headers={"Cache-Control": "no-cache, no-store, must-revalidate"},
        )

    for ui_path in sorted(SPA_UI_PATHS):
        app.add_api_route(ui_path, _serve_spa, methods=["GET"], include_in_schema=False)

    # --- Dynamic Standard API Prefix + Discovery API + Custom Editable Routes ---
    @app.api_route("/{full_path:path}", methods=["GET", "POST"])
    async def dynamic_api_and_custom_routes(full_path: str, request: Request) -> Response:
        db_i: Database = request.app.state.db
        tts_mgr: TTSManager = request.app.state.tts_manager
        norm_path = Database.normalize_route_path(full_path)

        api_prefix = Database.normalize_route_path(db_i.get_setting("api_prefix", "/api/v1"))
        public_disc = db_i.get_setting("public_api_discovery", "false").lower() == "true"

        def _require_api_on() -> None:
            api_on, _ = check_service_switch(db_i, "api")
            if not api_on:
                raise HTTPException(status_code=503, detail="API временно отключён через консоль Wispbyte.")

        def _require_discovery_auth(engine: str = "*") -> None:
            if public_disc:
                return
            user, _ = get_current_user_optional(request, db_i)
            if user is not None:
                return
            tts_routes.authenticate_api_key(request, db_i, engine, 0)

        # 1. Standard TTS synthesis endpoint
        if norm_path in (f"{api_prefix}/tts", f"{api_prefix}/speak"):
            _require_api_on()
            data = await _extract_request_params(request)
            text = str(data.get("text", "")).strip()
            if not text:
                raise HTTPException(status_code=400, detail="Передайте параметр 'text'")
            engine = str(data.get("engine") or db_i.get_setting("default_engine", "edge")).lower()
            tts_routes.authenticate_api_key(request, db_i, engine, len(text))
            params = SynthesisParams(
                text=text,
                engine=engine,
                voice=str(data.get("voice") or db_i.get_setting("default_voice", "ru-RU-SvetlanaNeural")),
                speed=clamp(_parse_float(data.get("speed"), 1.0), 0.01, 10.0),
                pitch=clamp(_parse_float(data.get("pitch"), 0.0), -24.0, 24.0),
                volume=clamp(_parse_float(data.get("volume"), 1.0), 0.0, 3.0),
                output_format=str(data.get("format") or db_i.get_setting("default_format", "mp3")).lower(),
                sample_rate=_parse_int(data.get("sample_rate"), None),
                noise_scale=clamp(_parse_float(data.get("noise_scale"), 0.667), 0.0, 2.0),
                noise_w_scale=clamp(_parse_float(data.get("noise_w_scale"), 0.8), 0.0, 2.0),
                ssml=str(data.get("ssml", "")).lower() in ("1", "true", "yes"),
                speaker_id=_parse_int(data.get("speaker_id"), 0) or 0,
            )
            as_dl = str(data.get("download", "")).lower() in ("1", "true", "yes")
            fname = str(data.get("filename", "")).strip() or None
            return await tts_routes.execute_synthesis(db_i, tts_mgr, params, as_attachment=as_dl, filename_override=fname)

        # 2. Protected Discovery APIs (require API key or Admin session unless public_api_discovery=true)
        if norm_path == f"{api_prefix}/info":
            _require_api_on()
            _require_discovery_auth("*")
            engines_st = tts_mgr.get_engines_status()
            return JSONResponse(
                {
                    "service": APP_NAME,
                    "version": APP_VERSION,
                    "api_prefix": api_prefix,
                    "default_engine": db_i.get_setting("default_engine", "edge"),
                    "default_voice": db_i.get_setting("default_voice", "ru-RU-SvetlanaNeural"),
                    "default_format": db_i.get_setting("default_format", "mp3"),
                    "max_text_length": int(db_i.get_setting("max_text_length", "10000") or 10000),
                    "formats": sorted(MIME_TYPES.keys()),
                    "limits": {
                        "speed": {"min": 0.01, "max": 10.0},
                        "pitch_semitones": {"min": -24.0, "max": 24.0},
                        "volume": {"min": 0.0, "max": 3.0},
                    },
                    "engines": [
                        {
                            "id": e["id"],
                            "name": e["name"],
                            "installed": e["installed"],
                            "installed_models_count": e["installed_models_count"],
                        }
                        for e in engines_st
                    ],
                    "endpoints": {
                        "synthesize": f"{api_prefix}/tts",
                        "info": f"{api_prefix}/info",
                        "engines": f"{api_prefix}/engines",
                        "voices": f"{api_prefix}/voices",
                        "voice_detail": f"{api_prefix}/voices/{{voice_id}}",
                        "languages": f"{api_prefix}/languages",
                    },
                }
            )

        if norm_path == f"{api_prefix}/voices":
            _require_api_on()
            engine_q = request.query_params.get("engine")
            _require_discovery_auth(engine_q or "*")
            voices = await tts_mgr.list_voices(
                engine_id=engine_q,
                lang=request.query_params.get("lang"),
                gender=request.query_params.get("gender"),
                search=request.query_params.get("search"),
                installed_only=request.query_params.get("installed_only", "").lower() in ("1", "true", "yes"),
            )
            return JSONResponse({"count": len(voices), "voices": voices})

        if norm_path.startswith(f"{api_prefix}/voices/"):
            _require_api_on()
            _require_discovery_auth("*")
            voice_id = norm_path[len(f"{api_prefix}/voices/") :].strip("/")
            voice = await tts_mgr.get_voice_by_id(voice_id, request.query_params.get("engine"))
            if not voice:
                raise HTTPException(status_code=404, detail=f"Голос '{voice_id}' не найден")
            return JSONResponse({"voice": voice})

        if norm_path == f"{api_prefix}/languages":
            _require_api_on()
            _require_discovery_auth("*")
            langs = await tts_mgr.get_languages_summary(request.query_params.get("engine"))
            return JSONResponse({"count": len(langs), "languages": langs})

        if norm_path == f"{api_prefix}/engines":
            _require_api_on()
            _require_discovery_auth("*")
            return JSONResponse({"engines": tts_mgr.get_engines_status()})

        # 3. Admin-Created Custom Editable API Links
        route = db_i.get_custom_route_by_path(norm_path)
        if not route:
            raise HTTPException(status_code=404, detail="Маршрут не найден")

        _require_api_on()
        if not route["enabled"]:
            raise HTTPException(status_code=403, detail="Этот кастомный маршрут временно отключён администратором.")
        if request.method not in (route.get("allowed_methods") or ["GET", "POST"]):
            raise HTTPException(status_code=405, detail=f"Метод {request.method} не разрешён для этого маршрута.")

        trust_proxy = db_i.get_setting("trust_proxy_headers", "true").lower() == "true"
        ip = get_client_ip(request, trust_proxy=trust_proxy)
        ok, _, retry = RATE_LIMITER.check(f"route:{route['id']}:{ip}", int(route.get("rate_limit_rpm", 60)))
        if not ok:
            raise HTTPException(status_code=429, detail=f"Лимит запросов для маршрута. Повторите через {retry} сек.")

        data = await _extract_request_params(request)
        text = str(data.get("text", "")).strip()
        if not text:
            raise HTTPException(status_code=400, detail="Передайте параметр 'text'")

        allow_ovr = bool(route.get("allow_overrides", True))
        engine = (str(data.get("engine")) if (allow_ovr and data.get("engine")) else route["default_engine"]).lower()

        auth_mode = route.get("auth_mode", "none")
        _, raw_pass = tts_routes.extract_api_credentials(request)
        if not raw_pass and data.get("password"):
            raw_pass = str(data["password"])

        if auth_mode in ("password", "key_password"):
            if route.get("password_hash"):
                if not raw_pass or not verify_password(raw_pass, route["password_hash"]):
                    raise HTTPException(status_code=401, detail="Неверный пароль для этого маршрута")
        if auth_mode in ("key", "key_password"):
            tts_routes.authenticate_api_key(request, db_i, engine, len(text), required_key_id=route.get("api_key_id"))

        params = SynthesisParams(
            text=text,
            engine=engine,
            voice=str(data.get("voice")) if (allow_ovr and data.get("voice")) else route["default_voice"],
            speed=clamp(_parse_float(data.get("speed"), route["default_speed"]) if allow_ovr else route["default_speed"], 0.01, 10.0),
            pitch=clamp(_parse_float(data.get("pitch"), route["default_pitch"]) if allow_ovr else route["default_pitch"], -24.0, 24.0),
            volume=clamp(_parse_float(data.get("volume"), route["default_volume"]) if allow_ovr else route["default_volume"], 0.0, 3.0),
            output_format=(str(data.get("format")) if (allow_ovr and data.get("format")) else route["default_format"]).lower(),
            sample_rate=_parse_int(data.get("sample_rate"), None) if allow_ovr else None,
            noise_scale=clamp(_parse_float(data.get("noise_scale"), 0.667), 0.0, 2.0) if allow_ovr else 0.667,
            noise_w_scale=clamp(_parse_float(data.get("noise_w_scale"), 0.8), 0.0, 2.0) if allow_ovr else 0.8,
            ssml=(str(data.get("ssml", "")).lower() in ("1", "true", "yes")) if allow_ovr else False,
            speaker_id=(_parse_int(data.get("speaker_id"), 0) or 0) if allow_ovr else 0,
        )
        as_dl = str(data.get("download", "")).lower() in ("1", "true", "yes")
        fname = str(data.get("filename", "")).strip() or None
        db_i.increment_custom_route_hits(route["id"])
        return await tts_routes.execute_synthesis(
            db_i,
            tts_mgr,
            params,
            max_len_override=int(route.get("max_text_length", 5000)),
            as_attachment=as_dl,
            filename_override=fname,
        )

    return app
