"""Telegram "🎞 Ghép video" (/ghep) — stitch 2+ videos together (chuẩn Full HD 1080p), then optionally:
  • ✂️ Cắt logo Veo ở đáy (vẫn giữ nguyên chuẩn 1080×1920, không viền đen);
  • 🎭 Bỏ meme vào đoạn hay nhất (🤖 Antigravity xem video để chọn đoạn hay nhất & meme phù hợp);
  • ▶️ Ghép intro/outro đăng YouTube (core.youtube.outro / YOUTUBE_INTRO_FILE);
  • 🚀 Đăng MXH / Lên lịch / Xóa logo (chuyển sang import_bot).

Users can toggle the Veo crop / meme / YouTube intro options BEFORE merging (so they run
automatically right during/after stitching) AND/OR trigger them AFTER merging via inline buttons
on the merged video.

Result tokens are persisted in storage/telegram_merges.json so post-merge buttons keep working
after a bot restart.

Callback data: "merge:<action>[:<arg>]"
"""
from __future__ import annotations

import asyncio
import html
import logging
import secrets
import time
from pathlib import Path
from typing import Any

from filelock import FileLock
from telegram import InlineKeyboardButton, InlineKeyboardMarkup
from telegram.constants import ParseMode
from telegram.error import BadRequest

from core.config import DOWNLOADS_DIR, STORAGE_DIR
from core.youtube.outro import video_duration
from core.storage import read_json, write_json_atomic
from core.tele import import_bot, watermark_bot
from core.tele.notifier import send_video_file
from core.video_merger import (
    MergeError,
    apply_antigravity_meme,
    apply_veo_crop,
    apply_youtube_intro,
    merge_videos,
)

LOGGER = logging.getLogger("short_video_distributor.merge_bot")
COMMANDS = ["ghep", "ghep_video", "merge"]
CALLBACK_PREFIX = "merge:"
STATE_FILE = STORAGE_DIR / "telegram_merges.json"
STAGING_DIR = STORAGE_DIR / "merges"
MAX_ENTRIES = 60
MAX_CLIPS = 15

_sessions: dict[str, dict[str, Any]] = {}
_chat_locks: dict[str, asyncio.Lock] = {}
_busy: set[str] = set()
_background_tasks: set[asyncio.Task[None]] = set()


# ---------------------------------------------------------------- persisted result tokens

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


def register_result(
    video: Path,
    *,
    has_veo_crop: bool = False,
    has_meme: bool = False,
    has_yt: bool = False,
    meme_info: dict[str, Any] | None = None,
) -> str:
    token = secrets.token_hex(5)
    with _lock():
        state = _load()
        state[token] = {
            "video": video.name,
            "created": time.time(),
            "has_veo_crop": bool(has_veo_crop),
            "has_meme": bool(has_meme),
            "has_yt": bool(has_yt),
            "meme_info": meme_info,
        }
        _save(state)
    return token


def _get_result(token: str) -> dict[str, Any] | None:
    entry = _load().get(token)
    return entry if isinstance(entry, dict) else None


def _result_video_path(entry: dict[str, Any]) -> Path | None:
    name = str(entry.get("video") or "")
    if not name or Path(name).name != name:
        return None
    path = DOWNLOADS_DIR / name
    return path if path.is_file() else None


# ---------------------------------------------------------------- active session state

def _chat_lock(chat_id: str | int) -> asyncio.Lock:
    cid = str(chat_id)
    lock = _chat_locks.get(cid)
    if lock is None:
        lock = asyncio.Lock()
        _chat_locks[cid] = lock
    return lock


def is_waiting(chat_id: str | int) -> bool:
    return str(chat_id) in _sessions


def _cleanup_staged(clips: list[dict[str, Any]]) -> None:
    for clip in clips:
        if clip.get("staged"):
            try:
                Path(str(clip.get("path") or "")).unlink(missing_ok=True)
            except OSError:
                pass


def cancel(chat_id: str | int) -> None:
    session = _sessions.pop(str(chat_id), None)
    if session:
        _cleanup_staged(session.get("clips") or [])


