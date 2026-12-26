"""YouTube Shorts Data API v3 upload, Shorts title builder, and OAuth health check."""
from __future__ import annotations

import json
import subprocess
from datetime import timezone
from pathlib import Path
from typing import Any

import requests
from google.auth.exceptions import GoogleAuthError, RefreshError
from google.auth.transport.requests import Request
from google.oauth2.credentials import Credentials
from googleapiclient.discovery import build
from googleapiclient.http import MediaFileUpload

from core.config import get_setting, setting_path

YOUTUBE_SCOPE = "https://www.googleapis.com/auth/youtube.upload"
YOUTUBE_SCOPES = [
    YOUTUBE_SCOPE,
    "https://www.googleapis.com/auth/youtube",
]
# 🧒 Kids videos (@baby, 🧒 Lịch thiếu nhi) go to their own YouTube channel, never the comedy one.
YOUTUBE_CHANNEL_MAIN, YOUTUBE_CHANNEL_KIDS = "main", "kids"


def youtube_token_file(channel: str | None = None) -> Path:
    """OAuth token of a YouTube channel: main → YOUTUBE_TOKEN_FILE (scripts/authorize_youtube.py),
    kids → YOUTUBE_KIDS_TOKEN_FILE (scripts/authorize_youtube_kids.py)."""
    if channel == YOUTUBE_CHANNEL_KIDS:
        return setting_path("YOUTUBE_KIDS_TOKEN_FILE", "yt_token_kids.json")
    return setting_path("YOUTUBE_TOKEN_FILE", "yt_token.json")


def youtube_authorize_script(channel: str | None = None) -> str:
    return (
        "scripts/authorize_youtube_kids.py"
        if channel == YOUTUBE_CHANNEL_KIDS
        else "scripts/authorize_youtube.py"
    )


def build_youtube_shorts_title(
    title: str,
    tags: str | list[str] | None = None,
    max_length: int = 100,
) -> str:
    from core.social_uploader import parse_hashtags

    raw_words = (title or "").strip().split()
    base_words: list[str] = []
    inline_tags: list[str] = []
    for word in raw_words:
        if word.startswith("#") and len(word) > 1:
            inline_tags.append(word.lstrip("#"))
        else:
            base_words.append(word)

    base_title = " ".join(base_words).strip() or (title or "Video ngắn").strip()
    all_tags = parse_hashtags([*inline_tags, *(parse_hashtags(tags))])
    if not any(t.lower() == "shorts" for t in all_tags):
        all_tags.insert(0, "Shorts")
    else:
        shorts_tag = next(t for t in all_tags if t.lower() == "shorts")
        all_tags = ["Shorts" if shorts_tag.lower() == "shorts" else shorts_tag] + [
            t for t in all_tags if t.lower() != "shorts"
        ]

    # Ensure key tags (#Shorts, #dunglakhi, #trending, etc.) fit within max_length (100 chars)
    priority_lowers = {"shorts", "dunglakhi", "trending"}
    must_keep = [f"#{t.replace(' ', '')}" for t in all_tags if t.lower() in priority_lowers]
    if not must_keep:
        must_keep = [f"#{all_tags[0].replace(' ', '')}"]
    min_tags_str = " ".join(must_keep[:3])

    max_base_len = max(20, max_length - len(min_tags_str) - 1)
    if len(base_title) > max_base_len:
        trimmed = base_title[:max_base_len].rsplit(" ", 1)[0].strip()
        base_title = trimmed if len(trimmed) >= 15 else base_title[:max_base_len].strip()

    full_candidates = [f"#{t.replace(' ', '')}" for t in all_tags if t.strip()]
    all_joined = f"{base_title} {' '.join(full_candidates)}".strip()
    if len(all_joined) <= max_length:
        return all_joined

    # Otherwise, reserve space for priority tags (like #trending at the end) while adding tags in order
    selected_tags: list[str] = []
    reserved_tail = [tag for tag in full_candidates if tag.lstrip("#").lower() in {"trending"}]
    reserved_len = sum(len(t) + 1 for t in reserved_tail)

    current_len = len(base_title)
    for tag in full_candidates:
        if tag in reserved_tail:
            continue
        if current_len + 1 + len(tag) + reserved_len <= max_length:
            selected_tags.append(tag)
            current_len += 1 + len(tag)

    for tag in reserved_tail:
        if tag not in selected_tags and current_len + 1 + len(tag) <= max_length:
            selected_tags.append(tag)
            current_len += 1 + len(tag)

    if not selected_tags and full_candidates:
        selected_tags.append(full_candidates[0])

    result = f"{base_title} {' '.join(selected_tags)}".strip()
    return result[:max_length].rstrip()


