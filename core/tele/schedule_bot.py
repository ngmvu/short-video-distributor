"""Telegram "🗓 Lịch khỉ & người" (/lich) and "🧒 Lịch thiếu nhi" (/lich_kids) — daily auto-publish slots.

Two separate schedules (core.publish_schedule lanes): callbacks "lich:…" act on the comedy lane
(each slot 🗣️ khỉ + người or 🐒 chỉ khỉ), "lichk:…" on the kids lane (@baby, Antigravity, Flow only).

Config view: on/off, post times (➕ add by typing "11:30 19:00", tap a time to remove), how long
before the slot Gemini writes ideas, ideas per slot, optional topic, remove logo ✦.

tick(bot) runs every minute in the bot process: when a slot's generation time comes, Gemini writes
ideas with the active SKILL (/skill) and each is sent with "🗓 Duyệt → đăng HH:MM". Approving queues it for Flow;
after rendering, main._publish_scheduled_item uploads it to YouTube for that slot. If nothing is
approved within auto_approve_minutes, tick approves the idea with the best Gemini viral_score.

Callback data: "lich:<action>[:<arg>]"
"""
from __future__ import annotations

import asyncio
import html
import logging
import uuid
from datetime import datetime
from typing import Any

from telegram import InlineKeyboardButton, InlineKeyboardMarkup
from telegram.constants import ParseMode
from telegram.error import BadRequest

from core import idea_bank
from core import publish_schedule as ps
from core.storage import append_pending_draft, enqueue_draft_with_options

LOGGER = logging.getLogger("short_video_distributor.schedule_bot")
COMMANDS = ["lich", "lich_dang", "schedule"]
CALLBACK_PREFIX = "lich:"
KIDS_PREFIX = "lichk:"
KIDS_COMMANDS = ["lich_kids", "lichkids", "lich_thieunhi"]
_waiting: dict[str, str] = {}  # chat_id -> "slots" | "topic"
_running: set[str] = set()  # publish keys being generated (double-tap / double-tick guard)
_background_tasks: set[asyncio.Task[None]] = set()
GENERATE_ATTEMPTS = 3  # Gemini 503/504 overloads usually clear within minutes
RETRY_DELAY_SECONDS = 600


def _p() -> str:
    """Callback prefix of the active lane."""
    return KIDS_PREFIX if ps.is_kids_lane() else CALLBACK_PREFIX


def _auto_label(minutes: Any) -> str:
    minutes = int(minutes or 0)
    if minutes <= 0:
        return "Tắt"
    return f"{minutes // 60} tiếng" if minutes % 60 == 0 else f"{minutes} phút"


def _key(publish_at: datetime) -> str:
    return publish_at.strftime("%Y%m%d%H%M")


def _from_key(key: str) -> datetime:
    return datetime.strptime(key, "%Y%m%d%H%M")


def is_waiting(chat_id: str | int) -> bool:
    return str(chat_id) in _waiting


def cancel(chat_id: str | int) -> None:
    _waiting.pop(str(chat_id), None)


# ---------------------------------------------------------------- config view

def _platform_line(config: dict[str, Any], platform: str) -> str:
    from core.facebook import captions as fb_captions

    icon = {"youtube": "▶️", "facebook": "📘", "tiktok": "🎵"}[platform]
    name = {
        "youtube": "YouTube (API, hẹn đúng giờ)",
        "facebook": "Facebook Reels",
        "tiktok": "TikTok (Chrome tự đăng — đăng nhập 1 lần: scripts/tiktok_login.py)",
    }[platform]
    if not ps.platform_enabled(config, platform):
        return f"{icon} {name}: <b>Tắt</b>"
    outro = "có outro mời đăng ký" if ps.platform_outro(config, platform) else "không outro"
    line = f"{icon} {name}: <b>Bật</b> · {outro}"
    if platform != "facebook":
        return f"{line} · ⏰ {ps.offset_label(ps.post_offset(config, platform))}"
    accounts = ps.facebook_accounts(config)
    for account, target, how in (
        ("personal", "facebook", "gửi Tele để bạn tự đăng"),
        ("page", "facebook_page", "Graph API · video hook-first + caption &amp; hashtag riêng"),
    ):
        state = (
            f"<b>Bật</b> · {how} · ⏰ {ps.offset_label(ps.post_offset(config, target))}"
            if account in accounts else "<b>Tắt</b>"
        )
        line += f"\n   {html.escape(fb_captions.account_label(account))}: {state}"
    return line


def _offset_short(minutes: int) -> str:
    if minutes <= 0:
        return "đúng giờ"
    hours, rest = divmod(minutes, 60)
    return f"+{rest}'" if not hours else f"+{hours}h" + (f"{rest:02d}" if rest else "")


_TARGET_ICONS = {"youtube": "▶️", "facebook": "👤", "facebook_page": "📄", "tiktok": "🎵"}


def _meme_line(config: dict[str, Any]) -> str:
    from core import meme_library

    count = len(meme_library.list_memes())
    return (
        f"🎭 Meme chèn sau đoạn cười nhất: <b>{html.escape(meme_library.choice_label(ps.meme_choice(config)))}</b>"
        f" · kho có {count} meme" + ("" if count else " (bấm 🎭 Kho meme để thêm)")
    )


def writer_label() -> str:
    """Who writes the scripts right now: 🤖 Antigravity (/y → bộ viết) or ✨ Gemini (also the fallback)."""
    from core import antigravity_bridge as ag

    if ag.script_writer_mode() != ag.WRITER_ANTIGRAVITY:
        return "✨ Gemini"
    return "🤖 Antigravity" if ag.is_bridge_configured() else "✨ Gemini (🤖 Antigravity chưa kết nối)"


def _timing_line(config: dict[str, Any], writer: str, now: datetime | None = None, verb: str = "quét + viết") -> str:
    """'⏱ Khung 11:00: 10:00 viết → ~10:15 gửi Tele → 10:45 chốt → 🎬 15' tạo video → 11:00 đăng'."""
    upcoming = ps.upcoming_posts(config, now)
    if upcoming:
        publish_at = upcoming[0][0]
    else:  # no slot yet: show the rule on an example 11:00
        publish_at = (now or datetime.now()).replace(hour=11, minute=0, second=0, microsecond=0)
    start = ps.generate_at(publish_at, config)
    ready = ps.ideas_ready_at(publish_at, config)
    chot = ps.approve_deadline(publish_at, config)
    if ps.auto_minutes(config) <= 0:
        return (
            f"⏱ Khung <b>{publish_at:%H:%M}</b>: {start:%H:%M} {writer} viết ý tưởng gửi Tele → "
            f"bạn duyệt trước <b>{chot:%H:%M}</b> ({ps.make_minutes(config)}' tạo video) để đăng đúng giờ"
        )
    return (
        f"⏱ Khung <b>{publish_at:%H:%M}</b>: {start:%H:%M} {writer} {verb} → ~<b>{ready:%H:%M}</b> gửi Tele → "
        f"<b>{chot:%H:%M}</b> chốt (tự duyệt nếu chưa bấm) → 🎬 {ps.make_minutes(config)}' tạo video → "
        f"<b>{publish_at:%H:%M}</b> đăng"
    )


def _mode_line(config: dict[str, Any]) -> str:
    """🎭 Comedy lane: which slots are 🗣️ khỉ + người and which 🐒 chỉ khỉ (silent)."""
    monkey = ps.monkey_only_slots(config)
    dialogue = [slot for slot in config.get("slots", []) if slot not in monkey]
    return (
        f"🎭 Nội dung: 🗣️ khỉ + người <b>{', '.join(dialogue) or '—'}</b> · "
        f"🐒 chỉ khỉ (kịch không lời, 🤖 Antigravity viết) <b>{', '.join(monkey) or '—'}</b> — bấm 🗣️/🐒 trên giờ để đổi"
    )


