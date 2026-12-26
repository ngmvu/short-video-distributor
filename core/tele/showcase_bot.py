"""Telegram 🛍 Quảng cáo sản phẩm (@male / @female, silent-outfit-showcase-2x10s).

Users can:
  - Open `/sanpham` (or tap `🛍 Quảng cáo SP`) to configure `@male` vs `@female`, style, duration (8s/10s).
  - Send 1 or more product/outfit photos directly in Telegram (optional caption = styling note or `@male`/`@female`).
  - Generate 2 clean silent Flow/Veo prompts + TikTok caption/hashtags/comment hook via Gemini Vision,
    and either copy prompts immediately or queue them straight into Google Flow (ADB or Chrome).
"""
from __future__ import annotations

import asyncio
import html
import logging
import time
from pathlib import Path
from typing import Any

from telegram import InlineKeyboardButton, InlineKeyboardMarkup
from telegram.constants import ParseMode
from telegram.error import BadRequest

from core import showcase

LOGGER = logging.getLogger("short_video_distributor")

COMMANDS = ("sanpham", "sp", "quangcao", "ads", "showcase")
CALLBACK_PREFIX = "shw:"


def menu_text(status_note: str = "") -> str:
    char_tag = showcase.showcase_character()
    style = showcase.showcase_style()
    dur = showcase.showcase_duration()
    adb_proj = showcase.showcase_adb_project()
    sess = showcase.load_session()
    imgs = sess["images"]
    note = sess["note"]

    lines = [
        "🛍 <b>Quảng cáo sản phẩm — Silent Outfit Showcase (2 cảnh không thoại)</b>",
        "<i>Gửi 1 hoặc nhiều ảnh sản phẩm vào chat này, chọn nhân vật @male / @female rồi bấm "
        "Viết prompt hoặc Chạy Flow ADB luôn (hỗ trợ cắt &amp; ghép giữ nguyên 1080p).</i>",
        "",
        f"• Nhân vật: <b>{html.escape(showcase.CHARACTER_LABELS[char_tag])}</b>",
        f"• Phong cách: <b>{html.escape(showcase.STYLE_LABELS[style])}</b>",
        f"• Thời lượng: <b>2 cảnh × {dur}s (tổng {dur * 2}s)</b> · Model: <b>Veo 3.1 - Lite</b>",
        f"• Dự án Flow (ADB): <b>{html.escape(adb_proj)}</b>",
        f"• Ảnh sản phẩm đã gửi: <b>{len(imgs)} ảnh</b>",
    ]
    if note:
        lines.append(f"• Ghi chú kèm theo: <i>{html.escape(note)}</i>")
    if status_note:
        lines += ["", status_note]
    if not imgs:
        lines += ["", "📸 <b>Bước tiếp theo:</b> Gửi ảnh sản phẩm (quần áo, túi, phụ kiện…) vào chat này!"]
    return "\n".join(lines)


def menu_keyboard() -> InlineKeyboardMarkup:
    char_tag = showcase.showcase_character()
    style = showcase.showcase_style()
    dur = showcase.showcase_duration()
    imgs = showcase.load_session()["images"]

    rows: list[list[InlineKeyboardButton]] = [
        [
            InlineKeyboardButton(
                ("✅ " if char_tag == showcase.CHARACTER_MALE else "") + "👨 @male",
                callback_data=f"{CALLBACK_PREFIX}char:@male",
            ),
            InlineKeyboardButton(
                ("✅ " if char_tag == showcase.CHARACTER_FEMALE else "") + "👩 @female",
                callback_data=f"{CALLBACK_PREFIX}char:@female",
            ),
        ],
        [
            InlineKeyboardButton(
                ("✅ " if style == showcase.STYLE_LOOKBOOK else "") + "✨ Lookbook",
                callback_data=f"{CALLBACK_PREFIX}style:lookbook",
            ),
            InlineKeyboardButton(
                ("✅ " if style == showcase.STYLE_DANCE else "") + "💃 Nhảy nhẹ",
                callback_data=f"{CALLBACK_PREFIX}style:dance",
            ),
        ],
        [
            InlineKeyboardButton(
                ("✅ " if style == showcase.STYLE_UGC_NECKDOWN else "") + "📱 UGC Cận Vải (Không lộ mặt)",
                callback_data=f"{CALLBACK_PREFIX}style:ugc_neckdown",
            ),
        ],
        [
            InlineKeyboardButton(
                ("✅ " if dur == 8 else "") + "⏱ 8s × 2 (16s)",
                callback_data=f"{CALLBACK_PREFIX}dur:8",
            ),
            InlineKeyboardButton(
                ("✅ " if dur == 10 else "") + "⏱ 10s × 2 (20s)",
                callback_data=f"{CALLBACK_PREFIX}dur:10",
            ),
        ],
    ]
    if imgs:
        rows.append([
            InlineKeyboardButton(
                f"🚀 Tạo kịch bản & chạy Flow ADB luôn ({len(imgs)} ảnh)",
                callback_data=f"{CALLBACK_PREFIX}gen:auto",
            )
        ])
        rows.append([
            InlineKeyboardButton(
                f"✨ Chỉ viết prompt 2 cảnh ({len(imgs)} ảnh)",
                callback_data=f"{CALLBACK_PREFIX}gen:prompt",
            )
        ])
        rows.append([
            InlineKeyboardButton("🎞 Cắt & Ghép video (1080p)", callback_data="merge:new"),
        ])
        rows.append([
            InlineKeyboardButton("🗑 Xóa ảnh đã gửi", callback_data=f"{CALLBACK_PREFIX}clear"),
            InlineKeyboardButton("✖️ Đóng", callback_data=f"{CALLBACK_PREFIX}close"),
        ])
    else:
        rows.append([
            InlineKeyboardButton("🎞 Cắt & Ghép video (1080p)", callback_data="merge:new"),
            InlineKeyboardButton("✖️ Đóng", callback_data=f"{CALLBACK_PREFIX}close"),
        ])
    return InlineKeyboardMarkup(rows)


