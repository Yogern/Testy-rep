"""TTS Engine base abstractions and low-RAM LRU model cache."""

from __future__ import annotations

import gc
import threading
import time
from abc import ABC, abstractmethod
from collections import OrderedDict
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any


@dataclass
class SynthesisParams:
    text: str
    voice: str
    engine: str = "edge"
    speed: float = 1.0          # 0.01 .. 10.0
    pitch: float = 0.0          # semitones: -24.0 .. +24.0
    volume: float = 1.0         # 0.0 .. 3.0
    output_format: str = "mp3"  # mp3 | wav | ogg | flac
    sample_rate: int | None = None
    noise_scale: float = 0.667  # Piper / VITS expressiveness
    noise_w_scale: float = 0.8  # Piper / VITS phoneme width
    ssml: bool = False          # Silero SSML mode
    speaker_id: int = 0         # Multi-speaker models (Sherpa/Piper)


@dataclass
class VoiceInfo:
    id: str
    name: str
    language: str
    gender: str = "unknown"
    engine: str = ""
    installed: bool = True
    size_mb: float = 0.0
    extra: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "name": self.name,
            "language": self.language,
            "gender": self.gender,
            "engine": self.engine,
            "installed": self.installed,
            "size_mb": self.size_mb,
            "extra": self.extra,
        }


class LRUModelCache:
    """Memory-conscious LRU cache for ONNX TTS models with idle auto-eviction."""

    def __init__(self, max_items: int = 1, idle_ttl_sec: float = 300.0) -> None:
        self.max_items = max(1, int(max_items))
        self.idle_ttl_sec = max(30.0, float(idle_ttl_sec))
        self._items: OrderedDict[str, tuple[Any, float]] = OrderedDict()
        self._lock = threading.RLock()

    def configure(self, max_items: int, idle_ttl_sec: float) -> None:
        with self._lock:
            self.max_items = max(1, int(max_items))
            self.idle_ttl_sec = max(30.0, float(idle_ttl_sec))
            self._enforce_limits()

    def get(self, key: str) -> Any | None:
        with self._lock:
            item = self._items.get(key)
            if item is None:
                return None
            obj, _ = item
            self._items.move_to_end(key)
            self._items[key] = (obj, time.monotonic())
            return obj

    def put(self, key: str, obj: Any) -> None:
        with self._lock:
            self._items[key] = (obj, time.monotonic())
            self._items.move_to_end(key)
            self._enforce_limits()

    def clear(self) -> int:
        with self._lock:
            n = len(self._items)
            self._items.clear()
        gc.collect()
        return n

    def evict_idle(self) -> int:
        now = time.monotonic()
        evicted = 0
        with self._lock:
            stale = [k for k, (_, ts) in self._items.items() if now - ts > self.idle_ttl_sec]
            for k in stale:
                del self._items[k]
                evicted += 1
        if evicted:
            gc.collect()
        return evicted

    def _enforce_limits(self) -> None:
        evicted = False
        while len(self._items) > self.max_items:
            self._items.popitem(last=False)
            evicted = True
        if evicted:
            gc.collect()

    @property
    def loaded_keys(self) -> list[str]:
        with self._lock:
            return list(self._items.keys())


def dir_size_bytes(path: Path) -> int:
    if not path.exists():
        return 0
    total = 0
    for p in path.rglob("*"):
        if p.is_file():
            try:
                total += p.stat().st_size
            except OSError:
                pass
    return total


class TTSEngine(ABC):
    engine_id: str = ""
    display_name: str = ""
    repo_url: str = ""
    pip_spec: str = ""
    description: str = ""
    approx_disk_mb: str = ""

    def __init__(self, models_dir: Path, cache: LRUModelCache) -> None:
        self.models_dir = models_dir / self.engine_id
        self.models_dir.mkdir(parents=True, exist_ok=True)
        self.cache = cache

    @abstractmethod
    def is_installed(self) -> bool:
        ...

    @abstractmethod
    async def list_voices(self) -> list[VoiceInfo]:
        ...

    @abstractmethod
    async def synthesize(self, params: SynthesisParams) -> tuple[bytes, str]:
        """Return (audio_bytes, input_format_str)."""
        ...

    def list_downloadable_models(self) -> list[dict[str, Any]]:
        return []

    def download_model(self, model_id: str) -> dict[str, Any]:
        return {"ok": False, "message": "Этот движок не требует загрузки локальных моделей."}

    def remove_model(self, model_id: str) -> dict[str, Any]:
        return {"ok": False, "message": "Удаление модели не поддерживается для этого движка."}

    def disk_usage_bytes(self) -> int:
        return dir_size_bytes(self.models_dir)
