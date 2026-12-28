"""Telegram "🎬 Làm Phim (4 bước)" — Chạy trọn vẹn quy trình FB Clip Studio ngay trên Telegram:
1. Gửi link Tập 1 (hoặc `Tên phim | link`) -> tự chạy 4 bước:
   Tải video → Whisper + Smart Split → Vietsub & Phân vai (Antigravity Bridge) → Thuyết minh ElevenLabs + Karaoke Vietsub.
2. Tạo xong 1 tập -> KHOAN gửi video vội, hỏi người dùng:
   - ➕ Làm tiếp Tập tiếp theo (dán link Tập 2, Tập 3...)
   - 🎞️ Dừng & Ghép các tập lại → Gửi duyệt đăng Fanpage (luôn gắn nhãn AI)
   - 📨 Dừng & Gửi tập hiện tại duyệt đăng Fanpage (luôn gắn nhãn AI)
   - ✏️ Đổi tên phim

Callback data: "sttele:<action>:<job_id>"
"""
from __future__ import annotations

import asyncio
import html
import logging
import re
from pathlib import Path
from typing import Any

from telegram import InlineKeyboardButton, InlineKeyboardMarkup
from telegram.constants import ParseMode
from telegram.error import BadRequest

from core.studio import routes as studio_routes
from core.tele.studio_approve_bot import send_clip_for_approval

LOGGER = logging.getLogger("short_video_distributor.studio_tele_bot")
COMMANDS = ["phim", "lamphim", "studio"]
CALLBACK_PREFIX = "sttele:"

# Trạng thái chờ theo chat_id:
# {"mode": "new_link" | "next_ep" | "rename", "job_id": str | None}
_waiting: dict[str, dict[str, Any]] = {}
_busy_chats: set[str] = set()
_bg_tasks: set[asyncio.Task[None]] = set()

_URL_RE = re.compile(r"https?://\S+", re.IGNORECASE)


def is_waiting(chat_id: str | int) -> bool:
    return str(chat_id) in _waiting


def cancel(chat_id: str | int) -> None:
    _waiting.pop(str(chat_id), None)


def _spawn(coro: Any) -> None:
    task = asyncio.create_task(coro)
    _bg_tasks.add(task)
    task.add_done_callback(_bg_tasks.discard)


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
            LOGGER.warning("Không sửa được tin nhắn studio_tele_bot: %s", exc)


def _after_episode_markup(job_id: str, rendered_count: int) -> InlineKeyboardMarkup:
    next_ep = rendered_count + 1
    rows = [
        [
            InlineKeyboardButton(
                f"➕ Làm tiếp Tập {next_ep} (dán link)",
                callback_data=f"{CALLBACK_PREFIX}next:{job_id}",
            )
        ]
    ]
    if rendered_count >= 2:
        rows.append([
            InlineKeyboardButton(
                f"🎞️ Dừng & Ghép {rendered_count} tập → Gửi duyệt FB (AI)",
                callback_data=f"{CALLBACK_PREFIX}merge:{job_id}",
            )
        ])
    rows.append([
        InlineKeyboardButton(
            f"📨 Dừng & Gửi Tập {rendered_count} duyệt FB (AI)",
            callback_data=f"{CALLBACK_PREFIX}send_last:{job_id}",
        )
    ])
    rows.append([
        InlineKeyboardButton("✏️ Đổi tên phim", callback_data=f"{CALLBACK_PREFIX}rename:{job_id}"),
        InlineKeyboardButton("❌ Dừng / Thoát", callback_data=f"{CALLBACK_PREFIX}stop:{job_id}"),
    ])
    return InlineKeyboardMarkup(rows)


def _parse_title_and_url(text: str) -> tuple[str, str]:
    """Hỗ trợ nhập `Tên phim | https://...` hoặc chỉ `https://...`."""
    raw = (text or "").strip()
    m = _URL_RE.search(raw)
    if not m:
        return "", ""
    url = m.group(0).rstrip(").,]}>")
    before = raw[: m.start()].strip().rstrip("|-–—:").strip()
    return before[:120], url