def resolve_youtube_made_for_kids(explicit: bool | str | None = None) -> bool:
    if isinstance(explicit, bool):
        return explicit
    if isinstance(explicit, str) and explicit.strip():
        return explicit.strip().lower() in {"1", "true", "yes", "on"}
    try:
        raw = get_setting("YOUTUBE_MADE_FOR_KIDS", "false")
    except (KeyError, ValueError):
        return False
    return str(raw).strip().lower() not in {"0", "false", "no", "off"}


def _probe_video_shape(video_path: Path) -> tuple[int, int, float]:
    """Return (width, height, duration_seconds) via ffprobe, or (0, 0, 0.0) on error."""
    try:
        out = subprocess.run(
            [
                "ffprobe", "-v", "error", "-select_streams", "v:0",
                "-show_entries", "stream=width,height:format=duration",
                "-of", "json", str(video_path),
            ],
            capture_output=True, text=True, check=True, timeout=30,
        ).stdout
        data = json.loads(out)
        streams = data.get("streams") or [{}]
        w = int(streams[0].get("width") or 0)
        h = int(streams[0].get("height") or 0)
        dur = float((data.get("format") or {}).get("duration") or 0.0)
        return w, h, dur
    except Exception:  # noqa: BLE001
        return 0, 0, 0.0


