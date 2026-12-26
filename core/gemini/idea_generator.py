from __future__ import annotations

import json
import logging
import re
from pathlib import Path
from typing import Any

from google import genai

from core.config import ROOT_DIR, SKILLS_DIR, get_setting
from core.social_uploader import build_youtube_shorts_title
from core.trend_radar import TrendRadarError, get_trend_signals

LOGGER = logging.getLogger("short_video_distributor")

SKILL_FILE_PATH = SKILLS_DIR / "video-hai-two-shot-creator" / "SKILL.md"


def _load_skill_instructions() -> str:
    """The active SKILL.md: one imported from Telegram (/skill), else the repo copy."""
    from core import skill_store

    imported = skill_store.load_skill()
    if imported:
        return imported
    for candidate in (
        SKILL_FILE_PATH,
        ROOT_DIR / "video-hai-two-shot-creator" / "SKILL.md",
        ROOT_DIR / "SKILL.md",
        Path(__file__).resolve().parent.parent.parent / "skills" / "video-hai-two-shot-creator" / "SKILL.md",
        Path(__file__).resolve().parent.parent.parent / "SKILL.md",
    ):
        try:
            if candidate.is_file():
                content = candidate.read_text(encoding="utf-8").strip()
                if content:
                    return content
        except Exception:
            continue
    return ""


def _load_recent_draft_titles(limit: int = 12) -> list[str]:
    """Return recent draft titles from storage/drafts.json to avoid duplicate topics."""
    recent_titles: list[str] = []
    for candidate in (
        ROOT_DIR / "storage" / "drafts.json",
        Path(__file__).resolve().parent.parent / "storage" / "drafts.json",
    ):
        try:
            if candidate.is_file():
                saved_drafts = json.loads(candidate.read_text(encoding="utf-8"))
                if isinstance(saved_drafts, list):
                    for item in saved_drafts[-limit:]:
                        if isinstance(item, dict) and isinstance(item.get("idea"), dict):
                            t = str(item["idea"].get("title") or "").strip()
                            if t and t not in recent_titles:
                                recent_titles.append(t)
                if recent_titles:
                    break
        except Exception:
            continue
    return recent_titles


DEFAULT_FREE_FALLBACK_MODELS: tuple[str, ...] = (
    "gemini-flash-latest",
    "gemini-flash-lite-latest",
    "gemini-3.5-flash-lite",
)

FIXED_KHI_IMAGE_PROMPT = (
    "on the left, mischievous mechanic monkey wearing a dirty greasy white tank top "
    "and dark grey mechanic work trousers holding a wrench"
)
FIXED_NGUOI_IMAGE_PROMPT = (
    "on the right, middle-aged Vietnamese uncle wearing a dark matte half-helmet "
    "and dark grey work shirt"
)

DEFAULT_IDEA_STYLE = (
    "Kịch bản video ngắn hài dân gian đời thường Việt Nam bắt trend và viral mạnh trên TikTok, Facebook Reels và YouTube Shorts "
    "theo chuẩn SKILL video-hai-two-shot-creator. "
    "Bộ đôi cố định: @khi (luôn ở bên trái - on the left, mặc áo ba lỗ trắng cũ dính dầu mỡ lấm lem và quần dài thợ máy tối màu, cầm cờ-lê, "
    "xưng 'con/tui' gọi 'chú', giọng cao ranh mãnh 'high-pitched mischievous Vietnamese lip sync') là khỉ ma ranh, mồm mép, kèo trên và chủ tiệm sửa xe; "
    "@nguoi (luôn ở bên phải - on the right, đội mũ bảo hiểm nửa đầu màu tối và mặc áo thun thợ màu xám đen tối màu, "
    "xưng 'tao' gọi 'mày/khỉ', giọng trầm già gắt 'deep gruff older Vietnamese lip sync') là ông chú trung niên chất phác, nóng tính, "
    "thích thể hiện, sĩ diện, sợ vợ nhưng thường bị khỉ bắt bài. Giữ đúng cá tính, trang phục và quan hệ này. "
    "BỐI CẢNH & CHỦ ĐỀ HOÀN TOÀN TỰ DO, KHÔNG nhất thiết ở tiệm sửa xe (có thể ở chợ, quán cà phê, đám cưới, đám giỗ, bệnh viện, công sở, trường học, du lịch, nhà hàng, xóm trọ, livestream bán hàng, đồng ruộng, sân bóng, siêu thị, phòng gym, bến xe, tiệm tóc, ngân hàng, văn phòng công an phường... hoặc bất kỳ đâu hợp chủ đề); ngoại hình và tính cách bộ đôi giữ nguyên dù ở bối cảnh nào. Đa dạng tình huống hài dân gian trong đời sống Việt Nam: bắt chữ nghĩa đen / chơi chữ lươn lẹo, chữa lợn lành thành lợn què, "
    "ông chú sĩ diện bị bóc mẽ, dịch vụ khởi nghiệp bá đạo, hỏi xoáy đáp xoay, cà khịa, khách mặc cả, xe hỏng, gia đình, hàng xóm. "
    "Khi hai nhân vật đối thoại phải nhìn trực diện vào nhau (looking directly at each other), chỉ liếc nhìn camera ở nhịp gây cười hoặc cảnh kết. "
    "BẮT BUỘC đổi vai luân phiên nghiêm ngặt (Scene 1 Nhân vật A nói -> Scene 2 Nhân vật B nói -> Scene 3 Nhân vật A nói, cấm 1 nhân vật nói 2 cảnh liền). "
    "Mỗi Scene chỉ đúng 1 người nói; người nghe bắt buộc khóa câm rõ ràng (remains completely silent with closed mouth) nhưng phản ứng vi biểu cảm sống động, không đứng hình. "
    "ĐẶT DURATION: AUTO (cấm hardcode số giây cứng), thoại mỗi cảnh ngắn gọn súc tích tối đa 12-18 chữ tiếng Việt, vào thoại ngay từ đầu cảnh. "
    "Scene cuối luôn là đỉnh điểm gây cười: @nguoi chốt câu mắng 'Đúng là khỉ!' (chỉ xuất hiện duy nhất 1 lần ở cảnh cuối) và @khi cười vui vẻ hả hê."
)


_POLICY_SAFE_REPLACEMENTS: tuple[tuple[str, str], ...] = (
    (r"\bchém gió\b", "nói phét"),
    (r"\bchém\b", "cắt"),
    (r"\bgiết\b", "hạ"),
    (r"\bđâm chết\b", "đụng trúng"),
    (r"\bmáu me\b", "lem luốc"),
    (r"\bkhổ như chó\b", "khổ hết chỗ nói"),
    (r"\bnhư chó\b", "hết chỗ nói"),
    (r"\btai chó\b", "tai"),
    (r"\bhôi nách\b", "mùi dầu nhớt"),
    (r"\bhôi lách\b", "mùi dầu nhớt"),
    (r"\blàm tình\b", "chung tình"),
    (r"\bđuổi đánh\b", "trêu đùa"),
    (r"\bcãi nhau\b", "tranh luận vui"),
    (r"\barguing\b", "chatting playfully"),
    (r"\bargument\b", "playful debate"),
    (r"\bscolding\b", "teasing lightly"),
    (r"\bfurious(?:ly)?\b", "comically surprised"),
    (r"\bangry\b", "puzzled"),
    (r"\bangrily\b", "animatedly"),
    (r"\byelling\b", "speaking enthusiastically"),
    (r"\bshouting\b", "speaking animatedly"),
    (r"\buncontrollable\b", "hearty"),
    (r"\bhysterical(?:ly)?\b", "joyful"),
    (r"\bviolently\b", "playfully"),
    (r"\bviolent\b", "lively"),
    (r"\baggressively\b", "animatedly"),
    (r"\bsheer rage\b", "comic disbelief"),
    (r"\brage\b", "comic disbelief"),
    (r"\bscreaming\b", "exclaiming"),
    (r"\bslapping\b", "patting"),
    (r"\bgloating,? triumphant\b", "cheerful, playful"),
    (r"\bwheezing\b", "happy"),
)


def sanitize_flow_prompt(prompt: str) -> str:
    """Soften words that commonly trigger Google Flow's harmful-content filter."""
    cleaned = prompt
    for pattern, replacement in _POLICY_SAFE_REPLACEMENTS:
        cleaned = re.sub(
            pattern,
            lambda m, r=replacement: r.capitalize() if m.group(0)[:1].isupper() else r,
            cleaned,
            flags=re.IGNORECASE,
        )
    return cleaned


def rewrite_policy_safe_prompt(prompt: str, attempt: int = 1) -> str:
    """Rewrite a Flow video prompt that was flagged by Flow's policy filter so it can be retried
    on the same account. Prefers local Antigravity Bridge (0 Gemini API key), falling back to
    Gemini API and keyword sanitization only if Antigravity is unavailable.
    """
    sanitized = sanitize_flow_prompt(prompt)
    try:
        from core import antigravity_bridge as ag

        if ag.is_bridge_configured():
            rewritten = ag.rewrite_policy_safe_prompt_with_antigravity(sanitized, attempt=attempt)
            rewritten = re.sub(r"^```[a-zA-Z]*\s*|\s*```$", "", rewritten).strip()
            if rewritten and len(rewritten) >= 20:
                LOGGER.info("Đã dùng Antigravity sửa lại prompt vi phạm chính sách (lần %d).", attempt)
                return sanitize_flow_prompt(rewritten)
    except Exception as exc:  # noqa: BLE001
        LOGGER.warning("Antigravity chưa sửa được prompt vi phạm chính sách (%s); thử Gemini API dự phòng.", exc)

    is_showcase_prompt = any(t in sanitized.lower() for t in ("@male", "@female", "lookbook"))
    if is_showcase_prompt:
        instruction = (
            "Google Flow rejected or failed to generate the fashion product showcase video prompt below.\n"
            f"This is rewrite attempt #{attempt}. Rewrite it so it passes Google Flow / Veo 100% cleanly:\n"
            "- KEEP the exact character tag (@male or @female) and the exact garment colors/items.\n"
            "- KEEP IT VERY SHORT & CRISP: 30–50 English words (~220–300 chars max), with `[0s-4s]: ... [4s-8s]: ...`.\n"
            "- Use purely positive, calm fashion lookbook phrasing. Avoid region/ethnicity labels, brand names, "
            "or rigid uppercase 'NO' words. End with: Clean image, no text, no watermarks.\n"
            "- Return ONLY the rewritten prompt text (no markdown fences, no explanations).\n\n"
            f"ORIGINAL PROMPT:\n{sanitized}"
        )
    else:
        instruction = (
            "Google Flow just rejected the video prompt below with: "
            "'This generation might violate our policies. Please try a different prompt.'\n"
            f"This is safety rewrite attempt #{attempt}. Rewrite the prompt so it passes Google Flow's "
            "safety filter 100% cleanly:\n"
            "- KEEP all character tags (@khi, @nguoi, @baby, @Voice_Khi, @Voice_Nguoi), LEFT/RIGHT positions, "
            "outfits, Vietnamese dialogue format, and lighthearted comedy tone.\n"
            "- REMOVE or SOFTEN anything that might trigger safety filters: arguing/fighting/anger/scolding, "
            "pointing aggressively, money/cash/scamming/debt words, weapons/tools raised, insults, distress, "
            "or harsh Vietnamese slang. Turn conflict into friendly, playful, family-friendly banter.\n"
            "- If the Vietnamese dialogue itself contains harsh/sensitive words (money scam, hitting, insulting), "
            "soften those Vietnamese words slightly while keeping the joke funny.\n"
            "- Return ONLY the rewritten prompt text (no markdown fences, no explanations).\n\n"
            f"ORIGINAL PROMPT:\n{sanitized}"
        )
    try:
        rewritten = _call_gemini_api(instruction, temperature=0.5, json_mode=False).strip()
        rewritten = re.sub(r"^```[a-zA-Z]*\s*|\s*```$", "", rewritten).strip()
        if rewritten and len(rewritten) >= 20:
            return sanitize_flow_prompt(rewritten)
    except Exception as exc:  # noqa: BLE001
        LOGGER.warning("Gemini không sửa được prompt vi phạm chính sách (%s); dùng bản lọc từ khóa.", exc)
    return sanitized


