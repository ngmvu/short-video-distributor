"""Telegram "🧾 Skill" (/skill) — import a new SKILL.md for the script writer without touching git.

  /skill              show the active skill (version, imported or repo copy) + buttons
  📥 Import skill     then either send the file (.md / .txt) or paste the text — a long skill is
                      split by Telegram into several messages: paste them all, then "💾 Lưu"
  📄 Gửi file         get the active SKILL.md back as a file
  ↩️ Về bản repo      drop the imported skill (kept in storage/skill/history)

A .md/.txt file sent with caption /skill is imported directly.
Storage and the rules read from the skill: core.skill_store.

Callback data: "skill:<action>"
"""
from __future__ import annotations

import html
from typing import Any

from telegram import InlineKeyboardButton, InlineKeyboardMarkup
from telegram.constants import ParseMode
from telegram.error import BadRequest

from core import skill_store

COMMANDS = ["skill"]
CALLBACK_PREFIX = "skill:"
MAX_FILE_BYTES = 400_000
_buffers: dict[str, list[str]] = {}  # chat_id -> pasted parts while in import mode
_pending: dict[str, str] = {}  # chat_id -> checked text waiting for "💾 Lưu & dùng"


def is_waiting(chat_id: str | int) -> bool:
    return str(chat_id) in _buffers


def cancel(chat_id: str | int) -> None:
    _buffers.pop(str(chat_id), None)
    _pending.pop(str(chat_id), None)


def _status_text(note: str = "") -> str:
    info = skill_store.summary()
    source = (
        "📥 bản import từ Telegram" if skill_store.is_imported() else "📦 bản trong repo (git)"
    )
    lines = [
        "🧾 <b>Skill viết kịch bản</b>",
        f"Đang dùng: <b>{html.escape(str(info['version']) or 'không rõ phiên bản')}</b> — {source}",
        f"{info['chars']:,} ký tự · {info['sections']} mục",
        f"Giọng @khi trong DIALOGUE: <i>{html.escape(str(info['khi_voice']))}</i>",
    ]
    if info["outro"]:
        lines.append(f"Câu kết YouTube: <i>{html.escape(str(info['outro']))}</i>")
    if note:
        lines.append(f"\n{note}")
    return "\n".join(lines)


def _menu_markup() -> InlineKeyboardMarkup:
    p = CALLBACK_PREFIX
    rows = [
        [
            InlineKeyboardButton("📥 Import skill mới", callback_data=f"{p}import"),
            InlineKeyboardButton("📄 Gửi file đang dùng", callback_data=f"{p}file"),
        ]
    ]
    if skill_store.is_imported():
        rows.append([InlineKeyboardButton("↩️ Về bản trong repo", callback_data=f"{p}reset")])
    rows.append([InlineKeyboardButton("✅ Xong", callback_data=f"{p}close")])
    return InlineKeyboardMarkup(rows)


def _collect_markup() -> InlineKeyboardMarkup:
    p = CALLBACK_PREFIX
    return InlineKeyboardMarkup(
        [[
            InlineKeyboardButton("💾 Lưu", callback_data=f"{p}finish"),
            InlineKeyboardButton("❌ Hủy", callback_data=f"{p}cancel"),
        ]]
    )


def _confirm_markup() -> InlineKeyboardMarkup:
    p = CALLBACK_PREFIX
    return InlineKeyboardMarkup(
        [[
            InlineKeyboardButton("💾 Lưu & dùng ngay", callback_data=f"{p}save"),
            InlineKeyboardButton("❌ Hủy", callback_data=f"{p}cancel"),
        ]]
    )


async def send_menu(message: Any, note: str = "") -> None:
    await message.reply_text(_status_text(note), parse_mode=ParseMode.HTML, reply_markup=_menu_markup())


async def handle_command(message: Any, args: list[str]) -> None:
    cancel(message.chat_id)
    await send_menu(message)


async def _review(message: Any, text: str) -> None:
    """Check the text and ask for confirmation before it replaces the active skill."""
    chat_id = str(message.chat_id)
    text = skill_store.clean_text(text)
    errors, warnings = skill_store.check(text)
    if errors:
        await message.reply_text(
            "❌ <b>Chưa lưu được skill:</b>\n" + "\n".join(f"• {html.escape(e)}" for e in errors)
            + ("\nDán tiếp phần còn thiếu rồi bấm 💾 Lưu, hoặc ❌ Hủy." if is_waiting(chat_id) else ""),
            parse_mode=ParseMode.HTML,
            reply_markup=_collect_markup() if is_waiting(chat_id) else None,
        )
        return
    _buffers.pop(chat_id, None)
    _pending[chat_id] = text
    info = skill_store.summary(text)
    current = skill_store.skill_version() or "?"
    first_heading = next((line.lstrip("# ").strip() for line in text.splitlines() if line.startswith("#")), "")
    lines = [
        f"🧾 <b>Skill mới: {html.escape(str(info['version']) or 'không rõ phiên bản')}</b> (đang dùng: {html.escape(current)})",
        html.escape(first_heading[:200]),
        f"{info['chars']:,} ký tự · {info['sections']} mục",
        f"Giọng @khi: <i>{html.escape(str(info['khi_voice']))}</i>",
    ]
    if info["outro"]:
        lines.append(f"Câu kết YouTube: <i>{html.escape(str(info['outro']))}</i>")
    if warnings:
        lines.append("\n⚠️ " + "\n⚠️ ".join(html.escape(w) for w in warnings))
    lines.append("\nBản đang dùng sẽ được lưu lại trong storage/skill/history.")
    await message.reply_text("\n".join(lines), parse_mode=ParseMode.HTML, reply_markup=_confirm_markup())


