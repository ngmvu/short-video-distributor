"""🧒 Kids videos with the single character @baby (instead of the @khi + @nguoi comedy duo).

Antigravity invents the content itself following skills/video-kids-baby-creator/SKILL.md: "Bé học thói
quen tốt" (3 scenes) or "Bé kể cổ tích" (4–6 scenes). Each scene = an off-screen storyteller line +
a very short @baby line, 3D cartoon style. This module holds the pure helpers: the @baby lock text,
the VOICE block, normalising one script, and the history that stops topics from repeating.

A kids script is marked by ``remake_mode == "kids_baby"``. Downstream it is posted as YouTube
"made for kids", without the monkey subscribe outro and without the comedy meme.
"""
from __future__ import annotations

import re
from datetime import datetime
from typing import Any

from core.config import SKILLS_DIR, STORAGE_DIR
from core.storage import read_json, write_json_atomic

KIDS_MODE = "kids_baby"
LANG_VI, LANG_EN = "vi", "en"
LANGUAGE_LABELS = {LANG_VI: "🇻🇳 Tiếng Việt", LANG_EN: "🇬🇧 English (kids nước ngoài)"}
LANGUAGE_NAMES = {LANG_VI: "Vietnamese", LANG_EN: "English"}
FORMAT_HABIT = "thoi_quen"
FORMAT_FAIRY_TALE = "co_tich"
FORMAT_LABELS = {FORMAT_HABIT: "🧼 Bé học thói quen tốt", FORMAT_FAIRY_TALE: "📖 Bé kể cổ tích"}

REPO_SKILL = SKILLS_DIR / "video-kids-baby-creator" / "SKILL.md"
OVERRIDE_SKILL = STORAGE_DIR / "skill_kids" / "SKILL.md"
HISTORY_FILE = STORAGE_DIR / "kids_history.json"
HISTORY_LIMIT = 80
PROMPT_HISTORY = 40

DEFAULT_TAG = "@baby"
DEFAULT_HASHTAGS = {
    LANG_VI: "#thieunhi #behocthoiquen #chobe #nuoidaycon",
    LANG_EN: "#kidsstories #goodhabits #toddler #kidslearning",
}
BABY_LOOK = (
    "an adorable toddler boy about 2 years old in high-quality 3D animated cartoon style, big round "
    "sparkling brown eyes, rosy chubby cheeks, small button nose, fluffy tousled chestnut-brown hair, "
    "two tiny front teeth when smiling; wearing a pale-yellow and white horizontally striped "
    "short-sleeve T-shirt, light-blue denim overall shorts with a smiling yellow sun patch on the bib "
    "pocket and a small rainbow embroidered on the left leg, cuffed hems, white-and-yellow striped "
    "ankle socks and yellow velcro sneakers with white soles"
)
NARRATOR = "Off-screen warm young female storyteller (narrator, not visible)"
KIDS_NEGATIVE = (
    "NEGATIVE PROMPT: No subtitles, no captions, no on-screen text, no logos, no watermark, no background "
    "music, no scary or dangerous elements, no realistic humans, no extra main characters, no distorted "
    "faces, no extra limbs."
)

_LOCK_RE = re.compile(r"^\s*CHARACTER (?:IDENTITY )?LOCK\s*:", re.IGNORECASE | re.MULTILINE)
_VOICE_RE = re.compile(r"^\s*VOICE\b[^:\n]*:", re.IGNORECASE | re.MULTILINE)
_NEGATIVE_RE = re.compile(r"^\s*NEGATIVE PROMPT\s*:", re.IGNORECASE | re.MULTILINE)


def _setting(key: str, default: str) -> str:
    from core.gemini.idea_generator import _opt_setting

    return _opt_setting(key, default)


def baby_tag() -> str:
    """The Flow Character asset of the kids videos (CHARACTER_KIDS_TAG, default @baby)."""
    return _setting("CHARACTER_KIDS_TAG", DEFAULT_TAG)


def baby_voice_tag() -> str:
    """Optional Flow Voice asset for @baby (CHARACTER_KIDS_VOICE, e.g. @Voice_Baby); "" = none."""
    return _setting("CHARACTER_KIDS_VOICE", "")


