"""Sherpa-ONNX local neural TTS engine (https://github.com/k2-fsa/sherpa-onnx).

Next-gen Kaldi ONNX offline TTS supporting VITS/Piper and multilingual models with minimal RAM.
Downloads curated prepackaged tar.bz2 models directly from k2-fsa/sherpa-onnx releases.
"""

from __future__ import annotations

import asyncio
import shutil
import tarfile
from pathlib import Path
from typing import Any

import httpx
import numpy as np

from ..audio_dsp import MIME_TYPES, clamp, float32_to_wav_bytes, process_audio
from .base import SynthesisParams, TTSEngine, VoiceInfo

SHERPA_RELEASE_BASE = "https://github.com/k2-fsa/sherpa-onnx/releases/download/tts-models"

SHERPA_CATALOG: list[dict[str, Any]] = [
    {
        "id": "vits-piper-ru_RU-irina-medium",
        "name": "Ирина VITS (RU, Sherpa-ONNX)",
        "language": "ru-RU",
        "gender": "Female",
        "size_mb": 65,
        "archive": "vits-piper-ru_RU-irina-medium.tar.bz2",
    },
    {
        "id": "vits-piper-ru_RU-dmitri-medium",
        "name": "Дмитрий VITS (RU, Sherpa-ONNX)",
        "language": "ru-RU",
        "gender": "Male",
        "size_mb": 65,
        "archive": "vits-piper-ru_RU-dmitri-medium.tar.bz2",
    },
    {
        "id": "vits-piper-ru_RU-denis-medium",
        "name": "Денис VITS (RU, Sherpa-ONNX)",
        "language": "ru-RU",
        "gender": "Male",
        "size_mb": 65,
        "archive": "vits-piper-ru_RU-denis-medium.tar.bz2",
    },
    {
        "id": "vits-piper-en_US-lessac-medium",
        "name": "Lessac VITS (EN-US, Sherpa-ONNX)",
        "language": "en-US",
        "gender": "Female",
        "size_mb": 65,
        "archive": "vits-piper-en_US-lessac-medium.tar.bz2",
    },
    {
        "id": "vits-piper-en_US-amy-medium",
        "name": "Amy VITS (EN-US, Sherpa-ONNX)",
        "language": "en-US",
        "gender": "Female",
        "size_mb": 65,
        "archive": "vits-piper-en_US-amy-medium.tar.bz2",
    },
    {
        "id": "vits-piper-de_DE-thorsten-medium",
        "name": "Thorsten VITS (DE, Sherpa-ONNX)",
        "language": "de-DE",
        "gender": "Male",
        "size_mb": 65,
        "archive": "vits-piper-de_DE-thorsten-medium.tar.bz2",
    },
]