def _kids_config_text(config: dict[str, Any], now: datetime | None = None) -> str:
    from core import kids

    on = config.get("enabled")
    slots = ", ".join(config.get("slots", [])) or "chưa có — bấm ➕ Thêm giờ"
    lines = [
        f"🧒 <b>Lịch thiếu nhi</b> ({html.escape(kids.baby_tag())} · {ps.platforms_label(config)}) — "
        + ("🟢 ĐANG BẬT" if on else "⚪ ĐANG TẮT"),
        f"⏰ Giờ đăng mỗi ngày: <b>{html.escape(slots)}</b>",
        _timing_line(config, "🤖 Antigravity", now, verb="nghĩ + viết"),
        f"💡 Số kịch bản mỗi khung: <b>{config.get('ideas_per_slot')}</b> (bạn chọn 1 để duyệt)",
        f"🌐 Ngôn ngữ: <b>{ps.KIDS_LANGUAGE_LABELS[ps.kids_language(config)]}</b>",
        "📚 Nội dung: 🤖 Antigravity tự nghĩ (bé học thói quen tốt / bé kể cổ tích) theo "
        f"<code>skills/video-kids-baby-creator/SKILL.md</code>, không lặp {len(kids.load_history())} video đã làm",
        "🎬 Tạo bằng Google Flow (project thiếu nhi riêng) — không dùng Gemini API key",
        "🧽 Logo ✦: chỉ xóa (không dán nhãn khỉ &amp; chú) — không xóa được thì không đăng",
        f"▶️ Nơi đăng: <b>Chỉ YouTube</b> (API, hẹn đúng giờ · tự bật <b>Made for kids</b> · không outro · không meme) "
        f"· ⏰ {ps.offset_label(ps.post_offset(config, 'youtube'))}",
        f"🤖 Tự duyệt: bạn có <b>{_auto_label(config.get('auto_approve_minutes'))}</b> để chọn; tới giờ chốt chưa bấm → "
        "tự duyệt kịch bản điểm cao nhất"
        if ps.auto_minutes(config) > 0
        else f"🤖 Tự duyệt: <b>Tắt</b> — kịch bản gửi trước giờ đăng <b>{config.get('lead_hours')} tiếng</b>, chờ bạn duyệt",
    ]
    upcoming = ps.upcoming_posts(config, now)
    if on and upcoming:
        publish_at, generate_at = upcoming[0]
        lines.append(
            f"\n➡️ Lần tới: viết kịch bản lúc <b>{generate_at:%H:%M %d/%m}</b> cho bài đăng "
            f"<b>{ps.describe_time(publish_at.isoformat())}</b>."
        )
    return "\n".join(lines)


def config_text(config: dict[str, Any], now: datetime | None = None) -> str:
    if ps.is_kids_lane():
        return _kids_config_text(config, now)
    writer = writer_label()
    on = config.get("enabled")
    slots = ", ".join(config.get("slots", [])) or "chưa có — bấm ➕ Thêm giờ"
    lines = [
        f"🗓 <b>Lịch khỉ &amp; người</b> ({ps.platforms_label(config)}) — " + ("🟢 ĐANG BẬT" if on else "⚪ ĐANG TẮT"),
        f"⏰ Giờ đăng mỗi ngày: <b>{html.escape(slots)}</b>",
        _timing_line(config, writer, now),
        f"💡 Số ý tưởng mỗi khung: <b>{config.get('ideas_per_slot')}</b> (bạn chọn 1 để duyệt)",
        f"💡 Nguồn ý tưởng: <b>{ps.IDEA_SOURCES[ps.idea_source(config)]}</b>"
        + (" — không quét, tự nghĩ tình huống hài bắt trend MXH VN (ý bạn gõ vào kho vẫn được ưu tiên)"
           if ps.idea_source(config) == "self" else " — tìm video hài mới ở 📡 nguồn đang bật, rút tình huống"),
        f"🏷 Chủ đề: <b>{html.escape(config.get('topic') or 'lấy từ 🧠 Kho ý tưởng (/y)')}</b>"
        + ("" if config.get("topic") else f" — còn <b>{idea_bank.stats()['total']}</b> ý chưa dùng"),
        _mode_line(config),
        f"🧽 Logo ✦ trước khi đăng (bắt buộc): <b>{ps.LOGO_MODE_LABELS[ps.logo_mode(config)]}</b>"
        + (
            " (che bằng nhãn dán khỉ & chú)"
            if ps.logo_mode(config) == "sticker"
            else (" (che bằng nút ▶ ĐÃ ĐĂNG KÝ 🔔)" if ps.logo_mode(config) == "subscribe" else "")
        )
        + " — không được thì cách kia; vẫn không được thì không đăng",
        _platform_line(config, "youtube"),
        _platform_line(config, "facebook"),
        _platform_line(config, "tiktok"),
        _meme_line(config),
        f"🤖 Tự duyệt: bạn có <b>{_auto_label(config.get('auto_approve_minutes'))}</b> để chọn; tới giờ chốt "
        f"(trước giờ đăng <b>{ps.make_minutes(config)} phút</b> để kịp tạo video) chưa bấm → "
        "tự duyệt ý tưởng điểm viral cao nhất"
        if ps.auto_minutes(config) > 0
        else f"🤖 Tự duyệt: <b>Tắt</b> — {writer} gửi ý tưởng trước giờ đăng "
        f"<b>{config.get('lead_hours')} tiếng</b>, chờ bạn bấm 🗓 Duyệt",
    ]
    upcoming = ps.upcoming_posts(config, now)
    if on and upcoming:
        publish_at, generate_at = upcoming[0]
        lines.append(
            f"\n➡️ Lần tới: viết ý tưởng lúc <b>{generate_at:%H:%M %d/%m}</b> cho bài đăng "
            f"<b>{ps.describe_time(publish_at.isoformat())}</b>."
        )
    from core import skill_store, social_harvester

    sources = social_harvester.load_sources()
    active = social_harvester.active_sources()
    scanned = len(social_harvester.load_seen())
    lines.append(
        f"📡 Nguồn quét video hài khỉ: đang bật <b>{len(active)}/{len(sources)}</b>"
        + (f" · đã quét {scanned} video (không quét lại)" if scanned else "")
        + " — " + ("🟢 bật" if social_harvester.is_enabled() else "⚪ tắt (SOCIAL_HARVEST_ENABLED)")
    )
    skill_label = f"SKILL {skill_store.skill_version()}".strip() + (" (import /skill)" if skill_store.is_imported() else "")
    lines.append(
        "\nQuy trình: tới giờ → ý bạn tự gõ vào 🧠 kho (nếu có), không thì 🐒 quét video hài khỉ mới từ 📡 nguồn "
        f"→ tách voice → {writer} rút tình huống & viết theo {skill_label} → gửi Tele, bạn bấm 🗓 Duyệt "
        "(hoặc tự duyệt) → Flow tạo video → xóa logo TỪNG CẢNH rồi ghép → 🎭 chèn meme (nếu bật) → "
        "ghép outro (nơi nào bật) → mỗi nơi đăng theo ⏰ giờ riêng (giờ khung + độ lệch bấm ở hàng ⏰): "
        "YouTube hẹn giờ ngay trên YouTube; 👤 FB cá nhân (gửi Tele), 📄 Page, TikTok chờ tới giờ thì bot đăng. "
        "Video xong trễ hơn giờ hẹn thì đăng ngay.\n"
        "🐒 <b>Quét & viết ngay</b>: quét luôn bây giờ, gửi kịch bản để duyệt cho khung giờ tới."
    )
    return "\n".join(lines)


def _short(text: str, limit: int = 20) -> str:
    return text if len(text) <= limit else text[: limit - 1] + "…"


# ---------------------------------------------------------------- 📅 which video goes out when

_DAY_NAMES = ("Thứ 2", "Thứ 3", "Thứ 4", "Thứ 5", "Thứ 6", "Thứ 7", "Chủ nhật")


