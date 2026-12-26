"""Telegram "🚀 /post-video" (/post_video) — send a video → auto cover logo + splice meme → publish.

Flow:
  1. User runs /post-video (or /post_video) and sends a video (or pastes a local file path).
  2. Bot downloads the video into storage/downloads/ and automatically:
     a. Covers the logo with the sticker (core.watermark.ensure_logo_free(..., prefer="sticker"));
     b. Splices a matching meme at the funniest moment (Antigravity via core.video_merger.apply_antigravity_meme,
        falling back to core.publish_schedule.add_meme when Antigravity is offline).
  3. Bot presents 3 publish options:
     • ▶️ Đăng YouTube (có intro)        — attaches YouTube intro/outro (core.video_merger.apply_youtube_intro)
                                           and uploads to YouTube immediately;
     • 👤 Đăng Facebook cá nhân          — sends the logo-covered + meme-spliced video (NO YouTube intro)
                                           + copy-ready Facebook caption & hashtags to Telegram;
     • 🚀 Đăng cả 2 (YouTube + FB cá nhân) — runs BOTH concurrently at the same time.

Callback data: "pv:<action>[:<token>]"
"""
from __future__ import annotations

import asyncio
import html
import logging
import secrets
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from filelock import FileLock
from telegram import InlineKeyboardButton, InlineKeyboardMarkup
from telegram.constants import ParseMode
from telegram.error import BadRequest

from core import publish_schedule as ps
from core.config import DOWNLOADS_DIR, STORAGE_DIR
from core.storage import read_json, save_publish_report, write_json_atomic
from core.tele import import_bot, watermark_bot
from core.tele.notifier import send_facebook_manual_pack
from core.video_merger import MergeError, apply_antigravity_meme, apply_youtube_intro
from core.watermark import WatermarkError, cover_logo_with_subscribe, ensure_logo_free

LOGGER = logging.getLogger("short_video_distributor.post_video_bot")
COMMANDS = ["post_video", "postvideo"]
CALLBACK_PREFIX = "pv:"
STATE_FILE = STORAGE_DIR / "telegram_post_videos.json"
MAX_ENTRIES = 60

_waiting: set[str] = set()
_busy: set[str] = set()
_background_tasks: set[asyncio.Task[None]] = set()

PROMPT = (
    "🚀 <b>Đăng video nhanh (/post-video)</b>\n"
    "Gửi video vào đây (dạng video hoặc file, tối đa 1 GB),\n"
    "hoặc dán đường dẫn / tên file trong <code>storage/downloads</code>.\n\n"
    "Bot sẽ tự động:\n"
    "1️⃣ Tải về &amp; <b>che logo</b> bằng nhãn dán\n"
    "2️⃣ Tự động <b>ghép meme</b> vào đoạn hài nhất\n"
    "3️⃣ Cho bạn chọn:\n"
    "   • ▶️ <b>Đăng YouTube</b> (tự ghép intro/outro YouTube)\n"
    "   • 👤 <b>Đăng Facebook cá nhân</b> (gửi video đã che logo + ghép meme kèm caption)\n"
    "   • 🚀 <b>Đăng cả 2</b> (làm đồng thời cả YouTube + Facebook cá nhân)"
)


# ---------------------------------------------------------------- persisted state

def _load() -> dict[str, dict[str, Any]]:
    data = read_json(STATE_FILE, {})
    return data if isinstance(data, dict) else {}


def _save(state: dict[str, dict[str, Any]]) -> None:
    if len(state) > MAX_ENTRIES:
        newest = sorted(state.items(), key=lambda kv: kv[1].get("created", 0))[-MAX_ENTRIES:]
        state = dict(newest)
    STORAGE_DIR.mkdir(parents=True, exist_ok=True)
    write_json_atomic(STATE_FILE, state)


def _lock() -> FileLock:
    STORAGE_DIR.mkdir(parents=True, exist_ok=True)
    return FileLock(str(STATE_FILE) + ".lock", timeout=30)


def _get(token: str) -> dict[str, Any] | None:
    entry = _load().get(token)
    return entry if isinstance(entry, dict) else None