async def handle_text(message: Any, text: str) -> bool:
    """In import mode every message is one more part of the skill."""
    chat_id = str(message.chat_id)
    if chat_id not in _buffers:
        return False
    _buffers[chat_id].append(text)
    total = sum(len(part) for part in _buffers[chat_id])
    await message.reply_text(
        f"📝 Đã nhận phần {len(_buffers[chat_id])} (tổng {total:,} ký tự). "
        "Dán tiếp nếu còn, xong thì bấm 💾 Lưu.",
        reply_markup=_collect_markup(),
    )
    return True


async def handle_document(message: Any) -> bool:
    """A .md/.txt file in import mode (or captioned /skill) → review it. True when consumed."""
    document = getattr(message, "document", None)
    if document is None:
        return False
    name = str(getattr(document, "file_name", "") or "")
    caption = str(getattr(message, "caption", "") or "").lower()
    if not (is_waiting(message.chat_id) or "/skill" in caption):
        return False
    if not name.lower().endswith((".md", ".txt")):
        await message.reply_text("⚠️ Gửi file skill dạng .md hoặc .txt nhé.")
        return True
    if int(getattr(document, "file_size", 0) or 0) > MAX_FILE_BYTES:
        await message.reply_text("⚠️ File quá lớn cho một skill (tối đa 400 KB).")
        return True
    tg_file = await document.get_file()
    data = bytes(await tg_file.download_as_bytearray())
    try:
        text = data.decode("utf-8-sig")
    except UnicodeDecodeError:
        await message.reply_text("⚠️ File không phải UTF-8. Lưu lại file dưới dạng UTF-8 rồi gửi lại.")
        return True
    _buffers.pop(str(message.chat_id), None)
    await _review(message, text)
    return True


async def handle_callback(query: Any) -> None:
    action = str(query.data or "")[len(CALLBACK_PREFIX):]
    message = query.message
    chat_id = str(message.chat_id)
    if action == "import":
        _pending.pop(chat_id, None)
        _buffers[chat_id] = []
        await query.answer()
        await message.reply_text(
            "📥 Gửi <b>file SKILL.md / .txt</b>, hoặc <b>dán nội dung skill</b> vào đây.\n"
            "Skill dài thì Telegram tự tách thành nhiều tin — cứ dán hết, rồi bấm 💾 Lưu.",
            parse_mode=ParseMode.HTML,
            reply_markup=_collect_markup(),
        )
        return
    if action == "finish":
        parts = _buffers.get(chat_id)
        if not parts:
            await query.answer("Chưa nhận được nội dung nào.", show_alert=True)
            return
        await query.answer("Đang kiểm tra…")
        await _review(message, "\n".join(parts))
        return
    if action == "save":
        text = _pending.pop(chat_id, None)
        if not text:
            await query.answer("Không còn bản nào chờ lưu.", show_alert=True)
            return
        try:
            skill_store.save_import(text)
        except (ValueError, OSError) as exc:
            await query.answer("Lưu thất bại", show_alert=True)
            await message.reply_text(f"❌ Không lưu được skill: {html.escape(str(exc)[:300])}", parse_mode=ParseMode.HTML)
            return
        await query.answer("✅ Đã lưu")
        await _edit_markup(query)
        await send_menu(message, "✅ Đã chuyển sang skill mới. Kịch bản viết từ giờ (kể cả 🗓 Lịch đăng) dùng bản này.")
        return
    if action == "file":
        await query.answer()
        path = skill_store.active_path()
        version = skill_store.skill_version() or "skill"
        with path.open("rb") as handle:
            await message.reply_document(document=handle, filename=f"SKILL-{version}.md")
        return
    if action == "reset":
        changed = skill_store.reset_to_repo()
        await query.answer("Đã về bản trong repo" if changed else "Đang dùng bản trong repo rồi")
        await send_menu(message, "↩️ Đã bỏ bản import (vẫn lưu trong storage/skill/history).")
        return
    if action in {"cancel", "close"}:
        cancel(chat_id)
        await query.answer("Đã hủy" if action == "cancel" else "👌")
        await _edit_markup(query)
        return
    await query.answer()


async def _edit_markup(query: Any) -> None:
    try:
        await query.edit_message_reply_markup(reply_markup=None)
    except BadRequest:
        pass
