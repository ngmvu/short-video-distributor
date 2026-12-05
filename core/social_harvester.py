"""Harvest monkey-comedy video ideas from YouTube, TikTok, and Facebook via voice transcription.

Instead of pulling ideas from Google News / Google Trends, this module discovers recent short
comedy videos from configured social channels / searches (e.g. Kỳ Tuổi Khỉ, Bố Khỉ on YouTube,
TikTok profiles, Facebook Pages/Reels), extracts their speech via ``core.link_transcriber``
(yt-dlp + Whisper), asks Gemini to distill only the *comic situation* (never copying original
lines), and stores the result in ``core.idea_bank`` for automatic video creation.
"""
from __future__ import annotations

import logging
import os
import re
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from filelock import FileLock

from core.config import STORAGE_DIR, get_setting
from core.storage import read_json, write_json_atomic

LOGGER = logging.getLogger("short_video_distributor.social_harvester")

SOURCES_FILE = STORAGE_DIR / "social_sources.json"
MAX_DURATION_SECONDS = 180

# Curated default monkey-comedy sources (YouTube Shorts channels + searches).
# Users can add TikTok / Facebook / YouTube URLs via SOCIAL_IDEA_SOURCES in .env
# or storage/social_sources.json (or via Telegram /y nguon <url>).
DEFAULT_SOCIAL_SOURCES: tuple[str, ...] = (
    "https://www.youtube.com/@kytuoikhi/shorts",
    "ytsearch10:Bố Khỉ tấu hài shorts",
    "ytsearch10:Kỳ Tuổi Khỉ hài shorts",
    "ytsearch10:khỉ biết nói hài hước shorts",
)

_MONKEY_COMEDY_KEYWORDS = (
    "khỉ",
    "khi",
    "bố khỉ",
    "bo khi",
    "kỳ tuổi khỉ",
    "kytuoikhi",
    "tấu hài",
    "tau hai",
    "nhà thơ",
    "nha tho",
    "làm thơ",
    "hài",
    "hai",
    "cà khịa",
    "sợ vợ",
    "thợ sửa xe",
)

_SENSITIVE_TERMS = (
    "hy sinh",
    "tử vong",
    "thiệt mạng",
    "qua đời",
    "mất tích",
    "tự tử",
    "tai nạn",
    "cháy nổ",
    "thảm sát",
    "bạo lực",
    "bắt cóc",
    "chiến tranh",
    "chính trị",
)


@dataclass(frozen=True)
class DiscoveredVideo:
    platform: str
    url: str
    video_id: str
    title: str
    uploader: str = ""
    duration: float = 0.0
    view_count: int = 0
    source: str = ""
    relevance_score: int = 0


def _lock() -> FileLock:
    STORAGE_DIR.mkdir(parents=True, exist_ok=True)
    return FileLock(str(SOURCES_FILE) + ".lock", timeout=30)


def is_enabled() -> bool:
    raw = os.getenv("SOCIAL_HARVEST_ENABLED", "true").strip().lower()
    return raw not in {"0", "false", "no", "off"}


def _parse_source_list(raw: str) -> list[str]:
    items: list[str] = []
    for part in re.split(r"[\r\n,;]+", raw or ""):
        cleaned = part.strip()
        if cleaned and cleaned not in items:
            items.append(cleaned)
    return items


def load_sources() -> list[str]:
    """Return configured social comedy sources: custom file + SOCIAL_IDEA_SOURCES env + defaults."""
    saved = read_json(SOURCES_FILE, None)
    custom_file = [str(s).strip() for s in saved if isinstance(s, str) and str(s).strip()] if isinstance(saved, list) else []
    env_raw = os.getenv("SOCIAL_IDEA_SOURCES", "").strip()
    if not env_raw:
        try:
            env_raw = get_setting("SOCIAL_IDEA_SOURCES", "").strip()
        except Exception:
            env_raw = ""
    env_sources = _parse_source_list(env_raw)

    ordered: list[str] = []
    for src in [*custom_file, *env_sources, *DEFAULT_SOCIAL_SOURCES]:
        if src and src not in ordered:
            ordered.append(src)
    return ordered


