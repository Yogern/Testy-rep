"""Universal high-precision, low-CPU audio DSP pipeline.

Supports ANY speed in [0.01, 10.0], pitch shifting (-24..+24 semitones),
volume gain (0.0..3.0), sample rate conversion, and output encoding (mp3, wav, ogg, flac).
Uses FFmpeg with `-threads 1` and low OS scheduling priority (`nice`) to keep average CPU
well below Wispbyte's 15% threshold, and bypasses FFmpeg completely when no DSP is needed!
"""

from __future__ import annotations

import io
import math
import os
import shutil
import subprocess
import wave
from typing import Literal

import numpy as np

AudioFormat = Literal["mp3", "wav", "ogg", "flac"]

MIME_TYPES: dict[str, str] = {
    "mp3": "audio/mpeg",
    "wav": "audio/wav",
    "ogg": "audio/ogg",
    "flac": "audio/flac",
}

FFMPEG_BIN = shutil.which("ffmpeg")


def clamp(val: float, lo: float, hi: float) -> float:
    return max(lo, min(hi, float(val)))


def _build_atempo_chain(factor: float) -> list[str]:
    """Decompose any positive speed factor (0.01..10.0+) into valid FFmpeg atempo stages (0.5..2.0)."""
    filters: list[str] = []
    remaining = float(factor)
    while remaining > 2.0 + 1e-6:
        filters.append("atempo=2.0")
        remaining /= 2.0
    while remaining < 0.5 - 1e-6:
        filters.append("atempo=0.5")
        remaining /= 0.5
    if abs(remaining - 1.0) > 1e-4:
        filters.append(f"atempo={remaining:.6f}")
    return filters