def skill_path():
    """storage/skill_kids/SKILL.md when a server keeps its own copy, else the repo skill."""
    if OVERRIDE_SKILL.is_file() and OVERRIDE_SKILL.stat().st_size > 0:
        return OVERRIDE_SKILL
    return REPO_SKILL


def is_kids_idea(idea: Any) -> bool:
    return isinstance(idea, dict) and str(idea.get("remake_mode") or "").strip().lower() == KIDS_MODE


def normalize_language(value: Any) -> str:
    raw = str(value or "").strip().lower()
    return LANG_EN if raw.startswith("en") or raw in {"english", "anh", "tieng anh", "tiếng anh"} else LANG_VI


def language_of(idea: dict[str, Any]) -> str:
    return normalize_language(idea.get("language"))


def script_format(idea: dict[str, Any]) -> str:
    raw = str(idea.get("format") or "").strip().lower().replace(" ", "_")
    return FORMAT_FAIRY_TALE if raw.startswith("co") or "tich" in raw or "fairy" in raw else FORMAT_HABIT


# ---------------------------------------------------------------- prompt text


def character_lock(tag: str, costume: str = "") -> str:
    costume = (costume or "").strip().rstrip(".")
    extra = f" For this story {tag} also wears {costume} on top of the same outfit." if costume else ""
    return (
        f"CHARACTER LOCK: {tag}: {BABY_LOOK}.{extra} Only {tag} is the main character; keep face, hair "
        "and outfit identical in every scene."
    )


def voice_block(narration: str, baby_line: str, tag: str, language: str = LANG_VI) -> str:
    narration, baby_line = (narration or "").strip(), (baby_line or "").strip()
    if not narration and not baby_line:
        return ""
    lang = LANGUAGE_NAMES[normalize_language(language)]
    parts = []
    if narration:
        parts.append(
            f'[0s-6s] {NARRATOR} says slowly and gently: "{narration}" — {tag} keeps mouth closed and acts it out.'
        )
    if baby_line:
        parts.append(
            f'[6s-9s] {tag} says in a cute cheerful toddler voice with accurate lip-sync: "{baby_line}".'
        )
    else:
        parts.append(f"[6s-10s] {tag} giggles softly without words.")
    return f"VOICE ({lang}): " + " ".join(parts)


def build_scene_prompt(scene: dict[str, Any], tag: str, costume: str = "", language: str = LANG_VI) -> str:
    """The scene prompt with the @baby CHARACTER LOCK, the VOICE block and the NEGATIVE PROMPT always
    present (Flow renders each scene alone and forgets the previous one)."""
    from core.gemini.idea_generator import _clean_scene_prompt

    prompt = _clean_scene_prompt(str(scene.get("prompt") or ""))
    if tag not in prompt:
        prompt = f"{tag} {prompt}".strip()
    if not _LOCK_RE.search(prompt):
        prompt = f"{prompt.rstrip()}\n{character_lock(tag, costume)}"
    narration = str(scene.get("narration") or "").strip()
    if narration and narration not in prompt and not _VOICE_RE.search(prompt):
        prompt = f"{prompt.rstrip()}\n{voice_block(narration, str(scene.get('baby_line') or ''), tag, language)}"
    if not _NEGATIVE_RE.search(prompt):
        prompt = f"{prompt.rstrip()}\n{KIDS_NEGATIVE}"
    return prompt


def performance_note(tag: str) -> str:
    """The Flow Agent-tab PERFORMANCE line of a kids scene (no second character, no listener)."""
    return (
        f"PERFORMANCE: {tag} is the only on-screen character with a clearly visible face; the off-screen "
        f"storyteller narrates and {tag} lip-syncs only its own short line; bright 3D cartoon style; "
        "never freeze or hold a static pose."
    )


