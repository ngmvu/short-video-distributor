"""Daily auto-publish schedule: Gemini idea (active SKILL, /skill) → Telegram approval → Flow → YouTube.

Two independent schedules ("lanes"), each with its own slots / targets / batches in its own file:
  "comedy" 🗓 Lịch khỉ & người — storage/publish_schedule.json; each slot 🗣️ khỉ + người or 🐒 chỉ khỉ
  "kids"   🧒 Lịch thiếu nhi   — storage/publish_schedule_kids.json; @baby videos (Antigravity, Flow only)
The active lane is a context variable: `with lane("kids"): ...` (asyncio tasks / to_thread inherit it).
A draft / queue item knows its lane from its schedule block ("lane": "kids").

Configured from Telegram (/lich). For each daily post slot (e.g. 19:00):
  slot − lead_hours  → Gemini writes ideas, sent to Telegram with "🗓 Duyệt → đăng 19:00";
  approve            → the idea joins the Flow queue carrying {"schedule": {"publish_at": ...}};
  video rendered     → logo ✦ removed from EACH scene clip, the clean clips merged → 🎭 meme spliced in
                       right after the funniest moment (core.meme_library, optional) → subscribe outro
                       appended (core.youtube.outro) → uploaded to YouTube, private with publishAt = the slot
                       (public right away when the slot already passed) → link sent to Telegram.

Timing counts back from the post time so the video is ready ON the slot (auto-approve on):
  slot − make_minutes                      → 🤖 chốt: nobody approved → the idea Gemini scored highest
                                             (viral_score) is approved automatically (❌ ideas skipped)
  chốt − auto_approve_minutes              → ideas must be on Telegram (your time to pick one)
  that − WRITE_MINUTES                     → the writer (🤖 Antigravity / ✨ Gemini) starts scanning + writing
  e.g. 11:00, tự duyệt 30', tạo video 15' → viết 10:00 · gửi ~10:15 · chốt 10:45 · đăng 11:00.
Auto-approve off → ideas are written lead_hours before the slot and wait for you.

State lives in storage/publish_schedule.json:
  {"enabled", "slots": ["11:30", "19:00"], "lead_hours", "ideas_per_slot", "topic",
   "remove_logo", "youtube_enabled", "facebook_enabled", "youtube_outro", "facebook_outro",
   "auto_approve_minutes",
   "generated": {"2026-11-21 19:00": "<iso time ideas were generated>"},
   "batches": {"2026-11-21 19:00": {"sent_at", "publish_at", "draft_ids", "approved"}}}
"""
from __future__ import annotations

import logging
import re
from contextlib import contextmanager
from contextvars import ContextVar
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from filelock import FileLock

from core.config import STORAGE_DIR
from core.storage import read_json, write_json_atomic

LOGGER = logging.getLogger("short_video_distributor.schedule")
CONFIG_FILE = STORAGE_DIR / "publish_schedule.json"
LEAD_CHOICES = (1, 2, 3, 4, 6, 8)
IDEAS_CHOICES = (1, 2, 3)
AUTO_APPROVE_CHOICES = (60, 120, 0, 30)  # minutes; 0 = never auto-approve
MAKE_CHOICES = (15, 20, 30, 45, 60, 10)  # minutes Flow + logo + ghép + upload need before the slot
WRITE_MINUTES = 15  # scan 📡 social + write the scripts (Antigravity is the slow one)
DEFAULTS: dict[str, Any] = {
    "enabled": False,
    "slots": [],
    "lead_hours": 3,
    "ideas_per_slot": 2,
    "topic": "",
    "remove_logo": True,  # legacy on/off; logo_mode wins when present
    "logo_mode": "",  # "remove" (xóa ✦) | "sticker" (che bằng nhãn dán) — hiding the logo is mandatory
    "append_outro": True,  # legacy single switch; youtube_outro / facebook_outro win when present
    "youtube_enabled": True,  # YouTube Shorts via the API, scheduled for the slot
    "facebook_enabled": True,  # Facebook Reels (gửi Tele tự đăng hoặc Graph API)
    "facebook_delivery": "telegram",  # legacy: "telegram" = 👤 personal only, "api" = 📄 Page only
    # Facebook accounts to post to (None → from facebook_delivery): "personal" = video + caption sent to
    # Telegram to post by hand; "page" = Graph API Reels, hook-first cut + its own caption (core.facebook.captions)
    "facebook_accounts": None,
    "youtube_outro": None,  # None = follow append_outro
    "facebook_outro": False,  # Reels go out without the subscribe outro by default
    "tiktok_enabled": False,  # TikTok via TikTok Studio in Chrome (core.tiktok.web_uploader) — log in once first
    "tiktok_outro": False,
    # ⏰ minutes after the slot each target posts: {"youtube": 0, "facebook": 0, "facebook_page": 60, "tiktok": 30}
    "post_offsets": {},
    # 🔍 Quét idea from social / 🚀 Đăng ngay: where a video goes (None = same as Lịch đăng) and whether
    # "🎬 Tạo video ngay" posts it there by itself once rendered (False = only send it to Telegram)
    "scan_targets": None,
    "scan_autopost": False,
    "meme": "off",  # 🎭 "off" | "auto" (Gemini picks) | "random" | a meme id (core.meme_library)
    "auto_approve_minutes": 60,
    # 💡 where slot ideas come from: "scan" = 📡 quét video hài từ các nguồn, "self" = 🎭 Antigravity tự nghĩ
    "idea_source": "scan",
    "make_minutes": 15,  # 🎬 video must be approved this long before the slot to post on time
    # 🐒 comedy slots ("HH:MM") that make a silent "chỉ khỉ" video (no @nguoi, no dialogue)
    "monkey_only_slots": [],
    "kids_language": "mix",  # 🧒 kids lane: "vi" | "en" | "mix" (alternate 🇻🇳 / 🇬🇧)
    "generated": {},
    "batches": {},
    # 📥 videos you sent, put in a slot: {"2026-12-08 19:00": {"id", "token", "video", "title", "item", "state"}}
    "uploads": {},
    # Flow videos moved to another slot (or to 📨 Tele) while queued/rendering: {item_id: schedule block}
    "moves": {},
}
# 🧒 Kids lane: YouTube only (Made for kids), no monkey subscribe outro, no comedy meme, logo erased only.
KIDS_DEFAULTS: dict[str, Any] = {
    "youtube_enabled": True,
    "facebook_enabled": False,
    "tiktok_enabled": False,
    "facebook_accounts": [],
    "youtube_outro": False,
    "facebook_outro": False,
    "tiktok_outro": False,
    "append_outro": False,
    "meme": "off",
    "scan_targets": ["youtube"],
}
LANE_COMEDY, LANE_KIDS = "comedy", "kids"
LANES = (LANE_COMEDY, LANE_KIDS)
LANE_LABELS = {LANE_COMEDY: "🗓 Lịch khỉ & người", LANE_KIDS: "🧒 Lịch thiếu nhi"}
_LANE: ContextVar[str] = ContextVar("publish_schedule_lane", default=LANE_COMEDY)


def current_lane() -> str:
    return _LANE.get()


@contextmanager
def lane(name: str | None):
    """Run schedule functions against one lane's config (comedy by default)."""
    token = _LANE.set(LANE_KIDS if name == LANE_KIDS else LANE_COMEDY)
    try:
        yield
    finally:
        _LANE.reset(token)


def config_file() -> Path:
    return CONFIG_FILE if current_lane() == LANE_COMEDY else CONFIG_FILE.with_name("publish_schedule_kids.json")


def item_lane(schedule: Any) -> str:
    """Lane of a schedule block stored on a draft / queue item."""
    if isinstance(schedule, dict) and (schedule.get("lane") == LANE_KIDS or schedule.get("kids")):
        return LANE_KIDS
    return LANE_COMEDY


IDEA_SOURCES = {"scan": "📡 Quét từ các nguồn", "self": "🎭 Antigravity tự nghĩ"}
UPLOAD_LEAD_MINUTES = 10  # a 📥 slot video is uploaded this early (YouTube scheduled for the exact time)
LOGO_MODES = ("remove", "sticker", "subscribe")
LOGO_MODE_LABELS = {
    "remove": "Xóa",
    "sticker": "Nhãn dán",
    "subscribe": "Nút ĐÃ ĐĂNG KÝ 🔔",
    "none": "Giữ nguyên",
}
PLATFORMS = ("youtube", "facebook", "tiktok")
PLATFORM_LABELS = {"youtube": "YouTube", "facebook": "Facebook Reels", "tiktok": "TikTok"}


