"""Configuration, low-CPU threading guardrails, and directory management for VoxGlass."""

from __future__ import annotations

import os
import secrets
from pathlib import Path

# Enforce low-CPU thread limits BEFORE numpy/onnxruntime load (protects Wispbyte <15% avg CPU quota!)
_DEFAULT_THREADS = os.environ.get("VOXGLASS_CPU_THREADS", "1")
for _env_var in (
    "OMP_NUM_THREADS",
    "OPENBLAS_NUM_THREADS",
    "MKL_NUM_THREADS",
    "NUMEXPR_NUM_THREADS",
    "VECLIB_MAXIMUM_THREADS",
    "ORT_INTRA_OP_NUM_THREADS",
    "ORT_INTER_OP_NUM_THREADS",
):
    os.environ.setdefault(_env_var, _DEFAULT_THREADS)

BASE_DIR = Path(__file__).resolve().parent.parent
DATA_DIR = Path(os.environ.get("VOXGLASS_DATA_DIR", BASE_DIR / "data")).resolve()
MODELS_DIR = DATA_DIR / "models"
CACHE_DIR = DATA_DIR / "cache"
AUDIO_CACHE_DIR = CACHE_DIR / "audio"
DB_PATH = DATA_DIR / "voxglass.db"
PEPPER_PATH = DATA_DIR / ".pepper.key"
STATIC_DIR = BASE_DIR / "static"

for _d in (DATA_DIR, MODELS_DIR, CACHE_DIR, AUDIO_CACHE_DIR):
    _d.mkdir(parents=True, exist_ok=True)


def get_port() -> int:
    """Detect port automatically for Wispbyte (Pterodactyl) and standard PaaS hosts."""
    for env_key in ("SERVER_PORT", "PORT", "VOXGLASS_PORT"):
        val = os.environ.get(env_key, "").strip()
        if val.isdigit():
            return int(val)
    return 8080


def get_host() -> str:
    return os.environ.get("VOXGLASS_HOST", "0.0.0.0")


def get_or_create_pepper() -> bytes:
    """Return a per-installation 256-bit cryptographic pepper stored with 0600 perms."""
    env_pepper = os.environ.get("VOXGLASS_PEPPER", "").strip()
    if env_pepper:
        return env_pepper.encode("utf-8")
    if PEPPER_PATH.exists():
        raw = PEPPER_PATH.read_bytes().strip()
        if len(raw) >= 32:
            return raw
    pepper = secrets.token_hex(32).encode("ascii")
    PEPPER_PATH.write_bytes(pepper)
    try:
        os.chmod(PEPPER_PATH, 0o600)
    except OSError:
        pass
    return pepper


APP_NAME = "VoxGlass"
APP_VERSION = "2.1.0"
SESSION_COOKIE_NAME = "voxglass_sid"
CSRF_COOKIE_NAME = "voxglass_csrf"

ALL_PERMISSIONS = [
    "tts.use",
    "keys.manage",
    "routes.manage",
    "engines.manage",
    "settings.manage",
    "admins.manage",
    "security.manage",
    "audit.view",
]

DEFAULT_SETTINGS: dict[str, str] = {
    "site_title": "VoxGlass TTS",
    "web_access_mode": "auth_required",  # "auth_required" | "public"
    "web_enabled": "true",
    "web_disable_at": "",
    "api_enabled": "true",
    "api_disable_at": "",
    "api_prefix": "/api/v1",
    "cors_allowed_origins": "*",         # Enables static websites (GitHub Pages, etc.) to call TTS API directly
    "public_api_discovery": "false",      # Allows /info, /voices, /engines, /languages without admin cookie
    "default_engine": "edge",
    "default_voice": "ru-RU-SvetlanaNeural",
    "default_format": "mp3",
    "max_text_length": "10000",
    "global_rate_limit_rpm": "120",
    "session_ttl_hours": "24",
    "model_cache_max_models": "1",
    "model_idle_unload_sec": "300",
    "audio_cache_enabled": "true",
    "audio_cache_max_mb": "128",
    "audio_cache_ttl_sec": "86400",
    "cpu_max_threads": "1",              # Keeps average CPU well under Wispbyte's 15% cap
    "max_concurrent_local_synth": "1",   # Serializes heavy ONNX synthesis to prevent CPU spikes
    "max_concurrent_synth": "4",
    "require_2fa_for_admins": "false",
    "trust_proxy_headers": "true",
    "public_rate_limit_rpm": "30",
}
