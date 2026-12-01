"""Two-tier (RAM + Disk) LRU Audio Response Cache for ~1ms synthesis & 0% CPU repeat hits."""

from __future__ import annotations

import hashlib
import json
import threading
import time
from collections import OrderedDict
from pathlib import Path
from typing import Any

from .config import AUDIO_CACHE_DIR


class AudioResponseCache:
    """Caches synthesized audio by exact parameter hash to eliminate repeat CPU load."""

    def __init__(
        self,
        cache_dir: Path = AUDIO_CACHE_DIR,
        enabled: bool = True,
        max_mb: int = 128,
        ttl_sec: int = 86400,
        ram_items: int = 32,
    ) -> None:
        self.cache_dir = Path(cache_dir)
        self.cache_dir.mkdir(parents=True, exist_ok=True)
        self.enabled = enabled
        self.max_bytes = max(4, int(max_mb)) * 1024 * 1024
        self.ttl_sec = max(60, int(ttl_sec))
        self.ram_items = max(4, int(ram_items))
        self._ram: OrderedDict[str, tuple[bytes, str, float, str]] = OrderedDict()
        self._lock = threading.RLock()
        self.hits = 0
        self.misses = 0

    def configure(self, enabled: bool, max_mb: int, ttl_sec: int) -> None:
        with self._lock:
            self.enabled = bool(enabled)
            self.max_bytes = max(4, int(max_mb)) * 1024 * 1024
            self.ttl_sec = max(60, int(ttl_sec))
            if not self.enabled:
                self._ram.clear()

    @staticmethod
    def make_key(params_dict: dict[str, Any]) -> str:
        canonical = json.dumps(params_dict, sort_keys=True, ensure_ascii=False)
        return hashlib.sha256(canonical.encode("utf-8")).hexdigest()[:32]

    def get(self, key: str) -> tuple[bytes, str] | None:
        if not self.enabled:
            return None
        now = time.time()
        with self._lock:
            item = self._ram.get(key)
            if item is not None:
                data, mime, exp, _ = item
                if exp > now:
                    self._ram.move_to_end(key)
                    self.hits += 1
                    return data, mime
                del self._ram[key]

            meta_path = self.cache_dir / f"{key}.json"
            bin_path = self.cache_dir / f"{key}.bin"
            if meta_path.exists() and bin_path.exists():
                try:
                    meta = json.loads(meta_path.read_text(encoding="utf-8"))
                    if float(meta.get("exp", 0)) > now:
                        data = bin_path.read_bytes()
                        mime = str(meta.get("mime", "audio/mpeg"))
                        eng = str(meta.get("engine", ""))
                        self._put_ram(key, data, mime, float(meta["exp"]), eng)
                        self.hits += 1
                        return data, mime
                    meta_path.unlink(missing_ok=True)
                    bin_path.unlink(missing_ok=True)
                except Exception:
                    pass
            self.misses += 1
            return None

    def put(self, key: str, data: bytes, mime: str, engine: str) -> None:
        if not self.enabled or not data or len(data) > self.max_bytes // 2:
            return
        exp = time.time() + self.ttl_sec
        with self._lock:
            self._put_ram(key, data, mime, exp, engine)
            try:
                (self.cache_dir / f"{key}.bin").write_bytes(data)
                (self.cache_dir / f"{key}.json").write_text(
                    json.dumps({"mime": mime, "exp": exp, "engine": engine, "size": len(data)}),
                    encoding="utf-8",
                )
                self._enforce_disk_budget()
            except Exception:
                pass

    def _put_ram(self, key: str, data: bytes, mime: str, exp: float, engine: str) -> None:
        self._ram[key] = (data, mime, exp, engine)
        self._ram.move_to_end(key)
        while len(self._ram) > self.ram_items:
            self._ram.popitem(last=False)

    def _enforce_disk_budget(self) -> None:
        bins = sorted(self.cache_dir.glob("*.bin"), key=lambda p: p.stat().st_mtime)
        total = sum(p.stat().st_size for p in bins)
        while total > self.max_bytes and bins:
            oldest = bins.pop(0)
            try:
                total -= oldest.stat().st_size
                oldest.unlink(missing_ok=True)
                oldest.with_suffix(".json").unlink(missing_ok=True)
            except OSError:
                pass

    def clear(self, engine: str | None = None) -> int:
        removed = 0
        with self._lock:
            if engine is None:
                removed += len(self._ram)
                self._ram.clear()
                for p in self.cache_dir.glob("*"):
                    if p.is_file():
                        p.unlink(missing_ok=True)
                        removed += 1
            else:
                for k in list(self._ram.keys()):
                    if self._ram[k][3] == engine:
                        del self._ram[k]
                        removed += 1
                for mp in self.cache_dir.glob("*.json"):
                    try:
                        meta = json.loads(mp.read_text(encoding="utf-8"))
                        if meta.get("engine") == engine:
                            mp.unlink(missing_ok=True)
                            mp.with_suffix(".bin").unlink(missing_ok=True)
                            removed += 1
                    except Exception:
                        pass
        return removed

    def stats(self) -> dict[str, Any]:
        with self._lock:
            bins = list(self.cache_dir.glob("*.bin"))
            disk_bytes = sum(p.stat().st_size for p in bins if p.exists())
            total = self.hits + self.misses
            return {
                "enabled": self.enabled,
                "ram_entries": len(self._ram),
                "disk_entries": len(bins),
                "disk_mb": round(disk_bytes / (1024 * 1024), 2),
                "hits": self.hits,
                "misses": self.misses,
                "hit_rate_pct": round((self.hits / total) * 100, 1) if total else 0.0,
            }
