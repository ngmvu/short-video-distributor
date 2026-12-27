"""Facebook Reels Graph API upload and health checks."""
from __future__ import annotations

from pathlib import Path
from typing import Any

import requests

from core.config import get_setting

FACEBOOK_API_VERSION = "v27.0"
REQUEST_TIMEOUT = 60


def upload_video(
    video_path: Path,
    title: str,
    description: str,
    *,
    is_ai_generated: bool = False,
) -> dict[str, Any]:
    page_id = get_setting("FB_PAGE_ID")
    access_token = get_setting("FB_PAGE_ACCESS_TOKEN")
    endpoint = f"https://graph.facebook.com/{FACEBOOK_API_VERSION}/{page_id}/video_reels"
    started = requests.post(
        endpoint,
        data={"upload_phase": "start", "access_token": access_token},
        timeout=REQUEST_TIMEOUT,
    )
    started.raise_for_status()
    start_data = started.json()
    video_id = start_data.get("video_id")
    upload_url = start_data.get("upload_url")
    if not video_id or not upload_url:
        raise RuntimeError(f"Facebook start response is incomplete: {start_data}")

    file_size = video_path.stat().st_size
    with video_path.open("rb") as video:
        uploaded = requests.post(
            upload_url,
            headers={
                "Authorization": f"OAuth {access_token}",
                "offset": "0",
                "file_size": str(file_size),
                "Content-Type": "application/octet-stream",
            },
            data=video,
            timeout=max(REQUEST_TIMEOUT, 300),
        )
    uploaded.raise_for_status()
    clean_title = title.strip()
    clean_desc = description.strip()
    if clean_title and clean_title != clean_desc and not clean_desc.startswith(clean_title):
        fb_description = f"{clean_title}\n\n{clean_desc}".strip()
    else:
        fb_description = clean_desc or clean_title

    finish_payload: dict[str, Any] = {
        "upload_phase": "finish",
        "video_id": video_id,
        "video_state": "PUBLISHED",
        "description": fb_description,
        "access_token": access_token,
    }
    ai_labeled = False
    if is_ai_generated:
        finish_payload["is_ai_generated"] = "true"
        ai_labeled = True

    finish = requests.post(endpoint, data=finish_payload, timeout=REQUEST_TIMEOUT)
    if finish.status_code == 400 and is_ai_generated and "is_ai_generated" in finish.text:
        finish_payload.pop("is_ai_generated", None)
        ai_labeled = False
        finish = requests.post(endpoint, data=finish_payload, timeout=REQUEST_TIMEOUT)
    finish.raise_for_status()
    finish_data = finish.json()
    if finish_data.get("success") is False:
        raise RuntimeError(f"Facebook publish failed: {finish_data}")

    permalink = None
    try:
        lookup = requests.get(
            f"https://graph.facebook.com/{FACEBOOK_API_VERSION}/{video_id}",
            params={"fields": "permalink_url", "access_token": access_token},
            timeout=REQUEST_TIMEOUT,
        )
        lookup.raise_for_status()
        permalink = lookup.json().get("permalink_url")
    except requests.RequestException as error:
        return {
            "success": True,
            "id": video_id,
            "url": None,
            "ai_labeled": ai_labeled,
            "message": f"Published (video ID: {video_id}); permalink lookup failed: {error}",
        }
    return {"success": True, "id": video_id, "url": permalink, "ai_labeled": ai_labeled}


def check_facebook_api() -> dict[str, Any]:
    """Verify FB_PAGE_ID and FB_PAGE_ACCESS_TOKEN work with Graph API Reels endpoint."""
    try:
        page_id = get_setting("FB_PAGE_ID", "").strip()
    except (KeyError, ValueError):
        page_id = ""
    try:
        access_token = get_setting("FB_PAGE_ACCESS_TOKEN", "").strip()
    except (KeyError, ValueError):
        access_token = ""

    if not access_token:
        return {
            "ok": False,
            "platform": "facebook",
            "error": "Chưa cấu hình FB_PAGE_ACCESS_TOKEN trong .env.",
        }

    if not page_id:
        hint = ""
        try:
            acc = requests.get(
                f"https://graph.facebook.com/{FACEBOOK_API_VERSION}/me/accounts",
                params={"fields": "id,name", "access_token": access_token},
                timeout=15,
            )
            if acc.status_code == 200:
                pages = acc.json().get("data") or []
                if pages:
                    listed = ", ".join(f"{p.get('name')} ({p.get('id')})" for p in pages[:3])
                    hint = f" Trang tìm thấy: {listed}."
        except requests.RequestException:
            pass
        return {
            "ok": False,
            "platform": "facebook",
            "error": f"Chưa điền FB_PAGE_ID trong .env.{hint}",
        }

    try:
        page_resp = requests.get(
            f"https://graph.facebook.com/{FACEBOOK_API_VERSION}/{page_id}",
            params={"fields": "id,name,category", "access_token": access_token},
            timeout=15,
        )
        page_data = page_resp.json()
    except requests.RequestException as exc:
        return {"ok": False, "platform": "facebook", "error": f"Không kết nối được Graph API: {exc}"}
    except ValueError:
        return {
            "ok": False,
            "platform": "facebook",
            "error": f"Graph API trả về dữ liệu không hợp lệ (HTTP {page_resp.status_code}).",
        }

    if page_resp.status_code != 200 or "error" in page_data:
        err = page_data.get("error") if isinstance(page_data, dict) else {}
        msg = err.get("message") if isinstance(err, dict) else str(page_data)[:200]
        code = err.get("code") if isinstance(err, dict) else page_resp.status_code
        return {
            "ok": False,
            "platform": "facebook",
            "error": f"Graph API lỗi ({code}): {msg}",
        }

    page_name = str(page_data.get("name") or page_id)
    if not page_data.get("category"):
        return {
            "ok": False,
            "platform": "facebook",
            "page_id": page_id,
            "page_name": page_name,
            "error": (
                f"ID {page_id} ({page_name}) có vẻ là tài khoản cá nhân, không phải Fanpage. "
                "Hãy dùng Page ID và Page Access Token của Fanpage."
            ),
        }

    try:
        reels_resp = requests.get(
            f"https://graph.facebook.com/{FACEBOOK_API_VERSION}/{page_id}/video_reels",
            params={"limit": 1, "access_token": access_token},
            timeout=15,
        )
        reels_data = reels_resp.json()
    except requests.RequestException as exc:
        return {"ok": False, "platform": "facebook", "error": f"Lỗi kiểm tra quyền Reels: {exc}"}
    except ValueError:
        return {"ok": False, "platform": "facebook", "error": "Phản hồi kiểm tra video_reels không hợp lệ."}

    if reels_resp.status_code != 200 or "error" in reels_data:
        err = reels_data.get("error") if isinstance(reels_data, dict) else {}
        msg = err.get("message") if isinstance(err, dict) else str(reels_data)[:200]
        code = err.get("code") if isinstance(err, dict) else reels_resp.status_code
        return {
            "ok": False,
            "platform": "facebook",
            "page_id": page_id,
            "page_name": page_name,
            "error": f"Trang '{page_name}' chưa truy cập được video_reels ({code}): {msg}",
        }

    return {
        "ok": True,
        "platform": "facebook",
        "page_id": page_id,
        "page_name": page_name,
        "detail": f"Fanpage '{page_name}' (ID: {page_id}) · Graph API {FACEBOOK_API_VERSION} sẵn sàng đăng Reels",
    }
