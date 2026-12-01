"""Unified TTS Manager: Audio Response Cache, low-CPU concurrency, clean uninstall/reinstall, discovery."""

from __future__ import annotations

import asyncio
import importlib
import importlib.metadata
import importlib.util
import shutil
import subprocess
import sys
from pathlib import Path
from typing import Any

from ..audio_cache import AudioResponseCache
from ..config import AUDIO_CACHE_DIR, MODELS_DIR
from ..database import Database
from ..events import EVENTS
from .base import LRUModelCache, SynthesisParams, TTSEngine, VoiceInfo
from .edge_engine import EdgeTTSEngine
from .piper_engine import PiperTTSEngine
from .sherpa_engine import SherpaOnnxEngine
from .silero_engine import SileroOnnxEngine

ENGINE_MODULE_MAP: dict[str, str] = {
    "edge": "edge_tts",
    "piper": "piper",
    "silero": "silero_onnx",
    "sherpa": "sherpa_onnx",
}

ENGINE_KNOWN_DISTS: dict[str, list[str]] = {
    "edge": ["edge-tts", "edge_tts"],
    "piper": ["piper-tts", "piper_tts", "piper1-gpl"],
    "silero": ["silero-onnx-tts", "silero-tts-onnx", "silero-onnx", "silero_onnx"],
    "sherpa": ["sherpa-onnx", "sherpa_onnx"],
}


def _purge_module_cache(prefix: str) -> None:
    """Remove all cached modules for a package prefix so uninstall/reinstall takes effect immediately."""
    for mod_name in list(sys.modules.keys()):
        if mod_name == prefix or mod_name.startswith(prefix + "."):
            sys.modules.pop(mod_name, None)
    importlib.invalidate_caches()


def _resolve_distributions(engine_id: str) -> list[str]:
    """Find actual installed pip distribution names for an engine dynamically."""
    mod = ENGINE_MODULE_MAP.get(engine_id, "")
    found: set[str] = set()
    try:
        mapping = importlib.metadata.packages_distributions()
        for dist_name in mapping.get(mod, []):
            found.add(dist_name)
    except Exception:
        pass
    for alias in ENGINE_KNOWN_DISTS.get(engine_id, []):
        try:
            importlib.metadata.distribution(alias)
            found.add(alias)
        except importlib.metadata.PackageNotFoundError:
            pass
    return sorted(found)


