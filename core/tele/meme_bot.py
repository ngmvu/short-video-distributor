"""Telegram "🎭 Kho meme" (/meme) — import reaction clips and choose which one the schedule uses.

  🎭 Kho meme / /meme      → the library: ▶️ watch, ✖️ delete, ➕ add, 🗓 meme used by the schedule.
  ➕ Thêm meme             → send videos / GIFs (≤ 50 MB); the caption is the meme's name (the AI picks
                             memes by name, so name them by what they show: "ông chú cười sặc").
                             A text sent right after names the last meme. ✅ Xong ends the mode.
  video captioned "/meme tên" → added at once, from anywhere.

Per-video choice: each 🗓 scheduled idea waiting for approval has a "🎭 Meme: …" button
(callback "meme:d:<draft_id>") opening the same picker for that video only.

Callback data: "meme:<action>[:<arg>[:<arg2>]]"
"""
from __future__ import annotations

import asyncio
import html
import logging
import uuid
from datetime import datetime
from pathlib import Path
from typing import Any

from telegram import InlineKeyboardButton, InlineKeyboardMarkup
from telegram.constants import ParseMode
from telegram.error import BadRequest

from core import meme_library as ml
from core import publish_schedule as ps

LOGGER = logging.getLogger("short_video_distributor.meme_bot")
COMMANDS = ["meme", "kho_meme"]
CALLBACK_PREFIX = "meme:"
MAX_DOWNLOAD_BYTES = 50 * 1024 * 1024
PICKER_LIMIT = 30
_waiting: dict[str, str] = {}  # chat_id -> id of the meme added last ("" = none yet)


def is_waiting(chat_id: str | int) -> bool:
    return str(chat_id) in _waiting


def cancel(chat_id: str | int) -> None:
    _waiting.pop(str(chat_id), None)


def _short(text: str, limit: int = 26) -> str:
    return text if len(text) <= limit else text[: limit - 1] + "…"


# ---------------------------------------------------------------- views

def panel_text(note: str = "") -> str:
    memes = ml.list_memes()
    choice = ps.meme_choice(ps.load_config())
    lines = [
        f"🎭 <b>Kho meme</b> — {len(memes)} meme",
        "Meme được chèn NGAY SAU đoạn cười nhất của video lịch đăng (🤖 Gemini xem video tìm chỗ), "
        "sau khi đã xóa logo từng cảnh và ghép xong.",
        f"🗓 Lịch đăng đang dùng: <b>{html.escape(ml.choice_label(choice))}</b>",
        "",
    ]
    if memes:
        for index, meme in enumerate(memes, start=1):
            uses = int(meme.get("uses") or 0)
            lines.append(
                f"{index}. <b>{html.escape(meme['name'])}</b> — {float(meme.get('duration') or 0):.1f}s"
                + (f" · đã dùng {uses} lần" if uses else "")
            )
    else:
        lines.append("<i>Kho đang trống.</i>")
    lines += [
        "",
        "➕ Bấm <b>Thêm meme</b> rồi gửi video / GIF (≤ 50 MB), ghi chú = tên meme "
        "(vd <i>ông chú cười sặc</i>) — tên càng rõ AI chọn càng đúng. "
        "Hoặc gửi video kèm chú thích <code>/meme tên</code> lúc nào cũng được.",
        f"Meme dài hơn {ml.max_meme_seconds():g} giây chỉ lấy {ml.max_meme_seconds():g} giây đầu (MEME_MAX_SECONDS).",
    ]
    if note:
        lines += ["", note]
    return "\n".join(lines)


def panel_markup(adding: bool = False) -> InlineKeyboardMarkup:
    p = CALLBACK_PREFIX
    rows = [
        [
            InlineKeyboardButton(f"▶️ {index}. {_short(meme['name'])}", callback_data=f"{p}play:{meme['id']}"),
            InlineKeyboardButton("✖️", callback_data=f"{p}del:{meme['id']}"),
        ]
        for index, meme in enumerate(ml.list_memes()[:PICKER_LIMIT], start=1)
    ]
    rows.append([
        InlineKeyboardButton("✅ Xong thêm" if adding else "➕ Thêm meme", callback_data=f"{p}{'stop' if adding else 'add'}"),
        InlineKeyboardButton(
            f"🗓 Lịch dùng: {_short(ml.choice_label(ps.meme_choice(ps.load_config())), 18)}",
            callback_data=f"{p}pick:k",
        ),
    ])
    rows.append([
        InlineKeyboardButton("🗓 Lịch đăng", callback_data="lich:show"),
        InlineKeyboardButton("✅ Đóng", callback_data=f"{p}close"),
    ])
    return InlineKeyboardMarkup(rows)


