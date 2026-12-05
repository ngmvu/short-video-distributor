"""Open Chrome so you can log into Facebook once and save the Playwright session.

Usage:
    python scripts/save_facebook_auth.py

After logging in (and switching to your Fanpage if you want Reels posted to that Page),
return to this terminal and press Enter to save storage/facebook_profile & storage/facebook_auth.json.
"""
from __future__ import annotations

import sys
from pathlib import Path

ROOT_DIR = Path(__file__).resolve().parent.parent
if str(ROOT_DIR) not in sys.path:
    sys.path.insert(0, str(ROOT_DIR))

from playwright.sync_api import sync_playwright

from core.facebook_uploader import facebook_auth_file, facebook_profile_dir


def main() -> None:
    profile_dir = facebook_profile_dir()
    auth_file = facebook_auth_file()
    profile_dir.mkdir(parents=True, exist_ok=True)
    auth_file.parent.mkdir(parents=True, exist_ok=True)

    print(f"Đang mở Chrome với profile Facebook: {profile_dir}")
    print("1. Hãy đăng nhập Facebook trong cửa sổ Chrome vừa mở.")
    print("2. Nếu muốn đăng lên Fanpage, hãy bấm chuyển sang Fanpage đó.")
    print("3. Quay lại cửa sổ này và nhấn Enter để lưu phiên đăng nhập.\n")

    with sync_playwright() as p:
        context = p.chromium.launch_persistent_context(
            user_data_dir=str(profile_dir),
            channel="chrome",
            headless=False,
            chromium_sandbox=True,
            no_viewport=True,
        )
        page = context.pages[0] if context.pages else context.new_page()
        page.goto("https://www.facebook.com/", wait_until="domcontentloaded", timeout=60_000)
        try:
            input(">>> Nhấn Enter sau khi đã đăng nhập Facebook xong: ")
        except EOFError:
            pass
        context.storage_state(path=str(auth_file))
        context.close()

    print(f"\n✅ Đã lưu phiên Facebook Playwright tại:\n- Profile: {profile_dir}\n- Auth: {auth_file}")


if __name__ == "__main__":
    main()
