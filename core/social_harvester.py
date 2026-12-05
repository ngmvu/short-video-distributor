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
    # Deep keyword searches: the daily auto-scan skips what is already in the bank and moves down the list.
    "ytsearch30:khỉ tấu hài",
    "ytsearch30:khỉ làm thơ hài",
)

# Daily auto-scan (no link needed): storage/social_auto.json, changed from Telegram (🐒 Quét hài khỉ).
AUTO_DEFAULTS: dict[str, Any] = {"enabled": True, "time": "02:00", "count": 3, "last_run": ""}
AUTO_TIMES = ("02:00", "06:00", "12:00", "22:00")
AUTO_COUNTS = (1, 3, 5)
MAX_STOCK = 10  # skip the daily scan while the bank already holds this many unused video ideas
KEYWORD_SEARCH = "ytsearch30"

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


def custom_sources() -> list[str]:
    """Sources added from Telegram (storage/social_sources.json) — the only ones that can be removed there."""
    saved = read_json(SOURCES_FILE, None)
    return [str(s).strip() for s in saved if isinstance(s, str) and str(s).strip()] if isinstance(saved, list) else []


def load_sources() -> list[str]:
    """Return configured social comedy sources: custom file + SOCIAL_IDEA_SOURCES env + defaults."""
    custom_file = custom_sources()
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


def is_valid_source(source: str) -> bool:
    """A channel / page / video URL, or a yt-dlp search like "ytsearch10:khỉ hài"."""
    cleaned = (source or "").strip()
    return bool(re.match(r"^(https?://\S+|ytsearch\d*:\S.*)$", cleaned))


def to_source(text: str) -> str:
    """A URL / yt-dlp search stays as is; plain words become a newest-first YouTube keyword search."""
    cleaned = re.sub(r"\s+", " ", (text or "")).strip()
    if not cleaned or is_valid_source(cleaned):
        return cleaned
    if len(cleaned) < 3 or cleaned.startswith(("http", "www.")):
        return ""
    return f"{KEYWORD_SEARCH}:{cleaned}"


def _labels_file() -> Path:
    return STORAGE_DIR / "social_source_labels.json"


def _save_label(source: str, label: str) -> None:
    with _lock():
        labels = read_json(_labels_file(), {})
        labels = labels if isinstance(labels, dict) else {}
        labels[source] = label
        write_json_atomic(_labels_file(), labels)


def describe_source(source: str) -> str:
    """Short human label: "🔎 khỉ tấu hài (tìm trên YouTube)", "TikTok @khihai", a saved channel name…"""
    labels = read_json(_labels_file(), {})
    if isinstance(labels, dict) and labels.get(source):
        return str(labels[source])
    match = re.match(r"^ytsearch\d*:(.+)$", source or "")
    if match:
        return f"🔎 {match.group(1).strip()} (tìm trên YouTube)"
    match = re.match(r"^https?://(?:www\.)?tiktok\.com/@([\w.]+)/?$", source or "")
    if match:
        return f"🎵 TikTok @{match.group(1)}"
    match = re.match(r"^https?://(?:www\.)?youtube\.com/(@[\w.\-]+)", source or "")
    if match:
        return f"▶️ YouTube {match.group(1)}"
    if _detect_platform(source) == "facebook" and _is_facebook_page(source):
        return f"📘 Facebook {_facebook_slug(source)}"
    return source


# ---------------------------------------------------------------- channel names → sources

_PLATFORM_ALIASES = {
    "yt": "youtube", "youtube": "youtube", "tt": "tiktok", "tiktok": "tiktok", "fb": "facebook", "facebook": "facebook",
}
_CHANNEL_RE = re.compile(r"^(yt|youtube|tt|tiktok|fb|facebook)\s*[:\s]\s*(\S.*)$", re.IGNORECASE)
_FB_SINGLE_RE = re.compile(r"(/reel/\d|/videos/\d|/watch|/share/|fb\.watch|story_fbid|/posts/)")
# YouTube search results filtered to channels only.
_YT_CHANNEL_SEARCH = "https://www.youtube.com/results?search_query={query}&sp=EgIQAg%253D%253D"


