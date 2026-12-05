"""Telegram "🧠 Kho ý tưởng" (/y) — the topics /lich uses, in this order:
✍️ ideas you send → 🔗 situations taken from hot video links → 📈 Google Trends → 📅 weekday theme.

  /y <ý tưởng>          add an idea (a punchline, a situation, anything you heard)
  /y <link TikTok/YT>   transcribe the video, Gemini keeps only the situation, add it
  /y                    show the bank; "➕ Thêm ý" keeps the chat in add mode until ✅ Xong
  /y nguon [url]        list / add the channels the 🐒 harvester scans (YT/TikTok/FB)
  /y quet [n]           scan the sources now: transcribe n monkey-comedy videos → n ideas

Callback data: "kho:<action>[:<arg>]"
"""
from __future__ import annotations

import asyncio
import html
import logging
import os
import re
from datetime import datetime
from typing import Any

from telegram import InlineKeyboardButton, InlineKeyboardMarkup
from telegram.constants import ParseMode
from telegram.error import BadRequest

from core import idea_bank as bank
from core.config import get_setting

LOGGER = logging.getLogger("short_video_distributor.idea_bank_bot")
COMMANDS = ["y", "kho", "kho_y_tuong"]
CALLBACK_PREFIX = "kho:"
LIST_LIMIT = 12
MAX_LINKS = 5
MAX_HARVEST = 5
_waiting: set[str] = set()
_source_waiting: set[str] = set()
_link_lock = asyncio.Lock()
_background_tasks: set[asyncio.Task[None]] = set()


def is_waiting(chat_id: str | int) -> bool:
    return str(chat_id) in _waiting or str(chat_id) in _source_waiting


def cancel(chat_id: str | int) -> None:
    _waiting.discard(str(chat_id))
    _source_waiting.discard(str(chat_id))


def _short(text: str, size: int = 110) -> str:
    return text if len(text) <= size else text[: size - 1].rstrip() + "…"


def menu_text(note: str = "") -> str:
    entries = bank.load()
    pending = bank.unused(entries)
    counts = bank.stats(entries)
    lines = [
        f"🧠 <b>Kho ý tưởng</b> — <b>{counts['total']}</b> ý chưa dùng "
        f"(✍️ {counts['user']} · 🔗 {counts['link']} · 📈 {counts['trend']})",
        "Tới giờ, 🗓 Lịch đăng lấy ý đầu danh sách. Hết kho thì tự quét video hài khỉ "
        "(YouTube/TikTok/Facebook: Kỳ Tuổi Khỉ, Bố Khỉ…) rồi tách voice rút tình huống.",
    ]
    if pending:
        lines.append("")
        for number, entry in enumerate(pending[:LIST_LIMIT], 1):
            icon = bank.SOURCE_LABELS.get(entry["source"], "•").split()[0]
            lines.append(f"{number}. {icon} {html.escape(_short(entry['text']))}")
        if len(pending) > LIST_LIMIT:
            lines.append(f"<i>… và {len(pending) - LIST_LIMIT} ý nữa</i>")
    else:
        lines.append("\n<i>Kho đang trống.</i>")
    lines.append(
        "\n➕ Thêm nhanh: <code>/y câu chốt hoặc tình huống</code>, "
        "hoặc <code>/y https://vt.tiktok.com/...</code> để rút tình huống từ video hot."
    )
    if note:
        lines.append(f"\n{note}")
    return "\n".join(lines)


def menu_markup() -> InlineKeyboardMarkup:
    p = CALLBACK_PREFIX
    pending = bank.unused()[:LIST_LIMIT]
    rows: list[list[InlineKeyboardButton]] = []
    delete_buttons = [
        InlineKeyboardButton(f"✖️ {number}", callback_data=f"{p}del:{entry['id']}")
        for number, entry in enumerate(pending, 1)
    ]
    for start in range(0, len(delete_buttons), 6):
        rows.append(delete_buttons[start:start + 6])
    rows += [
        [
            InlineKeyboardButton("➕ Thêm ý / dán link", callback_data=f"{p}add"),
            InlineKeyboardButton("🐒 Quét 3 ý hài khỉ", callback_data=f"{p}social"),
        ],
        [
            InlineKeyboardButton("📡 Nguồn quét", callback_data=f"{p}src"),
            InlineKeyboardButton("✅ Xong", callback_data=f"{p}close"),
        ],
    ]
    return InlineKeyboardMarkup(rows)


