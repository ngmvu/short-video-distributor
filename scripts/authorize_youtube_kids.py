"""🧒 Sign in the KIDS YouTube channel (a separate, new channel).

Every kids video (@baby, 🧒 Lịch thiếu nhi, 🧒 Video thiếu nhi) is uploaded with this token only,
marked "Made for kids" — never to the monkey & human channel of scripts/authorize_youtube.py.

    python scripts/authorize_youtube_kids.py

Token file: YOUTUBE_KIDS_TOKEN_FILE in .env (default yt_token_kids.json). It uses the same
YOUTUBE_CLIENT_SECRETS_FILE (OAuth client) as the main channel. When Google asks, pick the kids
channel (or the Google account that owns it).
"""
from __future__ import annotations

import sys
from pathlib import Path

ROOT_DIR = Path(__file__).resolve().parent.parent
if str(ROOT_DIR) not in sys.path:
    sys.path.insert(0, str(ROOT_DIR))

from core.social_uploader import YOUTUBE_CHANNEL_KIDS  # noqa: E402
from scripts.authorize_youtube import authorize  # noqa: E402


if __name__ == "__main__":
    authorize(YOUTUBE_CHANNEL_KIDS)
