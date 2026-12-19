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
    # Deep keyword searches: each scheduled scan skips what is already in the bank and moves down the list.
    "ytsearch30:khỉ tấu hài",
    "ytsearch30:khỉ làm thơ hài",
)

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
    like_count: int = 0
    comment_count: int = 0
    age_days: float | None = None
    viral_score: float = 0.0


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


# ---------------------------------------------------------------- which sources are on

def _disabled_file() -> Path:
    return STORAGE_DIR / "social_sources_disabled.json"


def disabled_sources() -> set[str]:
    saved = read_json(_disabled_file(), [])
    return {str(s) for s in saved if isinstance(s, str)} if isinstance(saved, list) else set()


def set_source_enabled(source: str, enabled: bool) -> None:
    """Turn one source (yours, a default or an .env one) on / off for scanning."""
    with _lock():
        disabled = disabled_sources()
        (disabled.discard if enabled else disabled.add)(source)
        write_json_atomic(_disabled_file(), sorted(disabled))


def active_sources() -> list[str]:
    """The sources a scan actually reads (turned-off ones are skipped)."""
    off = disabled_sources()
    return [s for s in load_sources() if s not in off]


PLATFORM_PRIORITY: dict[str, int] = {"facebook": 0, "youtube": 1, "tiktok": 2}


def sources_for_platform(platform: str | None) -> list[str]:
    """Active sources filtered to 'facebook' | 'youtube' | 'tiktok' (or all ordered FB → YT → TikTok)."""
    active = active_sources()
    plat = (platform or "").strip().lower()
    if not plat or plat == "all":
        return sorted(active, key=lambda s: PLATFORM_PRIORITY.get(_detect_platform(s), 9))
    return [s for s in active if _detect_platform(s) == plat]


def source_key(source: str) -> str:
    """Short stable id of a source for Telegram buttons (callback data is limited to 64 bytes)."""
    import hashlib

    return hashlib.sha1(source.encode("utf-8")).hexdigest()[:10]


def find_source(key: str) -> str | None:
    return next((s for s in load_sources() if source_key(s) == key), None)


# ---------------------------------------------------------------- videos already scanned

MAX_ERROR_TRIES = 2  # a download / Gemini error is retried once on a later scan, then skipped
MAX_SEEN = 5000
OUTCOME_LABELS = {
    "added": "đã rút ý vào kho",
    "duplicate": "trùng ý đã có",
    "no_comedy": "không có tình huống hài",
    "empty": "không có lời thoại",
    "error": "lỗi tải / tách lời",
}


def _seen_file() -> Path:
    return STORAGE_DIR / "social_seen.json"


def _video_key(platform: str, video_id: str, url: str) -> str:
    return f"{platform}:{video_id}" if video_id else url.strip().rstrip("/")


def load_seen() -> dict[str, dict[str, Any]]:
    saved = read_json(_seen_file(), {})
    return saved if isinstance(saved, dict) else {}


def mark_seen(video: "DiscoveredVideo", outcome: str) -> None:
    """Remember a processed video so later scans skip it (errors get MAX_ERROR_TRIES tries)."""
    from datetime import datetime

    key = _video_key(video.platform, video.video_id, video.url)
    with _lock():
        seen = load_seen()
        tries = int((seen.get(key) or {}).get("tries") or 0) + 1
        seen[key] = {
            "url": video.url, "title": video.title[:120], "outcome": outcome, "tries": tries,
            "at": datetime.now().isoformat(timespec="seconds"),
        }
        if len(seen) > MAX_SEEN:  # keep the newest records
            seen = dict(sorted(seen.items(), key=lambda kv: str(kv[1].get("at") or ""))[-MAX_SEEN:])
        write_json_atomic(_seen_file(), seen)


def scanned_keys() -> set[str]:
    """Keys + URLs of videos a scan must not process again."""
    keys: set[str] = set()
    for key, record in load_seen().items():
        if not isinstance(record, dict):
            continue
        if record.get("outcome") == "error" and int(record.get("tries") or 0) < MAX_ERROR_TRIES:
            continue
        keys.add(key)
        if record.get("url"):
            keys.add(str(record["url"]).strip().rstrip("/"))
    return keys