def _auto_line(config: dict[str, Any]) -> str:
    from core import social_harvester

    if not config["enabled"]:
        return "⏰ Tự quét hằng ngày: <b>TẮT</b>"
    last = config.get("last_run") or "chưa chạy"
    return (
        f"⏰ Tự quét hằng ngày: <b>BẬT</b> lúc <b>{config['time']}</b>, <b>{config['count']}</b> ý "
        f"(bỏ qua nếu kho còn ≥ {social_harvester.MAX_STOCK} ý từ video) · lần gần nhất: {last}"
    )


def sources_text(note: str = "") -> str:
    from core import social_harvester

    custom = social_harvester.custom_sources()
    fixed = [s for s in social_harvester.load_sources() if s not in custom]
    lines = [
        "🐒 <b>Quét video hài khỉ</b> — không cần link: bot tự tìm video theo từ khóa / kênh dưới, "
        "tách voice (Whisper) rồi Gemini rút <i>tình huống</i> vào 🧠 Kho ý tưởng (không chép lời gốc).",
        "",
        _auto_line(social_harvester.load_auto()),
        "",
        "<b>Từ khóa / kênh bạn thêm</b>:" if custom else "<b>Từ khóa / kênh bạn thêm</b>: <i>chưa có</i>",
    ]
    lines += [
        f"{n}. <code>{html.escape(_short(social_harvester.describe_source(s), 90))}</code>"
        for n, s in enumerate(custom, 1)
    ]
    if fixed:
        lines.append("\n<b>Mặc định / .env</b> (không xóa ở đây):")
        lines += [f"• {html.escape(_short(social_harvester.describe_source(s), 90))}" for s in fixed]
    lines.append(
        "\n⌨️ Cú pháp:\n"
        "<code>/y nguon yt Kỳ Tuổi Khỉ</code> — kênh YouTube (gõ tên hoặc @id)\n"
        "<code>/y nguon tt @khihai</code> — kênh TikTok (ID sau @)\n"
        "<code>/y nguon fb bokhi</code> — trang Facebook (tên trong link facebook.com/<i>bokhi</i>)\n"
        "<code>/y nguon khỉ làm thơ, khỉ sợ vợ</code> — từ khóa (bot tự tìm video trên YouTube)\n"
        f"<code>/y quet 3</code> — quét ngay 3 ý (tối đa {MAX_HARVEST})\n"
        "<code>/y tudong on 02:00 3</code> · <code>/y tudong off</code> — bật/tắt tự quét hằng ngày"
    )
    if note:
        lines.append(f"\n{note}")
    return "\n".join(lines)


def sources_markup() -> InlineKeyboardMarkup:
    from core import social_harvester

    p = CALLBACK_PREFIX
    custom = social_harvester.custom_sources()
    auto = social_harvester.load_auto()
    rows: list[list[InlineKeyboardButton]] = []
    delete_buttons = [
        InlineKeyboardButton(f"✖️ {n}", callback_data=f"{p}srcdel:{n - 1}") for n in range(1, len(custom) + 1)
    ]
    for start in range(0, len(delete_buttons), 6):
        rows.append(delete_buttons[start:start + 6])
    rows += [
        [
            InlineKeyboardButton("⏰ Tự quét: BẬT" if auto["enabled"] else "⏰ Tự quét: TẮT", callback_data=f"{p}auto:toggle"),
            InlineKeyboardButton(f"🕑 {auto['time']}", callback_data=f"{p}auto:time"),
            InlineKeyboardButton(f"🔢 {auto['count']} ý/ngày", callback_data=f"{p}auto:count"),
        ],
        [
            InlineKeyboardButton("➕ Thêm từ khóa / kênh", callback_data=f"{p}srcadd"),
            InlineKeyboardButton("🐒 Quét 1 ý", callback_data=f"{p}social:1"),
            InlineKeyboardButton("🐒 Quét 3 ý", callback_data=f"{p}social:3"),
        ],
        [
            InlineKeyboardButton("🧠 Xem kho", callback_data=f"{p}list"),
            InlineKeyboardButton("✅ Xong", callback_data=f"{p}close"),
        ],
    ]
    return InlineKeyboardMarkup(rows)


