"""Normalize a script JSON written by Antigravity and push it to Telegram for Flow video creation.

Usage:
    python scripts/push_script_to_telegram.py storage/antigravity_out_<id>.json
"""
from __future__ import annotations

import asyncio
import json
import sys
from pathlib import Path

ROOT_DIR = Path(__file__).resolve().parent.parent
if str(ROOT_DIR) not in sys.path:
    sys.path.insert(0, str(ROOT_DIR))

from core.antigravity_bridge import normalize_antigravity_ideas
from core.tele.approval_bot import send_draft_ideas


def main() -> None:
    if len(sys.argv) < 2:
        print("Usage: python scripts/push_script_to_telegram.py <script_json_path>")
        raise SystemExit(2)
    json_path = Path(sys.argv[1])
    raw = json.loads(json_path.read_text(encoding="utf-8"))
    ideas = normalize_antigravity_ideas(raw)
    asyncio.run(send_draft_ideas(ideas))
    try:
        json_path.unlink(missing_ok=True)
    except OSError:
        pass
    print(f"✅ Đã gửi {len(ideas)} kịch bản lên Telegram thành công.")


if __name__ == "__main__":
    main()