def platform_enabled(config: dict[str, Any], platform: str) -> bool:
    """YouTube / Facebook default on; TikTok (browser posting, needs a login) only when switched on."""
    return bool(config.get(f"{platform}_enabled", platform != "tiktok"))


def platform_outro(config: dict[str, Any], platform: str) -> bool:
    """Whether `platform` gets the subscribe outro (YouTube falls back to the old append_outro)."""
    value = config.get(f"{platform}_outro")
    if value is None:
        return bool(config.get("append_outro", True)) if platform == "youtube" else False
    return bool(value)


def platforms_label(schedule_or_config: dict[str, Any]) -> str:
    """'YouTube + Facebook Reels (👤 Vũ + 📄 Khỉ Mốc TV)' for a schedule block (platforms list) or a config."""
    from core.facebook import captions as fb_captions

    platforms = schedule_or_config.get("platforms")
    if not isinstance(platforms, list):
        platforms = [p for p in PLATFORMS if platform_enabled(schedule_or_config, p)]
    names = []
    for platform in platforms:
        name = PLATFORM_LABELS.get(platform, platform)
        if platform == "facebook":
            accounts = facebook_accounts(schedule_or_config)
            name += f" ({' + '.join(fb_captions.account_label(a) for a in accounts)})" if accounts else ""
        names.append(name)
    return " + ".join(names) or "(chưa chọn nơi đăng)"


FB_ACCOUNTS = ("personal", "page")
# Where a video goes: "facebook" = 👤 personal profile (by hand via Telegram), "facebook_page" = 📄 Page (API).
TARGETS = ("youtube", "facebook", "facebook_page", "tiktok")
OFFSET_CHOICES = (0, 15, 30, 60, 90, 120, 180, 240)


def target_label(target: str) -> str:
    from core.facebook import captions as fb_captions

    return {
        "youtube": "▶️ YouTube",
        "facebook": f"{fb_captions.account_label('personal')} · Facebook",
        "facebook_page": f"{fb_captions.account_label('page')} · Facebook",
        "tiktok": "🎵 TikTok",
    }.get(target, target)


def post_offset(config: dict[str, Any], target: str) -> int:
    """Minutes after the slot `target` posts (0 = at the slot)."""
    offsets = config.get("post_offsets") if isinstance(config.get("post_offsets"), dict) else {}
    try:
        return max(0, int(offsets.get(target) or 0))
    except (TypeError, ValueError):
        return 0


def offset_label(minutes: int) -> str:
    if minutes <= 0:
        return "đúng giờ"
    hours, rest = divmod(int(minutes), 60)
    if not hours:
        return f"+{rest} phút"
    return f"+{hours} tiếng" + (f" {rest}" if rest else "")


def schedule_targets(settings: dict[str, Any]) -> list[str]:
    """Targets of a schedule block (or a config): YouTube, 👤 FB personal, 📄 FB Page, TikTok."""
    platforms = settings.get("platforms")
    if not isinstance(platforms, list):
        platforms = [p for p in PLATFORMS if platform_enabled(settings, p)]
    platforms = [str(p).lower() for p in platforms]
    targets = [t for t in ("youtube",) if t in platforms]
    if "facebook" in platforms:
        accounts = facebook_accounts(settings)
        targets += [t for t, a in (("facebook", "personal"), ("facebook_page", "page")) if a in accounts]
    return targets + [t for t in ("tiktok",) if t in platforms]


def target_times(schedule: dict[str, Any]) -> dict[str, datetime]:
    """Aware post time of every target of a schedule block (blocks made before ⏰ offsets: the slot)."""
    base = _aware(schedule.get("publish_at"))
    raw = schedule.get("post_at") if isinstance(schedule.get("post_at"), dict) else {}
    times = {}
    for target in schedule_targets(schedule):
        when = _aware(raw.get(target)) or base
        if when is not None:
            times[target] = when
    return times


def _aware(iso: Any) -> datetime | None:
    try:
        when = datetime.fromisoformat(str(iso))
    except (TypeError, ValueError):
        return None
    return when if when.tzinfo else when.astimezone()


def facebook_accounts(settings: dict[str, Any]) -> list[str]:
    """Which Facebook accounts a config / schedule block posts to: "personal" and/or "page".
    Older configs only had facebook_delivery: "telegram" → personal, "api" → Page."""
    raw = settings.get("facebook_accounts")
    if isinstance(raw, list):
        return [a for a in FB_ACCOUNTS if a in raw]
    return ["page"] if facebook_delivery(settings) == "api" else ["personal"]


KIDS_LANGUAGES = ("mix", "vi", "en")
KIDS_LANGUAGE_LABELS = {"mix": "🔁 Xen kẽ 🇻🇳/🇬🇧", "vi": "🇻🇳 Tiếng Việt", "en": "🇬🇧 English"}


def is_kids_lane() -> bool:
    return current_lane() == LANE_KIDS


def monkey_only_slots(config: dict[str, Any]) -> list[str]:
    slots = config.get("monkey_only_slots") if isinstance(config.get("monkey_only_slots"), list) else []
    return [s for s in slots if s in (config.get("slots") or [])]


def is_monkey_only_slot(config: dict[str, Any], publish_at: datetime) -> bool:
    """🐒 Comedy slot that makes a silent "chỉ khỉ" video instead of the khỉ + người dialogue."""
    return not is_kids_lane() and f"{publish_at:%H:%M}" in monkey_only_slots(config)


def kids_language(config: dict[str, Any]) -> str:
    value = str(config.get("kids_language") or "mix").strip().lower()
    return value if value in KIDS_LANGUAGES else "mix"


def is_kids_schedule(schedule: dict[str, Any] | None, idea: dict[str, Any] | None = None) -> bool:
    from core import kids

    return bool((schedule or {}).get("kids")) or kids.is_kids_idea(idea)


def logo_mode(settings: dict[str, Any]) -> str:
    """How the logo is hidden (mandatory). The old "none" / remove_logo=False now mean "remove"."""
    mode = str(settings.get("logo_mode") or "").strip()
    return mode if mode in LOGO_MODES else "remove"


def meme_choice(settings: dict[str, Any]) -> str:
    """🎭 meme of a config / schedule block: "off" | "auto" | "random" | a meme id."""
    return str(settings.get("meme") or "off").strip() or "off"


_SLOT_RE = re.compile(r"^\s*([01]?\d|2[0-3])\s*(?:[:hH.]\s*([0-5]\d)?)?\s*$")


def _lock() -> FileLock:
    STORAGE_DIR.mkdir(parents=True, exist_ok=True)
    return FileLock(str(config_file()) + ".lock", timeout=30)


def load_config() -> dict[str, Any]:
    data = read_json(config_file(), {})
    defaults = {**DEFAULTS, **KIDS_DEFAULTS} if is_kids_lane() else DEFAULTS
    config = {**defaults, **(data if isinstance(data, dict) else {})}
    if is_kids_lane():
        # Kids schedule is strictly YouTube-only and independent of comedy options.
        config.update(KIDS_DEFAULTS)
        raw_offsets = config.get("post_offsets") if isinstance(config.get("post_offsets"), dict) else {}
        config["post_offsets"] = {"youtube": raw_offsets["youtube"]} if "youtube" in raw_offsets else {}
    config["slots"] = sorted({s for s in config.get("slots", []) if parse_slot(s)})
    for key in ("generated", "batches", "uploads", "moves"):
        if not isinstance(config.get(key), dict):
            config[key] = {}
    return config


def update_config(**changes: Any) -> dict[str, Any]:
    with _lock():
        config = load_config()
        config.update(changes)
        config["slots"] = sorted({s for s in config.get("slots", []) if parse_slot(s)})
        write_json_atomic(config_file(), config)
        return config


def parse_slot(text: str) -> str | None:
    """'19:00' / '7h30' / '19' / '7.5' → 'HH:MM' (None when invalid)."""
    match = _SLOT_RE.match(str(text or ""))
    if not match:
        return None
    return f"{int(match.group(1)):02d}:{int(match.group(2) or 0):02d}"


def parse_slots(text: str) -> list[str]:
    """Every valid time in a message like '11:30, 19h 21:15'."""
    return [slot for part in re.split(r"[,\s;]+", text or "") if (slot := parse_slot(part))]