def picker_markup(current: str, set_prefix: str, back: str) -> InlineKeyboardMarkup:
    """Tắt / 🤖 AI chọn / 🎲 Ngẫu nhiên / each meme; ✅ marks the current choice."""
    def label(choice: str, text: str) -> str:
        return ("✅ " if choice == current else "") + text

    rows = [[
        InlineKeyboardButton(label(c, ml.CHOICE_LABELS[c]), callback_data=f"{set_prefix}{c}")
        for c in ml.CHOICES
    ]]
    memes = ml.list_memes()[:PICKER_LIMIT]
    for start in range(0, len(memes), 2):
        rows.append([
            InlineKeyboardButton(label(m["id"], f"🎭 {_short(m['name'], 22)}"), callback_data=f"{set_prefix}{m['id']}")
            for m in memes[start:start + 2]
        ])
    rows.append([
        InlineKeyboardButton("➕ Thêm meme", callback_data=f"{CALLBACK_PREFIX}add"),
        InlineKeyboardButton("↩️ Quay lại", callback_data=back),
    ])
    return InlineKeyboardMarkup(rows)


async def send_menu(message: Any, note: str = "") -> None:
    adding = is_waiting(message.chat_id)
    await message.reply_text(panel_text(note), parse_mode=ParseMode.HTML, reply_markup=panel_markup(adding))


async def _edit_panel(query: Any, note: str = "") -> None:
    try:
        await query.edit_message_text(
            panel_text(note), parse_mode=ParseMode.HTML,
            reply_markup=panel_markup(is_waiting(query.message.chat_id)),
        )
    except BadRequest as exc:
        if "not modified" not in str(exc).lower():
            raise


async def _edit_markup(query: Any, markup: InlineKeyboardMarkup) -> None:
    try:
        await query.edit_message_reply_markup(reply_markup=markup)
    except BadRequest as exc:
        if "not modified" not in str(exc).lower():
            raise


# ---------------------------------------------------------------- import

def _attachment(message: Any) -> Any | None:
    for name in ("video", "animation"):
        found = getattr(message, name, None)
        if found:
            return found
    document = getattr(message, "document", None)
    if document and str(getattr(document, "mime_type", "") or "").startswith(("video/", "image/gif")):
        return document
    return None


def _caption_command(message: Any) -> bool:
    caption = str(getattr(message, "caption", "") or "").strip().lower()
    return any(caption.startswith(f"/{c}") for c in COMMANDS)


async def start_add(message: Any) -> None:
    _waiting[str(message.chat_id)] = ""
    await message.reply_text(
        "🎭 <b>Thêm meme</b> — gửi video hoặc GIF vào đây (gửi nhiều cái liền cũng được).\n"
        "Ghi chú của video = tên meme, vd <i>ông chú cười sặc</i>. Quên ghi chú thì gõ tên ngay sau.\n"
        "Bấm ✅ Xong thêm khi đủ.",
        parse_mode=ParseMode.HTML,
        reply_markup=InlineKeyboardMarkup([[InlineKeyboardButton("✅ Xong thêm", callback_data=f"{CALLBACK_PREFIX}stop")]]),
    )


async def handle_video(message: Any) -> bool:
    """A video / GIF in add mode or captioned /meme → into the library. True when consumed."""
    attachment = _attachment(message)
    if attachment is None or not (is_waiting(message.chat_id) or _caption_command(message)):
        return False
    size = int(getattr(attachment, "file_size", 0) or 0)
    if size > MAX_DOWNLOAD_BYTES:
        await message.reply_text(f"⚠️ Meme {size / 1024 / 1024:.0f} MB vượt giới hạn 50 MB bot tải được.")
        return True
    caption = ml.clean_name(str(getattr(message, "caption", "") or ""))
    file_name = Path(str(getattr(attachment, "file_name", "") or "")).stem
    ml.MEME_DIR.mkdir(parents=True, exist_ok=True)
    incoming = ml.MEME_DIR / f"_incoming-{uuid.uuid4().hex[:8]}.mp4"
    status = await message.reply_text("⏳ Đang tải meme về…")
    try:
        tg_file = await attachment.get_file()
        await tg_file.download_to_drive(custom_path=incoming)
        meme = await asyncio.to_thread(ml.add_meme, incoming, caption or ml.clean_name(file_name))
    except Exception as exc:  # noqa: BLE001
        incoming.unlink(missing_ok=True)
        LOGGER.warning("Không thêm được meme: %s", exc)
        await status.edit_text(f"❌ Không thêm được meme: {html.escape(str(exc)[:300])}", parse_mode=ParseMode.HTML)
        return True
    if is_waiting(message.chat_id):
        _waiting[str(message.chat_id)] = meme["id"]
    hint = "" if caption else "\n✏️ Gõ tên cho meme này (vd <i>ông chú cười sặc</i>) để AI chọn đúng hơn."
    await status.edit_text(
        f"✅ Đã thêm meme <b>{html.escape(meme['name'])}</b> ({meme['duration']:.1f}s) — "
        f"kho có {len(ml.list_memes())} meme.{hint}",
        parse_mode=ParseMode.HTML,
        reply_markup=panel_markup(is_waiting(message.chat_id)),
    )
    return True


