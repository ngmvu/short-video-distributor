"""Multi-platform publishing orchestrator delegating to core.youtube, core.tiktok, and core.facebook."""
from __future__ import annotations

import logging
from pathlib import Path
from typing import Any

import requests
from google.auth.exceptions import GoogleAuthError
from googleapiclient.errors import HttpError

from core.facebook import uploader as facebook_uploader
from core.facebook.uploader import FACEBOOK_API_VERSION, check_facebook_api
from core.tiktok import uploader as tiktok_uploader
from core.tiktok.uploader import TIKTOK_INIT_URL, tiktok_upload_method
from core.youtube import uploader as youtube_uploader
from core.youtube.uploader import (
    YOUTUBE_CHANNEL_KIDS,
    YOUTUBE_CHANNEL_MAIN,
    YOUTUBE_SCOPE,
    build_youtube_shorts_title,
    check_youtube_api,
    resolve_youtube_made_for_kids as _resolve_youtube_made_for_kids,
    youtube_authorize_script,
    youtube_token_file,
)

REQUEST_TIMEOUT = 60


def parse_hashtags(raw: str | list[str] | None) -> list[str]:
    if not raw:
        return []
    if isinstance(raw, list):
        tokens: list[str] = []
        for item in raw:
            if isinstance(item, str):
                tokens.extend(item.replace(",", " ").replace("\n", " ").split())
    elif isinstance(raw, str):
        tokens = raw.replace(",", " ").replace("\n", " ").split()
    else:
        return []

    cleaned: list[str] = []
    seen: set[str] = set()
    for token in tokens:
        tag = token.strip().lstrip("#").strip()
        if not tag:
            continue
        lower = tag.lower()
        if lower not in seen:
            seen.add(lower)
            cleaned.append(tag)
    return cleaned


def _append_tags(description: str, tags: list[str]) -> str:
    clean_tags = parse_hashtags(tags)
    existing_lower = description.lower()
    missing_hashtags = [
        f"#{tag.replace(' ', '')}"
        for tag in clean_tags
        if tag.strip() and f"#{tag.replace(' ', '').lower()}" not in existing_lower
    ]
    hashtags_str = " ".join(missing_hashtags)
    if not hashtags_str:
        return description.strip()
    if not description.strip():
        return hashtags_str
    return f"{description.rstrip()}\n\n{hashtags_str}".strip()


def _youtube_upload(
    video_path: Path,
    title: str,
    description: str,
    tags: list[str],
    made_for_kids: bool | None = None,
    publish_at: Any = None,
    channel: str | None = None,
) -> dict[str, Any]:
    return youtube_uploader.upload_video(
        video_path,
        title,
        description,
        tags,
        made_for_kids=made_for_kids,
        publish_at=publish_at,
        channel=channel,
    )


def _tiktok_upload(video_path: Path, title: str, description: str) -> dict[str, Any]:
    return tiktok_uploader.upload_video(video_path, title, description)


def _tiktok_api_upload(video_path: Path, title: str, description: str) -> dict[str, Any]:
    return tiktok_uploader.upload_via_api(video_path, title, description)


def _facebook_upload(video_path: Path, title: str, description: str) -> dict[str, Any]:
    return facebook_uploader.upload_video(video_path, title, description)


def _attempt_upload(uploader: Any, *args: Any) -> dict[str, Any]:
    try:
        return uploader(*args)
    except (
        GoogleAuthError,
        HttpError,
        OSError,
        requests.RequestException,
        ValueError,
        RuntimeError,
    ) as error:
        return {"success": False, "error": str(error)}