def _update(token: str, **fields: Any) -> dict[str, Any] | None:
    with _lock():
        state = _load()
        if token not in state:
            return None
        state[token].update(fields)
        _save(state)
        return state[token]


def register(
    video: Path,
    *,
    raw_video: Path | None = None,
    title: str = "",
    logo_note: str = "",
    meme_note: str = "",
) -> str:
    token = secrets.token_hex(5)
    with _lock():
        state = _load()
        state[token] = {
            "video": video.name,
            "raw_video": raw_video.name if raw_video else video.name,
            "title": (title or video.stem)[:150],
            "logo_note": logo_note,
            "meme_note": meme_note,
            "created": time.time(),
            "social_posts": None,
            "published": False,
        }
        _save(state)
    return token


def _video_path(entry: dict[str, Any]) -> Path | None:
    name = str(entry.get("video") or "")
    if not name or Path(name).name != name:
        return None
    path = DOWNLOADS_DIR / name
    return path if path.is_file() else None


# ---------------------------------------------------------------- mode & helpers

def is_waiting(chat_id: str | int) -> bool:
    return str(chat_id) in _waiting


def cancel(chat_id: str | int) -> None:
    _waiting.discard(str(chat_id))


def _spawn(coro: Any) -> None:
    task = asyncio.create_task(coro)
    _background_tasks.add(task)
    task.add_done_callback(_background_tasks.discard)


async def _edit(message: Any, text: str, markup: InlineKeyboardMarkup | None = None) -> None:
    try:
        await message.edit_text(
            text[:4000],
            parse_mode=ParseMode.HTML,
            reply_markup=markup,
            disable_web_page_preview=True,
        )
    except BadRequest as exc:
        if "not modified" not in str(exc).lower():
            LOGGER.warning("Không sửa được tin nhắn post_video: %s", exc)


def _attachment(message: Any) -> Any | None:
    if message is None:
        return None
    if getattr(message, "video", None):
        return message.video
    document = getattr(message, "document", None)
    if document and str(getattr(document, "mime_type", "") or "").startswith("video/"):
        return document
    return None


def _raw_video_path(entry: dict[str, Any]) -> Path | None:
    name = str(entry.get("raw_video") or entry.get("video") or "")
    if not name or Path(name).name != name:
        return None
    path = DOWNLOADS_DIR / name
    return path if path.is_file() else None


def publish_markup(token: str) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup([
        [InlineKeyboardButton("▶️ Đăng YouTube (có intro)", callback_data=f"{CALLBACK_PREFIX}yt:{token}")],
        [InlineKeyboardButton("🔔 Đăng YouTube (che ĐÃ ĐĂNG KÝ)", callback_data=f"{CALLBACK_PREFIX}yt_sub:{token}")],
        [InlineKeyboardButton("👤 Đăng Facebook cá nhân", callback_data=f"{CALLBACK_PREFIX}fb:{token}")],
        [InlineKeyboardButton("🚀 Đăng cả 2 (YouTube + FB cá nhân)", callback_data=f"{CALLBACK_PREFIX}both:{token}")],
        [InlineKeyboardButton("✖️ Đóng", callback_data=f"{CALLBACK_PREFIX}close:{token}")],
    ])


def ready_text(entry: dict[str, Any]) -> str:
    lines = [
        f"✅ <b>Video đã xử lý xong!</b>",
        f"🎞 <code>{html.escape(str(entry.get('video') or ''))}</code>",
    ]
    if entry.get("logo_note"):
        lines.append(f"🐒 Che logo: {html.escape(str(entry['logo_note']))}")
    if entry.get("meme_note"):
        lines.append(f"🎭 Ghép meme: {html.escape(str(entry['meme_note']))}")
    lines.append(
        "\nChọn cách đăng bên dưới:\n"
        "• <b>▶️ Đăng YouTube (có intro)</b>: dùng bản đã che nhãn dán, ghép intro/outro YouTube rồi đăng ngay.\n"
        "• <b>🔔 Đăng YouTube (che ĐÃ ĐĂNG KÝ)</b>: che logo bằng nút <b>▶ ĐÃ ĐĂNG KÝ 🔔</b> thay vì nhãn dán khỉ, ghép intro rồi đăng YouTube.\n"
        "• <b>👤 Đăng Facebook cá nhân</b>: gửi video đã che logo + ghép meme (không intro) kèm caption để bạn tự đăng.\n"
        "• <b>🚀 Đăng cả 2</b>: thực hiện đồng thời cả 2 việc cùng lúc."
    )
    return "\n".join(lines)


