"""Daily auto-publish schedule: Gemini idea (active SKILL, /skill) → Telegram approval → Flow → YouTube.

Configured from Telegram (/lich). For each daily post slot (e.g. 19:00):
  slot − lead_hours  → Gemini writes ideas, sent to Telegram with "🗓 Duyệt → đăng 19:00";
  approve            → the idea joins the Flow queue carrying {"schedule": {"publish_at": ...}};
  video rendered     → logo ✦ removed from EACH scene clip, the clean clips merged → 🎭 meme spliced in
                       right after the funniest moment (core.meme_library, optional) → subscribe outro
                       appended (core.outro) → uploaded to YouTube, private with publishAt = the slot
                       (public right away when the slot already passed) → link sent to Telegram.

Not approved within auto_approve_minutes (default 60) → the idea Gemini scored highest
(viral_score) is approved automatically, skipping ideas the user pressed ❌ on.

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
    "facebook_delivery": "telegram",  # "telegram" (gửi video + caption/hashtag lên Tele tự đăng) | "api" (Graph API)
    "youtube_outro": None,  # None = follow append_outro
    "facebook_outro": False,  # Reels go out without the subscribe outro by default
    "tiktok_enabled": False,  # TikTok via TikTok Studio in Chrome (core.tiktok_web_uploader) — log in once first
    "tiktok_outro": False,
    "meme": "off",  # 🎭 "off" | "auto" (Gemini picks) | "random" | a meme id (core.meme_library)
    "auto_approve_minutes": 60,
    "generated": {},
    "batches": {},
}
LOGO_MODES = ("remove", "sticker")
LOGO_MODE_LABELS = {"remove": "Xóa", "sticker": "Nhãn dán", "none": "Giữ nguyên"}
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
    """'YouTube + Facebook Reels' for a schedule block (platforms list) or a config."""
    platforms = schedule_or_config.get("platforms")
    if not isinstance(platforms, list):
        platforms = [p for p in PLATFORMS if platform_enabled(schedule_or_config, p)]
    return " + ".join(PLATFORM_LABELS.get(p, p) for p in platforms) or "(chưa chọn nơi đăng)"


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
    return FileLock(str(CONFIG_FILE) + ".lock", timeout=30)


def load_config() -> dict[str, Any]:
    data = read_json(CONFIG_FILE, {})
    config = {**DEFAULTS, **(data if isinstance(data, dict) else {})}
    config["slots"] = sorted({s for s in config.get("slots", []) if parse_slot(s)})
    for key in ("generated", "batches"):
        if not isinstance(config.get(key), dict):
            config[key] = {}
    return config


def update_config(**changes: Any) -> dict[str, Any]:
    with _lock():
        config = load_config()
        config.update(changes)
        config["slots"] = sorted({s for s in config.get("slots", []) if parse_slot(s)})
        write_json_atomic(CONFIG_FILE, config)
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


def upcoming_posts(config: dict[str, Any], now: datetime | None = None) -> list[tuple[datetime, datetime]]:
    """(publish_at, generate_at) for every slot's next occurrence, soonest first (local time)."""
    now = now or datetime.now()
    lead = timedelta(hours=float(config.get("lead_hours") or DEFAULTS["lead_hours"]))
    result = []
    for slot in config.get("slots", []):
        hour, minute = map(int, slot.split(":"))
        publish_at = now.replace(hour=hour, minute=minute, second=0, microsecond=0)
        if publish_at <= now:
            publish_at += timedelta(days=1)
        result.append((publish_at, publish_at - lead))
    return sorted(result)


def due_posts(config: dict[str, Any], now: datetime | None = None) -> list[datetime]:
    """Posts whose ideas should be generated now and haven't been yet."""
    if not config.get("enabled"):
        return []
    now = now or datetime.now()
    generated = config.get("generated", {})
    return [
        publish_at
        for publish_at, generate_at in upcoming_posts(config, now)
        if generate_at <= now and _slot_key(publish_at) not in generated
    ]


