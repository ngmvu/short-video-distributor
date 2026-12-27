"""🛍 Product Showcase / TikTok Shop Ad mode (@male / @female, silent-outfit-showcase-2x10s).

Users upload 1 or more product/outfit photos on Telegram, choose character ``@male`` or ``@female``,
style (``lookbook`` or ``dance``), and duration (``8`` or ``10`` seconds × 2 scenes). Gemini Vision
reads the uploaded product image(s) + ``skills/silent-outfit-showcase-2x10s/SKILL.md`` to generate
2 silent Veo/Flow scene prompts (no spoken dialogue) plus TikTok caption, hashtags, and comment hook.

A showcase idea is marked by ``remake_mode == "product_showcase"``.
"""
from __future__ import annotations

import json
import logging
import mimetypes
import os
import re
from pathlib import Path
from typing import Any

from core.config import SKILLS_DIR, STORAGE_DIR, get_runtime_pref, set_runtime_pref

LOGGER = logging.getLogger("short_video_distributor")

SHOWCASE_MODE = "product_showcase"
SKILL_FILE = SKILLS_DIR / "silent-outfit-showcase-2x10s" / "SKILL.md"
UGC_SKILL_FILE = SKILLS_DIR / "ugc-neckdown-fashion" / "SKILL.md"
SHOWCASE_IMAGES_DIR = STORAGE_DIR / "showcase_images"
SESSION_STATE_FILE = STORAGE_DIR / "showcase_session.json"

CHARACTER_MALE = "@male"
CHARACTER_FEMALE = "@female"
CHARACTER_CHOICES = (CHARACTER_MALE, CHARACTER_FEMALE)
CHARACTER_LABELS = {
    CHARACTER_MALE: "👨 @male (Nam lịch lãm)",
    CHARACTER_FEMALE: "👩 @female (Nữ thanh lịch)",
}

STYLE_LOOKBOOK = "lookbook"
STYLE_DANCE = "dance"
STYLE_UGC_NECKDOWN = "ugc_neckdown"
STYLE_CHOICES = (STYLE_LOOKBOOK, STYLE_DANCE, STYLE_UGC_NECKDOWN)
STYLE_LABELS = {
    STYLE_LOOKBOOK: "✨ Lookbook lịch lãm (không hài)",
    STYLE_DANCE: "💃 Nhịp nhảy nhẹ vui tươi",
    STYLE_UGC_NECKDOWN: "📱 UGC Cận Vải (Không lộ mặt)",
}

DURATION_CHOICES = ("8", "10")


def is_showcase_idea(idea: Any) -> bool:
    return isinstance(idea, dict) and str(idea.get("remake_mode") or "").strip().lower() == SHOWCASE_MODE


def showcase_character() -> str:
    val = get_runtime_pref("SHOWCASE_CHARACTER", CHARACTER_MALE).strip().lower()
    if val in {"@female", "female", "nu", "nữ"}:
        return CHARACTER_FEMALE
    return CHARACTER_MALE


def set_showcase_character(tag: str) -> str:
    norm = CHARACTER_FEMALE if "female" in (tag or "").lower() else CHARACTER_MALE
    set_runtime_pref("SHOWCASE_CHARACTER", norm)
    return norm


def showcase_style() -> str:
    val = get_runtime_pref("SHOWCASE_STYLE", STYLE_LOOKBOOK).strip().lower()
    if val == STYLE_DANCE:
        return STYLE_DANCE
    if val == STYLE_UGC_NECKDOWN:
        return STYLE_UGC_NECKDOWN
    return STYLE_LOOKBOOK


def set_showcase_style(style: str) -> str:
    val = (style or "").strip().lower()
    if val == STYLE_DANCE:
        norm = STYLE_DANCE
    elif val == STYLE_UGC_NECKDOWN:
        norm = STYLE_UGC_NECKDOWN
    else:
        norm = STYLE_LOOKBOOK
    set_runtime_pref("SHOWCASE_STYLE", norm)
    return norm


def skill_file_for_style(style: str) -> Path:
    return UGC_SKILL_FILE if style == STYLE_UGC_NECKDOWN else SKILL_FILE


def showcase_duration() -> int:
    raw = get_runtime_pref("SHOWCASE_DURATION", "8").strip()
    return 10 if raw == "10" else 8


def set_showcase_duration(seconds: str | int) -> int:
    norm = "10" if str(seconds).strip() == "10" else "8"
    set_runtime_pref("SHOWCASE_DURATION", norm)
    return int(norm)