def _slot_key(publish_at: datetime) -> str:
    return publish_at.strftime("%Y-%m-%d %H:%M")


def auto_minutes(config: dict[str, Any]) -> int:
    try:
        return max(0, int(config.get("auto_approve_minutes") or 0))
    except (TypeError, ValueError):
        return 0


def idea_source(config: dict[str, Any]) -> str:
    source = str(config.get("idea_source") or "scan")
    return source if source in IDEA_SOURCES else "scan"


def make_minutes(config: dict[str, Any]) -> int:
    try:
        return max(0, int(config.get("make_minutes") if config.get("make_minutes") is not None
                          else DEFAULTS["make_minutes"]))
    except (TypeError, ValueError):
        return int(DEFAULTS["make_minutes"])


def approve_deadline(publish_at: datetime, config: dict[str, Any]) -> datetime:
    """🤖 chốt: the latest approval that still leaves make_minutes to render + upload before the slot."""
    return publish_at - timedelta(minutes=make_minutes(config))


def ideas_ready_at(publish_at: datetime, config: dict[str, Any]) -> datetime:
    """When the ideas should be on Telegram: the auto-approve window before chốt (auto-approve on),
    else lead_hours before the slot."""
    if auto_minutes(config) > 0:
        return approve_deadline(publish_at, config) - timedelta(minutes=auto_minutes(config))
    return publish_at - timedelta(hours=float(config.get("lead_hours") or DEFAULTS["lead_hours"]))


def generate_at(publish_at: datetime, config: dict[str, Any]) -> datetime:
    """When the writer starts (scan + write take up to WRITE_MINUTES before ideas_ready_at)."""
    ready = ideas_ready_at(publish_at, config)
    return ready - timedelta(minutes=WRITE_MINUTES) if auto_minutes(config) > 0 else ready


def upcoming_posts(config: dict[str, Any], now: datetime | None = None) -> list[tuple[datetime, datetime]]:
    """(publish_at, generate_at) for every slot's next occurrence, soonest first (local time)."""
    now = now or datetime.now()
    result = []
    for slot in config.get("slots", []):
        hour, minute = map(int, slot.split(":"))
        publish_at = now.replace(hour=hour, minute=minute, second=0, microsecond=0)
        if publish_at <= now:
            publish_at += timedelta(days=1)
        result.append((publish_at, generate_at(publish_at, config)))
    return sorted(result)


def due_posts(config: dict[str, Any], now: datetime | None = None) -> list[datetime]:
    """Posts whose ideas should be generated now and haven't been yet."""
    if not config.get("enabled"):
        return []
    now = now or datetime.now()
    generated = config.get("generated", {})
    uploads = config.get("uploads", {})  # a slot holding a 📥 video you sent needs no ideas
    return [
        publish_at
        for publish_at, generate_at in upcoming_posts(config, now)
        if generate_at <= now and _slot_key(publish_at) not in generated and _slot_key(publish_at) not in uploads
    ]


def mark_generated(publish_at: datetime) -> None:
    with _lock():
        config = load_config()
        generated = dict(config.get("generated", {}))
        generated[_slot_key(publish_at)] = datetime.now().isoformat(timespec="seconds")
        # keep two weeks of history
        cutoff = _slot_key(datetime.now() - timedelta(days=14))
        config["generated"] = {k: v for k, v in generated.items() if k >= cutoff}
        write_json_atomic(config_file(), config)


def record_batch(publish_at: datetime, draft_ids: list[str], topic: dict[str, Any] | None = None) -> None:
    """Remember which drafts were offered for a slot (the auto-approve clock starts at the first).

    `topic` (from core.idea_bank.choose_topic) is kept so "🔄 Thêm ý khác" stays on the same topic.
    """
    with _lock():
        config = load_config()
        batches = dict(config["batches"])
        key = _slot_key(publish_at)
        batch = dict(batches.get(key) or {})
        batch.setdefault("sent_at", datetime.now().isoformat(timespec="seconds"))
        if topic and not batch.get("topic"):
            batch["topic"] = {k: topic.get(k) for k in ("topic", "source", "label", "entry_id")}
        batch["publish_at"] = publish_at.astimezone().isoformat(timespec="seconds")
        batch["draft_ids"] = list(dict.fromkeys([*batch.get("draft_ids", []), *draft_ids]))
        batch.setdefault("approved", None)
        batches[key] = batch
        cutoff = _slot_key(datetime.now() - timedelta(days=14))
        config["batches"] = {k: v for k, v in batches.items() if k >= cutoff}
        write_json_atomic(config_file(), config)


def batch_topic(publish_at: datetime) -> dict[str, Any] | None:
    """The topic already used for this slot's ideas, if any."""
    batch = load_config()["batches"].get(_slot_key(publish_at)) or {}
    topic = batch.get("topic")
    return topic if isinstance(topic, dict) and topic.get("topic") else None


def mark_batch_approved(publish_at_iso: str, how: str) -> None:
    """how: 'manual' | 'auto' | 'none' (every idea was skipped)."""
    with _lock():
        config = load_config()
        key = _slot_key(datetime.fromisoformat(publish_at_iso).astimezone().replace(tzinfo=None))
        if key in config["batches"]:
            config["batches"][key]["approved"] = how
            write_json_atomic(config_file(), config)


def batch_auto_at(batch: dict[str, Any], config: dict[str, Any]) -> datetime | None:
    """When an unapproved batch is auto-approved: the slot's 🤖 chốt (slot − make_minutes), so the
    video is ready on time. Ideas that arrived after chốt are approved right away. None = auto off."""
    minutes = auto_minutes(config)
    if minutes <= 0:
        return None
    publish_at = _local(batch.get("publish_at"))
    if publish_at is not None:
        return approve_deadline(publish_at, config)
    sent_at = _local(batch.get("sent_at"))  # very old batches without publish_at
    return sent_at + timedelta(minutes=minutes) if sent_at else None


def overdue_batches(config: dict[str, Any], now: datetime | None = None) -> list[dict[str, Any]]:
    """Unapproved batches whose 🤖 chốt has come (auto_approve_minutes 0 disables auto-approval)."""
    now = now or datetime.now()
    result = []
    for batch in config.get("batches", {}).values():
        if not isinstance(batch, dict) or batch.get("approved") or not batch.get("draft_ids"):
            continue
        auto_at = batch_auto_at(batch, config)
        if auto_at is not None and now >= auto_at:
            result.append(batch)
    return result


def _local(iso: Any) -> datetime | None:
    try:
        when = datetime.fromisoformat(str(iso))
    except (TypeError, ValueError):
        return None
    return when.astimezone().replace(tzinfo=None) if when.tzinfo else when


def _worker_running() -> bool:
    """True while main.py is rendering the queue (it holds the process lock)."""
    from filelock import Timeout

    from core.storage import PROCESS_LOCK_FILE

    try:
        with FileLock(str(PROCESS_LOCK_FILE), timeout=0):
            return False
    except Timeout:
        return True
    except OSError:
        return False


