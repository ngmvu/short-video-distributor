"""Facebook integration: Graph API Reels upload, health check, and personal vs Page captions."""
from __future__ import annotations

from core.facebook import captions
from core.facebook.captions import (
    ACCOUNT_ICONS,
    ACCOUNTS,
    FB_BASE_TAG,
    MAX_CAPTION_SIMILARITY,
    account_label,
    account_name,
    brand_tag,
    channel_tag,
    check_distinct,
    facebook_hashtags,
    full_text,
    page_post,
    personal_post,
)
from core.facebook.uploader import (
    FACEBOOK_API_VERSION,
    check_facebook_api,
    upload_video,
)

__all__ = [
    "ACCOUNT_ICONS",
    "ACCOUNTS",
    "FACEBOOK_API_VERSION",
    "FB_BASE_TAG",
    "MAX_CAPTION_SIMILARITY",
    "account_label",
    "account_name",
    "brand_tag",
    "captions",
    "channel_tag",
    "check_distinct",
    "check_facebook_api",
    "facebook_hashtags",
    "full_text",
    "page_post",
    "personal_post",
    "upload_video",
]