# ---------------------------------------------------------------- entry points

async def start_mode(message: Any) -> None:
    _waiting.add(str(message.chat_id))
    await message.reply_text(
        PROMPT,
        parse_mode=ParseMode.HTML,
        reply_markup=InlineKeyboardMarkup([[InlineKeyboardButton("❌ Hủy", callback_data=f"{CALLBACK_PREFIX}cancel")]]),
    )


async def handle_command(message: Any, args: list[str]) -> None:
    """/post-video or /post_video [path] — with a path: process right away; else wait for a video."""
    if args:
        path = import_bot.resolve_source_path(" ".join(args))
        if path is None:
            await message.reply_text(
                "⚠️ Không thấy file video ở đường dẫn đó (.mp4, .mov, .webm, .mkv, .m4v).",
            )
            return
        try:
            video = await asyncio.to_thread(import_bot.import_local_file, path)
        except OSError as exc:
            await message.reply_text(f"❌ Không chép được video: {html.escape(str(exc))}", parse_mode=ParseMode.HTML)
            return
        _spawn(_process_video(message, video))
        return
    await start_mode(message)


async def handle_text(message: Any, text: str) -> bool:
    """Catch literal '/post-video' (hyphenated) anywhere, or a pasted path while waiting."""
    stripped = (text or "").strip()
    lower = stripped.lower()
    if lower == "/post-video" or lower.startswith("/post-video "):
        rest = stripped[len("/post-video"):].strip()
        await handle_command(message, rest.split() if rest else [])
        return True
    if not is_waiting(message.chat_id):
        return False
    source = import_bot.resolve_source_path(stripped)
    if source is None:
        await message.reply_text(
            "⚠️ Hãy gửi trực tiếp file video vào đây, hoặc dán đúng đường dẫn file video (.mp4, .mov, .webm, .mkv).",
        )
        return True
    cancel(message.chat_id)
    try:
        video = await asyncio.to_thread(import_bot.import_local_file, source)
    except OSError as exc:
        await message.reply_text(f"❌ Không chép được video: {html.escape(str(exc))}", parse_mode=ParseMode.HTML)
        return True
    _spawn(_process_video(message, video))
    return True


async def handle_video(message: Any) -> bool:
    """Receive a video while in /post-video mode (or with /post-video caption). True when consumed."""
    attachment = _attachment(message)
    if attachment is None:
        return False
    caption = str(getattr(message, "caption", "") or "").strip()
    cap_low = caption.lower()
    triggered_by_caption = any(cap_low.startswith(tag) for tag in ("/post-video", "/post_video", "/postvideo"))
    if not (is_waiting(message.chat_id) or triggered_by_caption):
        return False
    cancel(message.chat_id)
    size = int(getattr(attachment, "file_size", 0) or 0)
    if size > watermark_bot.MAX_DOWNLOAD_BYTES:
        await message.reply_text(
            f"⚠️ Video {size / 1024 / 1024:.0f} MB vượt giới hạn 1 GB. "
            "Hãy dán đường dẫn file trên máy sau lệnh /post-video."
        )
        return True
    status = await message.reply_text("⏳ Đang tải video từ Telegram về…")
    video = DOWNLOADS_DIR / import_bot.safe_video_name(str(getattr(attachment, "file_name", "") or ""))
    try:
        tg_file = await attachment.get_file()
        await tg_file.download_to_drive(custom_path=video)
    except Exception as exc:  # noqa: BLE001
        LOGGER.exception("Tải video /post-video từ Telegram thất bại.")
        video.unlink(missing_ok=True)
        err_msg = str(exc)
        if "file is too big" in err_msg.lower():
            await _edit(
                status,
                f"⚠️ Video {size / 1024 / 1024:.0f} MB vượt giới hạn tải trực tiếp qua chat của Telegram (~20 MB).\n"
                "👉 Với video CapCut lớn (tới <b>1 GB</b>), hãy dán <b>đường dẫn file trên máy</b> sau lệnh <code>/post-video</code>.",
            )
        else:
            await _edit(status, f"❌ Không tải được video: {html.escape(err_msg[:300])}")
        return True
    clean_title = ""
    if caption and not triggered_by_caption:
        clean_title = caption[:120]
    elif triggered_by_caption:
        parts = caption.split(None, 1)
        clean_title = parts[1].strip()[:120] if len(parts) > 1 else ""
    _spawn(_process_video(message, video, title=clean_title, status=status))
    return True


