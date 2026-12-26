"""YouTube integration: Shorts Data API v3 upload, OAuth health checks, and subscribe outro."""
from __future__ import annotations

from core.youtube.outro import (
    MIN_YOUTUBE_OUTRO_SECONDS,
    OUTRO_SEARCH_DIR,
    OUTRO_SUFFIX,
    OutroError,
    append_outro,
    clean_outro,
    find_outro_source,
    video_duration,
)
from core.youtube.uploader import (
    YOUTUBE_CHANNEL_KIDS,
    YOUTUBE_CHANNEL_MAIN,
    YOUTUBE_SCOPE,
    build_youtube_shorts_title,
    check_youtube_api,
    resolve_youtube_made_for_kids,
    upload_video,
    youtube_authorize_script,
    youtube_token_file,
)

__all__ = [
    "MIN_YOUTUBE_OUTRO_SECONDS",
    "OUTRO_SEARCH_DIR",
    "OUTRO_SUFFIX",
    "OutroError",
    "YOUTUBE_CHANNEL_KIDS",
    "YOUTUBE_CHANNEL_MAIN",
    "YOUTUBE_SCOPE",
    "append_outro",
    "build_youtube_shorts_title",
    "check_youtube_api",
    "clean_outro",
    "find_outro_source",
    "resolve_youtube_made_for_kids",
    "upload_video",
    "video_duration",
    "youtube_authorize_script",
    "youtube_token_file",
]