def slot_plan(
    config: dict[str, Any] | None = None, now: datetime | None = None, days: int = 2
) -> list[dict[str, Any]]:
    """Which video goes out in which slot, today and the next days (📅 Xem lịch video).

    One row per post time, soonest first: the daily slots (when the schedule is on) plus any slot
    that already has ideas or a queued video. Row "state":
      waiting   no idea yet — Gemini writes them at generate_at
      writing   ideas are being written (generation time passed)
      choosing  ideas sent, waiting for 🗓 Duyệt (auto-approve at auto_at)
      queued    approved, in the video queue at queue_pos ("rendering" when it is being made now)
      published / failed   posted (report statuses) / posting failed
      done      video made, no publish report yet
      ready     📥 a video you sent, uploaded UPLOAD_LEAD_MINUTES before the slot ("posting" meanwhile)
      skipped   every idea was ❌ skipped
      missed    the time passed with no video
    """
    from core import storage

    config = config or load_config()
    now = now or datetime.now()
    start = now.replace(hour=0, minute=0, second=0, microsecond=0)
    end = start + timedelta(days=max(1, days))
    drafts = {
        d["id"]: d for d in storage.read_json(storage.DRAFTS_FILE, [])
        if isinstance(d, dict) and d.get("id")
    }
    queue = [q for q in storage.read_json(storage.APPROVED_QUEUE_FILE, []) if isinstance(q, dict)]
    queue_pos = {q.get("id"): pos for pos, q in enumerate(queue, 1)}
    queue_items = {q.get("id"): q for q in queue}
    reports: dict[str, dict[str, Any]] = {}
    for report in storage.read_json(storage.PUBLISH_REPORTS_FILE, []):  # newest first
        if isinstance(report, dict) and report.get("item_id"):
            reports.setdefault(str(report["item_id"]), report)

    rows: dict[str, dict[str, Any]] = {}

    def row(when: datetime) -> dict[str, Any]:
        return rows.setdefault(_slot_key(when), {"publish_at": when, "ids": []})

    if config.get("enabled"):
        for day in range(max(1, days)):
            for slot in config.get("slots", []):
                hour, minute = map(int, slot.split(":"))
                row(start + timedelta(days=day, hours=hour, minutes=minute))
    for key, batch in config.get("batches", {}).items():
        try:
            when = datetime.strptime(key, "%Y-%m-%d %H:%M")
        except ValueError:
            continue
        if start <= when < end and isinstance(batch, dict):
            entry = row(when)
            entry["batch"] = batch
            entry["ids"] += [i for i in batch.get("draft_ids", []) if i not in entry["ids"]]
    for key, upload in config.get("uploads", {}).items():  # 📥 videos you sent
        try:
            when = datetime.strptime(key, "%Y-%m-%d %H:%M")
        except ValueError:
            continue
        if start <= when < end and isinstance(upload, dict):
            row(when)["upload"] = upload
    for item in queue:
        schedule = item.get("schedule") or {}
        if schedule.get("now") or schedule.get("manual"):  # 🚀 Đăng ngay / 📨 out of the schedule
            continue
        if item_lane(schedule) != current_lane():  # the other schedule's video
            continue
        when = _local((item.get("schedule") or {}).get("publish_at"))
        if when and start <= when < end:
            entry = row(when.replace(second=0, microsecond=0))
            if item.get("id") not in entry["ids"]:
                entry["ids"].append(item.get("id"))

    worker = None
    plan = []
    for _, entry in sorted(rows.items()):
        publish_at = entry["publish_at"]
        batch = entry.get("batch") or {}
        result: dict[str, Any] = {
            "publish_at": publish_at,
            "generate_at": generate_at(publish_at, config),
            "title": "",
            "score": None,
            "platforms": platforms_label(config),
            "candidates": [],
            # ⏰ when each target posts (config offsets; a chosen video uses its own schedule block)
            "times": {
                t: (publish_at + timedelta(minutes=post_offset(config, t))) for t in schedule_targets(config)
            },
        }
        upload = entry.get("upload")
        if isinstance(upload, dict):  # 📥 a video you sent holds this slot
            item = upload.get("item") if isinstance(upload.get("item"), dict) else {}
            schedule = item.get("schedule") if isinstance(item.get("schedule"), dict) else {}
            result.update(title=str(upload.get("title") or ""), item_id=upload.get("id"), upload=True)
            if schedule:
                result["platforms"] = platforms_label(schedule)
                result["times"] = {
                    t: when.astimezone().replace(tzinfo=None) for t, when in target_times(schedule).items()
                }
            report = reports.get(str(upload.get("id")))
            if report:
                _report_state(result, report)
            else:
                result["state"] = "posting" if upload.get("state") == "posting" else "ready"
            plan.append(result)
            continue
        chosen = next(
            (
                i for i in entry["ids"]
                if i in queue_pos or (drafts.get(i) or {}).get("state") in {"approved", "processed"}
            ),
            None,
        )
        if chosen:
            source = queue_items.get(chosen) or drafts.get(chosen) or {}
            idea = source.get("idea") if isinstance(source.get("idea"), dict) else {}
            result.update(title=str(idea.get("title") or chosen), score=viral_score(idea), item_id=chosen)
            if isinstance(source.get("schedule"), dict):
                result["platforms"] = platforms_label(source["schedule"])
                result["times"] = {
                    t: when.astimezone().replace(tzinfo=None) for t, when in target_times(source["schedule"]).items()
                }
            report = reports.get(chosen)
            if chosen in queue_pos:
                pos = queue_pos[chosen]
                if pos == 1:
                    worker = _worker_running() if worker is None else worker
                result.update(state="rendering" if pos == 1 and worker else "queued", queue_pos=pos)
            elif report:
                _report_state(result, report)
            else:
                result["state"] = "done"
        elif batch.get("approved") in {"none", "replaced"}:
            result["state"] = "skipped"
        elif entry["ids"]:
            pending = [drafts[i] for i in entry["ids"] if (drafts.get(i) or {}).get("state") == "pending"]
            if pending:
                result["state"] = "choosing"
                result["candidates"] = [
                    (str(d["idea"].get("title") or d["id"]), viral_score(d["idea"]))
                    for d in pending if isinstance(d.get("idea"), dict)
                ]
                auto_at = batch_auto_at({"publish_at": publish_at.isoformat(), **batch}, config)
                if auto_at is not None:
                    result["auto_at"] = auto_at
            else:
                result["state"] = "skipped"
        elif publish_at <= now:
            result["state"] = "missed"
        elif result["generate_at"] <= now:
            result["state"] = "writing"
        else:
            result["state"] = "waiting"
        plan.append(result)
    return plan


def _report_state(result: dict[str, Any], report: dict[str, Any]) -> None:
    """published (something went out / is ⏰ waiting / was 📨 sent) or failed, from a publish report."""
    statuses = report.get("statuses") if isinstance(report.get("statuses"), dict) else {}
    result["statuses"] = statuses
    ok = [
        p for p, s in statuses.items()
        if isinstance(s, dict) and (s.get("success") or s.get("manual") or s.get("pending"))
    ]
    result["state"] = "published" if ok else "failed"
    result["posted_to"] = ok
    if not ok:
        first = next((s for s in statuses.values() if isinstance(s, dict)), {})
        result["error"] = str(first.get("error") or first.get("message") or report.get("error") or "")


def viral_score(idea: dict[str, Any]) -> float:
    try:
        return float(idea.get("viral_score"))
    except (TypeError, ValueError):
        return 0.0


def pick_best(drafts: list[dict[str, Any]]) -> dict[str, Any] | None:
    """Highest Gemini viral_score among still-pending drafts (first one wins a tie)."""
    pending = [d for d in drafts if d.get("state") == "pending" and isinstance(d.get("idea"), dict)]
    if not pending:
        return None
    return max(pending, key=lambda d: viral_score(d["idea"]))  # max keeps the first on ties


def schedule_for(publish_at: datetime, config: dict[str, Any] | None = None) -> dict[str, Any]:
    """The "schedule" block stored on a draft / queue item."""
    config = config or load_config()
    kids_video = is_kids_lane()
    platforms = ["youtube"] if kids_video else ([p for p in PLATFORMS if platform_enabled(config, p)] or ["youtube"])
    accounts = [] if kids_video else facebook_accounts(config)
    # 🧒 kids slot: YouTube only (Made for kids), no monkey subscribe outro, no comedy meme, logo erased only
    outro = {p: platform_outro(config, p) and not kids_video for p in platforms}
    return {
        **({"lane": LANE_KIDS, "kids": True} if kids_video else {}),
        "publish_at": publish_at.astimezone().isoformat(timespec="seconds"),
        "platforms": platforms,
        "facebook_delivery": "telegram" if "personal" in accounts else "api",
        "facebook_accounts": accounts,
        "remove_logo": True,
        "logo_mode": "remove" if kids_video else logo_mode(config),
        "outro": outro,
        "append_outro": any(outro.values()),  # read by older code / reports
        "meme": "off" if kids_video else meme_choice(config),
        "post_at": {
            target: (publish_at + timedelta(minutes=post_offset(config, target))).astimezone().isoformat(timespec="seconds")
            for target in schedule_targets({**config, "platforms": platforms, "facebook_accounts": accounts})
        },
    }



# 🚀 Đăng ngay: which targets a video goes to, packed in a small int for Telegram callback data.
TARGET_BITS = {"youtube": 1, "facebook": 2, "facebook_page": 4, "tiktok": 8}


def scan_targets(config: dict[str, Any]) -> list[str]:
    """Targets of 🔍 Quét / 🚀 Đăng ngay: its own choice, else the ones on in 🗓 Lịch đăng (YouTube if none)."""
    raw = config.get("scan_targets")
    if isinstance(raw, list):
        picked = [t for t in TARGETS if t in raw]
        if picked:
            return picked
    return schedule_targets(config) or ["youtube"]


