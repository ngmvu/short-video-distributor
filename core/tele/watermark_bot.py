"""Telegram "🧽 Xóa logo ✦" — remove the Gemini/Veo sparkle from a video, without cropping,
or (🐒 /chelogo) cover it with the khỉ & chú sticker sized to just hide it.

Ways to use it:
  • tap the menu button or /xoalogo, then send a video (as video or file, ≤20 MB — Telegram's bot
    download limit) or a file path / file name from storage/downloads;
  • /xoalogo <đường dẫn hoặc tên file> — process a local file directly;
  • reply /xoalogo to a video message.
The chat stays in this mode until "✅ Xong" / another menu button / /cancel.

Callback data: "xoalogo:done" | "xoalogo:mode:<remove|sticker>"
"""
from __future__ import annotations

import asyncio
import html
import logging
import uuid
from pathlib import Path
from typing import Any, Callable

from telegram import InlineKeyboardButton, InlineKeyboardMarkup
from telegram.constants import ParseMode
from telegram.error import BadRequest

from core.config import DOWNLOADS_DIR, STORAGE_DIR
from core.tele.notifier import send_video_file
from core.video_merger import MergeError, apply_veo_crop, convert_aspect_ratio_blur
from core.watermark import (
    WatermarkError,
    cover_logo_with_sticker,
    cover_logo_with_subscribe,
    crop_veo_logo,
    remove_gemini_watermark,
)

LOGGER = logging.getLogger("short_video_distributor.watermark_bot")
COMMANDS = ["xoalogo", "xoa_logo", "watermark"]
STICKER_COMMANDS = ["chelogo", "che_logo", "nhandan"]
SUBSCRIBE_COMMANDS = ["chedangky", "che_dang_ky", "chesub", "che_sub"]
TO_916_COMMANDS = ["chuyen916", "chuyen_916", "to916", "doc916"]
TO_169_COMMANDS = ["chuyen169", "chuyen_169", "to169", "ngang169"]
FLIP_ASPECT_COMMANDS = ["doikhung", "doi_khung", "doityle", "doi_ty_le"]
MODES = ("remove", "veo", "sticker", "subscribe", "to_916", "to_169", "flip_aspect")
CALLBACK_PREFIX = "xoalogo:"
UPLOAD_DIR = STORAGE_DIR / "watermark"
MAX_DOWNLOAD_BYTES = 1024 * 1024 * 1024  # 1 GB limit (CapCut videos)
MAX_SEND_BYTES = 50 * 1024 * 1024  # Telegram cloud Bot API send limit
_waiting: dict[str, str] = {}  # chat_id -> mode
_job_lock = asyncio.Lock()
_background_tasks: set[asyncio.Task[None]] = set()

PROMPTS = {
    "remove": "🧽 <b>Xóa logo ✦ Gemini</b> (không cắt khung, giữ nguyên độ phân giải)\n",
    "veo": "✂️ <b>Xóa logo Veo</b> (cắt bỏ phần đáy có logo Veo, giữ đúng tỉ lệ 9:16 &amp; độ phân giải)\n",
    "sticker": "🐒 <b>Che logo ✦ bằng nhãn dán khỉ &amp; chú</b> (nhãn vừa đủ che kín logo, giữ nguyên khung)\n",
    "subscribe": "🔔 <b>Che logo bằng nút ▶ ĐÃ ĐĂNG KÝ 🔔</b> (che góc dưới phải để đăng YouTube, giữ nguyên 1080p)\n",
    "to_916": "📱 <b>Đổi 16:9 → 9:16 (mờ viền trên dưới, không cắt ảnh)</b> — Full HD 1080×1920 đăng YouTube Shorts\n",
    "to_169": "🖥 <b>Đổi 9:16 → 16:9 (mờ viền hai bên, không cắt ảnh)</b> — Full HD 1920×1080 đăng YouTube ngang\n",
    "flip_aspect": "🔄 <b>Tự động đảo khung 16:9 ↔ 9:16 (mờ viền, không cắt ảnh)</b> — Full HD 1080p đăng YouTube\n",
}
PROMPT_TAIL = (
    "📎 Gửi video vào đây (dạng video hoặc file, tối đa 1 GB),\n"
    "dán <b>link video Facebook / TikTok / YouTube</b> (bot tự tải về rồi xử lý),\n"
    "hoặc gửi tên / đường dẫn file trong <code>storage/downloads</code>.\n"
    "Bấm ✅ Xong khi không cần nữa."
)
PROMPT = PROMPTS["remove"] + PROMPT_TAIL


