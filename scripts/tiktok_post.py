"""Post one video to TikTok with the bot's browser uploader — use --dry-run first to check.

    .venv\\Scripts\\python scripts\\tiktok_post.py video.mp4 --caption "Khỉ lừa chú 😂 #haihuoc" --dry-run

--dry-run uploads the file and fills the caption but does NOT press Đăng: a screenshot of the filled
form is saved in storage/tiktok_debug and the window closes (nothing is posted; TikTok drops the
unfinished upload). Without it the video is really posted.
"""
from __future__ import annotations

import argparse
import sys
from pathlib import Path

ROOT_DIR = Path(__file__).resolve().parent.parent
if str(ROOT_DIR) not in sys.path:
    sys.path.insert(0, str(ROOT_DIR))

from dotenv import load_dotenv  # noqa: E402

load_dotenv(ROOT_DIR / ".env")

from core import tiktok_web_uploader as tt  # noqa: E402


def main() -> int:
    sys.stdout.reconfigure(encoding="utf-8")
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("video", type=Path)
    parser.add_argument("--caption", default="", help="caption, #hashtag ở cuối (mặc định: tên file)")
    parser.add_argument("--dry-run", action="store_true", help="tải lên + điền caption nhưng KHÔNG bấm Đăng")
    args = parser.parse_args()
    caption = args.caption or args.video.stem.replace("-", " ").replace("_", " ")
    try:
        result = tt.upload_video(args.video, caption, dry_run=args.dry_run)
    except tt.TikTokUploadError as exc:
        print(f"❌ {exc}")
        return 1
    print(f"✅ {result.get('message')}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
