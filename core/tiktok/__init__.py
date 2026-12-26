"""TikTok integration: TikTok Studio browser uploader and Content Posting API."""
from __future__ import annotations

from core.tiktok import web_uploader
from core.tiktok.uploader import (
    TIKTOK_INIT_URL,
    tiktok_upload_method,
    upload_via_api,
    upload_video,
)
from core.tiktok.web_uploader import (
    CAPTION_LIMIT,
    TikTokLoginRequired,
    TikTokUploadError,
    TikTokVerificationRequired,
    build_caption,
    split_hashtags,
)

__all__ = [
    "CAPTION_LIMIT",
    "TIKTOK_INIT_URL",
    "TikTokLoginRequired",
    "TikTokUploadError",
    "TikTokVerificationRequired",
    "build_caption",
    "split_hashtags",
    "tiktok_upload_method",
    "upload_via_api",
    "upload_video",
    "web_uploader",
]