def is_waiting(chat_id: str | int) -> bool:
    return str(chat_id) in _waiting


def cancel(chat_id: str | int) -> None:
    _waiting.pop(str(chat_id), None)


def mode_of(chat_id: str | int) -> str:
    return _waiting.get(str(chat_id), "remove")


def _done_markup(mode: str | None = None) -> InlineKeyboardMarkup:
    row1 = []
    row2 = []
    row3 = []
    if mode != "remove":
        row1.append(InlineKeyboardButton("🧽 Xóa logo ✦", callback_data=f"{CALLBACK_PREFIX}mode:remove"))
    if mode != "veo":
        row1.append(InlineKeyboardButton("✂️ Xóa logo Veo", callback_data=f"{CALLBACK_PREFIX}mode:veo"))
    if mode != "sticker":
        row2.append(InlineKeyboardButton("🐒 Che logo", callback_data=f"{CALLBACK_PREFIX}mode:sticker"))
    if mode != "subscribe":
        row2.append(InlineKeyboardButton("🔔 Che ĐÃ ĐĂNG KÝ", callback_data=f"{CALLBACK_PREFIX}mode:subscribe"))
    if mode != "to_916":
        row3.append(InlineKeyboardButton("📱 16:9→9:16 mờ viền", callback_data=f"{CALLBACK_PREFIX}mode:to_916"))
    if mode != "to_169":
        row3.append(InlineKeyboardButton("🖥 9:16→16:9 mờ viền", callback_data=f"{CALLBACK_PREFIX}mode:to_169"))
    rows = [r for r in (row1, row2, row3) if r]
    rows.append([InlineKeyboardButton("✅ Xong", callback_data=f"{CALLBACK_PREFIX}done")])
    return InlineKeyboardMarkup(rows)


async def start_mode(message: Any, mode: str = "remove") -> None:
    mode = mode if mode in MODES else "remove"
    _waiting[str(message.chat_id)] = mode
    await message.reply_text(
        PROMPTS[mode] + PROMPT_TAIL, parse_mode=ParseMode.HTML, reply_markup=_done_markup(mode)
    )


def resolve_local_video(text: str) -> Path | None:
    """A file name in storage/downloads or any local video path pasted in chat → existing Path."""
    raw = text.strip().strip('"').strip("'").strip()
    if not raw or "\n" in raw or not raw.lower().endswith((".mp4", ".mov", ".webm", ".mkv", ".m4v")):
        return None
    candidate = Path(raw).expanduser()
    if not candidate.is_absolute():
        candidate = DOWNLOADS_DIR / raw
    try:
        resolved = candidate.resolve(strict=True)
    except OSError:
        return None
    if not resolved.is_file() or resolved.stat().st_size <= 0:
        return None
    return resolved


def _find_local_video_fallback(raw_name: str, size: int) -> Path | None:
    """When Telegram Cloud Bot API refuses (>20 MB 'File is too big'), try finding the exact file
    already on this PC (storage/downloads, Desktop, Downloads, Videos, CapCut exports)."""
    home = Path.home()
    search_dirs = [
        DOWNLOADS_DIR,
        home / "Downloads",
        home / "Desktop",
        home / "Videos",
        home / "Videos" / "CapCut",
    ]
    video_exts = {".mp4", ".mov", ".webm", ".mkv", ".m4v"}
    name_low = Path(raw_name).name.lower() if raw_name else ""
    by_name: Path | None = None
    for folder in search_dirs:
        if not folder.is_dir():
            continue
        try:
            for item in folder.iterdir():
                if not item.is_file() or item.suffix.lower() not in video_exts:
                    continue
                try:
                    st_size = item.stat().st_size
                except OSError:
                    continue
                if size > 0 and st_size == size:
                    return item
                if name_low and item.name.lower() == name_low and by_name is None:
                    by_name = item
        except OSError:
            continue
    return by_name


def _video_attachment(message: Any) -> Any | None:
    if message is None:
        return None
    if getattr(message, "video", None):
        return message.video
    document = getattr(message, "document", None)
    if document and str(getattr(document, "mime_type", "") or "").startswith("video/"):
        return document
    return None