def targets_mask(targets: Any) -> int:
    return sum(bit for target, bit in TARGET_BITS.items() if target in targets)


def mask_targets(mask: int) -> list[str]:
    return [target for target in TARGETS if int(mask) & TARGET_BITS[target]]


def targets_schedule(targets: list[str], publish_at: datetime, config: dict[str, Any] | None = None,
                     offsets: bool = True) -> dict[str, Any]:
    """Schedule block posting to exactly `targets` at `publish_at` (+ each target's ⏰ offset).
    In the kids lane, targets are always restricted to YouTube only."""
    config = dict(config or load_config())
    if is_kids_lane():
        targets = ["youtube"]
    platforms = [p for p in PLATFORMS if p in targets or (p == "facebook" and "facebook_page" in targets)]
    accounts = [] if is_kids_lane() else [a for t, a in (("facebook", "personal"), ("facebook_page", "page")) if t in targets]
    config.update({f"{p}_enabled": p in platforms for p in PLATFORMS})
    config.update(facebook_accounts=accounts if is_kids_lane() else (accounts or ["personal"]))
    if not offsets:
        config["post_offsets"] = {}
    block = schedule_for(publish_at, config)
    block["platforms"] = platforms  # schedule_for falls back to YouTube when nothing is on
    return block


def now_schedule(targets: list[str], config: dict[str, Any] | None = None,
                 now: datetime | None = None) -> dict[str, Any]:
    """Schedule block for 🚀 Đăng ngay: post to the chosen targets as soon as the video is ready —
    same pipeline as a slot (logo off, meme, outro, 📄 Page hook-first + own caption), no ⏰ offsets."""
    block = targets_schedule(targets, now or datetime.now().astimezone(), config, offsets=False)
    block["now"] = True
    return block


def shift_schedule(schedule: dict[str, Any], publish_at: datetime) -> dict[str, Any]:
    """The same block moved to another slot: every target keeps its ⏰ offset from the slot."""
    new = publish_at if publish_at.tzinfo else publish_at.astimezone()
    old = _aware(schedule.get("publish_at")) or new
    delta = new - old
    raw = schedule.get("post_at") if isinstance(schedule.get("post_at"), dict) else {}
    post_at = {t: (when + delta).isoformat(timespec="seconds") for t, v in raw.items() if (when := _aware(v))}
    block = {k: v for k, v in schedule.items() if k not in {"manual", "now"}}
    block.update(publish_at=new.isoformat(timespec="seconds"), post_at=post_at)
    return block


# ---------------------------------------------------------------- 📥 videos in slots / 🔁 swap

class SlotError(RuntimeError):
    """A slot change that can't be done (time passed, the video already went out…)."""


def slot_times(config: dict[str, Any] | None = None, now: datetime | None = None, days: int = 2,
               limit: int = 8) -> list[datetime]:
    """The next daily post times (today, tomorrow), soonest first."""
    config = config or load_config()
    now = now or datetime.now()
    start = now.replace(hour=0, minute=0, second=0, microsecond=0)
    times = []
    for day in range(days):
        for slot in config.get("slots", []):
            hour, minute = map(int, slot.split(":"))
            when = start + timedelta(days=day, hours=hour, minutes=minute)
            if when > now:
                times.append(when)
    return sorted(times)[:limit]


def slot_occupants(config: dict[str, Any] | None = None, now: datetime | None = None) -> dict[datetime, dict[str, Any]]:
    """{slot: who is in it} for today and tomorrow. "movable": a 📥 video waiting for its time or a
    Flow video queued / being made; posted (or posting) videos stay where they are."""
    from core import storage

    config = config or load_config()
    queue = {q.get("id"): q for q in storage.read_json(storage.APPROVED_QUEUE_FILE, []) if isinstance(q, dict)}
    result = {}
    for row in slot_plan(config, now, days=2):
        state = row["state"]
        if state not in {"ready", "posting", "queued", "rendering", "done", "published"}:
            continue
        kind = "upload" if row.get("upload") else "flow"
        occupant = {
            "kind": kind, "id": row.get("item_id"), "title": row.get("title") or "",
            "key": _slot_key(row["publish_at"]), "state": state,
            "movable": state in {"ready", "queued", "rendering"},
        }
        if kind == "flow":
            schedule = (queue.get(row.get("item_id")) or {}).get("schedule")
            if not isinstance(schedule, dict):
                occupant["movable"] = False
            occupant["schedule"] = schedule
        result[row["publish_at"]] = occupant
    return result


def next_free_slot(after: datetime, occupants: dict[datetime, dict[str, Any]],
                   config: dict[str, Any] | None = None, now: datetime | None = None) -> datetime | None:
    """The next post time later the same day with no video in it (None: the day is full)."""
    now = now or datetime.now()
    for when in slot_times(config, now, days=2, limit=50):
        if when.date() == after.date() and when > after and when not in occupants:
            return when
    return None


def _relocate(moves: list[tuple[dict[str, Any], datetime | None]], now: datetime) -> list[dict[str, Any]]:
    """Move occupants to new slots (None: out of the schedule → 📨 Telegram). Returns the 📥 uploads
    that left the schedule (the caller sends them to Telegram); Flow videos sent out that way are
    flagged "manual" and go to Telegram when they are made."""
    from core import storage

    out: list[dict[str, Any]] = []
    flow_updates: list[tuple[str, dict[str, Any]]] = []
    with _lock():
        config = load_config()
        popped = {
            occ["key"]: config["uploads"].pop(occ["key"], None) for occ, _ in moves if occ["kind"] == "upload"
        }
        for occ, dest in moves:
            dest_key = _slot_key(dest) if dest else None
            if occ["kind"] == "upload":
                upload = popped.get(occ["key"])
                if upload is None:
                    continue
                if dest is None:
                    out.append(upload)
                    continue
                upload["item"]["schedule"] = shift_schedule(upload["item"]["schedule"], dest)
                config["uploads"][dest_key] = upload
                _replace_pending_batch(config, dest_key)
                continue
            old = occ.get("schedule") or {}
            if dest is None:
                schedule = {**old, "manual": True}
            else:
                schedule = shift_schedule(old, dest)
            config["moves"][occ["id"]] = schedule
            flow_updates.append((occ["id"], schedule))
            source = config["batches"].get(occ["key"])
            how = "manual"
            if isinstance(source, dict):
                source["draft_ids"] = [i for i in source.get("draft_ids", []) if i != occ["id"]]
                how = source.get("approved") or "manual"
            if dest_key:
                batch = config["batches"].setdefault(dest_key, {"sent_at": now.isoformat(timespec="seconds")})
                batch["publish_at"] = schedule["publish_at"]
                batch["draft_ids"] = list(dict.fromkeys([*batch.get("draft_ids", []), occ["id"]]))
                batch["approved"] = how
                config["generated"][dest_key] = now.isoformat(timespec="seconds")
        write_json_atomic(config_file(), config)
    for item_id, schedule in flow_updates:
        storage.update_item_schedule(item_id, schedule)
    return out


def _replace_pending_batch(config: dict[str, Any], key: str) -> None:
    """Ideas still waiting for 🗓 Duyệt in a slot that just got a video: no auto-approve any more."""
    batch = config["batches"].get(key)
    if isinstance(batch, dict) and not batch.get("approved"):
        batch["approved"] = "replaced"


def unassign_upload(item_id: str) -> bool:
    """Take a 📥 video out of its slot (it is being posted right now instead)."""
    with _lock():
        config = load_config()
        keys = [k for k, u in config["uploads"].items() if u.get("id") == item_id and u.get("state") == "waiting"]
        for key in keys:
            config["uploads"].pop(key)
        if keys:
            write_json_atomic(config_file(), config)
    return bool(keys)