def _ensure_session(chat_id: str | int) -> dict[str, Any]:
    cid = str(chat_id)
    if cid not in _sessions:
        _sessions[cid] = {
            "clips": [],
            "crop_veo": False,
            "use_meme": False,
            "use_yt_intro": False,
        }
    return _sessions[cid]


# ---------------------------------------------------------------- views

def _fmt_dur(seconds: float | None) -> str:
    if seconds is None or seconds <= 0:
        return "?"
    return f"{seconds:.1f}s"


def panel_text(session: dict[str, Any], note: str = "") -> str:
    clips = session.get("clips") or []
    crop_veo = bool(session.get("crop_veo"))
    use_meme = bool(session.get("use_meme"))
    use_yt = bool(session.get("use_yt_intro"))
    lines = [
        "🎞 <b>Ghép video (xuất chuẩn 1080p)</b>",
        "Gửi lần lượt từ <b>2 video trở lên</b> (dạng video/file ≤ 50 MB, hoặc dán tên/đường dẫn file "
        "trong <code>storage/downloads</code>). Bot ghép theo đúng thứ tự bạn gửi và giữ chuẩn <b>1080×1920</b>.",
        "",
    ]
    if clips:
        total = sum(float(c.get("duration") or 0) for c in clips)
        lines.append(f"📋 <b>Danh sách cần ghép ({len(clips)} video · ~{total:.1f}s):</b>")
        for idx, clip in enumerate(clips, start=1):
            lines.append(
                f"  {idx}. <code>{html.escape(str(clip.get('name') or 'video'))}</code> "
                f"({_fmt_dur(clip.get('duration'))})"
            )
    else:
        lines.append("📋 <i>Chưa có video nào trong danh sách.</i>")
    lines += [
        "",
        "⚙️ <b>Tùy chọn khi ghép:</b>",
        f"• ✂️ Cắt logo Veo ở đáy (vẫn giữ nguyên 1080×1920): <b>{'Bật' if crop_veo else 'Tắt'}</b>",
        f"• 🎭 Bỏ meme vào đoạn hay nhất (🤖 Antigravity xem): <b>{'Bật' if use_meme else 'Tắt'}</b>",
        f"• ▶️ Ghép intro đăng YouTube: <b>{'Bật' if use_yt else 'Tắt'}</b>",
        "<i>(Ghép xong bạn vẫn có nút bấm cắt logo Veo / bỏ meme / ghép intro YouTube bất cứ lúc nào.)</i>",
    ]
    if note:
        lines += ["", note]
    return "\n".join(lines)


def panel_markup(session: dict[str, Any]) -> InlineKeyboardMarkup:
    p = CALLBACK_PREFIX
    clips = session.get("clips") or []
    crop_veo = bool(session.get("crop_veo"))
    use_meme = bool(session.get("use_meme"))
    use_yt = bool(session.get("use_yt_intro"))
    rows: list[list[InlineKeyboardButton]] = [
        [
            InlineKeyboardButton(
                f"{'✅' if crop_veo else '⬜'} ✂️ Cắt logo Veo (giữ 1080×1920)",
                callback_data=f"{p}opt:veo",
            )
        ],
        [
            InlineKeyboardButton(
                f"{'✅' if use_meme else '⬜'} 🎭 Bỏ meme đoạn hay nhất (🤖 Antigravity)",
                callback_data=f"{p}opt:meme",
            )
        ],
        [
            InlineKeyboardButton(
                f"{'✅' if use_yt else '⬜'} ▶️ Ghép intro đăng YouTube",
                callback_data=f"{p}opt:yt",
            )
        ],
    ]
    if len(clips) >= 2:
        rows.append([
            InlineKeyboardButton(f"🎬 Ghép ngay ({len(clips)} video)", callback_data=f"{p}go")
        ])
    if clips:
        rows.append([
            InlineKeyboardButton("↩️ Bỏ video cuối", callback_data=f"{p}pop"),
            InlineKeyboardButton("🗑 Xóa danh sách", callback_data=f"{p}clear"),
        ])
    rows.append([InlineKeyboardButton("✖️ Đóng", callback_data=f"{p}close")])
    return InlineKeyboardMarkup(rows)


