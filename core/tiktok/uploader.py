"""TikTok upload dispatcher: TikTok Studio in Chrome (`core.tiktok.web_uploader`) or Content Posting API."""
from __future__ import annotations

import math
from pathlib import Path
from typing import Any

import requests

from core.config import get_setting

TIKTOK_INIT_URL = "https://open.tiktokapis.com/v2/post/publish/video/init.0"
REQUEST_TIMEOUT = 60


def _optional_setting(name: str) -> str:
    try:
        return str(get_setting(name, "") or "").strip()
    except (KeyError, ValueError):
        return ""


def tiktok_upload_method() -> str:
    """"browser" (TikTok Studio in Chrome, core.tiktok.web_uploader) or "api" (Content Posting API).

    TIKTOK_UPLOAD_METHOD wins; otherwise the API only when TIKTOK_ACCESS_TOKEN is set."""
    method = _optional_setting("TIKTOK_UPLOAD_METHOD").lower()
    if method in {"api", "browser"}:
        return method
    return "api" if _optional_setting("TIKTOK_ACCESS_TOKEN") else "browser"


def upload_video(video_path: Path, title: str, description: str) -> dict[str, Any]:
    if tiktok_upload_method() == "browser":
        from core.tiktok.web_uploader import build_caption, upload_video as web_upload_video

        return web_upload_video(video_path, build_caption(description, title))
    return upload_via_api(video_path, title, description)


def upload_via_api(video_path: Path, title: str, description: str) -> dict[str, Any]:
    access_token = get_setting("TIKTOK_ACCESS_TOKEN")
    file_size = video_path.stat().st_size
    chunk_size = max(5 * 1024 * 1024, min(file_size, 64 * 1024 * 1024))
    chunk_count = math.ceil(file_size / chunk_size)
    initialized = requests.post(
        TIKTOK_INIT_URL,
        headers={
            "Authorization": f"Bearer {access_token}",
            "Content-Type": "application/json; charset=UTF-8",
        },
        json={
            "post_info": {
                "title": (title or description or video_path.stem)[:150],
                "description": description[:2200],
                "privacy_level": get_setting(
                    "TIKTOK_PRIVACY_LEVEL", "PUBLIC_TO_EVERYONE"
                ),
                "disable_duet": False,
                "disable_comment": False,
                "disable_stitch": False,
            },
            "source_info": {
                "source": "FILE_UPLOAD",
                "video_size": file_size,
                "chunk_size": chunk_size,
                "total_chunk_count": chunk_count,
            },
        },
        timeout=REQUEST_TIMEOUT,
    )
    initialized.raise_for_status()
    payload = initialized.json()
    if payload.get("error", {}).get("code") != "ok":
        raise RuntimeError(f"TikTok initialization failed: {payload.get('error')}")
    data = payload.get("data", {})
    upload_url = data.get("upload_url")
    publish_id = data.get("publish_id")
    if not upload_url or not publish_id:
        raise RuntimeError("TikTok response is missing upload_url or publish_id.")

    with video_path.open("rb") as video:
        offset = 0
        while offset < file_size:
            chunk = video.read(chunk_size)
            end = offset + len(chunk) - 1
            uploaded = requests.put(
                upload_url,
                headers={
                    "Content-Type": "video/mp4",
                    "Content-Length": str(len(chunk)),
                    "Content-Range": f"bytes {offset}-{end}/{file_size}",
                },
                data=chunk,
                timeout=REQUEST_TIMEOUT,
            )
            uploaded.raise_for_status()
            offset = end + 1
    return {
        "success": True,
        "id": publish_id,
        "url": None,
        "message": f"Video submitted; processing is pending (publish ID: {publish_id}).",
    }
