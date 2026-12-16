"""Save the current Antigravity session's LS address & CSRF token to storage/antigravity_bridge.json.

Run this command from inside an Antigravity agent session on whichever machine runs the bot:
    python scripts/save_antigravity_bridge.py
"""
from __future__ import annotations

import os
import sys
from pathlib import Path

ROOT_DIR = Path(__file__).resolve().parent.parent
if str(ROOT_DIR) not in sys.path:
    sys.path.insert(0, str(ROOT_DIR))

from core.antigravity_bridge import sync_bridge_from_env


def main() -> None:
    hook_mode = "--hook" in sys.argv[1:]
    res = sync_bridge_from_env()
    if hook_mode:
        # Antigravity SessionStart hook contract requires valid JSON on stdout.
        print("{}")
        return
    if not res["saved"]:
        print(
            "❌ Không thấy biến môi trường ANTIGRAVITY_LS_ADDRESS / ANTIGRAVITY_CSRF_TOKEN.\n"
            "Hãy chạy lệnh này TỪ BÊN TRONG phiên Antigravity đang mở trên máy đó."
        )
        raise SystemExit(1)
    print(res["message"])


if __name__ == "__main__":
    main()