async def send_menu(message: Any, status_note: str = "") -> None:
    await message.reply_text(
        menu_text(status_note),
        parse_mode=ParseMode.HTML,
        reply_markup=menu_keyboard(),
    )


async def _show(query: Any, text: str, keyboard: InlineKeyboardMarkup) -> None:
    try:
        await query.edit_message_text(text, parse_mode=ParseMode.HTML, reply_markup=keyboard)
    except BadRequest as exc:
        if "not modified" not in str(exc).lower():
            raise


async def handle_photo_upload(update: Any, context: Any) -> None:
    """Save uploaded product photo(s) from Telegram into the active showcase session."""
    message = update.effective_message
    if message is None:
        return

    tg_file = None
    ext = ".jpg"
    if message.photo:
        tg_file = await message.photo[-1].get_file()
    elif message.document and (message.document.mime_type or "").startswith("image/"):
        tg_file = await message.document.get_file()
        name = message.document.file_name or ""
        if "." in name:
            ext = "." + name.rsplit(".", 1)[-1].lower()[:5]

    if tg_file is None:
        return

    showcase.SHOWCASE_IMAGES_DIR.mkdir(parents=True, exist_ok=True)
    out_path = showcase.SHOWCASE_IMAGES_DIR / f"product_{int(time.time())}_{tg_file.file_unique_id}{ext}"
    await tg_file.download_to_drive(custom_path=str(out_path))

    caption = (message.caption or "").strip()
    cap_low = caption.lower()
    if "@female" in cap_low or "nữ" in cap_low or "female" in cap_low:
        showcase.set_showcase_character(showcase.CHARACTER_FEMALE)
    elif "@male" in cap_low or "nam" in cap_low or "male" in cap_low:
        showcase.set_showcase_character(showcase.CHARACTER_MALE)

    # Auto-start a fresh batch if previous pending images are older than 5 minutes
    prev_sess = showcase.load_session()
    prev_imgs = [Path(p) for p in prev_sess.get("images", []) if Path(p).is_file()]
    if prev_imgs:
        newest_mtime = max(p.stat().st_mtime for p in prev_imgs)
        if (time.time() - newest_mtime) > 300:
            showcase.clear_session()

    sess = showcase.add_session_image(out_path, note=caption)
    count = len(sess["images"])
    await send_menu(
        message,
        status_note=f"✅ Đã lưu ảnh sản phẩm #{count}. Gửi thêm ảnh góc khác hoặc bấm <b>Tạo kịch bản</b> bên dưới 👇",
    )


