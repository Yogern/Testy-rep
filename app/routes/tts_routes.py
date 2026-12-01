"""TTS synthesis, voice listing, and API key / password validation logic."""

from __future__ import annotations

import datetime
import re
import time
from typing import Any

from fastapi import APIRouter, HTTPException, Request, Response
from pydantic import BaseModel, Field

from ..audio_dsp import clamp
from ..database import Database
from ..security import (
    RATE_LIMITER,
    check_service_switch,
    get_client_ip,
    get_current_user_optional,
    ip_in_allowlist,
    sha256_token,
    verify_csrf,
    verify_password,
)
from ..tts.base import SynthesisParams
from ..tts.manager import TTSManager

router = APIRouter(prefix="/internal", tags=["tts-internal"])


class TTSRequestPayload(BaseModel):
    text: str = Field(..., min_length=1, max_length=50000)
    engine: str | None = None
    voice: str | None = None
    speed: float = Field(default=1.0, ge=0.01, le=10.0)
    pitch: float = Field(default=0.0, ge=-24.0, le=24.0)
    volume: float = Field(default=1.0, ge=0.0, le=3.0)
    format: str = Field(default="mp3")
    sample_rate: int | None = Field(default=None, ge=8000, le=48000)
    noise_scale: float = Field(default=0.667, ge=0.0, le=2.0)
    noise_w_scale: float = Field(default=0.8, ge=0.0, le=2.0)
    ssml: bool = False
    speaker_id: int = Field(default=0, ge=0, le=1000)


def extract_api_credentials(request: Request) -> tuple[str | None, str | None]:
    """Extract (raw_api_key, raw_password) supporting Bearer, X-API-Key, query params, and key:password."""
    raw_key = None
    auth = request.headers.get("authorization", "")
    if auth.lower().startswith("bearer "):
        raw_key = auth[7:].strip()
    if not raw_key:
        raw_key = request.headers.get("x-api-key") or request.query_params.get("api_key") or request.query_params.get("key")

    raw_pass = request.headers.get("x-api-password") or request.query_params.get("password") or request.query_params.get("pass")

    if raw_key and ":" in raw_key:
        k_part, p_part = raw_key.split(":", 1)
        raw_key = k_part.strip()
        if not raw_pass:
            raw_pass = p_part.strip()

    return (raw_key.strip() if raw_key else None), (raw_pass if raw_pass is not None else None)


def authenticate_api_key(
    request: Request,
    db: Database,
    engine: str,
    text_len: int,
    required_key_id: int | None = None,
) -> dict[str, Any]:
    raw_key, raw_pass = extract_api_credentials(request)
    if not raw_key:
        raise HTTPException(status_code=401, detail="Требуется API ключ (Authorization: Bearer <key>, X-API-Key или ?key=...)")

    rec = db.get_api_key_by_hash(sha256_token(raw_key))
    if not rec or not rec["is_active"]:
        raise HTTPException(status_code=401, detail="Недействительный или отключённый API ключ")

    if required_key_id is not None and int(rec["id"]) != int(required_key_id):
        raise HTTPException(status_code=403, detail="Этот API ключ не привязан к данному маршруту")

    if rec.get("expires_at") and float(rec["expires_at"]) <= time.time():
        raise HTTPException(status_code=401, detail="Срок действия API ключа истёк")

    if rec.get("password_hash"):
        if not raw_pass or not verify_password(raw_pass, rec["password_hash"]):
            raise HTTPException(
                status_code=401,
                detail="Для этого API ключа требуется пароль (X-API-Password, ?password=... или формат key:password)",
            )

    trust_proxy = db.get_setting("trust_proxy_headers", "true").lower() == "true"
    ip = get_client_ip(request, trust_proxy=trust_proxy)
    if not ip_in_allowlist(ip, rec.get("ip_allowlist") or []):
        raise HTTPException(status_code=403, detail=f"IP адрес {ip} не входит в белый список этого API ключа")

    allowed_engines = rec.get("allowed_engines") or ["*"]
    if "*" not in allowed_engines and engine != "*" and engine not in allowed_engines:
        raise HTTPException(status_code=403, detail=f"Движок '{engine}' не разрешён для этого API ключа")

    allowed, _, retry = RATE_LIMITER.check(f"apikey:{rec['id']}", int(rec.get("rate_limit_rpm", 60)))
    if not allowed:
        raise HTTPException(status_code=429, detail=f"Превышен лимит запросов API ключа. Повторите через {retry} сек.")

    daily_limit = int(rec.get("daily_char_limit", 0))
    today = datetime.date.today().isoformat()
    if daily_limit > 0:
        used = int(rec.get("chars_used_today", 0)) if rec.get("usage_day") == today else 0
        if used + text_len > daily_limit:
            raise HTTPException(status_code=429, detail=f"Превышен дневной лимит символов ({daily_limit}) для этого API ключа")

    db.record_api_key_usage(rec["id"], text_len, today)
    return rec