def _is_facebook_page(url: str) -> bool:
    """A page / profile (scan its reels), not one reel or video."""
    return "facebook.com" in (url or "").lower() and not _FB_SINGLE_RE.search(url)


def _facebook_slug(url_or_name: str) -> str:
    text = (url_or_name or "").strip()
    match = re.search(r"profile\.php\?id=(\d+)", text)
    if match:
        return f"profile.php?id={match.group(1)}"
    match = re.match(r"^https?://(?:[\w-]+\.)?facebook\.com/([^/?#]+)", text)
    return match.group(1) if match else text.lstrip("@").strip("/")


def _facebook_reels_url(slug: str) -> str:
    if slug.startswith("profile.php?id="):
        return f"https://www.facebook.com/{slug}&sk=reels_tab"
    return f"https://www.facebook.com/{slug}/reels/"


def _probe(url: str, platform: str, count: int = 3) -> int:
    """How many videos yt-dlp can list at `url` (0 when it can't read it)."""
    from core.link_transcriber import _base_options, _yt_dlp

    options = {
        **_base_options(platform), "extract_flat": "in_playlist", "playlistend": count,
        "skip_download": True, "ignoreerrors": True,
    }
    try:
        with _yt_dlp().YoutubeDL(options) as ydl:
            info = ydl.extract_info(url, download=False)
    except Exception as exc:  # noqa: BLE001
        LOGGER.info("Không đọc được %s: %s", url, exc)
        return 0
    if not isinstance(info, dict):
        return 0
    return len([e for e in (info.get("entries") or []) if isinstance(e, dict)])


def _search_youtube_channels(name: str) -> list[tuple[str, str]]:
    """[(channel_url, channel_name)] for a YouTube channel search by name."""
    from urllib.parse import quote_plus

    from core.link_transcriber import _base_options, _yt_dlp

    options = {**_base_options("youtube"), "extract_flat": "in_playlist", "playlistend": 5, "ignoreerrors": True}
    try:
        with _yt_dlp().YoutubeDL(options) as ydl:
            info = ydl.extract_info(_YT_CHANNEL_SEARCH.format(query=quote_plus(name)), download=False)
    except Exception as exc:  # noqa: BLE001
        LOGGER.info("Không tìm được kênh YouTube %s: %s", name, exc)
        return []
    found = []
    for entry in (info or {}).get("entries") or []:
        url = str((entry or {}).get("url") or "")
        if "/channel/" in url or "/@" in url:
            found.append((url.rstrip("/"), str(entry.get("title") or entry.get("channel") or name)))
    return found


def _list_facebook_reels(page_url: str, limit: int = 12) -> list[str]:
    """Reel ids shown on a public Facebook page's Reels tab, read without logging in (headless
    browser). Facebook hides many pages behind a login wall — then this returns []."""
    try:
        from playwright.sync_api import sync_playwright
    except ImportError:
        return []
    ids: list[str] = []
    try:
        with sync_playwright() as p:
            browser = p.chromium.launch(headless=True)
            try:
                page = browser.new_page(locale="vi-VN")
                page.goto(page_url, wait_until="domcontentloaded", timeout=60_000)
                page.wait_for_timeout(5_000)
                for _ in range(3):
                    if len(ids) >= limit:
                        break
                    hrefs = page.eval_on_selector_all("a[href*='/reel/']", "els => els.map(e => e.href)")
                    for reel_id in re.findall(r"/reel/(\d{8,20})", " ".join(hrefs)):
                        if reel_id not in ids:
                            ids.append(reel_id)
                    page.mouse.wheel(0, 3000)
                    page.wait_for_timeout(1_500)
            finally:
                browser.close()
    except Exception as exc:  # noqa: BLE001
        LOGGER.info("Không đọc được reels Facebook %s: %s", page_url, exc)
    return ids[:limit]