async def start_mode(message: Any) -> None:
    chat_id = str(message.chat_id)
    _waiting[chat_id] = {"mode": "new_link", "job_id": None}
    await message.reply_text(
        "🎬 <b>Làm Phim nhiều tập (4 bước tự động)</b>\n\n"
        "📎 Gửi <b>link Tập 1</b> (v.qq.com, Douyin, YouTube, Facebook…)\n"
        "hoặc kèm tên phim theo mẫu: <code>Tên phim | https://v.qq.com/...</code>\n\n"
        "Bot sẽ tự chạy đủ <b>4 bước</b> (Tải → Whisper → Vietsub phân vai → ElevenLabs + Karaoke), "
        "xong Tập 1 sẽ <b>hỏi bạn làm tiếp Tập 2 để ghép hay dừng gửi duyệt đăng Fanpage (gắn nhãn AI)</b>.",
        parse_mode=ParseMode.HTML,
        reply_markup=InlineKeyboardMarkup([[InlineKeyboardButton("❌ Hủy", callback_data=f"{CALLBACK_PREFIX}cancel:0")]]),
    )


async def handle_command(message: Any, args: list[str]) -> None:
    if args:
        raw = " ".join(args)
        title, url = _parse_title_and_url(raw)
        if url:
            await _kickoff_episode1(message, url, title)
            return
    await start_mode(message)


async def handle_text(message: Any, text: str) -> bool:
    chat_id = str(message.chat_id)
    state = _waiting.get(chat_id)
    if not state:
        return False

    mode = state.get("mode")
    job_id = state.get("job_id")

    if mode == "rename" and job_id:
        new_title = (text or "").strip()
        if not new_title:
            await message.reply_text("⚠️ Tên phim không được để trống. Nhập lại tên phim:")
            return True
        try:
            saved_title = await asyncio.to_thread(studio_routes.rename_project_sync, job_id, new_title)
            _waiting.pop(chat_id, None)
            studio_routes._load_projects()
            job = studio_routes._JOBS.get(job_id) or {}
            rendered_count = sum(1 for c in job.get("clips", []) if c.get("rendered"))
            await message.reply_text(
                f"✅ Đã đổi tên phim thành: <b>{html.escape(saved_title)}</b>\nChọn bước tiếp theo:",
                parse_mode=ParseMode.HTML,
                reply_markup=_after_episode_markup(job_id, max(1, rendered_count)),
            )
        except Exception as exc:  # noqa: BLE001
            await message.reply_text(f"❌ Không đổi được tên phim: {html.escape(str(exc))}", parse_mode=ParseMode.HTML)
        return True

    title, url = _parse_title_and_url(text)
    if not url:
        await message.reply_text(
            "⚠️ Chưa thấy link video hợp lệ (bắt đầu bằng <code>http://</code> hoặc <code>https://</code>).\n"
            "Hãy dán link video (vd: <code>https://v.qq.com/...</code>) hoặc bấm ❌ Hủy.",
            parse_mode=ParseMode.HTML,
        )
        return True

    if mode == "next_ep" and job_id:
        await _kickoff_next_episode(message, job_id, url)
        return True

    await _kickoff_episode1(message, url, title)
    return True


async def _kickoff_episode1(message: Any, url: str, title: str) -> None:
    chat_id = str(message.chat_id)
    if chat_id in _busy_chats:
        await message.reply_text("⏳ Đang có tập phim xử lý dở, chờ xong chút rồi dán tiếp nhé.")
        return
    _waiting.pop(chat_id, None)
    _busy_chats.add(chat_id)
    status = await message.reply_text(
        f"🎬 <b>Bắt đầu Tập 1</b>{f' — {html.escape(title)}' if title else ''}\n"
        "⏳ Đang chạy đủ 4 bước (Tải → Whisper → Vietsub → ElevenLabs + Karaoke)…",
        parse_mode=ParseMode.HTML,
    )
    _spawn(_run_episode1_task(chat_id, status, url, title))