async def execute_synthesis(
    db: Database,
    tts_manager: TTSManager,
    params: SynthesisParams,
    max_len_override: int | None = None,
    as_attachment: bool = False,
    filename_override: str | None = None,
) -> Response:
    max_len = max_len_override or int(db.get_setting("max_text_length", "10000") or 10000)
    if not params.text.strip():
        raise HTTPException(status_code=400, detail="Текст не может быть пустым")
    if len(params.text) > max_len:
        raise HTTPException(status_code=413, detail=f"Текст превышает лимит {max_len} символов")

    t0 = time.perf_counter()
    try:
        audio_bytes, content_type, cache_hit = await tts_manager.synthesize(params)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except RuntimeError as exc:
        raise HTTPException(status_code=503, detail=str(exc)) from exc
    except Exception as exc:
        raise HTTPException(status_code=500, detail=f"Ошибка синтеза речи: {exc}") from exc

    elapsed_ms = int((time.perf_counter() - t0) * 1000)
    ext = params.output_format.lower() if params.output_format.lower() in ("mp3", "wav", "ogg", "flac") else "mp3"
    safe_name = re.sub(r"[^A-Za-z0-9._-]", "_", filename_override or f"voxglass.{ext}")
    if not safe_name.lower().endswith(f".{ext}"):
        safe_name = f"{safe_name}.{ext}"
    disp = "attachment" if as_attachment else "inline"

    return Response(
        content=audio_bytes,
        media_type=content_type,
        headers={
            "Content-Disposition": f'{disp}; filename="{safe_name}"',
            "X-VoxGlass-Engine": params.engine,
            "X-VoxGlass-Voice": params.voice,
            "X-VoxGlass-Speed": f"{params.speed:.2f}",
            "X-VoxGlass-Time-Ms": str(elapsed_ms),
            "X-VoxGlass-Cache": "HIT" if cache_hit else "MISS",
            "Cache-Control": "public, max-age=3600" if cache_hit else "no-store",
            "Cross-Origin-Resource-Policy": "cross-origin",
        },
    )


def _check_web_tts_access(request: Request, db: Database, require_csrf_on_post: bool = True) -> dict[str, Any] | None:
    web_on, _ = check_service_switch(db, "web")
    if not web_on:
        raise HTTPException(status_code=503, detail="Веб-интерфейс отключён через консоль Wispbyte.")

    mode = db.get_setting("web_access_mode", "auth_required")
    user, session = get_current_user_optional(request, db)
    if mode != "public":
        if not user or not session:
            raise HTTPException(status_code=401, detail="Доступ к TTS разрешён только авторизованным администраторам.")
        if require_csrf_on_post and request.method != "GET":
            verify_csrf(request, session)
        if user["role"] != "superadmin" and "tts.use" not in user.get("permissions", []):
            raise HTTPException(status_code=403, detail="У вас нет права 'tts.use'")
        return user

    if user and session and require_csrf_on_post and request.method != "GET":
        verify_csrf(request, session)
    if not user:
        trust_proxy = db.get_setting("trust_proxy_headers", "true").lower() == "true"
        ip = get_client_ip(request, trust_proxy=trust_proxy)
        rpm = int(db.get_setting("public_rate_limit_rpm", "30") or 30)
        allowed, _, retry = RATE_LIMITER.check(f"public_tts:{ip}", rpm)
        if not allowed:
            raise HTTPException(status_code=429, detail=f"Лимит публичных запросов. Повторите через {retry} сек.")
    return user


@router.get("/engines")
async def internal_engines(request: Request) -> dict[str, Any]:
    db: Database = request.app.state.db
    _check_web_tts_access(request, db, require_csrf_on_post=False)
    tts_manager: TTSManager = request.app.state.tts_manager
    return {
        "engines": tts_manager.get_engines_status(),
        "default_engine": db.get_setting("default_engine", "edge"),
        "default_voice": db.get_setting("default_voice", "ru-RU-SvetlanaNeural"),
    }


@router.get("/voices")
async def internal_voices(
    request: Request,
    engine: str | None = None,
    lang: str | None = None,
    gender: str | None = None,
    search: str | None = None,
) -> dict[str, Any]:
    db: Database = request.app.state.db
    _check_web_tts_access(request, db, require_csrf_on_post=False)
    tts_manager: TTSManager = request.app.state.tts_manager
    voices = await tts_manager.list_voices(engine_id=engine, lang=lang, gender=gender, search=search)
    return {"voices": voices}


@router.post("/synthesize")
async def internal_synthesize(payload: TTSRequestPayload, request: Request) -> Response:
    db: Database = request.app.state.db
    _check_web_tts_access(request, db, require_csrf_on_post=True)
    tts_manager: TTSManager = request.app.state.tts_manager
    engine = (payload.engine or db.get_setting("default_engine", "edge")).lower()
    voice = payload.voice or db.get_setting("default_voice", "ru-RU-SvetlanaNeural")
    params = SynthesisParams(
        text=payload.text,
        engine=engine,
        voice=voice,
        speed=clamp(payload.speed, 0.01, 10.0),
        pitch=clamp(payload.pitch, -24.0, 24.0),
        volume=clamp(payload.volume, 0.0, 3.0),
        output_format=payload.format or db.get_setting("default_format", "mp3"),
        sample_rate=payload.sample_rate,
        noise_scale=payload.noise_scale,
        noise_w_scale=payload.noise_w_scale,
        ssml=payload.ssml,
        speaker_id=payload.speaker_id,
    )
    return await execute_synthesis(db, tts_manager, params)
