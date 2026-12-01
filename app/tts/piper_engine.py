"""Piper1-GPL local neural ONNX TTS engine (https://github.com/OHF-Voice/piper1-gpl).

Uses `piper-tts` Python API (`PiperVoice.load`, `SynthesisConfig`, `synthesize_wav`)
and `python -m piper.download_voices` for selective on-demand voice downloads.
"""

from __future__ import annotations

import asyncio
import io
import subprocess
import sys
import wave
from pathlib import Path
from typing import Any

from ..audio_dsp import clamp, process_audio
from .base import SynthesisParams, TTSEngine, VoiceInfo

PIPER_CATALOG: list[dict[str, Any]] = [
    {"id": "ru_RU-irina-medium", "name": "Ирина (RU, Medium)", "language": "ru-RU", "gender": "Female", "size_mb": 63},
    {"id": "ru_RU-dmitri-medium", "name": "Дмитрий (RU, Medium)", "language": "ru-RU", "gender": "Male", "size_mb": 63},
    {"id": "ru_RU-denis-medium", "name": "Денис (RU, Medium)", "language": "ru-RU", "gender": "Male", "size_mb": 63},
    {"id": "ru_RU-ruslan-medium", "name": "Руслан (RU, Medium)", "language": "ru-RU", "gender": "Male", "size_mb": 63},
    {"id": "en_US-lessac-medium", "name": "Lessac (EN-US, Medium)", "language": "en-US", "gender": "Female", "size_mb": 63},
    {"id": "en_US-amy-medium", "name": "Amy (EN-US, Medium)", "language": "en-US", "gender": "Female", "size_mb": 63},
    {"id": "en_US-ryan-medium", "name": "Ryan (EN-US, Medium)", "language": "en-US", "gender": "Male", "size_mb": 63},
    {"id": "en_GB-alan-medium", "name": "Alan (EN-GB, Medium)", "language": "en-GB", "gender": "Male", "size_mb": 63},
    {"id": "de_DE-thorsten-medium", "name": "Thorsten (DE, Medium)", "language": "de-DE", "gender": "Male", "size_mb": 63},
    {"id": "uk_UA-ukrainian_tts-medium", "name": "Ukrainian TTS (UK, Medium)", "language": "uk-UA", "gender": "Female", "size_mb": 63},
]


