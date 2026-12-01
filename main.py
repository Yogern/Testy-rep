#!/usr/bin/env python3
"""VoxGlass TTS Gateway — Wispbyte.com Production Entrypoint.

Starts the FastAPI/Uvicorn ASGI server on Wispbyte's SERVER_PORT (or PORT / 8080)
and launches the live interactive stdin Wispbyte Console in a background thread.
"""

from __future__ import annotations

import os
import sys

import uvicorn

from app.config import APP_NAME, APP_VERSION, get_host, get_port
from app.console import ConsoleProcessor, start_stdin_console_thread
from app.database import Database
from app.server import create_app
from app.tts.manager import TTSManager


def main() -> None:
    db = Database()
    tts_manager = TTSManager(db)
    app = create_app(db=db, tts_manager=tts_manager)

    host = get_host()
    port = get_port()

    print(
        f"\n============================================================\n"
        f"  {APP_NAME} v{APP_VERSION} — Neural TTS Gateway & Liquid Glass Studio\n"
        f"  Listening on: http://{host}:{port}\n"
        f"  Engines: Edge TTS | Piper1-GPL | Silero ONNX | Sherpa-ONNX\n"
        f"============================================================",
        flush=True,
    )

    if os.environ.get("VOXGLASS_NO_CONSOLE", "").lower() not in ("1", "true"):
        processor = ConsoleProcessor(db=db, tts_manager=tts_manager)
        start_stdin_console_thread(processor)

    uvicorn.run(
        app,
        host=host,
        port=port,
        log_level=os.environ.get("VOXGLASS_LOG_LEVEL", "info"),
        proxy_headers=True,
        forwarded_allow_ips="*",
    )


if __name__ == "__main__":
    try:
        main()
    except KeyboardInterrupt:
        sys.exit(0)