class SherpaOnnxEngine(TTSEngine):
    engine_id = "sherpa"
    display_name = "Sherpa-ONNX (k2-fsa)"
    repo_url = "https://github.com/k2-fsa/sherpa-onnx"
    pip_spec = "sherpa-onnx"
    description = "Сверхлёгкий C++/ONNX движок от Next-gen Kaldi. Поддерживает VITS/Piper/Kokoro модели на CPU."
    approx_disk_mb = "~65 MB / модель"

    def is_installed(self) -> bool:
        import importlib, importlib.util
        importlib.invalidate_caches()
        return importlib.util.find_spec('sherpa_onnx') is not None

    def _model_dir(self, model_id: str) -> Path:
        return self.models_dir / model_id

    def _is_model_downloaded(self, model_id: str) -> bool:
        d = self._model_dir(model_id)
        return d.exists() and any(d.rglob("*.onnx"))

    def list_downloadable_models(self) -> list[dict[str, Any]]:
        return [
            {**m, "engine": self.engine_id, "installed": self._is_model_downloaded(m["id"])}
            for m in SHERPA_CATALOG
        ]

    async def list_voices(self) -> list[VoiceInfo]:
        voices: list[VoiceInfo] = []
        seen = set()
        for m in SHERPA_CATALOG:
            seen.add(m["id"])
            voices.append(
                VoiceInfo(
                    id=m["id"],
                    name=m["name"],
                    language=m["language"],
                    gender=m["gender"],
                    engine=self.engine_id,
                    installed=self._is_model_downloaded(m["id"]),
                    size_mb=float(m["size_mb"]),
                )
            )
        if self.models_dir.exists():
            for child in self.models_dir.iterdir():
                if child.is_dir() and child.name not in seen and any(child.rglob("*.onnx")):
                    voices.append(
                        VoiceInfo(
                            id=child.name,
                            name=f"{child.name} (Custom)",
                            language="multi",
                            gender="unknown",
                            engine=self.engine_id,
                            installed=True,
                        )
                    )
        return voices

    def download_model(self, model_id: str) -> dict[str, Any]:
        entry = next((m for m in SHERPA_CATALOG if m["id"] == model_id), None)
        archive_name = entry["archive"] if entry else f"{model_id}.tar.bz2"
        url = f"{SHERPA_RELEASE_BASE}/{archive_name}"
        tar_path = self.models_dir / archive_name
        try:
            total = 0
            with httpx.Client(timeout=300.0, follow_redirects=True) as client:
                with client.stream("GET", url) as resp:
                    resp.raise_for_status()
                    with open(tar_path, "wb") as f:
                        for chunk in resp.iter_bytes(1024 * 256):
                            f.write(chunk)
                            total += len(chunk)
            with tarfile.open(tar_path, "r:bz2") as tf:
                tf.extractall(self.models_dir)
            tar_path.unlink(missing_ok=True)
            return {
                "ok": True,
                "message": f"Модель Sherpa-ONNX '{model_id}' успешно загружена ({total / (1024*1024):.1f} МБ).",
                "local_path": str(self._model_dir(model_id)),
                "size_bytes": total,
            }
        except Exception as exc:
            tar_path.unlink(missing_ok=True)
            return {"ok": False, "message": f"Ошибка загрузки Sherpa-ONNX '{model_id}': {exc}"}

    def remove_model(self, model_id: str) -> dict[str, Any]:
        d = self._model_dir(model_id)
        if not d.exists():
            return {"ok": False, "message": f"Модель '{model_id}' не найдена."}
        self.cache.clear()
        shutil.rmtree(d, ignore_errors=True)
        return {"ok": True, "message": f"Модель Sherpa-ONNX '{model_id}' удалена."}

    def _load_tts(self, model_id: str) -> Any:
        cache_key = f"sherpa:{model_id}"
        cached = self.cache.get(cache_key)
        if cached is not None:
            return cached
        d = self._model_dir(model_id)
        if not d.exists():
            raise RuntimeError(
                f"Модель Sherpa-ONNX '{model_id}' не загружена. Загрузите её в Админке -> Движки или: engine download sherpa {model_id}"
            )
        onnx_files = list(d.rglob("*.onnx"))
        tokens_files = list(d.rglob("tokens.txt"))
        if not onnx_files or not tokens_files:
            raise RuntimeError(f"В папке модели '{model_id}' не найдены .onnx или tokens.txt.")

        espeak_dirs = [p for p in d.rglob("espeak-ng-data") if p.is_dir()]
        lexicon_files = list(d.rglob("lexicon.txt"))

        import sherpa_onnx

        vits_cfg = sherpa_onnx.OfflineTtsVitsModelConfig(
            model=str(onnx_files[0]),
            lexicon=str(lexicon_files[0]) if lexicon_files else "",
            data_dir=str(espeak_dirs[0]) if espeak_dirs else "",
            tokens=str(tokens_files[0]),
        )
        tts_cfg = sherpa_onnx.OfflineTtsConfig(
            model=sherpa_onnx.OfflineTtsModelConfig(
                vits=vits_cfg,
                provider="cpu",
                debug=False,
                num_threads=1,
            ),
            max_num_sentences=1,
        )
        tts = sherpa_onnx.OfflineTts(tts_cfg)
        self.cache.put(cache_key, tts)
        return tts

    def _synthesize_sync(self, params: SynthesisParams) -> bytes:
        model_id = params.voice.strip() or "vits-piper-ru_RU-irina-medium"
        tts = self._load_tts(model_id)
        speed = clamp(params.speed, 0.01, 10.0)

        if 0.4 <= speed <= 2.5:
            native_speed = speed
            dsp_speed = 1.0
        else:
            native_speed = 1.0
            dsp_speed = speed

        audio = tts.generate(params.text, sid=int(params.speaker_id), speed=native_speed)
        samples = np.asarray(audio.samples, dtype=np.float32)
        wav_bytes = float32_to_wav_bytes(samples, int(audio.sample_rate))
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
            raise RuntimeError("Пакет sherpa-onnx не установлен. Установите: engine install sherpa")
        out_bytes = await asyncio.to_thread(self._synthesize_sync, params)
        out_fmt = params.output_format.lower() if params.output_format.lower() in MIME_TYPES else "mp3"
        return out_bytes, MIME_TYPES[out_fmt]
