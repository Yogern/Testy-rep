"""Microsoft Edge Neural TTS engine (https://github.com/rany2/edge-tts).

Zero local model disk usage, ~300+ high-quality neural voices, async streaming.
Uses edge-tts v7+ native Communicate(text, voice, rate, volume, pitch) parameters
combined with universal DSP for extreme speeds (0.01x..10.0x) and pitch shifts.
"""

from __future__ import annotations

import io
import time
from typing import Any

from ..audio_dsp import clamp, process_audio
from .base import SynthesisParams, TTSEngine, VoiceInfo

CURATED_FALLBACK_VOICES: list[VoiceInfo] = [
    VoiceInfo("ru-RU-SvetlanaNeural", "Светлана (RU, Neural)", "ru-RU", "Female", "edge"),
    VoiceInfo("ru-RU-DmitryNeural", "Дмитрий (RU, Neural)", "ru-RU", "Male", "edge"),
    VoiceInfo("en-US-AriaNeural", "Aria (EN-US, Neural)", "en-US", "Female", "edge"),
    VoiceInfo("en-US-GuyNeural", "Guy (EN-US, Neural)", "en-US", "Male", "edge"),
    VoiceInfo("en-US-AndrewMultilingualNeural", "Andrew Multilingual (EN-US)", "en-US", "Male", "edge"),
    VoiceInfo("en-US-EmmaMultilingualNeural", "Emma Multilingual (EN-US)", "en-US", "Female", "edge"),
    VoiceInfo("en-GB-SoniaNeural", "Sonia (EN-GB, Neural)", "en-GB", "Female", "edge"),
    VoiceInfo("de-DE-KatjaNeural", "Katja (DE, Neural)", "de-DE", "Female", "edge"),
    VoiceInfo("fr-FR-DeniseNeural", "Denise (FR, Neural)", "fr-FR", "Female", "edge"),
    VoiceInfo("es-ES-ElviraNeural", "Elvira (ES, Neural)", "es-ES", "Female", "edge"),
    VoiceInfo("ja-JP-NanamiNeural", "Nanami (JA, Neural)", "ja-JP", "Female", "edge"),
    VoiceInfo("zh-CN-XiaoxiaoNeural", "Xiaoxiao (ZH, Neural)", "zh-CN", "Female", "edge"),
    VoiceInfo("uk-UA-PolinaNeural", "Polina (UK, Neural)", "uk-UA", "Female", "edge"),
]


class EdgeTTSEngine(TTSEngine):
    engine_id = "edge"
    display_name = "Edge TTS (Microsoft Neural)"
    repo_url = "https://github.com/rany2/edge-tts"
    pip_spec = "edge-tts>=7.0.0"
    description = "300+ нейросетевых голосов Microsoft Edge. 0 МБ на диске, почти 0 ОЗУ, мгновенный синтез."
    approx_disk_mb = "~2 MB"

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        self._voices_cache: list[VoiceInfo] = []
        self._voices_cached_at: float = 0.0

    def is_installed(self) -> bool:
        import importlib, importlib.util
        importlib.invalidate_caches()
        return importlib.util.find_spec('edge_tts') is not None

    async def list_voices(self) -> list[VoiceInfo]:
        now = time.monotonic()
        if self._voices_cache and (now - self._voices_cached_at) < 3600:
            return self._voices_cache
        if not self.is_installed():
            return CURATED_FALLBACK_VOICES
        try:
            import edge_tts

            raw_voices = await edge_tts.list_voices()
            parsed: list[VoiceInfo] = []
            for v in raw_voices:
                short_name = v.get("ShortName", "")
                if not short_name:
                    continue
                locale = v.get("Locale", "multi")
                friendly = v.get("FriendlyName") or short_name
                gender = v.get("Gender", "unknown")
                parsed.append(
                    VoiceInfo(
                        id=short_name,
                        name=f"{short_name} — {friendly.split(' - ')[0]}",
                        language=locale,
                        gender=gender,
                        engine=self.engine_id,
                        installed=True,
                    )
                )
            if parsed:
                # Put Russian & English voices at the top for convenience
                parsed.sort(key=lambda x: (0 if x.language.startswith("ru") else (1 if x.language.startswith("en") else 2), x.id))
                self._voices_cache = parsed
                self._voices_cached_at = now
                return parsed
        except Exception:
            pass
        return CURATED_FALLBACK_VOICES

    async def synthesize(self, params: SynthesisParams) -> tuple[bytes, str]:
        if not self.is_installed():
            raise RuntimeError("Движок edge-tts не установлен. Установите его в админке или консоли: engine install edge")
        import edge_tts

        voice = params.voice.strip() or "ru-RU-SvetlanaNeural"
        speed = clamp(params.speed, 0.01, 10.0)
        pitch = clamp(params.pitch, -24.0, 24.0)
        volume = clamp(params.volume, 0.0, 3.0)

        # Use native Edge rate/pitch when inside comfortable neural range, delegate extreme ranges to FFmpeg DSP
        native_rate_str = "+0%"
        dsp_speed = speed
        if 0.5 <= speed <= 2.0:
            pct = int(round((speed - 1.0) * 100))
            native_rate_str = f"{pct:+d}%"
            dsp_speed = 1.0

        native_pitch_str = "+0Hz"
        dsp_pitch = pitch
        if -6.0 <= pitch <= 6.0 and abs(pitch) > 0.05:
            hz = int(round(pitch * 8))
            native_pitch_str = f"{hz:+d}Hz"
            dsp_pitch = 0.0

        comm = edge_tts.Communicate(
            text=params.text,
            voice=voice,
            rate=native_rate_str,
            pitch=native_pitch_str,
            volume="+0%",
        )
        buf = io.BytesIO()
        async for chunk in comm.stream():
            if chunk.get("type") == "audio":
                buf.write(chunk["data"])
        raw_mp3 = buf.getvalue()
        if not raw_mp3:
            raise RuntimeError("Edge TTS вернул пустой аудиопоток. Проверьте голос и текст.")

        return process_audio(
            raw_mp3,
            input_format="mp3",
            output_format=params.output_format,
            speed=dsp_speed,
            pitch_semitones=dsp_pitch,
            volume=volume,
            sample_rate=params.sample_rate,
        )