def seen_stats() -> dict[str, int]:
    counts: dict[str, int] = {}
    for record in load_seen().values():
        if isinstance(record, dict):
            outcome = str(record.get("outcome") or "")
            counts[outcome] = counts.get(outcome, 0) + 1
    return counts


def clear_seen() -> int:
    with _lock():
        count = len(load_seen())
        write_json_atomic(_seen_file(), {})
    return count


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
        return f"📘 Facebook {_facebook_label(_facebook_slug(source))}"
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


_FB_HOST_RE = re.compile(r"^(?:https?://)?(?:[\w-]+\.)?(?:facebook|fb)\.com(?=/|$)", re.IGNORECASE)
_FB_VIDEO_SHARE_RE = re.compile(r"facebook\.com/share/(?:v|r|p)/", re.IGNORECASE)


def _resolve_facebook_share(url: str) -> str | None:
    """Where a facebook.com/share/<id>/ link lands (a page / profile), read with a headless
    browser without logging in; the login wall still carries the target in ?next=."""
    from urllib.parse import parse_qs, unquote, urlparse

    try:
        from playwright.sync_api import sync_playwright
    except ImportError:
        return None
    try:
        with sync_playwright() as p:
            browser = p.chromium.launch(headless=True)
            try:
                page = browser.new_page(locale="vi-VN")
                page.goto(url, wait_until="domcontentloaded", timeout=60_000)
                page.wait_for_timeout(3_000)
                final = page.url
            finally:
                browser.close()
    except Exception as exc:  # noqa: BLE001
        LOGGER.info("Không mở được link chia sẻ Facebook %s: %s", url, exc)
        return None
    if "login" in urlparse(final).path:
        target = parse_qs(urlparse(final).query).get("next", [""])[0]
        final = unquote(target) or final
    return None if "/share/" in final or "login" in urlparse(final).path else final


def normalize_facebook_url(url: str) -> str:
    """Any pasted Facebook link → https://www.facebook.com/… (no scheme, m./web./fb.com, tracking
    params, people/<name>/<id>, share links of a page or profile)."""
    text = url.strip()
    if not _FB_HOST_RE.match(text):
        return text
    text = _FB_HOST_RE.sub("https://www.facebook.com", text, count=1)
    if "/share/" in text and not _FB_VIDEO_SHARE_RE.search(text):
        text = _resolve_facebook_share(text) or text
        text = _FB_HOST_RE.sub("https://www.facebook.com", text, count=1)
    match = re.search(r"facebook\.com/people/[^/?#]+/(\d+)", text)
    if match:
        return f"https://www.facebook.com/profile.php?id={match.group(1)}"
    return text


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


def _facebook_label(slug: str) -> str:
    match = re.match(r"profile\.php\?id=(\d+)", slug)
    return f"(ID {match.group(1)})" if match else slug


def _facebook_page(name: str) -> tuple[str, str]:
    if _FB_HOST_RE.match(name.strip()):
        name = normalize_facebook_url(name)
        if "/share/" in name and not _FB_VIDEO_SHARE_RE.search(name):
            raise ValueError(
                "Không mở được link chia sẻ này khi chưa đăng nhập — mở link trên điện thoại / máy tính, "
                "vào trang của người đó rồi copy link trên thanh địa chỉ (dạng facebook.com/ten-trang)."
            )
        if not _is_facebook_page(name):
            raise ValueError(
                "Đây là link 1 video / reel, không phải trang — dán link trang của người đó "
                "(vd facebook.com/ten-trang), hoặc dán link video này vào 🧠 Kho ý tưởng (/y) để rút ý."
            )
    slug = _facebook_slug(name)
    if not slug or " " in slug:
        raise ValueError(
            "Facebook cần tên trang trong link (vd facebook.com/bokhi → fb bokhi), không phải tên hiển thị."
        )
    url = _facebook_reels_url(slug)
    if not _list_facebook_reels(url, 3):
        raise ValueError(
            f"Facebook không cho xem reels của trang “{_facebook_label(slug)}” khi chưa đăng nhập. "
            "Thay vào đó, dán link từng reel vào /y để rút ý."
        )
    return url, f"📘 Facebook {_facebook_label(slug)}"


