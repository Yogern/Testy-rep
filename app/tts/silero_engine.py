"""Silero TTS ONNX engine (https://github.com/some1-in-here/silero-tts-onnx).

Torch-free Silero TTS v5 / v5_6_ru running on ONNX Runtime (~25x realtime on CPU, 48 kHz).
Uses direct GitHub archive pip install (no `git` binary needed on Wispbyte containers!)
and resilient GitHub Releases + HTML expanded_assets fallback downloader (immune to shared-IP 403 API limits).
"""

from __future__ import annotations

import asyncio
import importlib
import importlib.util
import os
import re
import shutil
import tarfile
import zipfile
from pathlib import Path
from typing import Any

import httpx
import numpy as np

from ..audio_dsp import MIME_TYPES, float32_to_wav_bytes, process_audio
from .base import SynthesisParams, TTSEngine, VoiceInfo

SILERO_REPO = "some1-in-here/silero-tts-onnx"
HTTP_HEADERS = {
    "User-Agent": "VoxGlass-TTS/2.0 (+https://github.com/some1-in-here/silero-tts-onnx)",
    "Accept": "application/vnd.github+json",
}

SILERO_SPEAKERS: list[dict[str, str]] = [
    {"id": "xenia", "name": "Ксения (RU, 48 kHz ONNX)", "gender": "Female"},
    {"id": "baya", "name": "Бая (RU, 48 kHz ONNX)", "gender": "Female"},
    {"id": "kseniya", "name": "Ксения Classic (RU, 48 kHz ONNX)", "gender": "Female"},
    {"id": "aidar", "name": "Айдар (RU, 48 kHz ONNX)", "gender": "Male"},
    {"id": "eugene", "name": "Евгений (RU, 48 kHz ONNX)", "gender": "Male"},
]

SILERO_MODEL_SETS: list[dict[str, Any]] = [
    {
        "id": "v5_6_ru",
        "name": "Silero v5_6_ru ONNX (рекомендуется, ударения + интонация)",
        "language": "ru-RU",
        "size_mb": 307,
    },
    {
        "id": "v5_ru",
        "name": "Silero v5_ru ONNX (классический)",
        "language": "ru-RU",
        "size_mb": 307,
    },
]


def _split_russian_chunks(text: str, max_chars: int = 850) -> list[str]:
    text = text.strip()
    if len(text) <= max_chars:
        return [text]
    sentences = re.split(r"(?<=[.!?…])\s+", text)
    chunks: list[str] = []
    cur = ""
    for sent in sentences:
        if len(cur) + len(sent) + 1 <= max_chars:
            cur = f"{cur} {sent}".strip()
        else:
            if cur:
                chunks.append(cur)
            if len(sent) <= max_chars:
                cur = sent
            else:
                for i in range(0, len(sent), max_chars):
                    chunks.append(sent[i : i + max_chars])
                cur = ""
    if cur:
        chunks.append(cur)
    return chunks or [text]


def _safe_extract_zip(zip_path: Path, dest_dir: Path) -> None:
    dest_resolved = dest_dir.resolve()
    with zipfile.ZipFile(zip_path, "r") as zf:
        for member in zf.infolist():
            target = (dest_dir / member.filename).resolve()
            if not str(target).startswith(str(dest_resolved)):
                continue
            zf.extract(member, dest_dir)


def _safe_extract_tar(tar_path: Path, dest_dir: Path) -> None:
    dest_resolved = dest_dir.resolve()
    with tarfile.open(tar_path, "r:*") as tf:
        for member in tf.getmembers():
            target = (dest_dir / member.name).resolve()
            if not str(target).startswith(str(dest_resolved)):
                continue
            tf.extract(member, dest_dir)