def showcase_adb_project() -> str:
    return (get_runtime_pref("SHOWCASE_ADB_PROJECT", "Tiktok Shop") or "Tiktok Shop").strip()


def set_showcase_adb_project(name: str) -> str:
    clean = (name or "Tiktok Shop").strip()
    set_runtime_pref("SHOWCASE_ADB_PROJECT", clean)
    return clean


def showcase_project_url() -> str:
    return (
        get_runtime_pref("SHOWCASE_PROJECT_URL", "")
        or os.getenv("FLOW_SHOWCASE_PROJECT_URL", "")
        or os.getenv("FLOW_PROJECT_URL", "")
    ).strip()


# ---------------------------------------------------------------------------
# Pending product image batch (persisted so restarts don't lose uploaded photos)
# ---------------------------------------------------------------------------


def load_session() -> dict[str, Any]:
    try:
        data = json.loads(SESSION_STATE_FILE.read_text(encoding="utf-8"))
        if isinstance(data, dict):
            images = [p for p in data.get("images", []) if isinstance(p, str) and Path(p).is_file()]
            return {"images": images, "note": str(data.get("note") or "")}
    except (OSError, ValueError):
        pass
    return {"images": [], "note": ""}


def save_session(images: list[str], note: str = "") -> dict[str, Any]:
    SESSION_STATE_FILE.parent.mkdir(parents=True, exist_ok=True)
    payload = {"images": list(images), "note": (note or "").strip()}
    SESSION_STATE_FILE.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    return payload


def add_session_image(path: Path, note: str = "") -> dict[str, Any]:
    sess = load_session()
    imgs = list(sess["images"])
    p_str = str(path.resolve())
    if p_str not in imgs:
        imgs.append(p_str)
    merged_note = note.strip() or sess.get("note", "")
    return save_session(imgs, merged_note)


def clear_session() -> dict[str, Any]:
    return save_session([], "")


# ---------------------------------------------------------------------------
# Gemini Vision prompt generation following silent-outfit-showcase-2x10s
# ---------------------------------------------------------------------------


def _load_skill_text(style: str = STYLE_LOOKBOOK) -> str:
    target = skill_file_for_style(style)
    if target.is_file():
        return target.read_text(encoding="utf-8", errors="replace").strip()
    if SKILL_FILE.is_file():
        return SKILL_FILE.read_text(encoding="utf-8", errors="replace").strip()
    return ""


def _parse_json_object(raw_text: str) -> dict[str, Any]:
    text = (raw_text or "").strip()
    if text.startswith("```"):
        text = re.sub(r"^```[a-zA-Z0-9_-]*\s*", "", text)
        text = re.sub(r"\s*```$", "", text).strip()
    start = text.find("{")
    end = text.rfind("}")
    if start != -1 and end != -1 and end > start:
        text = text[start : end + 1]
    data = json.loads(text)
    if not isinstance(data, dict):
        raise ValueError("Gemini did not return a JSON object.")
    return data


_SILENT_AUDIO_PHRASE_RE = re.compile(
    r",?\s*(?:natural\s+ambient\s+sound(?:\s+only)?|ambient\s+sound(?:\s+only)?|"
    r"no\s+spoken\s+(?:words|english|dialogue|speech)|"
    r"zero\s+background\s+music|no\s+background\s+music|no\s+music|no\s+audio|no\s+voiceover|no\s+speech)\b",
    re.IGNORECASE,
)


def sanitize_silent_showcase_prompt(prompt: str) -> str:
    """Strip audio/sound/words phrases from silent showcase prompts so Flow/Veo audio generation doesn't fail."""
    text = (prompt or "").strip()
    if not text or '"' in text:  # keep prompts that explicitly contain quoted dialogue
        return text
    cleaned = _SILENT_AUDIO_PHRASE_RE.sub("", text)
    cleaned = re.sub(r"\s*,\s*\.", ".", cleaned)
    cleaned = re.sub(r"\.\s*\.", ".", cleaned)
    cleaned = re.sub(r"\s{2,}", " ", cleaned).strip()
    return cleaned