def resolve_source(text: str) -> tuple[str, str]:
    """Turn what the user typed into (source, label). Raises ValueError (Vietnamese) when it can't.

      yt Kỳ Tuổi Khỉ · yt @kytuoikhi   → that YouTube channel's Shorts
      tt @khihai                       → that TikTok channel
      fb bokhi                         → that Facebook page's Reels (if public)
      https://…                        → as is (a Facebook page / profile link, any form → its Reels)
      khỉ tấu hài                      → YouTube keyword search
    Blocking (checks the channel online) — call it from a thread.
    """
    cleaned = re.sub(r"\s+", " ", text or "").strip()
    if _FB_HOST_RE.match(cleaned):  # facebook.com/…, m./web./fb.com, no scheme — the whole pasted link
        return _facebook_page(cleaned)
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
    "gacha",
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
    source_list = sources if sources is not None else active_sources()
    already_scanned = scanned_keys()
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
            if norm_url in already_scanned or (
                video_id and _video_key(_detect_platform(url, source), video_id, url) in already_scanned
            ):
                continue  # processed by an earlier scan (added, rejected or failed twice)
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

    discovered.sort(
        key=lambda v: (PLATFORM_PRIORITY.get(v.platform, 9), -v.relevance_score, -v.view_count)
    )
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
    platform: str | None = None,
    skip_gemini_extract: bool = False,
) -> list[dict[str, Any]]:
    """Discover top monkey-comedy links (ranked by relevance & views), extract voice with Whisper,
    distill situation (with Gemini, or raw title+transcript when skip_gemini_extract=True for
    Antigravity bridge), and save to idea_bank. Returns newly added entries.
    """
    if limit <= 0:
        return []
    resolved_sources = sources if sources is not None else sources_for_platform(platform)
    if not resolved_sources:
        LOGGER.info("Không có nguồn nào đang bật cho nền tảng '%s'.", platform or "all")
        return []
    seen_urls, seen_ids = _existing_bank_keys()
    candidates = discover_video_links(
        sources=resolved_sources,
        max_per_source=max(30, limit * 6),  # flat listing is cheap; seen videos are skipped
        seen_urls=seen_urls,
        seen_ids=seen_ids,
    )
    if not candidates:
        LOGGER.info("Không tìm thấy video hài khỉ mới nào từ các nguồn MXH.")
        return []

    added_entries = _harvest_candidates(candidates, limit, model_size, language, skip_gemini_extract)
    added_entries.sort(
        key=lambda e: (
            PLATFORM_PRIORITY.get(str((e.get("meta") or {}).get("platform") or ""), 9),
            -int((e.get("meta") or {}).get("relevance_score") or 0),
            -int((e.get("meta") or {}).get("views") or 0),
        )
    )
    return added_entries


def _harvest_candidates(
    candidates: list[DiscoveredVideo],
    limit: int,
    model_size: str | None = None,
    language: str | None = None,
    skip_gemini_extract: bool = False,
    max_attempts: int | None = None,
) -> list[dict[str, Any]]:
    """Transcribe candidates in the given order and add their comic situation to the idea bank
    until `limit` new ideas are added. Returns the new bank entries in that order."""
    from core import idea_bank
    from core.gemini.idea_generator import extract_situation_from_video
    from core.link_transcriber import release_whisper_models, transcribe_link

    resolved_model = model_size or get_setting("WHISPER_MODEL", "base") or "base"
    resolved_lang = language if language is not None else (os.getenv("TRANSCRIBE_LANGUAGE", "vi") or "vi")
    if resolved_lang == "auto":
        resolved_lang = None

    added_entries: list[dict[str, Any]] = []
    attempts = max_attempts if max_attempts is not None else max(limit * 3, 5)
    try:
        for candidate in candidates[:attempts]:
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
                mark_seen(candidate, "error")
                continue
            transcript = " ".join(str(s.get("text", "")).strip() for s in result.segments).strip()
            title = result.video.title or candidate.title
            if not transcript and not title:
                mark_seen(candidate, "empty")
                continue
            if skip_gemini_extract:
                situation = f"{title} — Lời thoại bóc voice: {transcript}" if transcript else title
            else:
                try:
                    situation = extract_situation_from_video(title, transcript)
                except Exception as exc:  # noqa: BLE001
                    LOGGER.warning("Gemini chưa rút được tình huống từ %s: %s", candidate.url, exc)
                    mark_seen(candidate, "error")
                    continue
                if not situation:
                    mark_seen(candidate, "no_comedy")
                    continue
            meta: dict[str, Any] = {
                "url": candidate.url,
                "video_id": result.video.video_id or candidate.video_id,
                "title": title,
                "platform": candidate.platform,
                "uploader": result.video.uploader or candidate.uploader,
                "views": result.video.view_count or candidate.view_count,
                "relevance_score": candidate.relevance_score,
                "transcript_preview": transcript[:240],
                "harvested": True,
            }
            if candidate.viral_score:
                meta.update(
                    viral_score=candidate.viral_score,
                    likes=candidate.like_count,
                    comments=candidate.comment_count,
                    age_days=candidate.age_days,
                )
            entry, created = idea_bank.add(situation, "link", meta)
            mark_seen(candidate, "added" if created else "duplicate")
            if created:
                added_entries.append(entry)
                LOGGER.info("Đã rút ý tưởng hài khỉ từ %s: %s", candidate.url, entry["text"][:100])
    finally:
        release_whisper_models()
    return added_entries