def result_markup(token: str, entry: dict[str, Any]) -> InlineKeyboardMarkup:
    p = CALLBACK_PREFIX
    rows: list[list[InlineKeyboardButton]] = []
    if not entry.get("has_veo_crop"):
        rows.append([
            InlineKeyboardButton(
                "✂️ Cắt logo Veo (giữ 1080×1920)",
                callback_data=f"{p}veo:{token}",
            )
        ])
    if not entry.get("has_meme"):
        rows.append([
            InlineKeyboardButton(
                "🎭 Bỏ meme vào đoạn hay nhất (🤖 Antigravity)",
                callback_data=f"{p}meme:{token}",
            )
        ])
    if not entry.get("has_yt"):
        rows.append([
            InlineKeyboardButton(
                "▶️ Ghép intro đăng YouTube",
                callback_data=f"{p}yt:{token}",
            )
        ])
    rows.append([
        InlineKeyboardButton("🚀 Đăng MXH / Lên lịch / Xóa logo", callback_data=f"{p}imp:{token}"),
    ])
    rows.append([
        InlineKeyboardButton("🎞 Ghép video khác", callback_data=f"{p}new"),
    ])
    return InlineKeyboardMarkup(rows)


def _result_caption(
    video: Path,
    *,
    header: str,
    has_veo_crop: bool = False,
    meme_info: dict[str, Any] | None = None,
    yt_kind: str | None = None,
    warnings: list[str] | None = None,
) -> str:
    size_mb = video.stat().st_size / 1024 / 1024
    dur = video_duration(video)
    lines = [
        header,
        f"🎞 <code>{html.escape(video.name)}</code> ({size_mb:.1f} MB · {_fmt_dur(dur)})",
    ]
    if has_veo_crop:
        lines.append("✂️ Đã cắt logo Veo ở đáy (giữ chuẩn 1080p, không viền đen).")
    if meme_info:
        reason = f" — {html.escape(str(meme_info.get('reason') or '')[:140])}" if meme_info.get("reason") else ""
        lines.append(
            f"🎭 Đã chèn meme <b>{html.escape(str(meme_info.get('meme_name') or ''))}</b> "
            f"ở giây <b>{float(meme_info.get('at') or 0):.1f}s</b> (🤖 Antigravity chọn){reason}"
        )
    if yt_kind:
        kind_label = "intro đầu video" if yt_kind == "intro" else "intro/outro mời đăng ký YouTube"
        lines.append(f"▶️ Đã ghép {kind_label}.")
    for warn in warnings or []:
        lines.append(f"⚠️ {html.escape(warn)}")
    lines.append("👇 Chọn bước tiếp theo:")
    return "\n".join(lines)


# ---------------------------------------------------------------- entry points

async def start_mode(message: Any) -> None:
    session = _ensure_session(message.chat_id)
    await message.reply_text(
        panel_text(session), parse_mode=ParseMode.HTML, reply_markup=panel_markup(session)
    )


async def handle_command(message: Any, args: list[str]) -> None:
    """/ghep [file1 file2 ...] — start merge mode (or add local files passed as args)."""
    session = _ensure_session(message.chat_id)
    added = 0
    for arg in args:
        path = import_bot.resolve_source_path(arg)
        if path is not None and len(session["clips"]) < MAX_CLIPS:
            dur = await asyncio.to_thread(video_duration, path)
            session["clips"].append({
                "path": str(path),
                "name": path.name,
                "duration": dur,
                "staged": False,
            })
            added += 1
    note = f"✅ Đã thêm {added} video từ lệnh." if added else ""
    await message.reply_text(
        panel_text(session, note), parse_mode=ParseMode.HTML, reply_markup=panel_markup(session)
    )


def _attachment(message: Any) -> Any | None:
    if getattr(message, "video", None):
        return message.video
    document = getattr(message, "document", None)
    if document and str(getattr(document, "mime_type", "") or "").startswith("video/"):
        return document
    return None