async def handle_text(message: Any, text: str) -> bool:
    """While waiting: a pasted FB/TT/YT link or file name/path. Returns True when consumed."""
    if not is_waiting(message.chat_id):
        return False
    from core.link_transcriber import extract_video_links

    links = extract_video_links(text or "")[0]
    if links:
        mode = mode_of(message.chat_id)
        for url in links[:3]:
            start_job(message, source_url=url, mode=mode)
        return True
    path = resolve_local_video(text)
    if path is None:
        await message.reply_text(
            "⚠️ Không thấy link video (Facebook / TikTok / YouTube) hoặc file video đó trong <code>storage/</code>.\n"
            "Hãy gửi video trực tiếp, dán link Facebook/TikTok/YouTube, hoặc gửi đúng tên file (vd: <code>abc-scene3.mp4</code>).",
            parse_mode=ParseMode.HTML,
            reply_markup=_done_markup(mode_of(message.chat_id)),
        )
        return True
    start_job(message, local_path=path, mode=mode_of(message.chat_id))
    return True


async def handle_video(message: Any, force: bool = False, mode: str | None = None) -> bool:
    """A video/document sent while waiting (or with /xoalogo caption). True when consumed."""
    attachment = _video_attachment(message)
    if attachment is None:
        return False
    caption = str(getattr(message, "caption", "") or "").lower()
    sticker_caption = any(f"/{c}" in caption for c in STICKER_COMMANDS)
    subscribe_caption = any(f"/{c}" in caption for c in SUBSCRIBE_COMMANDS)
    to_916_caption = any(f"/{c}" in caption for c in TO_916_COMMANDS)
    to_169_caption = any(f"/{c}" in caption for c in TO_169_COMMANDS)
    flip_caption = any(f"/{c}" in caption for c in FLIP_ASPECT_COMMANDS)
    if not (
        force
        or is_waiting(message.chat_id)
        or sticker_caption
        or subscribe_caption
        or to_916_caption
        or to_169_caption
        or flip_caption
        or any(f"/{c}" in caption for c in COMMANDS)
    ):
        return False
    mode = mode or (
        "to_916" if to_916_caption
        else (
            "to_169" if to_169_caption
            else (
                "flip_aspect" if flip_caption
                else ("subscribe" if subscribe_caption else ("sticker" if sticker_caption else mode_of(message.chat_id)))
            )
        )
    )
    size = int(getattr(attachment, "file_size", 0) or 0)
    if size > MAX_DOWNLOAD_BYTES:
        await message.reply_text(
            f"⚠️ Video {size / 1024 / 1024:.0f} MB, vượt giới hạn 1 GB. "
            "Hãy gửi tên hoặc đường dẫn file trên máy (vd: trong <code>storage/downloads</code>).",
            parse_mode=ParseMode.HTML,
        )
        return True
    start_job(message, attachment=attachment, mode=mode)
    return True


async def handle_command(message: Any, args: list[str], mode: str = "remove") -> None:
    """/xoalogo, /chelogo, /chedangky, /chuyen916, /chuyen169, /doikhung [file hoặc link FB/TT/YT]."""
    if args:
        raw_arg = " ".join(args)
        from core.link_transcriber import extract_video_links

        links = extract_video_links(raw_arg)[0]
        if links:
            for url in links[:3]:
                start_job(message, source_url=url, mode=mode)
            return
        path = resolve_local_video(raw_arg)
        if path is None:
            await message.reply_text(
                "⚠️ Không thấy link video hoặc file video đó trong <code>storage/</code>.",
                parse_mode=ParseMode.HTML,
            )
            return
        start_job(message, local_path=path, mode=mode)
        return
    reply = getattr(message, "reply_to_message", None)
    if _video_attachment(reply) is not None:
        await handle_video(reply, force=True, mode=mode)
        return
    if reply is not None:
        reply_text = str(getattr(reply, "text", "") or getattr(reply, "caption", "") or "")
        from core.link_transcriber import extract_video_links

        reply_links = extract_video_links(reply_text)[0]
        if reply_links:
            start_job(message, source_url=reply_links[0], mode=mode)
            return
    await start_mode(message, mode)


def start_job(
    message: Any,
    *,
    local_path: Path | None = None,
    attachment: Any = None,
    source_url: str | None = None,
    markup_for: Callable[[Path], InlineKeyboardMarkup | None] | None = None,
    mode: str = "remove",
) -> None:
    """Run the job in the background; `markup_for(output)` adds buttons."""
    task = asyncio.create_task(_run_and_reply(message, local_path, attachment, source_url, markup_for, mode))
    _background_tasks.add(task)
    task.add_done_callback(_background_tasks.discard)


