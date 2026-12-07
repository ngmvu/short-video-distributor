"""Two Facebook accounts, two different posts.

👤 personal profile (no Graph API → the ready video + caption are sent to Telegram to post by hand)
📄 Page (Graph API Reels) — gets its own caption + hashtags, checked to differ from the personal one,
   and a hook-first cut of the video (core.meme_library.hook_first), so the two posts are not copies.

Names shown in Telegram: FB_PERSONAL_NAME / FB_PAGE_NAME in .env.
"""
from __future__ import annotations

import difflib
import hashlib
import logging
import os
import re
import unicodedata
from typing import Any

LOGGER = logging.getLogger("short_video_distributor.fb_captions")

ACCOUNTS = ("personal", "page")
ACCOUNT_ICONS = {"personal": "👤", "page": "📄"}
MAX_CAPTION_SIMILARITY = 0.6  # difflib ratio of the two captions (hashtags excluded)
MAX_SHARED_TAGS = 0.4  # share of the Page's hashtags that may also be on the personal post
PAGE_TAG_POOL = (
    "khihaihuoc", "khilay", "haikhi", "cuoibebung", "videohai", "giaitri", "hainhat",
    "cuoiradieu", "khithongminh", "chuyenthuongngay", "haivl", "xuhuong", "reelsviet", "cuoixiu",
)


def account_name(account: str) -> str:
    if account == "page":
        return os.getenv("FB_PAGE_NAME", "").strip() or "Page"
    return os.getenv("FB_PERSONAL_NAME", "").strip() or "Cá nhân"


def account_label(account: str) -> str:
    return f"{ACCOUNT_ICONS.get(account, '')} {account_name(account)}".strip()


def _plain(text: str) -> str:
    text = unicodedata.normalize("NFD", text.lower())
    text = "".join(ch for ch in text if unicodedata.category(ch) != "Mn").replace("đ", "d")
    return re.sub(r"[^a-z0-9]+", "", text)


def brand_tag() -> str:
    """#KhiMocTV from FB_PAGE_NAME (empty when no name is set)."""
    name = os.getenv("FB_PAGE_NAME", "").strip()
    if not name:
        return ""
    words = unicodedata.normalize("NFD", name)
    words = "".join(ch for ch in words if unicodedata.category(ch) != "Mn").replace("đ", "d").replace("Đ", "D")
    return "".join(w[:1].upper() + w[1:] for w in re.findall(r"[A-Za-z0-9]+", words))


def _tags(raw: Any) -> list[str]:
    from core.social_uploader import parse_hashtags

    return [t for t in parse_hashtags(raw or "") if t.lower() != "shorts"]


def _strip_tags(text: str) -> str:
    return re.sub(r"(?:^|\s)#\w+", " ", text or "", flags=re.UNICODE).strip()


def personal_post(idea: dict[str, Any]) -> dict[str, Any]:
    """The caption + hashtags of the personal post (the script's Facebook post)."""
    posts = idea.get("social_posts") or {}
    fb, yt = posts.get("facebook") or {}, posts.get("youtube") or {}
    caption = str(fb.get("caption") or idea.get("caption") or yt.get("caption") or idea.get("title") or "").strip()
    return {
        "caption": _strip_tags(caption),
        "hashtags": _tags(fb.get("hashtags") or idea.get("hashtags") or yt.get("hashtags")),
    }


def check_distinct(personal: dict[str, Any], page: dict[str, Any]) -> list[str]:
    """Why the Page post is too close to the personal one (empty list = fine)."""
    problems = []
    a, b = _strip_tags(personal.get("caption", "")), _strip_tags(page.get("caption", ""))
    if not b:
        problems.append("caption Page trống")
    elif _plain(a) == _plain(b):
        problems.append("caption giống hệt")
    else:
        ratio = difflib.SequenceMatcher(None, _plain(a), _plain(b)).ratio()
        if ratio > MAX_CAPTION_SIMILARITY:
            problems.append(f"caption giống {ratio:.0%}")
    mine = {t.lower() for t in personal.get("hashtags", [])}
    theirs = [t.lower() for t in page.get("hashtags", [])]
    if len(theirs) < 3:
        problems.append("Page cần ít nhất 3 hashtag")
    elif sum(t in mine for t in theirs) / len(theirs) > MAX_SHARED_TAGS:
        problems.append("hashtag trùng quá nhiều")
    return problems


def _fallback_page_post(idea: dict[str, Any], personal: dict[str, Any]) -> dict[str, Any]:
    """Page post built from other parts of the script, with hashtags the personal post does not use."""
    quote = str(idea.get("viral_quote") or "").strip().strip('"')
    hook = str(idea.get("hook_summary") or idea.get("title") or "").strip()
    name = account_name("page")
    lines = [f"🐒 \"{quote}\" 🤣" if quote else f"🐒 {hook} 🤣"]
    if quote and hook:
        lines.append(f"Tình huống: {hook}")
    lines.append("Đoạn cuối mới là đỉnh — xem hết nhé! 👀")
    lines.append(f"👉 Theo dõi {name} để xem khỉ lầy mỗi ngày!" if name != "Page" else "👉 Theo dõi Page để xem khỉ lầy mỗi ngày!")
    mine = {t.lower() for t in personal.get("hashtags", [])}
    seed = int(hashlib.sha1(str(idea.get("title") or "").encode("utf-8")).hexdigest(), 16)
    pool = [t for t in PAGE_TAG_POOL if t not in mine]
    start = seed % max(1, len(pool))
    picked = (pool[start:] + pool[:start])[:5]
    brand = brand_tag()
    hashtags = ([brand] if brand and brand.lower() not in mine else []) + picked
    return {"caption": "\n".join(lines), "hashtags": hashtags, "source": "mẫu dự phòng"}


def page_post(idea: dict[str, Any], personal: dict[str, Any] | None = None) -> dict[str, Any]:
    """Caption + hashtags for the Page, guaranteed different from the personal post:
    the "facebook_page" post the script (Antigravity / Gemini) wrote → a built-in template.
    No AI call at posting time."""
    personal = personal or personal_post(idea)
    own = (idea.get("social_posts") or {}).get("facebook_page")
    if isinstance(own, dict) and own.get("caption"):
        post = {"caption": _strip_tags(str(own["caption"])), "hashtags": _tags(own.get("hashtags")),
                "source": "kịch bản"}
        brand = brand_tag()
        if brand and brand.lower() not in {t.lower() for t in post["hashtags"]}:
            post["hashtags"].append(brand)
        problems = check_distinct(personal, post)
        if not problems:
            return post
        LOGGER.info("Caption Page của kịch bản chưa đạt: %s — dùng mẫu dự phòng.", "; ".join(problems))
    post = _fallback_page_post(idea, personal)
    problems = check_distinct(personal, post)
    if problems:  # e.g. the personal post already uses the whole pool
        post["hashtags"] = [t for t in post["hashtags"] if t.lower() not in {h.lower() for h in personal["hashtags"]}]
    return post


def full_text(post: dict[str, Any]) -> str:
    """Caption followed by its hashtags, ready to paste / publish."""
    tags = " ".join(f"#{t}" for t in post.get("hashtags", []))
    return f"{post.get('caption', '').strip()}\n\n{tags}".strip()