# ---------------------------------------------------------------- auto cover logo + splice meme

def _auto_cover_logo(video: Path) -> tuple[Path, str]:
    """Cover logo with sticker (ensure_logo_free prefer='sticker'). Never blocks if video has no logo."""
    try:
        cleaned = ensure_logo_free(video, prefer="sticker")
        return cleaned, f"Đã che logo ({cleaned.name})"
    except WatermarkError as exc:
        LOGGER.warning("/post-video: không che được logo cho %s (%s) — giữ video gốc.", video.name, exc)
        return video, f"Bỏ qua ({str(exc)[:120]})"


def _auto_splice_meme(video: Path, title: str = "") -> tuple[Path, str]:
    """Splice meme automatically: try Antigravity first, else fall back to core.publish_schedule.add_meme."""
    from core import antigravity_bridge as ag
    from core import meme_library as ml

    if not ml.list_memes():
        return video, "Kho meme đang trống — giữ nguyên video"
    if ag.is_bridge_configured():
        try:
            out, info = apply_antigravity_meme(video, title=title)
            return out, f"Đã chèn “{info.get('meme_name', 'meme')}” tại giây {float(info.get('at') or 0):.1f}s (Antigravity)"
        except MergeError as exc:
            LOGGER.warning("/post-video: Antigravity meme lỗi (%s) — thử chế độ tự động dự phòng.", exc)
    out, info = ps.add_meme(video, {"meme": "auto"}, {"title": title or video.stem})
    if isinstance(info, dict) and info.get("name"):
        return out, f"Đã chèn “{info['name']}” tại giây {float(info.get('at') or 0):.1f}s"
    if isinstance(info, dict) and info.get("error"):
        return video, f"Không chèn được meme ({info['error'][:120]})"
    return video, "Không chèn meme — giữ nguyên video"


async def _process_video(
    message: Any,
    raw_video: Path,
    *,
    title: str = "",
    status: Any = None,
) -> None:
    if status is None:
        status = await message.reply_text("⏳ [1/2] Đang che logo bằng nhãn dán…")
    else:
        await _edit(status, "⏳ [1/2] Đang che logo bằng nhãn dán…")
    try:
        logo_video, logo_note = await asyncio.to_thread(_auto_cover_logo, raw_video)
        await _edit(
            status,
            f"✅ [1/2] Che logo xong: {html.escape(logo_note)}\n"
            "⏳ [2/2] Đang tự động ghép meme vào đoạn hài nhất…",
        )
        final_video, meme_note = await asyncio.to_thread(_auto_splice_meme, logo_video, title)
        token = register(
            final_video,
            raw_video=raw_video,
            title=title or raw_video.stem,
            logo_note=logo_note,
            meme_note=meme_note,
        )
        entry = _get(token) or {}
        await _edit(status, ready_text(entry), publish_markup(token))
    except Exception as exc:  # noqa: BLE001
        LOGGER.exception("Xử lý video /post-video thất bại.")
        await _edit(status, f"❌ Lỗi xử lý video: {html.escape(str(exc)[:400])}")


# ---------------------------------------------------------------- publish (YouTube / Facebook / Both)