def _clean_scene_prompt(prompt: str) -> str:
    cleaned = prompt.strip()
    cleaned = re.sub(
        r"^(?:Vertical\s+9:16\s+framing\.?\s*|Handheld\s+camera\s+style\.?\s*|Climax\.?\s*)+",
        "",
        cleaned,
        flags=re.IGNORECASE,
    ).strip()
    return sanitize_flow_prompt(cleaned)


def _format_hashtag_str(raw: Any, default_str: str) -> str:
    if isinstance(raw, list):
        tokens: list[str] = []
        for item in raw:
            if isinstance(item, str):
                tokens.extend(item.replace(",", " ").split())
    elif isinstance(raw, str):
        tokens = raw.replace(",", " ").split()
    else:
        tokens = []
    cleaned: list[str] = []
    seen: set[str] = set()
    for token in tokens:
        tag = token.strip().lstrip("#").strip()
        if not tag:
            continue
        low = tag.lower()
        if low not in seen:
            seen.add(low)
            cleaned.append(f"#{tag}")
    return " ".join(cleaned) if cleaned else default_str


def format_five_part_script(idea: dict[str, Any]) -> str:
    """Format an idea dictionary into the 5-part Vietnamese script & Google Flow Agent prompt."""
    if isinstance(idea.get("full_script_text"), str) and idea["full_script_text"].strip():
        return idea["full_script_text"].strip()

    title = str(idea.get("title") or "Video ngắn hài hước").strip()
    setting = str(
        idea.get("setting")
        or "Không gian đời thường bình dân Việt Nam gần gũi, chi tiết sống động"
    ).strip()
    twist_highlight = str(
        idea.get("twist_highlight")
        or "Tình huống đảo ngược bất ngờ giữa lời nói khoác lác ban đầu và phản ứng thật hài hước lúc cao trào."
    ).strip()
    duration_seconds = idea.get("duration_seconds", 20)
    total_duration_label = str(
        idea.get("total_duration_label")
        or f"~{duration_seconds} giây (đã bù thêm 1–2 giây mỗi cảnh để thoại đọc thong thả, không bị ngắt cụt)"
    ).strip()

    scenes = [s for s in idea.get("scenes", []) if isinstance(s, dict)]
    last_dialogue = ""
    for s in reversed(scenes):
        if str(s.get("dialogue") or "").strip():
            last_dialogue = str(s["dialogue"]).strip()
            break
    viral_quote = str(idea.get("viral_quote") or last_dialogue or title).strip().strip('"')

    hook_summary = str(
        idea.get("hook_summary")
        or (scenes[0].get("scene_title") if len(scenes) >= 1 else "Mở đầu gây chú ý ngay giây đầu tiên.")
        or "Mở đầu gây chú ý ngay giây đầu tiên."
    ).strip()
    conflict_summary = str(
        idea.get("conflict_summary")
        or (scenes[1].get("scene_title") if len(scenes) >= 2 else "Tình huống bất ngờ đẩy mâu thuẫn lên cao.")
        or "Tình huống bất ngờ đẩy mâu thuẫn lên cao."
    ).strip()
    twist_summary = str(
        idea.get("twist_summary")
        or (scenes[2].get("scene_title") if len(scenes) >= 3 else "Màn bóc mẽ hài hước và cái kết quê độ.")
        or "Màn bóc mẽ hài hước và cái kết quê độ."
    ).strip()

    if not hook_summary.lower().startswith("hook"):
        hook_summary = f"Hook: {hook_summary}"
    if not conflict_summary.lower().startswith("conflict"):
        conflict_summary = f"Conflict: {conflict_summary}"
    if not twist_summary.lower().startswith("twist"):
        twist_summary = f"Twist: {twist_summary}"

    scene_blocks: list[str] = []
    for idx, scene in enumerate(scenes, start=1):
        first_frame = str(scene.get("first_frame") or "").strip()
        prompt_str = str(scene.get("prompt") or "").strip()
        if first_frame:
            scene_blocks.append(
                f"Scene {idx}\nInput / First Frame: {first_frame}\n\n{prompt_str}"
            )
        else:
            scene_blocks.append(f"Scene {idx}\n\n{prompt_str}")

    overlay_text = str(
        idea.get("overlay_text") or f"Khi {title.lower()}..."
    ).strip().strip('"')
    hashtags_str = _format_hashtag_str(
        idea.get("hashtags")
        or idea.get("social_posts", {}).get("tiktok", {}).get("hashtags"),
        "#chuyendoithuong #haivl #reelsfb #trending",
    )
    raw_caption = str(
        idea.get("caption")
        or idea.get("social_posts", {}).get("facebook", {}).get("caption")
        or f"Chuyện đời thường mà ai nghe cũng thấy quen: {twist_highlight}"
    ).strip().strip('"')
    if hashtags_str and hashtags_str.split()[0].lower() not in raw_caption.lower():
        full_caption = f"{raw_caption} {hashtags_str}".strip()
    else:
        full_caption = raw_caption

    engagement_prompt = str(
        idea.get("engagement_prompt")
        or "Bạn từng gặp tình huống giống vậy chưa? Kể lại ở phần bình luận nhé!"
    ).strip().strip('"')

    scenes_joined = "\n\n".join(scene_blocks)
    return (
        f"PHẦN 1 – THÔNG TIN VIDEO\n"
        f"Tên video: {title}\n\n"
        f"Bối cảnh: {setting}\n\n"
        f"Điểm gây cười & Cú twist: {twist_highlight}\n\n"
        f"Thời lượng tổng: {total_duration_label}\n\n"
        f"Câu thoại viral nhất: \"{viral_quote}\"\n\n"
        f"PHẦN 2 – TÓM TẮT KỊCH BẢN\n"
        f"{hook_summary}\n\n"
        f"{conflict_summary}\n\n"
        f"{twist_summary}\n\n"
        f"PHẦN 3 – GOOGLE FLOW PROMPTS\n"
        f"{scenes_joined}\n\n"
        f"PHẦN 4 – TEXT & CAPTION\n"
        f"Text trên video: \"{overlay_text}\"\n\n"
        f"Caption: \"{full_caption}\"\n\n"
        f"Hashtag: {hashtags_str}\n\n"
        f"PHẦN 5 – GỢI Ý TƯƠNG TÁC\n"
        f"\"{engagement_prompt}\""
    )


def _is_kids_idea(idea: dict[str, Any]) -> bool:
    from core import kids

    return kids.is_kids_idea(idea)


def _kids_performance_note(tag: str) -> str:
    from core import kids

    return kids.performance_note(tag)


def format_flow_agent_prompt(idea: dict[str, Any]) -> str:
    """Format only the scene generation prompt to paste into Google Flow's Agent tab (no PHẦN 1/2/4/5 and no hardcoded seconds)."""
    scenes = [s for s in idea.get("scenes", []) if isinstance(s, dict)]
    scene_count = len(scenes)
    lines: list[str] = [
        f"Create exactly {scene_count} separate video clips, one for each Scene below. "
        f"Generate all {scene_count} scenes; do not stop after the first. "
        "If Flow requires approval to continue, continue after approval until all "
        "requested scenes are generated.",
        "",
    ]
    char1_tag = _opt_setting("CHARACTER_1_TAG", "@khi")
    char1_voice = _opt_setting("CHARACTER_1_VOICE", "@Voice_Khi")
    char2_tag = _opt_setting("CHARACTER_2_TAG", "@nguoi")
    char2_voice = _opt_setting("CHARACTER_2_VOICE", "@Voice_Nguoi")

    if _is_kids_idea(idea):  # 🧒 @baby alone + off-screen storyteller: no speaker/listener pair
        for idx, scene in enumerate(scenes, start=1):
            tag = str(scene.get("first_frame") or "").strip() or _opt_setting("CHARACTER_KIDS_TAG", "@baby")
            prompt_str = sanitize_flow_prompt(str(scene.get("prompt") or "").strip())
            lines.append(
                f"Scene {idx} — Input / First Frame: {tag}: {prompt_str}\n"
                + _kids_performance_note(tag.split("+")[0].strip())
            )
        return "\n".join(lines)
    if str(idea.get("remake_mode") or "").strip().lower() == "silent_monkey":  # 🐒 chỉ khỉ, no dialogue
        for idx, scene in enumerate(scenes, start=1):
            tag = (str(scene.get("first_frame") or "").split("+")[0].strip() or char1_tag)
            prompt_str = sanitize_flow_prompt(str(scene.get("prompt") or "").strip())
            lines.append(
                f"Scene {idx} — Input / First Frame: {tag}: {prompt_str}\n"
                f"PERFORMANCE: {tag} is the only character on screen — silent physical comedy: no speech, "
                "no lip-sync, no narrator, no other people; never freeze."
            )
        return "\n".join(lines)

    for idx, scene in enumerate(scenes, start=1):
        first_frame = str(scene.get("first_frame") or "").strip()
        voice = str(scene.get("voice") or "").strip()
        if voice.casefold() == char1_voice.casefold():
            speaker_tag, listener_tag = char1_tag, char2_tag
        elif voice.casefold() == char2_voice.casefold():
            speaker_tag, listener_tag = char2_tag, char1_tag
        else:
            frame_tags = [
                tag
                for tag in re.findall(r"@[\w.]+", first_frame)
                if not tag.lower().startswith("@voice")
            ]
            frame_speaker = frame_tags[0] if frame_tags else ""
            speaker_tag = (
                frame_speaker
                if frame_speaker in {char1_tag, char2_tag}
                else (char2_tag if idx % 2 else char1_tag)
            )
            listener_tag = char1_tag if speaker_tag == char2_tag else char2_tag
        if not first_frame:
            speaker_voice = (
                char1_voice if speaker_tag == char1_tag else char2_voice
            )
            first_frame = f"{speaker_tag} + {listener_tag} + {speaker_voice}"
        prompt_str = sanitize_flow_prompt(str(scene.get("prompt") or "").strip())
        speakers = [s for s in (scene.get("speakers") or []) if isinstance(s, str)]
        if len(set(speakers)) >= 2:  # SKILL turn-taking: the DIALOGUE block names each speaker
            lines.append(
                f"Scene {idx} — Input / First Frame: {first_frame}: {prompt_str}\n"
                f"PERFORMANCE: {speakers[0]} speaks first, then {speakers[1]} answers; while one "
                "speaks the other keeps a closed mouth but keeps reacting; never freeze."
            )
            continue
        lines.append(
            f"Scene {idx} — Input / First Frame: {first_frame}: {prompt_str}\n"
            f"PERFORMANCE: {speaker_tag} is the only speaker, faces camera with a clearly "
            f"visible face, and lip-syncs the dialogue. {listener_tag} stays silent with "
            "a relaxed closed mouth and no lip-sync, but visibly reacts throughout with "
            "eye/head movement, changing expressions, nods, posture shifts, or small "
            "natural gestures; never freeze or hold a static pose."
        )
    return "\n".join(lines)


def _normalize_social_posts(
    raw_posts: Any,
    fallback_title: str,
    scenes: list[dict[str, Any]] | None = None,
    fallback_caption: str = "",
    fallback_hashtags: str = "",
) -> dict[str, dict[str, str]]:
    """tiktok / facebook (👤 personal) / youtube posts, always filled in; plus "facebook_page" (📄 Page)
    when the script wrote one — otherwise core.facebook.captions builds a distinct Page post at posting time."""
    posts = _normalize_platform_posts(raw_posts, fallback_title, scenes, fallback_caption, fallback_hashtags)
    page = raw_posts.get("facebook_page") if isinstance(raw_posts, dict) else None
    if isinstance(page, dict) and str(page.get("caption") or "").strip():
        posts["facebook_page"] = {
            "title": str(page.get("title") or posts["facebook"]["title"]).strip()[:150],
            "caption": str(page["caption"]).strip(),
            "hashtags": _format_hashtag_str(page.get("hashtags"), ""),
        }
    return posts