async def handle_video(message: Any) -> bool:
    """While in merge mode: download incoming video and append to the merge list."""
    if not is_waiting(message.chat_id):
        return False
    attachment = _attachment(message)
    if attachment is None:
        return False
    size = int(getattr(attachment, "file_size", 0) or 0)
    if size > watermark_bot.MAX_DOWNLOAD_BYTES:
        await message.reply_text(
            f"⚠️ Video {size / 1024 / 1024:.0f} MB vượt giới hạn 50 MB bot tải được. "
            "Hãy dán đường dẫn file trên máy thay vì gửi trực tiếp."
        )
        return True

    async with _chat_lock(message.chat_id):
        session = _sessions.get(str(message.chat_id))
        if session is None:
            return False
        if len(session["clips"]) >= MAX_CLIPS:
            await message.reply_text(f"⚠️ Mỗi lần ghép tối đa {MAX_CLIPS} video.")
            return True
        idx = len(session["clips"]) + 1
        status = await message.reply_text(f"⏳ Đang tải video #{idx} vào danh sách ghép…")
        STAGING_DIR.mkdir(parents=True, exist_ok=True)
        raw_name = str(getattr(attachment, "file_name", "") or f"clip_{idx}.mp4")
        staged_path = STAGING_DIR / f"clip_{idx:02d}_{secrets.token_hex(4)}.mp4"
        try:
            tg_file = await attachment.get_file()
            await tg_file.download_to_drive(custom_path=staged_path)
            dur = await asyncio.to_thread(video_duration, staged_path)
        except Exception as exc:  # noqa: BLE001
            staged_path.unlink(missing_ok=True)
            LOGGER.exception("Tải video ghép từ Telegram thất bại.")
            await _edit(status, f"❌ Không tải được video #{idx}: {html.escape(str(exc)[:300])}")
            return True

        session["clips"].append({
            "path": str(staged_path),
            "name": Path(raw_name).name,
            "duration": dur,
            "staged": True,
        })
        await _edit(
            status,
            panel_text(session, f"✅ Đã thêm video #{len(session['clips'])}."),
            panel_markup(session),
        )
    return True


async def handle_text(message: Any, text: str) -> bool:
    """While in merge mode: accept a local file path or filename in storage/downloads."""
    if not is_waiting(message.chat_id):
        return False
    source = import_bot.resolve_source_path(text)
    if source is None:
        await message.reply_text(
            "⚠️ Không thấy file video ở đường dẫn đó (.mp4, .mov, .webm, .mkv, .m4v).\n"
            "Gửi video trực tiếp hoặc dán đường dẫn / tên file trong <code>storage/downloads</code>.",
            parse_mode=ParseMode.HTML,
        )
        return True
    async with _chat_lock(message.chat_id):
        session = _sessions.get(str(message.chat_id))
        if session is None:
            return False
        if len(session["clips"]) >= MAX_CLIPS:
            await message.reply_text(f"⚠️ Mỗi lần ghép tối đa {MAX_CLIPS} video.")
            return True
        dur = await asyncio.to_thread(video_duration, source)
        session["clips"].append({
            "path": str(source),
            "name": source.name,
            "duration": dur,
            "staged": False,
        })
        await message.reply_text(
            panel_text(session, f"✅ Đã thêm <code>{html.escape(source.name)}</code>."),
            parse_mode=ParseMode.HTML,
            reply_markup=panel_markup(session),
        )
    return True


# ---------------------------------------------------------------- helpers

async def _edit(message: Any, text: str, markup: InlineKeyboardMarkup | None = None) -> None:
    try:
        await message.edit_text(
            text, parse_mode=ParseMode.HTML, reply_markup=markup, disable_web_page_preview=True
        )
    except BadRequest as exc:
        if "not modified" not in str(exc).lower():
            LOGGER.warning("Không sửa được tin nhắn ghép video: %s", exc)


def _spawn(coro: Any) -> None:
    task = asyncio.create_task(coro)
    _background_tasks.add(task)
    task.add_done_callback(_background_tasks.discard)


async def _deliver_video(
    message: Any,
    status: Any,
    video: Path,
    caption: str,
    markup: InlineKeyboardMarkup,
) -> None:
    sent = False
    if video.stat().st_size <= watermark_bot.MAX_SEND_BYTES:
        try:
            await send_video_file(video, caption, message.get_bot(), message.chat_id, markup)
            sent = True
        except Exception:  # noqa: BLE001
            LOGGER.exception("Không gửi được video sau khi ghép lên Telegram.")
    if sent:
        await _edit(status, f"✅ Hoàn tất: <code>{html.escape(video.name)}</code>")
    else:
        await _edit(status, caption, markup)