async def send_sources(message: Any, note: str = "") -> None:
    await message.reply_text(
        sources_text(note), parse_mode=ParseMode.HTML, reply_markup=sources_markup(),
        disable_web_page_preview=True,
    )


async def _refresh_sources(query: Any, note: str = "") -> None:
    try:
        await query.edit_message_text(
            sources_text(note), parse_mode=ParseMode.HTML, reply_markup=sources_markup(),
            disable_web_page_preview=True,
        )
    except BadRequest as exc:
        if "not modified" not in str(exc).lower():
            raise


def add_sources(text: str) -> str:
    """Add every source in `text` (one per line or comma): channel names (yt/tt/fb …), links,
    or keywords. Blocking — channels are checked online — so call it from a thread."""
    from core import social_harvester

    lines = []
    for raw in text.replace(",", "\n").splitlines():
        if not raw.strip():
            continue
        try:
            _, label, created = social_harvester.add_resolved_source(raw)
        except ValueError as exc:
            lines.append(f"⚠️ <code>{html.escape(_short(raw.strip(), 60))}</code>: {html.escape(str(exc))}")
            continue
        lines.append(f"{'✅ Đã thêm' if created else 'ℹ️ Đã có'}: {html.escape(_short(label, 80))}")
    return "\n".join(lines) or "⚠️ Chưa thấy tên kênh, từ khóa hay link nào trong tin nhắn."


async def add_sources_and_show(message: Any, text: str) -> None:
    if re.search(r"(^|[\n,])\s*(yt|youtube|tt|tiktok|fb|facebook)\b|https?://", text, re.IGNORECASE):
        await message.reply_text("⏳ Đang kiểm tra kênh có đọc được video không…")
    note = await asyncio.to_thread(add_sources, text)
    await send_sources(message, note)


def set_auto_from_args(args: list[str]) -> str:
    """/y tudong [on|off] [HH:MM] [n] → note (HTML)."""
    from core import social_harvester

    changes: dict[str, Any] = {}
    for arg in args:
        low = arg.lower()
        if low in {"on", "bat", "bật", "1"} and "enabled" not in changes:
            changes["enabled"] = True
        elif low in {"off", "tat", "tắt", "0"}:
            changes["enabled"] = False
        elif re.match(r"^\d{1,2}[:h]\d{2}$", low):
            hour, minute = (int(x) for x in re.split(r"[:h]", low))
            if hour < 24 and minute < 60:
                changes["time"] = f"{hour:02d}:{minute:02d}"
        elif low.isdigit():
            changes["count"] = max(1, min(MAX_HARVEST, int(low)))
    if not changes:
        return ""
    social_harvester.save_auto(**changes)
    return "✅ Đã lưu cài đặt tự quét."


def _harvest_report(entries: list[dict[str, Any]]) -> str:
    if not entries:
        return "🐒 Chưa tìm thấy video hài khỉ mới nào (hoặc đã có hết trong kho)."
    lines = [
        f"✅ <b>{html.escape(_short(str(e.get('meta', {}).get('title') or 'Video'), 70))}</b> "
        f"({html.escape(str(e.get('meta', {}).get('platform') or 'social'))})\n"
        f"   → <i>{html.escape(_short(e['text'], 220))}</i>"
        for e in entries
    ]
    return f"🐒 <b>Đã tách voice & rút {len(entries)} ý hài khỉ mới</b>\n" + "\n".join(lines)


async def auto_harvest_tick(bot: Any, now: datetime | None = None) -> bool:
    """Called every minute by the bot's scheduler: once a day at the set time, scan the keyword /
    channel sources with no link needed, and report to the Telegram chat. Returns True if started."""
    from core import social_harvester

    now = now or datetime.now()
    config = social_harvester.load_auto()
    if not social_harvester.auto_due(now, config):
        return False
    social_harvester.save_auto(last_run=now.date().isoformat())
    stock = sum(1 for e in bank.unused() if e.get("source") == "link")
    if stock >= social_harvester.MAX_STOCK:
        LOGGER.info("Tự quét hài khỉ: bỏ qua, kho còn %s ý từ video.", stock)
        return False
    task = asyncio.create_task(_run_auto_harvest(bot, int(config["count"])))
    _background_tasks.add(task)
    task.add_done_callback(_background_tasks.discard)
    return True


