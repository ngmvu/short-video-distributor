"""Telegram approval cho FB Clip Studio (/studio):
Sau khi Bước 4 xuất xong clip -> gửi video lên Telegram kèm nút Duyệt -> bấm Duyệt là đăng ngay lên Fanpage Facebook có gắn nhãn AI (`is_ai_generated=true`).

Callback data: "stapp:<approve_ai|approve_noai|reject>:<token>"
"""
from __future__ import annotations

import asyncio
import html
import json
import logging
import secrets
import time
from pathlib import Path
from typing import Any

import requests
from filelock import FileLock
from telegram import InlineKeyboardButton, InlineKeyboardMarkup
from telegram.constants import ParseMode
from telegram.error import BadRequest

from core.config import STORAGE_DIR, get_setting
from core.facebook.uploader import upload_video as fb_upload_video
from core.storage import read_json, write_json_atomic

LOGGER = logging.getLogger("short_video_distributor.studio_approve_bot")
CALLBACK_PREFIX = "stapp:"
STATE_FILE = STORAGE_DIR / "studio_telegram_approvals.json"
MAX_ENTRIES = 80
MAX_TG_VIDEO_BYTES = 50 * 1024 * 1024  # Giới hạn gửi video trực tiếp qua Bot API (50 MB)

_busy: set[str] = set()
_bg_tasks: set[asyncio.Task[None]] = set()


def _lock() -> FileLock:
    STORAGE_DIR.mkdir(parents=True, exist_ok=True)
    return FileLock(str(STATE_FILE) + ".lock", timeout=20)


def _load() -> dict[str, dict[str, Any]]:
    data = read_json(STATE_FILE, {})
    return data if isinstance(data, dict) else {}


def _save(state: dict[str, dict[str, Any]]) -> None:
    if len(state) > MAX_ENTRIES:
        newest = sorted(state.items(), key=lambda kv: kv[1].get("created", 0))[-MAX_ENTRIES:]
        state = dict(newest)
    STORAGE_DIR.mkdir(parents=True, exist_ok=True)
    write_json_atomic(STATE_FILE, state)


def _register_entry(
    *,
    job_id: str,
    clip_index: int,
    video_path: Path,
    title: str,
    caption: str,
) -> str:
    token = secrets.token_hex(6)
    with _lock():
        state = _load()
        state[token] = {
            "job_id": job_id,
            "clip_index": clip_index,
            "video_path": str(video_path.resolve()),
            "filename": video_path.name,
            "title": (title or video_path.stem)[:150],
            "caption": caption or "",
            "status": "pending",
            "created": time.time(),
        }
        _save(state)
    return token


def _get_entry(token: str) -> dict[str, Any] | None:
    entry = _load().get(token)
    return entry if isinstance(entry, dict) else None


def _update_entry(token: str, **fields: Any) -> dict[str, Any] | None:
    with _lock():
        state = _load()
        if token not in state:
            return None
        state[token].update(fields)
        _save(state)
        return state[token]


def send_clip_for_approval(
    *,
    job_id: str,
    clip_index: int,
    video_path: Path,
    title: str,
    caption: str,
) -> dict[str, Any]:
    """Gửi đồng bộ (chạy an toàn trong worker thread của Studio) clip vừa xuất lên Telegram chờ duyệt đăng Fanpage."""
    video_path = Path(video_path)
    if not video_path.is_file():
        raise FileNotFoundError(f"Không tìm thấy file clip: {video_path}")

    bot_token = get_setting("TELEGRAM_BOT_TOKEN", "").strip()
    chat_id = get_setting("TELEGRAM_CHAT_ID", "").strip()
    if not bot_token or not chat_id:
        raise RuntimeError("Thiếu TELEGRAM_BOT_TOKEN hoặc TELEGRAM_CHAT_ID trong .env.")

    token = _register_entry(
        job_id=job_id,
        clip_index=clip_index,
        video_path=video_path,
        title=title,
        caption=caption,
    )
    size_mb = video_path.stat().st_size / 1024 / 1024
    page_name = get_setting("FB_PAGE_NAME", "").strip() or "Fanpage Facebook"
    cap_preview = (caption or "").strip()
    if len(cap_preview) > 650:
        cap_preview = cap_preview[:647] + "..."

    tg_caption = (
        f"🎬 <b>FB Clip Studio — Chờ duyệt đăng Fanpage</b>\n"
        f"📁 <code>{html.escape(video_path.name)}</code> ({size_mb:.1f} MB) • Project <code>#{html.escape(job_id)}</code>\n"
        f"📄 Đích: <b>{html.escape(page_name)}</b> • 🤖 Nhãn: <b>AI info (is_ai_generated)</b>\n\n"
        f"📝 <b>Caption:</b>\n{html.escape(cap_preview or '(Chưa có caption)')}"
    )

    reply_markup = {
        "inline_keyboard": [
            [
                {
                    "text": "✅ Duyệt & Đăng Fanpage (Gắn nhãn AI)",
                    "callback_data": f"{CALLBACK_PREFIX}approve_ai:{token}",
                }
            ],
            [
                {
                    "text": "📄 Đăng Fanpage (Không gắn nhãn AI)",
                    "callback_data": f"{CALLBACK_PREFIX}approve_noai:{token}",
                },
                {
                    "text": "❌ Bỏ qua",
                    "callback_data": f"{CALLBACK_PREFIX}reject:{token}",
                },
            ],
        ]
    }

    if video_path.stat().st_size <= MAX_TG_VIDEO_BYTES:
        url = f"https://api.telegram.org/bot{bot_token}/sendVideo"
        with video_path.open("rb") as f:
            resp = requests.post(
                url,
                data={
                    "chat_id": chat_id,
                    "caption": tg_caption[:1024],
                    "parse_mode": "HTML",
                    "supports_streaming": "true",
                    "reply_markup": json.dumps(reply_markup, ensure_ascii=False),
                },
                files={"video": (video_path.name, f, "video/mp4")},
                timeout=180,
            )
    else:
        url = f"https://api.telegram.org/bot{bot_token}/sendMessage"
        resp = requests.post(
            url,
            data={
                "chat_id": chat_id,
                "text": (
                    f"{tg_caption}\n\n"
                    f"<i>ℹ️ Video nặng {size_mb:.1f} MB (&gt; 50 MB giới hạn gửi Telegram), "
                    "nhưng bấm Duyệt bên dưới vẫn đăng trực tiếp file gốc từ máy lên Fanpage!</i>"
                ),
                "parse_mode": "HTML",
                "reply_markup": json.dumps(reply_markup, ensure_ascii=False),
            },
            timeout=30,
        )

    resp.raise_for_status()
    data = resp.json()
    if not data.get("ok"):
        raise RuntimeError(f"Telegram API từ chối: {data}")
    return {"ok": True, "token": token, "message_id": data.get("result", {}).get("message_id")}