def build_showcase_idea_dict(
    parsed: dict[str, Any],
    *,
    image_paths: list[Path | str],
    character: str | None = None,
    style: str | None = None,
    duration_seconds: int | None = None,
) -> dict[str, Any]:
    """Normalize a JSON object (from Antigravity or Gemini Vision) into a standard showcase idea dict."""
    valid_paths = [Path(p) for p in image_paths if Path(p).is_file()]
    char_tag = str(parsed.get("character_tag") or character or showcase_character()).strip()
    if not char_tag.startswith("@"):
        char_tag = CHARACTER_FEMALE if "female" in char_tag.lower() else CHARACTER_MALE
    use_style = str(parsed.get("showcase_style") or style or showcase_style()).strip().lower()
    dur = int(duration_seconds or showcase_duration())

    title = str(parsed.get("title") or "Quảng cáo sản phẩm TikTok Shop").strip()
    summary = str(parsed.get("product_summary") or parsed.get("hook") or "").strip()

    raw_scenes = parsed.get("scenes")
    p1 = str(parsed.get("scene_1_prompt") or "").strip()
    p2 = str(parsed.get("scene_2_prompt") or "").strip()
    if (not p1 or not p2) and isinstance(raw_scenes, list):
        prompts = [
            str(sc.get("video_prompt") or sc.get("prompt") or "").strip()
            for sc in raw_scenes
            if isinstance(sc, dict)
        ]
        prompts = [p for p in prompts if p]
        if not p1 and len(prompts) >= 1:
            p1 = prompts[0]
        if not p2 and len(prompts) >= 2:
            p2 = prompts[1]

    if not p1 or not p2:
        raise RuntimeError("Thiếu prompt Cảnh 1 hoặc Cảnh 2 trong kịch bản quảng cáo.")
    p1 = sanitize_silent_showcase_prompt(p1)
    p2 = sanitize_silent_showcase_prompt(p2)

    caption = str(parsed.get("tiktok_caption") or "").strip()
    hashtags = str(parsed.get("hashtags") or "#tiktokshop").strip()
    comment_hook = str(parsed.get("comment_hook") or "").strip()

    is_ugc = use_style == STYLE_UGC_NECKDOWN
    scene_label_who = f"UGC cận vải {char_tag}" if is_ugc else char_tag
    description_parts = [part for part in (caption, hashtags, comment_hook) if part]
    return {
        "remake_mode": SHOWCASE_MODE,
        "title": title,
        "hook": summary or caption or title,
        "description": "\n\n".join(description_parts),
        "tiktok_caption": caption,
        "hashtags": hashtags,
        "comment_hook": comment_hook,
        "character_tag": char_tag,
        "showcase_style": use_style,
        "duration_seconds": dur * 2,
        "product_images": [str(p.resolve()) for p in valid_paths],
        "scenes": [
            {
                "scene_number": 1,
                "scene_title": f"Cảnh 1 ({dur}s) — Mở đầu {scene_label_who}",
                "duration": f"{dur}s",
                "duration_seconds": dur,
                "characters": [char_tag],
                "voice": "",
                "dialogue": "",
                "prompt": p1,
                "video_prompt": p1,
            },
            {
                "scene_number": 2,
                "scene_title": f"Cảnh 2 ({dur}s) — Nối tiếp {scene_label_who}",
                "duration": f"{dur}s",
                "duration_seconds": dur,
                "characters": [char_tag],
                "voice": "",
                "dialogue": "",
                "prompt": p2,
                "video_prompt": p2,
            },
        ],
    }