async def _run_auto_harvest(bot: Any, limit: int) -> None:
    from core import social_harvester

    async with _link_lock:
        try:
            entries = await asyncio.to_thread(social_harvester.harvest_ideas_from_social, limit)
            text = "⏰ <b>Tự quét hằng ngày</b>\n" + _harvest_report(entries)
        except Exception as exc:  # noqa: BLE001
            LOGGER.exception("Tự quét hài khỉ thất bại.")
            text = f"⏰ ❌ Tự quét hài khỉ thất bại: {html.escape(str(exc)[:300])}"
    chat_id = get_setting("TELEGRAM_CHAT_ID")
    if not chat_id:
        return
    try:
        await bot.send_message(
            chat_id=chat_id, text=text[:3900], parse_mode=ParseMode.HTML, disable_web_page_preview=True,
        )
    except Exception:  # noqa: BLE001
        LOGGER.exception("Không gửi được kết quả tự quét hài khỉ lên Telegram.")


async def start_social_harvest(message: Any, limit: int = 3) -> None:
    limit = max(1, min(MAX_HARVEST, limit))
    queued = " Đang có lượt khác chạy, sẽ chạy ngay sau." if _link_lock.locked() else ""
    await message.reply_text(
        f"⏳ Đang quét video hài khỉ từ các nguồn YouTube/TikTok/Facebook rồi tách voice, rút {limit} tình huống… "
        f"(mỗi video khoảng 1–2 phút).{queued}"
    )
    task = asyncio.create_task(_run_social_harvest_job(message, limit))
    _background_tasks.add(task)
    task.add_done_callback(_background_tasks.discard)


async def send_menu(message: Any, note: str = "") -> None:
    await message.reply_text(menu_text(note), parse_mode=ParseMode.HTML, reply_markup=menu_markup())


async def _refresh(query: Any, note: str = "") -> None:
    try:
        await query.edit_message_text(menu_text(note), parse_mode=ParseMode.HTML, reply_markup=menu_markup())
    except BadRequest as exc:
        if "not modified" not in str(exc).lower():
            raise


# ---------------------------------------------------------------- adding ideas

async def add_text(message: Any, text: str) -> None:
    """Add a typed idea, or start the link → situation job when the text has video links."""
    from core.link_transcriber import extract_video_links

    links, _ = extract_video_links(text)
    if links:
        await _start_link_job(message, links[:MAX_LINKS])
        return
    if len(text.strip()) < 4:
        await message.reply_text("⚠️ Ý tưởng ngắn quá, gửi rõ hơn một chút nhé.")
        return
    entry, created = bank.add(text, "user")
    position = next((i for i, e in enumerate(bank.unused(), 1) if e["id"] == entry["id"]), 0)
    if created:
        reply = f"✅ Đã thêm vào kho (vị trí #{position}): <i>{html.escape(_short(entry['text'], 200))}</i>"
    else:
        reply = "ℹ️ Ý này đã có trong kho rồi."
    if is_waiting(message.chat_id):
        reply += "\nGửi tiếp ý khác, hoặc bấm ✅ Xong."
    await message.reply_text(reply, parse_mode=ParseMode.HTML, reply_markup=_add_mode_markup())


def _add_mode_markup() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        [[
            InlineKeyboardButton("🧠 Xem kho", callback_data=f"{CALLBACK_PREFIX}list"),
            InlineKeyboardButton("✅ Xong", callback_data=f"{CALLBACK_PREFIX}close"),
        ]]
    )


async def _start_link_job(message: Any, links: list[str]) -> None:
    queued = " Đang có lượt khác chạy, sẽ chạy ngay sau." if _link_lock.locked() else ""
    await message.reply_text(
        f"⏳ Đang bóc thoại {len(links)} video rồi nhờ Gemini rút tình huống… "
        f"(mỗi video khoảng 1–2 phút).{queued}"
    )
    task = asyncio.create_task(_run_link_job(message, links))
    _background_tasks.add(task)
    task.add_done_callback(_background_tasks.discard)