# ---------------------------------------------------------------- best content (viral score)

BEST_POOL = 16  # minimum candidates whose full stats are fetched before ranking
BEST_POOL_MAX = 24  # cap when many channels are active so ranking stays fast
BEST_WORKERS = 4


def _fetch_stats(video: DiscoveredVideo) -> DiscoveredVideo:
    """Full yt-dlp metadata of one video (no download): views, likes, comments, upload time.
    Flat channel listings often miss these (Facebook / TikTok always do)."""
    import time
    from dataclasses import replace

    from core.link_transcriber import _base_options, _yt_dlp

    try:
        options = {**_base_options(video.platform), "skip_download": True, "ignoreerrors": True}
        with _yt_dlp().YoutubeDL(options) as ydl:
            info = ydl.extract_info(video.url, download=False)
    except Exception as exc:  # noqa: BLE001 — one bad video must not stop the ranking
        LOGGER.info("Không lấy được số liệu của %s: %s", video.url, exc)
        return video
    if not isinstance(info, dict):
        return video
    timestamp = info.get("timestamp") or info.get("release_timestamp")
    age_days = video.age_days
    if timestamp:
        age_days = max(0.0, (time.time() - float(timestamp)) / 86400)
    elif info.get("upload_date"):
        from datetime import datetime, timezone

        try:
            uploaded = datetime.strptime(str(info["upload_date"]), "%Y%m%d").replace(tzinfo=timezone.utc)
            age_days = max(0.0, (datetime.now(timezone.utc) - uploaded).total_seconds() / 86400)
        except ValueError:
            pass
    duration = float(info.get("duration") or video.duration or 0)
    title = str(info.get("title") or video.title)
    uploader = str(info.get("uploader") or info.get("channel") or video.uploader)
    relevance = _score_relevance(title, uploader, video.source) if (title or uploader) else video.relevance_score
    return replace(
        video,
        title=title,
        uploader=uploader,
        duration=duration,
        view_count=int(info.get("view_count") or video.view_count or 0),
        like_count=int(info.get("like_count") or 0),
        comment_count=int(info.get("comment_count") or 0),
        age_days=age_days,
        relevance_score=relevance,
    )


def compute_viral_score(video: DiscoveredVideo) -> float:
    """0–100: reach (views, log scale) + how much viewers react (likes/comments per view)
    + freshness + how on-topic it is. A new clip with strong reactions beats an old big one."""
    import math

    views = max(0, video.view_count)
    reach = min(45.0, math.log10(views + 1) * 7.5)  # 1M views ≈ 45
    reactions = video.like_count + 3 * video.comment_count  # a comment is worth more than a like
    engagement = min(30.0, (reactions / views) * 300) if views else min(15.0, math.log10(reactions + 1) * 4)
    if video.age_days is None:
        freshness = 5.0
    elif video.age_days <= 7:
        freshness = 15.0
    elif video.age_days <= 30:
        freshness = 10.0
    elif video.age_days <= 90:
        freshness = 5.0
    else:
        freshness = 0.0
    topic = min(10.0, max(0, video.relevance_score) / 6)
    return round(reach + engagement + freshness + topic, 1)