class PiperTTSEngine(TTSEngine):
    engine_id = "piper"
    display_name = "Piper1-GPL (Local ONNX)"
    repo_url = "https://github.com/OHF-Voice/piper1-gpl"
    pip_spec = "piper-tts"
    description = "Сверхбыстрый локальный нейросетевой ONNX TTS (VITS + espeak-ng). Работает полностью офлайн на CPU."
    approx_disk_mb = "~65 MB / голос"

    def is_installed(self) -> bool:
        import importlib, importlib.util
        importlib.invalidate_caches()
        return importlib.util.find_spec('piper') is not None

    def _find_onnx(self, voice_id: str) -> Path | None:
        direct = self.models_dir / f"{voice_id}.onnx"
        if direct.exists():
            return direct
        for p in self.models_dir.rglob("*.onnx"):
            if p.stem == voice_id:
                return p
        return None

    def _installed_voice_ids(self) -> set[str]:
        return {p.stem for p in self.models_dir.rglob("*.onnx")}

    def list_downloadable_models(self) -> list[dict[str, Any]]:
        inst = self._installed_voice_ids()
        return [
            {**m, "engine": self.engine_id, "installed": m["id"] in inst}
            for m in PIPER_CATALOG
        ]

    async def list_voices(self) -> list[VoiceInfo]:
        inst = self._installed_voice_ids()
        voices: list[VoiceInfo] = []
        seen = set()
        for m in PIPER_CATALOG:
            seen.add(m["id"])
            voices.append(
                VoiceInfo(
                    id=m["id"],
                    name=m["name"],
                    language=m["language"],
                    gender=m["gender"],
                    engine=self.engine_id,
                    installed=m["id"] in inst,
                    size_mb=float(m["size_mb"]),
                )
            )
        # Include any manually dropped .onnx files
        for p in self.models_dir.rglob("*.onnx"):
            if p.stem not in seen:
                voices.append(
                    VoiceInfo(
                        id=p.stem,
                        name=f"{p.stem} (Custom)",
                        language=p.stem[:5] if len(p.stem) >= 5 else "multi",
                        gender="unknown",
                        engine=self.engine_id,
                        installed=True,
                        size_mb=round(p.stat().st_size / (1024 * 1024), 1),
                    )
                )
        return voices

    def download_model(self, model_id: str) -> dict[str, Any]:
        if not self.is_installed():
            return {"ok": False, "message": "Сначала установите пакет piper-tts: engine install piper"}
        cmd = [
            sys.executable,
            "-m",
            "piper.download_voices",
            "--download-dir",
            str(self.models_dir),
            model_id,
        ]
        proc = subprocess.run(cmd, capture_output=True, text=True, timeout=300)
        if proc.returncode != 0:
            return {"ok": False, "message": f"Ошибка загрузки Piper '{model_id}': {proc.stderr.strip() or proc.stdout.strip()}"}
        onnx_path = self._find_onnx(model_id)
        if not onnx_path:
            return {"ok": False, "message": f"Модель '{model_id}' не найдена после загрузки."}
        return {
            "ok": True,
            "message": f"Голос Piper '{model_id}' успешно загружен.",
            "local_path": str(onnx_path),
            "size_bytes": onnx_path.stat().st_size,
        }

    def remove_model(self, model_id: str) -> dict[str, Any]:
        onnx_path = self._find_onnx(model_id)
        if not onnx_path:
            return {"ok": False, "message": f"Модель '{model_id}' не найдена."}
        self.cache.clear()
        onnx_path.unlink(missing_ok=True)
        cfg = Path(str(onnx_path) + ".json")
        cfg.unlink(missing_ok=True)
        return {"ok": True, "message": f"Модель Piper '{model_id}' удалена с диска."}

    def _load_voice(self, voice_id: str) -> Any:
        cache_key = f"piper:{voice_id}"
        cached = self.cache.get(cache_key)
        if cached is not None:
            return cached
        onnx_path = self._find_onnx(voice_id)
        if onnx_path is None:
            raise RuntimeError(
                f"Голос Piper '{voice_id}' не загружен. Загрузите его в Админке -> Движки или командой: engine download piper {voice_id}"
            )
        from piper import PiperVoice

        voice = PiperVoice.load(str(onnx_path))
        self.cache.put(cache_key, voice)
        return voice

    def _synthesize_sync(self, params: SynthesisParams) -> bytes:
        from piper import SynthesisConfig

        voice_id = params.voice.strip() or "ru_RU-irina-medium"
        voice = self._load_voice(voice_id)
        speed = clamp(params.speed, 0.01, 10.0)

        # Native Piper length_scale handles 0.4x..2.5x cleanly; extreme speeds delegated to FFmpeg DSP
        if 0.4 <= speed <= 2.5:
            length_scale = 1.0 / speed
            dsp_speed = 1.0
        else:
            length_scale = 1.0
            dsp_speed = speed

        syn_cfg = SynthesisConfig(
            volume=1.0,
            length_scale=length_scale,
            noise_scale=clamp(params.noise_scale, 0.0, 2.0),
            noise_w_scale=clamp(params.noise_w_scale, 0.0, 2.0),
            normalize_audio=True,
        )
        buf = io.BytesIO()
        with wave.open(buf, "wb") as wf:
            voice.synthesize_wav(params.text, wf, syn_config=syn_cfg)
        wav_bytes = buf.getvalue()

        out_bytes, _ = process_audio(
            wav_bytes,
            input_format="wav",
            output_format=params.output_format,
            speed=dsp_speed,
            pitch_semitones=params.pitch,
            volume=params.volume,
            sample_rate=params.sample_rate,
        )
        return out_bytes

    async def synthesize(self, params: SynthesisParams) -> tuple[bytes, str]:
        if not self.is_installed():
            raise RuntimeError("Пакет piper-tts не установлен. Установите его в админке или консоли: engine install piper")
        out_bytes = await asyncio.to_thread(self._synthesize_sync, params)
        from ..audio_dsp import MIME_TYPES

        out_fmt = params.output_format.lower() if params.output_format.lower() in MIME_TYPES else "mp3"
        return out_bytes, MIME_TYPES[out_fmt]