def add_source(source_url: str) -> tuple[str, bool]:
    """Persist a YouTube / TikTok / Facebook channel, page, or search source."""
    cleaned = (source_url or "").strip()
    if not cleaned:
        raise ValueError("Nguồn video không được để trống.")
    with _lock():
        saved = read_json(SOURCES_FILE, [])
        items = [str(s).strip() for s in saved if isinstance(s, str) and str(s).strip()] if isinstance(saved, list) else []
        if cleaned in items:
            return cleaned, False
        items.insert(0, cleaned)
        write_json_atomic(SOURCES_FILE, items)
        return cleaned, True


def remove_source(source_url: str) -> bool:
    cleaned = (source_url or "").strip()
    with _lock():
        saved = read_json(SOURCES_FILE, [])
        if not isinstance(saved, list):
            return False
        kept = [str(s).strip() for s in saved if isinstance(s, str) and str(s).strip() != cleaned]
        if len(kept) == len(saved):
            return False
        write_json_atomic(SOURCES_FILE, kept)
        return True


def _detect_platform(url: str, fallback_source: str = "") -> str:
    low = (url or fallback_source or "").lower()
    if "tiktok.com" in low:
        return "tiktok"
    if "facebook.com" in low or "fb.watch" in low or "fb.com" in low:
        return "facebook"
    return "youtube"


def _normalize_entry_url(entry: dict[str, Any], source: str) -> str:
    raw_url = str(entry.get("webpage_url") or entry.get("url") or "").strip()
    video_id = str(entry.get("id") or "").strip()
    if raw_url.startswith(("http://", "https://")):
        return raw_url
    platform = _detect_platform(raw_url, source)
    if platform == "youtube" and video_id:
        if "/shorts" in source.lower():
            return f"https://www.youtube.com/shorts/{video_id}"
        return f"https://www.youtube.com/watch?v={video_id}"
    return raw_url


def _score_relevance(title: str, uploader: str, source: str) -> int:
    text = f"{title} {uploader}".casefold()
    if any(term in text for term in _SENSITIVE_TERMS):
        return -1
    score = sum(15 for kw in _MONKEY_COMEDY_KEYWORDS if kw in text)
    # Bonus if the source itself is a curated monkey channel or TikTok/Facebook custom source
    src_low = source.casefold()
    if any(k in src_low for k in ("kytuoikhi", "bokhi", "bố khỉ", "khỉ", "tiktok.com", "facebook.com")):
        score += 10
    return score


def discover_video_links(
    sources: list[str] | None = None,
    max_per_source: int = 12,
    seen_urls: set[str] | None = None,
    seen_ids: set[str] | None = None,
) -> list[DiscoveredVideo]:
    """List candidate short comedy videos from YouTube / TikTok / Facebook without downloading."""
    from core.link_transcriber import _base_options, _yt_dlp

    yt_dlp = _yt_dlp()
    source_list = sources if sources is not None else load_sources()
    seen_u = {u.strip().rstrip("/") for u in (seen_urls or set()) if u}
    seen_i = {i.strip() for i in (seen_ids or set()) if i}
    discovered: list[DiscoveredVideo] = []
    local_seen_urls: set[str] = set()

    for source in source_list:
        platform = _detect_platform(source, source)
        options = {
            **_base_options(platform),
            "extract_flat": "in_playlist",
            "playlistend": max_per_source,
            "ignoreerrors": True,
            "skip_download": True,
        }
        try:
            with yt_dlp.YoutubeDL(options) as ydl:
                info = ydl.extract_info(source, download=False)
        except Exception as exc:  # noqa: BLE001
            LOGGER.warning("Không quét được nguồn %s: %s", source, exc)
            continue

        if not isinstance(info, dict):
            continue
        entries = info.get("entries")
        if entries is None:
            entries = [info]
        for entry in entries:
            if not isinstance(entry, dict):
                continue
            url = _normalize_entry_url(entry, source)
            if not url or not url.startswith(("http://", "https://")):
                continue
            norm_url = url.strip().rstrip("/")
            video_id = str(entry.get("id") or "").strip()
            if norm_url in seen_u or norm_url in local_seen_urls:
                continue
            if video_id and video_id in seen_i:
                continue
            duration = float(entry.get("duration") or 0)
            if duration > MAX_DURATION_SECONDS:
                continue
            title = str(entry.get("title") or "").strip()
            uploader = str(entry.get("uploader") or entry.get("channel") or info.get("uploader") or "").strip()
            relevance = _score_relevance(title, uploader, source)
            if relevance < 0:
                continue
            local_seen_urls.add(norm_url)
            discovered.append(
                DiscoveredVideo(
                    platform=_detect_platform(url, source),
                    url=url,
                    video_id=video_id,
                    title=title,
                    uploader=uploader,
                    duration=duration,
                    view_count=int(entry.get("view_count") or 0),
                    source=source,
                    relevance_score=relevance,
                )
            )

    discovered.sort(key=lambda v: (-v.relevance_score, -v.view_count))
    return discovered