def _tiktok_channel(name: str) -> tuple[str, str]:
    match = re.search(r"tiktok\.com/@([\w.]+)", name)
    handle = match.group(1) if match else name.strip().lstrip("@")
    if not re.fullmatch(r"[\w.]{2,30}", handle):
        raise ValueError(
            "TikTok cần ID kênh (chữ sau @ trong link, không có dấu cách), ví dụ: tt @khihai"
        )
    url = f"https://www.tiktok.com/@{handle}"
    if not _probe(url, "tiktok"):
        raise ValueError(f"Không đọc được video nào của TikTok @{handle} (sai ID, kênh riêng tư hoặc TikTok chặn).")
    return url, f"🎵 TikTok @{handle}"


def _youtube_channel(name: str) -> tuple[str, str]:
    name = name.strip()
    if name.startswith("http"):
        base = re.sub(r"/(shorts|videos|featured|streams)/?$", "", name.rstrip("/"))
        label = describe_source(base)
        bases = [(base, label if label != base else f"▶️ YouTube {base.rsplit('/', 1)[-1]}")]
    elif re.fullmatch(r"@[\w.\-]{3,}", name):
        bases = [(f"https://www.youtube.com/{name}", f"▶️ YouTube {name}")]
    else:
        bases = [(url, f"▶️ YouTube {title}") for url, title in _search_youtube_channels(name)[:1]]
        if not bases:
            raise ValueError(f"Không tìm thấy kênh YouTube nào tên “{name}”.")
    for base, label in bases:
        for tab in ("shorts", "videos"):
            url = f"{base}/{tab}"
            if _probe(url, "youtube"):
                return url, label
    raise ValueError(f"Kênh YouTube “{name}” không có video nào đọc được.")


def _facebook_page(name: str) -> tuple[str, str]:
    slug = _facebook_slug(name)
    if not slug or " " in slug:
        raise ValueError(
            "Facebook cần tên trang trong link (vd facebook.com/bokhi → fb bokhi), không phải tên hiển thị."
        )
    url = _facebook_reels_url(slug)
    if not _list_facebook_reels(url, 3):
        raise ValueError(
            f"Facebook không cho xem reels của trang “{slug}” khi chưa đăng nhập. "
            "Thay vào đó, dán link từng reel vào /y để rút ý."
        )
    return url, f"📘 Facebook {slug}"


def resolve_source(text: str) -> tuple[str, str]:
    """Turn what the user typed into (source, label). Raises ValueError (Vietnamese) when it can't.

      yt Kỳ Tuổi Khỉ · yt @kytuoikhi   → that YouTube channel's Shorts
      tt @khihai                       → that TikTok channel
      fb bokhi                         → that Facebook page's Reels (if public)
      https://…                        → as is (a Facebook page link → its Reels tab)
      khỉ tấu hài                      → YouTube keyword search
    Blocking (checks the channel online) — call it from a thread.
    """
    cleaned = re.sub(r"\s+", " ", text or "").strip()
    if cleaned.startswith("www."):
        cleaned = "https://" + cleaned
    match = _CHANNEL_RE.match(cleaned)
    if match:
        platform = _PLATFORM_ALIASES[match.group(1).lower()]
        name = match.group(2).strip()
        if platform == "tiktok":
            return _tiktok_channel(name)
        if platform == "facebook":
            return _facebook_page(name)
        return _youtube_channel(name)
    if re.fullmatch(r"@[\w.\-]+", cleaned):
        raise ValueError(
            f"Ghi rõ nền tảng trước tên kênh: yt {cleaned} (YouTube) · tt {cleaned} (TikTok) · "
            f"fb {cleaned.lstrip('@')} (Facebook)"
        )
    if cleaned.startswith("http"):
        platform = _detect_platform(cleaned)
        if platform == "facebook" and _is_facebook_page(cleaned):
            return _facebook_page(cleaned)
        if platform == "tiktok" and re.match(r"^https?://(?:www\.)?tiktok\.com/@[\w.]+/?$", cleaned):
            return _tiktok_channel(cleaned)
        return cleaned, describe_source(cleaned)
    source = to_source(cleaned)
    if not source:
        raise ValueError("Từ khóa cần ≥ 3 ký tự, link cần đủ https://…")
    return source, describe_source(source)