async def _run_and_reply(
    message: Any,
    local_path: Path | None,
    attachment: Any,
    source_url: str | None,
    markup_for: Callable[[Path], InlineKeyboardMarkup | None] | None = None,
    mode: str = "remove",
) -> None:
    sticker = mode == "sticker"
    subscribe = mode == "subscribe"
    veo = mode == "veo"
    aspect_mode = mode in ("to_916", "to_169", "flip_aspect")
    verb = (
        "đổi khung hình sang 9:16 (mờ viền trên dưới, không cắt ảnh)"
        if mode == "to_916"
        else (
            "đổi khung hình sang 16:9 (mờ viền hai bên, không cắt ảnh)"
            if mode == "to_169"
            else (
                "đảo khung hình 16:9 ↔ 9:16 (mờ viền, không cắt ảnh)"
                if mode == "flip_aspect"
                else (
                    "che logo bằng nút ▶ ĐÃ ĐĂNG KÝ 🔔"
                    if subscribe
                    else ("che logo ✦ bằng nhãn dán" if sticker else ("xóa logo Veo (cắt đáy)" if veo else "xóa logo ✦"))
                )
            )
        )
    )
    queued = " (đang có video khác, chạy ngay sau)" if _job_lock.locked() else ""
    status = await message.reply_text(f"⏳ Đang {verb}…{queued}")
    async with _job_lock:
        try:
            if local_path is None and source_url:
                from core.link_transcriber import PLATFORM_LABELS, TranscribeError, download_video, video_platform

                label = PLATFORM_LABELS.get(video_platform(source_url) or "", "video")
                await _edit(
                    status,
                    f"⏳ Đang tải video {label} từ link…\n<code>{html.escape(source_url[:200])}</code>",
                )
                try:
                    local_path, _info = await asyncio.to_thread(download_video, source_url, DOWNLOADS_DIR)
                except TranscribeError as exc:
                    raise WatermarkError(str(exc)) from exc
                await _edit(status, f"⏳ Đã tải <code>{html.escape(local_path.name)}</code> — đang {verb}…")
            elif local_path is None:
                raw_name = str(getattr(attachment, "file_name", "") or "").strip()
                matched_local = resolve_local_video(raw_name) if raw_name else None
                if matched_local is not None:
                    local_path = matched_local
                else:
                    UPLOAD_DIR.mkdir(parents=True, exist_ok=True)
                    name = Path(raw_name).stem or "video"
                    local_path = UPLOAD_DIR / f"{name[:60]}-{uuid.uuid4().hex[:8]}.mp4"
                    try:
                        tg_file = await attachment.get_file()
                        await tg_file.download_to_drive(custom_path=local_path)
                    except BadRequest as exc:
                        local_path.unlink(missing_ok=True)
                        size = int(getattr(attachment, "file_size", 0) or 0)
                        found_local = _find_local_video_fallback(raw_name, size)
                        if found_local is not None:
                            LOGGER.info(
                                "Telegram giới hạn tải (>20 MB) → tự tìm thấy file trên máy: %s",
                                found_local,
                            )
                            local_path = found_local
                        elif "file is too big" in str(exc).lower():
                            raise WatermarkError(
                                f"Video nặng {size / 1024 / 1024:.0f} MB vượt giới hạn tải trực tiếp qua chat của Telegram (20 MB). "
                                "Với video CapCut lớn (tới 1 GB), hãy dán trực tiếp đường dẫn file trên máy "
                                "(vd: E:\\Videos\\clip.mp4) vào ngay đây để bot xử lý!"
                            ) from exc
                        else:
                            raise
            # Always place output in storage/downloads when input came from outside storage/downloads
            DOWNLOADS_DIR.mkdir(parents=True, exist_ok=True)
            in_downloads = local_path.resolve().parent == DOWNLOADS_DIR.resolve()
            aspect_result = None
            if aspect_mode:
                target_ratio = "9:16" if mode == "to_916" else ("16:9" if mode == "to_169" else "auto")
                aspect_result = await asyncio.to_thread(
                    convert_aspect_ratio_blur, local_path, target_aspect=target_ratio
                )
                output = aspect_result.output
                result = None
            elif veo:
                dst = None if in_downloads else DOWNLOADS_DIR / f"{local_path.stem}-noveo.mp4"
                output = await asyncio.to_thread(apply_veo_crop, local_path, dst=dst)
                result = None
            elif subscribe:
                dst = None if in_downloads else DOWNLOADS_DIR / f"{local_path.stem}-sub.mp4"
                result = await asyncio.to_thread(cover_logo_with_subscribe, local_path, dst=dst, force=True)
                output = result.output
            else:
                work = cover_logo_with_sticker if sticker else remove_gemini_watermark
                suffix = "-sticker" if sticker else "-nologo"
                dst = None if in_downloads else DOWNLOADS_DIR / f"{local_path.stem}{suffix}.mp4"
                result = await asyncio.to_thread(work, local_path, dst=dst)
                output = result.output
        except (WatermarkError, MergeError) as exc:
            await _edit(status, f"❌ {html.escape(str(exc))}")
            return
        except Exception as exc:  # noqa: BLE001
            LOGGER.exception("Không %s được.", verb)
            await _edit(status, f"❌ Không {verb} được: {html.escape(str(exc)[:400])}")
            return

    rel = output.relative_to(STORAGE_DIR.parent) if output.is_relative_to(STORAGE_DIR.parent) else output
    if aspect_result is not None:
        border_label = "mờ viền trên dưới" if aspect_result.target_aspect == "9:16" else "mờ viền hai bên"
        summary = (
            f"✅ Đã đổi khung hình sang <b>{aspect_result.target_aspect}</b> ({border_label}, không cắt ảnh: "
            f"{aspect_result.src_width}×{aspect_result.src_height} → {aspect_result.width}×{aspect_result.height}).\n"
            f"📁 <code>{html.escape(str(rel))}</code>"
        )
    elif veo:
        summary = f"✅ Đã xóa logo Veo ở đáy (giữ đúng khung 9:16).\n📁 <code>{html.escape(str(rel))}</code>"
    elif subscribe:
        summary = (
            f"✅ Đã che logo bằng nút ▶ ĐÃ ĐĂNG KÝ 🔔 ({result.sticker_width}×{result.sticker_height}px, "
            f"giữ nguyên {result.width}×{result.height}).\n📁 <code>{html.escape(str(rel))}</code>"
        )
    elif sticker:
        summary = (
            f"✅ Đã che logo ✦ bằng nhãn dán {result.sticker_width}×{result.sticker_height}px "
            f"({result.width}×{result.height}, độ khớp logo {result.score:.2f}).\n"
            f"📁 <code>{html.escape(str(rel))}</code>"
        )
    else:
        summary = (
            f"✅ Đã xóa logo ✦ ({result.width}×{result.height}, {result.frames} khung, "
            f"độ khớp {result.score:.2f}).\n📁 <code>{html.escape(str(rel))}</code>"
        )
    await _edit(status, summary)
    markup = markup_for(output) if markup_for else None
    if markup is None and is_waiting(message.chat_id):
        markup = _done_markup(mode_of(message.chat_id))
    if output.stat().st_size > MAX_SEND_BYTES:
        await message.reply_text(
            f"ℹ️ Video đầu ra nặng {output.stat().st_size / 1024 / 1024:.1f} MB (> 50 MB giới hạn gửi lại của Telegram) "
            f"nên đã lưu tại <code>{html.escape(str(rel))}</code>. Bạn vẫn bấm các nút bên dưới để viết caption / đăng YouTube trực tiếp 👇",
            parse_mode=ParseMode.HTML,
            reply_markup=markup,
        )
        return
    icon = (
        "📱" if (aspect_result is not None and aspect_result.target_aspect == "9:16")
        else ("🖥" if aspect_result is not None else ("🔔" if subscribe else ("🐒" if sticker else ("✂️" if veo else "🧽"))))
    )
    try:
        await send_video_file(
            output, f"{icon} {html.escape(output.name)}", message.get_bot(), message.chat_id, markup
        )
        LOGGER.info("Đã gửi video (%s) lên Telegram: %s", verb, output.name)
    except Exception:  # noqa: BLE001
        LOGGER.exception("Không gửi được video đã xóa logo lên Telegram.")
        await message.reply_text("⚠️ Xóa xong nhưng gửi video lên Telegram lỗi; file vẫn ở đường dẫn trên.")


async def _edit(status: Any, text: str) -> None:
    try:
        await status.edit_text(text, parse_mode=ParseMode.HTML)
    except BadRequest:
        pass


async def handle_callback(query: Any) -> None:
    action = str(query.data or "")[len(CALLBACK_PREFIX):]
    await query.answer()
    if action.startswith("mode:"):
        await start_mode(query.message, action.partition(":")[2])
        return
    if action == "done":
        cancel(query.message.chat_id)
        try:
            await query.edit_message_reply_markup(reply_markup=None)
        except BadRequest:
            pass
        await query.message.reply_text("👌 Đã thoát chế độ xóa / che logo.")