def mark_generated(publish_at: datetime) -> None:
    with _lock():
        config = load_config()
        generated = dict(config.get("generated", {}))
        generated[_slot_key(publish_at)] = datetime.now().isoformat(timespec="seconds")
        # keep two weeks of history
        cutoff = _slot_key(datetime.now() - timedelta(days=14))
        config["generated"] = {k: v for k, v in generated.items() if k >= cutoff}
        write_json_atomic(CONFIG_FILE, config)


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
        write_json_atomic(CONFIG_FILE, config)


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
            write_json_atomic(CONFIG_FILE, config)


def overdue_batches(config: dict[str, Any], now: datetime | None = None) -> list[dict[str, Any]]:
    """Batches nobody approved within auto_approve_minutes (0 disables auto-approval)."""
    minutes = int(config.get("auto_approve_minutes") or 0)
    if minutes <= 0:
        return []
    now = now or datetime.now()
    result = []
    for batch in config.get("batches", {}).values():
        if batch.get("approved") or not batch.get("draft_ids"):
            continue
        try:
            sent_at = datetime.fromisoformat(batch["sent_at"])
        except (KeyError, ValueError):
            continue
        if now - sent_at >= timedelta(minutes=minutes):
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
      skipped   every idea was ❌ skipped
      missed    the time passed with no video
    """
    from core import storage

    config = config or load_config()
    now = now or datetime.now()
    start = now.replace(hour=0, minute=0, second=0, microsecond=0)
    end = start + timedelta(days=max(1, days))
    lead = timedelta(hours=float(config.get("lead_hours") or DEFAULTS["lead_hours"]))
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
    for item in queue:
        when = _local((item.get("schedule") or {}).get("publish_at"))
        if when and start <= when < end:
            entry = row(when.replace(second=0, microsecond=0))
            if item.get("id") not in entry["ids"]:
                entry["ids"].append(item.get("id"))

    auto_minutes = int(config.get("auto_approve_minutes") or 0)
    worker = None
    plan = []
    for _, entry in sorted(rows.items()):
        publish_at = entry["publish_at"]
        batch = entry.get("batch") or {}
        result: dict[str, Any] = {
            "publish_at": publish_at,
            "generate_at": publish_at - lead,
            "title": "",
            "score": None,
            "platforms": platforms_label(config),
            "candidates": [],
        }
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
            report = reports.get(chosen)
            if chosen in queue_pos:
                pos = queue_pos[chosen]
                if pos == 1:
                    worker = _worker_running() if worker is None else worker
                result.update(state="rendering" if pos == 1 and worker else "queued", queue_pos=pos)
            elif report:
                statuses = report.get("statuses") if isinstance(report.get("statuses"), dict) else {}
                result["statuses"] = statuses
                ok = [p for p, s in statuses.items() if isinstance(s, dict) and (s.get("success") or s.get("manual"))]
                result["state"] = "published" if ok else "failed"
                result["posted_to"] = ok
                if not ok:
                    first = next((s for s in statuses.values() if isinstance(s, dict)), {})
                    result["error"] = str(first.get("error") or first.get("message") or report.get("error") or "")
            else:
                result["state"] = "done"
        elif batch.get("approved") == "none":
            result["state"] = "skipped"
        elif entry["ids"]:
            pending = [drafts[i] for i in entry["ids"] if (drafts.get(i) or {}).get("state") == "pending"]
            if pending:
                result["state"] = "choosing"
                result["candidates"] = [
                    (str(d["idea"].get("title") or d["id"]), viral_score(d["idea"]))
                    for d in pending if isinstance(d.get("idea"), dict)
                ]
                sent_at = _local(batch.get("sent_at"))
                if auto_minutes > 0 and sent_at:
                    result["auto_at"] = sent_at + timedelta(minutes=auto_minutes)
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
    platforms = [p for p in PLATFORMS if platform_enabled(config, p)] or ["youtube"]
    outro = {p: platform_outro(config, p) for p in platforms}
    return {
        "publish_at": publish_at.astimezone().isoformat(timespec="seconds"),
        "platforms": platforms,
        "facebook_delivery": facebook_delivery(config),
        "remove_logo": True,
        "logo_mode": logo_mode(config),
        "outro": outro,
        "append_outro": any(outro.values()),  # read by older code / reports
        "meme": meme_choice(config),
    }


def facebook_delivery(settings: dict[str, Any]) -> str:
    """'telegram' (send ready video + caption/hashtags to Telegram for manual posting) or 'api'."""
    return "api" if str(settings.get("facebook_delivery") or "").strip().lower() == "api" else "telegram"


def format_facebook_manual_caption(idea: dict[str, Any]) -> str:
    """Copy-ready caption + hashtags for manual Facebook Reels posting."""
    from core.social_uploader import _append_tags, parse_hashtags

    social_posts = idea.get("social_posts") or {}
    fb_post = social_posts.get("facebook") or {}
    yt_post = social_posts.get("youtube") or {}
    title = str(fb_post.get("title") or idea.get("title") or "").strip()
    caption = str(fb_post.get("caption") or idea.get("caption") or yt_post.get("caption") or "").strip()
    if title and caption and title != caption and not caption.startswith(title):
        body = f"{title}\n\n{caption}".strip()
    else:
        body = caption or title
    raw_tags = fb_post.get("hashtags") or idea.get("hashtags") or yt_post.get("hashtags") or ""
    tags = [t for t in parse_hashtags(raw_tags) if t.lower() != "shorts"]
    return _append_tags(body, tags)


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
    """UTC publish time for YouTube, or None when the slot already passed (publish right away)."""
    try:
        when = datetime.fromisoformat(str(schedule.get("publish_at")))
    except (TypeError, ValueError):
        return None
    if when.tzinfo is None:
        when = when.astimezone()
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
    from core.watermark import LogoNotRemovedError, ensure_logo_free, is_logo_free

    prefer = logo_mode(schedule)
    clips = [Path(c) for c in (scene_clips or []) if Path(c).is_file()]
    if len(clips) < 2 or is_logo_free(video_path):
        return ensure_logo_free(video_path, prefer=prefer)
    from core.flow_runner import merge_clips

    clean_clips = []
    for index, clip in enumerate(clips, start=1):
        try:
            clean_clips.append(ensure_logo_free(clip, prefer=prefer))
        except LogoNotRemovedError as exc:
            raise LogoNotRemovedError(f"Cảnh {index} ({clip.name}): {exc}") from exc
    merged = merge_clips(clean_clips, clean_merged_path(video_path))
    if merged is None:
        raise LogoNotRemovedError(
            "Đã xóa logo từng cảnh nhưng ffmpeg không ghép lại được các cảnh nên CHƯA ĐĂNG."
        )
    LOGGER.info("Đã xóa logo %d cảnh rồi ghép: %s", len(clean_clips), merged.name)
    return merged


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


def wants_outro(schedule: dict[str, Any], platform: str) -> bool:
    """Per-platform outro of a schedule block; blocks queued before per-platform outros use
    their single append_outro flag for every platform (the old behaviour)."""
    outro = schedule.get("outro")
    if isinstance(outro, dict):
        return bool(outro.get(platform, False))
    return bool(schedule.get("append_outro", True))


def add_outro(video_path: Path, schedule: dict[str, Any]) -> tuple[Path, bool]:
    """Append the cleaned subscribe outro (core.outro); on any problem post without it."""
    if not schedule.get("append_outro", True):
        return video_path, False
    from core.outro import append_outro

    try:
        return append_outro(video_path), True
    except Exception as exc:  # noqa: BLE001
        LOGGER.warning("Không ghép được outro (%s); đăng không có outro.", exc)
        return video_path, False


def publish_scheduled(
    item: dict[str, Any], video_path: Path, scene_clips: list[Path] | None = None
) -> dict[str, Any]:
    """Upload a rendered scheduled item to YouTube (API, publishAt = slot) and Facebook Reels (Graph API).

    Order: logo off each scene clip → merge → 🎭 meme → outro (per platform) → upload."""
    from core.social_uploader import publish_to_social, parse_hashtags

    schedule = item.get("schedule") or {}
    idea = item.get("idea") or {}
    social_posts = idea.get("social_posts") or {}
    yt_post = social_posts.get("youtube") or {}
    fb_post = social_posts.get("facebook") or {}
    tt_post = social_posts.get("tiktok") or {}
    platforms = [str(p).lower() for p in (schedule.get("platforms") or ["youtube"])]
    publish_at = youtube_publish_at(schedule)
    clean_path = prepare_video(Path(video_path), schedule, scene_clips)
    clean_path, meme_info = add_meme(clean_path, schedule, idea)
    yt_enabled = "youtube" in platforms
    fb_enabled = "facebook" in platforms
    tt_enabled = "tiktok" in platforms
    # One outro render shared by every platform that wants it; the others get the clean video.
    outro_path: tuple[Path, bool] | None = None
    paths: dict[str, tuple[Path, bool]] = {}
    for platform in PLATFORMS:
        if platform not in platforms:
            continue
        if wants_outro(schedule, platform):
            outro_path = outro_path or add_outro(clean_path, {"append_outro": True})
            paths[platform] = outro_path
        else:
            paths[platform] = (clean_path, False)
    final_path = next(iter(paths.values()), (clean_path, False))[0]
    configs = {
        "youtube": {
            "enabled": yt_enabled,
            "title": str(yt_post.get("title") or idea.get("title") or final_path.stem),
            "caption": str(yt_post.get("caption") or ""),
            "hashtags": parse_hashtags(str(yt_post.get("hashtags") or "")),
            "publish_at": publish_at,
        },
        "tiktok": {
            "enabled": tt_enabled,
            "title": str(tt_post.get("title") or idea.get("title") or final_path.stem),
            "caption": str(tt_post.get("caption") or tt_post.get("title") or idea.get("title") or ""),
            "hashtags": parse_hashtags(str(tt_post.get("hashtags") or yt_post.get("hashtags") or "")),
        },
        "facebook": {
            "enabled": fb_enabled,
            "title": str(fb_post.get("title") or idea.get("title") or final_path.stem),
            "caption": str(fb_post.get("caption") or yt_post.get("caption") or ""),
            "hashtags": parse_hashtags(str(fb_post.get("hashtags") or yt_post.get("hashtags") or "")),
        },
    }
    fb_manual = fb_enabled and str(schedule.get("facebook_delivery") or "").strip().lower() == "telegram"
    statuses: dict[str, dict[str, Any]] = {}
    # Same file for every auto-upload platform → one upload call; different files → one call per file.
    by_file: dict[Path, list[str]] = {}
    for platform, (path, _) in paths.items():
        if platform == "facebook" and fb_manual:
            continue
        by_file.setdefault(path, []).append(platform)
    for path, group in by_file.items():
        group_configs = {
            name: {**cfg, "enabled": cfg.get("enabled", False) and name in group}
            for name, cfg in configs.items()
        }
        result = publish_to_social(str(path), title=str(idea.get("title") or ""), platform_configs=group_configs)
        statuses.update({name: result.get(name) or {} for name in group})
    if yt_enabled:
        status = dict(statuses.get("youtube") or {})
    else:
        status = {"success": False, "skipped": True, "message": "Không đăng YouTube (tắt trong 🗓 Lịch đăng)"}
    status["video"] = final_path.name
    status["meme"] = meme_info
    status["outro"] = paths.get("youtube", (final_path, False))[1]
    status["publish_at"] = publish_at.isoformat() if publish_at and yt_enabled else None
    if fb_enabled:
        if fb_manual:
            fb_path, fb_outro = paths["facebook"]
            status["facebook"] = {
                "success": True,
                "manual": True,
                "video_path": str(fb_path),
                "video": fb_path.name,
                "outro": fb_outro,
                "caption": format_facebook_manual_caption(idea),
                "message": "Gửi video + caption & hashtag lên Telegram để bạn tự đăng Facebook.",
            }
        else:
            status["facebook"] = {**(statuses.get("facebook") or {}), "outro": paths["facebook"][1]}
    if tt_enabled:
        status["tiktok"] = {**(statuses.get("tiktok") or {}), "outro": paths["tiktok"][1]}
    return status