async def _run_episode1_task(chat_id: str, status_msg: Any, url: str, title: str) -> None:
    loop = asyncio.get_running_loop()

    def _cb(msg: str) -> None:
        asyncio.run_coroutine_threadsafe(_edit(status_msg, f"🎬 <b>Tập 1</b>\n{html.escape(msg)}"), loop)

    try:
        job = await asyncio.to_thread(
            studio_routes.create_and_run_episode1_sync,
            url,
            project_name=title,
            status_cb=_cb,
        )
        job_id = str(job["job_id"])
        rendered = [c for c in job.get("clips", []) if c.get("rendered")]
        count = len(rendered)
        last = rendered[-1] if rendered else {}
        summary = (
            f"✅ <b>Đã làm xong Tập {count}</b> — <b>{html.escape(str(job.get('title') or job_id))}</b>\n"
            f"🎞 <code>{html.escape(str(last.get('filename') or ''))}</code> "
            f"({last.get('duration', '?')}s · {last.get('size_mb', '?')} MB)\n"
            f"<i>Khoan gửi video — bạn muốn làm tiếp Tập {count + 1} để ghép chung hay dừng lại gửi duyệt đăng Fanpage?</i>"
        )
        await _edit(status_msg, summary, markup=_after_episode_markup(job_id, max(1, count)))
    except Exception as exc:  # noqa: BLE001
        LOGGER.exception("Telegram Studio Tập 1 lỗi")
        await _edit(status_msg, f"❌ <b>Lỗi xử lý Tập 1:</b>\n<code>{html.escape(str(exc)[:400])}</code>")
    finally:
        _busy_chats.discard(chat_id)


async def _kickoff_next_episode(message: Any, job_id: str, url: str) -> None:
    chat_id = str(message.chat_id)
    if chat_id in _busy_chats:
        await message.reply_text("⏳ Đang có tập phim xử lý dở, chờ xong chút nhé.")
        return
    _waiting.pop(chat_id, None)
    _busy_chats.add(chat_id)
    status = await message.reply_text(
        f"🎬 <b>Đang làm Tập tiếp theo</b> (Project <code>#{html.escape(job_id)}</code>)\n"
        "⏳ Đang chạy đủ 4 bước (Tải → Whisper → Vietsub → ElevenLabs + Karaoke)…",
        parse_mode=ParseMode.HTML,
    )
    _spawn(_run_next_episode_task(chat_id, status, job_id, url))


async def _run_next_episode_task(chat_id: str, status_msg: Any, job_id: str, url: str) -> None:
    loop = asyncio.get_running_loop()

    def _cb(msg: str) -> None:
        asyncio.run_coroutine_threadsafe(_edit(status_msg, f"🎬 <b>Project #{html.escape(job_id)}</b>\n{html.escape(msg)}"), loop)

    try:
        job = await asyncio.to_thread(
            studio_routes.add_and_run_next_episode_sync,
            job_id,
            url,
            status_cb=_cb,
        )
        rendered = [c for c in job.get("clips", []) if c.get("rendered")]
        count = len(rendered)
        total_dur = sum(float(c.get("duration") or 0.0) for c in rendered)
        last = rendered[-1] if rendered else {}
        summary = (
            f"✅ <b>Đã xong Tập {count}!</b> — <b>{html.escape(str(job.get('title') or job_id))}</b>\n"
            f"🎞 Tập mới: <code>{html.escape(str(last.get('filename') or ''))}</code> ({last.get('duration', '?')}s · {last.get('size_mb', '?')} MB)\n"
            f"📚 Tổng hiện có: <b>{count} tập</b> (~{total_dur:.0f}s)\n"
            f"<i>Bạn muốn làm tiếp Tập {count + 1} hay Dừng &amp; Ghép {count} tập lại rồi duyệt đăng Fanpage (gắn nhãn AI)?</i>"
        )
        await _edit(status_msg, summary, markup=_after_episode_markup(job_id, max(1, count)))
    except Exception as exc:  # noqa: BLE001
        LOGGER.exception("Telegram Studio Tập tiếp theo lỗi")
        await _edit(status_msg, f"❌ <b>Lỗi xử lý tập tiếp theo:</b>\n<code>{html.escape(str(exc)[:400])}</code>")
    finally:
        _busy_chats.discard(chat_id)


async def _run_merge_and_send_task(chat_id: str, message: Any, job_id: str) -> None:
    try:
        await _edit(message, f"🎞️ <b>Đang ghép tất cả các tập của Project <code>#{html.escape(job_id)}</code>…</b>")
        out_mp4, rec = await asyncio.to_thread(studio_routes.merge_all_rendered_clips_sync, job_id)
        await _edit(
            message,
            f"✅ <b>Đã ghép xong <code>{html.escape(out_mp4.name)}</code> ({rec['size_mb']} MB)!</b>\n"
            "📨 Đang gửi video lên Telegram kèm nút duyệt đăng Fanpage (gắn nhãn AI)…",
        )
        await asyncio.to_thread(
            send_clip_for_approval,
            job_id=job_id,
            clip_index=int((rec.get("clip_indices") or [1])[0]),
            video_path=out_mp4,
            title=out_mp4.stem,
            caption=str(rec.get("caption") or ""),
        )
    except Exception as exc:  # noqa: BLE001
        LOGGER.exception("Ghép & gửi duyệt từ Telegram lỗi")
        await _edit(message, f"❌ <b>Lỗi ghép / gửi duyệt:</b>\n<code>{html.escape(str(exc)[:400])}</code>")
    finally:
        _busy_chats.discard(chat_id)