def upload_video(
    video_path: Path,
    title: str,
    description: str,
    tags: list[str],
    made_for_kids: bool | None = None,
    publish_at: Any = None,
    channel: str | None = None,
) -> dict[str, Any]:
    """Upload a Short. With `publish_at` (aware datetime, future) the video stays private and
    YouTube makes it public at that moment; otherwise it is public immediately.
    `channel="kids"` uploads to the kids channel (its own token); there is no fallback to the main one."""
    from core.social_uploader import _append_tags, parse_hashtags

    token_file = youtube_token_file(channel)
    script = youtube_authorize_script(channel)
    if not token_file.is_file():
        if channel == YOUTUBE_CHANNEL_KIDS:
            raise FileNotFoundError(
                f"Chưa có token kênh YouTube thiếu nhi ({token_file.name}). "
                f"Chạy: python {script} rồi đăng nhập kênh thiếu nhi."
            )
        raise FileNotFoundError(f"YouTube token file not found: {token_file}")
    credentials = Credentials.from_authorized_user_file(
        str(token_file), scopes=None
    )
    if credentials.expired and credentials.refresh_token:
        try:
            credentials.refresh(Request())
        except RefreshError as exc:
            if "invalid_grant" in str(exc):
                raise GoogleAuthError(
                    f"Token YouTube ({token_file.name}) đã hết hạn hoặc bị thu hồi (invalid_grant). "
                    f"Chạy lại: python {script} trên máy này để đăng nhập kênh. "
                    "Nếu cứ ~7 ngày lại bị: vào Google Cloud Console → OAuth consent screen → "
                    "Publish app (chuyển từ Testing sang In production)."
                ) from exc
            raise
        token_file.write_text(credentials.to_json(), encoding="utf-8")
    if not credentials.valid:
        raise GoogleAuthError("YouTube credentials are invalid or expired.")

    clean_tags = parse_hashtags(tags)
    w, h, dur = _probe_video_shape(video_path)
    is_regular_video = (w > h and w > 0) or dur > 65.0
    self_declared_kids = resolve_youtube_made_for_kids(made_for_kids)
    if is_regular_video:
        yt_title = (title or video_path.stem).strip()[:100]
        yt_description = _append_tags(description, clean_tags)
        yt_tags = list(dict.fromkeys(clean_tags))
    else:
        yt_title = build_youtube_shorts_title(title or video_path.stem, clean_tags, max_length=100)
        yt_description = _append_tags(description, [*clean_tags, "Shorts"])
        yt_tags = list(dict.fromkeys([*clean_tags, "Shorts"]))
    category_id = "1" if self_declared_kids else "23"
    youtube = build("youtube", "v3", credentials=credentials, cache_discovery=False)
    request = youtube.videos().insert(
        part="snippet,status",
        body={
            "snippet": {
                "title": yt_title,
                "description": yt_description,
                "tags": yt_tags,
                "categoryId": category_id,
            },
            "status": {
                "privacyStatus": "private" if publish_at else "public",
                "selfDeclaredMadeForKids": self_declared_kids,
                **(
                    {"publishAt": publish_at.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")}
                    if publish_at
                    else {}
                ),
            },
        },
        media_body=MediaFileUpload(
            str(video_path), mimetype="video/mp4", chunksize=8 * 1024 * 1024, resumable=True
        ),
    )
    response = None
    while response is None:
        _, response = request.next_chunk()
    video_id = response.get("id")
    if not video_id:
        raise RuntimeError("YouTube upload completed without returning a video ID.")

    # Optional: add Kids / Fairy-tale videos to the configured YouTube playlist (e.g. Truyện Cổ Tích)
    playlist_id = ""
    if channel == YOUTUBE_CHANNEL_KIDS:
        try:
            playlist_id = get_setting("YOUTUBE_KIDS_PLAYLIST_ID", "PLagExdGAuVWA").strip()
        except Exception:  # noqa: BLE001
            playlist_id = "PLagExdGAuVWA"
    playlist_added = False
    if playlist_id:
        try:
            youtube.playlistItems().insert(
                part="snippet",
                body={
                    "snippet": {
                        "playlistId": playlist_id,
                        "resourceId": {"kind": "youtube#video", "videoId": video_id},
                    }
                },
            ).execute()
            playlist_added = True
        except Exception:  # noqa: BLE001 — youtube.upload scope alone may not allow playlistItems.insert
            playlist_added = False

    return {
        "success": True,
        "id": video_id,
        "url": (
            f"https://www.youtube.com/watch?v={video_id}"
            if is_regular_video
            else f"https://www.youtube.com/shorts/{video_id}"
        ),
        **({"channel": channel} if channel == YOUTUBE_CHANNEL_KIDS else {}),
        **({"playlist_id": playlist_id, "playlist_added": playlist_added} if playlist_id else {}),
        **({"scheduled_for": publish_at.isoformat()} if publish_at else {}),
    }


def check_youtube_api(channel: str | None = None) -> dict[str, Any]:
    """Verify YouTube OAuth token can refresh and is accepted by Google for uploads."""
    token_file = youtube_token_file(channel)
    script = youtube_authorize_script(channel)
    if not token_file.is_file():
        return {
            "ok": False,
            "platform": "youtube",
            "error": f"Không thấy file token ({token_file.name}). Chạy: python {script}",
        }
    try:
        credentials = Credentials.from_authorized_user_file(str(token_file))
        if not credentials.valid or credentials.expired:
            if not credentials.refresh_token:
                return {
                    "ok": False,
                    "platform": "youtube",
                    "error": f"Token {token_file.name} hết hạn và không có refresh_token. Chạy lại {script}.",
                }
            credentials.refresh(Request())
            token_file.write_text(credentials.to_json(), encoding="utf-8")
    except RefreshError as exc:
        if "invalid_grant" in str(exc):
            return {
                "ok": False,
                "platform": "youtube",
                "error": (
                    f"Token YouTube ({token_file.name}) đã hết hạn hoặc bị thu hồi (invalid_grant). "
                    f"Chạy lại: python {script}"
                ),
            }
        return {"ok": False, "platform": "youtube", "error": f"Lỗi refresh token YouTube: {exc}"}
    except Exception as exc:  # noqa: BLE001
        return {"ok": False, "platform": "youtube", "error": f"Không đọc được token YouTube: {exc}"}

    try:
        info_resp = requests.get(
            "https://oauth2.googleapis.com/tokeninfo",
            params={"access_token": credentials.token},
            timeout=15,
        )
        if info_resp.status_code != 200:
            return {
                "ok": False,
                "platform": "youtube",
                "error": f"Google từ chối access token (HTTP {info_resp.status_code}): {info_resp.text[:200]}",
            }
        info = info_resp.json()
    except requests.RequestException as exc:
        return {"ok": False, "platform": "youtube", "error": f"Không kết nối được Google OAuth: {exc}"}

    scopes = str(info.get("scope") or "").split()
    has_upload = any(
        s in scopes
        for s in (YOUTUBE_SCOPE, "https://www.googleapis.com/auth/youtube")
    )
    if not has_upload:
        return {
            "ok": False,
            "platform": "youtube",
            "error": f"Token thiếu quyền youtube.upload. Chạy lại: python {script}",
        }

    expires_in = info.get("expires_in")
    detail = (
        f"Token hợp lệ, đủ quyền youtube.upload (còn ~{int(expires_in) // 60} phút trước lần tự refresh kế tiếp)"
        if str(expires_in or "").isdigit()
        else "Token hợp lệ, đủ quyền youtube.upload"
    )
    return {
        "ok": True,
        "platform": "youtube",
        "detail": detail,
        "scopes": scopes,
    }