def float32_to_wav_bytes(samples: np.ndarray, sample_rate: int) -> bytes:
    """Convert mono float32 numpy array [-1, 1] into PCM-16 WAV bytes."""
    arr = np.asarray(samples, dtype=np.float32)
    if arr.ndim > 1:
        arr = arr.mean(axis=-1)
    arr = np.clip(arr, -1.0, 1.0)
    pcm16 = (arr * 32767.0).astype(np.int16)
    buf = io.BytesIO()
    with wave.open(buf, "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(int(sample_rate))
        wf.writeframes(pcm16.tobytes())
    return buf.getvalue()


def process_audio(
    audio_bytes: bytes,
    input_format: str = "wav",
    output_format: str = "mp3",
    speed: float = 1.0,
    pitch_semitones: float = 0.0,
    volume: float = 1.0,
    sample_rate: int | None = None,
    cpu_threads: int = 1,
) -> tuple[bytes, str]:
    """Apply universal speed (0.01..10.0), pitch (-24..+24 st), volume (0..3), and transcode."""
    out_fmt = output_format.lower() if output_format.lower() in MIME_TYPES else "mp3"
    speed = clamp(speed, 0.01, 10.0)
    pitch_semitones = clamp(pitch_semitones, -24.0, 24.0)
    volume = clamp(volume, 0.0, 3.0)

    # Zero-CPU fast path: skip FFmpeg completely when input already matches output!
    needs_dsp = (
        abs(speed - 1.0) > 1e-3
        or abs(pitch_semitones) > 1e-3
        or abs(volume - 1.0) > 1e-3
        or sample_rate is not None
        or input_format.lower() != out_fmt
    )
    if not needs_dsp:
        return audio_bytes, MIME_TYPES[out_fmt]

    if FFMPEG_BIN:
        return _process_ffmpeg(
            audio_bytes,
            input_format=input_format,
            output_format=out_fmt,
            speed=speed,
            pitch_semitones=pitch_semitones,
            volume=volume,
            sample_rate=sample_rate,
            cpu_threads=max(1, int(cpu_threads)),
        )

    return _process_python_fallback(
        audio_bytes,
        speed=speed,
        pitch_semitones=pitch_semitones,
        volume=volume,
        target_sr=sample_rate,
    )


def _lower_priority() -> None:
    try:
        os.nice(10)
    except Exception:
        pass


def _process_ffmpeg(
    audio_bytes: bytes,
    input_format: str,
    output_format: str,
    speed: float,
    pitch_semitones: float,
    volume: float,
    sample_rate: int | None,
    cpu_threads: int = 1,
) -> tuple[bytes, str]:
    base_sr = sample_rate or 24000
    af_parts: list[str] = []

    effective_tempo = speed
    if abs(pitch_semitones) > 1e-3:
        pitch_ratio = math.pow(2.0, pitch_semitones / 12.0)
        af_parts.append(f"aresample={base_sr}")
        af_parts.append(f"asetrate={int(round(base_sr * pitch_ratio))}")
        af_parts.append(f"aresample={base_sr}")
        effective_tempo = speed / pitch_ratio

    if abs(effective_tempo - 1.0) > 1e-3:
        af_parts.extend(_build_atempo_chain(effective_tempo))

    if abs(volume - 1.0) > 1e-3:
        af_parts.append(f"volume={volume:.4f}")

    cmd = [
        FFMPEG_BIN,
        "-hide_banner",
        "-loglevel",
        "error",
        "-y",
        "-threads",
        str(cpu_threads),
    ]
    if input_format:
        cmd += ["-f", input_format]
    cmd += ["-i", "pipe:0"]

    if af_parts:
        cmd += ["-af", ",".join(af_parts)]

    if sample_rate:
        cmd += ["-ar", str(int(sample_rate))]

    if output_format == "mp3":
        cmd += ["-c:a", "libmp3lame", "-q:a", "3", "-f", "mp3", "pipe:1"]
    elif output_format == "ogg":
        cmd += ["-c:a", "libopus", "-b:a", "96k", "-f", "ogg", "pipe:1"]
    elif output_format == "flac":
        cmd += ["-c:a", "flac", "-compression_level", "3", "-f", "flac", "pipe:1"]
    else:
        cmd += ["-c:a", "pcm_s16le", "-f", "wav", "pipe:1"]

    proc = subprocess.run(
        cmd,
        input=audio_bytes,
        capture_output=True,
        timeout=120,
        preexec_fn=_lower_priority if os.name == "posix" else None,
    )
    if proc.returncode != 0 or not proc.stdout:
        err = proc.stderr.decode("utf-8", errors="replace").strip()
        raise RuntimeError(f"FFmpeg DSP error: {err or 'empty output'}")
    return proc.stdout, MIME_TYPES[output_format]


def _process_python_fallback(
    audio_bytes: bytes,
    speed: float,
    pitch_semitones: float,
    volume: float,
    target_sr: int | None,
) -> tuple[bytes, str]:
    try:
        with wave.open(io.BytesIO(audio_bytes), "rb") as wf:
            sr = wf.getframerate()
            ch = wf.getnchannels()
            sw = wf.getsampwidth()
            raw = wf.readframes(wf.getnframes())
    except Exception:
        return audio_bytes, "audio/mpeg"

    dtype = np.int16 if sw == 2 else np.int8
    arr = np.frombuffer(raw, dtype=dtype).astype(np.float32)
    if sw == 2:
        arr /= 32768.0
    if ch > 1:
        arr = arr.reshape(-1, ch).mean(axis=1)

    factor = speed * math.pow(2.0, pitch_semitones / 12.0)
    if abs(factor - 1.0) > 1e-3 and len(arr) > 4:
        new_len = max(16, int(len(arr) / factor))
        x_old = np.linspace(0.0, 1.0, len(arr))
        x_new = np.linspace(0.0, 1.0, new_len)
        arr = np.interp(x_new, x_old, arr).astype(np.float32)

    if abs(volume - 1.0) > 1e-3:
        arr = np.clip(arr * volume, -1.0, 1.0)

    out_sr = target_sr or sr
    return float32_to_wav_bytes(arr, out_sr), "audio/wav"