def _format_copyable_showcase(idea: dict[str, Any]) -> str:
    scenes = idea.get("scenes") or []
    char_tag = idea.get("character_tag") or showcase.showcase_character()
    dur = scenes[0].get("duration_seconds", 8) if scenes else 8
    parts = [
        f"🛍 <b>{html.escape(str(idea.get('title') or 'Quảng cáo sản phẩm'))}</b> ({html.escape(char_tag)} · 2×{dur}s · Không thoại)",
    ]
    if idea.get("hook"):
        parts.append(f"<i>{html.escape(str(idea['hook']))}</i>")
    for idx, sc in enumerate(scenes, start=1):
        prompt = str(sc.get("video_prompt") or "").strip()
        parts.append(f"\n<b>Cảnh {idx} ({sc.get('duration', f'{dur}s')}) — Copy prompt</b>\n<pre>{html.escape(prompt)}</pre>")
    cap_block = "\n\n".join(
        p for p in (str(idea.get("tiktok_caption") or "").strip(), str(idea.get("hashtags") or "").strip()) if p
    )
    if cap_block:
        parts.append(f"\n<b>Caption &amp; Hashtag TikTok</b>\n<pre>{html.escape(cap_block)}</pre>")
    if idea.get("comment_hook"):
        parts.append(f"\n<b>Câu mồi comment TikTok</b>\n<pre>{html.escape(str(idea['comment_hook']).strip())}</pre>")
    return "\n".join(parts)


async def handle_callback(query: Any) -> None:
    data = (query.data or "")[len(CALLBACK_PREFIX) :]
    action, _, rest = data.partition(":")

    if action == "close":
        await query.answer()
        await query.edit_message_reply_markup(reply_markup=None)
        return
    if action == "char":
        tag = showcase.set_showcase_character(rest)
        await query.answer(f"Đã chọn nhân vật: {tag}")
        await _show(query, menu_text(), menu_keyboard())
        return
    if action == "style":
        st = showcase.set_showcase_style(rest)
        await query.answer(f"Đã chọn phong cách: {showcase.STYLE_LABELS[st]}")
        await _show(query, menu_text(), menu_keyboard())
        return
    if action == "dur":
        dur = showcase.set_showcase_duration(rest)
        await query.answer(f"Đã đặt thời lượng: 2 cảnh × {dur}s")
        await _show(query, menu_text(), menu_keyboard())
        return
    if action == "clear":
        showcase.clear_session()
        await query.answer("Đã xóa ảnh sản phẩm đang chờ.")
        await _show(query, menu_text("🗑 Đã xóa toàn bộ ảnh sản phẩm đang chờ."), menu_keyboard())
        return
    if action == "gen":
        auto_produce = rest == "auto"
        sess = showcase.load_session()
        imgs = [Path(p) for p in sess["images"] if Path(p).is_file()]
        if not imgs:
            await query.answer("Chưa có ảnh sản phẩm! Hãy gửi ảnh vào chat trước.", show_alert=True)
            return
        await query.answer("⏳ Đang gửi ảnh sản phẩm sang Antigravity viết prompt...")
        await _show(
            query,
            menu_text("⏳ <b>Đang phân tích ảnh sản phẩm &amp; viết 2 cảnh prompt ngắn gọn...</b>"),
            menu_keyboard(),
        )
        try:
            from core import antigravity_bridge

            idea = await asyncio.to_thread(
                antigravity_bridge.generate_showcase_idea_with_antigravity,
                imgs,
                character=showcase.showcase_character(),
                style=showcase.showcase_style(),
                duration_seconds=showcase.showcase_duration(),
                extra_note=sess.get("note", ""),
            )
        except Exception as exc:  # noqa: BLE001
            LOGGER.exception("Showcase Antigravity generation failed")
            await _show(
                query,
                menu_text(f"❌ <b>Lỗi tạo prompt bằng Antigravity:</b> {html.escape(str(exc)[:300])}"),
                menu_keyboard(),
            )
            return

        # Clear batch after generating so next product starts clean
        showcase.clear_session()
        msg = query.message
        if msg is not None:
            result_kb = InlineKeyboardMarkup([
                [InlineKeyboardButton("🎞 Cắt logo & Ghép video (giữ 1080p)", callback_data="merge:new")],
            ])
            await msg.reply_text(
                _format_copyable_showcase(idea),
                parse_mode=ParseMode.HTML,
                reply_markup=result_kb,
            )
        if auto_produce:
            from core.tele.approval_bot import send_draft_ideas

            await send_draft_ideas([idea], bot=query.get_bot(), auto_produce=True)
            done_msg = "✅ Đã tạo xong 2 cảnh prompt và đưa vào hàng đợi chạy Google Flow ADB luôn!"
        else:
            done_msg = (
                "✅ Đã trả 2 prompt ngắn gọn kèm caption/hashtag ở trên! "
                "Tạo video xong bấm <b>🎞 Cắt &amp; Ghép video (1080p)</b> hoặc gõ <code>/ghep</code>."
            )
        await _show(query, menu_text(done_msg), menu_keyboard())
        return

    await query.answer()