class TTSManager:
    """Coordinates all 4 TTS engines with selective installation, RAM/Audio caching & low-CPU guards."""

    def __init__(self, db: Database, models_dir: Path = MODELS_DIR, audio_cache_dir: Path = AUDIO_CACHE_DIR) -> None:
        self.db = db
        self.models_dir = Path(models_dir)
        self.models_dir.mkdir(parents=True, exist_ok=True)
        max_models = int(db.get_setting("model_cache_max_models", "1") or 1)
        idle_ttl = float(db.get_setting("model_idle_unload_sec", "300") or 300)
        self.cache = LRUModelCache(max_items=max_models, idle_ttl_sec=idle_ttl)

        self.audio_cache = AudioResponseCache(
            cache_dir=audio_cache_dir,
            enabled=db.get_setting("audio_cache_enabled", "true").lower() == "true",
            max_mb=int(db.get_setting("audio_cache_max_mb", "128") or 128),
            ttl_sec=int(db.get_setting("audio_cache_ttl_sec", "86400") or 86400),
        )

        self.engines: dict[str, TTSEngine] = {
            "edge": EdgeTTSEngine(self.models_dir, self.cache),
            "piper": PiperTTSEngine(self.models_dir, self.cache),
            "silero": SileroOnnxEngine(self.models_dir, self.cache),
            "sherpa": SherpaOnnxEngine(self.models_dir, self.cache),
        }
        # Separate semaphores: Edge is network I/O (~0% CPU), local ONNX is CPU-bound (1 concurrent protects Wispbyte <15% CPU)
        max_conc = max(1, int(db.get_setting("max_concurrent_synth", "4") or 4))
        max_local = max(1, int(db.get_setting("max_concurrent_local_synth", "1") or 1))
        self._edge_sem = asyncio.Semaphore(max_conc)
        self._local_sem = asyncio.Semaphore(max_local)

    def refresh_cache_policy(self) -> None:
        max_models = int(self.db.get_setting("model_cache_max_models", "1") or 1)
        idle_ttl = float(self.db.get_setting("model_idle_unload_sec", "300") or 300)
        self.cache.configure(max_models, idle_ttl)
        self.audio_cache.configure(
            enabled=self.db.get_setting("audio_cache_enabled", "true").lower() == "true",
            max_mb=int(self.db.get_setting("audio_cache_max_mb", "128") or 128),
            ttl_sec=int(self.db.get_setting("audio_cache_ttl_sec", "86400") or 86400),
        )

    def get_engine(self, engine_id: str) -> TTSEngine:
        eng = self.engines.get(engine_id.lower())
        if not eng:
            raise ValueError(f"Неизвестный TTS движок '{engine_id}'. Доступные: {', '.join(self.engines)}")
        return eng

    def get_engines_status(self) -> list[dict[str, Any]]:
        out: list[dict[str, Any]] = []
        for eid, eng in self.engines.items():
            models = eng.list_downloadable_models()
            inst_count = sum(1 for m in models if m.get("installed"))
            disk_b = eng.disk_usage_bytes()
            out.append(
                {
                    "id": eid,
                    "name": eng.display_name,
                    "repo_url": eng.repo_url,
                    "pip_spec": eng.pip_spec,
                    "description": eng.description,
                    "approx_disk_mb": eng.approx_disk_mb,
                    "installed": eng.is_installed(),
                    "installed_models_count": inst_count,
                    "models": models,
                    "disk_bytes": disk_b,
                    "disk_mb": round(disk_b / (1024 * 1024), 2),
                }
            )
        return out

    async def list_voices(
        self,
        engine_id: str | None = None,
        lang: str | None = None,
        gender: str | None = None,
        search: str | None = None,
        installed_only: bool = False,
    ) -> list[dict[str, Any]]:
        if engine_id:
            eng = self.get_engine(engine_id)
            raw = await eng.list_voices()
        else:
            raw = []
            for eng in self.engines.values():
                raw.extend(await eng.list_voices())

        out: list[dict[str, Any]] = []
        lang_q = (lang or "").strip().lower()
        gender_q = (gender or "").strip().lower()
        search_q = (search or "").strip().lower()
        for v in raw:
            if installed_only and not v.installed:
                continue
            if lang_q and not v.language.lower().startswith(lang_q):
                continue
            if gender_q and v.gender.lower() != gender_q:
                continue
            if search_q and search_q not in f"{v.id} {v.name} {v.language} {v.engine}".lower():
                continue
            out.append(v.to_dict())
        return out

    async def get_languages_summary(self, engine_id: str | None = None) -> list[dict[str, Any]]:
        voices = await self.list_voices(engine_id=engine_id)
        counts: dict[str, dict[str, Any]] = {}
        for v in voices:
            code = v.get("language") or "multi"
            entry = counts.setdefault(code, {"language": code, "count": 0, "engines": set()})
            entry["count"] += 1
            entry["engines"].add(v.get("engine", ""))
        result = [
            {"language": k, "count": d["count"], "engines": sorted(d["engines"])}
            for k, d in counts.items()
        ]
        result.sort(key=lambda x: (-x["count"], x["language"]))
        return result

    async def get_voice_by_id(self, voice_id: str, engine_id: str | None = None) -> dict[str, Any] | None:
        voices = await self.list_voices(engine_id=engine_id)
        low = voice_id.strip().lower()
        for v in voices:
            if v["id"].lower() == low:
                return v
        return None

    async def synthesize(self, params: SynthesisParams) -> tuple[bytes, str, bool]:
        """Synthesize speech with two-tier audio caching. Returns (audio_bytes, mime, cache_hit)."""
        eng = self.get_engine(params.engine)
        cache_key = AudioResponseCache.make_key(
            {
                "engine": params.engine,
                "voice": params.voice,
                "text": params.text,
                "speed": round(params.speed, 3),
                "pitch": round(params.pitch, 2),
                "volume": round(params.volume, 3),
                "format": params.output_format,
                "sr": params.sample_rate,
                "ns": round(params.noise_scale, 3),
                "nw": round(params.noise_w_scale, 3),
                "ssml": params.ssml,
                "sid": params.speaker_id,
            }
        )
        cached = self.audio_cache.get(cache_key)
        if cached is not None:
            return cached[0], cached[1], True

        self.cache.evict_idle()
        sem = self._edge_sem if params.engine == "edge" else self._local_sem
        async with sem:
            # Double-check cache in case an identical concurrent request just populated it
            cached2 = self.audio_cache.get(cache_key)
            if cached2 is not None:
                return cached2[0], cached2[1], True
            audio_bytes, mime = await eng.synthesize(params)

        self.audio_cache.put(cache_key, audio_bytes, mime, params.engine)
        return audio_bytes, mime, False

    def install_engine_package(self, engine_id: str, reinstall: bool = False) -> dict[str, Any]:
        """Selectively install or cleanly reinstall ONLY the requested engine's Python package."""
        eng = self.get_engine(engine_id)
        mod_prefix = ENGINE_MODULE_MAP.get(engine_id, "")
        self.cache.clear()
        EVENTS.publish("engine_progress", {"engine": engine_id, "state": "installing", "reinstall": reinstall})

        if reinstall:
            dists = _resolve_distributions(engine_id)
            if dists:
                subprocess.run(
                    [sys.executable, "-m", "pip", "uninstall", "-y", *dists],
                    capture_output=True,
                    text=True,
                    timeout=180,
                )
            if mod_prefix:
                _purge_module_cache(mod_prefix)

        cmd = [sys.executable, "-m", "pip", "install", "--no-cache-dir", "--no-warn-script-location"]
        if reinstall:
            cmd.append("--force-reinstall")
        cmd.append(eng.pip_spec)

        try:
            proc = subprocess.run(cmd, capture_output=True, text=True, timeout=600)
            if mod_prefix:
                _purge_module_cache(mod_prefix)
            if proc.returncode != 0:
                msg = f"Ошибка pip install {eng.pip_spec}: {(proc.stderr or proc.stdout).strip()[-450:]}"
                EVENTS.publish("engines_updated", {"engine": engine_id, "ok": False, "message": msg})
                return {"ok": False, "message": msg}
            ok = eng.is_installed()
            msg = (
                f"Движок '{eng.display_name}' успешно {'переустановлен' if reinstall else 'установлен'}!"
                if ok
                else f"Установка завершилась, но модуль '{mod_prefix}' не обнаружен."
            )
            EVENTS.publish("engines_updated", {"engine": engine_id, "ok": ok, "message": msg})
            return {"ok": ok, "message": msg}
        except Exception as exc:
            msg = f"Исключение при установке: {exc}"
            EVENTS.publish("engines_updated", {"engine": engine_id, "ok": False, "message": msg})
            return {"ok": False, "message": msg}

    def uninstall_engine(self, engine_id: str, delete_models: bool = True) -> dict[str, Any]:
        """Cleanly uninstall a TTS engine package, purge sys.modules, models, DB records, and audio cache."""
        eng = self.get_engine(engine_id)
        mod_prefix = ENGINE_MODULE_MAP.get(engine_id, "")
        self.cache.clear()
        self.audio_cache.clear(engine=engine_id)

        dists = _resolve_distributions(engine_id)
        removed_dists: list[str] = []
        if dists:
            proc = subprocess.run(
                [sys.executable, "-m", "pip", "uninstall", "-y", *dists],
                capture_output=True,
                text=True,
                timeout=180,
            )
            if proc.returncode == 0:
                removed_dists = dists

        if mod_prefix:
            _purge_module_cache(mod_prefix)

        if delete_models and eng.models_dir.exists():
            shutil.rmtree(eng.models_dir, ignore_errors=True)
            eng.models_dir.mkdir(parents=True, exist_ok=True)
            for row in self.db.list_installed_models(engine=engine_id):
                self.db.delete_installed_model(row["id"])

        still_present = eng.is_installed()
        msg = (
            f"Движок '{eng.display_name}' ({', '.join(removed_dists) or 'пакет'}), локальные модели и кэш полностью удалены."
            if not still_present
            else f"Модели удалены, но пакет '{mod_prefix}' всё ещё доступен в системном Python."
        )
        EVENTS.publish("engines_updated", {"engine": engine_id, "ok": not still_present, "message": msg})
        return {"ok": not still_present, "message": msg}

    def download_model(self, engine_id: str, model_id: str) -> dict[str, Any]:
        eng = self.get_engine(engine_id)
        EVENTS.publish("engine_progress", {"engine": engine_id, "model_id": model_id, "state": "downloading"})
        res = eng.download_model(model_id)
        if res.get("ok"):
            self.db.upsert_installed_model(
                model_id=f"{engine_id}:{model_id}",
                engine=engine_id,
                name=model_id,
                language="multi",
                local_path=res.get("local_path", ""),
                size_bytes=int(res.get("size_bytes", 0)),
            )
        EVENTS.publish("engines_updated", {"engine": engine_id, "model_id": model_id, "ok": res.get("ok", False)})
        return res

    def remove_model(self, engine_id: str, model_id: str) -> dict[str, Any]:
        eng = self.get_engine(engine_id)
        res = eng.remove_model(model_id)
        if res.get("ok"):
            self.db.delete_installed_model(f"{engine_id}:{model_id}")
            self.audio_cache.clear(engine=engine_id)
        EVENTS.publish("engines_updated", {"engine": engine_id, "model_id": model_id, "ok": res.get("ok", False)})
        return res

    def unload_ram_cache(self) -> int:
        n = self.cache.clear()
        EVENTS.publish("stats_updated", {"evicted": n})
        return n