def _prepare_captions(video: Path, entry: dict[str, Any]) -> dict[str, Any]:
    """Ensure social_posts for YouTube & Facebook (Antigravity when available, else clean fallback)."""
    from core import upload_captions as uc

    if isinstance(entry.get("social_posts"), dict) and entry["social_posts"]:
        return {"title": str(entry.get("title") or video.stem), "social_posts": entry["social_posts"]}
    fallback_title = str(entry.get("title") or video.stem).strip()[:120]
    fallback = {
        "title": fallback_title,
        "social_posts": {
            "youtube": {"title": fallback_title, "caption": fallback_title, "hashtags": "#Shorts"},
            "facebook": {"title": fallback_title, "caption": fallback_title, "hashtags": "#reelsfb"},
        },
    }
    try:
        try:
            transcript = uc.transcribe_video(video)
        except uc.UploadCaptionError:
            transcript = {"text": "", "segments": [], "duration": 0}
        result = uc.captions_with_antigravity(video, transcript, fallback_title)
        return {"title": result["title"], "social_posts": result["social_posts"]}
    except Exception as exc:  # noqa: BLE001 — never block posting if Antigravity is offline
        LOGGER.warning("/post-video: không viết được caption Antigravity (%s) — dùng tiêu đề mặc định.", exc)
        return fallback


def _upload_youtube_with_intro(video: Path, idea: dict[str, Any]) -> dict[str, Any]:
    """Attach YouTube intro/outro clip (core.video_merger.apply_youtube_intro) and upload to YouTube."""
    from core.social_uploader import parse_hashtags, publish_to_social

    yt_video = video
    intro_kind = ""
    try:
        yt_video, intro_kind = apply_youtube_intro(video)
    except MergeError as exc:
        LOGGER.warning("/post-video: không ghép được intro/outro YouTube (%s) — đăng video không intro.", exc)

    yt_post = (idea.get("social_posts") or {}).get("youtube") or {}
    res = dict(publish_to_social(
        str(yt_video),
        title=str(idea.get("title") or ""),
        platform_configs={
            "youtube": {
                "enabled": True,
                "title": str(yt_post.get("title") or idea.get("title") or yt_video.stem),
                "caption": str(yt_post.get("caption") or ""),
                "hashtags": parse_hashtags(str(yt_post.get("hashtags") or "")),
                "publish_at": None,
                "made_for_kids": False,
            },
            "tiktok": {"enabled": False},
            "facebook": {"enabled": False},
        },
    ).get("youtube") or {})
    res["video"] = yt_video.name
    res["outro"] = bool(intro_kind)
    res["intro_kind"] = intro_kind
    return res


async def _send_facebook_personal(bot: Any, chat_id: str, video: Path, idea: dict[str, Any]) -> dict[str, Any]:
    """Send the logo-covered + meme-spliced video (NO YouTube intro) + caption to Telegram for personal FB."""
    from core.facebook import captions as fb_captions

    caption = ps.format_facebook_manual_caption(idea)
    fb_status = {
        "success": True,
        "manual": True,
        "outro": False,
        "account": fb_captions.account_label("personal"),
        "video": video.name,
        "video_path": str(video),
        "caption": caption,
        "message": "Đã gửi video (che logo + ghép meme) & caption lên Telegram để bạn tự đăng Facebook cá nhân.",
    }
    await send_facebook_manual_pack(bot, chat_id, str(idea.get("title") or video.stem), fb_status)
    return fb_status


