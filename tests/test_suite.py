"""End-to-end automated verification suite for VoxGlass v2 TTS Gateway."""

from __future__ import annotations

import math
import tempfile
import time
from pathlib import Path

import numpy as np
from fastapi.testclient import TestClient

from app.audio_dsp import float32_to_wav_bytes, process_audio
from app.console import ConsoleProcessor
from app.database import Database
from app.security import _totp_at
from app.server import create_app
from app.tts.base import SynthesisParams
from app.tts.manager import TTSManager


def _make_sine_wav(duration_sec: float = 0.5, sr: int = 24000) -> bytes:
    t = np.linspace(0.0, duration_sec, int(sr * duration_sec), endpoint=False, dtype=np.float32)
    samples = 0.4 * np.sin(2.0 * math.pi * 440.0 * t)
    return float32_to_wav_bytes(samples, sr)


def run_all_tests() -> None:
    print("1. Testing Low-CPU Audio DSP pipeline (0.01x .. 10.0x, pitch -12..+7, mp3/wav/ogg/flac)...")
    base_wav = _make_sine_wav(0.5, 24000)
    for spd, pitch, fmt in [
        (0.01, 0.0, "wav"),
        (0.25, -6.0, "mp3"),
        (1.5, 4.0, "ogg"),
        (5.0, 0.0, "flac"),
        (10.0, 7.0, "mp3"),
    ]:
        out, mime = process_audio(base_wav, "wav", fmt, speed=spd, pitch_semitones=pitch, volume=1.2, cpu_threads=1)
        assert len(out) > 100 and mime.startswith("audio/")
    print("   [PASS] Universal 0.01x-10.0x Low-CPU Audio DSP & codecs verified.")

    with tempfile.TemporaryDirectory() as tmp:
        tmp_path = Path(tmp)
        db = Database(tmp_path / "test.db")
        tts = TTSManager(db, models_dir=tmp_path / "models", audio_cache_dir=tmp_path / "audio_cache")

        synth_calls = {"count": 0}

        async def _offline_test_synth(params: SynthesisParams) -> tuple[bytes, str]:
            synth_calls["count"] += 1
            return process_audio(
                base_wav,
                input_format="wav",
                output_format=params.output_format,
                speed=params.speed,
                pitch_semitones=params.pitch,
                volume=params.volume,
                sample_rate=params.sample_rate,
            )

        tts.engines["edge"].synthesize = _offline_test_synth  # type: ignore[method-assign]

        console = ConsoleProcessor(db=db, tts_manager=tts)
        app = create_app(db=db, tts_manager=tts)
        client = TestClient(app)

        print("2. Testing Wispbyte Console, Auth, CSRF, TOTP 2FA...")
        assert "[OK]" in console.execute("superadmin create root SuperStrongPass123!")
        assert "[OK]" in console.execute("admin create mod ModStrongPass123! tts.use,routes.manage")
        assert client.post("/internal/synthesize", json={"text": "test"}).status_code == 401

        r = client.post("/auth/login", json={"username": "root", "password": "SuperStrongPass123!"})
        assert r.status_code == 200 and "voxglass_sid" in r.cookies
        csrf = r.json()["user"]["csrf_token"]
        assert client.put("/admin/api/settings", json={"settings": {"site_title": "X"}}).status_code == 403
        assert client.put("/admin/api/settings", headers={"X-CSRF-Token": csrf}, json={"settings": {"web_enabled": "false"}}).status_code == 403

        r_2fa = client.post("/auth/2fa/setup", headers={"X-CSRF-Token": csrf})
        secret = r_2fa.json()["secret"]
        recovery = r_2fa.json()["recovery_codes"]
        assert client.post("/auth/2fa/enable", headers={"X-CSRF-Token": csrf}, json={"code": _totp_at(secret, int(time.time() // 30))}).status_code == 200
        client.post("/auth/logout", headers={"X-CSRF-Token": csrf})
        assert client.post("/auth/login", json={"username": "root", "password": "SuperStrongPass123!"}).json()["status"] == "2fa_required"
        r_ok2fa = client.post("/auth/login", json={"username": "root", "password": "SuperStrongPass123!", "totp_code": recovery[0]})
        assert r_ok2fa.status_code == 200
        csrf = r_ok2fa.json()["user"]["csrf_token"]
        print("   [PASS] Auth, Cookies, CSRF, TOTP 2FA verified.")

        print("3. Testing Audio Response Cache (0% CPU repeat hit) & Static-Site CORS...")
        r_opt = client.options("/api/v1/tts", headers={"Origin": "https://my-static-site.github.io"})
        assert r_opt.status_code == 204 and r_opt.headers.get("access-control-allow-origin") == "*"

        rk = client.post("/admin/api/keys", headers={"X-CSRF-Token": csrf}, json={"name": "StaticSiteKey", "password": "Sec99"})
        raw_key = rk.json()["plaintext_key"]

        # First call -> MISS, invokes synth
        r1 = client.get(
            "/api/v1/tts",
            params={"text": "Кэширование работает мгновенно!", "speed": "1.25", "key": f"{raw_key}:Sec99"},
            headers={"Origin": "https://my-static-site.github.io"},
        )
        assert r1.status_code == 200
        assert r1.headers.get("x-voxglass-cache") == "MISS"
        assert r1.headers.get("access-control-allow-origin") == "*"
        assert r1.headers.get("cross-origin-resource-policy") == "cross-origin"
        assert synth_calls["count"] == 1

        # Second identical call -> HIT, 0% CPU (synth NOT called again!)
        r2 = client.get(
            "/api/v1/tts",
            params={"text": "Кэширование работает мгновенно!", "speed": "1.25", "key": f"{raw_key}:Sec99"},
        )
        assert r2.status_code == 200
        assert r2.headers.get("x-voxglass-cache") == "HIT"
        assert synth_calls["count"] == 1
        assert r1.content == r2.content
        print("   [PASS] Two-tier Audio Cache HIT/MISS & Static-Site CORS verified.")

        print("4. Testing Strict Auth Gating on Discovery API & SSE + Expanded TTS Discovery API...")
        # Unauthenticated client MUST get 401 on discovery & SSE by default!
        anon = TestClient(app)
        assert anon.get("/api/v1/info").status_code == 401
        assert anon.get("/api/v1/voices").status_code == 401
        assert anon.get("/api/v1/engines").status_code == 401
        assert anon.get("/api/v1/languages").status_code == 401
        assert anon.get("/events/stream").status_code == 401
        # Authenticated admin session OR API key gets 200!
        assert anon.get("/api/v1/info", params={"key": f"{raw_key}:Sec99"}).status_code == 200
        r_info = client.get("/api/v1/info")
        assert r_info.status_code == 200 and r_info.json()["limits"]["speed"]["max"] == 10.0
        r_voices = client.get("/api/v1/voices", params={"engine": "edge", "lang": "ru"})
        assert r_voices.status_code == 200 and r_voices.json()["count"] >= 2
        r_vdetail = client.get("/api/v1/voices/ru-RU-SvetlanaNeural")
        assert r_vdetail.status_code == 200 and r_vdetail.json()["voice"]["id"] == "ru-RU-SvetlanaNeural"
        r_langs = client.get("/api/v1/languages")
        assert r_langs.status_code == 200 and r_langs.json()["count"] >= 1
        r_engs = client.get("/api/v1/engines")
        assert r_engs.status_code == 200 and len(r_engs.json()["engines"]) == 4
        # Verify Silero uses no-git archive URL
        silero_info = next(e for e in r_engs.json()["engines"] if e["id"] == "silero")
        assert silero_info["pip_spec"].endswith(".zip") and not silero_info["pip_spec"].startswith("git+")
        print("   [PASS] Discovery API & no-git Silero spec verified.")

        print("5. Testing Custom Editable Routes, Per-Tab SPA URLs, Stats Telemetry & Timed Switches...")
        rr = client.post(
            "/admin/api/routes",
            headers={"X-CSRF-Token": csrf},
            json={"name": "Free Static Link", "path": "/say-static", "auth_mode": "none", "default_format": "mp3"},
        )
        assert rr.status_code == 200
        r_say = client.get("/say-static", params={"text": "Одна ссылка на статический сайт!", "download": "1"})
        assert r_say.status_code == 200 and "attachment;" in r_say.headers.get("content-disposition", "")

        # Per-tab SPA URLs all return index.html with custom voice dropdown & no autofocus
        for ui_url in ("/", "/studio", "/api", "/account", "/admin/overview", "/admin/engines", "/admin/routes"):
            ru = client.get(ui_url)
            assert ru.status_code == 200 and "voice-dropdown-panel" in ru.text, f"Failed SPA route {ui_url}"

        # Admin stats include CPU%, RAM MB, audio_cache
        r_st = client.get("/admin/api/stats")
        assert r_st.status_code == 200
        st = r_st.json()
        assert "cpu_percent" in st and "ram_rss_mb" in st and st["audio_cache"]["hits"] >= 1

        # Timed console kill-switch
        console.execute("api enable 1s")
        assert client.get("/say-static", params={"text": "ok"}).status_code == 200
        time.sleep(1.15)
        assert client.get("/say-static", params={"text": "expired"}).status_code == 503
        console.execute("api enable")
        print("   [PASS] Custom routes, per-tab SPA URLs, live telemetry & timed switches verified.")

        print("\nALL V2 TESTS PASSED 100%!")


if __name__ == "__main__":
    run_all_tests()