def publish_to_social(
    video_path: str,
    title: str = "",
    description: str = "",
    tags: list[str] | None = None,
    platform_configs: dict[str, dict[str, Any]] | None = None,
) -> dict[str, dict[str, Any]]:
    path = Path(video_path)
    if not path.is_file():
        raise FileNotFoundError(f"Video file does not exist: {path}")
    if path.stat().st_size == 0:
        raise ValueError(f"Video file is empty: {path}")

    # Mandatory: nothing is published with the Gemini sparkle ✦ visible.
    from core.watermark import LogoNotRemovedError, ensure_logo_free

    try:
        path = ensure_logo_free(path)
    except LogoNotRemovedError as exc:
        logging.getLogger("short_video_distributor.uploader").error("%s Video: %s", exc, path.name)
        wanted = [
            name for name in ("youtube", "tiktok", "facebook")
            if not platform_configs or (platform_configs.get(name) or {}).get("enabled", True)
        ]
        return {
            name: {"success": False, "error": str(exc)} if name in wanted
            else {"success": False, "skipped": True, "message": "Bỏ qua (không chọn đăng)"}
            for name in ("youtube", "tiktok", "facebook")
        }

    default_tags = parse_hashtags(tags or [])
    if not platform_configs:
        tagged_description = _append_tags(description, default_tags)
        return {
            "youtube": _attempt_upload(
                _youtube_upload, path, title, description, default_tags
            ),
            "tiktok": _attempt_upload(
                _tiktok_upload, path, title, tagged_description
            ),
            "facebook": _attempt_upload(
                _facebook_upload, path, title, tagged_description
            ),
        }

    results: dict[str, dict[str, Any]] = {}

    # YouTube Shorts
    yt_cfg = platform_configs.get("youtube", {})
    if yt_cfg.get("enabled", True):
        yt_caption = str(yt_cfg.get("caption", description) or "").strip()
        yt_title = (
            str(yt_cfg.get("title", "") or "").strip()
            or (yt_caption.splitlines()[0].strip() if yt_caption else "")
            or title
            or path.stem
        )
        yt_tags = parse_hashtags(yt_cfg.get("hashtags", default_tags))
        yt_made_for_kids = _resolve_youtube_made_for_kids(yt_cfg.get("made_for_kids"))
        results["youtube"] = _attempt_upload(
            _youtube_upload, path, yt_title, yt_caption, yt_tags, yt_made_for_kids,
            yt_cfg.get("publish_at"), yt_cfg.get("channel"),
        )
    else:
        results["youtube"] = {
            "success": False,
            "skipped": True,
            "message": "Bỏ qua (không chọn đăng)",
        }

    # TikTok
    tt_cfg = platform_configs.get("tiktok", {})
    if tt_cfg.get("enabled", True):
        tt_caption = str(tt_cfg.get("caption", description) or "").strip()
        tt_title = (
            str(tt_cfg.get("title", "") or "").strip()
            or (tt_caption.splitlines()[0].strip() if tt_caption else "")
            or title
            or path.stem
        )
        tt_tags = parse_hashtags(tt_cfg.get("hashtags", default_tags))
        tt_tagged_desc = _append_tags(tt_caption or tt_title, tt_tags)
        results["tiktok"] = _attempt_upload(
            _tiktok_upload, path, tt_title, tt_tagged_desc
        )
    else:
        results["tiktok"] = {
            "success": False,
            "skipped": True,
            "message": "Bỏ qua (không chọn đăng)",
        }

    # Facebook Reels
    fb_cfg = platform_configs.get("facebook", {})
    if fb_cfg.get("enabled", True):
        fb_caption = str(fb_cfg.get("caption", description) or "").strip()
        fb_title = str(fb_cfg.get("title", "") or "").strip() or title
        fb_tags = parse_hashtags(fb_cfg.get("hashtags", default_tags))
        fb_tagged_desc = _append_tags(fb_caption, fb_tags)
        results["facebook"] = _attempt_upload(
            _facebook_upload, path, fb_title, fb_tagged_desc
        )
    else:
        results["facebook"] = {
            "success": False,
            "skipped": True,
            "message": "Bỏ qua (không chọn đăng)",
        }

    return results


def check_social_apis() -> dict[str, dict[str, Any]]:
    """Run live API health checks for YouTube and Facebook before publishing."""
    return {
        "youtube": check_youtube_api(),
        "youtube_kids": check_youtube_api(YOUTUBE_CHANNEL_KIDS),
        "facebook": check_facebook_api(),
    }


__all__ = [
    "FACEBOOK_API_VERSION",
    "REQUEST_TIMEOUT",
    "TIKTOK_INIT_URL",
    "YOUTUBE_CHANNEL_KIDS",
    "YOUTUBE_CHANNEL_MAIN",
    "YOUTUBE_SCOPE",
    "_append_tags",
    "_attempt_upload",
    "_facebook_upload",
    "_resolve_youtube_made_for_kids",
    "_tiktok_api_upload",
    "_tiktok_upload",
    "_youtube_upload",
    "build_youtube_shorts_title",
    "check_facebook_api",
    "check_social_apis",
    "check_youtube_api",
    "parse_hashtags",
    "publish_to_social",
    "tiktok_upload_method",
    "youtube_authorize_script",
    "youtube_token_file",
]