def _day_title(day: Any, today: Any) -> str:
    from datetime import timedelta

    name = "Hôm nay" if day == today else "Ngày mai" if day == today + timedelta(days=1) else _DAY_NAMES[day.weekday()]
    return f"{name} {day:%d/%m}"


def _plan_status(row: dict[str, Any]) -> str:
    state = row["state"]
    if state == "waiting":
        return f"⏳ Chưa có video — {writer_label()} viết ý tưởng lúc {row['generate_at']:%H:%M %d/%m}"
    if state == "writing":
        return "✍️ Đang viết ý tưởng…"
    if state == "choosing":
        auto = row.get("auto_at")
        return (
            f"📝 Chờ bạn duyệt ({len(row['candidates'])} ý tưởng)"
            + (f" — tự duyệt ý điểm cao nhất lúc {auto:%H:%M}" if auto else "")
        )
    if state == "ready":
        return (f"📥 Video bạn gửi — bot tự tải lên trước {ps.UPLOAD_LEAD_MINUTES} phút "
                "(YouTube hẹn đúng giờ, FB/TikTok đăng đúng giờ)")
    if state == "posting":
        return "📤 Đang tải video bạn gửi lên…"
    if state == "queued":
        return f"🎬 Đã duyệt — hàng đợi tạo video #{row['queue_pos']}"
    if state == "rendering":
        return "🎬 Đang tạo video…"
    if state == "done":
        return "📦 Đã tạo video, đang đăng"
    if state == "published":
        parts = []
        for platform, status in (row.get("statuses") or {}).items():
            if not isinstance(status, dict):
                continue
            icon = _TARGET_ICONS.get(platform, "•")
            if status.get("pending"):
                when = ps._aware(status.get("post_at"))
                mark = f"⏰{when.astimezone():%H:%M}" if when else "⏰"
            else:
                mark = "📨" if status.get("manual") else "✅" if status.get("success") else "❌"
            parts.append(f"{icon}{mark}")
        return "📤 " + " ".join(parts) + "  (✅ đã đăng · 📨 đã gửi Tele · ⏰ hẹn giờ · ❌ lỗi)"
    if state == "failed":
        return "❌ Đăng lỗi: " + html.escape(_short(str(row.get("error") or "không rõ lỗi"), 120))
    if state == "skipped":
        return "🚫 Đã bỏ qua hết ý tưởng — khung này không đăng"
    return "⚪ Đã qua giờ, không có video"


def plan_text(config: dict[str, Any], now: datetime | None = None) -> str:
    now = now or datetime.now()
    plan = ps.slot_plan(config, now)
    lines = [
        f"📅 <b>Lịch video sắp đăng</b> — {html.escape(ps.LANE_LABELS[ps.current_lane()])} (hôm nay &amp; ngày mai)"
        + ("" if config.get("enabled") else "\n⚪ Lịch đang TẮT — chỉ hiện các khung đã có video/ý tưởng."),
    ]
    if not plan:
        lines.append(
            "\n<i>Chưa có khung giờ nào.</i> Bấm ⬅️ Cài đặt lịch → ➕ Thêm giờ và ▶️ Bật lịch."
        )
        return "\n".join(lines)
    day = None
    for row in plan:
        when = row["publish_at"]
        if when.date() != day:
            day = when.date()
            lines.append(f"\n<b>{_day_title(day, now.date())}</b>")
        mode = " 🐒 <i>chỉ khỉ</i>" if ps.is_monkey_only_slot(config, when) else ""
        lines.append(f"⏰ <b>{when:%H:%M}</b>{mode} → {html.escape(row['platforms'])}")
        times = row.get("times") or {}
        if any(t.replace(second=0, microsecond=0) != when for t in times.values()):
            lines.append("   🕒 " + " · ".join(f"{_TARGET_ICONS.get(k, k)} {t:%H:%M}" for k, t in times.items()))
        if row.get("title"):
            score = f" · ⭐ {row['score']:g}/10" if row.get("score") else ""
            lines.append(f"   🎞 <b>{html.escape(_short(row['title'], 70))}</b>{score}")
        for title, score in row.get("candidates", [])[:3]:
            lines.append(f"   • {html.escape(_short(title, 60))} · ⭐ {score:g}/10")
        lines.append(f"   {_plan_status(row)}")
    lines.append(f"\n<i>Cập nhật lúc {now:%H:%M:%S}</i>")
    return "\n".join(lines)[:4000]


def plan_markup() -> InlineKeyboardMarkup:
    p = _p()
    return InlineKeyboardMarkup([
        [InlineKeyboardButton("🔁 Đổi / xếp video vào lịch", callback_data=f"{p}sw")],
        [
            InlineKeyboardButton("🔄 Làm mới", callback_data=f"{p}plan"),
            InlineKeyboardButton("⬅️ Cài đặt lịch", callback_data=f"{p}back"),
        ],
    ])


# ---------------------------------------------------------------- 🔁 swap videos between slots

def _slot_button_label(when: datetime, occupant: dict[str, Any] | None) -> str:
    if not occupant:
        return f"🟢 {when:%H:%M %d/%m} · trống"
    icon = ("📥" if occupant["kind"] == "upload" else "🎬") if occupant["movable"] else "🔒"
    return f"{icon} {when:%H:%M %d/%m} · {_short(occupant['title'], 22)}"


def swap_pick_view(now: datetime | None = None) -> tuple[str, InlineKeyboardMarkup]:
    """Step 1: which slot to change."""
    p = _p()
    occupants = ps.slot_occupants(now=now)
    times = ps.slot_times(now=now)
    rows = [
        [InlineKeyboardButton(_slot_button_label(when, occupants.get(when)), callback_data=f"{p}swa:{_key(when)}")]
        for when in times
    ]
    rows.append([InlineKeyboardButton("⬅️ Lịch video", callback_data=f"{p}plan")])
    text = (
        "🔁 <b>Đổi / xếp video vào lịch</b> — chọn khung giờ:\n"
        "🟢 trống · 📥 video bạn gửi · 🎬 video Flow · 🔒 đã đăng (không đổi được)"
        if times else "Chưa có giờ đăng nào — bấm ⬅️ Cài đặt lịch → ➕ Thêm giờ."
    )
    return text, InlineKeyboardMarkup(rows)


def swap_source_view(slot: datetime, now: datetime | None = None) -> tuple[str, InlineKeyboardMarkup]:
    """Step 2: what goes into `slot` — another slot's video (they swap) or a 📥 video you sent."""
    from core.tele import import_bot

    p = _p()
    occupants = ps.slot_occupants(now=now)
    current = occupants.get(slot)
    when = ps.describe_time(slot.astimezone().isoformat())
    lines = [f"🔁 Khung <b>{when}</b>"]
    if current and not current["movable"]:
        lines.append(f"🔒 Đã đăng / đang đăng “{html.escape(current['title'])}” — không đổi được nữa.")
        return "\n".join(lines), InlineKeyboardMarkup([[InlineKeyboardButton("⬅️ Chọn khung khác",
                                                                              callback_data=f"{p}sw")]])
    if current:
        lines.append(
            f"⚠️ Khung này ĐÃ CÓ video “{html.escape(current['title'])}”.\n"
            "• Chọn video ở khung khác → hai video đổi chỗ cho nhau.\n"
            "• Chọn 📥 video bạn gửi → video cũ bị đẩy sang giờ trống kế tiếp trong ngày "
            "(hết giờ trống → gửi video + caption lên đây để bạn tự đăng)."
        )
    else:
        lines.append("Khung đang trống — chọn video đưa vào:")
    rows = []
    for other in ps.slot_times(now=now):
        if other == slot:
            continue
        occupant = occupants.get(other)
        if occupant and occupant["movable"]:
            label = f"⇄ {other:%H:%M %d/%m} · {_short(occupant['title'], 24)}"
        elif current and not occupant:
            label = f"➡️ Chuyển sang {other:%H:%M %d/%m} (trống)"
        else:
            continue
        rows.append([InlineKeyboardButton(label, callback_data=f"{p}swb:{_key(slot)}:{_key(other)}")])
    for token, entry in import_bot.ready_uploads():
        if current and current.get("id") == import_bot.item_id(token):
            continue
        rows.append([InlineKeyboardButton(f"📥 {_short(entry.get('title') or entry.get('video'), 34)}",
                                          callback_data=f"{p}swu:{_key(slot)}:{token}")])
    if not rows:
        lines.append("<i>Chưa có video nào để đưa vào — gửi video vào bot (có caption) hoặc duyệt ý tưởng.</i>")
    rows.append([InlineKeyboardButton("⬅️ Chọn khung khác", callback_data=f"{p}sw")])
    return "\n".join(lines), InlineKeyboardMarkup(rows)