def _normalize_platform_posts(
    raw_posts: Any,
    fallback_title: str,
    scenes: list[dict[str, Any]] | None = None,
    fallback_caption: str = "",
    fallback_hashtags: str = "",
) -> dict[str, dict[str, str]]:
    title = (fallback_title or "Video ngắn hài hước").strip()
    dialogue_summary = ""
    if isinstance(scenes, list):
        dialogues = [
            str(s.get("dialogue", "")).strip()
            for s in scenes
            if isinstance(s, dict) and str(s.get("dialogue", "")).strip()
        ]
        if dialogues:
            dialogue_summary = " ".join(dialogues[:2])

    base_caption = (
        fallback_caption.strip()
        or (f"{title}! {dialogue_summary}".strip() if dialogue_summary else f"{title} — Xem đến cuối để thấy pha xử lý đi vào lòng đất 😂")
    )
    base_hashtags = fallback_hashtags.strip()

    raw_dict = raw_posts if isinstance(raw_posts, dict) else {}
    tt_raw = raw_dict.get("tiktok") if isinstance(raw_dict.get("tiktok"), dict) else {}
    fb_raw = raw_dict.get("facebook") if isinstance(raw_dict.get("facebook"), dict) else {}
    yt_raw = raw_dict.get("youtube") if isinstance(raw_dict.get("youtube"), dict) else {}

    tt_title = str(tt_raw.get("title") or title).strip()[:150]
    tt_caption = str(tt_raw.get("caption") or base_caption).strip()
    tt_hashtags = _format_hashtag_str(
        tt_raw.get("hashtags") or base_hashtags,
        "#chuyendoithuong #haihuoc #xuhuong #tiktokvn #trending",
    )

    fb_title = str(fb_raw.get("title") or title).strip()[:150]
    fb_caption = str(fb_raw.get("caption") or base_caption).strip()
    fb_hashtags = _format_hashtag_str(
        fb_raw.get("hashtags") or base_hashtags,
        "#chuyendoithuong #haihuoc #reelsfb #trending",
    )

    yt_caption = str(yt_raw.get("caption") or base_caption).strip()
    yt_hashtags = _format_hashtag_str(
        yt_raw.get("hashtags") or base_hashtags,
        "#Shorts #chuyendoithuong #haihuoc #trending",
    )
    if "#shorts" not in yt_hashtags.lower():
        yt_hashtags = f"#Shorts {yt_hashtags}".strip()

    yt_raw_title = str(yt_raw.get("title") or title).strip()
    yt_title = build_youtube_shorts_title(yt_raw_title, yt_hashtags, max_length=100)

    return {
        "tiktok": {
            "title": tt_title,
            "caption": tt_caption,
            "hashtags": tt_hashtags,
        },
        "facebook": {
            "title": fb_title,
            "caption": fb_caption,
            "hashtags": fb_hashtags,
        },
        "youtube": {
            "title": yt_title,
            "caption": yt_caption,
            "hashtags": yt_hashtags,
        },
    }


def _validate_ideas(ideas: Any, scene_count: int = 3) -> list[dict[str, Any]]:
    if not isinstance(ideas, list) or len(ideas) < 2:
        raise ValueError("Gemini must return a JSON list containing at least 2 ideas.")

    for index, idea in enumerate(ideas, start=1):
        if not isinstance(idea, dict) or not isinstance(idea.get("title"), str):
            raise ValueError(f"Idea {index} is missing a string title.")
        for character_key in ("character_1", "character_2"):
            character = idea.get(character_key)
            if character is not None and (
                not isinstance(character, dict)
                or not isinstance(character.get("ingredient", ""), str)
            ):
                raise ValueError(f"Idea {index} has an invalid {character_key}.")
        scenes = idea.get("scenes")
        if not isinstance(scenes, list) or len(scenes) != scene_count:
            raise ValueError(
                f"Idea {index} must contain exactly {scene_count} scenes."
            )
        for scene_index, scene in enumerate(scenes, start=1):
            required = ("duration", "prompt", "type")
            if not isinstance(scene, dict) or not all(
                isinstance(scene.get(field), str) for field in required
            ):
                raise ValueError(
                    f"Idea {index}, scene {scene_index} is missing required fields."
                )
            if scene_index > 1 and not all(
                isinstance(scene.get(field), str)
                for field in ("dialogue", "voice")
            ):
                raise ValueError(
                    f"Idea {index}, scene {scene_index} needs dialogue and voice."
                )
    return ideas


def _opt_setting(key: str, default: str) -> str:
    try:
        value = get_setting(key, default)
        return value.strip() if isinstance(value, str) and value.strip() else default
    except (KeyError, ValueError):
        return default


def _candidate_api_keys() -> list[str]:
    primary_raw = _opt_setting("GEMINI_API_KEY", "") or _opt_setting(
        "GEMINI_API_KEY1", ""
    )
    if not primary_raw:
        primary_raw = get_setting("GEMINI_API_KEY")
    fallback_raw = _opt_setting("GEMINI_FALLBACK_API_KEYS", "")
    extra_keys = [
        _opt_setting("GEMINI_API_KEY1", ""),
        _opt_setting("GEMINI_API_KEY2", ""),
        _opt_setting("GEMINI_API_KEY3", ""),
        _opt_setting("GEMINI_API_KEY4", ""),
        _opt_setting("GEMINI_API_KEY_1", ""),
        _opt_setting("GEMINI_API_KEY_2", ""),
        _opt_setting("GEMINI_API_KEY_3", ""),
        _opt_setting("GEMINI_API_KEY_4", ""),
    ]
    keys: list[str] = []
    for raw in (primary_raw, fallback_raw, *extra_keys):
        for part in raw.replace(";", ",").split(","):
            cleaned = part.strip()
            if cleaned and cleaned not in keys:
                keys.append(cleaned)
    return keys


def _candidate_models() -> list[str]:
    primary_model = get_setting("GEMINI_MODEL", "gemini-3.8-flash")
    custom_fallbacks_raw = _opt_setting("GEMINI_FALLBACK_MODELS", "")
    custom_fallbacks = [
        item.strip()
        for item in custom_fallbacks_raw.split(",")
        if item.strip()
    ]
    candidate_models: list[str] = []
    for model_name in (
        primary_model,
        *custom_fallbacks,
        *DEFAULT_FREE_FALLBACK_MODELS,
    ):
        if model_name and model_name not in candidate_models:
            candidate_models.append(model_name)
    return candidate_models


def _gemini_timeout_ms() -> int:
    """Per-request timeout so a stalled key fails over instead of hanging (default 60s)."""
    try:
        return max(10, int(_opt_setting("GEMINI_TIMEOUT_SECONDS", "60"))) * 1000
    except ValueError:
        return 60_000


_DEAD_API_KEYS: set[str] = set()
_DEAD_KEY_MARKERS = ("PERMISSION_DENIED", "API_KEY_INVALID", "API key not valid")


def _call_gemini_json(contents: Any, temperature: float = 0.9) -> str:
    """Return Gemini's JSON reply text (API keys rotate automatically when one fails / runs out)."""
    return _call_gemini_api(contents, temperature=temperature, json_mode=True)


def loads_gemini_json(raw_text: str) -> Any:
    """json.loads that tolerates the small mistakes lite models make (code fences, trailing commas)."""
    text = (raw_text or "").strip()
    try:
        return json.loads(text)
    except json.JSONDecodeError as first_error:
        repaired = re.sub(r"^```(?:json)?\s*|\s*```$", "", text, flags=re.IGNORECASE)
        repaired = re.sub(r",(\s*[}\]])", r"\1", repaired)
        try:
            return json.loads(repaired)
        except json.JSONDecodeError:
            raise first_error from None


def _call_gemini_parsed(contents: Any, temperature: float, validate: Any = None, attempts: int = 2) -> Any:
    """Call Gemini, parse (and optionally validate) the JSON; ask again once if it is malformed."""
    last_error: Exception | None = None
    for attempt in range(1, attempts + 1):
        raw_text = _call_gemini_json(contents, temperature=temperature)
        try:
            parsed = loads_gemini_json(raw_text)
            return validate(parsed) if validate else parsed
        except (json.JSONDecodeError, ValueError) as exc:
            last_error = exc
            if attempt < attempts:
                LOGGER.warning("Gemini trả JSON lỗi (%s); hỏi lại lần %d/%d...", exc, attempt + 1, attempts)
    assert last_error is not None
    raise last_error


_EXHAUSTED_KEY_MARKERS = ("RESOURCE_EXHAUSTED", "429", "quota", "rate limit", "Too Many Requests")
# api_key -> monotonic time until which the key is skipped (quota / rate limit hit).
_EXHAUSTED_API_KEYS: dict[str, float] = {}


def _exhausted_cooldown_seconds() -> float:
    try:
        return max(60.0, float(_opt_setting("GEMINI_KEY_COOLDOWN_SECONDS", "3600")))
    except ValueError:
        return 3600.0


def _usable_api_keys() -> list[str]:
    """Keys in configured order, skipping invalid keys and keys still cooling down after a 429."""
    import time as _time

    all_keys = _candidate_api_keys()
    now = _time.monotonic()
    for key, until in list(_EXHAUSTED_API_KEYS.items()):
        if until <= now:
            _EXHAUSTED_API_KEYS.pop(key, None)
    usable = [k for k in all_keys if k not in _DEAD_API_KEYS and k not in _EXHAUSTED_API_KEYS]
    if usable:
        return usable
    # Everything is cooling down: try the keys whose cooldown ends first rather than failing outright.
    cooling = sorted(
        (k for k in all_keys if k not in _DEAD_API_KEYS),
        key=lambda k: _EXHAUSTED_API_KEYS.get(k, 0.0),
    )
    return cooling or all_keys