def generate_showcase_idea_from_images(
    image_paths: list[Path | str],
    *,
    character: str | None = None,
    style: str | None = None,
    duration_seconds: int | None = None,
    extra_note: str = "",
) -> dict[str, Any]:
    """Analyze uploaded product photo(s) with Gemini Vision and build a 2-scene silent showcase idea."""
    from google import genai
    from google.genai import types

    from core.gemini.idea_generator import _gemini_api_keys, _opt_setting

    valid_paths = [Path(p) for p in image_paths if Path(p).is_file()]
    if not valid_paths:
        raise ValueError("Chưa có ảnh sản phẩm nào để tạo kịch bản.")

    char_tag = character or showcase_character()
    use_style = style or showcase_style()
    dur = int(duration_seconds or showcase_duration())
    half = max(3, dur // 2)
    skill_text = _load_skill_text(use_style)

    if use_style == STYLE_UGC_NECKDOWN:
        style_guidance = (
            "Candid handheld smartphone POV, neck-down framing (close-up from neck to waist in Scene 1, "
            "medium shot from neck to mid-thigh in Scene 2), soft warm indoor lighting "
            "(elevator lobby / hallway / dressing room) highlighting real fabric texture, collar, buttons, and hem drape."
        )
    elif use_style == STYLE_LOOKBOOK:
        style_guidance = (
            "Calm, poised, dignified fashion lookbook movement (walking calmly, subtle posture turns, "
            "natural fabric drape and seams clearly visible, refined composed expression, zero comedy)."
        )
    else:
        style_guidance = (
            "Standing indoor TikTok hand-dance routine: static eye-level medium shot from head to mid-thigh in a "
            "softly lit modern apartment entryway with warm indoor lighting. Stay centered facing the camera with "
            "a playful confident smile and gentle hip sway. Scene 1: curled-wrist / cat-paw chest-level hand moves, "
            "alternating raised open palm and curled hand with soft head tilts, crisp palm-to-fist tap, smooth forearm "
            "crossover across the chest, opening arms outward with relaxed wrists, playful chin swipe. Scene 2: "
            "two-finger point near shoulder, side-to-side open-hand sweeps and pointing gestures, outward shoulder/elbow "
            "roll, pressing open palms downward at waist, smooth hand wrist-spin, opening arms wide, pointing both "
            "index fingers inward toward the outfit, finishing with a sweet hand-framing pose near the cheek."
        )
    char_desc = (
        f"male fashion model referenced as {char_tag}"
        if char_tag == CHARACTER_MALE
        else f"female fashion model referenced as {char_tag}"
    )

    instruction = f"""
You are a TikTok Shop fashion/product video director following the exact skill below:
---
{skill_text}
---

TASK:
Inspect the uploaded product image(s) carefully. Identify the EXACT garment/item (exact color, cut, collar, buttons, pleats, fabric texture, accessories if present in the product photo).
Create a 2-scene SILENT vertical 9:16 video script for Google Flow / Veo ({dur} seconds per scene, total {dur * 2} seconds):
- Character handle: `{char_tag}` ({char_desc}). Always refer to the character explicitly as `{char_tag}` in both prompts.
- Movement / tone style: {style_guidance}
- User extra note (if any): {extra_note or "None"}
- STRICT RULES (CRITICAL — AVOID VEO PUBLIC-FIGURE / CELEBRITY POLICY BLOCKS):
  1. NEVER mention any brand name/logo visible in screenshots (e.g. SEIXIDO, ZONEF), NEVER use words like "model", "fashion model", "celebrity", "influencer", or describe the face/identity of any person in the product photo. Only take the GARMENT/PRODUCT from the uploaded images, and always anchor the person strictly to `{char_tag}`.
  2. AUDIO-SAFE RULE (CRITICAL — PREVENT FLOW/VEO AUDIO ERRORS):
     - If the user note requests spoken dialogue or voiceover (lồng tiếng), ALL spoken lines MUST be in natural Vietnamese (in quotes `"..."`) with `Vietnamese language dialogue`.
     - If no dialogue/voiceover is requested (default silent lookbook/UGC), NEVER mention `sound`, `words`, `natural ambient sound only`, `no spoken words`, `no spoken English`, `audio`, `voice`, `speech`, or `music` in the prompts (Flow/Veo audio generation often errors when seeing `sound` or `words`). Describe visuals only and end with `Clean image, no text, no watermarks.`
  3. Avoid sensitive ethnicity/region labels and avoid rigid uppercase "NO" phrasing.
  4. FOLLOW THE PROVEN PASSING TEMPLATE FOR THE SELECTED STYLE (50–85 English words per scene):
     - If style is Lookbook: `Vertical 9:16 fashion lookbook shot in a bright outdoor courtyard with stone pavement and green plants, keeping the exact same {char_tag} and the <exact garment color/cut/details> from the uploaded product images. [0s-{half}s]: {char_tag} takes steady steps forward and pivots smoothly to show the balanced silhouette and natural fabric movement of the <garment>. [{half}s-{dur}s]: {char_tag} pauses in a neat upright stance facing the camera with a calm, composed expression. Clean image, no text, no watermarks.`
     - If style is Dance: `Vertical 9:16 static eye-level medium shot from head to mid-thigh in a softly lit modern apartment entryway with warm indoor lighting, cream wall panels and a wooden door behind. {char_tag} wears the exact <garment color/cut/details> from the uploaded product images, standing centered facing the camera with a playful confident smile. [0s-{half}s]: ... [{half}s-{dur}s]: ... Natural indoor lighting, smooth fabric motion, clean image, no text, no watermarks.`
  5. Scene 1 ({dur}s): split into `[0s-{half}s]: ...` and `[{half}s-{dur}s]: ...` matching the style guidance above.
  6. Scene 2 ({dur}s): seamless continuation of Scene 1 in the exact same setting, split into `[0s-{half}s]: ...` and `[{half}s-{dur}s]: ...`. End with `Clean image, no text, no watermarks.`
  7. Write `title`, `product_summary`, `tiktok_caption`, `hashtags`, and `comment_hook` in concise, natural Vietnamese tailored for TikTok Shop (no YouTube subscribe outro).

Return ONLY a valid JSON object with this exact schema:
{{
  "title": "Short Vietnamese title (<= 60 chars)",
  "product_summary": "1-2 sentences in Vietnamese describing the exact product seen in the photo",
  "scene_1_prompt": "Full English Flow/Veo prompt for Scene 1 ({dur}s) using {char_tag}",
  "scene_2_prompt": "Full English Flow/Veo prompt for Scene 2 ({dur}s) using {char_tag}",
  "tiktok_caption": "Concise engaging Vietnamese TikTok caption",
  "hashtags": "#tag1 #tag2 #tag3 #tag4 #tiktokshop",
  "comment_hook": "1 engaging Vietnamese TikTok comment hook question"
}}
""".strip()

    parts: list[Any] = [instruction]
    for img_path in valid_paths[:4]:
        mime, _ = mimetypes.guess_type(str(img_path))
        parts.append(types.Part.from_bytes(data=img_path.read_bytes(), mime_type=mime or "image/jpeg"))

    keys = _gemini_api_keys()
    if not keys:
        raise ValueError("Chưa cấu hình GEMINI_API_KEY trong .env.")

    model_name = _opt_setting("GEMINI_MODEL", "gemini-2.5-flash")
    fallback_models = [model_name, "gemini-2.5-flash", "gemini-2.0-flash"]
    tried_models: list[str] = []
    for m in fallback_models:
        if m and m not in tried_models:
            tried_models.append(m)

    last_err: Exception | None = None
    parsed: dict[str, Any] | None = None
    for api_key in keys:
        client = genai.Client(api_key=api_key)
        for m in tried_models:
            try:
                resp = client.models.generate_content(
                    model=m,
                    contents=parts,
                    config=types.GenerateContentConfig(
                        response_mime_type="application/json",
                        temperature=0.6,
                    ),
                )
                parsed = _parse_json_object(resp.text or "")
                break
            except Exception as exc:  # noqa: BLE001
                last_err = exc
                LOGGER.warning("Showcase Gemini Vision lỗi (%s): %s", m, exc)
                continue
        if parsed is not None:
            break

    if parsed is None:
        raise RuntimeError(f"Không gọi được Gemini Vision để phân tích ảnh sản phẩm: {last_err}")

    title = str(parsed.get("title") or "Quảng cáo sản phẩm TikTok Shop").strip()
    summary = str(parsed.get("product_summary") or "").strip()
    p1 = str(parsed.get("scene_1_prompt") or "").strip()
    p2 = str(parsed.get("scene_2_prompt") or "").strip()
    caption = str(parsed.get("tiktok_caption") or "").strip()
    hashtags = str(parsed.get("hashtags") or "#tiktokshop").strip()
    comment_hook = str(parsed.get("comment_hook") or "").strip()

    if not p1 or not p2:
        raise RuntimeError("Gemini Vision trả về thiếu prompt Cảnh 1 hoặc Cảnh 2.")

    description_parts = [part for part in (caption, hashtags, comment_hook) if part]
    idea: dict[str, Any] = {
        "remake_mode": SHOWCASE_MODE,
        "title": title,
        "hook": summary or caption or title,
        "description": "\n\n".join(description_parts),
        "tiktok_caption": caption,
        "hashtags": hashtags,
        "comment_hook": comment_hook,
        "character_tag": char_tag,
        "showcase_style": use_style,
        "duration_seconds": dur * 2,
        "product_images": [str(p.resolve()) for p in valid_paths],
        "scenes": [
            {
                "scene_number": 1,
                "scene_title": f"Cảnh 1 ({dur}s) — Mở đầu {char_tag}",
                "duration": f"{dur}s",
                "duration_seconds": dur,
                "characters": [char_tag],
                "voice": "",
                "dialogue": "",
                "video_prompt": p1,
            },
            {
                "scene_number": 2,
                "scene_title": f"Cảnh 2 ({dur}s) — Nối tiếp {char_tag}",
                "duration": f"{dur}s",
                "duration_seconds": dur,
                "characters": [char_tag],
                "voice": "",
                "dialogue": "",
                "video_prompt": p2,
            },
        ],
    }
    return idea