async def _show(query: Any, text: str, markup: InlineKeyboardMarkup) -> None:
    try:
        await query.edit_message_text(text[:4000], parse_mode=ParseMode.HTML, reply_markup=markup,
                                      disable_web_page_preview=True)
    except BadRequest as exc:
        if "not modified" not in str(exc).lower():
            raise


async def _swap_callback(query: Any, action: str, arg: str) -> None:
    from core.tele import import_bot

    if action == "sw":
        await query.answer()
        await _show(query, *swap_pick_view())
        return
    first, _, second = arg.partition(":")
    try:
        slot = _from_key(first)
    except ValueError:
        await query.answer()
        return
    if action == "swa":
        await query.answer()
        await _show(query, *swap_source_view(slot))
        return
    try:
        if action == "swb":
            other = _from_key(second)
            await asyncio.to_thread(ps.swap_slots, slot, other)
            note = f"🔁 Đã đổi video khung {slot:%H:%M %d/%m} ⇄ {other:%H:%M %d/%m}."
        else:  # swu: a 📥 video you sent goes into the slot
            note = await import_bot.place_upload(
                query.get_bot(), str(query.message.chat_id), second, slot, lane=ps.current_lane()
            )
    except (ps.SlotError, ValueError) as exc:
        await query.answer(str(exc)[:190], show_alert=True)
        return
    await query.answer("✅ Đã đổi")
    await _show(query, note + "\n\n" + plan_text(ps.load_config()), plan_markup())


def _target_rows(config: dict[str, Any], with_outro: bool) -> list[list[InlineKeyboardButton]]:
    """Where to post: platforms (+ outro), 👤/📄 Facebook accounts, ⏰ offsets."""
    from core.facebook import captions as fb_captions

    p = _p()
    platforms = [
        (key, InlineKeyboardButton(f"{icon} {name}: {'✅ Bật' if ps.platform_enabled(config, key) else '⬜ Tắt'}",
                                   callback_data=f"{p}on_{key}"), name)
        for key, icon, name in (("youtube", "▶️", "YT"), ("facebook", "📘", "FB"), ("tiktok", "🎵", "TT"))
    ]
    rows = (
        [[button, InlineKeyboardButton(f"🎬 Outro {name}: {'Có' if ps.platform_outro(config, key) else 'Không'}",
                                       callback_data=f"{p}outro_{key}")] for key, button, name in platforms]
        if with_outro else [[button for _, button, _ in platforms]]
    )
    rows.append([
        InlineKeyboardButton(
            f"{fb_captions.ACCOUNT_ICONS[account]} {_short(fb_captions.account_name(account), 14)}: "
            + ("✅" if account in ps.facebook_accounts(config) else "⬜"),
            callback_data=f"{p}fbacc_{account}",
        )
        for account in fb_captions.ACCOUNTS
    ])
    rows.append([
        InlineKeyboardButton(f"⏰{_TARGET_ICONS[target]} {_offset_short(ps.post_offset(config, target))}",
                             callback_data=f"{p}off_{target}")
        for target in ps.schedule_targets(config)
    ] or [InlineKeyboardButton("⏰ (chưa bật nơi đăng)", callback_data=f"{p}noop")])
    return rows


def _kids_config_markup(config: dict[str, Any], rows: list[list[InlineKeyboardButton]]) -> InlineKeyboardMarkup:
    """🧒 Kids lane: slots + language + YouTube-only offset (completely independent of comedy options)."""
    p = _p()
    rows += [
        [
            InlineKeyboardButton(f"💡 {config.get('ideas_per_slot')} kịch bản", callback_data=f"{p}ideas"),
            InlineKeyboardButton(f"🌐 {ps.KIDS_LANGUAGE_LABELS[ps.kids_language(config)]}", callback_data=f"{p}klang"),
        ],
        [
            InlineKeyboardButton(f"🤖 Tự duyệt: {_auto_label(config.get('auto_approve_minutes'))}",
                                 callback_data=f"{p}auto"),
            InlineKeyboardButton(f"🎬 Tạo video: {ps.make_minutes(config)}'", callback_data=f"{p}make"),
            *([] if ps.auto_minutes(config) > 0 else [
                InlineKeyboardButton(f"⏱ Gửi ý trước {config.get('lead_hours')}h", callback_data=f"{p}lead")
            ]),
        ],
        [
            InlineKeyboardButton(
                f"⏰▶️ YouTube (chỉ YT): {_offset_short(ps.post_offset(config, 'youtube'))}",
                callback_data=f"{p}off_youtube",
            ),
        ],
        [InlineKeyboardButton("🧒 Viết kịch bản thiếu nhi ngay", callback_data=f"{p}know")],
        [
            InlineKeyboardButton("🔌 Kiểm tra API YT", callback_data="sys:chk_api_new"),
            InlineKeyboardButton("✅ Xong", callback_data=f"{p}close"),
        ],
    ]
    return InlineKeyboardMarkup(rows)


def config_markup(config: dict[str, Any]) -> InlineKeyboardMarkup:
    from core import meme_library

    p = _p()
    rows = [
        [
            InlineKeyboardButton("⏸ Tắt lịch" if config.get("enabled") else "▶️ Bật lịch", callback_data=f"{p}toggle"),
            InlineKeyboardButton("📅 Xem lịch video", callback_data=f"{p}plan"),
        ],
        [InlineKeyboardButton("➕ Thêm giờ", callback_data=f"{p}add")]
        + [InlineKeyboardButton(f"✖️ {slot}", callback_data=f"{p}del:{slot.replace(':', '')}")
           for slot in config.get("slots", [])[:4]],
    ]
    extra = config.get("slots", [])[4:]
    if extra:
        rows.append([InlineKeyboardButton(f"✖️ {s}", callback_data=f"{p}del:{s.replace(':', '')}") for s in extra])
    if ps.is_kids_lane():
        return _kids_config_markup(config, rows)
    monkey = ps.monkey_only_slots(config)
    mode_buttons = [
        InlineKeyboardButton(f"{'🐒' if slot in monkey else '🗣️'} {slot}",
                             callback_data=f"{p}mode:{slot.replace(':', '')}")
        for slot in config.get("slots", [])
    ]
    for start in range(0, len(mode_buttons), 4):
        rows.append(mode_buttons[start:start + 4])
    rows += [
        [
            InlineKeyboardButton(f"💡 {config.get('ideas_per_slot')} ý tưởng", callback_data=f"{p}ideas"),
            InlineKeyboardButton(f"🧽 Logo: {ps.LOGO_MODE_LABELS[ps.logo_mode(config)]}", callback_data=f"{p}logo"),
            InlineKeyboardButton("🏷 Chủ đề", callback_data=f"{p}topic"),
        ],
        [InlineKeyboardButton(f"💡 Nguồn: {ps.IDEA_SOURCES[ps.idea_source(config)]}", callback_data=f"{p}isrc")],
        [
            InlineKeyboardButton(f"🤖 Tự duyệt: {_auto_label(config.get('auto_approve_minutes'))}",
                                 callback_data=f"{p}auto"),
            InlineKeyboardButton(f"🎬 Tạo video: {ps.make_minutes(config)}'", callback_data=f"{p}make"),
            # auto-approve on: ideas come auto-window before chốt; off: lead_hours before the slot
            *([] if ps.auto_minutes(config) > 0 else [
                InlineKeyboardButton(f"⏱ Gửi ý trước {config.get('lead_hours')}h", callback_data=f"{p}lead")
            ]),
        ],
        *_target_rows(config, with_outro=True),
        [
            InlineKeyboardButton(f"🎭 Meme: {_short(meme_library.choice_label(ps.meme_choice(config)))}",
                                 callback_data="meme:pick:l"),
            InlineKeyboardButton("🎭 Kho meme", callback_data="meme:list"),
        ],
        [
            InlineKeyboardButton("🐒 Quét & viết ngay", callback_data=f"{p}scan"),
            InlineKeyboardButton("✨ Viết ngay (từ kho)", callback_data=f"{p}now"),
        ],
        [
            InlineKeyboardButton("🎭 Antigravity tự nghĩ ý tưởng", callback_data=f"{p}selfidea"),
        ],
        [
            InlineKeyboardButton("📡 Nguồn quét", callback_data="kho:src"),
            InlineKeyboardButton("🧠 Kho ý tưởng", callback_data="kho:list"),
        ],
        [
            InlineKeyboardButton("🔌 Kiểm tra API FB/YT", callback_data="sys:chk_api_new"),
            InlineKeyboardButton("✅ Xong", callback_data=f"{p}close"),
        ],
    ]
    return InlineKeyboardMarkup(rows)


