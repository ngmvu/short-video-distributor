"""⏰ Posts waiting for their own time (🗓 Lịch đăng → giờ đăng riêng cho từng nơi).

The video worker prepares everything a target needs (video, caption, hashtags — see
core.publish_schedule.build_post_job) and, when that target's time has not come yet, stores the job in
storage/scheduled_posts.json. The Telegram bot's minute tick (core.tele.schedule_bot.run_due_posts)
posts each job when its time comes.

Job: {"id", "target", "item_id", "title", "video_path", "post_at", "state": "waiting" | "running" | "done",
      "caption", "hashtags", ...target extras, "result"}
"""
from __future__ import annotations

import logging
import uuid
from datetime import datetime, timedelta, timezone
from typing import Any

from filelock import FileLock

from core.config import STORAGE_DIR
from core.storage import read_json, write_json_atomic

LOGGER = logging.getLogger("short_video_distributor.scheduled_posts")
POSTS_FILE = STORAGE_DIR / "scheduled_posts.json"
KEEP_DAYS = 7
# Fields of a job shown in the publish report (not the long caption of a manual post).
PUBLIC_FIELDS = ("target", "account", "post_at", "video", "outro", "hook", "caption_source", "distinct")


def _lock() -> FileLock:
    STORAGE_DIR.mkdir(parents=True, exist_ok=True)
    return FileLock(str(POSTS_FILE) + ".lock", timeout=30)


def load() -> list[dict[str, Any]]:
    data = read_json(POSTS_FILE, [])
    return [j for j in data if isinstance(j, dict)] if isinstance(data, list) else []


def _save(jobs: list[dict[str, Any]]) -> None:
    cutoff = datetime.now(timezone.utc) - timedelta(days=KEEP_DAYS)
    kept = [j for j in jobs if j.get("state") != "done" or (_when(j.get("post_at")) or cutoff) >= cutoff]
    write_json_atomic(POSTS_FILE, kept)


def _when(iso: Any) -> datetime | None:
    try:
        when = datetime.fromisoformat(str(iso))
    except (TypeError, ValueError):
        return None
    return when if when.tzinfo else when.astimezone()


def public(job: dict[str, Any]) -> dict[str, Any]:
    out = {k: job[k] for k in PUBLIC_FIELDS if k in job}
    if job.get("video_path"):
        out["video"] = str(job["video_path"]).replace("\\", "/").rsplit("/", 1)[-1]
    return out


def add(job: dict[str, Any]) -> dict[str, Any]:
    job = {**job, "id": job.get("id") or uuid.uuid4().hex[:12], "state": "waiting"}
    with _lock():
        jobs = [j for j in load() if not (j.get("item_id") == job.get("item_id") and j.get("target") == job.get("target")
                                         and j.get("state") == "waiting")]
        jobs.append(job)
        _save(jobs)
    LOGGER.info("Hẹn đăng %s cho '%s' lúc %s.", job.get("target"), job.get("title"), job.get("post_at"))
    return job


def waiting(item_id: str | None = None) -> list[dict[str, Any]]:
    return [j for j in load() if j.get("state") == "waiting" and (item_id is None or j.get("item_id") == item_id)]


def claim_due(now: datetime | None = None) -> list[dict[str, Any]]:
    """Waiting jobs whose time has come, marked running so a second tick does not post them again."""
    now = now or datetime.now(timezone.utc)
    if now.tzinfo is None:
        now = now.astimezone()
    with _lock():
        jobs = load()
        due = []
        for job in jobs:
            when = _when(job.get("post_at"))
            if job.get("state") == "waiting" and when is not None and when <= now:
                job["state"] = "running"
                due.append(dict(job))
        if due:
            _save(jobs)
    return due


def finish(job_id: str, result: dict[str, Any]) -> None:
    with _lock():
        jobs = load()
        for job in jobs:
            if job.get("id") == job_id:
                job["state"] = "done"
                job["result"] = {k: v for k, v in result.items() if k != "caption"}
        _save(jobs)


def cancel_item(item_id: str) -> int:
    """Drop the waiting posts of a queue item (e.g. the video was deleted)."""
    with _lock():
        jobs = load()
        kept = [j for j in jobs if not (j.get("item_id") == item_id and j.get("state") == "waiting")]
        _save(kept)
    return len(jobs) - len(kept)


def run_job(job: dict[str, Any]) -> dict[str, Any]:
    """Post one target now. 👤 personal → a manual status (the caller sends the video + caption to
    Telegram); 📄 Page → token check + Graph API Reels; TikTok → TikTok Studio."""
    from pathlib import Path

    from core.social_uploader import check_facebook_api, publish_to_social

    target = job.get("target")
    base = public(job)
    video = Path(str(job.get("video_path") or ""))
    if not video.is_file():
        return {**base, "success": False, "error": f"Không còn file video {video.name}"}
    if target == "facebook":
        return {
            **base,
            "success": True,
            "manual": True,
            "video_path": str(video),
            "caption": job.get("caption") or "",
            "message": "Gửi video + caption & hashtag lên Telegram để bạn tự đăng Facebook.",
        }
    configs: dict[str, dict[str, Any]] = {name: {"enabled": False} for name in ("youtube", "tiktok", "facebook")}
    if target == "facebook_page":
        check = check_facebook_api()
        if not check.get("ok"):
            return {**base, "success": False, "error": f"Page chưa đăng được: {check.get('error')}"}
        configs["facebook"] = {"enabled": True, "title": "", "caption": job.get("caption") or "",
                               "hashtags": job.get("hashtags") or []}
        platform = "facebook"
    elif target == "tiktok":
        configs["tiktok"] = {"enabled": True, "title": job.get("post_title") or job.get("title") or "",
                             "caption": job.get("caption") or "", "hashtags": job.get("hashtags") or []}
        platform = "tiktok"
    else:
        return {**base, "success": False, "error": f"Không biết nơi đăng {target}"}
    try:
        result = publish_to_social(str(video), platform_configs=configs).get(platform) or {}
    except Exception as exc:  # noqa: BLE001
        LOGGER.exception("Đăng %s thất bại.", target)
        result = {"success": False, "error": str(exc)}
    return {**result, **base, **({"caption": job["full_caption"]} if job.get("full_caption") else {})}
