"""Lightweight Real-Time Event Broker (SSE) and Low-Overhead CPU/RAM Telemetry."""

from __future__ import annotations

import asyncio
import json
import os
import resource
import time
from typing import Any, AsyncIterator


class EventBroker:
    """Zero-polling async pub/sub broadcaster for real-time UI updates via SSE."""

    def __init__(self) -> None:
        self._subscribers: set[asyncio.Queue[dict[str, Any]]] = set()

    def publish(self, event_type: str, data: dict[str, Any] | None = None) -> None:
        payload = {"type": event_type, "ts": time.time(), "data": data or {}}
        dead: list[asyncio.Queue[dict[str, Any]]] = []
        for q in list(self._subscribers):
            try:
                q.put_nowait(payload)
            except asyncio.QueueFull:
                try:
                    q.get_nowait()
                    q.put_nowait(payload)
                except Exception:
                    dead.append(q)
            except Exception:
                dead.append(q)
        for q in dead:
            self._subscribers.discard(q)

    async def subscribe(self) -> AsyncIterator[str]:
        q: asyncio.Queue[dict[str, Any]] = asyncio.Queue(maxsize=32)
        self._subscribers.add(q)
        try:
            yield f"event: connected\ndata: {json.dumps({'ts': time.time()})}\n\n"
            while True:
                try:
                    msg = await asyncio.wait_for(q.get(), timeout=15.0)
                    yield f"event: {msg['type']}\ndata: {json.dumps(msg, ensure_ascii=False)}\n\n"
                except asyncio.TimeoutError:
                    yield f"event: ping\ndata: {json.dumps({'ts': time.time()})}\n\n"
        finally:
            self._subscribers.discard(q)


class ProcessTelemetry:
    """Tracks process average CPU% and RSS RAM with near-zero overhead."""

    def __init__(self) -> None:
        self._last_wall = time.monotonic()
        self._last_cpu = time.process_time()
        self._last_pct = 0.0

    def sample(self) -> dict[str, Any]:
        now_wall = time.monotonic()
        now_cpu = time.process_time()
        dt = now_wall - self._last_wall
        if dt >= 1.0:
            dcpu = now_cpu - self._last_cpu
            self._last_pct = round(max(0.0, min(100.0, (dcpu / dt) * 100.0)), 1)
            self._last_wall = now_wall
            self._last_cpu = now_cpu

        # RSS memory in MB (Linux ru_maxrss is in KB)
        rss_mb = 0.0
        try:
            with open("/proc/self/status", "r", encoding="utf-8") as f:
                for line in f:
                    if line.startswith("VmRSS:"):
                        rss_mb = round(int(line.split()[1]) / 1024.0, 1)
                        break
        except Exception:
            rss_mb = round(resource.getrusage(resource.RUSAGE_SELF).ru_maxrss / 1024.0, 1)

        return {
            "cpu_percent": self._last_pct,
            "ram_rss_mb": rss_mb,
            "pid": os.getpid(),
        }


EVENTS = EventBroker()
TELEMETRY = ProcessTelemetry()