def _existing_bank_keys() -> tuple[set[str], set[str]]:
    from core import idea_bank

    urls: set[str] = set()
    ids: set[str] = set()
    for entry in idea_bank.load():
        meta = entry.get("meta") if isinstance(entry.get("meta"), dict) else {}
        if meta.get("url"):
            urls.add(str(meta["url"]).strip().rstrip("/"))
        if meta.get("video_id"):
            ids.add(str(meta["video_id"]).strip())
    return urls, ids


def harvest_ideas_from_social(
    limit: int = 3,
    sources: list[str] | None = None,
    model_size: str | None = None,
    language: str | None = None,
) -> list[dict[str, Any]]:
    """Discover fresh monkey-comedy links, extract voice with Whisper, distill situation with Gemini,
    and save to idea_bank. Returns the list of newly added idea_bank entries.
    """
    from core import idea_bank
    from core.gemini.idea_generator import extract_situation_from_video
    from core.link_transcriber import release_whisper_models, transcribe_link

    if limit <= 0:
        return []
    seen_urls, seen_ids = _existing_bank_keys()
    candidates = discover_video_links(
        sources=sources,
        max_per_source=max(8, limit * 4),
        seen_urls=seen_urls,
        seen_ids=seen_ids,
    )
    if not candidates:
        LOGGER.info("Không tìm thấy video hài khỉ mới nào từ các nguồn MXH.")
        return []

    resolved_model = model_size or get_setting("WHISPER_MODEL", "base") or "base"
    resolved_lang = language if language is not None else (os.getenv("TRANSCRIBE_LANGUAGE", "vi") or "vi")
    if resolved_lang == "auto":
        resolved_lang = None

    added_entries: list[dict[str, Any]] = []
    max_attempts = max(limit * 3, 5)
    try:
        for candidate in candidates[:max_attempts]:
            if len(added_entries) >= limit:
                break
            LOGGER.info(
                "Đang tách voice từ [%s] %s (%s)",
                candidate.platform,
                candidate.title[:60] or candidate.url,
                candidate.url,
            )
            result = transcribe_link(
                candidate.url,
                model=None,
                model_size=resolved_model,
                language=resolved_lang,
            )
            if result.error:
                LOGGER.warning("Bỏ qua video %s: %s", candidate.url, result.error)
                continue
            transcript = " ".join(str(s.get("text", "")).strip() for s in result.segments).strip()
            title = result.video.title or candidate.title
            if not transcript and not title:
                continue
            try:
                situation = extract_situation_from_video(title, transcript)
            except Exception as exc:  # noqa: BLE001
                LOGGER.warning("Gemini chưa rút được tình huống từ %s: %s", candidate.url, exc)
                continue
            if not situation:
                continue
            entry, created = idea_bank.add(
                situation,
                "link",
                {
                    "url": candidate.url,
                    "video_id": result.video.video_id or candidate.video_id,
                    "title": title,
                    "platform": candidate.platform,
                    "uploader": result.video.uploader or candidate.uploader,
                    "views": result.video.view_count or candidate.view_count,
                    "transcript_preview": transcript[:240],
                    "harvested": True,
                },
            )
            if created:
                added_entries.append(entry)
                LOGGER.info("Đã rút ý tưởng hài khỉ từ %s: %s", candidate.url, entry["text"][:100])
    finally:
        release_whisper_models()

    return added_entries