async def _run_publish(message: Any, token: str, mode: str) -> None:
    """mode: 'yt' | 'fb' | 'both'."""
    status_msg = None
    try:
        entry = _get(token)
        if entry is None:
            await message.reply_text("❌ Không tìm thấy phiên video này, hãy gửi lại qua /post-video.")
            return
        video = _video_path(entry)
        if video is None:
            await message.reply_text("❌ Không còn file video trong storage/downloads.")
            return

        label = {
            "yt": "▶️ YouTube (có intro)",
            "yt_sub": "🔔 YouTube (che nút ĐÃ ĐĂNG KÝ + intro)",
            "fb": "👤 Facebook cá nhân",
            "both": "🚀 cả YouTube (có intro) & 👤 Facebook cá nhân cùng lúc",
        }[mode]
        status_msg = await message.reply_text(f"⏳ Đang chuẩn bị caption & thực hiện đăng {label}…")

        cap_data = await asyncio.to_thread(_prepare_captions, video, entry)
        _update(token, title=cap_data["title"], social_posts=cap_data["social_posts"])
        idea = {
            "title": cap_data["title"],
            "social_posts": cap_data["social_posts"],
            "caption": str(((cap_data["social_posts"].get("facebook") or {}).get("caption")) or ""),
            "hashtags": str(((cap_data["social_posts"].get("facebook") or {}).get("hashtags")) or ""),
        }

        bot = message.get_bot()
        chat_id = str(message.chat_id)
        statuses: dict[str, Any] = {}

        if mode == "yt":
            statuses["youtube"] = await asyncio.to_thread(_upload_youtube_with_intro, video, idea)
        elif mode == "yt_sub":
            base_raw = _raw_video_path(entry) or video
            sub_res = await asyncio.to_thread(cover_logo_with_subscribe, base_raw, force=True)
            yt_source = sub_res.output
            statuses["youtube"] = await asyncio.to_thread(_upload_youtube_with_intro, yt_source, idea)
        elif mode == "fb":
            statuses["facebook"] = await _send_facebook_personal(bot, chat_id, video, idea)
        else:  # both — run YouTube upload (with intro) and Facebook personal pack concurrently!
            yt_res, fb_res = await asyncio.gather(
                asyncio.to_thread(_upload_youtube_with_intro, video, idea),
                _send_facebook_personal(bot, chat_id, video, idea),
            )
            statuses["youtube"] = yt_res
            statuses["facebook"] = fb_res

        _update(token, published=True)
        await asyncio.to_thread(
            save_publish_report,
            {
                "id": f"pv_{int(time.time())}_{secrets.token_hex(3)}",
                "item_id": f"pv_{token}",
                "title": idea["title"],
                "video_path": str(video),
                "video_name": video.name,
                "published_at": datetime.now(timezone.utc).astimezone().strftime("%Y-%m-%d %H:%M:%S"),
                "source": "telegram_post_video",
                "statuses": statuses,
            },
        )
        lines = [f"🚀 <b>Kết quả /post-video</b> — {html.escape(idea['title'][:150])}"]
        if "youtube" in statuses:
            lines.append(ps.target_status_line("youtube", statuses["youtube"]))
        if "facebook" in statuses:
            lines.append(ps.target_status_line("facebook", statuses["facebook"]))
        await _edit(status_msg, "\n".join(lines))
    except Exception as exc:  # noqa: BLE001
        LOGGER.exception("Đăng video /post-video (%s) thất bại.", mode)
        if status_msg is not None:
            await _edit(status_msg, f"❌ Đăng thất bại: {html.escape(str(exc)[:400])}")
        else:
            await message.reply_text(f"❌ Đăng thất bại: {html.escape(str(exc)[:400])}")
    finally:
        _busy.discard(token)


# ---------------------------------------------------------------- callbacks

async def handle_callback(query: Any) -> None:
    raw = str(query.data or "")[len(CALLBACK_PREFIX):]
    action, _, token = raw.partition(":")
    if action == "cancel":
        cancel(query.message.chat_id)
        await query.answer("Đã hủy.")
        await _edit(query.message, "👌 Đã hủy chế độ /post-video.")
        return
    if action == "close":
        await query.answer()
        try:
            await query.edit_message_reply_markup(reply_markup=None)
        except BadRequest:
            pass
        return
    if action not in {"yt", "yt_sub", "fb", "both"} or not token:
        await query.answer()
        return
    entry = _get(token)
    if entry is None or _video_path(entry) is None:
        await query.answer("Video này không còn trong storage/downloads, hãy gửi lại qua /post-video.", show_alert=True)
        return
    if token in _busy:
        await query.answer("⏳ Đang xử lý, chờ chút…")
        return
    labels = {
        "yt": "▶️ Đang ghép intro & đăng YouTube…",
        "yt_sub": "🔔 Đang che nút ĐÃ ĐĂNG KÝ, ghép intro & đăng YouTube…",
        "fb": "👤 Đang gửi video (che logo + meme) & caption Facebook cá nhân…",
        "both": "🚀 Đang đăng YouTube (có intro) & gửi Facebook cá nhân cùng lúc…",
    }
    await query.answer(labels[action])
    _busy.add(token)
    _spawn(_run_publish(query.message, token, action))