def _select_balanced_shortlist(candidates: list[DiscoveredVideo], pool: int) -> list[DiscoveredVideo]:
    """Pick up to `pool` candidates fairly across platforms and channels (round-robin),
    so platforms whose flat listing lacks title/views (e.g. Facebook Reels) are not crowded out."""
    from collections import deque

    target = max(1, pool)
    by_platform: dict[str, dict[str, list[DiscoveredVideo]]] = {}
    for video in candidates:
        by_platform.setdefault(video.platform, {}).setdefault(video.source or video.platform, []).append(video)

    # Within each platform, interleave round-robin across its channels (best of each channel first).
    platform_queues: list[deque[DiscoveredVideo]] = []
    for platform in sorted(by_platform, key=lambda p: PLATFORM_PRIORITY.get(p, 9)):
        source_queues = [
            deque(sorted(items, key=lambda v: (-v.relevance_score, -v.view_count)))
            for items in by_platform[platform].values()
        ]
        merged: deque[DiscoveredVideo] = deque()
        while source_queues:
            next_round: list[deque[DiscoveredVideo]] = []
            for q in source_queues:
                merged.append(q.popleft())
                if q:
                    next_round.append(q)
            source_queues = next_round
        if merged:
            platform_queues.append(merged)

    shortlist: list[DiscoveredVideo] = []
    while platform_queues and len(shortlist) < target:
        next_platforms: list[deque[DiscoveredVideo]] = []
        for q in platform_queues:
            if len(shortlist) >= target:
                break
            shortlist.append(q.popleft())
            if q:
                next_platforms.append(q)
        platform_queues = next_platforms
    return shortlist


def rank_best(candidates: list[DiscoveredVideo], pool: int = BEST_POOL) -> list[DiscoveredVideo]:
    """Fetch full stats for a balanced `pool` of candidates across platforms/channels and sort by viral score."""
    from concurrent.futures import ThreadPoolExecutor
    from dataclasses import replace

    if not candidates:
        return []
    shortlist = _select_balanced_shortlist(candidates, pool)
    with ThreadPoolExecutor(max_workers=BEST_WORKERS) as executor:
        enriched = list(executor.map(_fetch_stats, shortlist))
    scored = [
        replace(v, viral_score=compute_viral_score(v))
        for v in enriched
        if v.duration <= MAX_DURATION_SECONDS and v.relevance_score >= 0
    ]
    scored.sort(key=lambda v: -v.viral_score)
    return scored


def find_best_content(
    top_n: int = 3,
    platform: str | None = "all",
    pool: int = BEST_POOL,
    skip_gemini_extract: bool = False,
) -> list[dict[str, Any]]:
    """Scan every active source, rank the new videos by viral score (views, likes, comments,
    freshness) and turn the best `top_n` into idea-bank entries, best first."""
    if top_n <= 0:
        return []
    resolved_sources = sources_for_platform(platform)
    if not resolved_sources:
        LOGGER.info("Không có nguồn nào đang bật cho nền tảng '%s'.", platform or "all")
        return []
    seen_urls, seen_ids = _existing_bank_keys()
    candidates = discover_video_links(
        sources=resolved_sources,
        max_per_source=max(30, top_n * 6),
        seen_urls=seen_urls,
        seen_ids=seen_ids,
    )
    effective_pool = max(pool, top_n * 3, min(BEST_POOL_MAX, len(resolved_sources) * 2))
    ranked = rank_best(candidates, pool=effective_pool)
    if not ranked:
        LOGGER.info("Không tìm thấy video hài khỉ mới nào để xếp hạng.")
        return []
    LOGGER.info(
        "Top content theo điểm viral: %s",
        ", ".join(f"{v.viral_score:g} {v.title[:30]!r}" for v in ranked[:5]),
    )
    entries = _harvest_candidates(
        ranked, top_n, skip_gemini_extract=skip_gemini_extract, max_attempts=len(ranked),
    )
    entries.sort(key=lambda e: -float((e.get("meta") or {}).get("viral_score") or 0))
    return entries
