"""Telegram "🧠 Kho ý tưởng" (/y) — the topics /lich uses, in this order:
✍️ ideas you send → 🔗 situations taken from hot video links → 📈 Google Trends → 📅 weekday theme.

  /y <ý tưởng>          add an idea (a punchline, a situation, anything you heard)
  /y <link TikTok/YT>   transcribe the video, Gemini keeps only the situation, add it
  /y                    show the bank; "➕ Thêm ý" keeps the chat in add mode until ✅ Xong
  /y nguon [kênh]       list / add the 📡 sources 🗓 Lịch đăng scans (yt <tên> · tt @id · fb <trang> · từ khóa)
  /y top                🔥 rank new videos of every source by viral score; 🎬 Tạo video ngay on a card
                        writes the script and queues the video without the draft approval step

Callback data: "kho:<action>[:<arg>]"
"""
from __future__ import annotations

import asyncio
import html
import logging
import os
import re
from typing import Any

from telegram import InlineKeyboardButton, InlineKeyboardMarkup
from telegram.constants import ParseMode
from telegram.error import BadRequest

from core import idea_bank as bank

LOGGER = logging.getLogger("short_video_distributor.idea_bank_bot")
COMMANDS = ["y", "kho", "kho_y_tuong"]
SCAN_COMMANDS = ["quet", "scan"]
KIDS_COMMANDS = ["kids", "thieunhi"]
CALLBACK_PREFIX = "kho:"
LIST_LIMIT = 12
MAX_LINKS = 5
MAX_HARVEST = 5
BEST_TOP = 3
BEST_BUTTON = "🔥 Top content hay nhất → tạo video"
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
    from core import antigravity_bridge as ag

    entries = bank.load()
    pending = bank.unused(entries)
    counts = bank.stats(entries)
    writer_mode = ag.script_writer_mode()
    writer_label = ag.WRITER_LABELS[writer_mode]
    lines = [
        f"🧠 <b>Kho ý tưởng</b> — <b>{counts['total']}</b> ý chưa dùng "
        f"(✍️ {counts['user']} · 🔗 {counts['link']} · 📈 {counts['trend']})",
        f"✍️ Bộ viết kịch bản khi duyệt: <b>{html.escape(writer_label)}</b>",
        "Tới giờ, 🗓 Lịch đăng dùng ý ✍️ bạn tự gõ trước; không có thì quét video hài khỉ mới "
        "từ 📡 nguồn (YouTube/TikTok/Facebook) rồi tách voice rút tình huống.",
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
    from core import antigravity_bridge as ag

    p = CALLBACK_PREFIX
    pending = bank.unused()[:LIST_LIMIT]
    writer_short = "🤖 Antigravity" if ag.script_writer_mode() == ag.WRITER_ANTIGRAVITY else "✨ Gemini API"
    rows: list[list[InlineKeyboardButton]] = []
    delete_buttons = [
        InlineKeyboardButton(f"✖️ {number}", callback_data=f"{p}del:{entry['id']}")
        for number, entry in enumerate(pending, 1)
    ]
    for start in range(0, len(delete_buttons), 6):
        rows.append(delete_buttons[start:start + 6])
    rows += [
        [InlineKeyboardButton(BEST_BUTTON, callback_data=f"{p}best:all")],
        [InlineKeyboardButton(SELF_IDEAS_BUTTON, callback_data=f"{p}selfidea")],
        [
            InlineKeyboardButton(KIDS_IDEAS_BUTTON_VI, callback_data=f"{p}kidsidea:vi"),
            InlineKeyboardButton(KIDS_IDEAS_BUTTON_EN, callback_data=f"{p}kidsidea:en"),
        ],
        [
            InlineKeyboardButton("➕ Thêm ý / dán link", callback_data=f"{p}add"),
            InlineKeyboardButton("🔍 Menu quét FB/TT/YT", callback_data=f"{p}scanmenu"),
        ],
        [
            InlineKeyboardButton(f"✍️ Viết bằng: {writer_short}", callback_data=f"{p}writer"),
            InlineKeyboardButton("📡 Nguồn quét", callback_data=f"{p}src"),
        ],
        [InlineKeyboardButton("✅ Xong", callback_data=f"{p}close")],
    ]
    return InlineKeyboardMarkup(rows)


def sources_text(note: str = "") -> str:
    from core import antigravity_bridge as ag
    from core import social_harvester

    custom = set(social_harvester.custom_sources())
    off = social_harvester.disabled_sources()
    sources = social_harvester.load_sources()
    on_count = sum(1 for s in sources if s not in off)
    lines = [
        "📡 <b>Nguồn quét video hài khỉ</b> — tới giờ 🗓 Lịch đăng (hoặc bấm 🐒 Quét & viết ngay), bot tìm "
        "video mới ở các nguồn <b>đang bật ✅</b>, tách voice rồi "
        f"{'🤖 Antigravity' if ag.script_writer_mode() == ag.WRITER_ANTIGRAVITY else '✨ Gemini'} "
        "rút <i>tình huống</i> (không chép lời gốc) "
        "và viết kịch bản gửi bạn duyệt.",
        "",
        f"<b>Đang bật {on_count}/{len(sources)} nguồn</b> — bấm ✅/⬜ số thứ tự để bật/tắt, ✖️ để xóa nguồn bạn thêm:",
    ]
    for n, source in enumerate(sources, 1):
        mark = "⬜" if source in off else "✅"
        origin = "" if source in custom else " <i>(mặc định)</i>"
        lines.append(f"{mark} {n}. {html.escape(_short(social_harvester.describe_source(source), 80))}{origin}")
    stats = social_harvester.seen_stats()
    total = sum(stats.values())
    if total:
        detail = ", ".join(
            f"{count} {social_harvester.OUTCOME_LABELS.get(outcome, outcome)}"
            for outcome, count in sorted(stats.items(), key=lambda kv: -kv[1])
        )
        lines.append(f"\n🗂 Đã quét <b>{total}</b> video ({detail}) — lần sau <b>không quét lại</b>.")
    lines.append(
        "\n⌨️ Cú pháp:\n"
        "<code>/y nguon yt Kỳ Tuổi Khỉ</code> — kênh YouTube (gõ tên hoặc @id)\n"
        "<code>/y nguon tt @khihai</code> — kênh TikTok (ID sau @)\n"
        "<code>/y nguon fb bokhi</code> — trang Facebook (tên trong link facebook.com/<i>bokhi</i>)\n"
        "<code>/y nguon khỉ làm thơ, khỉ sợ vợ</code> — từ khóa (bot tự tìm video trên YouTube)"
    )
    if note:
        lines.append(f"\n{note}")
    return "\n".join(lines)


def sources_markup() -> InlineKeyboardMarkup:
    from core import social_harvester

    p = CALLBACK_PREFIX
    custom = set(social_harvester.custom_sources())
    off = social_harvester.disabled_sources()
    sources = social_harvester.load_sources()
    rows: list[list[InlineKeyboardButton]] = []
    toggles = [
        InlineKeyboardButton(
            f"{'⬜' if s in off else '✅'} {n}", callback_data=f"{p}srcon:{social_harvester.source_key(s)}"
        )
        for n, s in enumerate(sources, 1)
    ]
    deletes = [
        InlineKeyboardButton(f"✖️ {n}", callback_data=f"{p}srcdel:{social_harvester.source_key(s)}")
        for n, s in enumerate(sources, 1)
        if s in custom
    ]
    for group in (toggles, deletes):
        for start in range(0, len(group), 5):
            rows.append(group[start:start + 5])
    rows += [
        [
            InlineKeyboardButton("➕ Thêm từ khóa / kênh", callback_data=f"{p}srcadd"),
            InlineKeyboardButton("🐒 Quét & viết ngay", callback_data="lich:scan"),
        ],
    ]
    if social_harvester.load_seen():
        rows.append([InlineKeyboardButton("♻️ Quét lại cả video đã quét", callback_data=f"{p}srcseen:ask")])
    rows.append(
        [
            InlineKeyboardButton("🗓 Lịch đăng", callback_data="lich:show"),
            InlineKeyboardButton("✅ Xong", callback_data=f"{p}close"),
        ]
    )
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
    if re.search(r"(^|[\n,])\s*(yt|youtube|tt|tiktok|fb|facebook)\b|https?://|(facebook|fb)\.com/", text, re.IGNORECASE):
        await message.reply_text("⏳ Đang kiểm tra kênh có đọc được video không…")
    note = await asyncio.to_thread(add_sources, text)
    await send_sources(message, note)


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


_PLATFORM_DISPLAY = {
    "facebook": "📘 Facebook",
    "youtube": "▶️ YouTube",
    "tiktok": "🎵 TikTok",
    "all": "🌐 Tất cả (ưu tiên FB → YT → TikTok)",
}


_SCAN_TARGET_ICONS = {"youtube": "▶️", "facebook": "👤", "facebook_page": "📄", "tiktok": "🎵"}


def _scan_post_line() -> str:
    """Where videos made from Quét go — same choices as 🗓 Lịch đăng."""
    from core import publish_schedule as ps

    config = ps.load_config()
    targets = ", ".join(ps.target_label(t) for t in ps.scan_targets(config))
    mode = (
        "🎬 Tạo video ngay → <b>tự đăng</b> lên đó khi video xong"
        if config.get("scan_autopost")
        else "🎬 Tạo video ngay → <b>chỉ gửi video về Tele</b> (bấm 🚀 Đăng MXH để đăng)"
    )
    return f"📤 Nơi đăng: <b>{html.escape(targets)}</b>\n   {mode}"


def _scan_target_rows() -> list[list[InlineKeyboardButton]]:
    from core.facebook import captions as fb_captions
    from core import publish_schedule as ps

    p = CALLBACK_PREFIX
    config = ps.load_config()
    on = set(ps.scan_targets(config))
    names = {"youtube": "YT", "facebook": fb_captions.account_name("personal"),
             "facebook_page": fb_captions.account_name("page"), "tiktok": "TT"}

    def toggle(target: str) -> InlineKeyboardButton:
        mark = "✅" if target in on else "⬜"
        return InlineKeyboardButton(
            f"{_SCAN_TARGET_ICONS[target]} {names[target][:14]}: {mark}", callback_data=f"{p}st:{target}"
        )

    auto = "🤖 Tạo xong: Tự đăng" if config.get("scan_autopost") else "📨 Tạo xong: Chỉ gửi Tele"
    return [
        [toggle("youtube"), toggle("tiktok")],
        [toggle("facebook"), toggle("facebook_page")],
        [InlineKeyboardButton(auto, callback_data=f"{p}sauto")],
    ]


def scan_post_schedule() -> dict[str, Any] | None:
    """The 🚀 Đăng ngay block for "🎬 Tạo video ngay" when Quét auto-posts (None: only send to Tele)."""
    from core import publish_schedule as ps

    config = ps.load_config()
    return ps.now_schedule(ps.scan_targets(config), config) if config.get("scan_autopost") else None


def scan_menu_text(note: str = "") -> str:
    from core import antigravity_bridge as ag
    from core import social_harvester

    fb_n = len(social_harvester.sources_for_platform("facebook"))
    yt_n = len(social_harvester.sources_for_platform("youtube"))
    tt_n = len(social_harvester.sources_for_platform("tiktok"))
    writer_label = ag.WRITER_LABELS[ag.script_writer_mode()]
    lines = [
        "🔍 <b>Quét content hài khỉ hay nhất từ MXH</b>",
        "Ưu tiên: <b>📘 Facebook → ▶️ YouTube → 🎵 TikTok</b> (mặc định quét Facebook trước) → "
        "tách voice → chọn thẻ để tạo prompt qua <b>Antigravity Bridge</b>:",
        "",
        f"• 📘 <b>Facebook</b> (ưu tiên #1): {fb_n} nguồn đang bật",
        f"• ▶️ <b>YouTube</b> (ưu tiên #2): {yt_n} nguồn đang bật",
        f"• 🎵 <b>TikTok</b> (ưu tiên #3): {tt_n} nguồn đang bật",
        "",
        f"✍️ Bộ tạo kịch bản đang chọn: <b>{html.escape(writer_label)}</b>",
        _scan_post_line(),
        "",
        f"<b>{BEST_BUTTON}</b>: quét mọi nguồn, chấm điểm viral (view · like · comment · độ mới) "
        f"rồi đưa ra top {BEST_TOP} — bấm <b>🎬 Tạo video ngay</b> là viết kịch bản và vào hàng đợi Flow luôn.",
    ]
    if note:
        lines += ["", note]
    return "\n".join(lines)


def scan_menu_markup() -> InlineKeyboardMarkup:
    from core import antigravity_bridge as ag

    p = CALLBACK_PREFIX
    writer_short = "🤖 Antigravity" if ag.script_writer_mode() == ag.WRITER_ANTIGRAVITY else "✨ Gemini API"
    return InlineKeyboardMarkup(
        [
            [InlineKeyboardButton(BEST_BUTTON, callback_data=f"{p}best:all")],
            [
                InlineKeyboardButton("📘 Facebook (mặc định)", callback_data=f"{p}scan:facebook"),
                InlineKeyboardButton("▶️ YouTube", callback_data=f"{p}scan:youtube"),
                InlineKeyboardButton("🎵 TikTok", callback_data=f"{p}scan:tiktok"),
            ],
            [InlineKeyboardButton("🌐 Quét tất cả (FB → YT → TikTok)", callback_data=f"{p}scan:all")],
            *_scan_target_rows(),
            [
                InlineKeyboardButton(f"✍️ {writer_short}", callback_data=f"{p}writer_scan"),
                InlineKeyboardButton("📡 Quản lý nguồn", callback_data=f"{p}src"),
            ],
            [
                InlineKeyboardButton("🧠 Kho ý tưởng", callback_data=f"{p}list"),
                InlineKeyboardButton("✅ Đóng", callback_data=f"{p}close"),
            ],
        ]
    )


async def send_scan_menu(message: Any, note: str = "") -> None:
    await message.reply_text(
        scan_menu_text(note), parse_mode=ParseMode.HTML, reply_markup=scan_menu_markup()
    )


async def start_social_harvest(message: Any, limit: int = 3, platform: str = "facebook") -> None:
    from core import social_harvester

    limit = max(1, min(MAX_HARVEST, limit))
    if platform == "facebook" and not social_harvester.sources_for_platform("facebook"):
        platform = "all"  # fallback cleanly to FB → YT → TikTok if no FB page is added yet
    plat_label = _PLATFORM_DISPLAY.get(platform, platform)
    queued = " Đang có lượt khác chạy, sẽ chạy ngay sau." if _link_lock.locked() else ""
    await message.reply_text(
        f"⏳ Đang quét <b>{html.escape(plat_label)}</b> tìm {limit} video hài khỉ hay nhất rồi tách voice… "
        f"(mỗi video khoảng 1–2 phút).{queued}",
        parse_mode=ParseMode.HTML,
    )
    task = asyncio.create_task(_run_social_harvest_job(message, limit, platform))
    _background_tasks.add(task)
    task.add_done_callback(_background_tasks.discard)


SELF_IDEAS_COUNT = 2
SELF_IDEAS_BUTTON = "🎭 Antigravity tự nghĩ ý tưởng"


async def start_self_ideas(message: Any) -> None:
    """🎭 No scan: Antigravity invents fresh comedy ideas (riding VN social trends) and sends the scripts
    as cards — 🎬 Duyệt → Gửi Tele makes the video right away, 🚀 Duyệt → Đăng MXH also posts it."""
    status = await message.reply_text(
        f"🎭 🤖 Antigravity đang tự nghĩ {SELF_IDEAS_COUNT} ý tưởng hài bắt trend MXH và viết kịch bản… "
        "(khoảng 1–4 phút)"
    )
    task = asyncio.create_task(_run_self_ideas(message.get_bot(), status))
    _background_tasks.add(task)
    task.add_done_callback(_background_tasks.discard)


async def _run_self_ideas(bot: Any, status: Any) -> None:
    import time

    from core import antigravity_bridge as ag
    from core.gemini.idea_generator import generate_skill_ideas
    from core.tele.approval_bot import send_draft_ideas

    topic = bank.self_topic(count=SELF_IDEAS_COUNT)["topic"]
    ideas: list[dict[str, Any]] = []
    writer, note = "🤖 Antigravity", ""
    try:
        if ag.is_bridge_configured():
            try:
                ideas = await asyncio.to_thread(
                    ag.generate_ideas_with_antigravity, topic, SELF_IDEAS_COUNT, f"self_{int(time.time())}"
                )
            except Exception as exc:  # noqa: BLE001
                LOGGER.warning("Antigravity chưa tự nghĩ được ý tưởng (%s) — dùng Gemini.", exc)
                note = f"\n⚠️ Antigravity lỗi ({html.escape(str(exc)[:150])}) → đã dùng ✨ Gemini."
        else:
            note = "\n⚠️ Antigravity chưa kết nối → đã dùng ✨ Gemini."
        if not ideas:
            writer = "✨ Gemini"
            ideas = await asyncio.to_thread(generate_skill_ideas, topic, SELF_IDEAS_COUNT)
        await send_draft_ideas(ideas, bot=bot)
    except Exception as exc:  # noqa: BLE001
        LOGGER.exception("Tự nghĩ ý tưởng thất bại.")
        await _edit_status(status, f"❌ Chưa nghĩ được ý tưởng: {html.escape(str(exc)[:300])}")
        return
    await _edit_status(
        status,
        f"✅ {writer} đã nghĩ <b>{len(ideas)}</b> ý tưởng (kèm kịch bản + prompt thô) ở dưới.{note}\n"
        "Thấy hay bấm <b>🎬 Duyệt → Gửi Tele</b> để tạo video ngay, hoặc <b>🚀 Duyệt → Đăng MXH</b> "
        "để tạo xong đăng luôn.",
    )


KIDS_IDEAS_COUNT = 2
KIDS_IDEAS_BUTTON_VI = "🧒 Thiếu nhi 🇻🇳 (@baby)"
KIDS_IDEAS_BUTTON_EN = "🧒 Kids 🇬🇧 English (@baby)"


def kids_menu_text() -> str:
    """🧒 Menu "Video thiếu nhi": which Flow accounts have the kids project, which 🗓 slots make kids videos."""
    from core import kids
    from core import publish_schedule as ps

    try:
        from core.flow_runner import list_flow_profiles

        profiles = list_flow_profiles()
        ready = [p.name for p in profiles if p.kids_project_url]
        project_line = (
            f"🎬 Project Flow thiếu nhi: <b>{len(ready)}/{len(profiles)}</b> tài khoản đã lưu"
            + (f" ({html.escape(', '.join(ready))})" if ready else "")
            + ("" if ready else " — chạy <code>python scripts/save_flow_auth.py --profile a --kids "
               "--project-url &lt;link project&gt;</code> trên máy chủ")
        )
    except Exception:  # noqa: BLE001
        project_line = "🎬 Project Flow thiếu nhi: chưa đọc được cấu hình tài khoản Flow"
    with ps.lane(ps.LANE_KIDS):  # 🧒 Lịch thiếu nhi has its own config
        config = ps.load_config()
    slots = config.get("slots", [])
    return "\n".join([
        f"🧒 <b>Video thiếu nhi</b> — nhân vật <b>{html.escape(kids.baby_tag())}</b>, "
        "🤖 Antigravity tự nghĩ nội dung (bé học thói quen tốt / bé kể cổ tích), chỉ tạo bằng Google Flow.",
        project_line,
        "🧒 Lịch thiếu nhi: "
        + (f"<b>{', '.join(slots)}</b> · {ps.KIDS_LANGUAGE_LABELS[ps.kids_language(config)]}"
           + (" (🟢 đang BẬT)" if config.get("enabled") else " (⚪ đang TẮT)")
           if slots else "<b>chưa có giờ đăng</b> — bấm 🗓 Lịch thiếu nhi → ➕ Thêm giờ"),
        f"📚 Đã làm <b>{len(kids.load_history())}</b> video (không lặp lại chủ đề cũ).",
        "",
        "Chọn ngôn ngữ để Antigravity nghĩ ngay 2 kịch bản, hoặc gõ <code>/kids en brush teeth</code> "
        "để tự chọn chủ đề. Đăng lên YouTube tự bật <i>Made for kids</i>.",
    ])


def kids_menu_markup() -> InlineKeyboardMarkup:
    p = CALLBACK_PREFIX
    return InlineKeyboardMarkup([
        [
            InlineKeyboardButton("🇻🇳 Tự nghĩ — Tiếng Việt", callback_data=f"{p}kidsidea:vi"),
            InlineKeyboardButton("🇬🇧 Tự nghĩ — English", callback_data=f"{p}kidsidea:en"),
        ],
        [InlineKeyboardButton("🗓 Lịch thiếu nhi", callback_data="lichk:show")],
    ])


async def send_kids_menu(message: Any) -> None:
    await message.reply_text(kids_menu_text(), parse_mode=ParseMode.HTML, reply_markup=kids_menu_markup(),
                             disable_web_page_preview=True)


def parse_kids_args(args: list[str]) -> tuple[str, str]:
    """/kids [en|vi] [chủ đề] → (language, topic)."""
    from core import kids

    words = [w for w in args if w.strip()]
    if words and words[0].lower() in {"en", "eng", "english", "vi", "vn", "viet"}:
        return kids.normalize_language(words[0]), " ".join(words[1:]).strip()
    return kids.LANG_VI, " ".join(words).strip()


async def start_kids_ideas(message: Any, topic: str = "", language: str = "vi") -> None:
    """🧒 Antigravity invents kids scripts with @baby (skills/video-kids-baby-creator/SKILL.md) and sends
    them as cards — same 🎬 Duyệt → Gửi Tele / 🚀 Duyệt → Đăng MXH buttons as the comedy scripts.
    Made with Google Flow only (no Gemini API key)."""
    from core import kids

    language = kids.normalize_language(language)
    status = await message.reply_text(
        f"🧒 🤖 Antigravity đang tự nghĩ {KIDS_IDEAS_COUNT} video thiếu nhi với @baby "
        f"({kids.LANGUAGE_LABELS[language]}; bé học thói quen tốt / bé kể cổ tích) và viết kịch bản… "
        "(khoảng 1–5 phút)"
    )
    task = asyncio.create_task(_run_kids_ideas(message.get_bot(), status, topic, language))
    _background_tasks.add(task)
    task.add_done_callback(_background_tasks.discard)


async def _run_kids_ideas(bot: Any, status: Any, topic: str = "", language: str = "vi") -> None:
    import time

    from core import antigravity_bridge as ag
    from core.tele.approval_bot import send_draft_ideas

    if not ag.is_bridge_configured():
        await _edit_status(
            status,
            "❌ Antigravity chưa kết nối — video thiếu nhi chỉ viết bằng Antigravity. "
            "Mở Antigravity IDE trên máy chủ rồi thử lại.",
        )
        return
    try:
        ideas = await asyncio.to_thread(
            ag.generate_kids_ideas_with_antigravity, KIDS_IDEAS_COUNT, f"kids_{int(time.time())}", topic,
            language=language,
        )
        await send_draft_ideas(ideas, bot=bot)
    except Exception as exc:  # noqa: BLE001
        LOGGER.exception("Antigravity chưa nghĩ được video thiếu nhi.")
        await _edit_status(status, f"❌ Chưa nghĩ được video thiếu nhi: {html.escape(str(exc)[:300])}")
        return
    await _edit_status(
        status,
        f"✅ 🤖 Antigravity đã nghĩ <b>{len(ideas)}</b> video thiếu nhi (@baby) ở dưới.\n"
        "Bấm <b>🎬 Duyệt → Gửi Tele</b> để tạo video, hoặc <b>🚀 Duyệt → Đăng MXH</b> để tạo xong đăng luôn "
        "(chỉ tạo bằng Google Flow; YouTube tự đánh dấu <i>Made for kids</i>, không ghép outro khỉ, "
        "không chèn meme).",
    )


async def _edit_status(status: Any, text: str) -> None:
    try:
        await status.edit_text(text, parse_mode=ParseMode.HTML)
    except BadRequest:
        pass


async def start_best_content(message: Any, platform: str = "all", top_n: int = BEST_TOP) -> None:
    """🔥 Scan every active source, rank by viral score and send the top cards (🎬 Tạo video ngay)."""
    plat_label = _PLATFORM_DISPLAY.get(platform, platform)
    queued = " Đang có lượt quét khác chạy, sẽ chạy ngay sau." if _link_lock.locked() else ""
    await message.reply_text(
        f"🔥 Đang quét <b>{html.escape(plat_label)}</b>, chấm điểm viral (view · like · comment · độ mới) "
        f"để tìm top {top_n} content hay nhất rồi tách voice… (khoảng 3–6 phút).{queued}",
        parse_mode=ParseMode.HTML,
    )
    task = asyncio.create_task(_run_best_content_job(message, platform, top_n))
    _background_tasks.add(task)
    task.add_done_callback(_background_tasks.discard)


async def _run_best_content_job(message: Any, platform: str = "all", top_n: int = BEST_TOP) -> None:
    from core import antigravity_bridge as ag
    from core import social_harvester

    skip_gemini = ag.script_writer_mode() == ag.WRITER_ANTIGRAVITY
    async with _link_lock:
        try:
            entries = await asyncio.to_thread(
                social_harvester.find_best_content, top_n, platform, social_harvester.BEST_POOL, skip_gemini,
            )
        except Exception as exc:  # noqa: BLE001
            LOGGER.exception("Tìm top content hay nhất thất bại.")
            await _safe_reply(message, f"❌ Tìm top content thất bại: {html.escape(str(exc)[:300])}",
                              reply_markup=scan_menu_markup())
            return
    if not entries:
        await _safe_reply(
            message,
            "🐒 Không còn video hài khỉ mới nào để xếp hạng (đã quét hết hoặc đã có trong kho). "
            "Thêm 📡 nguồn mới, hoặc ♻️ xóa lịch sử quét trong 📡 Nguồn quét.",
            reply_markup=scan_menu_markup(),
        )
        return
    await _safe_reply(
        message,
        f"🔥 <b>Top {len(entries)} content hay nhất vừa quét</b> (xếp theo điểm viral). "
        "Bấm <b>🎬 Tạo video ngay</b> để viết kịch bản và đưa thẳng vào hàng đợi Flow.",
    )
    for rank, entry in enumerate(entries, start=1):
        await _safe_reply(
            message, _harvest_entry_text(entry, rank=rank)[:3900], reply_markup=_best_entry_markup(entry["id"]),
        )
        await asyncio.sleep(0.25)


async def _safe_reply(message: Any, text: str, reply_markup: Any = None) -> None:
    try:
        await message.reply_text(
            text[:3900], parse_mode=ParseMode.HTML, disable_web_page_preview=True, reply_markup=reply_markup,
        )
    except Exception:  # noqa: BLE001
        LOGGER.exception("Không gửi được tin nhắn quét content lên Telegram.")


def _best_entry_markup(entry_id: str) -> InlineKeyboardMarkup:
    p = CALLBACK_PREFIX
    return InlineKeyboardMarkup(
        [
            [InlineKeyboardButton("🎬 Tạo video ngay", callback_data=f"{p}make:{entry_id}")],
            [
                InlineKeyboardButton("✍️ Xem kịch bản trước", callback_data=f"{p}gen:{entry_id}"),
                InlineKeyboardButton("❌ Bỏ qua", callback_data=f"{p}skip:{entry_id}"),
            ],
        ]
    )


def _format_count(value: int) -> str:
    if value >= 1_000_000:
        return f"{value / 1_000_000:.1f}M".replace(".0M", "M")
    if value >= 1_000:
        return f"{value / 1_000:.1f}K".replace(".0K", "K")
    return str(value)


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


def _harvest_entry_text(entry: dict[str, Any], rank: int = 0) -> str:
    meta = entry.get("meta") if isinstance(entry.get("meta"), dict) else {}
    title = str(meta.get("title") or "Video hài khỉ").strip()
    platform = str(meta.get("platform") or "social").strip()
    url = str(meta.get("url") or "").strip()
    views = int(meta.get("views") or 0)
    score = float(meta.get("viral_score") or 0)
    rank_tag = f"🏆 #{rank} Hay nhất · " if rank == 1 else (f"#{rank} · " if rank else "")
    lines = [
        f"🐒 <b>{rank_tag}Ý tưởng từ {_PLATFORM_DISPLAY.get(platform, platform)}</b>",
        f"📹 <b>{html.escape(_short(title, 90))}</b>"
        + (f" · 👁 {views:,} view" if views > 0 and not score else ""),
    ]
    if score:
        stats = [f"🔥 <b>{score:g}/100</b> điểm viral"]
        if views:
            stats.append(f"👁 {_format_count(views)}")
        if int(meta.get("likes") or 0):
            stats.append(f"❤️ {_format_count(int(meta['likes']))}")
        if int(meta.get("comments") or 0):
            stats.append(f"💬 {_format_count(int(meta['comments']))}")
        if meta.get("age_days") is not None:
            days = int(float(meta["age_days"]))
            stats.append("🕒 hôm nay" if days < 1 else f"🕒 {days} ngày trước")
        lines.append(" · ".join(stats))
    if url:
        lines.append(f"🔗 {html.escape(url)}")
    lines += [
        "",
        f"💡 <b>Nội dung / Tình huống:</b>\n<i>{html.escape(_short(entry['text'], 500))}</i>",
        "",
        "Bấm <b>🎬 Tạo video ngay</b> (viết kịch bản → hàng đợi Flow luôn) hoặc <b>✍️ Xem kịch bản trước</b>."
        if score
        else "Bấm <b>✅ Duyệt</b> để gửi tạo kịch bản 3 cảnh, hoặc <b>❌ Bỏ qua</b>.",
    ]
    return "\n".join(lines)


def _harvest_entry_markup(entry_id: str) -> InlineKeyboardMarkup:
    from core import antigravity_bridge as ag

    p = CALLBACK_PREFIX
    is_ag = ag.script_writer_mode() == ag.WRITER_ANTIGRAVITY
    approve_label = "✅ Duyệt → 🤖 Antigravity viết" if is_ag else "✅ Duyệt → ✨ Gemini viết"
    return InlineKeyboardMarkup(
        [
            [
                InlineKeyboardButton(approve_label, callback_data=f"{p}gen:{entry_id}"),
                InlineKeyboardButton("❌ Bỏ qua", callback_data=f"{p}skip:{entry_id}"),
            ]
        ]
    )


async def _run_social_harvest_job(message: Any, limit: int = 3, platform: str = "all") -> None:
    from core import antigravity_bridge as ag
    from core import social_harvester

    entries: list[dict[str, Any]] = []
    error_text = ""
    skip_gemini = ag.script_writer_mode() == ag.WRITER_ANTIGRAVITY
    async with _link_lock:
        try:
            entries = await asyncio.to_thread(
                social_harvester.harvest_ideas_from_social,
                limit,
                None,
                None,
                None,
                platform,
                skip_gemini,
            )
        except Exception as exc:  # noqa: BLE001
            LOGGER.exception("Quét ý tưởng hài khỉ từ MXH thất bại.")
            error_text = f"❌ Quét ý tưởng hài khỉ thất bại: {html.escape(str(exc)[:300])}"
    if error_text:
        try:
            await message.reply_text(
                error_text[:3900], parse_mode=ParseMode.HTML, disable_web_page_preview=True,
                reply_markup=_add_mode_markup(),
            )
        except Exception:  # noqa: BLE001
            LOGGER.exception("Không gửi được thông báo lỗi quét hài khỉ lên Telegram.")
        return
    if not entries:
        plat_label = _PLATFORM_DISPLAY.get(platform, platform)
        try:
            await message.reply_text(
                f"🐒 Chưa tìm thấy video hài khỉ mới nào ở <b>{html.escape(plat_label)}</b> "
                "(hoặc chưa thêm nguồn cho nền tảng này trong 📡 Nguồn quét).",
                parse_mode=ParseMode.HTML, disable_web_page_preview=True,
                reply_markup=scan_menu_markup(),
            )
        except Exception:  # noqa: BLE001
            LOGGER.exception("Không gửi được kết quả quét hài khỉ lên Telegram.")
        return
    for rank, entry in enumerate(entries, start=1):
        try:
            await message.reply_text(
                _harvest_entry_text(entry, rank=rank)[:3900],
                parse_mode=ParseMode.HTML,
                disable_web_page_preview=True,
                reply_markup=_harvest_entry_markup(entry["id"]),
            )
        except Exception:  # noqa: BLE001
            LOGGER.exception("Không gửi được thẻ duyệt ý tưởng hài khỉ lên Telegram.")
        await asyncio.sleep(0.25)


async def _watch_antigravity_output(
    bot: Any, out_file: Any, idea_text: str, timeout_seconds: int = 240, auto_produce: bool = False,
    schedule: dict[str, Any] | None = None,
) -> None:
    """Poll for Antigravity's JSON output file (zero terminal commands on IDE) and send draft to Telegram."""
    from pathlib import Path

    from core import antigravity_bridge as ag
    from core.config import get_setting
    from core.tele.approval_bot import send_draft_ideas

    target = Path(out_file)
    deadline = asyncio.get_running_loop().time() + timeout_seconds
    while asyncio.get_running_loop().time() < deadline:
        await asyncio.sleep(2.0)
        try:
            ideas = await asyncio.to_thread(ag.consume_output_file, target)
        except Exception as exc:  # noqa: BLE001
            LOGGER.warning("File JSON từ Antigravity (%s) chưa hợp lệ: %s", target.name, exc)
            continue
        if ideas:
            LOGGER.info("Đã nhận %d kịch bản từ Antigravity (%s); đang gửi lên Telegram.", len(ideas), target.name)
            await send_draft_ideas(ideas, bot=bot, auto_produce=auto_produce, schedule=schedule)
            return
    LOGGER.warning("Hết thời gian chờ Antigravity ghi file %s cho ý tưởng '%s'.", target.name, idea_text[:60])
    if bot is not None:
        try:
            await bot.send_message(
                chat_id=get_setting("TELEGRAM_CHAT_ID"),
                text=(
                    f"⚠️ Đã quá {timeout_seconds // 60} phút chưa thấy Antigravity ghi file "
                    f"<code>{html.escape(target.name)}</code>. Kiểm tra cửa sổ Antigravity trên máy chủ."
                ),
                parse_mode=ParseMode.HTML,
            )
        except Exception:
            pass


async def _generate_script_from_bank_entry(query: Any, entry_id: str, make_now: bool = False) -> None:
    """User approved a scanned idea → send to Antigravity (0 API key) or Gemini API to write the 3-scene script.

    make_now (🎬 Tạo video ngay): the script skips the draft approval and goes straight into the
    video queue; the finished video comes back on Telegram.
    """
    from core import antigravity_bridge as ag

    entry = next((e for e in bank.load() if e.get("id") == entry_id), None)
    if entry is None:
        await query.answer("Ý tưởng này không còn trong kho.", show_alert=True)
        return

    meta = entry.get("meta") if isinstance(entry.get("meta"), dict) else {}
    retry_markup = _best_entry_markup(entry_id) if make_now else _harvest_entry_markup(entry_id)
    post_schedule = scan_post_schedule() if make_now else None
    if post_schedule:
        from core import publish_schedule as ps

        where = ", ".join(ps.target_label(t) for t in ps.schedule_targets(post_schedule))
        next_step = f"kịch bản 3 cảnh sẽ tự vào hàng đợi tạo video, xong video tự đăng lên {where}."
    elif make_now:
        next_step = "kịch bản 3 cảnh sẽ tự vào hàng đợi tạo video, xong video bot gửi về Telegram."
    else:
        next_step = "bot sẽ gửi kịch bản 3 cảnh về Telegram để bạn duyệt."
    if ag.script_writer_mode() == ag.WRITER_ANTIGRAVITY:
        await query.answer("🤖 Đang gửi sang Antigravity viết kịch bản…")
        try:
            res = await asyncio.to_thread(
                ag.dispatch_script_to_antigravity,
                entry["text"],
                entry_id,
                str(meta.get("title") or ""),
                str(meta.get("url") or ""),
            )
        except Exception as exc:  # noqa: BLE001
            LOGGER.warning("Không gửi được ý tưởng %s sang Antigravity: %s", entry_id, exc)
            try:
                await query.edit_message_text(
                    f"❌ <b>Chưa gửi được sang Antigravity:</b> {html.escape(str(exc)[:300])}\n\n"
                    f"<i>{html.escape(_short(entry['text'], 260))}</i>\n"
                    "Bạn có thể mở Antigravity trên máy này hoặc đổi bộ viết sang ✨ Gemini API trong /y.",
                    parse_mode=ParseMode.HTML,
                    reply_markup=retry_markup,
                )
            except BadRequest:
                pass
            return
        bank.mark_used(entry_id, "antigravity_approved")
        conv_short = str(res.get("conversation_id") or "")[:8]
        out_file_raw = str(res.get("output_file") or "")
        if out_file_raw:
            from pathlib import Path

            watcher = asyncio.create_task(
                _watch_antigravity_output(
                    query.get_bot(), Path(out_file_raw), entry["text"], auto_produce=make_now,
                    schedule=post_schedule,
                )
            )
            _background_tasks.add(watcher)
            watcher.add_done_callback(_background_tasks.discard)
        try:
            await query.edit_message_text(
                f"🤖 <b>Đã gửi sang Antigravity viết kịch bản (0 Gemini API key)!</b>"
                + (f" (phiên <code>{html.escape(conv_short)}</code>)" if conv_short else "")
                + f"\n<i>{html.escape(_short(entry['text'], 260))}</i>\n\n"
                f"⏳ Đợi ~20–40 giây, bot tự đọc file JSON (không cần bấm Allow trên IDE) — {next_step}",
                parse_mode=ParseMode.HTML,
                disable_web_page_preview=True,
            )
        except BadRequest:
            pass
        return

    from core.gemini.idea_generator import generate_skill_ideas
    from core.tele.approval_bot import send_draft_ideas

    await query.answer("⏳ Đang gửi Gemini viết kịch bản…")
    try:
        await query.edit_message_text(
            f"⏳ <b>Đã duyệt ý tưởng</b> — đang gửi Gemini viết kịch bản 3 cảnh…\n\n"
            f"<i>{html.escape(_short(entry['text'], 300))}</i>",
            parse_mode=ParseMode.HTML,
            disable_web_page_preview=True,
        )
    except BadRequest:
        pass
    try:
        ideas = await asyncio.to_thread(generate_skill_ideas, entry["text"], 1)
    except Exception as exc:  # noqa: BLE001
        LOGGER.exception("Gemini không viết được kịch bản từ ý tưởng %s.", entry_id)
        try:
            await query.edit_message_text(
                f"❌ <b>Gemini viết kịch bản thất bại:</b> {html.escape(str(exc)[:300])}\n\n"
                f"<i>{html.escape(_short(entry['text'], 260))}</i>",
                parse_mode=ParseMode.HTML,
                reply_markup=retry_markup,
            )
        except BadRequest:
            pass
        return
    for idea in ideas:
        if isinstance(idea, dict):
            idea.setdefault("auto_meme", True)
    bank.mark_used(entry_id, "make_now" if make_now else "telegram_approved")
    try:
        await query.edit_message_text(
            (
                "🎬 <b>Đã viết xong kịch bản bằng Gemini và đưa vào hàng đợi tạo video!</b>\n"
                if make_now
                else "✅ <b>Đã duyệt &amp; tạo xong kịch bản bằng Gemini!</b>\n"
            )
            + f"<i>{html.escape(_short(entry['text'], 260))}</i>",
            parse_mode=ParseMode.HTML,
            disable_web_page_preview=True,
        )
    except BadRequest:
        pass
    await send_draft_ideas(ideas, bot=query.get_bot(), auto_produce=make_now, schedule=post_schedule)


# ---------------------------------------------------------------- entry points

async def handle_command(message: Any, args: list[str]) -> None:
    """/y [ý tưởng | link | nguon <url> | top] — with text: add it; without: show the bank."""
    if args and args[0].lower() in {"top", "hot", "best", "hay"}:
        await start_best_content(message)
        return
    if args and args[0].lower() in {"quet", "quét", "scan"}:
        limit = int(args[1]) if len(args) >= 2 and args[1].isdigit() else 3
        await start_social_harvest(message, limit)
        return
    if args and args[0].lower() in {"nguon", "nguồn", "source"}:
        rest = " ".join(args[1:]).strip()
        if rest:
            await add_sources_and_show(message, rest)
        else:
            await send_sources(message)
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
    if action == "selfidea":
        await query.answer("🎭 Antigravity đang nghĩ…")
        await start_self_ideas(query.message)
        return
    if action == "kidsidea":
        await query.answer("🧒 Antigravity đang nghĩ video thiếu nhi…")
        await start_kids_ideas(query.message, language=arg or "vi")
        return
    if action == "scanmenu":
        await query.answer()
        try:
            await query.edit_message_text(
                scan_menu_text(), parse_mode=ParseMode.HTML, reply_markup=scan_menu_markup()
            )
        except BadRequest as exc:
            if "not modified" not in str(exc).lower():
                raise
        return
    if action == "scan":
        plat = arg if arg in {"facebook", "tiktok", "youtube", "all"} else "all"
        await query.answer(f"🔍 Đang quét {_PLATFORM_DISPLAY.get(plat, plat)}…")
        await start_social_harvest(query.message, 3, platform=plat)
        return
    if action in {"st", "sauto"}:
        from core import publish_schedule as ps

        config = ps.load_config()
        if action == "sauto":
            ps.update_config(scan_autopost=not config.get("scan_autopost"))
            await query.answer("Đã đổi")
        else:
            targets = ps.scan_targets(config)
            if arg not in ps.TARGETS:
                await query.answer()
                return
            if arg in targets and len(targets) == 1:
                await query.answer("Phải giữ ít nhất 1 nơi đăng.", show_alert=True)
                return
            new = [t for t in ps.TARGETS if (t in targets) != (t == arg)]
            ps.update_config(scan_targets=new)
            await query.answer("Đã lưu nơi đăng")
        try:
            await query.edit_message_text(
                scan_menu_text(), parse_mode=ParseMode.HTML, reply_markup=scan_menu_markup()
            )
        except BadRequest as exc:
            if "not modified" not in str(exc).lower():
                raise
        return
    if action == "writer_scan":
        from core import antigravity_bridge as ag

        new_mode = ag.toggle_script_writer_mode()
        label = ag.WRITER_LABELS[new_mode]
        await query.answer(f"Đã đổi sang {label}")
        try:
            await query.edit_message_text(
                scan_menu_text(f"✍️ Đã chuyển sang <b>{html.escape(label)}</b>."),
                parse_mode=ParseMode.HTML,
                reply_markup=scan_menu_markup(),
            )
        except BadRequest as exc:
            if "not modified" not in str(exc).lower():
                raise
        return
    if action == "writer":
        from core import antigravity_bridge as ag

        new_mode = ag.toggle_script_writer_mode()
        label = ag.WRITER_LABELS[new_mode]
        await query.answer(f"Đã đổi sang {label}")
        note = f"✍️ Đã chuyển bộ viết kịch bản sang <b>{html.escape(label)}</b>."
        if new_mode == ag.WRITER_ANTIGRAVITY and not ag.is_bridge_configured():
            note += "\n⚠️ Chưa thấy thông tin kết nối Antigravity (storage/antigravity_bridge.json)."
        await _refresh(query, note)
        return
    if action == "social":
        await query.answer("🐒 Đang quét video hài khỉ & tách voice…")
        await start_social_harvest(query.message, int(arg) if arg.isdigit() else 3)
        return
    if action == "gen":
        await _generate_script_from_bank_entry(query, arg)
        return
    if action == "make":
        await _generate_script_from_bank_entry(query, arg, make_now=True)
        return
    if action == "best":
        plat = arg if arg in {"facebook", "tiktok", "youtube"} else "all"
        await query.answer("🔥 Đang tìm top content hay nhất…")
        await start_best_content(query.message, plat)
        return
    if action == "skip":
        bank.remove(arg)
        await query.answer("Đã bỏ qua")
        try:
            await query.edit_message_text("🗑 <i>Đã bỏ qua ý tưởng này.</i>", parse_mode=ParseMode.HTML)
        except BadRequest:
            pass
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
        if arg.isdigit():  # buttons of older menus carried the position
            index = int(arg)
            source = custom[index] if 0 <= index < len(custom) else None
        else:
            source = social_harvester.find_source(arg)
        removed = bool(source) and source in custom and social_harvester.remove_source(source)
        if removed:
            social_harvester.set_source_enabled(source, True)  # forget its on/off state too
        await query.answer("Đã xóa nguồn" if removed else "Nguồn này không còn")
        await _refresh_sources(query)
        return
    if action == "srcon":
        from core import social_harvester

        source = social_harvester.find_source(arg)
        if source is None:
            await query.answer("Nguồn này không còn")
            await _refresh_sources(query)
            return
        turn_on = source in social_harvester.disabled_sources()
        if not turn_on and len(social_harvester.active_sources()) <= 1:
            await query.answer("Phải bật ít nhất 1 nguồn để quét.", show_alert=True)
            return
        social_harvester.set_source_enabled(source, turn_on)
        await query.answer(("✅ Bật: " if turn_on else "⬜ Tắt: ") + social_harvester.describe_source(source)[:150])
        await _refresh_sources(query)
        return
    if action == "srcseen":
        from core import social_harvester

        if arg == "ask":
            await query.answer()
            await query.message.reply_text(
                f"♻️ Xóa lịch sử {len(social_harvester.load_seen())} video đã quét? Lần quét sau bot sẽ xét lại "
                "cả những video từng bị loại (không hài / lỗi). Ý đã có trong 🧠 kho vẫn không bị lấy trùng.",
                reply_markup=InlineKeyboardMarkup([[
                    InlineKeyboardButton("✅ Xóa lịch sử", callback_data=f"{CALLBACK_PREFIX}srcseen:yes"),
                    InlineKeyboardButton("⬅️ Thôi", callback_data=f"{CALLBACK_PREFIX}srcseen:no"),
                ]]),
            )
            return
        if arg == "yes":
            count = social_harvester.clear_seen()
            await query.answer(f"Đã xóa lịch sử {count} video")
            await query.edit_message_text(f"♻️ Đã xóa lịch sử {count} video đã quét.")
            return
        await query.answer("Giữ nguyên")
        try:
            await query.edit_message_reply_markup(reply_markup=None)
        except BadRequest:
            pass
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