async def send_menu(message: Any, lane: str | None = None) -> None:
    """🗓 Lịch khỉ & người (default) or, with lane="kids", 🧒 Lịch thiếu nhi."""
    with ps.lane(lane or ps.current_lane()):
        config = ps.load_config()
        await message.reply_text(config_text(config), parse_mode=ParseMode.HTML, reply_markup=config_markup(config))


async def send_plan(message: Any, lane: str | None = None) -> None:
    with ps.lane(lane or ps.current_lane()):
        await message.reply_text(plan_text(ps.load_config()), parse_mode=ParseMode.HTML, reply_markup=plan_markup())


async def _refresh(query: Any, note: str = "") -> None:
    config = ps.load_config()
    text = config_text(config) + (f"\n\n{note}" if note else "")
    try:
        await query.edit_message_text(text, parse_mode=ParseMode.HTML, reply_markup=config_markup(config))
    except BadRequest as exc:
        if "not modified" not in str(exc).lower():
            raise


def _next(choices: tuple[int, ...], current: Any) -> int:
    try:
        return choices[(choices.index(int(current)) + 1) % len(choices)]
    except (ValueError, TypeError):
        return choices[0]


# ---------------------------------------------------------------- text input

async def handle_text(message: Any, text: str) -> bool:
    raw = _waiting.get(str(message.chat_id))
    if not raw:
        return False
    lane_name, _, state = raw.rpartition("|")  # "kids|slots"; a bare "slots" is the comedy lane
    with ps.lane(lane_name or ps.LANE_COMEDY):
        return await _handle_text(message, text, state)


async def _handle_text(message: Any, text: str, state: str) -> bool:
    if state == "slots":
        slots = ps.parse_slots(text)
        if not slots:
            await message.reply_text("⚠️ Không đọc được giờ. Gửi dạng <code>11:30 19:00</code> (24h).", parse_mode=ParseMode.HTML)
            return True
        config = ps.load_config()
        config = ps.update_config(slots=[*config["slots"], *slots])
        cancel(message.chat_id)
        await message.reply_text(
            config_text(config, ) + f"\n\n✅ Đã thêm {', '.join(slots)}.",
            parse_mode=ParseMode.HTML, reply_markup=config_markup(config),
        )
        return True
    if state == "topic":
        topic = "" if text.strip() in {"-", "xoa", "xóa", "tự do", "tu do"} else text.strip()[:300]
        config = ps.update_config(topic=topic)
        cancel(message.chat_id)
        await message.reply_text(
            config_text(config) + "\n\n✅ Đã lưu chủ đề.", parse_mode=ParseMode.HTML, reply_markup=config_markup(config)
        )
        return True
    return False


# ---------------------------------------------------------------- callbacks

async def handle_callback(query: Any) -> None:
    """"lich:…" → 🗓 Lịch khỉ & người, "lichk:…" → 🧒 Lịch thiếu nhi."""
    raw = str(query.data or "")
    kids_lane = raw.startswith(KIDS_PREFIX)
    with ps.lane(ps.LANE_KIDS if kids_lane else ps.LANE_COMEDY):
        await _handle_callback(query, raw[len(KIDS_PREFIX if kids_lane else CALLBACK_PREFIX):])