def normalize_scenes(idea: dict[str, Any]) -> None:
    """Make every scene of a kids script Flow-ready in place (single @baby ingredient, no @nguoi)."""
    from core.gemini.idea_generator import SKILL_SCENE_SECONDS, apply_scene_location

    tag = baby_tag()
    voice = baby_voice_tag()
    costume = str(idea.get("costume") or "").strip() if script_format(idea) == FORMAT_FAIRY_TALE else ""
    language = language_of(idea)
    idea["remake_mode"] = KIDS_MODE
    idea["language"] = language
    idea["format"] = script_format(idea)
    idea["costume"] = costume
    idea["character_1"] = {"ingredient": tag}
    idea.pop("character_2", None)
    idea.pop("monkey_outfit", None)
    scenes = [scene for scene in idea.get("scenes") or [] if isinstance(scene, dict)]
    idea["scenes"] = scenes
    for scene in scenes:
        narration = str(scene.get("narration") or "").strip()
        baby_line = str(scene.get("baby_line") or "").strip()
        scene["narration"], scene["baby_line"] = narration, baby_line
        scene["first_frame"] = tag
        scene["voice"] = voice
        scene["lines"] = []
        scene["speakers"] = [tag] if baby_line else []
        # the narration is quoted verbatim in the prompt: Flow's scene matching looks for it
        scene["dialogue"] = narration or baby_line
        scene["prompt"] = build_scene_prompt(scene, tag, costume, language)
        apply_scene_location(scene, idea.get("setting", ""))
        scene["duration"] = str(scene.get("duration") or f"{SKILL_SCENE_SECONDS}s")
        scene["type"] = "story"
    if scenes:
        scenes[-1]["type"] = "punchline"
    # Kids posts: YouTube "made for kids", no monkey subscribe outro, no comedy meme.
    idea["made_for_kids"] = True
    idea["no_outro"] = True
    idea["auto_meme"] = False
    idea["meme_choice"] = "off"
    idea.setdefault("twist_summary", str(idea.get("lesson") or "").strip())
    if idea.get("rhyme") and not idea.get("viral_quote"):
        idea["viral_quote"] = str(idea["rhyme"]).strip()


# ---------------------------------------------------------------- history (no repeated topics)


def load_history() -> list[dict[str, Any]]:
    data = read_json(HISTORY_FILE, [])
    return [item for item in data if isinstance(item, dict)] if isinstance(data, list) else []


def remember(ideas: list[dict[str, Any]]) -> None:
    """Keep the titles / lessons already written so the next Antigravity run picks something new."""
    entries = [
        {
            "title": str(idea.get("title") or "").strip(),
            "format": script_format(idea),
            "language": language_of(idea),
            "lesson": str(idea.get("lesson") or "").strip(),
            "at": datetime.now().isoformat(timespec="seconds"),
        }
        for idea in ideas
        if is_kids_idea(idea) and str(idea.get("title") or "").strip()
    ]
    if not entries:
        return
    write_json_atomic(HISTORY_FILE, (load_history() + entries)[-HISTORY_LIMIT:])


def history_lines(limit: int = PROMPT_HISTORY) -> str:
    lines = []
    for item in load_history()[-limit:]:
        label = FORMAT_LABELS.get(item.get("format"), "")
        lang = normalize_language(item.get("language")).upper()
        lesson = f" — {item['lesson']}" if item.get("lesson") else ""
        lines.append(f"   - [{lang}] {item.get('title')}{lesson} ({label})")
    return "\n".join(lines)


def next_language(choice: str = "mix") -> str:
    """🧒 Language of the next kids video: "vi" / "en" as chosen, "mix" alternates from the history."""
    if choice in (LANG_VI, LANG_EN):
        return choice
    history = load_history()
    last = normalize_language(history[-1].get("language")) if history else LANG_EN
    return LANG_EN if last == LANG_VI else LANG_VI


def next_format_hint() -> str:
    """Steer towards ~2 habit videos per fairy tale (the skill's mix), from the recent history."""
    recent = [item.get("format") for item in load_history()[-6:]]
    if not recent:
        return FORMAT_HABIT
    tales = recent.count(FORMAT_FAIRY_TALE)
    return FORMAT_FAIRY_TALE if tales * 3 < len(recent) else FORMAT_HABIT
