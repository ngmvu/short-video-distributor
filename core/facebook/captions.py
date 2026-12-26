"""Two Facebook accounts, two different posts.

👤 personal profile (no Graph API → the ready video + caption are sent to Telegram to post by hand)
📄 Page (Graph API Reels) — gets its own caption + hashtags, checked to differ from the personal one,
   and a hook-first cut of the video (core.meme_library.hook_first), so the two posts are not copies.

Names shown in Telegram: FB_PERSONAL_NAME / FB_PAGE_NAME in .env.
"""
from __future__ import annotations

import difflib
import logging
import os
import re
import unicodedata
from typing import Any

LOGGER = logging.getLogger("short_video_distributor.fb_captions")

ACCOUNTS = ("personal", "page")
ACCOUNT_ICONS = {"personal": "👤", "page": "📄"}
MAX_CAPTION_SIMILARITY = 0.6  # difflib ratio of the two captions (hashtags excluded)
# Facebook hashtags are fixed, not made up per video: #reelsfb + the channel's own tag.
FB_BASE_TAG = "reelsfb"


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


def channel_tag(account: str = "page") -> str:
    """#KhiMocTV / #NguyenMinhVu from FB_PAGE_NAME / FB_PERSONAL_NAME (empty when no name is set)."""
    name = os.getenv("FB_PAGE_NAME" if account == "page" else "FB_PERSONAL_NAME", "").strip()
    if not name:
        return ""
    words = unicodedata.normalize("NFD", name)
    words = "".join(ch for ch in words if unicodedata.category(ch) != "Mn").replace("đ", "d").replace("Đ", "D")
    return "".join(w[:1].upper() + w[1:] for w in re.findall(r"[A-Za-z0-9]+", words))


def brand_tag() -> str:
    """The Page's tag (#KhiMocTV)."""
    return channel_tag("page")


def facebook_hashtags(account: str) -> list[str]:
    """Hashtags of a Facebook post: always just #reelsfb + #<channel name>."""
    tag = channel_tag(account)
    return [FB_BASE_TAG] + ([tag] if tag and tag.lower() != FB_BASE_TAG else [])


def _strip_tags(text: str) -> str:
    return re.sub(r"(?:^|\s)#\w+", " ", text or "", flags=re.UNICODE).strip()


def personal_post(idea: dict[str, Any]) -> dict[str, Any]:
    """The caption + hashtags of the personal post (the script's Facebook post)."""
    posts = idea.get("social_posts") or {}
    fb, yt = posts.get("facebook") or {}, posts.get("youtube") or {}
    caption = str(fb.get("caption") or idea.get("caption") or yt.get("caption") or idea.get("title") or "").strip()
    return {
        "caption": _strip_tags(caption),
        "hashtags": facebook_hashtags("personal"),
    }


def check_distinct(personal: dict[str, Any], page: dict[str, Any]) -> list[str]:
    """Why the Page caption is too close to the personal one (empty list = fine). Hashtags are fixed
    per account (#reelsfb + channel tag), so only the captions are compared."""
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
    return problems


def _fallback_page_post(idea: dict[str, Any], personal: dict[str, Any]) -> dict[str, Any]:
    """Page post built from other parts of the script."""
    quote = str(idea.get("viral_quote") or "").strip().strip('"')
    hook = str(idea.get("hook_summary") or idea.get("title") or "").strip()
    name = account_name("page")
    lines = [f"🐒 \"{quote}\" 🤣" if quote else f"🐒 {hook} 🤣"]
    if quote and hook:
        lines.append(f"Tình huống: {hook}")
    lines.append("Đoạn cuối mới là đỉnh — xem hết nhé! 👀")
    lines.append(f"👉 Theo dõi {name} để xem khỉ lầy mỗi ngày!" if name != "Page" else "👉 Theo dõi Page để xem khỉ lầy mỗi ngày!")
    hashtags = facebook_hashtags("page")
    return {"caption": "\n".join(lines), "hashtags": hashtags, "source": "mẫu dự phòng"}


def page_post(idea: dict[str, Any], personal: dict[str, Any] | None = None) -> dict[str, Any]:
    """Caption + hashtags for the Page, guaranteed different from the personal post:
    the "facebook_page" post the script (Antigravity / Gemini) wrote → a built-in template.
    No AI call at posting time."""
    personal = personal or personal_post(idea)
    own = (idea.get("social_posts") or {}).get("facebook_page")
    if isinstance(own, dict) and own.get("caption"):
        post = {"caption": _strip_tags(str(own["caption"])), "hashtags": facebook_hashtags("page"),
                "source": "kịch bản"}
        problems = check_distinct(personal, post)
        if not problems:
            return post
        LOGGER.info("Caption Page của kịch bản chưa đạt: %s — dùng mẫu dự phòng.", "; ".join(problems))
    return _fallback_page_post(idea, personal)


def full_text(post: dict[str, Any]) -> str:
    """Caption followed by its hashtags, ready to paste / publish."""
    tags = " ".join(f"#{t}" for t in post.get("hashtags", []))
    return f"{post.get('caption', '').strip()}\n\n{tags}".strip()