def add_resolved_source(text: str) -> tuple[str, str, bool]:
    """resolve_source + save (with its label). Returns (source, label, created)."""
    source, label = resolve_source(text)
    _, created = add_source(source)
    if label and label != source:
        _save_label(source, label)
    return source, label, created


def _auto_file() -> Path:
    return STORAGE_DIR / "social_auto.json"


def load_auto() -> dict[str, Any]:
    saved = read_json(_auto_file(), None)
    config = dict(AUTO_DEFAULTS)
    if isinstance(saved, dict):
        config.update({k: saved[k] for k in AUTO_DEFAULTS if k in saved})
    if not re.match(r"^\d{1,2}:\d{2}$", str(config["time"])):
        config["time"] = AUTO_DEFAULTS["time"]
    try:
        config["count"] = max(1, min(5, int(config["count"])))
    except (TypeError, ValueError):
        config["count"] = AUTO_DEFAULTS["count"]
    config["enabled"] = bool(config["enabled"])
    return config


def save_auto(**changes: Any) -> dict[str, Any]:
    with _lock():
        config = load_auto()
        config.update({k: v for k, v in changes.items() if k in AUTO_DEFAULTS})
        write_json_atomic(_auto_file(), config)
    return load_auto()


def auto_due(now: Any, config: dict[str, Any] | None = None) -> bool:
    """True once a day: auto-scan on, not run today, and the configured time has passed."""
    config = config or load_auto()
    if not config["enabled"] or not is_enabled():
        return False
    if config.get("last_run") == now.date().isoformat():
        return False
    hour, minute = (int(x) for x in str(config["time"]).split(":"))
    return (now.hour, now.minute) >= (hour, minute)


def _detect_platform(url: str, fallback_source: str = "") -> str:
    low = (url or fallback_source or "").lower()
    if "tiktok.com" in low:
        return "tiktok"
    if "facebook.com" in low or "fb.watch" in low or "fb.com" in low:
        return "facebook"
    return "youtube"


_YOUTUBE_VIDEO_RE = re.compile(r"(watch\?v=|/shorts/|youtu\.be/)")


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


# Keyword searches also return kids' songs / cartoons / animal clips with no comic dialogue.
_OFF_TOPIC_TERMS = (
    "thiếu nhi",
    "thieu nhi",
    "trẻ em",
    "mầm non",
    "ươm vần",
    "học màu",
    "hoạt hình",
    "nursery",
    "kids",
    "cartoon",
    "baby monkey",
    "remix",
    "dance",
)


def _score_relevance(title: str, uploader: str, source: str) -> int:
    text = f"{title} {uploader}".casefold()
    if any(term in text for term in _SENSITIVE_TERMS) or any(term in text for term in _OFF_TOPIC_TERMS):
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
            if platform == "facebook" and _is_facebook_page(source):
                # yt-dlp cannot list a page's reels — read the public Reels tab instead.
                reel_ids = _list_facebook_reels(source, max_per_source)
                if not reel_ids:
                    LOGGER.warning("Không đọc được reels của trang Facebook %s (cần đăng nhập?).", source)
                info = {
                    "entries": [{"id": i, "url": f"https://www.facebook.com/reel/{i}"} for i in reel_ids],
                }
            else:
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
            if _detect_platform(url, source) == "youtube" and not _YOUTUBE_VIDEO_RE.search(url):
                continue  # a channel / playlist row in search results, not a video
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
        max_per_source=max(30, limit * 6),  # flat listing is cheap; seen videos are skipped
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