class SileroOnnxEngine(TTSEngine):
    engine_id = "silero"
    display_name = "Silero TTS ONNX (v5_6_ru, без PyTorch)"
    repo_url = f"https://github.com/{SILERO_REPO}"
    # Direct archive URL works even when `git` is NOT installed in Wispbyte Python container!
    pip_spec = f"https://github.com/{SILERO_REPO}/archive/refs/heads/master.zip"
    import_name = "silero_onnx"
    description = "Лучший русский офлайн-TTS 48 kHz на ONNX Runtime без PyTorch (~25x быстрее реального времени)."
    approx_disk_mb = "~307 MB"

    def is_installed(self) -> bool:
        importlib.invalidate_caches()
        return importlib.util.find_spec(self.import_name) is not None

    def _has_onnx_files(self) -> bool:
        return any(self.models_dir.rglob("*.onnx"))

    def _resolved_model_dir(self) -> Path:
        # Find directory containing the largest number of .onnx files
        counts: dict[Path, int] = {}
        for p in self.models_dir.rglob("*.onnx"):
            counts[p.parent] = counts.get(p.parent, 0) + 1
        if counts:
            return max(counts, key=lambda k: counts[k])
        return self.models_dir

    def list_downloadable_models(self) -> list[dict[str, Any]]:
        has_files = self._has_onnx_files()
        return [
            {**m, "engine": self.engine_id, "installed": has_files}
            for m in SILERO_MODEL_SETS
        ]

    async def list_voices(self) -> list[VoiceInfo]:
        ready = self._has_onnx_files()
        return [
            VoiceInfo(
                id=s["id"],
                name=s["name"],
                language="ru-RU",
                gender=s["gender"],
                engine=self.engine_id,
                installed=ready,
                size_mb=307.0,
            )
            for s in SILERO_SPEAKERS
        ]

    def _discover_release_assets(self, client: httpx.Client) -> list[tuple[str, str]]:
        """Discover (filename, download_url) pairs via GitHub API with HTML fallback (immune to 403 IP rate limits)."""
        headers = dict(HTTP_HEADERS)
        gh_token = os.environ.get("GITHUB_TOKEN", "").strip()
        if gh_token:
            headers["Authorization"] = f"Bearer {gh_token}"

        # Strategy 1: GitHub Releases REST API (check up to 10 recent releases, not only latest!)
        try:
            r = client.get(f"https://api.github.com/repos/{SILERO_REPO}/releases?per_page=10", headers=headers)
            if r.status_code == 200:
                releases = r.json()
                for rel in releases:
                    assets = [
                        (a["name"], a["browser_download_url"])
                        for a in rel.get("assets", [])
                        if a.get("name") and a.get("browser_download_url")
                    ]
                    if assets:
                        return assets
        except Exception:
            pass

        # Strategy 2: Public HTML Releases + expanded_assets (NO 60/hr GitHub API rate limit!)
        html_headers = {"User-Agent": HTTP_HEADERS["User-Agent"], "Accept": "text/html"}
        r_html = client.get(f"https://github.com/{SILERO_REPO}/releases", headers=html_headers)
        r_html.raise_for_status()
        tags = re.findall(rf"/{re.escape(SILERO_REPO)}/releases/tag/([^\"'<>?#/]+)", r_html.text)
        seen_tags: list[str] = []
        for t in tags:
            if t not in seen_tags:
                seen_tags.append(t)

        for tag in seen_tags[:6]:
            r_exp = client.get(
                f"https://github.com/{SILERO_REPO}/releases/expanded_assets/{tag}",
                headers=html_headers,
            )
            if r_exp.status_code != 200:
                continue
            hrefs = re.findall(
                rf'href="(/{re.escape(SILERO_REPO)}/releases/download/[^"]+)"',
                r_exp.text,
            )
            assets = []
            for h in hrefs:
                url = "https://github.com" + h
                name = h.rsplit("/", 1)[-1]
                assets.append((name, url))
            if assets:
                return assets
        return []

    def _download_file(self, client: httpx.Client, url: str, dest: Path) -> int:
        part = dest.with_suffix(dest.suffix + ".part")
        total = 0
        try:
            with client.stream("GET", url, headers={"User-Agent": HTTP_HEADERS["User-Agent"]}) as resp:
                resp.raise_for_status()
                with open(part, "wb") as f:
                    for chunk in resp.iter_bytes(1024 * 256):
                        f.write(chunk)
                        total += len(chunk)
            part.replace(dest)
            return total
        except Exception:
            part.unlink(missing_ok=True)
            raise

    def download_model(self, model_id: str = "v5_6_ru") -> dict[str, Any]:
        """Download prebuilt ONNX weights from GitHub Releases (with HTML fallback) or direct URL."""
        self.models_dir.mkdir(parents=True, exist_ok=True)
        try:
            with httpx.Client(timeout=httpx.Timeout(connect=20.0, read=180.0, write=60.0, pool=30.0), follow_redirects=True) as client:
                # Direct custom URL support
                if model_id.startswith(("http://", "https://")):
                    fname = model_id.rsplit("/", 1)[-1].split("?")[0] or "silero_models.zip"
                    dest = self.models_dir / fname
                    total_bytes = self._download_file(client, model_id, dest)
                    self._extract_if_archive(dest)
                else:
                    assets = self._discover_release_assets(client)
                    if not assets:
                        return {
                            "ok": False,
                            "message": (
                                "Не удалось найти готовые файлы моделей в релизах some1-in-here/silero-tts-onnx. "
                                "Проверьте интернет-доступ сервера к GitHub или укажите прямую ссылку на ZIP в поле модели."
                            ),
                        }

                    # Pick best archive matching model_id, else combined archive, else all individual model files
                    archives = [(n, u) for n, u in assets if n.lower().endswith((".zip", ".tar.gz", ".tgz", ".tar.bz2"))]
                    chosen_archive = None
                    for n, u in archives:
                        if model_id.lower() in n.lower():
                            chosen_archive = (n, u)
                            break
                    if chosen_archive is None and archives:
                        chosen_archive = archives[0]

                    total_bytes = 0
                    if chosen_archive:
                        fname, url = chosen_archive
                        dest = self.models_dir / fname
                        total_bytes = self._download_file(client, url, dest)
                        self._extract_if_archive(dest)
                    else:
                        model_files = [
                            (n, u)
                            for n, u in assets
                            if n.lower().endswith((".onnx", ".json", ".txt", ".bin", ".npz", ".model"))
                        ]
                        if not model_files:
                            return {"ok": False, "message": "В релизе нет поддерживаемых файлов (.zip/.onnx)."}
                        for fname, url in model_files:
                            # If model_id is v5_6_ru or v5_ru, skip files clearly belonging only to the other version
                            low = fname.lower()
                            if model_id == "v5_6_ru" and "v5_ru" in low and "v5_6_ru" not in low:
                                continue
                            if model_id == "v5_ru" and "v5_6_ru" in low:
                                continue
                            dest = self.models_dir / fname
                            total_bytes += self._download_file(client, url, dest)

                if not self._has_onnx_files():
                    return {
                        "ok": False,
                        "message": "Файлы скачались, но .onnx модели внутри не обнаружены. Попробуйте другую сборку.",
                    }

                resolved = self._resolved_model_dir()
                return {
                    "ok": True,
                    "message": f"Модели Silero ONNX ({model_id}) успешно загружены ({total_bytes / (1024*1024):.1f} МБ).",
                    "local_path": str(resolved),
                    "size_bytes": total_bytes,
                }
        except Exception as exc:
            return {"ok": False, "message": f"Ошибка загрузки Silero ONNX: {exc}"}

    def _extract_if_archive(self, path: Path) -> None:
        low = path.name.lower()
        if low.endswith(".zip"):
            _safe_extract_zip(path, self.models_dir)
            path.unlink(missing_ok=True)
        elif low.endswith((".tar.gz", ".tgz", ".tar.bz2")):
            _safe_extract_tar(path, self.models_dir)
            path.unlink(missing_ok=True)

    def remove_model(self, model_id: str) -> dict[str, Any]:
        self.cache.clear()
        if self.models_dir.exists():
            shutil.rmtree(self.models_dir, ignore_errors=True)
            self.models_dir.mkdir(parents=True, exist_ok=True)
        return {"ok": True, "message": "Файлы моделей Silero ONNX полностью удалены с диска."}

    def _load_tts(self, version: str = "v5_6_ru") -> Any:
        cache_key = f"silero:{version}"
        cached = self.cache.get(cache_key)
        if cached is not None:
            return cached
        if not self._has_onnx_files():
            raise RuntimeError(
                "Модели Silero ONNX не загружены. Загрузите их в Админке -> Движки или: engine download silero v5_6_ru"
            )
        from silero_onnx import SileroTTS

        model_dir = str(self._resolved_model_dir())
        try:
            tts = SileroTTS(model_dir=model_dir, version=version)
        except Exception:
            tts = SileroTTS(model_dir=model_dir)
        self.cache.put(cache_key, tts)
        return tts

    def _synthesize_sync(self, params: SynthesisParams) -> bytes:
        speaker = params.voice.strip().lower()
        valid_speakers = {s["id"] for s in SILERO_SPEAKERS}
        if speaker not in valid_speakers:
            speaker = "xenia"
        tts = self._load_tts("v5_6_ru")

        if params.ssml:
            text_in = params.text.strip()
            if not text_in.startswith("<speak>"):
                text_in = f"<speak>{text_in}</speak>"
            audio, sr = tts.synthesize(text_in, speaker=speaker, ssml=True)
            full_audio = np.asarray(audio, dtype=np.float32)
            sample_rate = int(sr) if sr else 48000
        else:
            chunks = _split_russian_chunks(params.text, max_chars=850)
            parts: list[np.ndarray] = []
            sample_rate = 48000
            for ch in chunks:
                audio, sr = tts.synthesize(ch, speaker=speaker)
                if sr:
                    sample_rate = int(sr)
                parts.append(np.asarray(audio, dtype=np.float32))
            full_audio = np.concatenate(parts) if len(parts) > 1 else parts[0]

        wav_bytes = float32_to_wav_bytes(full_audio, sample_rate)
        out_bytes, _ = process_audio(
            wav_bytes,
            input_format="wav",
            output_format=params.output_format,
            speed=params.speed,
            pitch_semitones=params.pitch,
            volume=params.volume,
            sample_rate=params.sample_rate,
        )
        return out_bytes

    async def synthesize(self, params: SynthesisParams) -> tuple[bytes, str]:
        if not self.is_installed():
            raise RuntimeError("Пакет silero-tts-onnx не установлен. Установите: engine install silero")
        out_bytes = await asyncio.to_thread(self._synthesize_sync, params)
        out_fmt = params.output_format.lower() if params.output_format.lower() in MIME_TYPES else "mp3"
        return out_bytes, MIME_TYPES[out_fmt]
