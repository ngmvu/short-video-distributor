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

from core.antigravity_bridge import BRIDGE_FILE, save_bridge_config


def main() -> None:
    addr = os.environ.get("ANTIGRAVITY_LS_ADDRESS", "").strip()
    token = os.environ.get("ANTIGRAVITY_CSRF_TOKEN", "").strip()
    project_id = os.environ.get("ANTIGRAVITY_PROJECT_ID", "").strip()
    if not addr or not token:
        print(
            "❌ Không thấy biến môi trường ANTIGRAVITY_LS_ADDRESS / ANTIGRAVITY_CSRF_TOKEN.\n"
            "Hãy chạy lệnh này TỪ BÊN TRONG phiên Antigravity đang mở trên máy đó."
        )
        raise SystemExit(1)
    save_bridge_config(addr, token, project_id)
    print(f"✅ Đã lưu kết nối Antigravity ({addr}) vào {BRIDGE_FILE}")


if __name__ == "__main__":
    main()