# ---------------------------------------------------------------- background jobs

async def _run_merge_job(
    message: Any,
    clips: list[dict[str, Any]],
    *,
    crop_veo: bool = False,
    use_meme: bool = False,
    use_yt_intro: bool = False,
) -> None:
    chat_key = f"merge:{message.chat_id}"
    status = None
    try:
        clip_paths = [Path(str(c["path"])) for c in clips]
        veo_note = " + cắt logo Veo (giữ 1080p)" if crop_veo else " (chuẩn 1080p)"
        status = await message.reply_text(f"⏳ Đang ghép {len(clip_paths)} video{veo_note}…")
        try:
            current = await asyncio.to_thread(merge_videos, clip_paths, crop_veo=crop_veo)
        except MergeError as exc:
            await _edit(status, f"❌ Ghép video thất bại: {html.escape(str(exc)[:400])}")
            return

        has_veo_crop = bool(crop_veo)
        has_meme = False
        has_yt = False
        meme_info: dict[str, Any] | None = None
        yt_kind: str | None = None
        warnings: list[str] = []

        if use_meme:
            await _edit(
                status,
                f"✅ Đã ghép {len(clip_paths)} video{veo_note}.\n"
                "🤖 Antigravity đang xem video vừa ghép để tìm đoạn hay nhất &amp; chèn meme…",
            )
            try:
                current, meme_info = await asyncio.to_thread(apply_antigravity_meme, current)
                has_meme = True
            except MergeError as exc:
                warnings.append(f"Chưa chèn được meme: {exc}")

        if use_yt_intro:
            await _edit(status, "▶️ Đang ghép intro/outro đăng YouTube…")
            try:
                current, yt_kind = await asyncio.to_thread(apply_youtube_intro, current)
                has_yt = True
            except MergeError as exc:
                warnings.append(f"Chưa ghép được intro YouTube: {exc}")

        token = register_result(
            current, has_veo_crop=has_veo_crop, has_meme=has_meme, has_yt=has_yt, meme_info=meme_info
        )
        entry = _get_result(token) or {
            "has_veo_crop": has_veo_crop,
            "has_meme": has_meme,
            "has_yt": has_yt,
        }
        caption = _result_caption(
            current,
            header=f"✅ <b>Đã ghép xong {len(clip_paths)} video (1080p)!</b>",
            has_veo_crop=has_veo_crop,
            meme_info=meme_info,
            yt_kind=yt_kind,
            warnings=warnings,
        )
        await _deliver_video(message, status, current, caption, result_markup(token, entry))
    except Exception as exc:  # noqa: BLE001
        LOGGER.exception("Lỗi không mong đợi khi ghép video.")
        if status is not None:
            await _edit(status, f"❌ Lỗi ghép video: {html.escape(str(exc)[:400])}")
    finally:
        _cleanup_staged(clips)
        _busy.discard(chat_key)


async def _run_post_veo_job(message: Any, token: str) -> None:
    status = None
    try:
        entry = _get_result(token) or {}
        video = _result_video_path(entry)
        if video is None:
            await message.reply_text("❌ Video không còn trong storage/downloads.")
            return
        status = await message.reply_text(
            f"✂️ Đang cắt logo Veo ở đáy (giữ nguyên chuẩn 1080p) cho <code>{html.escape(video.name)}</code>…",
            parse_mode=ParseMode.HTML,
        )
        try:
            out = await asyncio.to_thread(apply_veo_crop, video)
        except MergeError as exc:
            await _edit(
                status,
                f"❌ {html.escape(str(exc)[:400])}",
                result_markup(token, entry),
            )
            return

        new_token = register_result(
            out,
            has_veo_crop=True,
            has_meme=bool(entry.get("has_meme")),
            has_yt=bool(entry.get("has_yt")),
            meme_info=entry.get("meme_info"),
        )
        new_entry = _get_result(new_token) or {
            "has_veo_crop": True,
            "has_meme": bool(entry.get("has_meme")),
            "has_yt": bool(entry.get("has_yt")),
        }
        caption = _result_caption(
            out,
            header="✂️ <b>Đã cắt logo Veo xong (giữ chuẩn 1080p)!</b>",
            has_veo_crop=True,
        )
        await _deliver_video(message, status, out, caption, result_markup(new_token, new_entry))
    except Exception as exc:  # noqa: BLE001
        LOGGER.exception("Lỗi cắt logo Veo sau khi ghép.")
        if status is not None:
            await _edit(status, f"❌ Lỗi cắt logo Veo: {html.escape(str(exc)[:400])}")
    finally:
        _busy.discard(token)