async def _handle_callback(query: Any, data: str) -> None:
    action, _, arg = data.partition(":")
    chat_id = str(query.message.chat_id)
    config = ps.load_config()

    if ps.is_kids_lane() and (
        action in {
            "on_youtube", "on_facebook", "on_tiktok", "fb",
            "fbacc_personal", "fbacc_page",
            "outro_youtube", "outro_facebook", "outro_tiktok", "outro",
            "logo", "topic", "isrc", "scan", "now", "selfidea", "mode",
        }
        or (action.startswith("off_") and action != "off_youtube")
    ):
        await query.answer("🧒 Lịch thiếu nhi chỉ đăng YouTube — không dùng tùy chọn này.", show_alert=True)
        await _refresh(query)
        return

    if action == "toggle":
        enabled = not config.get("enabled")
        if enabled and not config.get("slots"):
            await query.answer("Thêm ít nhất 1 giờ đăng trước đã.", show_alert=True)
            return
        ps.update_config(enabled=enabled)
        await query.answer("Đã bật lịch" if enabled else "Đã tắt lịch")
        await _refresh(query)
        return
    if action == "add":
        _waiting[chat_id] = f"{ps.current_lane()}|slots"
        await query.answer()
        await query.message.reply_text(
            "⏰ Gửi giờ đăng (24h), nhiều giờ cách nhau dấu cách, vd: <code>11:30 19:00</code>",
            parse_mode=ParseMode.HTML,
        )
        return
    if action == "del":
        slot = f"{arg[:2]}:{arg[2:]}"
        remaining = [s for s in config["slots"] if s != slot]
        ps.update_config(slots=remaining, enabled=bool(config.get("enabled") and remaining))
        await query.answer(f"Đã xóa {slot}")
        await _refresh(query)
        return
    if action == "mode":  # 🗣️ khỉ + người ⇄ 🐒 chỉ khỉ for one comedy slot
        slot = f"{arg[:2]}:{arg[2:]}"
        current = ps.monkey_only_slots(config)
        monkey = slot not in current
        ps.update_config(monkey_only_slots=[*current, slot] if monkey else [s for s in current if s != slot])
        await query.answer(f"{slot}: " + ("🐒 chỉ khỉ (kịch không lời)" if monkey else "🗣️ khỉ + người"))
        await _refresh(query)
        return
    if action == "klang":
        languages = ps.KIDS_LANGUAGES
        ps.update_config(kids_language=languages[(languages.index(ps.kids_language(config)) + 1) % len(languages)])
        await query.answer()
        await _refresh(query)
        return
    if action == "know":
        upcoming = [at for at, _ in ps.upcoming_posts(config)]
        if not upcoming:
            await query.answer("Thêm ít nhất 1 giờ đăng thiếu nhi (➕ Thêm giờ) trước đã.", show_alert=True)
            return
        publish_at = upcoming[0]
        await query.answer(f"🧒 Antigravity đang nghĩ video thiếu nhi cho bài {ps.describe_time(publish_at.isoformat())}…")
        ps.mark_generated(publish_at)
        _spawn(generate_for_slot(query.get_bot(), publish_at))
        return
    if action == "lead":
        ps.update_config(lead_hours=_next(ps.LEAD_CHOICES, config.get("lead_hours")))
        await query.answer()
        await _refresh(query)
        return
    if action == "selfidea":
        from core.tele import idea_bank_bot

        await query.answer("🎭 Antigravity đang nghĩ…")
        await idea_bank_bot.start_self_ideas(query.message)
        return
    if action == "isrc":
        ps.update_config(idea_source="scan" if ps.idea_source(config) == "self" else "self")
        await query.answer()
        await _refresh(query)
        return
    if action == "make":
        ps.update_config(make_minutes=_next(ps.MAKE_CHOICES, ps.make_minutes(config)))
        await query.answer()
        await _refresh(query)
        return
    if action == "ideas":
        ps.update_config(ideas_per_slot=_next(ps.IDEAS_CHOICES, config.get("ideas_per_slot")))
        await query.answer()
        await _refresh(query)
        return
    if action == "auto":
        ps.update_config(auto_approve_minutes=_next(ps.AUTO_APPROVE_CHOICES, config.get("auto_approve_minutes")))
        await query.answer()
        await _refresh(query)
        return
    if action in {"on_youtube", "on_facebook", "on_tiktok", "fb"}:  # "fb": button of older menus
        platform = "facebook" if action == "fb" else action.removeprefix("on_")
        turn_on = not ps.platform_enabled(config, platform)
        others = [p for p in ps.PLATFORMS if p != platform and ps.platform_enabled(config, p)]
        if not turn_on and not others:
            await query.answer("Phải đăng ít nhất 1 nơi — bật nơi kia trước rồi mới tắt nơi này.", show_alert=True)
            return
        ps.update_config(**{f"{platform}_enabled": turn_on})
        await query.answer(f"{ps.PLATFORM_LABELS[platform]}: {'Bật' if turn_on else 'Tắt'}")
        await _refresh(query)
        return
    if action in {"fbacc_personal", "fbacc_page"}:
        from core.facebook import captions as fb_captions

        account = action.removeprefix("fbacc_")
        accounts = ps.facebook_accounts(config)
        turn_on = account not in accounts
        if not turn_on and len(accounts) <= 1:
            await query.answer("Facebook phải đăng ít nhất 1 tài khoản — muốn bỏ hẳn thì tắt 📘 FB.", show_alert=True)
            return
        accounts = [a for a in ps.FB_ACCOUNTS if (a in accounts) != (a == account)]
        ps.update_config(facebook_accounts=accounts)
        await query.answer(f"{fb_captions.account_label(account)}: {'Bật' if turn_on else 'Tắt'}")
        await _refresh(query)
        return
    if action.startswith("off_") and action.removeprefix("off_") in ps.TARGETS:
        target = action.removeprefix("off_")
        offsets = dict(config.get("post_offsets") or {})
        offsets[target] = _next(ps.OFFSET_CHOICES, ps.post_offset(config, target))
        ps.update_config(post_offsets=offsets)
        await query.answer(f"{ps.target_label(target)}: đăng {ps.offset_label(offsets[target])} so với giờ khung")
        await _refresh(query)
        return
    if action in {"outro_youtube", "outro_facebook", "outro_tiktok", "outro"}:  # "outro": older menus
        platform = "youtube" if action == "outro" else action.removeprefix("outro_")
        ps.update_config(**{f"{platform}_outro": not ps.platform_outro(config, platform)})
        await query.answer()
        await _refresh(query)
        return
    if action == "logo":
        modes = ps.LOGO_MODES  # Xóa → Nhãn dán → Xóa … (no "keep the logo" option)
        mode = modes[(modes.index(ps.logo_mode(config)) + 1) % len(modes)]
        ps.update_config(logo_mode=mode, remove_logo=mode != "none")
        await query.answer()
        await _refresh(query)
        return
    if action == "topic":
        _waiting[chat_id] = f"{ps.current_lane()}|topic"
        await query.answer()
        await query.message.reply_text(
            "🏷 Gửi chủ đề CỐ ĐỊNH cho mọi khung giờ (vd: <i>giá vàng</i>) — sẽ bỏ qua 🧠 Kho ý tưởng.\n"
            "Gửi <code>-</code> để quay về lấy ý từ kho (/y).",
            parse_mode=ParseMode.HTML,
        )
        return
    if action == "now":
        upcoming = ps.upcoming_posts(config)
        if not upcoming:
            await query.answer("Thêm ít nhất 1 giờ đăng trước đã.", show_alert=True)
            return
        publish_at = upcoming[0][0]
        await query.answer(f"✨ Đang viết ý tưởng cho bài {ps.describe_time(publish_at.isoformat())}…")
        ps.mark_generated(publish_at)
        _spawn(generate_for_slot(query.get_bot(), publish_at))
        return
    if action == "scan":
        upcoming = ps.upcoming_posts(config)
        if not upcoming:
            await query.answer("Thêm ít nhất 1 giờ đăng trước đã (kịch bản duyệt xong sẽ đăng vào giờ đó).", show_alert=True)
            return
        publish_at = upcoming[0][0]
        when = ps.describe_time(publish_at.isoformat())
        await query.answer("🐒 Đang quét video hài khỉ…")
        await query.message.reply_text(
            f"🐒 Đang quét video hài khỉ mới từ 📡 nguồn → tách voice → {writer_label()} viết kịch bản cho bài {when}… "
            "(khoảng 2–5 phút, xong sẽ gửi lên đây để duyệt)"
        )
        ps.mark_generated(publish_at)
        _spawn(generate_for_slot(query.get_bot(), publish_at, force_scan=True))
        return
    if action == "show":
        await query.answer()
        await send_menu(query.message, ps.current_lane())
        return
    if action in {"sw", "swa", "swb", "swu"}:
        await _swap_callback(query, action, arg)
        return
    if action == "plan":
        await query.answer()
        try:
            await query.edit_message_text(plan_text(config), parse_mode=ParseMode.HTML, reply_markup=plan_markup())
        except BadRequest as exc:
            if "not modified" not in str(exc).lower():
                raise
        return
    if action == "back":
        await query.answer()
        await _refresh(query)
        return
    if action in {"alt", "retry"}:
        await query.answer("✨ Đang viết thêm ý tưởng…")
        _spawn(generate_for_slot(query.get_bot(), _from_key(arg), count=1 if action == "alt" else None))
        return
    if action == "ok":
        await _approve(query, arg)
        return
    if action == "close":
        cancel(chat_id)
        await query.answer()
        try:
            await query.edit_message_reply_markup(reply_markup=None)
        except BadRequest:
            pass
        return
    await query.answer()


async def _approve(query: Any, draft_id: str) -> None:
    from core.tele.approval_bot import _auto_start_video_worker_if_needed, _find_draft_and_index, _format_idea

    draft, index = _find_draft_and_index(draft_id)
    schedule = (draft or {}).get("schedule")
    if not draft or not isinstance(schedule, dict):
        await query.answer("Ý tưởng này không còn khả dụng.", show_alert=True)
        return
    slot = ps._local(schedule.get("publish_at"))
    occupant = ps.slot_occupants().get(slot.replace(second=0, microsecond=0)) if slot else None
    if occupant and occupant.get("id") != draft_id:
        await query.answer(
            f"Khung {ps.describe_time(schedule['publish_at'])} đã có video “{occupant['title'][:60]}”. "
            "Muốn thay thì vào 📅 Xem lịch video → 🔁 Đổi.", show_alert=True,
        )
        return
    pos = enqueue_draft_with_options(draft_id, publish=False, notify_progress=True)
    if pos <= 0:
        await query.answer("Ý tưởng này không còn khả dụng.", show_alert=True)
        return
    ps.mark_batch_approved(schedule["publish_at"], "manual")
    when = ps.describe_time(schedule["publish_at"])
    where = ps.platforms_label(schedule)
    await query.answer(f"✅ Đã duyệt — tạo video rồi đăng {where} {when}")
    label = f"🗓 ĐÃ DUYỆT — hàng đợi #{pos}, đăng {where} {when}"
    try:
        await query.edit_message_text(
            _format_idea(draft["idea"], index, status_label=label),
            parse_mode=ParseMode.MARKDOWN_V2,
            reply_markup=None,
        )
    except BadRequest:
        pass
    _auto_start_video_worker_if_needed(publish=False)