async def handle_text(message: Any, text: str) -> bool:
    """In add mode a text names the meme added last."""
    if not is_waiting(message.chat_id):
        return False
    last = _waiting.get(str(message.chat_id)) or ""
    if not last:
        await message.reply_text("🎭 Gửi video / GIF meme trước, rồi gõ tên. Bấm ✅ Xong thêm để thoát.")
        return True
    meme = ml.rename_meme(last, text)
    if meme is None:
        await message.reply_text("⚠️ Không đổi được tên (meme đã bị xóa hoặc tên trống).")
        return True
    await message.reply_text(
        f"✏️ Đã đặt tên: <b>{html.escape(meme['name'])}</b>. Gửi tiếp meme khác hoặc bấm ✅ Xong thêm.",
        parse_mode=ParseMode.HTML,
    )
    return True


async def handle_command(message: Any, args: list[str]) -> None:
    """/meme → library; /meme them → add mode."""
    if args and args[0].lower() in {"them", "thêm", "add"}:
        await start_add(message)
        return
    await send_menu(message)


# ---------------------------------------------------------------- callbacks

async def _restore_draft(query: Any, draft_id: str, schedule: dict[str, Any] | None) -> None:
    from core.tele import schedule_bot

    try:
        publish_at = datetime.fromisoformat(str((schedule or {}).get("publish_at"))).astimezone().replace(tzinfo=None)
    except ValueError:
        await _edit_markup(query, InlineKeyboardMarkup([]))
        return
    await _edit_markup(query, schedule_bot.draft_markup(draft_id, publish_at, ps.meme_choice(schedule or {})))


def _draft_schedule(draft_id: str) -> dict[str, Any] | None:
    from core.storage import DRAFTS_FILE, read_json

    draft = next((d for d in read_json(DRAFTS_FILE, []) if isinstance(d, dict) and d.get("id") == draft_id), None)
    schedule = (draft or {}).get("schedule")
    return schedule if isinstance(schedule, dict) and (draft or {}).get("state", "pending") == "pending" else None


def _draft_idea(draft_id: str) -> dict[str, Any] | None:
    from core.storage import DRAFTS_FILE, read_json

    draft = next((d for d in read_json(DRAFTS_FILE, []) if isinstance(d, dict) and d.get("id") == draft_id), None)
    idea = (draft or {}).get("idea")
    return idea if isinstance(idea, dict) and (draft or {}).get("state", "pending") == "pending" else None