async def _run_post_meme_job(message: Any, token: str) -> None:
    status = None
    try:
        entry = _get_result(token) or {}
        video = _result_video_path(entry)
        if video is None:
            await message.reply_text("❌ Video không còn trong storage/downloads.")
            return
        status = await message.reply_text(
            f"🤖 Antigravity đang xem <code>{html.escape(video.name)}</code> "
            "để tìm đoạn hay nhất và chọn meme phù hợp…",
            parse_mode=ParseMode.HTML,
        )
        try:
            out, meme_info = await asyncio.to_thread(apply_antigravity_meme, video)
        except MergeError as exc:
            await _edit(
                status,
                f"❌ {html.escape(str(exc)[:400])}",
                result_markup(token, entry),
            )
            return

        new_token = register_result(
            out,
            has_veo_crop=bool(entry.get("has_veo_crop")),
            has_meme=True,
            has_yt=bool(entry.get("has_yt")),
            meme_info=meme_info,
        )
        new_entry = _get_result(new_token) or {
            "has_veo_crop": bool(entry.get("has_veo_crop")),
            "has_meme": True,
            "has_yt": bool(entry.get("has_yt")),
        }
        caption = _result_caption(
            out,
            header="🎭 <b>Đã bỏ meme vào đoạn hay nhất!</b>",
            meme_info=meme_info,
        )
        await _deliver_video(message, status, out, caption, result_markup(new_token, new_entry))
    except Exception as exc:  # noqa: BLE001
        LOGGER.exception("Lỗi chèn meme bằng Antigravity sau khi ghép.")
        if status is not None:
            await _edit(status, f"❌ Lỗi chèn meme: {html.escape(str(exc)[:400])}")
    finally:
        _busy.discard(token)


async def _run_post_yt_job(message: Any, token: str) -> None:
    status = None
    try:
        entry = _get_result(token) or {}
        video = _result_video_path(entry)
        if video is None:
            await message.reply_text("❌ Video không còn trong storage/downloads.")
            return
        status = await message.reply_text(
            f"▶️ Đang ghép intro/outro đăng YouTube vào <code>{html.escape(video.name)}</code>…",
            parse_mode=ParseMode.HTML,
        )
        try:
            out, yt_kind = await asyncio.to_thread(apply_youtube_intro, video)
        except MergeError as exc:
            await _edit(
                status,
                f"❌ {html.escape(str(exc)[:400])}",
                result_markup(token, entry),
            )
            return

        new_token = register_result(
            out,
            has_veo_crop=bool(entry.get("has_veo_crop")),
            has_meme=bool(entry.get("has_meme")),
            has_yt=True,
            meme_info=entry.get("meme_info"),
        )
        new_entry = _get_result(new_token) or {
            "has_veo_crop": bool(entry.get("has_veo_crop")),
            "has_meme": bool(entry.get("has_meme")),
            "has_yt": True,
        }
        caption = _result_caption(
            out,
            header="▶️ <b>Đã ghép intro đăng YouTube xong!</b>",
            yt_kind=yt_kind,
        )
        await _deliver_video(message, status, out, caption, result_markup(new_token, new_entry))
    except Exception as exc:  # noqa: BLE001
        LOGGER.exception("Lỗi ghép intro YouTube sau khi ghép.")
        if status is not None:
            await _edit(status, f"❌ Lỗi ghép intro YouTube: {html.escape(str(exc)[:400])}")
    finally:
        _busy.discard(token)


# ---------------------------------------------------------------- callbacks

