"""Telegram "💻 Vibe Code" (/code, /vibe) — chat with local Antigravity IDE from Telegram to edit code.

  /code <yêu cầu>     send a coding task straight to local Antigravity and reply when done
  /code               enter Vibe Code chat mode: every message goes to Antigravity until ✅ Thoát

Callback data: "vibe:<action>"
"""
from __future__ import annotations

import asyncio
import html
import logging
import uuid
from pathlib import Path
from typing import Any

from telegram import InlineKeyboardButton, InlineKeyboardMarkup
from telegram.constants import ParseMode
from telegram.error import BadRequest

from core import antigravity_bridge as ag

LOGGER = logging.getLogger("short_video_distributor.vibe_bot")
COMMANDS = ["code", "vibe", "dev"]
CALLBACK_PREFIX = "vibe:"
_waiting: set[str] = set()
_background_tasks: set[asyncio.Task[None]] = set()
VIBE_TIMEOUT_SECONDS = 480  # 8 minutes for code edits + tests


def is_waiting(chat_id: str | int) -> bool:
    return str(chat_id) in _waiting


def cancel(chat_id: str | int) -> None:
    _waiting.discard(str(chat_id))


def _chat_markup() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        [
            [
                InlineKeyboardButton("🔄 Restart server", callback_data="sys:rst"),
                InlineKeyboardButton("✅ Thoát chế độ Code", callback_data=f"{CALLBACK_PREFIX}done"),
            ]
        ]
    )


def _reply_markup() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        [
            [
                InlineKeyboardButton("💬 Nhắn sửa tiếp", callback_data=f"{CALLBACK_PREFIX}chat"),
                InlineKeyboardButton("🔄 Restart server", callback_data="sys:rst"),
            ]
        ]
    )


async def start_mode(message: Any) -> None:
    _waiting.add(str(message.chat_id))
    status = "🟢 Đã kết nối Antigravity" if ag.is_bridge_configured() else "⚠️ Chưa chạy save_antigravity_bridge.py"
    await message.reply_text(
        "💻 <b>Chế độ Vibe Code qua Antigravity</b>\n"
        f"Trạng thái bridge: {status}\n\n"
        "Nhắn yêu cầu sửa code / thêm tính năng / hỏi lỗi vào đây (vd: <i>đổi thời lượng mặc định thành 8s</i>). "
        "Antigravity trên máy sẽ tự đọc code, sửa, chạy test và gửi báo cáo lại đây.\n"
        "Bấm <b>✅ Thoát chế độ Code</b> khi xong.",
        parse_mode=ParseMode.HTML,
        reply_markup=_chat_markup(),
    )


async def _watch_vibe_output(
    bot: Any, chat_id: str | int, out_file: Path, summary: str, timeout_seconds: int = VIBE_TIMEOUT_SECONDS
) -> None:
    deadline = asyncio.get_running_loop().time() + timeout_seconds
    while asyncio.get_running_loop().time() < deadline:
        await asyncio.sleep(2.5)
        report = await asyncio.to_thread(ag.consume_vibe_output_file, out_file)
        if report:
            text = f"💻 <b>Antigravity đã xử lý xong:</b>\n\n{html.escape(report[:3600])}"
            try:
                await bot.send_message(
                    chat_id=chat_id,
                    text=text,
                    parse_mode=ParseMode.HTML,
                    reply_markup=_reply_markup(),
                    disable_web_page_preview=True,
                )
            except Exception:  # noqa: BLE001
                LOGGER.exception("Không gửi được báo cáo Vibe Code lên Telegram.")
            return
    try:
        await bot.send_message(
            chat_id=chat_id,
            text=(
                f"⏱ Quá {timeout_seconds // 60} phút chưa thấy Antigravity ghi báo cáo cho: "
                f"<i>{html.escape(summary[:120])}</i>.\n"
                "Kiểm tra cửa sổ Antigravity trên máy (có thể đang chờ bấm Allow cho lệnh ngoài sandbox)."
            ),
            parse_mode=ParseMode.HTML,
        )
    except Exception:
        pass


async def dispatch_instruction(message: Any, instruction: str) -> None:
    text = (instruction or "").strip()
    if len(text) < 3:
        await message.reply_text("⚠️ Hãy mô tả rõ hơn yêu cầu sửa code nhé.", reply_markup=_chat_markup())
        return
    req_id = uuid.uuid4().hex[:10]
    try:
        res = await asyncio.to_thread(ag.dispatch_vibe_code_to_antigravity, text, req_id)
    except Exception as exc:  # noqa: BLE001
        await message.reply_text(
            f"❌ <b>Không gửi được sang Antigravity:</b> {html.escape(str(exc)[:400])}",
            parse_mode=ParseMode.HTML,
            reply_markup=_chat_markup(),
        )
        return
    conv_short = str(res.get("conversation_id") or "")[:8]
    out_file = Path(str(res["output_file"]))
    await message.reply_text(
        f"💻 <b>Đã gửi yêu cầu Vibe Code sang Antigravity</b>"
        + (f" (phiên <code>{html.escape(conv_short)}</code>)" if conv_short else "")
        + f":\n<i>{html.escape(text[:250])}</i>\n\n⏳ Đang xử lý, xong sẽ tự nhắn kết quả về đây…",
        parse_mode=ParseMode.HTML,
        reply_markup=_chat_markup(),
    )
    bot = message.get_bot() if hasattr(message, "get_bot") else None
    if bot is not None:
        task = asyncio.create_task(_watch_vibe_output(bot, message.chat_id, out_file, text))
        _background_tasks.add(task)
        task.add_done_callback(_background_tasks.discard)


async def handle_command(message: Any, args: list[str]) -> None:
    raw = str(getattr(message, "text", "") or "")
    body = raw.split(maxsplit=1)[1].strip() if args and len(raw.split(maxsplit=1)) > 1 else ""
    if body:
        await dispatch_instruction(message, body)
        return
    await start_mode(message)


async def handle_text(message: Any, text: str) -> bool:
    if not is_waiting(message.chat_id):
        return False
    await dispatch_instruction(message, text)
    return True


async def handle_callback(query: Any) -> None:
    action = str(query.data or "")[len(CALLBACK_PREFIX):]
    if action == "chat":
        await query.answer()
        await start_mode(query.message)
        return
    if action == "done":
        cancel(query.message.chat_id)
        await query.answer("Đã thoát chế độ Code")
        try:
            await query.edit_message_reply_markup(reply_markup=None)
        except BadRequest:
            pass
        await query.message.reply_text("👌 Đã thoát chế độ Vibe Code.")
        return
    await query.answer()
