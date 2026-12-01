#!/usr/bin/env python3
"""VoxGlass Standalone CLI (identical to the live Wispbyte Console).

Examples:
  python cli.py superadmin create root MyStrongPass123!
  python cli.py web enable 5m
  python cli.py api disable
  python cli.py engine install piper
  python cli.py engine download piper ru_RU-irina-medium
  python cli.py status
"""

from __future__ import annotations

import shlex
import sys

from app.console import ConsoleProcessor
from app.database import Database
from app.tts.manager import TTSManager


def main() -> None:
    db = Database()
    tts = TTSManager(db)
    proc = ConsoleProcessor(db=db, tts_manager=tts)

    if len(sys.argv) > 1:
        line = " ".join(shlex.quote(a) for a in sys.argv[1:])
        out = proc.execute(line)
        if out:
            print(out)
        return

    print("VoxGlass Interactive CLI. Введите 'help' для списка команд, 'exit' для выхода.")
    while True:
        try:
            raw = input("voxglass> ")
        except (EOFError, KeyboardInterrupt):
            print()
            break
        if raw.strip().lower() in ("exit", "quit", "q"):
            break
        out = proc.execute(raw)
        if out:
            print(out)


if __name__ == "__main__":
    main()