def assign_upload(record: dict[str, Any], publish_at: datetime, now: datetime | None = None) -> dict[str, Any]:
    """Put a 📥 video (record: id, token, video, title, item) in a slot. A video already there is
    pushed to the next free slot that day — or out to 📨 Telegram when the day is full.
    Returns {"bumped": occupant | None, "bumped_to": slot | None, "manual": [uploads to send]}."""
    now = now or datetime.now()
    publish_at = publish_at.replace(second=0, microsecond=0)
    if publish_at <= now:
        raise SlotError("Giờ đó đã qua.")
    unassign_upload(record["id"])
    config = load_config()
    occupants = slot_occupants(config, now)
    occupant = occupants.get(publish_at)
    if occupant and not occupant["movable"]:
        raise SlotError(f"Khung {describe_time(publish_at.astimezone().isoformat())} đã đăng / đang đăng video "
                        f"“{occupant['title']}” — không đổi được nữa.")
    bumped_to, manual = None, []
    if occupant:
        bumped_to = next_free_slot(publish_at, occupants, config, now)
        manual = _relocate([(occupant, bumped_to)], now)
    key = _slot_key(publish_at)
    with _lock():
        config = load_config()
        config["uploads"][key] = {**record, "state": "waiting", "assigned_at": now.isoformat(timespec="seconds")}
        _replace_pending_batch(config, key)
        cutoff = _slot_key(now - timedelta(days=14))
        config["uploads"] = {k: v for k, v in config["uploads"].items() if k >= cutoff}
        write_json_atomic(config_file(), config)
    return {"bumped": occupant, "bumped_to": bumped_to, "manual": manual}


def assign_flow_to_slot(draft_id: str, publish_at: datetime, now: datetime | None = None) -> dict[str, Any]:
    """Put a Flow draft into a slot of the active lane (bumping any movable video already there
    to the next free slot that day, or out to Telegram). Enqueues the draft for rendering."""
    from core import storage

    now = now or datetime.now()
    publish_at = publish_at.replace(second=0, microsecond=0)
    if publish_at <= now:
        raise SlotError("Giờ đó đã qua.")
    config = load_config()
    occupants = slot_occupants(config, now)
    occupant = occupants.get(publish_at)
    if occupant and occupant.get("id") != draft_id and not occupant["movable"]:
        raise SlotError(f"Khung {describe_time(publish_at.astimezone().isoformat())} đã đăng / đang đăng video "
                        f"“{occupant['title']}” — không đổi được nữa.")
    schedule = schedule_for(publish_at, config)
    pos = storage.enqueue_draft_with_options(draft_id, publish=False, notify_progress=True, schedule=schedule)
    if pos <= 0:
        raise SlotError("Kịch bản không còn khả dụng.")
    bumped_to, manual = None, []
    if occupant and occupant.get("id") != draft_id:
        bumped_to = next_free_slot(publish_at, occupants, config, now)
        manual = _relocate([(occupant, bumped_to)], now)
    key = _slot_key(publish_at)
    with _lock():
        config = load_config()
        batch = config["batches"].setdefault(key, {"sent_at": now.isoformat(timespec="seconds")})
        batch["publish_at"] = schedule["publish_at"]
        batch["draft_ids"] = list(dict.fromkeys([*batch.get("draft_ids", []), draft_id]))
        batch["approved"] = "manual"
        config["generated"][key] = now.isoformat(timespec="seconds")
        cutoff = _slot_key(now - timedelta(days=14))
        config["batches"] = {k: v for k, v in config["batches"].items() if k >= cutoff}
        config["generated"] = {k: v for k, v in config["generated"].items() if k >= cutoff}
        write_json_atomic(config_file(), config)
    return {
        "pos": pos,
        "schedule": schedule,
        "bumped": occupant if (occupant and occupant.get("id") != draft_id) else None,
        "bumped_to": bumped_to,
        "manual": manual,
    }


def swap_slots(a: datetime, b: datetime, now: datetime | None = None) -> dict[str, Any]:
    """🔁 Exchange the videos of two slots (one may be empty: the video just moves)."""
    now = now or datetime.now()
    occupants = slot_occupants(load_config(), now)
    first, second = occupants.get(a), occupants.get(b)
    if not first and not second:
        raise SlotError("Cả hai khung đều chưa có video.")
    for occupant in (first, second):
        if occupant and not occupant["movable"]:
            raise SlotError(f"Video “{occupant['title']}” đã đăng / đang đăng — không đổi được nữa.")
    if min(a, b) <= now:
        raise SlotError("Giờ đó đã qua.")
    moves = [(occ, dest) for occ, dest in ((first, b), (second, a)) if occ]
    _relocate(moves, now)
    return {"a": first, "b": second}


def due_uploads(now: datetime | None = None) -> list[tuple[str, dict[str, Any]]]:
    """📥 slot videos to upload now (UPLOAD_LEAD_MINUTES before their slot)."""
    now = now or datetime.now()
    lead = timedelta(minutes=UPLOAD_LEAD_MINUTES)
    due = []
    for key, upload in load_config()["uploads"].items():
        try:
            when = datetime.strptime(key, "%Y-%m-%d %H:%M")
        except ValueError:
            continue
        if upload.get("state") == "waiting" and when - lead <= now:
            due.append((key, upload))
    return sorted(due)


def mark_upload(key: str, **fields: Any) -> None:
    with _lock():
        config = load_config()
        if key in config["uploads"]:
            config["uploads"][key].update(fields)
            write_json_atomic(config_file(), config)


def apply_move(item: dict[str, Any]) -> dict[str, Any]:
    """A Flow video moved (🔁) while it was being made: its new schedule block (consumed once)."""
    with lane(item_lane(item.get("schedule"))), _lock():
        config = load_config()
        schedule = config["moves"].pop(str(item.get("id")), None)
        if schedule is not None:
            write_json_atomic(config_file(), config)
    return {**item, "schedule": schedule} if isinstance(schedule, dict) else item


def manual_captions(idea: dict[str, Any], targets: list[str]) -> list[tuple[str, str]]:
    """(label, copy-ready text) of every target, for posting by hand."""
    from core.facebook import captions as fb_captions

    posts = idea.get("social_posts") or {}
    result = []
    for target in targets:
        if target == "facebook":
            text = format_facebook_manual_caption(idea)
        elif target == "facebook_page":
            text = fb_captions.full_text(fb_captions.page_post(idea, fb_captions.personal_post(idea)))
        else:
            post = posts.get(target) or {}
            parts = [str(post.get("title") or "") if target == "youtube" else "",
                     str(post.get("caption") or ""), str(post.get("hashtags") or "")]
            text = "\n\n".join(p.strip() for p in parts if p.strip()) or str(idea.get("title") or "")
        result.append((target_label(target), text))
    return result

def facebook_delivery(settings: dict[str, Any]) -> str:
    """'telegram' (send ready video + caption/hashtags to Telegram for manual posting) or 'api'."""
    return "api" if str(settings.get("facebook_delivery") or "").strip().lower() == "api" else "telegram"


def format_facebook_manual_caption(idea: dict[str, Any]) -> str:
    """Copy-ready caption + hashtags for manual Facebook Reels posting."""
    from core.facebook import captions as fb_captions
    from core.social_uploader import _append_tags

    social_posts = idea.get("social_posts") or {}
    fb_post = social_posts.get("facebook") or {}
    yt_post = social_posts.get("youtube") or {}
    title = str(fb_post.get("title") or idea.get("title") or "").strip()
    caption = str(fb_post.get("caption") or idea.get("caption") or yt_post.get("caption") or "").strip()
    if title and caption and title != caption and not caption.startswith(title):
        body = f"{title}\n\n{caption}".strip()
    else:
        body = caption or title
    body = fb_captions._strip_tags(body) or body
    return _append_tags(body, fb_captions.facebook_hashtags("personal"))


def describe_time(iso: str) -> str:
    """'19:00 hôm nay' / '07:30 ngày mai' / '19:00 25/11'."""
    when = datetime.fromisoformat(iso).astimezone().replace(tzinfo=None)
    today = datetime.now().date()
    day = (
        "hôm nay" if when.date() == today
        else "ngày mai" if when.date() == today + timedelta(days=1)
        else when.strftime("%d/%m")
    )
    return f"{when:%H:%M} {day}"


def youtube_publish_at(schedule: dict[str, Any], now: datetime | None = None) -> datetime | None:
    """UTC publish time for YouTube (slot + its ⏰ offset), or None when it already passed (publish right away)."""
    raw = schedule.get("post_at") if isinstance(schedule.get("post_at"), dict) else {}
    when = _aware(raw.get("youtube")) or _aware(schedule.get("publish_at"))
    if when is None:
        return None
    now = now or datetime.now(timezone.utc)
    # YouTube needs publishAt comfortably in the future.
    return when.astimezone(timezone.utc) if when - now > timedelta(minutes=2) else None


def clean_merged_path(video_path: Path) -> Path:
    """Where the merge of the logo-free scene clips goes: "<stem>-nologo.mp4" next to the video."""
    from core.watermark import NOLOGO_SUFFIX

    return Path(video_path).with_name(f"{Path(video_path).stem}{NOLOGO_SUFFIX}.mp4")