async def handle_callback(query: Any) -> None:
    from core.tele import schedule_bot

    data = str(query.data or "")[len(CALLBACK_PREFIX):]
    action, _, rest = data.partition(":")
    arg, _, arg2 = rest.partition(":")
    chat_id = str(query.message.chat_id)

    if action == "list":
        await query.answer()
        await send_menu(query.message)
        return
    if action == "add":
        await query.answer()
        await start_add(query.message)
        return
    if action == "stop":
        cancel(chat_id)
        await query.answer("Đã xong thêm meme")
        await send_menu(query.message)
        return
    if action == "close":
        cancel(chat_id)
        await query.answer()
        await _edit_markup(query, InlineKeyboardMarkup([]))
        return
    if action == "play":
        meme = ml.get_meme(arg)
        if meme is None:
            await query.answer("Meme này không còn.", show_alert=True)
            return
        await query.answer()
        with ml.meme_path(meme).open("rb") as handle:
            await query.message.reply_video(
                handle, caption=f"🎭 {meme['name']} ({float(meme.get('duration') or 0):.1f}s)",
                supports_streaming=True,
            )
        return
    if action == "del":
        meme = ml.get_meme(arg)
        if meme is None:
            await query.answer("Meme này không còn.", show_alert=True)
            return
        await query.answer()
        await _edit_markup(query, InlineKeyboardMarkup([[
            InlineKeyboardButton(f"🗑 Xóa \"{_short(meme['name'], 20)}\"", callback_data=f"{CALLBACK_PREFIX}delyes:{arg}"),
            InlineKeyboardButton("↩️ Không", callback_data=f"{CALLBACK_PREFIX}back"),
        ]]))
        return
    if action == "delyes":
        meme = ml.delete_meme(arg)
        await query.answer("Đã xóa meme" if meme else "Meme này không còn.")
        if meme and ps.meme_choice(ps.load_config()) == arg:
            ps.update_config(meme="auto")
        await _edit_panel(query, f"🗑 Đã xóa <b>{html.escape(meme['name'])}</b>." if meme else "")
        return
    if action == "back":
        await query.answer()
        await _edit_panel(query)
        return
    # ---- the schedule's meme: "pick:<origin>" opens, "set:<origin>:<choice>" saves (k = kho, l = lịch)
    if action == "pick":
        await query.answer()
        back = "lich:show" if arg == "l" else f"{CALLBACK_PREFIX}back"
        await _edit_markup(query, picker_markup(ps.meme_choice(ps.load_config()), f"{CALLBACK_PREFIX}set:{arg}:", back))
        return
    if action == "set":
        choice = arg2 or "off"
        if choice not in ml.CHOICES and ml.get_meme(choice) is None:
            await query.answer("Meme này không còn.", show_alert=True)
            return
        ps.update_config(meme=choice)
        await query.answer(f"🗓 Lịch đăng: {ml.choice_label(choice)}")
        if arg == "l":
            config = ps.load_config()
            try:
                await query.edit_message_text(
                    schedule_bot.config_text(config), parse_mode=ParseMode.HTML,
                    reply_markup=schedule_bot.config_markup(config),
                )
            except BadRequest as exc:
                if "not modified" not in str(exc).lower():
                    raise
        else:
            await _edit_panel(query)
        return
    # ---- one scheduled video: "d:<draft>" opens, "dset:<draft>:<choice>" saves, "dback:<draft>"
    if action in {"d", "dset", "dback"}:
        schedule = _draft_schedule(arg)
        if schedule is None:
            await query.answer("Ý tưởng này đã duyệt / bỏ qua — đổi meme chung trong 🗓 Lịch đăng.", show_alert=True)
            return
        if action == "d":
            await query.answer("Chọn meme cho riêng video này")
            await _edit_markup(query, picker_markup(
                ps.meme_choice(schedule), f"{CALLBACK_PREFIX}dset:{arg}:", f"{CALLBACK_PREFIX}dback:{arg}"
            ))
            return
        if action == "dset":
            choice = arg2 or "off"
            if choice not in ml.CHOICES and ml.get_meme(choice) is None:
                await query.answer("Meme này không còn.", show_alert=True)
                return
            from core.storage import update_draft_schedule

            schedule = update_draft_schedule(arg, meme=choice) or schedule
            await query.answer(f"🎭 Video này: {ml.choice_label(choice)}")
        else:
            await query.answer()
        await _restore_draft(query, arg, schedule)
        return
    # ---- one Antigravity / auto_meme draft: "a:<draft>" opens, "aset:<draft>:<choice>" saves, "aback:<draft>"
    if action in {"a", "aset", "aback"}:
        from core.tele import approval_bot

        idea = _draft_idea(arg)
        if idea is None:
            await query.answer("Ý tưởng này đã duyệt hoặc không còn khả dụng.", show_alert=True)
            return
        if action == "a":
            await query.answer("Chọn meme chèn sau khi xóa logo")
            current = str(idea.get("meme_choice") or "auto")
            await _edit_markup(query, picker_markup(
                current, f"{CALLBACK_PREFIX}aset:{arg}:", f"{CALLBACK_PREFIX}aback:{arg}"
            ))
            return
        if action == "aset":
            choice = arg2 or "off"
            if choice not in ml.CHOICES and ml.get_meme(choice) is None:
                await query.answer("Meme này không còn.", show_alert=True)
                return
            from core.storage import update_draft_meme_choice

            idea = update_draft_meme_choice(arg, choice) or idea
            await query.answer(f"🎭 Video này: {ml.choice_label(choice)}")
        else:
            await query.answer()
        await _edit_markup(query, approval_bot._draft_action_markup(arg, idea))
        return
    await query.answer()