async def _run_send_last_task(chat_id: str, message: Any, job_id: str) -> None:
    try:
        studio_routes._load_projects()
        job = studio_routes._JOBS.get(job_id)
        if not job:
            raise RuntimeError("Không tìm thấy project.")
        rendered = [c for c in job.get("clips", []) if c.get("rendered")]
        if not rendered:
            raise RuntimeError("Chưa có tập nào được xuất.")
        last = rendered[-1]
        out_mp4 = studio_routes.OUTPUT_DIR / job_id / str(last["filename"])
        await _edit(message, f"📨 <b>Đang gửi <code>{html.escape(out_mp4.name)}</code> lên Telegram chờ duyệt đăng Fanpage (AI)…</b>")
        await asyncio.to_thread(
            send_clip_for_approval,
            job_id=job_id,
            clip_index=int(last["index"]),
            video_path=out_mp4,
            title=str(job.get("title") or out_mp4.stem),
            caption=str(last.get("caption") or ""),
        )
    except Exception as exc:  # noqa: BLE001
        LOGGER.exception("Gửi tập cuối duyệt từ Telegram lỗi")
        await _edit(message, f"❌ <b>Lỗi gửi duyệt:</b>\n<code>{html.escape(str(exc)[:400])}</code>")
    finally:
        _busy_chats.discard(chat_id)


async def handle_callback(query: Any) -> None:
    data = str(query.data or "")[len(CALLBACK_PREFIX):]
    action, _, job_id = data.partition(":")
    chat_id = str(query.message.chat_id)

    if action in ("cancel", "stop"):
        _waiting.pop(chat_id, None)
        await query.answer("Đã dừng.")
        await _edit(query.message, "👌 Đã dừng quy trình làm phim. Bạn vẫn có thể xem lại project này trên Web UI `/studio`.")
        return

    if action == "next":
        _waiting[chat_id] = {"mode": "next_ep", "job_id": job_id}
        await query.answer("Hãy dán link tập tiếp theo!")
        await query.message.reply_text(
            f"➕ <b>Đang chờ link Tập tiếp theo</b> cho Project <code>#{html.escape(job_id)}</code>.\n"
            "Hãy dán link video (v.qq.com / Douyin / YouTube / FB) vào đây:",
            parse_mode=ParseMode.HTML,
            reply_markup=InlineKeyboardMarkup([[InlineKeyboardButton("❌ Hủy", callback_data=f"{CALLBACK_PREFIX}cancel:0")]]),
        )
        return

    if action == "rename":
        _waiting[chat_id] = {"mode": "rename", "job_id": job_id}
        await query.answer("Nhập tên phim mới!")
        await query.message.reply_text(
            f"✏️ Nhập <b>Tên phim</b> cho Project <code>#{html.escape(job_id)}</code> (dùng cho Caption <code>Tập 1 + Tập 2 | Tên phim</code>):",
            parse_mode=ParseMode.HTML,
        )
        return

    if action == "merge":
        if chat_id in _busy_chats:
            await query.answer("⏳ Đang xử lý, chờ chút…")
            return
        _waiting.pop(chat_id, None)
        _busy_chats.add(chat_id)
        await query.answer("🎞️ Đang ghép các tập & gửi duyệt!")
        _spawn(_run_merge_and_send_task(chat_id, query.message, job_id))
        return

    if action == "send_last":
        if chat_id in _busy_chats:
            await query.answer("⏳ Đang xử lý, chờ chút…")
            return
        _waiting.pop(chat_id, None)
        _busy_chats.add(chat_id)
        await query.answer("📨 Đang gửi tập hiện tại duyệt đăng FB (AI)!")
        _spawn(_run_send_last_task(chat_id, query.message, job_id))
        return

    await query.answer()
