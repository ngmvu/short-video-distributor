"""Normalize a script JSON written by Antigravity and push it to Telegram for Flow video creation.

Usage:
    python scripts/push_script_to_telegram.py storage/antigravity_out_<id>.json
"""
from __future__ import annotations

import asyncio
import json
import sys
from pathlib import Path
from typing import Any

ROOT_DIR = Path(__file__).resolve().parent.parent
if str(ROOT_DIR) not in sys.path:
    sys.path.insert(0, str(ROOT_DIR))

from core.gemini.idea_generator import (
    SKILL_SCENE_SECONDS,
    _clean_scene_prompt,
    _normalize_social_posts,
    _opt_setting,
    apply_dialogue_block,
    build_dialogue_block,
)
from core.tele.approval_bot import send_draft_ideas


def normalize_antigravity_ideas(raw: Any) -> list[dict[str, Any]]:
    items = raw if isinstance(raw, list) else ([raw] if isinstance(raw, dict) else [])
    if not items:
        raise ValueError("File JSON không chứa kịch bản hợp lệ.")
    char1_tag = _opt_setting("CHARACTER_1_TAG", "@khi")
    char1_voice = _opt_setting("CHARACTER_1_VOICE", "@Voice_Khi")
    char2_tag = _opt_setting("CHARACTER_2_TAG", "@nguoi")
    char2_voice = _opt_setting("CHARACTER_2_VOICE", "@Voice_Nguoi")
    voices = {char1_tag: char1_voice, char2_tag: char2_voice}

    normalized: list[dict[str, Any]] = []
    for item in items:
        if not isinstance(item, dict) or not isinstance(item.get("scenes"), list) or not item["scenes"]:
            continue
        idea = dict(item)
        idea["title"] = str(idea.get("title") or "Kịch bản hài Antigravity").strip()
        idea["character_1"] = {"ingredient": char1_tag}
        idea["character_2"] = {"ingredient": char2_tag}
        for scene in idea["scenes"]:
            if not isinstance(scene, dict):
                continue
            lines = scene.get("lines") if isinstance(scene.get("lines"), list) else []
            if lines:
                speakers = [str(line.get("speaker") or char2_tag).strip() for line in lines if isinstance(line, dict)]
                first_speaker = speakers[0] if speakers else char2_tag
                other = char1_tag if first_speaker == char2_tag else char2_tag
                scene["speakers"] = speakers
                scene["dialogue"] = " | ".join(
                    f'{line["speaker"]}: "{line["text"]}"'
                    for line in lines
                    if isinstance(line, dict) and line.get("text")
                )
                scene["first_frame"] = f"{first_speaker} + {other}"
                scene["voice"] = voices.get(first_speaker, "") if len(speakers) == 1 else ""
                if isinstance(scene.get("prompt"), str):
                    scene["prompt"] = apply_dialogue_block(
                        _clean_scene_prompt(scene["prompt"]),
                        build_dialogue_block(lines, char1_tag, char2_tag),
                    )
            else:
                scene.setdefault("first_frame", f"{char2_tag} + {char1_tag}")
                scene.setdefault("voice", "")
                if isinstance(scene.get("prompt"), str):
                    scene["prompt"] = _clean_scene_prompt(scene["prompt"])
            scene["duration"] = str(scene.get("duration") or f"{SKILL_SCENE_SECONDS}s")
            scene.setdefault("type", "dialogue")
        idea["scenes"][-1]["type"] = "punchline"
        idea["duration_seconds"] = SKILL_SCENE_SECONDS * len(idea["scenes"])
        idea["total_duration_label"] = f"~{idea['duration_seconds']} giây ({len(idea['scenes'])} cảnh × 10s)"
        idea["skill"] = "antigravity (SKILL.md)"

        caption = str(idea.get("caption") or "").strip()
        bait = str(idea.get("engagement_prompt") or "").strip()
        hashtags = str(idea.get("hashtags") or "#haihuoc #reelsfb #khibietnoi").strip()
        youtube_title = str(idea.get("youtube_title") or idea["title"]).strip()
        posts = {
            platform: {"title": idea["title"], "caption": caption, "hashtags": hashtags}
            for platform in ("tiktok", "facebook")
        }
        posts["youtube"] = {
            "title": youtube_title,
            "caption": "\n\n".join(part for part in (caption, bait) if part),
            "hashtags": hashtags if "#shorts" in hashtags.lower() else f"{hashtags} #Shorts".strip(),
        }
        idea["social_posts"] = _normalize_social_posts(
            posts, fallback_title=idea["title"], scenes=idea["scenes"],
            fallback_caption=caption, fallback_hashtags=hashtags,
        )
        normalized.append(idea)
    if not normalized:
        raise ValueError("Không có kịch bản nào có đủ danh sách scenes.")
    return normalized


def main() -> None:
    if len(sys.argv) < 2:
        print("Usage: python scripts/push_script_to_telegram.py <script_json_path>")
        raise SystemExit(2)
    json_path = Path(sys.argv[1])
    raw = json.loads(json_path.read_text(encoding="utf-8"))
    ideas = normalize_antigravity_ideas(raw)
    asyncio.run(send_draft_ideas(ideas))
    try:
        json_path.unlink(missing_ok=True)
    except OSError:
        pass
    print(f"✅ Đã gửi {len(ideas)} kịch bản lên Telegram thành công.")


if __name__ == "__main__":
    main()
