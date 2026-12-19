"""Log in to TikTok ONCE in the bot's Chrome profile (storage/tiktok_profile) so it can post.

    .venv\\Scripts\\python scripts\\tiktok_login.py

A Chrome window opens on the TikTok login page: log in by hand (QR from the app is easiest), solve
any check TikTok shows, then close the window. Run it again whenever the bot reports that TikTok
asks to log in / verify.
"""
from __future__ import annotations

import sys
import time
from pathlib import Path

ROOT_DIR = Path(__file__).resolve().parent.parent
if str(ROOT_DIR) not in sys.path:
    sys.path.insert(0, str(ROOT_DIR))

from dotenv import load_dotenv  # noqa: E402
from playwright.sync_api import sync_playwright  # noqa: E402

load_dotenv(ROOT_DIR / ".env")

from core import tiktok_web_uploader as tt  # noqa: E402


def main() -> int:
    sys.stdout.reconfigure(encoding="utf-8")
    print(f"Hồ sơ Chrome TikTok: {tt.profile_dir()}")
    print("Đăng nhập TikTok trong cửa sổ vừa mở, xong thì ĐÓNG cửa sổ.")
    with sync_playwright() as playwright:
        context = tt.launch(playwright, force_window=True)
        page = context.pages[0] if context.pages else context.new_page()
        page.goto(tt.LOGIN_URL, wait_until="domcontentloaded")
        logged_in = False
        try:
            while context.pages:
                cookies = context.cookies("https://www.tiktok.com")
                if not logged_in and any(c["name"] == "sessionid" and c["value"] for c in cookies):
                    logged_in = True
                    print("✅ Đã thấy phiên đăng nhập. Có thể đóng cửa sổ (hoặc mở TikTok Studio xem thử).")
                time.sleep(2)
        except Exception:  # noqa: BLE001 — window closed by hand
            pass
        try:
            context.close()
        except Exception:  # noqa: BLE001
            pass
    print("Đã lưu." if logged_in else "⚠️ Chưa thấy đăng nhập TikTok — chạy lại script để đăng nhập.")
    return 0 if logged_in else 1


if __name__ == "__main__":
    raise SystemExit(main())