def _note_key_failure(api_key: str, exc: Exception, key_number: int) -> None:
    import time as _time

    message = str(exc)
    if any(marker in message for marker in _DEAD_KEY_MARKERS):
        _DEAD_API_KEYS.add(api_key)
        LOGGER.warning("Gemini API key #%d không hợp lệ / bị từ chối — bỏ qua key này.", key_number)
    elif any(marker.lower() in message.lower() for marker in _EXHAUSTED_KEY_MARKERS):
        _EXHAUSTED_API_KEYS[api_key] = _time.monotonic() + _exhausted_cooldown_seconds()
        LOGGER.warning(
            "Gemini API key #%d đã hết quota / bị giới hạn — tạm bỏ qua %d phút, chuyển key khác.",
            key_number,
            int(_exhausted_cooldown_seconds() // 60),
        )


def _call_gemini_api(
    contents: Any,
    temperature: float = 0.9,
    json_mode: bool = True,
    system_instruction: str | None = None,
) -> str:
    """generate_content with key rotation (GEMINI_API_KEY, GEMINI_API_KEY1..4, fallbacks) and model fallback."""
    all_keys = _candidate_api_keys()
    api_keys = _usable_api_keys()
    key_numbers = {key: all_keys.index(key) + 1 for key in api_keys if key in all_keys}
    generation_config: dict[str, Any] = {"temperature": temperature}
    if json_mode:
        generation_config["response_mime_type"] = "application/json"
    if system_instruction:
        generation_config["system_instruction"] = system_instruction
    candidate_models = _candidate_models()
    response = None
    last_error: Exception | None = None
    clients_by_key: dict[str, Any] = {}
    try:
        for model_index, model_name in enumerate(candidate_models):
            succeeded = False
            for key_index, api_key in enumerate(api_keys):
                # A key rejected earlier in this call (403 / invalid) is useless for every model.
                if api_key in _DEAD_API_KEYS and key_index + 1 < len(api_keys):
                    continue
                try:
                    if api_key not in clients_by_key:
                        clients_by_key[api_key] = genai.Client(
                            api_key=api_key,
                            http_options={"timeout": _gemini_timeout_ms()},
                        )
                    client = clients_by_key[api_key]
                    response = client.models.generate_content(
                        model=model_name,
                        contents=contents,
                        config=dict(generation_config),
                    )
                    if response and response.text:
                        if model_index > 0 or key_index > 0:
                            LOGGER.info(
                                "Đã tạo nội dung thành công bằng API key #%d trên model: %s",
                                key_numbers.get(api_key, key_index + 1),
                                model_name,
                            )
                        succeeded = True
                    else:
                        raise RuntimeError("Gemini returned an empty response.")
                except Exception as exc:
                    last_error = exc
                    _note_key_failure(api_key, exc, key_numbers.get(api_key, key_index + 1))
                    has_next_key = key_index + 1 < len(api_keys)
                    has_next_model = model_index + 1 < len(candidate_models)
                    if has_next_key:
                        LOGGER.warning(
                            "Gemini API key #%d gặp lỗi trên model '%s' (%s). Đang chuyển sang API key dự phòng #%d...",
                            key_numbers.get(api_key, key_index + 1),
                            model_name,
                            exc,
                            key_numbers.get(api_keys[key_index + 1], key_index + 2),
                        )
                        continue
                    if has_next_model:
                        next_model = candidate_models[model_index + 1]
                        LOGGER.warning(
                            "Model '%s' đang quá tải hoặc gặp lỗi (%s). Đang tự động chuyển sang model miễn phí dự phòng '%s'...",
                            model_name,
                            exc,
                            next_model,
                        )
                        break
                    raise
                if succeeded:
                    break
            if succeeded:
                break
    finally:
        for client in clients_by_key.values():
            client.close()
    if response is None or not response.text:
        if last_error is not None:
            raise last_error
        raise RuntimeError("Gemini returned an empty response.")
    return response.text


def generate_ideas(
    prompt: str | None = None,
    scene_count: int = 3,
    duration_seconds: int = 10,
    ideas_count: int = 10,
) -> list[dict[str, Any]]:
    if not 1 <= scene_count <= 20:
        raise ValueError("Scene count must be between 1 and 20.")
    if not 1 <= duration_seconds <= 180:
        raise ValueError("Duration must be between 1 and 180 seconds.")
    if not 1 <= ideas_count <= 25:
        raise ValueError("Ideas count must be between 1 and 25.")

    idea_style = get_setting("IDEA_STYLE", DEFAULT_IDEA_STYLE)
    skill_instructions = _load_skill_instructions()
    char1_tag = _opt_setting("CHARACTER_1_TAG", "@khi")
    char1_voice = _opt_setting("CHARACTER_1_VOICE", "@Voice_Khi")
    char2_tag = _opt_setting("CHARACTER_2_TAG", "@nguoi")
    char2_voice = _opt_setting("CHARACTER_2_VOICE", "@Voice_Nguoi")
    custom_prompt = (prompt or "").strip()
    recent_titles = _load_recent_draft_titles(limit=10)

    avoid_note = (
        f"\nKhông lặp lại các tiêu đề/chủ đề gần đây này: {', '.join(recent_titles)}. "
        f"Tạo {ideas_count} tình huống mới, mỗi ý tưởng khác bối cảnh và mâu thuẫn."
        if recent_titles
        else ""
    )
    user_prompt = (
        (
            f"YÊU CẦU CHỦ ĐỀ ƯU TIÊN: {custom_prompt}\n"
            "Bám sát chủ đề người dùng đưa ra; tạo các biến thể khác nhau trong đúng chủ đề đó, "
            f"không đổi sang mô-típ khác. Luôn giữ {char1_tag} là khỉ chủ tiệm sửa xe "
            f"và {char2_tag} là ông chú (đây chỉ là nhận diện nhân vật; bối cảnh và nội dung truyện "
            "tự do theo chủ đề, KHÔNG bắt buộc diễn ra ở tiệm sửa xe). "
            "Nếu có dòng Nguồn tham khảo, đó chỉ là ghi chú biên tập; không đưa nguồn, số liệu "
            "hoặc khẳng định sự kiện thật vào lời thoại hay nội dung video. Hãy biến tín hiệu "
            "tìm kiếm thành tình huống đời thường hư cấu."
            + avoid_note
        )
        if custom_prompt
        else (
            f"No additional user prompt. Tạo {ideas_count} kịch bản hài có bộ đôi cố định: {char1_tag} là khỉ ma ranh, chủ tiệm sửa xe; {char2_tag} là ông chú trung niên sĩ diện, khôn lỏi nhưng hay gặp sự cố đời thường. Mỗi kịch bản có bối cảnh và mâu thuẫn riêng, diễn ở BẤT KỲ bối cảnh nào (chợ, quán cà phê, đám cưới, đám giỗ, bệnh viện, công sở, trường học, du lịch, nhà hàng, xóm trọ, livestream bán hàng, đồng ruộng, sân bóng, siêu thị, phòng gym, bến xe, tiệm tóc, ngân hàng, văn phòng công an phường...), không nhất thiết ở tiệm sửa xe. Ưu tiên hỏi xoáy đáp xoay, cà khịa duyên, tình huống sửa xe và drama đời thường được hư cấu hóa; không gán tin đồn cho người thật. Thoại tiếng Việt ngắn gọn, tối đa 12–18 từ mỗi cảnh, vào thoại ngay đầu clip. Cảnh cuối có cú bẻ lái bất ngờ nhưng hợp lý. Mỗi cảnh dùng duration auto."
            + avoid_note
        )
    )
    scene_examples: list[dict[str, str]] = []
    for index in range(scene_count):
        is_character_1_speaking = index % 2 == 1
        speaker_tag = char1_tag if is_character_1_speaking else char2_tag
        speaker_voice = char1_voice if is_character_1_speaking else char2_voice
        listener_tag = char2_tag if is_character_1_speaking else char1_tag
        speaker_pos = "on the left" if is_character_1_speaking else "on the right"
        listener_pos = "on the right" if is_character_1_speaking else "on the left"
        speaker_timbre = (
            "high-pitched mischievous Vietnamese lip sync"
            if is_character_1_speaking
            else "deep gruff older Vietnamese lip sync"
        )
        is_last_scene = index == scene_count - 1
        listener_action = (
            "remains completely silent with closed mouth, then bursts into signature cheerful, playful hearty monkey laughter: throwing head all the way back, mouth wide open showing full upper and lower teeth in a big toothy grin, eyes squinted shut, nose crinkled, shoulders bouncing rhythmically, one hand scratching head or giving a cheeky thumbs-up while patting knee in gleeful satisfaction, glancing slyly into the camera"
            if is_last_scene and listener_tag == char1_tag
            else "remains completely silent with closed mouth and no lip-sync, but visibly reacts throughout the line: follows the speaker with eyes/head, nods or raises eyebrows, shifts posture or makes a small fitting gesture"
        )
        scene_examples.append(
            {
                "scene_title": "<short title specific to this scene>",
                "duration": "auto",
                "first_frame": f"{speaker_tag} + {listener_tag} + {speaker_voice}",
                "prompt": (
                    f"Medium two-shot, vertical 9:16 in <everyday Vietnamese setting>: "
                    "Vietnamese language audio only, strictly no English speech: "
                    f"Speaker: {speaker_pos}, {speaker_tag} with {speaker_voice}, looking directly at {listener_tag} with clearly visible face, "
                    f'speaking immediately with {speaker_timbre}: "<short Vietnamese dialogue>". '
                    f"Listener: {listener_pos}, {listener_tag} {listener_action}. "
                    f"Keep the listener naturally animated, never frozen. Only {speaker_tag} speaks."
                ),
                "dialogue": "<short Vietnamese dialogue for this scene>",
                "voice": speaker_voice,
                "type": "punchline" if is_last_scene else "dialogue",
            }
        )

    scene_examples_json = json.dumps(scene_examples, ensure_ascii=False, indent=4)
    prompt_text = """
Create exactly {ideas_count} distinct Vietnamese short-video comedy scripts featuring the SAME duo:
`{char1_tag}` is a mischievous, sharp-tongued monkey who owns a neighborhood motorbike repair shop (always positioned `on the left`, wearing a dirty greasy white tank top and dark grey mechanic work trousers, holding or using mechanic tools, addressing `{char2_tag}` as "chú" and self as "con/tui");
`{char2_tag}` is a proud, street-smart middle-aged Vietnamese uncle who is usually the shop's customer
or the monkey's friend (always positioned `on the right`, wearing a dark matte half-helmet and dark grey work shirt, addressing `{char1_tag}` as "mày/khỉ" and self as "tao"). Keep their personalities consistent and make their interaction the comic engine.
SETTING FREEDOM: the story is NOT limited to the repair shop. Each script may happen in ANY everyday Vietnamese (or travel) setting and topic (market, cafe, wedding, hospital, office, school, trip, restaurant, rented-room neighborhood, livestream, rice field, football pitch, supermarket, gym, bus station, barber, bank...). Vary settings across scripts; only the two characters' look, voices and personalities stay fixed.
The user's selected topic is the primary brief. If it is VF3 drama, keep it fictional and anonymized:
do not use real people's names or present rumors as facts. Generate different funny scenarios within
that topic rather than switching to unrelated stories.
Give every script a specific believable setting and conflict with a surprising but logical final twist.
When no topic is supplied, vary formats across the 5 core Vietnamese folk-comedy archetypes:
(1) Bắt chữ nghĩa đen / chơi chữ lươn lẹo, (2) Chữa lợn lành thành lợn què, (3) Ông chú sĩ diện bị bóc mẽ,
(4) Dịch vụ / khởi nghiệp bá đạo, (5) Đú trend / công nghệ nửa mùa, (6) Hỏi ngu / hỏi dại nghe rất có lý, (7) Hót trend & meme đang viral hôm nay (generic and fictional, no real people), as well as hỏi ngu / hỏi dại nghe có lý, bắt trend & meme đang hot (hư cấu, không nhắc người thật), hỏi AI/Google rồi làm theo sái cổ, phỏng vấn xin việc, tỏ tình/xem mắt, review quán ăn, chuyện giá cả/lương/vé Tết, thầy bói tay ngang, bóng đá/thi đấu phong trào, mẹo vặt đời sống, tranh luận vô tri, hỏi xoáy đáp xoay, cà khịa ông chú,
shop/customer misunderstandings, everyday mechanic mishaps, family, neighbors, work, transport, and viral trends.
Keep each Vietnamese dialogue to 12–18 words maximum.
1. `{char1_tag}` uses voice `{char1_voice}` (`with high-pitched mischievous Vietnamese lip sync`).
2. `{char2_tag}` uses voice `{char2_voice}` (`with deep gruff older Vietnamese lip sync`).

SKILL INSTRUCTIONS (VIDEO-HÀI-TWO-SHOT-CREATOR – HÀI DÂN GIAN & GOOGLE FLOW CHUẨN FORM):
{skill_instructions}

CRITICAL SINGLE-FRAME TWO-SHOT & POSITION RULE:
- Every single scene MUST show both configured characters `{char1_tag}` (`on the left`) and `{char2_tag}` (`on the right`) together side-by-side in a `Medium two-shot`, `vertical 9:16` frame (strictly 2 characters total).
- Always include `Vietnamese language audio only, strictly no English speech` in each scene prompt.
- Never duplicate characters or introduce extra people. Never use `reference: ...` file tags in prompts.
- The Input / First Frame MUST specify both character assets plus the speaker's voice: `{speaker_tag} + {listener_tag} + {speaker_voice}`.

CRITICAL VOICE, TIMBRE, EYE CONTACT & EXPLICIT SILENCE RULE (AI NÓI THÌ VOICE NGƯỜI ĐÓ, CHỐNG NHẦM GIỌNG):
- In each scene, EXACTLY ONE character speaks and lip-syncs, paired with their own unique voice asset and audio timbre:
  * When `{char2_tag}` (`on the right`) speaks, use voice `{char2_voice}` and specify `with deep gruff older Vietnamese lip sync: "..."`.
  * When `{char1_tag}` (`on the left`) speaks, use voice `{char1_voice}` and specify `with high-pitched mischievous Vietnamese lip sync: "..."`.
- EYE CONTACT & CAMERA BREAK: While speaking or arguing, characters MUST look directly at each other (`looking directly at each other`, `turning head facing {char1_tag}` / `eyes locked onto {char2_tag}'s face`). Only glance directly into the camera (`glancing directly into the camera`) on a sly comedic beat or during the final scene's hysterical laugh.
- NO FACE COVERINGS & NO DARK SUNGLASSES: Keep faces and mouths clearly visible and unobstructed (NO dark sunglasses covering eyes/face, NO hands covering mouth).
- EXPLICIT SILENCE & LISTENER PERFORMANCE: The non-speaking character MUST have an explicit silence lock (`on the left, {char1_tag} remains completely silent with closed mouth` or `on the right, {char2_tag} remains completely silent with closed mouth`) with NO words/audio and NO lip-sync, while reacting vividly with micro-expressions:
  * `{char2_tag}` reactions: frowning sternly with furrowed brows, pointing a finger at the monkey, or freezing in utter disbelief with mouth agape before shaking head in defeat.
  * `{char1_tag}` reactions: deadpan innocent expression, wide innocent eyes, nonchalant shoulder shrug while wiping a greasy rag or spinning a bolt, and in the FINAL scene (`Scene {scene_count}`), `{char1_tag}` MUST explode into laughter: `bursts into cheerful, playful hearty laughter, head tilted back, holding belly, patting knee, shoulders bouncing with wide-smile giggles and funny gasps of gleeful satisfaction`.
- SIGNATURE FINAL PUNCHLINE: The phrase `"Đúng là khỉ!"` spoken by `{char2_tag}` may appear AT MOST ONCE, strictly in the final scene (`Scene {scene_count}`) as the closing exclamation after being outsmarted.

CRITICAL DIALOGUE PACING & DURATION RULE (ANTI-CUTOFF):
- SAFE WORDING (Google Flow content filter): never use violent or weapon-like words in dialogue or prompts (e.g. "chém", "giết", "đâm chết", "máu", "đánh nhau", "violently", "furiously"). Use harmless comic wording instead (e.g. "cắt", "nói phét", "cà khịa").
- Do NOT hardcode fixed seconds like "(4 giây)" or "(6 giây)" in the Scene titles or prompts, because hardcoded short durations cut off the character's speech before they finish talking! Set `"duration": "auto"` for every scene.
- Keep the spoken Vietnamese dialogue in EACH scene concise, punchy, and fast-paced (maximum 15–20 Vietnamese words total per scene) so the character ALWAYS finishes speaking 100% of the sentence with a 1-second facial reaction buffer before the clip ends.
- Always instruct the character in the English prompt to start speaking immediately at the beginning of the clip (`immediately at the start... speaking briskly with lip sync: "..." — finishes speaking completely before clip ends`).

CRITICAL CHARACTER TURN-TAKING & ROLE ALTERNATION (BẮT BUỘC ĐỔI VAI LUÂN PHIÊN, CẤM NÓI LIỀN 2 SCENE):
- The 2 characters MUST STRICTLY ALTERNATE speaking turns between scenes:
  * Start with {char2_tag}, then alternate to {char1_tag}, then back to {char2_tag}.
- ABSOLUTELY FORBIDDEN: NEVER allow the same character to speak in Scene 2 and then speak AGAIN in Scene 3!

ONE-SCENE-AT-A-TIME RULE: each scene is pasted into Google Flow separately and Flow does not remember
other scenes. Every scene prompt must restate, word for word, the same CHARACTER LOCK and SET lock from the
SKILL (outfits, helmet, LEFT/RIGHT positions, location, lighting). Never write "same as before" or "continue".
Scene 1 must hook the viewer in the first 2 seconds (absurd specific line + visual gag). Keep each line 10–16 Vietnamese words.

Each idea MUST follow the exact structure below:

PHẦN 1 – THÔNG TIN VIDEO
Tên video: <title>
Bối cảnh: <setting>
Điểm gây cười & Cú twist: <twist_highlight>
Thời lượng tổng: Tự động theo độ dài thoại của 3 Scene (đảm bảo đọc trọn câu không bị ngắt cụt)
Câu thoại viral nhất: "<viral_quote>"

PHẦN 2 – TÓM TẮT KỊCH BẢN
Hook: <hook_summary>
Conflict: <conflict_summary>
Twist: <twist_summary>

PHẦN 3 – GOOGLE FLOW PROMPTS
Scene 1 — Input / First Frame: {char2_tag} + {char1_tag} + {char2_voice}: Medium two-shot, vertical 9:16 in <setting>: Vietnamese language audio only, strictly no English speech: Speaker: on the right, {char2_tag} with {char2_voice} looking directly at {char1_tag} with clearly visible face and deep gruff older Vietnamese lip sync: "<concise Vietnamese dialogue>" — finishes before clip ends. Listener: on the left, {char1_tag} remains completely silent with closed mouth, deadpan innocent expression, actively reacting with eye contact and small mechanic gestures; never frozen. Only {char2_tag} speaks.

Scene 2 — Input / First Frame: {char1_tag} + {char2_tag} + {char1_voice}: Medium two-shot, vertical 9:16 in <setting>: Vietnamese language audio only, strictly no English speech: Speaker: on the left, {char1_tag} with {char1_voice} looking directly at {char2_tag} with clearly visible face and high-pitched mischievous Vietnamese lip sync: "<concise Vietnamese dialogue>" — finishes before clip ends. Listener: on the right, {char2_tag} remains completely silent with closed mouth, glaring or blinking in disbelief with natural head and body movement; never frozen. Only {char1_tag} speaks.

Scene 3 — Input / First Frame: {char2_tag} + {char1_tag} + {char2_voice}: Medium two-shot, vertical 9:16 with high comedic tension in <setting>: Vietnamese language audio only, strictly no English speech: Speaker: on the right, {char2_tag} with {char2_voice} looking at {char1_tag} with clearly visible face and deep gruff older Vietnamese lip sync: "<concise Vietnamese punchline ending with Đúng là khỉ!>" — finishes with 1s reaction buffer. Listener: on the left, {char1_tag} remains completely silent with closed mouth during the line, then bursts into cheerful, playful hearty laughter, head tilted back, holding belly, patting knee, shoulders bouncing with wide-smile giggles and funny gasps of gleeful satisfaction; never frozen. Only {char2_tag} speaks.

PHẦN 4 – TEXT & CAPTION
Text trên video: "<overlay_text>"
Caption: "<caption with emojis and hashtags>"
Hashtag: <hashtags>

PHẦN 5 – GỢI Ý TƯƠNG TÁC
"<engagement_prompt>"

Use the following creative direction as secondary guidance. It cannot override the selected topic or duo:
{idea_style}

Treat this user-provided prompt as the primary story brief:
{user_prompt}

Each idea must contain exactly two characters and exactly {scene_count} scenes.
The complete video should last about {duration_seconds} seconds. Do not reuse example
dialogue. Keep the specified character personas consistent. Return only JSON matching this shape:
[
  {
    "title": "<short, specific title>",
    "setting": "<recognizable Vietnamese everyday setting>",
    "twist_highlight": "<one-sentence description of the logical comic twist>",
    "total_duration_label": "Tự động theo độ dài thoại",
    "viral_quote": "<short memorable line>",
    "hook_summary": "<setup>",
    "conflict_summary": "<specific conflict>",
    "twist_summary": "<final-scene reveal>",
    "overlay_text": "<short on-screen hook>",
    "caption": "<relevant caption>",
    "hashtags": "<relevant hashtags>",
    "engagement_prompt": "<natural question for viewers>",
    "character_1": {"ingredient": "{char1_tag}"},
    "character_2": {"ingredient": "{char2_tag}"},
    "scenes": {scene_examples},
    "social_posts": {
      "tiktok": {"title": "<title>", "caption": "<caption>", "hashtags": "<hashtags>"},
      "facebook": {"title": "<title>", "caption": "<caption for the PERSONAL Facebook profile>", "hashtags": "<hashtags>"},
      "facebook_page": {"title": "<title>", "caption": "<caption for the Facebook FANPAGE: different opening line and angle from the personal one, ends with a comment bait>", "hashtags": "#reelsfb"},
      "youtube": {"title": "<title>", "caption": "<caption>", "hashtags": "<hashtags>"}
    }
  }
]
The example contains exactly the requested number of scene objects; generate the same number for every idea.
""".replace("{char1_tag}", char1_tag).replace(
        "{char1_voice}", char1_voice
    ).replace(
        "{char2_tag}", char2_tag
    ).replace("{char2_voice}", char2_voice).replace("{idea_style}", idea_style).replace(
        "{skill_instructions}", skill_instructions
    ).replace(
        "{user_prompt}", user_prompt
    ).replace("{ideas_count}", str(ideas_count)).replace(
        "{scene_count}", str(scene_count)
    ).replace(
        "{duration_seconds}", str(duration_seconds)
    ).replace(
        "{scene_examples}", scene_examples_json
    )

    ideas = _call_gemini_parsed(
        prompt_text, temperature=0.9, validate=lambda data: _validate_ideas(data, scene_count)
    )
    for idea in ideas:
        for character_key, default_tag in (
            ("character_1", char1_tag),
            ("character_2", char2_tag),
        ):
            character = idea.get(character_key)
            tag = (
                character.get("ingredient")
                if isinstance(character, dict) and character.get("ingredient")
                else default_tag
            )
            idea[character_key] = {"ingredient": tag}
        for scene in idea.get("scenes", []):
            if isinstance(scene, dict) and isinstance(scene.get("prompt"), str):
                scene["prompt"] = _clean_scene_prompt(scene["prompt"])
        idea["duration_seconds"] = duration_seconds
        if custom_prompt:
            idea["user_prompt"] = custom_prompt
        idea["social_posts"] = _normalize_social_posts(
            idea.get("social_posts"),
            fallback_title=idea.get("title", ""),
            scenes=idea.get("scenes"),
            fallback_caption=str(idea.get("caption") or ""),
            fallback_hashtags=str(idea.get("hashtags") or ""),
        )
        if any(
            idea.get(k)
            for k in (
                "setting",
                "twist_highlight",
                "viral_quote",
                "hook_summary",
                "conflict_summary",
                "twist_summary",
                "overlay_text",
                "engagement_prompt",
            )
        ):
            idea["full_script_text"] = format_flow_agent_prompt(idea)
            idea["five_part_script_text"] = format_five_part_script(idea)
    return ideas


def generate_social_posts_for_video(
    video_path: str | Path | None = None,
    video_title: str = "",
    hint_text: str = "",
) -> dict[str, dict[str, str]]:
    clean_title = (video_title or "").strip()
    if not clean_title and video_path:
        clean_title = Path(video_path).stem.replace("_", " ").replace("-", " ").strip()
    clean_hint = (hint_text or "").strip()

    prompt_instruction = f"""
Bạn là chuyên gia sáng tạo nội dung video ngắn đa nền tảng tại Việt Nam (TikTok, Facebook Reels, YouTube Shorts).
Hãy viết bộ Tiêu đề (title), Caption/Mô tả (caption) và Hashtag (hashtags) tiếng Việt RIÊNG BIỆT, tối ưu thuật toán cho từng nền tảng dựa trên video này:
- Tên/Chủ đề video: "{clean_title or 'Video ngắn hài hước'}"
- Gợi ý/Mô tả thêm: "{clean_hint or 'Xem nội dung video đính kèm hoặc tên file để viết nội dung hài hước, bắt trend, kéo tương tác bình luận'}"

Yêu cầu cho từng nền tảng:
1. `tiktok`:
   - `title`: Hook cực ngắn, gây tò mò ngay 3 giây đầu (tối đa 120 ký tự).
   - `caption`: Văn phong trẻ trung, bắt trend TikTok, đặt câu hỏi hoặc tình huống kích thích người xem bình luận tranh luận.
   - `hashtags`: Chuỗi 5-7 hashtag xu hướng TikTok Việt Nam (bắt đầu bằng dấu #, cách nhau bởi dấu cách, ví dụ: "#xuhuong #tiktokvn #haihuoc ...").
2. `facebook`:
   - `title`: Tiêu đề gần gũi, đời thường, thu hút người dùng Facebook Reels.
   - `caption`: Văn phong kể chuyện đời thường hài hước, dễ đồng cảm để tăng chia sẻ và bình luận trên Fanpage.
   - `hashtags`: Chuỗi 4-6 hashtag phù hợp Facebook Reels (ví dụ: "#reelsvn #facebookreels #haihuoc ...").
3. `youtube`:
   - `title`: Tiêu đề chuẩn SEO trên YouTube Shorts (tối đa 100 ký tự), có hashtag phù hợp nội dung như `#Shorts #chuyendoithuong`.
   - `caption`: Mô tả tóm tắt nội dung hấp dẫn, kèm lời kêu gọi Like & Đăng ký kênh (Subscribe).
   - `hashtags`: Chuỗi 5-7 hashtag/từ khóa chuẩn SEO YouTube Shorts (bắt buộc có `#Shorts` và hashtag phù hợp chủ đề).

Chỉ trả về đúng JSON theo cấu trúc sau (không kèm markdown):
{{
  "general_title": "Tiêu đề ngắn gọn đại diện cho video",
  "tiktok": {{
    "title": "...",
    "caption": "...",
    "hashtags": "#xuhuong #tiktokvn ..."
  }},
  "facebook": {{
    "title": "...",
    "caption": "...",
    "hashtags": "#reelsvn #facebookreels ..."
  }},
  "youtube": {{
    "title": "... #Shorts #chuyendoithuong ...",
    "caption": "...",
    "hashtags": "#Shorts #chuyendoithuong #haihuoc ..."
  }}
}}
""".strip()

    contents: Any = prompt_instruction
    path_obj = Path(video_path) if video_path else None
    if (
        path_obj is not None
        and path_obj.is_file()
        and 0 < path_obj.stat().st_size <= 18 * 1024 * 1024
        and hasattr(genai, "types")
        and hasattr(genai.types, "Part")
        and hasattr(genai.types.Part, "from_bytes")
    ):
        try:
            video_bytes = path_obj.read_bytes()
            video_part = genai.types.Part.from_bytes(
                data=video_bytes,
                mime_type="video/mp4",
            )
            contents = [video_part, prompt_instruction]
        except Exception:
            contents = prompt_instruction

    try:
        raw_text = _call_gemini_json(contents, temperature=0.85)
    except Exception:
        if isinstance(contents, list):
            raw_text = _call_gemini_json(prompt_instruction, temperature=0.85)
        else:
            raise

    parsed = loads_gemini_json(raw_text)
    if not isinstance(parsed, dict):
        raise ValueError("Gemini did not return a JSON object for social posts.")

    resolved_title = str(parsed.get("general_title") or clean_title or "Video ngắn").strip()
    normalized = _normalize_social_posts(parsed, fallback_title=resolved_title)
    normalized["general_title"] = {"title": resolved_title, "caption": "", "hashtags": ""}
    return normalized


def suggest_trending_topics(count: int = 5) -> list[str]:
    """Turn current Google Trends signals into sourced comedy premises."""
    if not 1 <= count <= 10:
        raise ValueError("Topic suggestion count must be between 1 and 10.")

    try:
        signals = get_trend_signals(limit=50)
    except TrendRadarError as exc:
        LOGGER.exception("Could not fetch Google Trends signals.")
        raise RuntimeError(
            "Google Trends Việt Nam chưa cung cấp được dữ liệu. Hãy thử lại sau."
        ) from exc
    if len(signals) < count:
        raise RuntimeError(
            f"Google Trends Việt Nam chỉ có {len(signals)} chủ đề phù hợp; "
            f"cần ít nhất {count} để tạo gợi ý."
        )

    candidates = signals[: min(len(signals), max(count * 4, count))]
    candidate_data = [
        {
            "trend_index": index,
            "keyword": signal.title,
            "approximate_traffic": signal.approximate_traffic,
            "rss_rank": signal.source_rank,
            "channel_fit_score": signal.channel_fit_score,
        }
        for index, signal in enumerate(candidates, start=1)
    ]
    skill_instructions = _load_skill_instructions()
    recent_titles = _load_recent_draft_titles(limit=12)
    prompt = f"""
Bạn là biên kịch hài video ngắn Việt Nam theo chuẩn SKILL video-hai-two-shot-creator.
Hãy đề xuất đúng {count} tình huống cụ thể cho bộ đôi cố định:
@khi là khỉ ma ranh, chủ tiệm sửa xe; @nguoi là ông chú trung niên sĩ diện,
khôn lỏi nhưng thường gặp sự cố đời thường.

TÍN HIỆU GOOGLE TRENDS VIỆT NAM, đã xếp hạng theo độ phù hợp với kênh và lượng tìm kiếm:
{json.dumps(candidate_data, ensure_ascii=False, indent=2)}
- Chọn đúng {count} tín hiệu khác nhau bằng `trend_index`; ưu tiên chỉ số phù hợp cao.
- Chỉ dùng từ khóa làm cảm hứng rộng cho tình huống hư cấu đời thường. Không kể lại tin,
  không dùng tên người thật, không đưa số liệu/tên nguồn vào kịch bản và không tuyên bố
  nội dung đang viral trên mạng xã hội.
- Mỗi tình huống cần có mâu thuẫn rõ, bối cảnh Việt Nam gần gũi và cú bẻ lái hài hợp lý.
- Ưu tiên hỏi xoáy đáp xoay, chơi chữ, ông chú sĩ diện bị bóc mẽ, công nghệ nửa mùa,
  hỏi ngu nghe có lý, hoặc dịch vụ đời thường lươn lẹo.
- Không lặp lại các tiêu đề/chủ đề gần đây: {', '.join(recent_titles) or 'không có'}.
- Giữ nội dung hư cấu, ẩn danh, không gây tổn thương; không nhắc tới hoặc khai thác
  sự kiện nhạy cảm.

THAM CHIẾU SKILL:
{skill_instructions}

Chỉ trả về JSON array gồm chính xác {count} object hợp lệ, không thêm giải thích:
[{{"trend_index": 1, "premise": "Tình huống cụ thể có mâu thuẫn và cú bẻ lái"}}, ...]
"""
    try:
        parsed = _call_gemini_parsed(prompt, temperature=0.95)
        if isinstance(parsed, dict) and isinstance(parsed.get("topics"), list):
            parsed = parsed["topics"]
        if not isinstance(parsed, list) or len(parsed) != count:
            raise ValueError(
                f"Gemini must return exactly {count} trend-based topic suggestions."
            )

        used_indices: set[int] = set()
        topics: list[str] = []
        normalized_topics: set[str] = set()
        for entry in parsed:
            if not isinstance(entry, dict):
                raise ValueError("Gemini returned a malformed trend topic.")
            trend_index = entry.get("trend_index")
            premise = entry.get("premise")
            if (
                not isinstance(trend_index, int)
                or not 1 <= trend_index <= len(candidates)
                or trend_index in used_indices
                or not isinstance(premise, str)
                or not premise.strip()
            ):
                raise ValueError("Gemini returned an invalid trend topic reference.")

            signal = candidates[trend_index - 1]
            normalized = re.sub(r"\s+", " ", premise).casefold()
            if normalized in normalized_topics:
                raise ValueError("Gemini returned duplicate trend topic suggestions.")
            used_indices.add(trend_index)
            normalized_topics.add(normalized)
            provenance = (
                "Nguồn tham khảo: Google Trends Việt Nam"
                f" | từ khóa: {signal.title}"
                f" | hạng RSS: #{signal.source_rank}"
                f" | traffic ước tính: {signal.approximate_traffic or 'không có dữ liệu'}"
                f" | fit kênh: {signal.channel_fit_score}/100"
                f" | cập nhật: {signal.fetched_at}"
                f" | RSS: {signal.source_url}"
            )
            topics.append(f"{premise.strip()}\n{provenance}")
        return topics
    except Exception as exc:
        LOGGER.exception("Could not suggest topics via Gemini.")
        raise RuntimeError(
            "Gemini could not turn Google Trends signals into topic suggestions. "
            "Check the API key/model and try again."
        ) from exc


def rewrite_idea_twist_or_refine(
    idea: dict[str, Any], twist_only: bool = True
) -> dict[str, Any]:
    """Rewrite the punchline/twist of an idea, or polish all 3 scenes."""
    char1_tag = _opt_setting("CHARACTER_1_TAG", "@khi")
    char1_voice = _opt_setting("CHARACTER_1_VOICE", "@Voice_Khi")
    char2_tag = _opt_setting("CHARACTER_2_TAG", "@nguoi")
    char2_voice = _opt_setting("CHARACTER_2_VOICE", "@Voice_Nguoi")
    skill_instructions = _load_skill_instructions()

    title = idea.get("title", "Kịch bản hài hước")
    setting = idea.get("setting", "Việt Nam đời thường")
    scenes = idea.get("scenes", [])
    scenes_text = json.dumps(scenes, ensure_ascii=False, indent=2)

    task_desc = (
        "ĐỔI CÚ BẺ LÁI (PLOT TWIST): Giữ nguyên bối cảnh và câu dẫn ở Scene 1, nhưng hãy viết lại một cú twist hoàn toàn MỚI, bất ngờ và hài hước hơn nhiều ở Scene 2 và Scene 3!"
        if twist_only
        else f"TỐI ƯU TOÀN DIỆN KỊCH BẢN: Viết lại cả 3 Scene sao cho thoại dưới 20 chữ, cú twist ở Scene 3 bất ngờ và hợp lý; giữ đúng chủ đề đời thường cùng hai nhân vật {char1_tag} và {char2_tag}."
    )

    prompt = f"""
Bạn là đạo diễn và biên kịch video ngắn hài hước hàng đầu Việt Nam theo chuẩn SKILL video-hai-two-shot-creator.
{task_desc}
Hai tag nhân vật là asset hình ảnh/giọng nói có sẵn; không biến danh tính, loài hoặc tuổi của nhân vật thành chủ đề kịch bản. Giữ nguyên tình huống đời thường của bản gốc.

THAM CHIẾU SKILL:
{skill_instructions}

Kịch bản hiện tại:
- Tiêu đề: "{title}"
- Bối cảnh: "{setting}"
- Các cảnh hiện tại:
{scenes_text}

QUY TẮC BẮT BUỘC:
1. KHUNG HÌNH & VỊ TRÍ CỐ ĐỊNH: Mọi Scene đều là Medium two-shot, vertical 9:16 có cả {char1_tag} (on the left, thợ sửa xe áo ba lỗ trắng dính dầu mỡ) và {char2_tag} (on the right, đội mũ bảo hiểm nửa đầu màu tối, áo thợ tối màu) cạnh nhau; không nhân đôi nhân vật, không thêm người, luôn có `Vietnamese language audio only, strictly no English speech`.
2. FIRST FRAME: Bắt buộc liệt kê cả 2 nhân vật và voice:
   - Scene 1: "{char2_tag} + {char1_tag} + {char2_voice}"
   - Scene 2: "{char1_tag} + {char2_tag} + {char1_voice}"
   - Scene 3: "{char2_tag} + {char1_tag} + {char2_voice}"
3. ĐỔI VAI LUÂN PHIÊN & ÂM SẮC:
   - Scene 1: {char2_tag} nói (`with deep gruff older Vietnamese lip sync`, xưng "tao" gọi "mày/khỉ");
   - Scene 2: {char1_tag} nói (`with high-pitched mischievous Vietnamese lip sync`, xưng "con/tui" gọi "chú");
   - Scene 3: {char2_tag} nói (`with deep gruff older Vietnamese lip sync`, chốt câu "Đúng là khỉ!" duy nhất 1 lần ở cảnh cuối).
4. ÁNH NHÌN & KHÓA CÂM NGƯỜI NGHE: Khi đối thoại hai nhân vật nhìn trực diện vào nhau (`looking directly at each other`). Nhân vật không thoại phải khóa câm rõ ràng (`remains completely silent with closed mouth`) nhưng phản ứng vi biểu cảm sống động; riêng ở cuối Scene 3, {char1_tag} bùng nổ cười đắc thắng (`bursts into cheerful, playful hearty laughter, head tilted back, holding belly, patting knee, shoulders bouncing with wide-smile giggles and funny gasps of gleeful satisfaction...`).
5. THOẠI NGẮN GỌN: Dưới 15–20 từ tiếng Việt, nói nhanh, vào thoại ngay đầu cảnh.

Trả về duy nhất JSON theo cấu trúc:
{{
  "title": "{title}",
  "setting": "{setting}",
  "twist_highlight": "<tóm tắt cú twist mới ngắn gọn 1 câu>",
  "scenes": [
    {{
      "duration": "auto",
      "first_frame": "{char2_tag} + {char1_tag} + {char2_voice}",
      "dialogue": "<thoại Scene 1>",
      "voice": "{char2_voice}",
      "prompt": "Medium two-shot, vertical 9:16 in the story's everyday setting: Vietnamese language audio only, strictly no English speech: Speaker: on the right, {char2_tag} with {char2_voice}, looking directly at {char1_tag} with clearly visible face, speaking with deep gruff older Vietnamese lip sync: \\\"<thoại Scene 1>\\\" — finishes before clip ends. Listener: on the left, {char1_tag} remains completely silent with closed mouth, deadpan innocent expression, visibly reacting with eye contact and small mechanic gestures; never frozen. Only {char2_tag} speaks."
    }},
    {{
      "duration": "auto",
      "first_frame": "{char1_tag} + {char2_tag} + {char1_voice}",
      "dialogue": "<thoại Scene 2>",
      "voice": "{char1_voice}",
      "prompt": "Medium two-shot, vertical 9:16 in the story's everyday setting: Vietnamese language audio only, strictly no English speech: Speaker: on the left, {char1_tag} with {char1_voice}, looking directly at {char2_tag} with clearly visible face, speaking with high-pitched mischievous Vietnamese lip sync: \\\"<thoại Scene 2>\\\" — finishes before clip ends. Listener: on the right, {char2_tag} remains completely silent with closed mouth, freezing in disbelief with natural head and body movement; never frozen. Only {char1_tag} speaks."
    }},
    {{
      "duration": "auto",
      "first_frame": "{char2_tag} + {char1_tag} + {char2_voice}",
      "dialogue": "<thoại Scene 3>",
      "voice": "{char2_voice}",
      "prompt": "Medium two-shot, vertical 9:16 with high comedic tension in the story's everyday setting: Vietnamese language audio only, strictly no English speech: Speaker: on the right, {char2_tag} with {char2_voice}, looking at {char1_tag} with clearly visible face, speaking with deep gruff older Vietnamese lip sync: \\\"<thoại Scene 3>\\\" — finishes with 1s reaction buffer. Listener: on the left, {char1_tag} remains completely silent with closed mouth during the line, then bursts into cheerful, playful hearty laughter, head tilted back, holding belly, patting knee, shoulders bouncing with wide-smile giggles and funny gasps of gleeful satisfaction; never frozen. Only {char2_tag} speaks."
    }}
  ]
}}
"""
    try:
        parsed = _call_gemini_parsed(prompt, temperature=0.95)
        if isinstance(parsed, dict) and isinstance(parsed.get("scenes"), list) and len(parsed["scenes"]) >= 2:
            new_idea = dict(idea)
            new_idea["title"] = str(parsed.get("title") or title).strip()
            new_idea["setting"] = str(parsed.get("setting") or setting).strip()
            if parsed.get("twist_highlight"):
                new_idea["twist_highlight"] = str(parsed["twist_highlight"]).strip()
            new_idea["scenes"] = parsed["scenes"]
            new_idea["full_script_text"] = format_flow_agent_prompt(new_idea)
            return new_idea
    except Exception as exc:
        LOGGER.warning("Could not rewrite idea twist via Gemini: %s", exc)
    return idea


# ---------------------------------------------------------------------------
# Skill-driven ideas (scheduled auto-publish): SKILL.md is the primary rulebook
# ---------------------------------------------------------------------------

SKILL_MIN_SCENES, SKILL_MAX_SCENES = 3, 3  # SKILL v16.6: 3 scenes × 10s
SKILL_SCENE_SECONDS = 10


def _validate_scene_lines(lines: Any, tags: tuple[str, str], where: str, last_scene: bool) -> list[dict[str, str]]:
    """SKILL 2b: 1–2 lines per scene, one per character, @nguoi before @khi, scene 3 ends on @khi."""
    khi_tag, nguoi_tag = tags
    if not isinstance(lines, list) or not 1 <= len(lines) <= 2:
        raise ValueError(f"{where}: 'lines' must hold 1–2 dialogue lines.")
    cleaned = []
    for line in lines:
        speaker = str((line or {}).get("speaker") or "").strip() if isinstance(line, dict) else ""
        text = str((line or {}).get("text") or "").strip().strip('"“”').strip() if isinstance(line, dict) else ""
        if speaker.casefold() not in {khi_tag.casefold(), nguoi_tag.casefold()} or not text:
            raise ValueError(f"{where}: every line needs speaker {khi_tag}/{nguoi_tag} and text.")
        speaker = khi_tag if speaker.casefold() == khi_tag.casefold() else nguoi_tag
        cleaned.append({"speaker": speaker, "text": text})
    speakers = [line["speaker"] for line in cleaned]
    if len(speakers) == 2 and speakers != [nguoi_tag, khi_tag]:
        raise ValueError(f"{where}: two lines must be {nguoi_tag} first, then {khi_tag} (one each).")
    if last_scene and speakers[-1] != khi_tag:
        raise ValueError(f"{where}: the final punchline must be spoken by {khi_tag}.")
    return cleaned


def _validate_skill_ideas(
    ideas: Any, ideas_count: int, tags: tuple[str, str] = ("@khi", "@nguoi")
) -> list[dict[str, Any]]:
    """Exactly 3 scenes (SKILL v16.6), each with a Veo prompt + speaker-labelled lines."""
    if isinstance(ideas, dict):
        ideas = [ideas]
    if not isinstance(ideas, list) or not ideas:
        raise ValueError("Gemini must return a JSON list of ideas.")
    ideas = ideas[:ideas_count]
    for index, idea in enumerate(ideas, start=1):
        if not isinstance(idea, dict) or not str(idea.get("title") or "").strip():
            raise ValueError(f"Idea {index} is missing a title.")
        scenes = idea.get("scenes")
        if not isinstance(scenes, list) or not SKILL_MIN_SCENES <= len(scenes) <= SKILL_MAX_SCENES:
            raise ValueError(
                f"Idea {index} must contain exactly {SKILL_MAX_SCENES} scenes."
            )
        for scene_index, scene in enumerate(scenes, start=1):
            if not isinstance(scene, dict) or not str(scene.get("prompt") or "").strip():
                raise ValueError(f"Idea {index}, scene {scene_index} needs a prompt.")
            scene["lines"] = _validate_scene_lines(
                scene.get("lines"), tags, f"Idea {index}, scene {scene_index}",
                last_scene=scene_index == len(scenes),
            )
    return ideas


def _speaker_label(tag: str, khi_tag: str) -> tuple[str, str, str]:
    """(who, side + tag, script label) as SKILL v16.6 mục 6 writes them."""
    if tag == khi_tag:
        return "monkey", f"Left monkey ({tag})", "Monkey"
    return "man", f"Right man ({tag})", "Man"


def build_dialogue_block(
    lines: list[dict[str, str]], khi_tag: str = "@khi", nguoi_tag: str = "@nguoi",
    khi_voice: str = "high-pitched lively voice",
) -> str:
    """The DIALOGUE section (SKILL v16.6 mục 6 format), written by code from `lines` so Veo
    cannot swap who says what:
        [0s-4s]: Right man (@nguoi) speaks: Man: "..." while left monkey (@khi) listens.
        [5s-9s]: Left monkey (@khi) speaks with a high-pitched lively voice: Monkey: "..." while right man (@nguoi) listens.
    """
    windows = ["0s-4s", "5s-9s"] if len(lines) == 2 else ["0s-6s"]
    out = ["DIALOGUE — STRICT SPEAKER ORDER:"]
    for line, window in zip(lines, windows):
        _, speaker, label = _speaker_label(line["speaker"], khi_tag)
        listener_tag = nguoi_tag if line["speaker"] == khi_tag else khi_tag
        listener = _speaker_label(listener_tag, khi_tag)[1]
        voice = f" with a {khi_voice}" if line["speaker"] == khi_tag else ""
        out.append(
            f'[{window}]: {speaker} speaks{voice}: {label}: "{line["text"]}" '
            f"while {listener[0].lower()}{listener[1:]} listens."
        )
    out.append(
        "Each line is spoken ONLY by its labeled character, in this order; never swap the lines. "
        "Only the character currently speaking may move their mouth."
    )
    return "\n".join(out)


# Section headers of SKILL v16.6 mục 6 (and the older v16.1 ones), at the start of a line.
_NEXT_SECTION = (
    r"(?:ACTING(?: AND TIMING)?|CAMERA|AUDIO(?: RULES)?|STRICT (?:VIDEO RULES|CONSISTENCY)|"
    r"NEGATIVE PROMPT|STYLE)\b[^\n]*:"
)
_DIALOGUE_SECTION_RE = re.compile(
    rf"^[ \t]*DIALOGUE\b[^\n]*\n.*?(?=\n[ \t]*{_NEXT_SECTION}|\Z)",
    re.IGNORECASE | re.DOTALL | re.MULTILINE,
)
_NEXT_SECTION_RE = re.compile(rf"\n[ \t]*{_NEXT_SECTION}", re.IGNORECASE)


def apply_dialogue_block(prompt: str, block: str) -> str:
    """Replace Gemini's DIALOGUE section with ours (or add it before ACTING/CAMERA/AUDIO…, or at the end)."""
    if _DIALOGUE_SECTION_RE.search(prompt):
        return _DIALOGUE_SECTION_RE.sub(lambda _m: block, prompt, count=1)
    following = _NEXT_SECTION_RE.search(prompt)
    if following:
        return f"{prompt[:following.start()].rstrip()}\n\n{block}\n{prompt[following.start():]}"
    return f"{prompt.rstrip()}\n\n{block}"


SCENE_LOCATION_RULE = (
    "LUẬT BỐI CẢNH TỪNG CẢNH: Flow tạo MỖI cảnh riêng lẻ và nếu prompt không nói rõ đang ở đâu thì nó lấy lại nền "
    "của ảnh nhân vật / cảnh gần nhất, nên video cứ đứng mãi một chỗ. Vì vậy MỖI cảnh phải có \"location\" "
    "(tiếng Anh, cụ thể: nơi chốn + 3–4 chi tiết nền đặc trưng + ánh sáng) SUY RA TỪ NỘI DUNG/THOẠI của chính cảnh đó, "
    "VD: \"busy Vietnamese wet market stall with baskets of fish and hanging scales, morning light\". "
    "Câu chuyện di chuyển thì đổi location theo (VD: cổng nhà → quán cà phê → bãi gửi xe); câu chuyện ở yên một chỗ "
    "thì cảnh sau vẫn ghi lại ĐẦY ĐỦ location đó (không viết \"same as before\"), có thể đổi góc/khu vực khác của "
    "cùng địa điểm cho đỡ đơn điệu. Chỉ dùng sân nhà mặc định khi nội dung không gợi ý nơi nào. Trong \"prompt\" "
    "ghi dòng \"LOCATION:\" ngay trước \"FORMAT:\" và KHÔNG chép cứng câu \"outdoor Vietnamese house yard\" vào "
    "FORMAT nếu cảnh không ở sân nhà."
)

# Old SKILL FORMAT line hard-coded this yard into every scene, so Flow kept one backdrop.
_DEFAULT_YARD_RE = re.compile(
    r"(?:an?\s+)?outdoor Vietnamese house yard with green plants and light stone pavement",
    re.IGNORECASE,
)
_LOCATION_LINE_RE = re.compile(r"^[ \t]*LOCATION\b[^:\n]*:[ \t]*(.*)$", re.IGNORECASE | re.MULTILINE)
_FORMAT_LINE_RE = re.compile(r"^[ \t]*FORMAT\b", re.IGNORECASE | re.MULTILINE)
_SCENE_HEADER_RE = re.compile(r"\A[ \t]*Scene\b[^\n]*\n", re.IGNORECASE)


def _one_line(value: Any) -> str:
    return " ".join(str(value or "").split())


def location_line(location: str) -> str:
    return (
        f"LOCATION (this scene): {_one_line(location).rstrip('.')}. Show this exact place clearly in the "
        "background with its typical props and details; do not reuse the background of the character "
        "reference images or of any previous scene."
    )


def apply_scene_location(scene: dict[str, Any], fallback: str = "") -> None:
    """Give every scene prompt its own LOCATION line.

    Flow renders each scene on its own from the character ingredients, so a prompt that does not
    say where the scene happens gets the backdrop of the reference images / last clip and every
    video looks shot in one spot. Source: scene["location"], else a LOCATION line the writer put
    in the prompt, else the idea's setting.
    """
    prompt = str(scene.get("prompt") or "")
    written = _LOCATION_LINE_RE.search(prompt)
    location = _one_line(scene.get("location")) or (_one_line(written.group(1)) if written else "")
    location = location or _one_line(fallback)
    if not location or not prompt.strip():
        if location:
            scene["location"] = location
        return
    location = re.sub(r"\.\s*Show this exact place clearly.*$", "", location, flags=re.IGNORECASE)
    scene["location"] = location
    body = _LOCATION_LINE_RE.sub("", prompt)
    body = re.sub(r"\n{3,}", "\n\n", body).strip()
    if "yard" not in location.lower():
        body = _DEFAULT_YARD_RE.sub("the LOCATION given in this prompt", body)
    line = location_line(location)
    fmt = _FORMAT_LINE_RE.search(body)
    if fmt:
        body = f"{body[:fmt.start()]}{line}\n{body[fmt.start():]}"
    else:
        header = _SCENE_HEADER_RE.match(body)
        cut = header.end() if header else 0
        body = f"{body[:cut]}{line}\n{body[cut:]}"
    scene["prompt"] = body


def generate_skill_ideas(topic: str = "", ideas_count: int = 1) -> list[dict[str, Any]]:
    """Ideas written by Gemini with SKILL.md (video-hai-two-shot-creator) as the rulebook.

    Always 3 scenes × 10s (SKILL v16.6). Output uses the same idea shape as
    generate_ideas(), so drafts, Telegram approval and the Flow runner work unchanged.
    """
    ideas_count = max(1, min(int(ideas_count), 5))
    skill = _load_skill_instructions()
    if not skill:
        raise ValueError("Không tìm thấy skills/video-hai-two-shot-creator/SKILL.md.")
    char1_tag = _opt_setting("CHARACTER_1_TAG", "@khi")
    char1_voice = _opt_setting("CHARACTER_1_VOICE", "@Voice_Khi")
    char2_tag = _opt_setting("CHARACTER_2_TAG", "@nguoi")
    char2_voice = _opt_setting("CHARACTER_2_VOICE", "@Voice_Nguoi")
    recent = _load_recent_draft_titles(limit=12)
    topic = (topic or "").strip()
    brief = (
        f"TOPIC / INPUT: {topic}"
        if topic
        else "TOPIC / INPUT: (người dùng không nhập) — tự chọn một trend mạng xã hội Việt Nam đang hot "
        "(TikTok / Facebook Reels / YouTube Shorts: hashtag trong tuần, sự kiện hôm nay, chủ đề đang tranh luận) "
        "có tình huống để bẻ lái; hết trend phù hợp thì lấy mục 8 của SKILL."
    )
    # Kept in code (not only in SKILL.md) so every server keeps it: scripts ride on social trends,
    # always fictional, never real people / brands, never sad or sensitive news.
    brief += (
        "\nNếu bắt trend: chỉ mượn chủ đề, nội dung hư cấu, không nhắc tên/hình ảnh người thật hay thương hiệu, "
        "bỏ trend tin buồn, tai nạn, thiên tai, bạo lực, chính trị, tôn giáo."
    )
    if recent:
        brief += "\nKhông lặp lại các chủ đề gần đây: " + "; ".join(recent)

    prompt = f"""Bạn làm việc ĐÚNG theo SKILL dưới đây (đây là luật cao nhất, mọi phần khác chỉ là định dạng).

===== SKILL =====
{skill}
===== HẾT SKILL =====

{brief}

Viết {ideas_count} kịch bản KHÁC NHAU (khác chủ đề/cú chốt). Mỗi kịch bản ĐÚNG 3 cảnh (HOOK → PHẢN ĐÒN → CHỐT LẬT),
mỗi cảnh 10 giây — không hơn, không kém. Mỗi cảnh được dán vào Google Flow RIÊNG LẺ nên "prompt" mỗi cảnh phải theo
ĐÚNG format mục 6 của SKILL (Scene header, FORMAT, CHARACTER LOCK, DIALOGUE — STRICT SPEAKER ORDER, ACTING AND TIMING,
AUDIO RULES, STRICT CONSISTENCY, NEGATIVE PROMPT). Trong prompt tiếng Anh, gọi nhân vật đúng tag {char1_tag}
(khỉ, bên trái) và {char2_tag} (ông chú, bên phải).
LUẬT CHỐNG LỘN VAI: "lines" của mỗi cảnh có 1–2 câu, mỗi nhân vật tối đa 1 câu; nếu 2 câu thì
{char2_tag} trước, {char1_tag} sau; câu cuối của cảnh 3 là câu chốt của {char1_tag}. Ghi đúng người nói từng câu —
hệ thống sẽ tự viết mục "DIALOGUE — STRICT SPEAKER ORDER" (có mốc giây) từ "lines", nên trong "prompt" chỉ cần
để dòng "DIALOGUE — STRICT SPEAKER ORDER:" trống.
{SCENE_LOCATION_RULE}

Chỉ trả về JSON (không markdown) dạng list:
[
  {{
    "title": "<tên video ngắn, cụ thể>",
    "setting": "<bối cảnh chính suy ra từ nội dung (tiếng Việt)>",
    "hook_summary": "<hook>",
    "twist_summary": "<cú chốt lật>",
    "viral_quote": "<câu chốt vô lý-mà-đúng của {char1_tag}>",
    "caption": "<phần C: caption châm biếm + emoji 🔧😂>",
    "hashtags": "<phần D: #haihuoc #reelsfb #khibietnoi #tamhonthoxe #khikhonnan #tucdienmau + 1–2 hashtag chủ đề>",
    "engagement_prompt": "<phần E: câu mồi comment>",
    "viral_score": <số 0–10: tự chấm theo bước tự kiểm mục 9 — câu chốt có "cái lý", hook mạnh, dễ gây tranh luận, bối cảnh sáng, mỗi scene có hành động>,
    "scenes": [
      {{
        "scene_title": "<HOOK / LEO THANG / BẪY / CHỐT ...>",
        "duration": "10s",
        "location": "<English: nơi cảnh này diễn ra + 3–4 chi tiết nền, theo nội dung cảnh>",
        "lines": [
          {{"speaker": "{char2_tag}", "text": "<câu của ông chú, ≤ 15 chữ>"}},
          {{"speaker": "{char1_tag}", "text": "<câu của khỉ, ≤ 15 chữ>"}}
        ],
        "type": "<dialogue | punchline cho cảnh cuối>",
        "prompt": "<phần B: prompt Veo tiếng Anh đầy đủ theo format mục 6>"
      }}
    ],
    "youtube_title": "<tiêu đề YouTube Shorts ≤ 90 ký tự, có #Shorts>"
  }}
]"""
    ideas = _call_gemini_parsed(
        prompt, temperature=0.9,
        validate=lambda data: _validate_skill_ideas(data, ideas_count, (char1_tag, char2_tag)),
    )
    from core import skill_store

    voices = {char1_tag: char1_voice, char2_tag: char2_voice}
    khi_voice = skill_store.khi_voice_phrase(skill)  # e.g. v16.9.4: "medium-to-low pitch, ..."
    outro = skill_store.youtube_outro(skill)  # line every YouTube description must end with
    version = skill_store.skill_version(skill)
    for idea in ideas:
        # Solo modes (độc thoại / làm thơ): @nguoi never speaks nor appears in a prompt, so
        # only @khi is attached in Flow — otherwise Flow would add the man to every scene.
        with_nguoi = any(
            char2_tag in [line["speaker"] for line in scene["lines"]]
            or char2_tag.lower() in str(scene.get("prompt") or "").lower()
            for scene in idea["scenes"]
        )
        idea["character_1"] = {"ingredient": char1_tag}
        if with_nguoi:
            idea["character_2"] = {"ingredient": char2_tag}
        else:
            idea.pop("character_2", None)
        for scene in idea["scenes"]:
            lines = scene["lines"]
            speakers = [line["speaker"] for line in lines]
            other = char1_tag if speakers[0] == char2_tag else char2_tag
            scene["speakers"] = speakers
            scene["dialogue"] = " | ".join(f'{line["speaker"]}: "{line["text"]}"' for line in lines)
            scene["first_frame"] = f"{speakers[0]} + {other}" if with_nguoi else speakers[0]
            # One voice ingredient would make both lines sound alike, so two-speaker scenes carry
            # no voice asset; the voices are described in the CHARACTER LOCK instead.
            scene["voice"] = voices[speakers[0]] if len(speakers) == 1 else ""
            scene["prompt"] = apply_dialogue_block(
                _clean_scene_prompt(scene["prompt"]),
                build_dialogue_block(lines, char1_tag, char2_tag, khi_voice),
            )
            apply_scene_location(scene, idea.get("setting", ""))
            scene["duration"] = f"{SKILL_SCENE_SECONDS}s"
            scene.setdefault("type", "dialogue")
        idea["scenes"][-1]["type"] = "punchline"
        idea["duration_seconds"] = SKILL_SCENE_SECONDS * len(idea["scenes"])
        idea["total_duration_label"] = f"~{idea['duration_seconds']} giây ({len(idea['scenes'])} cảnh × 10s)"
        idea["skill"] = f"video-hai-two-shot-creator {version}".strip()
        try:
            idea["viral_score"] = max(0.0, min(10.0, float(idea.get("viral_score"))))
        except (TypeError, ValueError):
            idea["viral_score"] = 0.0
        if topic:
            idea["user_prompt"] = topic
        caption = str(idea.get("caption") or "").strip()
        bait = str(idea.get("engagement_prompt") or "").strip()
        hashtags = str(idea.get("hashtags") or "").strip()
        youtube_title = str(idea.get("youtube_title") or idea["title"]).strip()
        posts = {
            platform: {"title": idea["title"], "caption": caption, "hashtags": hashtags}
            for platform in ("tiktok", "facebook")
        }
        youtube_caption = caption.replace(outro, "").strip() if outro else caption
        posts["youtube"] = {
            "title": youtube_title,
            # the skill's required closing line (v16.9.2+) stays last, after the comment bait
            "caption": "\n\n".join(part for part in (youtube_caption, bait, outro) if part),
            "hashtags": hashtags if "#shorts" in hashtags.lower() else f"{hashtags} #Shorts".strip(),
        }
        idea["social_posts"] = _normalize_social_posts(
            posts, fallback_title=idea["title"], scenes=idea["scenes"],
            fallback_caption=caption, fallback_hashtags=hashtags,
        )
    return ideas


def extract_situation_from_video(title: str, transcript: str) -> str:
    """Kho ý tưởng: turn a hot video's speech into a short *situation* for our own script.

    Only the comic situation / conflict is kept — never the original lines — so the
    khỉ & chú script Gemini writes later is ours, not a copy.
    """
    transcript = (transcript or "").strip()[:6000]
    title = (title or "").strip()[:300]
    if not transcript and not title:
        raise ValueError("Video không có lời thoại hay tiêu đề để rút ý tưởng.")
    prompt = f"""Đây là một video ngắn đang hot. Hãy rút ra TÌNH HUỐNG gây cười của nó để kênh hài
"khỉ @khi và ông chú @nguoi" (xưng Chú–Cháu, khỉ thắng bằng một câu chốt nghe vô lý mà ngẫm lại đúng)
dựng thành kịch bản 3 cảnh của riêng mình.

Tiêu đề: {title or "(không có)"}
Lời thoại (bóc tự động, có thể sai chính tả):
{transcript or "(không có lời thoại)"}

Luật:
- Chỉ giữ tình huống / mâu thuẫn / mấu chốt gây cười. KHÔNG chép lại câu thoại gốc, không nhắc tên kênh hay người thật.
- Viết lại như đề bài cho bộ đôi khỉ – chú, 1–2 câu tiếng Việt, tối đa 220 ký tự.
- Gợi ý thêm một hướng câu chốt cho @khi khác với video gốc.
- Nếu video không có tình huống hài nào dùng được, để "situation" là chuỗi rỗng.

Chỉ trả JSON: {{"situation": "...", "punchline_angle": "..."}}"""

    def _validate(data: Any) -> dict[str, str]:
        if not isinstance(data, dict):
            raise ValueError("Gemini must return a JSON object.")
        return {
            "situation": str(data.get("situation") or "").strip(),
            "punchline_angle": str(data.get("punchline_angle") or "").strip(),
        }

    parsed = _call_gemini_parsed(prompt, temperature=0.6, validate=_validate)
    if not parsed["situation"]:
        return ""
    angle = parsed["punchline_angle"]
    return f"{parsed['situation']} (Hướng chốt gợi ý: {angle})" if angle else parsed["situation"]