def _links_to_ideas(links: list[str]) -> list[str]:
    """Blocking: transcribe each link, extract the situation, add it. Returns reply lines (HTML)."""
    from core.gemini.idea_generator import extract_situation_from_video
    from core.link_transcriber import transcribe_links

    language = os.getenv("TRANSCRIBE_LANGUAGE", "vi") or "vi"
    results = transcribe_links(links, None, None if language == "auto" else language)
    lines = []
    for result in results:
        video = result.video
        name = html.escape(_short(video.title or video.url, 80))
        if result.error:
            lines.append(f"❌ {name}: {html.escape(result.error[:200])}")
            continue
        transcript = " ".join(str(s.get("text", "")).strip() for s in result.segments).strip()
        try:
            situation = extract_situation_from_video(video.title, transcript)
        except Exception as exc:  # noqa: BLE001 — Gemini overload etc.; report per video
            LOGGER.warning("Gemini không rút được tình huống từ %s: %s", video.url, exc)
            lines.append(f"❌ {name}: Gemini chưa rút được tình huống ({html.escape(str(exc)[:150])})")
            continue
        if not situation:
            lines.append(f"🤷 {name}: không thấy tình huống hài nào dùng được.")
            continue
        entry, created = bank.add(
            situation, "link",
            {"url": video.url, "title": video.title, "views": video.view_count},
        )
        if created:
            lines.append(f"✅ {name}\n   → <i>{html.escape(_short(entry['text'], 260))}</i>")
        else:
            lines.append(f"ℹ️ {name}: video / ý này đã có trong kho.")
    return lines


async def _run_link_job(message: Any, links: list[str]) -> None:
    async with _link_lock:
        try:
            lines = await asyncio.to_thread(_links_to_ideas, links)
        except Exception as exc:  # noqa: BLE001
            LOGGER.exception("Rút ý tưởng từ link thất bại.")
            lines = [f"❌ Rút ý tưởng từ link thất bại: {html.escape(str(exc)[:300])}"]
    text = "🔗 <b>Ý tưởng từ link</b>\n" + "\n".join(lines)
    try:
        await message.reply_text(
            text[:3900], parse_mode=ParseMode.HTML, disable_web_page_preview=True,
            reply_markup=_add_mode_markup(),
        )
    except Exception:  # noqa: BLE001
        LOGGER.exception("Không gửi được kết quả kho ý tưởng lên Telegram.")


async def _run_social_harvest_job(message: Any, limit: int = 3) -> None:
    from core import social_harvester

    async with _link_lock:
        try:
            entries = await asyncio.to_thread(social_harvester.harvest_ideas_from_social, limit)
            text = _harvest_report(entries)
        except Exception as exc:  # noqa: BLE001
            LOGGER.exception("Quét ý tưởng hài khỉ từ MXH thất bại.")
            text = f"❌ Quét ý tưởng hài khỉ thất bại: {html.escape(str(exc)[:300])}"
    try:
        await message.reply_text(
            text[:3900], parse_mode=ParseMode.HTML, disable_web_page_preview=True,
            reply_markup=_add_mode_markup(),
        )
    except Exception:  # noqa: BLE001
        LOGGER.exception("Không gửi được kết quả quét hài khỉ lên Telegram.")


# ---------------------------------------------------------------- entry points

async def handle_command(message: Any, args: list[str]) -> None:
    """/y [ý tưởng | link | nguon <url>] — with text: add it; without: show the bank."""
    if args and args[0].lower() in {"nguon", "nguồn", "source"}:
        rest = " ".join(args[1:]).strip()
        if rest:
            await add_sources_and_show(message, rest)
        else:
            await send_sources(message)
        return
    if args and args[0].lower() in {"tudong", "tựđộng", "auto"}:
        await send_sources(message, set_auto_from_args(args[1:]))
        return
    if args and args[0].lower() in {"quet", "quét", "scan"}:
        count = int(args[1]) if len(args) >= 2 and args[1].isdigit() else 3
        await start_social_harvest(message, count)
        return
    text = " ".join(args).strip()
    if text:
        await add_text(message, text)
        return
    await send_menu(message)