# ---------------------------------------------------------------- generation

def _spawn(coro: Any) -> None:
    task = asyncio.create_task(coro)
    _background_tasks.add(task)
    task.add_done_callback(_background_tasks.discard)


def draft_markup(draft_id: str, publish_at: datetime, meme: str | None = None) -> InlineKeyboardMarkup:
    """Approve / another idea / skip, plus "🎭 Meme: …" for this video only (when `meme` is given)."""
    p = _p()
    rows = [
        [InlineKeyboardButton(f"🗓 Duyệt → đăng {ps.describe_time(publish_at.isoformat())}",
                              callback_data=f"{p}ok:{draft_id}")],
        [
            InlineKeyboardButton("🔄 Thêm ý khác", callback_data=f"{p}alt:{_key(publish_at)}"),
            InlineKeyboardButton("❌ Bỏ qua", callback_data=f"skip:{draft_id}"),
        ],
    ]
    if meme is not None:
        from core import meme_library

        rows.insert(1, [InlineKeyboardButton(
            f"🎭 Meme video này: {_short(meme_library.choice_label(meme), 24)}", callback_data=f"meme:d:{draft_id}"
        )])
    return InlineKeyboardMarkup(rows)


async def _write_comedy_ideas(
    config: dict[str, Any], publish_at: datetime, count: int, key: str, when: str, force_scan: bool
) -> tuple[list[dict[str, Any]], dict[str, Any], Exception | None]:
    """🐒 Topic (your typed idea, else a 📡 scan) → 🤖 Antigravity, else ✨ Gemini (active SKILL).
    🐒 chỉ khỉ slots: Antigravity writes a silent solo-@khi script (no Gemini fallback)."""
    from core import antigravity_bridge as ag
    from core.gemini.idea_generator import generate_skill_ideas

    monkey_only = ps.is_monkey_only_slot(config, publish_at)

    topic = None if force_scan else ps.batch_topic(publish_at)
    if topic is None:
        topic = await asyncio.to_thread(
            idea_bank.choose_topic, publish_at, config.get("topic") or "", force_scan, ps.idea_source(config)
        )
    ideas: list[dict[str, Any]] = []
    last_error: Exception | None = None
    if monkey_only:
        if not ag.is_bridge_configured():
            return [], topic, RuntimeError("Antigravity chưa kết nối — khung 🐒 chỉ khỉ chỉ viết bằng Antigravity.")
        try:
            ideas = await asyncio.to_thread(
                ag.generate_ideas_with_antigravity, topic["topic"], count, f"lich_{key}", 240,
                ag.REMAKE_MODE_SILENT_MONKEY,
            )
        except Exception as exc:  # noqa: BLE001
            LOGGER.warning("Antigravity chưa viết được kịch bản 🐒 chỉ khỉ cho lịch %s (%s).", when, exc)
            return [], topic, exc
        return ideas, topic, None
    if ag.script_writer_mode() == ag.WRITER_ANTIGRAVITY and ag.is_bridge_configured():
        try:
            ideas = await asyncio.to_thread(
                ag.generate_ideas_with_antigravity, topic["topic"], count, f"lich_{key}"
            )
        except Exception as exc:  # noqa: BLE001
            last_error = exc
            LOGGER.warning(
                "Antigravity chưa viết được ý tưởng cho lịch %s (%s) — thử Gemini API.",
                when, exc,
            )
    if not ideas:
        for attempt in range(1, GENERATE_ATTEMPTS + 1):
            try:
                ideas = await asyncio.to_thread(generate_skill_ideas, topic["topic"], count)
                break
            except Exception as exc:  # noqa: BLE001 — Gemini overload (503/504) is usually temporary
                last_error = exc
                LOGGER.warning(
                    "Gemini chưa viết được ý tưởng cho lịch %s (lần %d/%d): %s",
                    when, attempt, GENERATE_ATTEMPTS, exc,
                )
                if attempt < GENERATE_ATTEMPTS:
                    await asyncio.sleep(RETRY_DELAY_SECONDS)
    return ideas, topic, last_error


async def _write_kids_ideas(
    config: dict[str, Any], count: int, key: str, when: str
) -> tuple[list[dict[str, Any]], dict[str, Any], Exception | None]:
    """🧒 Kids slot: Antigravity invents @baby scripts itself (no Gemini API, no scan)."""
    from core import antigravity_bridge as ag
    from core import kids

    language = kids.next_language(ps.kids_language(config))
    topic = {"topic": f"🧒 Antigravity tự nghĩ video thiếu nhi ({kids.LANGUAGE_LABELS[language]})",
             "source": "kids", "label": "🧒 Thiếu nhi"}
    if not ag.is_bridge_configured():
        return [], topic, RuntimeError("Antigravity chưa kết nối — video thiếu nhi chỉ viết bằng Antigravity.")
    try:
        ideas = await asyncio.to_thread(
            ag.generate_kids_ideas_with_antigravity, count, f"lich_{key}", "", 300, language
        )
    except Exception as exc:  # noqa: BLE001
        LOGGER.warning("Antigravity chưa viết được video thiếu nhi cho lịch %s (%s).", when, exc)
        return [], topic, exc
    return ideas, topic, None


async def generate_for_slot(
    bot: Any, publish_at: datetime, count: int | None = None, force_scan: bool = False
) -> int:
    """Topic (your typed idea, else a fresh 🐒 scan of the 📡 sources) → Gemini (active SKILL) →
    drafts carrying the slot → Telegram approval messages. `force_scan`: always scan first.
    🧒 Kids lane: Antigravity writes @baby scripts instead (Google Flow only); 🐒 chỉ khỉ slots of the
    comedy lane: Antigravity writes a silent solo-@khi script."""
    from core import antigravity_bridge as ag
    from core.config import get_setting
    from core.tele.approval_bot import _format_idea
    from core.tele.notifier import send_raw_prompts

    key = _key(publish_at)
    run_key = f"{ps.current_lane()}:{key}"
    if run_key in _running:
        return 0
    _running.add(run_key)
    chat_id = get_setting("TELEGRAM_CHAT_ID")
    config = ps.load_config()
    count = count or int(config.get("ideas_per_slot") or 1)
    when = ps.describe_time(publish_at.isoformat())
    try:
        kids_slot = ps.is_kids_lane()
        if kids_slot:
            ideas, topic, last_error = await _write_kids_ideas(config, count, key, when)
        else:
            ideas, topic, last_error = await _write_comedy_ideas(config, publish_at, count, key, when, force_scan)
        if not ideas:
            exc = last_error or RuntimeError("không rõ lỗi")
            await bot.send_message(
                chat_id=chat_id,
                text=(
                    f"❌ Chưa viết được ý tưởng cho bài đăng {when} "
                    + ("(🧒 thiếu nhi, 🤖 Antigravity): " if kids_slot
                       else f"({writer_label()}, {GENERATE_ATTEMPTS} lần thử): ")
                    + html.escape(str(exc)[:300])
                ),
                parse_mode=ParseMode.HTML,
                reply_markup=InlineKeyboardMarkup(
                    [[InlineKeyboardButton("🔁 Thử lại", callback_data=f"{_p()}retry:{key}")]]
                ),
            )
            return 0
        schedule = ps.schedule_for(publish_at, config)
        if not kids_slot and ideas and ag.is_antigravity_idea(ideas[0]) and ps.meme_choice(config) == "off":
            schedule["meme"] = "auto"
        draft_ids = [uuid.uuid4().hex[:16] for _ in ideas]
        for draft_id, idea in zip(draft_ids, ideas):
            append_pending_draft(draft_id, idea, source="schedule", schedule=schedule)
        ps.record_batch(publish_at, draft_ids, topic)
        if topic.get("entry_id"):
            idea_bank.mark_used(topic["entry_id"], key)
        for index, (draft_id, idea) in enumerate(zip(draft_ids, ideas), start=1):
            label = (
                f"🗓 Lịch đăng {when} · ⭐ {ps.viral_score(idea):g}/10 · "
                f"{topic.get('label', '')}: {topic['topic'][:120]}"
            )
            await bot.send_message(
                chat_id=chat_id,
                text=_format_idea(idea, index, status_label=label[:300]),
                parse_mode=ParseMode.MARKDOWN_V2,
                reply_markup=draft_markup(draft_id, publish_at, None if kids_slot else ps.meme_choice(schedule)),
            )
            await send_raw_prompts(bot, chat_id, idea)
            await asyncio.sleep(0.3)
        LOGGER.info("Đã gửi %d ý tưởng (%s) cho lịch đăng %s.", len(ideas), ideas[0].get("skill", "SKILL"), when)
        return len(ideas)
    finally:
        _running.discard(run_key)


