from __future__ import annotations

import argparse
import sys
from pathlib import Path

from google_auth_oauthlib.flow import InstalledAppFlow

ROOT_DIR = Path(__file__).resolve().parent.parent
if str(ROOT_DIR) not in sys.path:
    sys.path.insert(0, str(ROOT_DIR))

from core.config import setting_path
from core.youtube.uploader import (
    YOUTUBE_CHANNEL_KIDS,
    YOUTUBE_CHANNEL_MAIN,
    YOUTUBE_SCOPES,
    youtube_token_file,
)


def authorize(channel: str = YOUTUBE_CHANNEL_MAIN) -> Path:
    """Sign in a YouTube channel in the browser and save its OAuth token.
    main → YOUTUBE_TOKEN_FILE (yt_token.json); kids → YOUTUBE_KIDS_TOKEN_FILE (yt_token_kids.json)."""
    client_file = setting_path("YOUTUBE_CLIENT_SECRETS_FILE", "client_secret.json")
    token_file = youtube_token_file(channel)
    if not client_file.is_file():
        raise FileNotFoundError(f"YouTube OAuth client file not found: {client_file}")
    if channel == YOUTUBE_CHANNEL_KIDS:
        print("🧒 Đăng nhập KÊNH YOUTUBE THIẾU NHI (kênh mới) — chọn đúng kênh thiếu nhi khi Google hỏi.")
    flow = InstalledAppFlow.from_client_secrets_file(
        str(client_file), scopes=YOUTUBE_SCOPES
    )
    credentials = flow.run_local_server(port=0, access_type="offline", prompt="consent")
    token_file.parent.mkdir(parents=True, exist_ok=True)
    token_file.write_text(credentials.to_json(), encoding="utf-8")
    print(f"Saved YouTube OAuth token to {token_file}")
    return token_file


def main() -> None:
    parser = argparse.ArgumentParser(description="Lưu token OAuth của kênh YouTube để bot đăng Shorts.")
    parser.add_argument("--kids", action="store_true", help="kênh YouTube thiếu nhi (🧒 Lịch thiếu nhi)")
    args = parser.parse_args()
    authorize(YOUTUBE_CHANNEL_KIDS if args.kids else YOUTUBE_CHANNEL_MAIN)


if __name__ == "__main__":
    main()