async def handle_text(message: Any, text: str) -> bool:
    """In add mode every message is an idea (or links). Returns True when consumed."""
    if str(message.chat_id) in _source_waiting:
        _source_waiting.discard(str(message.chat_id))
        await add_sources_and_show(message, text)
        return True
    if not is_waiting(message.chat_id):
        return False
    await add_text(message, text)
    return True


async def handle_callback(query: Any) -> None:
    data = str(query.data or "")[len(CALLBACK_PREFIX):]
    action, _, arg = data.partition(":")
    chat_id = str(query.message.chat_id)
    if action == "add":
        _waiting.add(chat_id)
        await query.answer()
        await query.message.reply_text(
            "➕ Gửi ý tưởng, mỗi tin nhắn một ý: câu chốt, tình huống, chuyện nghe được ngoài đời…\n"
            "Hoặc dán link TikTok / YouTube Shorts / Facebook Reels đang hot để rút tình huống.\n"
            "Bấm ✅ Xong khi gửi xong.",
            reply_markup=_add_mode_markup(),
        )
        return
    if action == "del":
        removed = bank.remove(arg)
        await query.answer("Đã xóa" if removed else "Ý này không còn trong kho")
        await _refresh(query)
        return
    if action == "social":
        await query.answer("🐒 Đang quét video hài khỉ & tách voice…")
        await start_social_harvest(query.message, int(arg) if arg.isdigit() else 3)
        return
    if action == "auto":
        from core import social_harvester

        config = social_harvester.load_auto()
        if arg == "toggle":
            social_harvester.save_auto(enabled=not config["enabled"])
        elif arg == "time":
            times = social_harvester.AUTO_TIMES
            nxt = times[(times.index(config["time"]) + 1) % len(times)] if config["time"] in times else times[0]
            social_harvester.save_auto(time=nxt)
        elif arg == "count":
            counts = social_harvester.AUTO_COUNTS
            nxt = counts[(counts.index(config["count"]) + 1) % len(counts)] if config["count"] in counts else counts[0]
            social_harvester.save_auto(count=nxt)
        await query.answer("Đã lưu")
        await _refresh_sources(query)
        return
    if action == "src":
        await query.answer()
        await send_sources(query.message)
        return
    if action == "srcadd":
        _waiting.discard(chat_id)
        _source_waiting.add(chat_id)
        await query.answer()
        await query.message.reply_text(
            "📡 Gửi tên kênh, từ khóa hoặc link (mỗi dòng / dấu phẩy một nguồn):\n"
            "• Kênh YouTube: yt Kỳ Tuổi Khỉ  (hoặc yt @kytuoikhi)\n"
            "• Kênh TikTok: tt @khihai  (ID sau @ trong link kênh)\n"
            "• Trang Facebook: fb bokhi  (tên trong link facebook.com/bokhi)\n"
            "• Từ khóa: khỉ làm thơ, khỉ sợ vợ → bot tự tìm video trên YouTube\n"
            "• Hoặc dán link kênh / trang bất kỳ",
            disable_web_page_preview=True,
        )
        return
    if action == "srcdel":
        from core import social_harvester

        custom = social_harvester.custom_sources()
        index = int(arg) if arg.isdigit() else -1
        removed = 0 <= index < len(custom) and social_harvester.remove_source(custom[index])
        await query.answer("Đã xóa nguồn" if removed else "Nguồn này không còn")
        await _refresh_sources(query)
        return
    if action == "trend":
        await query.answer("📈 Đang lấy trend…")
        added = await asyncio.to_thread(bank.refill_from_trends, 3)
        note = f"📈 Đã thêm {added} trend." if added else "📈 Không có trend mới hợp kênh (hoặc chưa lấy được Google Trends)."
        await _refresh(query, note)
        return
    if action == "list":
        await query.answer()
        await send_menu(query.message)
        return
    if action == "close":
        cancel(chat_id)
        await query.answer("👌 Đã xong")
        try:
            await query.edit_message_reply_markup(reply_markup=None)
        except BadRequest:
            pass
        return
    await query.answer()