async def _edit_caption_or_text(message: Any, text: str, markup: InlineKeyboardMarkup | None = None) -> None:
    try:
        if getattr(message, "video", None) is not None or getattr(message, "caption", None) is not None:
            await message.edit_caption(caption=text[:1024], parse_mode=ParseMode.HTML, reply_markup=markup)
        else:
            await message.edit_text(text=text[:4000], parse_mode=ParseMode.HTML, reply_markup=markup)
    except BadRequest as exc:
        if "not modified" not in str(exc).lower():
            LOGGER.warning("Không cập nhật được tin nhắn studio_approve_bot: %s", exc)


async def _publish_task(message: Any, token: str, *, is_ai_generated: bool) -> None:
    entry = _get_entry(token)
    if not entry:
        return
    video_path = Path(str(entry.get("video_path") or ""))
    if not video_path.is_file():
        await _edit_caption_or_text(message, f"❌ Không còn tìm thấy file video: <code>{html.escape(video_path.name)}</code>")
        return

    label_txt = "có gắn nhãn <b>AI info</b>" if is_ai_generated else "không gắn nhãn AI"
    await _edit_caption_or_text(
        message,
        f"⏳ <b>Đang đăng <code>{html.escape(video_path.name)}</code> lên Fanpage Facebook</b> ({label_txt})…",
    )
    try:
        res = await asyncio.to_thread(
            fb_upload_video,
            video_path,
            "",
            str(entry.get("caption") or entry.get("title") or ""),
            is_ai_generated=is_ai_generated,
        )
        fb_url = res.get("url") or ""
        ai_ok = bool(res.get("ai_labeled", False))
        _update_entry(token, status="published", fb_url=fb_url, ai_labeled=ai_ok)
        ai_badge = "🤖 Đã gắn nhãn <b>AI info</b>" if ai_ok else "📄 Không gắn nhãn AI"
        link_line = f'\n🔗 <a href="{html.escape(fb_url)}">Xem bài đăng trên Fanpage</a>' if fb_url else f"\n🆔 Video ID: <code>{html.escape(str(res.get('id') or ''))}</code>"
        await _edit_caption_or_text(
            message,
            f"✅ <b>Đã đăng thành công lên Fanpage Facebook!</b>\n"
            f"📁 <code>{html.escape(video_path.name)}</code> • {ai_badge}{link_line}",
        )
    except Exception as exc:  # noqa: BLE001
        LOGGER.exception("Đăng Fanpage từ FB Clip Studio thất bại (token=%s)", token)
        retry_kb = InlineKeyboardMarkup([
            [InlineKeyboardButton("🔁 Thử đăng lại (Gắn nhãn AI)", callback_data=f"{CALLBACK_PREFIX}approve_ai:{token}")],
            [InlineKeyboardButton("❌ Bỏ qua", callback_data=f"{CALLBACK_PREFIX}reject:{token}")],
        ])
        await _edit_caption_or_text(
            message,
            f"❌ <b>Đăng Fanpage thất bại:</b>\n<code>{html.escape(str(exc)[:350])}</code>",
            markup=retry_kb,
        )
    finally:
        _busy.discard(token)


async def handle_callback(query: Any) -> None:
    data = str(query.data or "")[len(CALLBACK_PREFIX):]
    action, _, token = data.partition(":")
    entry = _get_entry(token)
    if not entry:
        await query.answer("Yêu cầu duyệt này đã hết hạn.", show_alert=True)
        return

    if action == "reject":
        _update_entry(token, status="rejected")
        await query.answer("Đã bỏ qua clip này.")
        await _edit_caption_or_text(
            query.message,
            f"⏭ <b>Đã bỏ qua</b> — không đăng <code>{html.escape(str(entry.get('filename') or ''))}</code> lên Fanpage.",
        )
        return

    if action in ("approve_ai", "approve_noai"):
        if token in _busy:
            await query.answer("⏳ Đang đăng lên Fanpage rồi, chờ chút…")
            return
        if entry.get("status") == "published":
            await query.answer("Clip này đã được đăng lên Fanpage rồi!", show_alert=True)
            return
        _busy.add(token)
        is_ai = action == "approve_ai"
        await query.answer("🚀 Đang đăng lên Fanpage (gắn nhãn AI)..." if is_ai else "🚀 Đang đăng lên Fanpage...")
        task = asyncio.create_task(_publish_task(query.message, token, is_ai_generated=is_ai))
        _bg_tasks.add(task)
        task.add_done_callback(_bg_tasks.discard)
        return

    await query.answer()