def prepare_video(
    video_path: Path, schedule: dict[str, Any], scene_clips: list[Path] | None = None
) -> Path:
    """The video without the Gemini sparkle — erased or covered with the sticker, as the schedule
    prefers (the other way, then a forced sticker, as fallbacks).

    With several scene clips (Flow renders one per scene) the logo is removed from EACH clip first
    and the clean clips are merged — every clip gets its own logo search. Raises
    LogoNotRemovedError when a clip (or the single video) can't be cleaned: the slot is then
    reported as failed instead of posting the logo."""
    from core.watermark import LogoNotRemovedError, crop_veo_logo, ensure_logo_free, is_logo_free

    # 🧒 kids: erase only — the fallback sticker is the monkey & man one
    prefer = "remove_only" if schedule.get("kids") else logo_mode(schedule)
    crop_veo = bool(schedule.get("crop_veo"))
    clips = [Path(c) for c in (scene_clips or []) if Path(c).is_file()]
    if len(clips) < 2 or is_logo_free(video_path):
        try:
            cleaned = ensure_logo_free(video_path, prefer=prefer)
        except LogoNotRemovedError:
            if not crop_veo:
                raise
            return crop_veo_logo(video_path)
        return crop_veo_logo(cleaned) if crop_veo else cleaned
    from core.flow_runner import merge_clips

    clean_clips = []
    for index, clip in enumerate(clips, start=1):
        try:
            clean_clips.append(ensure_logo_free(clip, prefer=prefer))
        except LogoNotRemovedError as exc:
            if not crop_veo:
                raise LogoNotRemovedError(f"Cảnh {index} ({clip.name}): {exc}") from exc
            clean_clips.append(crop_veo_logo(clip))
    merged = merge_clips(clean_clips, clean_merged_path(video_path))
    if merged is None:
        raise LogoNotRemovedError(
            "Đã xóa logo từng cảnh nhưng ffmpeg không ghép lại được các cảnh nên CHƯA ĐĂNG."
        )
    LOGGER.info("Đã xóa logo %d cảnh rồi ghép: %s", len(clean_clips), merged.name)
    return crop_veo_logo(merged) if crop_veo else merged


def add_meme(
    video_path: Path, schedule: dict[str, Any], idea: dict[str, Any] | None = None
) -> tuple[Path, dict[str, Any] | None]:
    """🎭 Splice the schedule's meme in right after the funniest moment (core.meme_library).

    Returns (video, info): info None when no meme is wanted / the library is empty, {"error"} when
    splicing failed (the video then goes out without a meme), else {"name", "at", "reason"}."""
    choice = meme_choice(schedule)
    if choice == "off":
        return video_path, None
    from core import meme_library

    try:
        plan = meme_library.plan_meme(Path(video_path), choice, idea)
        if plan is None:
            return video_path, None
        output = meme_library.insert_meme(Path(video_path), meme_library.meme_path(plan["meme"]), plan["at"])
        meme_library.mark_used(plan["meme"]["id"])
    except Exception as exc:  # noqa: BLE001 — a meme is a bonus: never block the post
        LOGGER.warning("Không chèn được meme (%s); đăng không có meme.", exc)
        return video_path, {"error": str(exc)[:200]}
    return output, {"name": plan["meme"]["name"], "at": plan["at"], "reason": plan.get("reason") or ""}


def erase_logo_if_any(video_path: Path) -> Path:
    """📥 imported video where 🤖 Antigravity saw the ✦ sparkle: erase it (never a sticker on your
    own video); when it can't be found / erased the video goes out as it is."""
    from core.watermark import LogoNotRemovedError, ensure_logo_free

    try:
        return ensure_logo_free(Path(video_path), prefer="remove_only")
    except LogoNotRemovedError as exc:
        LOGGER.warning("Không xóa được logo ✦ của video import %s (%s); đăng nguyên bản.", Path(video_path).name, exc)
        return Path(video_path)


def add_planned_meme(video_path: Path, plan: dict[str, Any]) -> tuple[Path, dict[str, Any] | None]:
    """🎭 The meme 🤖 Antigravity picked for an imported video, spliced in at its second
    (snapped to the nearest pause). Never blocks the post: on a problem → {"error"} and no meme."""
    from core import meme_library

    meme = meme_library.get_meme(str(plan.get("meme_id") or ""))
    if meme is None:
        return video_path, {"error": "meme đã bị xóa khỏi kho"}
    try:
        at = float(plan.get("at") or 0)
        try:
            at = meme_library.snap_to_pause(at, meme_library.pauses(Path(video_path)))
        except Exception:  # noqa: BLE001 — keep Antigravity's second
            pass
        output = meme_library.insert_meme(Path(video_path), meme_library.meme_path(meme), at)
        meme_library.mark_used(meme["id"])
    except Exception as exc:  # noqa: BLE001 — a meme is a bonus: never block the post
        LOGGER.warning("Không chèn được meme %s (%s); đăng không có meme.", meme.get("name"), exc)
        return video_path, {"error": str(exc)[:200]}
    return output, {"name": meme["name"], "at": round(at, 2), "reason": str(plan.get("reason") or "🤖 Antigravity chọn")}


def wants_outro(schedule: dict[str, Any], platform: str) -> bool:
    """Per-platform outro of a schedule block; blocks queued before per-platform outros use
    their single append_outro flag for every platform (the old behaviour)."""
    outro = schedule.get("outro")
    if isinstance(outro, dict):
        return bool(outro.get(platform, False))
    return bool(schedule.get("append_outro", True))


def add_outro(video_path: Path, schedule: dict[str, Any]) -> tuple[Path, bool]:
    """Append the cleaned subscribe outro (core.youtube.outro); on any problem post without it.
    Videos shorter than MIN_YOUTUBE_OUTRO_SECONDS (15s) skip the YouTube subscribe outro."""
    if not schedule.get("append_outro", True):
        return video_path, False
    from core.youtube.outro import MIN_YOUTUBE_OUTRO_SECONDS, OUTRO_SUFFIX, append_outro, video_duration

    if OUTRO_SUFFIX in video_path.stem:
        return video_path, True

    platform = str(schedule.get("platform") or "youtube").lower()
    if platform == "youtube":
        duration = video_duration(video_path)
        if duration is not None and 0 < duration < MIN_YOUTUBE_OUTRO_SECONDS:
            LOGGER.info(
                "Video '%s' dài %.1fs (< %.0fs) — đăng YouTube không ghép outro mời đăng ký.",
                video_path.name, duration, MIN_YOUTUBE_OUTRO_SECONDS,
            )
            return video_path, False
    try:
        return append_outro(video_path), True
    except Exception as exc:  # noqa: BLE001
        LOGGER.warning("Không ghép được outro (%s); đăng không có outro.", exc)
        return video_path, False


class PostJobError(RuntimeError):
    """A target cannot get its video / caption ready (the other targets still go out)."""