async def auto_approve_overdue(bot: Any, now: datetime | None = None) -> int:
    """Approve the best-scored pending idea of every slot nobody approved in time."""
    from core.config import get_setting
    from core.storage import DRAFTS_FILE, read_json
    from core.tele.approval_bot import _auto_start_video_worker_if_needed

    config = ps.load_config()
    approved = 0
    for batch in ps.overdue_batches(config, now):
        drafts = [
            d for d in read_json(DRAFTS_FILE, [])
            if isinstance(d, dict) and d.get("id") in batch["draft_ids"]
        ]
        best = ps.pick_best(drafts)
        if best is None:  # every idea was skipped (❌) or already handled
            ps.mark_batch_approved(batch["publish_at"], "none")
            continue
        pos = enqueue_draft_with_options(best["id"], publish=False, notify_progress=True)
        ps.mark_batch_approved(batch["publish_at"], "auto")
        if pos <= 0:
            continue
        approved += 1
        when = ps.describe_time(batch["publish_at"])
        title = html.escape(str(best["idea"].get("title") or best["id"]))
        LOGGER.info("Tự duyệt ý tưởng '%s' cho lịch đăng %s.", best["idea"].get("title"), when)
        try:
            await bot.send_message(
                chat_id=get_setting("TELEGRAM_CHAT_ID"),
                text=(
                    f"🤖 Tới giờ chốt chưa duyệt → đã tự duyệt "
                    f"ý tưởng điểm cao nhất: <b>{title}</b> (⭐ {ps.viral_score(best['idea']):g}/10) "
                    f"để kịp tạo video ({ps.make_minutes(config)}').\n"
                    f"Đang tạo video, sẽ đăng {ps.platforms_label(best.get('schedule') or config)} {when}."
                ),
                parse_mode=ParseMode.HTML,
            )
        except Exception:  # noqa: BLE001
            LOGGER.warning("Không gửi được thông báo tự duyệt lên Telegram.", exc_info=True)
        _auto_start_video_worker_if_needed(publish=False)
    return approved


async def tick(bot: Any, now: datetime | None = None) -> int:
    """Called every minute by the bot's scheduler: generate ideas for slots that are due, and
    auto-approve slots nobody approved in time. Returns how many generations were started."""
    started = 0
    for lane_name in ps.LANES:  # 🗓 Lịch khỉ & người, 🧒 Lịch thiếu nhi
        with ps.lane(lane_name):
            for publish_at in ps.due_posts(ps.load_config(), now):
                ps.mark_generated(publish_at)  # once per slot, even if Gemini fails (a retry button is sent)
                _spawn(generate_for_slot(bot, publish_at))
                started += 1
            await auto_approve_overdue(bot, now)
            await run_due_uploads(bot, now)
    await run_due_posts(bot, now)
    return started


async def run_due_uploads(bot: Any, now: datetime | None = None) -> int:
    """📥 Videos you put in a slot: upload UPLOAD_LEAD_MINUTES early — YouTube scheduled for the slot,
    👤 FB / 📄 Page / TikTok wait in scheduled_posts until their time."""
    from core.config import DOWNLOADS_DIR, get_setting
    from core.storage import save_publish_report
    from core.tele import import_bot
    from core.tele.notifier import send_facebook_manual_pack

    due = await asyncio.to_thread(ps.due_uploads, now)
    for key, upload in due:
        ps.mark_upload(key, state="posting")
        title = str(upload.get("title") or upload.get("video") or "")
        item = upload.get("item") or {}
        video = DOWNLOADS_DIR / str(upload.get("video") or "")
        try:
            if not video.is_file():
                raise FileNotFoundError(f"không còn file {video.name} trong storage/downloads")
            status = await asyncio.to_thread(ps.publish_scheduled, item, video)
            text = import_bot.result_text(title, status)
        except Exception as exc:  # noqa: BLE001
            LOGGER.exception("Đăng video bạn gửi cho khung %s thất bại.", key)
            status = {"success": False, "error": str(exc)}
            text = f"❌ Đăng thất bại: {html.escape(str(exc)[:400])}"
        ps.mark_upload(key, state="posted")
        statuses = {} if status.get("skipped") else {"youtube": status}
        statuses.update({t: status[t] for t in ("facebook", "facebook_page", "tiktok") if isinstance(status.get(t), dict)})
        await asyncio.to_thread(save_publish_report, {
            "item_id": upload.get("id"), "title": title, "video": video.name, "video_name": video.name,
            "published_at": datetime.now().astimezone().isoformat(), "source": "upload_slot",
            "schedule": item.get("schedule"), "statuses": statuses,
        })
        chat_id = get_setting("TELEGRAM_CHAT_ID")
        when = ps.describe_time(datetime.strptime(key, "%Y-%m-%d %H:%M").astimezone().isoformat())
        lane_badge = "🧒 📥 Lịch thiếu nhi" if ps.is_kids_lane() else "🗓 📥 Lịch khỉ &amp; người"
        try:
            await bot.send_message(chat_id=chat_id, text=f"{lane_badge} · Khung <b>{when}</b>\n{text}",
                                   parse_mode=ParseMode.HTML, disable_web_page_preview=True)
        except Exception:  # noqa: BLE001
            LOGGER.warning("Không gửi được kết quả đăng video bạn gửi lên Telegram.", exc_info=True)
        fb_status = status.get("facebook")
        if isinstance(fb_status, dict) and fb_status.get("manual") and not fb_status.get("pending"):
            await send_facebook_manual_pack(bot, chat_id, title, fb_status)
    return len(due)


async def run_due_posts(bot: Any, now: datetime | None = None) -> int:
    """⏰ Post every waiting target (👤 FB personal pack, 📄 Page, TikTok) whose own time has come."""
    from core import scheduled_posts
    from core.config import get_setting
    from core.storage import update_publish_report_status
    from core.tele.notifier import send_facebook_manual_pack

    jobs = await asyncio.to_thread(scheduled_posts.claim_due, now)
    chat_id = get_setting("TELEGRAM_CHAT_ID") if jobs else ""
    for job in jobs:
        title = str(job.get("title") or job.get("item_id") or "")
        try:
            status = await asyncio.to_thread(scheduled_posts.run_job, job)
        except Exception as exc:  # noqa: BLE001
            LOGGER.exception("Đăng hẹn giờ %s thất bại.", job.get("target"))
            status = {**scheduled_posts.public(job), "success": False, "error": str(exc)}
        await asyncio.to_thread(scheduled_posts.finish, job["id"], status)
        await asyncio.to_thread(update_publish_report_status, str(job.get("item_id")), job["target"], status)
        text = f"⏰ <b>{html.escape(title)}</b> — tới giờ đăng\n" + ps.target_status_line(job["target"], status)
        try:
            await bot.send_message(chat_id=chat_id, text=text, parse_mode=ParseMode.HTML,
                                   disable_web_page_preview=True)
        except Exception:  # noqa: BLE001
            LOGGER.warning("Không gửi được kết quả đăng hẹn giờ lên Telegram.", exc_info=True)
        if status.get("manual"):
            await send_facebook_manual_pack(bot, chat_id, title, status)
    return len(jobs)