async def handle_callback(query: Any) -> None:
    data = str(query.data or "")[len(CALLBACK_PREFIX):]
    action, _, arg = data.partition(":")
    chat_id = str(query.message.chat_id)

    if action == "new":
        await query.answer()
        await start_mode(query.message)
        return
    if action == "close":
        cancel(chat_id)
        await query.answer("Đã đóng chế độ ghép video")
        try:
            await query.edit_message_reply_markup(reply_markup=None)
        except BadRequest:
            pass
        return
    if action == "opt":
        session = _ensure_session(chat_id)
        if arg == "veo":
            session["crop_veo"] = not bool(session.get("crop_veo"))
            await query.answer(
                f"✂️ Cắt logo Veo (giữ 1080p): {'Bật' if session['crop_veo'] else 'Tắt'}"
            )
        elif arg == "meme":
            session["use_meme"] = not bool(session.get("use_meme"))
            await query.answer(
                f"🎭 Bỏ meme (Antigravity): {'Bật' if session['use_meme'] else 'Tắt'}"
            )
        elif arg == "yt":
            session["use_yt_intro"] = not bool(session.get("use_yt_intro"))
            await query.answer(
                f"▶️ Ghép intro YouTube: {'Bật' if session['use_yt_intro'] else 'Tắt'}"
            )
        else:
            await query.answer()
            return
        await _edit(query.message, panel_text(session), panel_markup(session))
        return
    if action == "pop":
        session = _sessions.get(chat_id)
        if not session or not session.get("clips"):
            await query.answer("Danh sách đang trống.")
            return
        removed = session["clips"].pop()
        _cleanup_staged([removed])
        await query.answer("Đã bỏ video cuối")
        await _edit(query.message, panel_text(session), panel_markup(session))
        return
    if action == "clear":
        session = _sessions.get(chat_id)
        if session:
            _cleanup_staged(session.get("clips") or [])
            session["clips"] = []
        await query.answer("Đã xóa danh sách")
        if session:
            await _edit(query.message, panel_text(session), panel_markup(session))
        return
    if action == "go":
        chat_key = f"merge:{chat_id}"
        if chat_key in _busy:
            await query.answer("⏳ Đang ghép video, chờ chút…")
            return
        session = _sessions.get(chat_id)
        clips = list((session or {}).get("clips") or [])
        if len(clips) < 2:
            await query.answer("Cần ít nhất 2 video để ghép.", show_alert=True)
            return
        crop_veo = bool(session.get("crop_veo"))
        use_meme = bool(session.get("use_meme"))
        use_yt = bool(session.get("use_yt_intro"))
        # Clear session clips (keep staged files alive until _run_merge_job finishes)
        _sessions.pop(chat_id, None)
        _busy.add(chat_key)
        await query.answer(f"🎬 Đang ghép {len(clips)} video…")
        _spawn(
            _run_merge_job(
                query.message,
                clips,
                crop_veo=crop_veo,
                use_meme=use_meme,
                use_yt_intro=use_yt,
            )
        )
        return

    # Post-merge actions on a persisted result token
    if action in {"veo", "meme", "yt", "imp"}:
        token = arg
        entry = _get_result(token)
        video = _result_video_path(entry) if entry else None
        if entry is None or video is None:
            await query.answer("Video này không còn trong storage/downloads.", show_alert=True)
            return
        if action == "imp":
            await query.answer("📥 Mở menu đăng / xóa logo…")
            imp_token = import_bot.register(video)
            if entry.get("has_veo_crop"):
                import_bot._update(imp_token, crop_veo=False)
            await query.message.reply_text(
                import_bot._imported_text(video),
                parse_mode=ParseMode.HTML,
                reply_markup=import_bot.actions_markup(imp_token),
            )
            import_bot._auto_analyse(query.message, imp_token)
            return
        if token in _busy:
            await query.answer("⏳ Đang xử lý, chờ chút…")
            return
        _busy.add(token)
        if action == "veo":
            await query.answer("✂️ Đang cắt logo Veo ở đáy (giữ 1080p)…")
            _spawn(_run_post_veo_job(query.message, token))
        elif action == "meme":
            await query.answer("🤖 Antigravity đang xem video chọn đoạn hay nhất…")
            _spawn(_run_post_meme_job(query.message, token))
        else:
            await query.answer("▶️ Đang ghép intro đăng YouTube…")
            _spawn(_run_post_yt_job(query.message, token))
        return

    await query.answer()