def build_post_job(
    target: str,
    item: dict[str, Any],
    paths: dict[str, tuple[Path, bool]],
    meme_info: dict[str, Any] | None,
    clean_path: Path,
    personal_too: bool = False,
) -> dict[str, Any]:
    """Everything one non-YouTube target needs to post later (core.scheduled_posts.run_job).

    📄 Page: the hook-first cut (the funniest bit, then the whole video) and its own caption +
    hashtags, checked against the 👤 personal post. When the personal profile gets the same video,
    an unchanged copy is never sent to the Page."""
    from core.facebook import captions as fb_captions
    from core.social_uploader import parse_hashtags

    idea = item.get("idea") or {}
    platform = "facebook" if target.startswith("facebook") else target
    video, outro = paths[platform]
    job: dict[str, Any] = {
        "target": target,
        "item_id": item.get("id"),
        "title": str(idea.get("title") or item.get("id") or ""),
        "video_path": str(video),
        "outro": outro,
    }
    if target == "facebook":
        return {**job, "account": fb_captions.account_label("personal"), "caption": format_facebook_manual_caption(idea)}
    if target == "tiktok":
        posts = idea.get("social_posts") or {}
        tt, yt = posts.get("tiktok") or {}, posts.get("youtube") or {}
        return {
            **job,
            "post_title": str(tt.get("title") or idea.get("title") or Path(video).stem),
            "caption": str(tt.get("caption") or tt.get("title") or idea.get("title") or ""),
            "hashtags": parse_hashtags(str(tt.get("hashtags") or yt.get("hashtags") or "")),
        }
    if target != "facebook_page":
        raise PostJobError(f"không biết nơi đăng {target}")

    from core import meme_library

    hook = None
    schedule = item.get("schedule") if isinstance(item.get("schedule"), dict) else {}
    try:
        if isinstance(meme_info, dict) and meme_info.get("at") is not None:
            # the meme went in right after the funniest line: what comes before it is unchanged
            at, reason = float(meme_info["at"]), str(meme_info.get("reason") or "")
        elif schedule.get("hook_at"):  # 📥 picked by Antigravity from the timed transcript
            gaps = meme_library.pauses(Path(clean_path))
            at = meme_library.snap_to_pause(float(schedule["hook_at"]), gaps)
            reason = str(schedule.get("hook_reason") or "đoạn hay nhất theo lời thoại")
        else:
            moment = meme_library.funniest_moment(Path(clean_path), idea)
            at, reason = float(moment["at"]), moment["reason"]
        video, start, end = meme_library.hook_first(Path(video), at)
        hook = {"start": start, "end": end, "reason": reason}
    except Exception as exc:  # noqa: BLE001
        LOGGER.warning("Không dựng được bản hook-first cho Page (%s).", exc)
        if personal_too:
            raise PostJobError(
                f"không dựng được bản hook-first ({exc}) — không đăng Page để khỏi trùng video tài khoản cá nhân"
            ) from exc
    personal = fb_captions.personal_post(idea)
    post = fb_captions.page_post(idea, personal)
    return {
        **job,
        "account": fb_captions.account_label("page"),
        "video_path": str(video),
        "hook": hook,
        "caption": post["caption"],
        "hashtags": post["hashtags"],
        "full_caption": fb_captions.full_text(post),
        "caption_source": post.get("source"),
        "distinct": not fb_captions.check_distinct(personal, post),
    }


def publish_scheduled(
    item: dict[str, Any], video_path: Path, scene_clips: list[Path] | None = None,
    now: datetime | None = None,
) -> dict[str, Any]:
    """Post a rendered scheduled item to every target at its own ⏰ time.

    Order: logo off each scene clip → merge → 🎭 meme → outro (per platform) → per target:
    YouTube uploads now with publishAt = its time; 👤 FB personal / 📄 FB Page / TikTok post now when
    their time has come, else they wait in core.scheduled_posts and the bot posts them on time."""
    from core import scheduled_posts
    from core.social_uploader import parse_hashtags, publish_to_social

    schedule = item.get("schedule") or {}
    idea = item.get("idea") or {}
    yt_post = (idea.get("social_posts") or {}).get("youtube") or {}
    # 🧒 Kids video (@baby / kids lane): YouTube ONLY ("made for kids"), no comedy meme, no monkey subscribe outro.
    is_kids = is_kids_schedule(schedule, idea)
    platforms = ["youtube"] if is_kids else [str(p).lower() for p in (schedule.get("platforms") or ["youtube"])]
    targets = ["youtube"] if is_kids else schedule_targets({**schedule, "platforms": platforms})
    times = target_times({**schedule, "platforms": platforms})
    if schedule.get("keep_video"):  # 📥 a video you sent (core.upload_captions): only the edits switched on
        clean_path, meme_info = Path(video_path), None
        if schedule.get("erase_logo"):
            clean_path = erase_logo_if_any(clean_path)
        if schedule.get("crop_veo"):
            from core.watermark import crop_veo_logo

            clean_path = crop_veo_logo(clean_path)
        if not is_kids and isinstance(schedule.get("meme_plan"), dict):
            clean_path, meme_info = add_planned_meme(clean_path, schedule["meme_plan"])
    else:
        clean_path = prepare_video(Path(video_path), {**schedule, **({"kids": True} if is_kids else {})},
                                   scene_clips)
        if schedule.get("crop_veo"):
            from core.watermark import crop_veo_logo

            clean_path = crop_veo_logo(clean_path)
        clean_path, meme_info = (clean_path, None) if is_kids else add_meme(clean_path, schedule, idea)
    # One outro render shared by every platform that wants it; the others get the clean video.
    outro_path: tuple[Path, bool] | None = None
    paths: dict[str, tuple[Path, bool]] = {}
    for platform in PLATFORMS:
        if platform not in platforms:
            continue
        if wants_outro(schedule, platform) and not (is_kids or idea.get("no_outro")):
            if platform == "youtube":
                paths[platform] = add_outro(clean_path, {"append_outro": True, "platform": "youtube"})
                if paths[platform][1]:
                    outro_path = paths[platform]
            else:
                outro_path = outro_path or add_outro(clean_path, {"append_outro": True, "platform": platform})
                paths[platform] = outro_path
        else:
            paths[platform] = (clean_path, False)
    final_path = next(iter(paths.values()), (clean_path, False))[0]

    if "youtube" in targets:
        publish_at = youtube_publish_at({**schedule, "platforms": platforms})
        yt_for_kids: dict[str, Any] = {}
        if is_kids:  # 🧒 kids channel only (scripts/authorize_youtube_kids.py), never the comedy one
            yt_for_kids.update(made_for_kids=True, channel="kids")
        elif schedule.get("made_for_kids") is True or idea.get("made_for_kids") is True:
            yt_for_kids["made_for_kids"] = True
        elif schedule.get("made_for_kids") is False or idea.get("made_for_kids") is False:
            yt_for_kids["made_for_kids"] = False
        status = dict(publish_to_social(
            str(paths["youtube"][0]),
            title=str(idea.get("title") or ""),
            platform_configs={
                "youtube": {
                    "enabled": True,
                    "title": str(yt_post.get("title") or idea.get("title") or final_path.stem),
                    "caption": str(yt_post.get("caption") or ""),
                    "hashtags": parse_hashtags(str(yt_post.get("hashtags") or "")),
                    "publish_at": publish_at,
                    **yt_for_kids,
                },
                "tiktok": {"enabled": False},
                "facebook": {"enabled": False},
            },
        ).get("youtube") or {})
        status["publish_at"] = publish_at.isoformat() if publish_at else None
    else:
        status = {"success": False, "skipped": True, "publish_at": None,
                  "message": "Không đăng YouTube (tắt trong 🗓 Lịch đăng)"}
    status["video"] = final_path.name
    status["meme"] = meme_info
    status["outro"] = paths.get("youtube", (final_path, False))[1]

    now = now or datetime.now(timezone.utc)
    for target in targets:
        if target == "youtube":
            continue
        try:
            job = build_post_job(target, item, paths, meme_info, clean_path, personal_too="facebook" in targets)
        except PostJobError as exc:
            platform = "facebook" if target.startswith("facebook") else target
            status[target] = {"success": False, "error": str(exc), "outro": paths.get(platform, (None, False))[1]}
            continue
        when = times.get(target)
        if when is not None and when - now > timedelta(minutes=1):
            job["post_at"] = when.isoformat(timespec="seconds")
            scheduled_posts.add(job)
            status[target] = {**scheduled_posts.public(job), "pending": True, "success": None}
        else:
            status[target] = scheduled_posts.run_job(job)
    return status


def target_status_line(target: str, status: dict[str, Any]) -> str:
    """One HTML line of the Telegram report for a target's status."""
    from html import escape

    label = f"<b>{escape(target_label(target))}</b>" + (" (có outro)" if status.get("outro") else " (không outro)")
    if status.get("pending"):
        return f"{label}: ⏰ Hẹn đăng {escape(describe_time(str(status.get('post_at'))))}."
    if status.get("manual"):
        return f"{label}: 📲 Đã gửi video + caption &amp; hashtag bên dưới để bạn tự đăng."
    if status.get("success"):
        extra = ""
        hook = status.get("hook")
        if isinstance(hook, dict):
            extra += f"\n   🪝 Hook đầu video: đoạn {float(hook['start']):.1f}–{float(hook['end']):.1f}s"
        if status.get("caption_source"):
            extra += f"\n   ✍️ Caption riêng ({escape(str(status['caption_source']))})"
        url = escape(str(status.get("url") or ""))
        return f"{label}: ✅ Đã đăng.{(' ' + url) if url else ''}{extra}"
    reason = status.get("error") or status.get("message") or "không rõ lỗi"
    return f"{label}: ❌ Chưa đăng: {escape(str(reason)[:400])}"
