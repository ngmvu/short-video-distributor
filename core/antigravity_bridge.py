"""Bridge between Telegram bot and local Antigravity ConversationService (0 Gemini API key).

When SCRIPT_WRITER is set to "antigravity" (toggleable in Telegram /y), approving a scanned
idea dispatches a new local Antigravity conversation via Connect HTTP+JSON
(`POST http://<ANTIGRAVITY_LS_ADDRESS>/product.v1.ConversationService/CreateConversation`).
Antigravity reads `skills/video-hai-two-shot-creator/SKILL.md`, writes the 3-scene comedy script,
and runs `scripts/push_script_to_telegram.py` to send the draft back to Telegram for Flow.
"""
from __future__ import annotations

import json
import logging
import math
import os
import subprocess
import time
from pathlib import Path
from typing import Any

import requests

from core import kids
from core.config import ROOT_DIR, STORAGE_DIR, get_runtime_pref, set_runtime_pref
from core.storage import read_json, write_json_atomic

LOGGER = logging.getLogger("short_video_distributor.antigravity_bridge")

BRIDGE_FILE = STORAGE_DIR / "antigravity_bridge.json"
WRITER_ANTIGRAVITY = "antigravity"
WRITER_GEMINI = "gemini"
WRITER_LABELS = {
    WRITER_ANTIGRAVITY: "🤖 Antigravity (0 API key)",
    WRITER_GEMINI: "✨ Gemini API",
}

REMAKE_MODE_DIALOGUE = "dialogue_3scene"
REMAKE_MODE_SILENT_MONKEY = "silent_monkey"
REMAKE_MODE_LABELS = {
    REMAKE_MODE_DIALOGUE: "🗣️ Có thoại (@khi + @nguoi)",
    REMAKE_MODE_SILENT_MONKEY: "🐒 Chỉ @khi · Kịch không lời",
}


def remake_video_mode() -> str:
    """Return 'dialogue_3scene' or 'silent_monkey' (persisted in runtime_prefs.json)."""
    raw = (get_runtime_pref("REMAKE_VIDEO_MODE", REMAKE_MODE_DIALOGUE) or REMAKE_MODE_DIALOGUE).strip().lower()
    return REMAKE_MODE_SILENT_MONKEY if raw == REMAKE_MODE_SILENT_MONKEY else REMAKE_MODE_DIALOGUE


def set_remake_video_mode(mode: str) -> str:
    normalized = (
        REMAKE_MODE_SILENT_MONKEY
        if str(mode or "").strip().lower() == REMAKE_MODE_SILENT_MONKEY
        else REMAKE_MODE_DIALOGUE
    )
    set_runtime_pref("REMAKE_VIDEO_MODE", normalized)
    return normalized


def toggle_remake_video_mode() -> str:
    return set_remake_video_mode(
        REMAKE_MODE_DIALOGUE if remake_video_mode() == REMAKE_MODE_SILENT_MONKEY else REMAKE_MODE_SILENT_MONKEY
    )


class AntigravityBridgeError(RuntimeError):
    """Raised when the local Antigravity ConversationService cannot be reached or is not configured."""


def script_writer_mode() -> str:
    """Return 'antigravity' or 'gemini' (persisted in runtime_prefs.json)."""
    raw = (get_runtime_pref("SCRIPT_WRITER", WRITER_GEMINI) or WRITER_GEMINI).strip().lower()
    return WRITER_ANTIGRAVITY if raw == WRITER_ANTIGRAVITY else WRITER_GEMINI


def set_script_writer_mode(mode: str) -> str:
    normalized = WRITER_ANTIGRAVITY if str(mode or "").strip().lower() == WRITER_ANTIGRAVITY else WRITER_GEMINI
    set_runtime_pref("SCRIPT_WRITER", normalized)
    return normalized


def toggle_script_writer_mode() -> str:
    return set_script_writer_mode(
        WRITER_GEMINI if script_writer_mode() == WRITER_ANTIGRAVITY else WRITER_ANTIGRAVITY
    )


def save_bridge_config(
    ls_address: str,
    csrf_token: str,
    project_id: str = "",
    model: str = "flash",
) -> dict[str, Any]:
    payload = {
        "ls_address": ls_address.strip(),
        "csrf_token": csrf_token.strip(),
        "project_id": project_id.strip(),
        "model": (model or "flash").strip(),
        "updated_at": int(time.time()),
    }
    write_json_atomic(BRIDGE_FILE, payload)
    return payload


def load_bridge_config() -> dict[str, str]:
    saved = read_json(BRIDGE_FILE, {})
    if not isinstance(saved, dict):
        saved = {}
    ls_address = os.getenv("ANTIGRAVITY_LS_ADDRESS", "").strip() or str(saved.get("ls_address") or "").strip()
    csrf_token = os.getenv("ANTIGRAVITY_CSRF_TOKEN", "").strip() or str(saved.get("csrf_token") or "").strip()
    project_id = os.getenv("ANTIGRAVITY_PROJECT_ID", "").strip() or str(saved.get("project_id") or "").strip()
    model = os.getenv("ANTIGRAVITY_SCRIPT_MODEL", "").strip() or str(saved.get("model") or "flash").strip()
    return {
        "ls_address": ls_address,
        "csrf_token": csrf_token,
        "project_id": project_id,
        "model": model or "flash",
    }


def is_bridge_configured() -> bool:
    cfg = load_bridge_config()
    return bool(cfg["ls_address"] and cfg["csrf_token"])


def sync_bridge_from_env() -> dict[str, Any]:
    """Refresh storage/antigravity_bridge.json from ANTIGRAVITY_* env vars when present.

    Safe to call on bot startup or deploy: never raises and never wipes an existing
    bridge file when the process was launched outside an Antigravity agent session.
    """
    addr = os.environ.get("ANTIGRAVITY_LS_ADDRESS", "").strip()
    token = os.environ.get("ANTIGRAVITY_CSRF_TOKEN", "").strip()
    project_id = os.environ.get("ANTIGRAVITY_PROJECT_ID", "").strip()
    if addr and token:
        save_bridge_config(addr, token, project_id)
        msg = f"✅ Đã lưu kết nối Antigravity ({addr}) vào {BRIDGE_FILE}"
        LOGGER.info("%s", msg)
        return {
            "saved": True,
            "configured": True,
            "ls_address": addr,
            "bridge_file": str(BRIDGE_FILE),
            "message": msg,
        }
    cfg = load_bridge_config()
    configured = bool(cfg["ls_address"] and cfg["csrf_token"])
    if configured:
        msg = f"ℹ️ Giữ kết nối Antigravity đã lưu ({cfg['ls_address']}) trong {BRIDGE_FILE}"
    else:
        msg = (
            "⚠️ Không thấy biến môi trường ANTIGRAVITY_LS_ADDRESS / ANTIGRAVITY_CSRF_TOKEN "
            "và chưa có file storage/antigravity_bridge.json."
        )
    return {
        "saved": False,
        "configured": configured,
        "ls_address": cfg["ls_address"],
        "bridge_file": str(BRIDGE_FILE),
        "message": msg,
    }


def check_bridge_health(timeout: int = 5) -> dict[str, Any]:
    """Sync from env if available, then verify live connectivity to Antigravity ConversationService."""
    sync_res = sync_bridge_from_env()
    cfg = load_bridge_config()
    addr = cfg["ls_address"]
    token = cfg["csrf_token"]
    if not addr or not token:
        return {
            "ok": False,
            "saved": sync_res["saved"],
            "ls_address": addr,
            "detail": (
                "Chưa có cấu hình Antigravity Bridge. "
                "Mở Antigravity IDE trên máy chủ & mở 1 phiên chat (hook .agents/hooks.json sẽ tự động lưu)."
            ),
        }
    url = f"http://{addr}/product.v1.ConversationService/ListConversations"
    headers = {
        "Content-Type": "application/json",
        "Connect-Protocol-Version": "1",
        "x-antigravity-csrf-token": token,
    }
    try:
        resp = requests.post(url, json={"pageSize": 1}, headers=headers, timeout=timeout)
    except requests.RequestException as exc:
        return {
            "ok": False,
            "saved": sync_res["saved"],
            "ls_address": addr,
            "detail": (
                f"Không kết nối được tới Antigravity ({addr}): {exc}. "
                "Nếu bạn mới mở lại Antigravity IDE, hãy mở 1 phiên chat trong IDE để hook tự lưu port mới."
            ),
        }
    if resp.status_code != 200:
        return {
            "ok": False,
            "saved": sync_res["saved"],
            "ls_address": addr,
            "detail": f"Antigravity ({addr}) trả HTTP {resp.status_code} — mở lại phiên chat trong IDE để tự làm mới token.",
        }
    prefix = "Đã lưu mới & kết nối OK" if sync_res["saved"] else "Kết nối hoạt động tốt"
    return {
        "ok": True,
        "saved": sync_res["saved"],
        "ls_address": addr,
        "detail": f"{prefix} ({addr}).",
    }


def is_antigravity_idea(idea: dict[str, Any] | None) -> bool:
    """Return True when the script/idea was created via Antigravity."""
    if not isinstance(idea, dict):
        return False
    skill = str(idea.get("skill") or "").strip().lower()
    source = str(idea.get("source") or "").strip().lower()
    return skill.startswith("antigravity") or source == "antigravity"


def output_file_for(entry_id: str = "") -> Path:
    safe_id = "".join(ch for ch in (entry_id or "req") if ch.isalnum() or ch in {"-", "_"})[:24] or "req"
    return STORAGE_DIR / f"antigravity_out_{safe_id}.json"


def normalize_antigravity_ideas(raw: Any) -> list[dict[str, Any]]:
    """Normalize script JSON written by Antigravity into Flow-ready idea dicts."""
    from core.gemini.idea_generator import (
        SKILL_SCENE_SECONDS,
        _clean_scene_prompt,
        _opt_setting,
        apply_dialogue_block,
        apply_scene_location,
        build_dialogue_block,
    )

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
        if kids.is_kids_idea(item):
            normalized.append(_normalize_kids_idea(item))
            continue
        idea = dict(item)
        idea["title"] = str(idea.get("title") or "Kịch bản hài Antigravity").strip()
        is_silent_monkey = str(idea.get("remake_mode") or "").strip().lower() == REMAKE_MODE_SILENT_MONKEY
        monkey_outfit = str(idea.get("monkey_outfit") or "").strip()
        if monkey_outfit:
            idea["monkey_outfit"] = monkey_outfit
        idea["character_1"] = {"ingredient": char1_tag}
        if not is_silent_monkey:
            idea["character_2"] = {"ingredient": char2_tag}
        for scene in idea["scenes"]:
            if not isinstance(scene, dict):
                continue
            lines = scene.get("lines") if isinstance(scene.get("lines"), list) else []
            if lines and not is_silent_monkey:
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
                if is_silent_monkey:
                    scene["first_frame"] = char1_tag
                    scene["voice"] = ""
                    scene["dialogue"] = ""
                    scene["lines"] = []
                else:
                    scene.setdefault("first_frame", f"{char2_tag} + {char1_tag}")
                    scene.setdefault("voice", "")
                if isinstance(scene.get("prompt"), str):
                    scene["prompt"] = _clean_scene_prompt(scene["prompt"])
            if monkey_outfit and isinstance(scene.get("prompt"), str) and "outfit lock" not in scene["prompt"].lower():
                scene["prompt"] = f"OUTFIT LOCK ({char1_tag}): {monkey_outfit}\n{scene['prompt']}"
            apply_scene_location(scene, idea.get("setting", ""))
            scene["duration"] = str(scene.get("duration") or f"{SKILL_SCENE_SECONDS}s")
            scene.setdefault("type", "dialogue")
        idea["scenes"][-1]["type"] = "punchline"
        idea["duration_seconds"] = SKILL_SCENE_SECONDS * len(idea["scenes"])
        idea["total_duration_label"] = f"~{idea['duration_seconds']} giây ({len(idea['scenes'])} cảnh × 10s)"
        idea["skill"] = "antigravity (SKILL.md)"
        if "auto_meme" not in idea:
            idea["auto_meme"] = True
        plan = dict(idea["meme_plan"]) if isinstance(idea.get("meme_plan"), dict) else {}
        for field in ("funny_scene", "funny_after_line", "meme_id", "meme_reason"):
            if idea.get(field) not in (None, "") and field not in plan:
                plan[field] = idea.get(field)
        if plan:
            idea["meme_plan"] = plan
        idea.setdefault("source", "antigravity")
        _attach_social_posts(idea, "#haihuoc #reelsfb #khibietnoi")
        normalized.append(idea)
    if not normalized:
        raise ValueError("Không có kịch bản nào có đủ danh sách scenes.")
    return normalized


def _attach_social_posts(idea: dict[str, Any], default_hashtags: str) -> None:
    """Fill idea["social_posts"] (tiktok / facebook / youtube [+ facebook_page]) from the script."""
    from core.gemini.idea_generator import _normalize_social_posts

    caption = str(idea.get("caption") or "").strip()
    bait = str(idea.get("engagement_prompt") or "").strip()
    hashtags = str(idea.get("hashtags") or default_hashtags).strip()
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
    own = idea.get("social_posts") if isinstance(idea.get("social_posts"), dict) else {}
    for platform, post in own.items():  # Antigravity's own post per platform / account wins
        if isinstance(post, dict) and str(post.get("caption") or "").strip():
            posts[platform] = {**posts.get(platform, {}), **{k: v for k, v in post.items() if v}}
    idea["social_posts"] = _normalize_social_posts(
        posts, fallback_title=idea["title"], scenes=idea["scenes"],
        fallback_caption=caption, fallback_hashtags=hashtags,
    )


def _normalize_kids_idea(item: dict[str, Any]) -> dict[str, Any]:
    """🧒 A kids script (remake_mode "kids_baby"): only @baby, storyteller voice, made for kids."""
    from core.gemini.idea_generator import SKILL_SCENE_SECONDS

    idea = dict(item)
    idea["scenes"] = [dict(scene) for scene in item.get("scenes") or [] if isinstance(scene, dict)]
    idea["title"] = str(idea.get("title") or "Video thiếu nhi").strip()
    kids.normalize_scenes(idea)
    if not idea["scenes"]:
        raise ValueError("Kịch bản thiếu nhi không có cảnh nào.")
    idea["duration_seconds"] = SKILL_SCENE_SECONDS * len(idea["scenes"])
    idea["total_duration_label"] = f"~{idea['duration_seconds']} giây ({len(idea['scenes'])} cảnh × 10s)"
    idea["skill"] = "antigravity (kids SKILL.md)"
    idea.setdefault("source", "antigravity")
    _attach_social_posts(idea, kids.DEFAULT_HASHTAGS[kids.language_of(idea)])
    return idea


def consume_output_file(out_file: Path) -> list[dict[str, Any]] | None:
    """If Antigravity has written a valid JSON script at `out_file`, normalize & remove it."""
    if not out_file.is_file() or out_file.stat().st_size == 0:
        return None
    try:
        raw = json.loads(out_file.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None  # file may still be mid-write
    ideas = normalize_antigravity_ideas(raw)
    try:
        out_file.unlink(missing_ok=True)
    except OSError:
        pass
    return ideas


def _post_create_conversation(
    title: str,
    prompt_text: str,
    tags: list[str],
    model: str | None = None,
    timeout: int = 20,
) -> str:
    """Create a local Antigravity conversation and return its conversation ID."""
    cfg = load_bridge_config()
    if not cfg["ls_address"] or not cfg["csrf_token"]:
        raise AntigravityBridgeError(
            "Chưa có thông tin kết nối Antigravity (storage/antigravity_bridge.json). "
            "Hãy mở Antigravity IDE trên máy chủ và chạy scripts/save_antigravity_bridge.py từ phiên Antigravity."
        )

    body: dict[str, Any] = {
        "title": title,
        "model": (model or cfg["model"] or "flash").strip(),
        "tags": tags,
        "prompt": [{"text": prompt_text}],
    }
    if cfg["project_id"]:
        body["projectId"] = cfg["project_id"]

    url = f"http://{cfg['ls_address']}/product.v1.ConversationService/CreateConversation"
    headers = {
        "Content-Type": "application/json",
        "Connect-Protocol-Version": "1",
        "x-antigravity-csrf-token": cfg["csrf_token"],
    }
    try:
        resp = requests.post(url, json=body, headers=headers, timeout=timeout)
    except requests.RequestException as exc:
        raise AntigravityBridgeError(
            f"Không kết nối được tới Antigravity cục bộ ({cfg['ls_address']}): {exc}"
        ) from exc

    if resp.status_code != 200:
        raise AntigravityBridgeError(
            f"Antigravity từ chối yêu cầu (HTTP {resp.status_code}): {resp.text[:200]}"
        )
    data = resp.json() if resp.content else {}
    conv = data.get("conversation") if isinstance(data, dict) else {}
    return str((conv or {}).get("id") or "")


def _meme_library_prompt_block() -> str:
    """List available memes for Antigravity script prompts without failing if unavailable."""
    try:
        from core import meme_library

        memes = meme_library.list_memes()
    except Exception:  # noqa: BLE001
        return ""
    if not memes:
        return ""
    lines = "\n".join(
        f'     - id "{m["id"]}": {m["name"]} ({float(m.get("duration") or 0):.1f}s)'
        for m in memes
    )
    return (
        "\n   DANH SÁCH MEME HIỆN CÓ (chọn 1 `meme_id` hợp nhất để ghép ngay sau đoạn cười nhất khi dựng video):\n"
        f"{lines}\n"
    )


def build_antigravity_script_prompt(
    idea_text: str,
    entry_id: str = "",
    source_title: str = "",
    source_url: str = "",
    ideas_count: int = 1,
) -> str:
    """Build a file-only instruction for Antigravity (NO terminal command needed → zero permission popups)."""
    from core import skill_store
    from core.gemini.idea_generator import SCENE_LOCATION_RULE

    out_file = output_file_for(entry_id)
    skill_path = skill_store.active_path()
    count = max(1, min(int(ideas_count or 1), 5))
    source_note = ""
    if source_title or source_url:
        source_note = f"\nNguồn tham khảo (chỉ lấy tình huống, KHÔNG chép thoại gốc): {source_title} {source_url}".strip()
    count_line = (
        "2. Viết ĐÚNG 1 kịch bản 3 cảnh hoàn chỉnh cho tình huống sau:\n"
        if count == 1
        else f"2. Viết ĐÚNG {count} kịch bản 3 cảnh KHÁC NHAU (khác góc tiếp cận / câu chốt) cho tình huống sau (trả về JSON list gồm {count} object):\n"
    )
    meme_block = _meme_library_prompt_block()
    from core.facebook import captions as fb_captions

    personal = f" ({fb_captions.account_name('personal')})" if os.getenv("FB_PERSONAL_NAME", "").strip() else ""
    page = fb_captions.account_name("page")
    personal_tag = f" #{fb_captions.channel_tag('personal')}" if fb_captions.channel_tag("personal") else ""
    page_tag = f" #{fb_captions.channel_tag('page')}" if fb_captions.channel_tag("page") else ""

    return (
        f"Bạn là biên kịch hài cho dự án tại `{ROOT_DIR}`.\n"
        f"1. Đọc kỹ file `{skill_path}` và tuân thủ 100% mọi quy tắc (2 nhân vật `@khi` bên TRÁI, `@nguoi` bên PHẢI, "
        "3 cảnh × 10 giây, câu chốt vô lý-mà-đúng, không từ bạo lực/nhạy cảm để qua filter Google Flow & bật kiếm tiền).\n"
        f"{count_line}"
        f"   TÌNH HUỐNG: {idea_text}{source_note}\n"
        "   Đồng thời đánh dấu cảnh/câu mắc cười nhất để sau khi xóa logo sẽ ghép meme vào đúng chỗ đó.\n"
        f"   {SCENE_LOCATION_RULE}"
        f"{meme_block}\n"
        f"3. CHỈ dùng công cụ ghi file (`write_file`, Overwrite=true) để lưu kết quả JSON hợp lệ vào đúng đường dẫn `{out_file}` với cấu trúc:\n"
        '   {\n'
        '     "title": "<tên video ngắn, gây tò mò>",\n'
        '     "setting": "<bối cảnh chính suy ra từ nội dung (tiếng Việt)>",\n'
        '     "hook_summary": "<hook>",\n'
        '     "twist_summary": "<cú chốt lật>",\n'
        '     "viral_quote": "<câu chốt đắt nhất>",\n'
        '     "caption": "<caption Facebook hài hước + emoji>",\n'
        '     "hashtags": "#haihuoc #reelsfb #khibietnoi #chuyendoithuong",\n'
        '     "social_posts": {\n'
        '       "youtube": {"title": "<tiêu đề Shorts <= 90 ký tự>", "caption": "<mô tả + câu mồi comment>", "hashtags": "#Shorts #..."},\n'
        '       "tiktok": {"title": "<tiêu đề>", "caption": "<caption ngắn kiểu TikTok + emoji>", "hashtags": "#xuhuong #..."},\n'
        f'       "facebook": {{"title": "<tiêu đề>", "caption": "<caption cho FB cá nhân{personal}: giọng kể chuyện thân mật>", "hashtags": "#reelsfb{personal_tag}"}},\n'
        f'       "facebook_page": {{"title": "<tiêu đề>", "caption": "<caption cho Fanpage {page}: KHÁC HẲN bản cá nhân (khác câu mở, khác góc kể), mở bằng câu chốt hài nhất, cuối có câu mồi comment + mời theo dõi Page>", "hashtags": "#reelsfb{page_tag}"}}\n'
        '     },\n'
        '     "engagement_prompt": "<câu mồi comment>",\n'
        '     "viral_score": 8.5,\n'
        '     "youtube_title": "<tiêu đề YouTube Shorts <= 90 ký tự #Shorts>",\n'
        '     "funny_scene": 3,\n'
        '     "funny_after_line": 2,\n'
        '     "meme_id": "<id meme hợp nhất trong danh sách (hoặc rỗng nếu không có)>",\n'
        '     "meme_reason": "<lý do ngắn gọn đoạn này mắc cười nhất & hợp meme>",\n'
        '     "scenes": [\n'
        '       {\n'
        '         "scene_title": "Cảnh 1 — HOOK",\n'
        '         "duration": "10s",\n'
        '         "location": "<English: nơi cảnh này diễn ra + 3-4 chi tiết nền, theo nội dung cảnh>",\n'
        '         "lines": [\n'
        '           {"speaker": "@nguoi", "text": "<thoại <= 15 chữ>"},\n'
        '           {"speaker": "@khi", "text": "<thoại <= 15 chữ>"}\n'
        '         ],\n'
        '         "type": "dialogue",\n'
        '         "prompt": "<Prompt Veo/Flow tiếng Anh đầy đủ theo SKILL.md, có dòng LOCATION: trước FORMAT:>"\n'
        '       }\n'
        '     ]\n'
        '   }\n'
        "4. QUAN TRỌNG: KHÔNG chạy bất kỳ lệnh terminal nào (`run_command`). Bot Telegram đang tự động theo dõi file JSON đó "
        "và sẽ gửi kịch bản lên Telegram ngay sau khi bạn ghi xong file."
    )


def build_silent_monkey_script_prompt(idea_text: str, entry_id: str = "", ideas_count: int = 1) -> str:
    """🐒 Chỉ khỉ: a silent solo-@khi physical comedy script written from a topic (no video to copy)."""
    out_file = output_file_for(entry_id)
    count = max(1, min(int(ideas_count or 1), 5))
    tag = _opt_char1_tag()
    count_line = (
        "2. Viết ĐÚNG 1 kịch bản 3 cảnh × 10s.\n"
        if count == 1
        else f"2. Viết ĐÚNG {count} kịch bản 3 cảnh × 10s KHÁC NHAU (khác tình huống / cú lật) — JSON list {count} object.\n"
    )
    return (
        f"Bạn là đạo diễn hài câm (silent physical slapstick comedy) cho dự án tại `{ROOT_DIR}`.\n"
        f"1. CHẾ ĐỘ CHỈ KHỈ: nhân vật DUY NHẤT `{tag}` (khỉ macaque trưởng thành tinh nghịch, lanh lẹ) — "
        "KHÔNG có `@nguoi`, KHÔNG lời thoại, KHÔNG voiceover, KHÔNG chữ trên hình, KHÔNG nhạc nền; "
        "chỉ SFX thật của bối cảnh. Tiếng cười đến từ hành động hình thể, đạo cụ, nhịp dừng bất ngờ và biểu cảm mặt.\n"
        f"{count_line}"
        f"   TÌNH HUỐNG: {idea_text}\n"
        "   Nhịp: Cảnh 1 (Mở màn / Setup) → Cảnh 2 (Leo thang / Sự cố) → Cảnh 3 (Cú lật / Cao trào hài bùng nổ).\n"
        f"3. Chọn 1 bộ trang phục cho `{tag}` hợp bối cảnh (ghi tiếng Anh vào `monkey_outfit`, che kín thân trên & dưới) "
        f"và LẶP LẠI NGUYÊN VĂN dòng `OUTFIT LOCK ({tag}): <monkey_outfit>` ở MỌI cảnh; mỗi cảnh có dòng `LOCATION:` "
        "cụ thể theo nội dung. An toàn chính sách Google Flow (không bạo lực, không đau đớn thật).\n"
        f"4. CHỈ dùng `write_file` (Overwrite=true) ghi JSON hợp lệ vào `{out_file}`:\n"
        '   {"title": "...", "remake_mode": "silent_monkey", "setting": "...", "monkey_outfit": "<English>",\n'
        '    "hook_summary": "...", "twist_summary": "...", "caption": "<caption hài + emoji>",\n'
        '    "hashtags": "#haihuoc #reelsfb #khibietnoi #monkeycomedy #funny", "engagement_prompt": "...",\n'
        '    "viral_score": 8.5, "youtube_title": "<<= 90 ký tự #Shorts>",\n'
        f'    "scenes": [{{"scene_title": "Cảnh 1 — SETUP", "duration": "10s", "first_frame": "{tag}", "lines": [],\n'
        '                "location": "<English>", "prompt": "<Prompt Flow tiếng Anh: OUTFIT LOCK, LOCATION, Vertical 9:16, '
        'SOLO CHARACTER LOCK, TIMING & PHYSICAL SLAPSTICK ACTION, AUDIO RULES (no speech, no music, realistic SFX), NEGATIVE PROMPT>"}]}\n'
        "5. QUAN TRỌNG: KHÔNG chạy lệnh terminal nào (`run_command`). Bot Telegram tự đọc file JSON đó."
    )


def _opt_char1_tag() -> str:
    from core.gemini.idea_generator import _opt_setting

    return _opt_setting("CHARACTER_1_TAG", "@khi")


def dispatch_script_to_antigravity(
    idea_text: str,
    entry_id: str = "",
    source_title: str = "",
    source_url: str = "",
    timeout: int = 20,
    ideas_count: int = 1,
    mode: str | None = None,
) -> dict[str, Any]:
    """Create a local Antigravity conversation that writes the script and pushes it to Telegram.
    mode="silent_monkey": 🐒 chỉ khỉ (solo @khi, no dialogue) instead of the khỉ + người skill."""
    out_file = output_file_for(entry_id)
    try:
        out_file.unlink(missing_ok=True)
    except OSError:
        pass

    silent = mode == REMAKE_MODE_SILENT_MONKEY
    prompt_text = (
        build_silent_monkey_script_prompt(idea_text, entry_id, ideas_count)
        if silent
        else build_antigravity_script_prompt(
            idea_text=idea_text,
            entry_id=entry_id,
            source_title=source_title,
            source_url=source_url,
            ideas_count=ideas_count,
        )
    )
    title = f"{'Viết hài chỉ khỉ' if silent else 'Viết kịch bản hài'}: {(idea_text or source_title)[:45]}"
    conv_id = _post_create_conversation(
        title=title,
        prompt_text=prompt_text,
        tags=["telegram-script", "automation"],
        timeout=timeout,
    )
    LOGGER.info("Đã đẩy ý tưởng '%s' sang Antigravity conversation %s.", idea_text[:60], conv_id)
    return {"ok": True, "conversation_id": conv_id, "title": title, "output_file": str(out_file)}


def generate_ideas_with_antigravity(
    topic: str,
    ideas_count: int = 1,
    entry_id: str = "",
    timeout_seconds: int = 240,
    mode: str | None = None,
) -> list[dict[str, Any]]:
    """Blocking helper: dispatch a topic to Antigravity and wait for the normalized script list.
    mode="silent_monkey": 🐒 chỉ khỉ scripts."""
    req_id = entry_id or f"slot_{int(time.time())}"
    res = dispatch_script_to_antigravity(
        idea_text=topic,
        entry_id=req_id,
        ideas_count=ideas_count,
        mode=mode,
    )
    out_file = Path(str(res["output_file"]))
    deadline = time.monotonic() + max(30, int(timeout_seconds))
    while time.monotonic() < deadline:
        time.sleep(2.0)
        try:
            ideas = consume_output_file(out_file)
        except ValueError as exc:
            LOGGER.warning("File JSON từ Antigravity (%s) chưa hợp lệ: %s", out_file.name, exc)
            continue
        if ideas:
            return ideas[: max(1, int(ideas_count or 1))]
    try:
        out_file.unlink(missing_ok=True)
    except OSError:
        pass
    raise AntigravityBridgeError(
        f"Quá {timeout_seconds // 60} phút chưa thấy Antigravity ghi kịch bản ({out_file.name})."
    )


# ---------------------------------------------------------------- 🧒 Kids videos (@baby) via Antigravity


def build_kids_script_prompt(
    entry_id: str = "", ideas_count: int = 1, topic: str = "", language: str = kids.LANG_VI,
) -> str:
    """Antigravity invents the kids content itself (skills/video-kids-baby-creator/SKILL.md), avoiding the
    topics already made (storage/kids_history.json); file-only output, no terminal command."""
    from datetime import date

    out_file = output_file_for(entry_id)
    count = max(1, min(int(ideas_count or 1), 5))
    tag = kids.baby_tag()
    language = kids.normalize_language(language)
    history = kids.history_lines()
    language_line = (
        "   NGÔN NGỮ: `en` — video cho TRẺ EM NƯỚC NGOÀI: lời kể, câu của bé, tiêu đề, caption, hashtag đều bằng "
        "TIẾNG ANH đơn giản; bối cảnh quốc tế, truyện cổ tích / ngụ ngôn phổ biến toàn cầu (mục 7b của skill).\n"
        if language == kids.LANG_EN
        else "   NGÔN NGỮ: `vi` — video cho trẻ em Việt Nam: lời kể, câu của bé, tiêu đề, caption, hashtag bằng tiếng Việt.\n"
    )
    hint = kids.FORMAT_LABELS[kids.next_format_hint()]
    topic_line = (
        f"   CHỦ ĐỀ ĐƯỢC YÊU CẦU: {topic.strip()}\n"
        if (topic or "").strip()
        else f"   Bạn TỰ NGHĨ chủ đề (kho ý tưởng mục 7). Định dạng nên ưu tiên lần này: {hint} "
        "(được đổi nếu có dịp lễ phù hợp hơn).\n"
    )
    count_line = (
        "2. Viết ĐÚNG 1 kịch bản hoàn chỉnh.\n"
        if count == 1
        else f"2. Viết ĐÚNG {count} kịch bản KHÁC NHAU (khác bài học, khác bối cảnh) — trả về JSON list {count} object.\n"
    )
    return (
        f"Bạn là biên kịch & đạo diễn video thiếu nhi cho dự án tại `{ROOT_DIR}`.\n"
        f"1. Đọc kỹ file `{kids.skill_path()}` và tuân thủ 100% mọi quy tắc: nhân vật DUY NHẤT `{tag}` "
        "(KHÔNG dùng `@khi`, KHÔNG dùng `@nguoi`), giọng kể chuyện nữ ấm + bé nói câu siêu ngắn, "
        "hoạt hình 3D tươi sáng, an toàn tuyệt đối cho trẻ em, 10 giây/cảnh.\n"
        f"{count_line}"
        f"{language_line}"
        f"{topic_line}"
        f"   Hôm nay là {date.today():%d/%m/%Y} — nếu sắp tới dịp lễ trong mục 7 thì ưu tiên chủ đề đó.\n"
        + (
            f"   HISTORY — các video ĐÃ LÀM, KHÔNG được lặp lại bài học / truyện:\n{history}\n"
            if history else "   HISTORY: chưa có video nào.\n"
        )
        + f"3. CHỈ dùng công cụ ghi file (`write_file`, Overwrite=true) để lưu JSON hợp lệ vào đúng đường dẫn "
        f"`{out_file}` theo ĐÚNG cấu trúc mục 8 của skill, BẮT BUỘC có `\"remake_mode\": \"{kids.KIDS_MODE}\"`, `\"language\": \"{language}\"`, "
        "`format`, `lesson`, và mỗi cảnh có `narration`, `baby_line`, `location`, `prompt` (tiếng Anh đầy đủ theo mục 6, "
        f"có dòng `CHARACTER LOCK:` mô tả `{tag}` nguyên văn).\n"
        "4. QUAN TRỌNG: KHÔNG chạy bất kỳ lệnh terminal nào (`run_command`). Bot Telegram đang tự theo dõi file JSON đó "
        "và sẽ gửi kịch bản lên Telegram ngay sau khi bạn ghi xong file."
    )


def dispatch_kids_script_to_antigravity(
    entry_id: str = "", ideas_count: int = 1, topic: str = "", timeout: int = 20, language: str = kids.LANG_VI,
) -> dict[str, Any]:
    """Open an Antigravity conversation that writes kids scripts into output_file_for(entry_id)."""
    out_file = output_file_for(entry_id)
    try:
        out_file.unlink(missing_ok=True)
    except OSError:
        pass
    title = f"Video thiếu nhi {kids.baby_tag()} [{kids.normalize_language(language)}]: {(topic or 'tự nghĩ chủ đề')[:40]}"
    conv_id = _post_create_conversation(
        title=title,
        prompt_text=build_kids_script_prompt(entry_id, ideas_count, topic, language),
        tags=["telegram-kids", kids.KIDS_MODE, "automation"],
        timeout=timeout,
    )
    LOGGER.info("Đã đẩy yêu cầu video thiếu nhi sang Antigravity conversation %s.", conv_id)
    return {"ok": True, "conversation_id": conv_id, "title": title, "output_file": str(out_file)}


def generate_kids_ideas_with_antigravity(
    ideas_count: int = 1, entry_id: str = "", topic: str = "", timeout_seconds: int = 300,
    language: str = kids.LANG_VI,
) -> list[dict[str, Any]]:
    """Blocking: Antigravity writes kids scripts; returns them normalised and records the history."""
    req_id = entry_id or f"kids_{int(time.time())}"
    res = dispatch_kids_script_to_antigravity(req_id, ideas_count, topic, language=language)
    out_file = Path(str(res["output_file"]))
    deadline = time.monotonic() + max(30, int(timeout_seconds))
    while time.monotonic() < deadline:
        time.sleep(2.0)
        try:
            ideas = consume_output_file(out_file)
        except ValueError as exc:
            LOGGER.warning("File JSON thiếu nhi từ Antigravity (%s) chưa hợp lệ: %s", out_file.name, exc)
            continue
        if ideas:
            ideas = [idea for idea in ideas if kids.is_kids_idea(idea)][: max(1, int(ideas_count or 1))]
            if not ideas:
                raise AntigravityBridgeError("Antigravity trả kịch bản không phải dạng thiếu nhi (@baby).")
            kids.remember(ideas)
            return ideas
    try:
        out_file.unlink(missing_ok=True)
    except OSError:
        pass
    raise AntigravityBridgeError(
        f"Quá {timeout_seconds // 60} phút chưa thấy Antigravity ghi kịch bản thiếu nhi ({out_file.name})."
    )


# ---------------------------------------------------------------- Product showcase (@male/@female) via Antigravity


def build_showcase_script_prompt(
    image_paths: list[Path | str],
    *,
    entry_id: str = "",
    character: str = "@male",
    style: str = "lookbook",
    duration_seconds: int = 8,
    extra_note: str = "",
) -> str:
    """Build a prompt for Antigravity to inspect uploaded product photos and write a 2-scene silent showcase JSON."""
    from core import showcase

    out_file = output_file_for(entry_id)
    dur = int(duration_seconds or 8)
    half = max(3, dur // 2)
    is_ugc = style == showcase.STYLE_UGC_NECKDOWN
    skill_path = showcase.skill_file_for_style(style)
    if is_ugc:
        style_desc = (
            "UGC Cận Vải Không Lộ Mặt (quay điện thoại cầm tay hơi nghiêng từ trên xuống, khung hình từ cằm trở xuống "
            "cắt bỏ mặt, ánh đèn trần trong nhà/thang máy/hành lang làm nổi rõ chất vải, cổ áo, khuy và form dáng như kênh @tudocuajinx)."
        )
    elif style == showcase.STYLE_LOOKBOOK:
        style_desc = "Phong thái lịch lãm, điềm đạm, không hài (Lookbook thời trang TikTok)."
    else:
        style_desc = (
            "Nhảy tay TikTok tại chỗ trong nhà (góc máy cố định ngang tầm mắt từ đầu tới giữa đùi trong căn hộ sáng ấm; "
            "đứng giữa khung nhìn camera mỉm cười cuốn hút, lắc hông nhẹ và nhảy chuỗi động tác tay bắt nhịp: "
            "Cảnh 1 cuộn cổ tay kiểu mèo, giơ lòng bàn tay xen kẽ, chạm tay chéo ngực, mở tay rũ cổ tay, vuốt nhẹ gần cằm; "
            "Cảnh 2 chỉ 2 ngón tay, lướt tay ngang nhịp nhàng, xoay vai khuỷu tay, ấn lòng bàn tay trước eo, cuộn hai tay, "
            "dang tay rồi chỉ 2 ngón trỏ vào trang phục và kết bằng dáng đặt tay gần má mỉm cười)."
        )
    img_lines = "\n".join(f"   - `{Path(p).resolve()}`" for p in image_paths if Path(p).is_file())
    note_line = f"   Ghi chú thêm của người dùng: {extra_note.strip()}\n" if (extra_note or "").strip() else ""

    if is_ugc:
        identity_rules = (
            f"   - Nhân vật: `{character}` (LUÔN ghi rõ `{character}` trong cả Cảnh 1 và Cảnh 2 để đồng bộ vóc dáng/làn da), "
            f"khung hình gọn từ cổ trở xuống (`close-up from neck to waist` ở Cảnh 1, `medium shot from neck to mid-thigh` ở Cảnh 2 — KHÔNG viết dài dòng kiểu `chin-down framing with face cropped out above the chin` hay `wristwatch hand`).\n"
            f"   - TUYỆT ĐỐI KHÔNG nhắc tên thương hiệu/logo trên ảnh (SEIXIDO, ZONEF...), KHÔNG dùng từ `model`, `celebrity`, `influencer`.\n"
            f"   - Cấu trúc chuẩn 50–75 từ tiếng Anh mỗi cảnh:\n"
            f"     `Vertical 9:16 candid handheld smartphone shot, slightly high-angle close-up from neck to waist in a softly lit modern elevator lobby with warm overhead lighting. {character} wears the exact <chất vải + màu + cổ áo + chi tiết> from the uploaded product images, paired with dark trousers. [0s-{half}s]: {character} ... [{half}s-{dur}s]: {character} ... Natural handheld motion, clean image, no text, no watermarks.`\n"
        )
    elif style == showcase.STYLE_DANCE:
        identity_rules = (
            f"   - Nhân vật: `{character}` (luôn ghi rõ `{character}` trong cả Cảnh 1 và Cảnh 2, đứng chính giữa khung hình nhìn camera, KHÔNG đi ra khỏi khung).\n"
            f"   - TUYỆT ĐỐI KHÔNG nhắc tên thương hiệu/logo trên ảnh (SEIXIDO, ZONEF...), KHÔNG dùng từ `model`, `fashion model`, `influencer`, `celebrity`, `person in the photo` hay mô tả khuôn mặt người trong ảnh sản phẩm.\n"
            f"   - Cấu trúc chuẩn TikTok Hand-Dance (60–85 từ tiếng Anh mỗi cảnh, góc máy cố định ngang tầm mắt từ đầu đến giữa đùi trong căn hộ hiện đại ánh đèn ấm):\n"
            f"     • Cảnh 1: `Vertical 9:16 static eye-level medium shot from head to mid-thigh in a softly lit modern apartment entryway with warm indoor lighting, cream wall panels and a wooden door behind. {character} wears the exact <mô tả đúng trang phục/màu sắc/chất liệu> from the uploaded product images, standing centered facing the camera with a playful confident smile. [0s-{half}s]: {character} sways hips gently in place, doing rhythmic TikTok hand-dance moves at chest height with curled-wrist gestures and alternating raised open palm and curled hand with soft head tilts. [{half}s-{dur}s]: {character} taps palm to fist cleanly, crosses forearms smoothly across the chest, opens both arms outward with relaxed wrists, and sweeps one hand playfully near the chin with a light hip bounce. Natural indoor lighting, smooth fabric motion, clean image, no text, no watermarks.`\n"
            f"     • Cảnh 2: `Vertical 9:16 static eye-level medium shot from head to mid-thigh in the same softly lit modern apartment entryway, continuing smoothly from Scene 1. {character} wears the exact same <trang phục> from the uploaded product images, staying centered facing the camera with a bright playful smile. [0s-{half}s]: {character} points two fingers playfully near the shoulder, sweeps one open hand side-to-side with rhythmic pointing gestures and gentle head tilts, then rolls shoulders and elbows outward with a subtle hip sway. [{half}s-{dur}s]: {character} presses both open palms downward at waist level, rolls hands in a smooth wrist-spin, opens both arms wide, points both index fingers inward toward the outfit, and finishes with a sweet hand-framing pose near the cheek. Natural indoor lighting, smooth fabric motion, clean image, no text, no watermarks.`\n"
        )
    else:
        identity_rules = (
            f"   - Nhân vật: `{character}` (luôn ghi rõ `{character}` trong cả Cảnh 1 và Cảnh 2).\n"
            f"   - **TRÁNH LỖI CHÍNH SÁCH 'NGƯỜI NỔI TIẾNG' (Public Figure) CỦA VEO**:\n"
            f"     • TUYỆT ĐỐI KHÔNG nhắc tên thương hiệu/logo trên ảnh (vd: SEIXIDO, ZONEF...), KHÔNG dùng từ `model`, `fashion model`, `influencer`, `celebrity`, `person in the photo` hay mô tả khuôn mặt người mẫu trong ảnh sản phẩm.\n"
            f"     • CHỈ lấy trang phục/sản phẩm từ ảnh, luôn neo rõ danh tính nhân vật vào `{character}` theo đúng cấu trúc đã chạy qua Veo 100%:\n"
            f"       `Vertical 9:16 fashion lookbook shot in a bright outdoor courtyard with stone pavement and green plants, keeping the exact same {character} and the <mô tả ngắn đúng trang phục/màu sắc> from the uploaded product images. [0s-{half}s]: {character} ... [{half}s-{dur}s]: {character} ... Clean image, no text, no watermarks.`\n"
            f"   - **PROMPT NGẮN GỌN**: Mỗi cảnh khoảng 45–75 từ tiếng Anh (2–3 câu ngắn gọn), bối cảnh sáng tự nhiên (sân gạch đá có cây xanh / hành lang nắng sáng), động tác điềm đạm tự nhiên.\n"
        )

    return (
        f"Bạn là đạo diễn video quảng cáo sản phẩm TikTok Shop cho dự án tại `{ROOT_DIR}`.\n"
        f"1. Đọc kỹ skill `{skill_path}` và dùng `read_file` xem TẤT CẢ ảnh sản phẩm dưới đây:\n"
        f"{img_lines}\n"
        f"2. Yêu cầu bắt buộc:\n"
        f"   - Phong cách: {style_desc}\n"
        f"   - Độ dài: 2 cảnh × {dur} giây (tổng {dur * 2} giây), chia mốc `[0s-{half}s]: ... [{half}s-{dur}s]: ...`.\n"
        f"{identity_rules}"
        f"   - **TRÁNH LỖI ÂM THANH TRÊN FLOW / VEO (BẮT BUỘC)**:\n"
        f"     • Nếu có lời thoại hoặc lồng tiếng theo ghi chú người dùng: BẮT BUỘC toàn bộ thoại là **tiếng Việt tự nhiên** (đặt trong ngoặc kép `\"...\"`) và ghi rõ `Vietnamese language dialogue`.\n"
        f"     • Nếu không yêu cầu thoại (mặc định không thoại): TUYỆT ĐỐI KHÔNG viết bất kỳ từ khóa âm thanh nào vào prompt (`sound`, `words`, `natural ambient sound only`, `no spoken words`, `no spoken English`, `audio`, `voice`, `speech`, `music`) vì bộ tạo âm thanh Flow/Veo rất dễ báo lỗi khi gặp các từ này. Chỉ mô tả hình ảnh và kết thúc bằng `Clean image, no text, no watermarks.`.\n"
        f"   - KHÔNG chữ trên màn hình, KHÔNG watermark, KHÔNG outro YouTube.\n"
        f"   - Tránh từ khóa vùng miền/sắc tộc nhạy cảm và tránh từ phủ định cứng `NO`; kết thúc bằng `Clean image, no text, no watermarks.`.\n"
        f"   - Giữ ĐÚNG 100% kiểu dáng, màu sắc, chất liệu trang phục/sản phẩm trong ảnh đã gửi ở cả 2 cảnh.\n"
        f"{note_line}"
        f"3. CHỈ dùng `write_file` (Overwrite=true) ghi ĐÚNG 1 JSON object hợp lệ vào `{out_file}` theo cấu trúc:\n"
        "```json\n"
        "{\n"
        f'  "remake_mode": "{showcase.SHOWCASE_MODE}",\n'
        '  "title": "Tiêu đề ngắn tiếng Việt (<= 60 ký tự)",\n'
        '  "product_summary": "Mô tả ngắn sản phẩm trong ảnh bằng tiếng Việt",\n'
        f'  "character_tag": "{character}",\n'
        f'  "showcase_style": "{style}",\n'
        f'  "scene_1_prompt": "Prompt tiếng Anh sạch cho Cảnh 1 ({dur}s) dùng {character}...",\n'
        f'  "scene_2_prompt": "Prompt tiếng Anh sạch cho Cảnh 2 ({dur}s) nối tiếp Cảnh 1 dùng {character}...",\n'
        '  "tiktok_caption": "Caption TikTok ngắn gọn hấp dẫn bằng tiếng Việt",\n'
        '  "hashtags": "#hashtag1 #hashtag2 #hashtag3 #tiktokshop",\n'
        '  "comment_hook": "1 câu mồi comment TikTok tự nhiên"\n'
        "}\n"
        "```\n"
        "4. QUAN TRỌNG: KHÔNG chạy bất kỳ lệnh terminal nào (`run_command`). Bot Telegram đang tự theo dõi file JSON đó "
        "và sẽ trả kết quả ngay khi bạn ghi xong."
    )


def dispatch_showcase_script_to_antigravity(
    image_paths: list[Path | str],
    *,
    entry_id: str = "",
    character: str = "@male",
    style: str = "lookbook",
    duration_seconds: int = 8,
    extra_note: str = "",
    timeout: int = 20,
) -> dict[str, Any]:
    """Open an Antigravity conversation to write a 2-scene silent product showcase script from images."""
    from core import showcase

    out_file = output_file_for(entry_id)
    try:
        out_file.unlink(missing_ok=True)
    except OSError:
        pass
    title = f"Quảng cáo TikTok ({character}, {duration_seconds}s×2): {(extra_note or 'ảnh sản phẩm')[:36]}"
    conv_id = _post_create_conversation(
        title=title,
        prompt_text=build_showcase_script_prompt(
            image_paths,
            entry_id=entry_id,
            character=character,
            style=style,
            duration_seconds=duration_seconds,
            extra_note=extra_note,
        ),
        tags=["telegram-showcase", showcase.SHOWCASE_MODE, "automation"],
        timeout=timeout,
    )
    LOGGER.info("Đã đẩy yêu cầu quảng cáo sản phẩm (%s) sang Antigravity conversation %s.", character, conv_id)
    return {"ok": True, "conversation_id": conv_id, "title": title, "output_file": str(out_file)}


def generate_showcase_idea_with_antigravity(
    image_paths: list[Path | str],
    *,
    entry_id: str = "",
    character: str = "@male",
    style: str = "lookbook",
    duration_seconds: int = 8,
    extra_note: str = "",
    timeout_seconds: int = 300,
) -> dict[str, Any]:
    """Blocking: Antigravity inspects product images & writes 2-scene showcase JSON, normalized for Flow."""
    from core import showcase

    req_id = entry_id or f"ads_{int(time.time())}"
    res = dispatch_showcase_script_to_antigravity(
        image_paths,
        entry_id=req_id,
        character=character,
        style=style,
        duration_seconds=duration_seconds,
        extra_note=extra_note,
    )
    out_file = Path(str(res["output_file"]))
    deadline = time.monotonic() + max(30, int(timeout_seconds))
    while time.monotonic() < deadline:
        time.sleep(2.0)
        if not out_file.is_file() or out_file.stat().st_size == 0:
            continue
        try:
            raw_text = out_file.read_text(encoding="utf-8").strip()
            if not raw_text:
                continue
            parsed = json.loads(raw_text)
            if isinstance(parsed, list) and parsed and isinstance(parsed[0], dict):
                parsed = parsed[0]
            if not isinstance(parsed, dict):
                continue
            idea = showcase.build_showcase_idea_dict(
                parsed,
                image_paths=image_paths,
                character=character,
                style=style,
                duration_seconds=duration_seconds,
            )
        except Exception as exc:  # noqa: BLE001
            LOGGER.warning("File JSON quảng cáo từ Antigravity (%s) chưa hợp lệ: %s", out_file.name, exc)
            continue
        try:
            out_file.unlink(missing_ok=True)
        except OSError:
            pass
        return idea

    try:
        out_file.unlink(missing_ok=True)
    except OSError:
        pass
    raise AntigravityBridgeError(
        f"Quá {timeout_seconds // 60} phút chưa thấy Antigravity ghi kịch bản quảng cáo ({out_file.name})."
    )


# ---------------------------------------------------------------- Vibe coding via Telegram


def vibe_output_file_for(req_id: str) -> Path:
    safe_id = "".join(ch for ch in (req_id or "vibe") if ch.isalnum() or ch in {"-", "_"})[:24] or "vibe"
    return STORAGE_DIR / f"antigravity_vibe_{safe_id}.txt"


def consume_vibe_output_file(out_file: Path) -> str | None:
    """If Antigravity has written its text report at `out_file`, return it and remove the temp file."""
    if not out_file.is_file() or out_file.stat().st_size == 0:
        return None
    try:
        text = out_file.read_text(encoding="utf-8").strip()
    except OSError:
        return None
    if not text:
        return None
    try:
        out_file.unlink(missing_ok=True)
    except OSError:
        pass
    return text


def _project_file_index() -> str:
    """List key workspace files via Python so Antigravity can use read_file directly without run_command."""
    files: list[str] = []
    for pattern in ("*.py", "core/**/*.py", "scripts/*.py", "tests/*.py", "skills/**/*.md"):
        for path in sorted(ROOT_DIR.glob(pattern)):
            if path.is_file() and "__pycache__" not in path.parts:
                files.append(str(path.relative_to(ROOT_DIR)).replace("\\", "/"))
    return "\n".join(f"- {f}" for f in files[:120])


def build_vibe_code_prompt(instruction: str, req_id: str) -> str:
    """Build a prompt for Antigravity to edit/debug code in this repo and report back via file."""
    out_file = vibe_output_file_for(req_id)
    file_index = _project_file_index()
    return (
        f"Bạn đang nhận yêu cầu VIBE CODE TỪ TELEGRAM cho dự án tại `{ROOT_DIR}`.\n\n"
        f"YÊU CẦU CỦA CHỦ DỰ ÁN:\n{instruction.strip()}\n\n"
        f"DANH SÁCH FILE CHÍNH TRONG DỰ ÁN (dùng sẵn danh sách này với `read_file` / `edit_file` / `write_file`):\n"
        f"{file_index}\n\n"
        "HƯỚNG DẪN THỰC HIỆN:\n"
        "1. QUAN TRỌNG: Ưu tiên TUYỆT ĐỐI dùng `read_file`, `edit_file`, `write_file`. "
        "KHÔNG chạy `run_command` chỉ để liệt kê/tìm file (`Get-ChildItem`, `ls`, `rg`, `dir`) để tránh bật hộp thoại Allow trên IDE.\n"
        "2. Đọc đúng file liên quan, thực hiện yêu cầu sửa code / thêm tính năng / giải thích một cách chính xác.\n"
        "3. KHÔNG chạy lệnh gửi Telegram; sau khi hoàn tất hãy dùng `write_file` (Overwrite=true) ghi bản báo cáo "
        f"ngắn gọn bằng tiếng Việt (những file đã sửa, tóm tắt thay đổi, lưu ý nếu có) vào đúng file:\n"
        f"   `{out_file}`\n"
        "4. Bot Telegram đang tự động theo dõi file đó và sẽ gửi báo cáo về điện thoại của chủ dự án ngay khi bạn ghi xong."
    )


def dispatch_vibe_code_to_antigravity(
    instruction: str,
    req_id: str,
    model: str | None = None,
    timeout: int = 20,
) -> dict[str, Any]:
    """Create a local Antigravity conversation to execute a coding request from Telegram."""
    out_file = vibe_output_file_for(req_id)
    try:
        out_file.unlink(missing_ok=True)
    except OSError:
        pass

    prompt_text = build_vibe_code_prompt(instruction, req_id)
    first_line = next((ln.strip() for ln in instruction.splitlines() if ln.strip()), "Vibe code")
    conv_id = _post_create_conversation(
        title=f"Vibe code (Tele): {first_line[:45]}",
        prompt_text=prompt_text,
        tags=["telegram-vibecode", "automation"],
        model=model,
        timeout=timeout,
    )
    LOGGER.info("Đã đẩy yêu cầu vibe code '%s' sang Antigravity conversation %s.", first_line[:60], conv_id)
    return {"ok": True, "conversation_id": conv_id, "output_file": str(out_file)}


# ---------------------------------------------------------------- Remake imported video via Antigravity


def format_copyable_flow_prompts(idea: dict[str, Any]) -> list[str]:
    """Return copy-ready HTML messages (<pre> blocks) for each Scene so the user can 1-tap copy & paste into Flow."""
    import html as _html

    title = str(idea.get("title") or "Prompt Google Flow").strip()
    mode = str(idea.get("remake_mode") or "").strip().lower()
    mode_tag = (
        f"🧒 Thiếu nhi ({kids.baby_tag()})"
        if mode == kids.KIDS_MODE
        else REMAKE_MODE_LABELS[REMAKE_MODE_SILENT_MONKEY if mode == REMAKE_MODE_SILENT_MONKEY else REMAKE_MODE_DIALOGUE]
    )
    monkey_outfit = str(idea.get("monkey_outfit") or "").strip()
    messages: list[str] = []
    scenes = [s for s in (idea.get("scenes") or []) if isinstance(s, dict)]
    for idx, scene in enumerate(scenes, start=1):
        sc_title = str(scene.get("scene_title") or f"Scene {idx}").strip()
        duration = str(scene.get("duration") or "10s").strip()
        first_frame = str(scene.get("first_frame") or "").strip()
        prompt_text = str(scene.get("prompt") or "").strip()
        if not prompt_text:
            continue
        header = (
            f"📋 <b>Prompt dán vào Flow — { _html.escape(title) }</b>\n"
            f"{mode_tag} · <b>Scene {idx}/{len(scenes)}</b> ({_html.escape(sc_title)}, {_html.escape(duration)})"
            + (f"\nAsset: <code>{_html.escape(first_frame)}</code>" if first_frame else "")
            + (f"\n👕 Trang phục @khi: <i>{_html.escape(monkey_outfit[:180])}</i>" if monkey_outfit else "")
        )
        messages.append(f"{header}\n\n<pre>{_html.escape(prompt_text[:3400])}</pre>")
    return messages


REMAKE_SCENE_SECONDS = 10
REMAKE_MAX_SCENES = 6         # 60 s; longer videos are condensed into 6 scenes
REMAKE_DEFAULT_SCENES = 3     # length unknown (ffprobe failed)
REMAKE_SPILL_SECONDS = 2      # ≤ 2 s past a multiple of 10 s does not add a scene (22 s -> 2 scenes)


def video_seconds(video_path: Path) -> float:
    """Length of a video in seconds (ffprobe); 0 when it can't be read."""
    try:
        proc = subprocess.run(
            ["ffprobe", "-v", "error", "-show_entries", "format=duration", "-of", "default=nw=1:nk=1",
             str(video_path)],
            capture_output=True, text=True, timeout=30, check=False,
        )
        return max(0.0, float((proc.stdout or "").strip().splitlines()[0]))
    except (OSError, ValueError, IndexError, subprocess.SubprocessError):
        return 0.0


def remake_scene_count(seconds: float) -> int:
    """1 scene per 10 s of the original video: 8 s -> 1, 15 s -> 2, 22 s -> 2, 25 s -> 3, 90 s -> 6."""
    if seconds <= 0:
        return REMAKE_DEFAULT_SCENES
    count = math.ceil(max(seconds - REMAKE_SPILL_SECONDS, 0.1) / REMAKE_SCENE_SECONDS)
    return max(1, min(REMAKE_MAX_SCENES, count))


def remake_scene_plan(count: int) -> str:
    """How the beats spread over the scenes."""
    if count <= 1:
        return "1 cảnh duy nhất 10s: mở màn + cú lật hài gói gọn trong cùng cảnh"
    if count == 2:
        return "Cảnh 1 (Mở màn / Setup) → Cảnh 2 (Cú lật / Cao trào hài bùng nổ)"
    middle = (
        "Cảnh 2 (Leo thang / Sự cố)"
        if count == 3
        else f"Cảnh 2 → Cảnh {count - 1} (Leo thang dần / Sự cố chồng sự cố)"
    )
    return f"Cảnh 1 (Mở màn / Setup) → {middle} → Cảnh {count} (Cú lật / Cao trào hài bùng nổ)"


def _scene_count_rule(count: int, seconds: float) -> str:
    length = f"~{round(seconds)}s" if seconds > 0 else "không đọc được độ dài"
    return (
        f"   - **SỐ CẢNH: ĐÚNG {count} CẢNH × {REMAKE_SCENE_SECONDS}s** (video gốc {length}, "
        f"cứ {REMAKE_SCENE_SECONDS}s video gốc = 1 cảnh) — mảng `scenes` phải có ĐÚNG {count} phần tử, "
        "không thêm, không bớt, không tự tách 1 cảnh thành nhiều cảnh. Mỗi cảnh `\"duration\": \"10s\"`.\n"
        f"   - Nhịp: {remake_scene_plan(count)}.\n"
    )


def build_video_remake_prompt(
    video_path: Path,
    entry_id: str,
    transcript_text: str = "",
    remake_mode: str | None = None,
    scene_count: int | None = None,
    seconds: float | None = None,
) -> str:
    """Build a prompt for Antigravity to WATCH an imported reference video and output Flow-ready
    prompts via write_file (zero terminal commands). One 10 s scene per 10 s of the original video
    (scene_count; computed from the file when not given). Supports two modes:
      - dialogue_3scene: N scenes x 10s with @khi + @nguoi Vietnamese dialogue (active SKILL.md)
      - silent_monkey: solo @khi silent physical slapstick comedy (NO @nguoi, NO spoken dialogue)
    """
    from core import skill_store

    mode = (remake_mode or remake_video_mode()).strip().lower()
    out_file = output_file_for(entry_id)
    skill_path = skill_store.active_path()
    if seconds is None:
        seconds = video_seconds(video_path)
    count = scene_count or remake_scene_count(seconds)
    count_rule = _scene_count_rule(count, seconds)

    if mode == REMAKE_MODE_SILENT_MONKEY:
        return (
            f"Bạn là đạo diễn hài câm (silent physical slapstick comedy) cho dự án tại `{ROOT_DIR}`.\n\n"
            f"NHIỆM VỤ: XEM TRỰC TIẾP video gốc tại đường dẫn:\n"
            f"  `{video_path}`\n"
            "(Hãy dùng công cụ `read_file` mở thẳng file video đó để quan sát chi tiết từng nhịp hành động, "
            "bối cảnh, đạo cụ, góc máy, biểu cảm khuôn mặt và cú bẻ lái hài hước!)\n\n"
            "QUY TẮC TẠO KỊCH BẢN & PROMPT FLOW — CHẾ ĐỘ CHỈ KHỈ (@khi) KHÔNG LỜI:\n"
            "1. NHÂN VẬT DUY NHẤT & KHÓA TRANG PHỤC THEO NỘI DUNG VIDEO (`OUTFIT LOCK`):\n"
            "   - **CHỈ CÓ `@khi`** (1 con khỉ macaque trưởng thành tinh nghịch, lanh lẹ — **KHÔNG có `@nguoi`, KHÔNG có người nói chuyện**).\n"
            "   - Chọn **1 bộ trang phục + phụ kiện cho `@khi` PHÙ HỢP NHẤT VỚI NỘI DUNG & BỐI CẢNH VIDEO GỐC** "
            "(vd: nấu ăn/bếp → tạp dề + áo thun + mũ đầu bếp; tập gym → áo ba lỗ thể thao + quần short; "
            "văn phòng → áo sơ mi + cà vạt + quần tây; làm vườn/nông dân → áo bà ba/sơ mi + nón lá + quần ngắn; "
            "sửa xe/công trình → áo thợ + quần bảo hộ + mũ bảo hiểm; ở nhà/đời thường → áo thun + quần đùi đầy đủ che kín thân dưới).\n"
            "   - Mô tả chi tiết bộ trang phục đó bằng tiếng Anh trong trường `monkey_outfit` (rõ màu sắc, kiểu áo, kiểu quần, "
            "mũ/phụ kiện/dép nếu có) và **LẶP LẠI NGUYÊN VĂN dòng `OUTFIT LOCK (@khi): <y hệt monkey_outfit>` ở MỌI CẢNH** "
            "để `@khi` mặc đúng 1 bộ đồ nhất quán 100% từ Cảnh 1 tới Cảnh cuối, không bị Flow tự đổi áo/quần.\n"
            "2. **TUYỆT ĐỐI KHÔNG LỜI THOẠI (100% SILENT COMEDY):**\n"
            "   - KHÔNG có bất kỳ câu thoại, lời nói hay voiceover nào (`NO spoken dialogue, NO speech, NO voiceover, "
            "NO talking, NO lip-sync, NO subtitles, NO on-screen text, NO background music`).\n"
            "   - Toàn bộ tiếng cười đến từ **hành động hình thể (physical slapstick), đạo cụ, nhịp dừng bất ngờ (comedic timing) "
            "và biểu cảm mặt cực đại của `@khi`** (mắt mở to tò mò, nhếch mép tinh ranh, hoảng hốt hài hước, ngơ ngác, "
            "vỗ trán, hoặc cười ngoác miệng khoe răng sảng khoái).\n"
            "   - Âm thanh CHỈ gồm tiếng động thật ngoài đời (SFX tự nhiên: tiếng bước chân, tiếng vật dụng va chạm, "
            "tiếng gió/sân vườn, tiếng khỉ khịt mũi/cười rúc rích tự nhiên — KHÔNG lời nói).\n"
            "3. KỊCH BẢN GIỐNG Y CHANG VIDEO GỐC (BÁM SÁT 100%, KHÔNG TỰ CHẾ LỆCH):\n"
            "   - Tái hiện **GIỐNG Y CHANG kịch bản, trình tự diễn biến, từng hành động, đạo cụ, góc máy, vị trí và cú kết "
            "của video gốc** — chỉ thay nhân vật chính trong video gốc bằng `@khi` (mặc đúng bộ `OUTFIT LOCK`).\n"
            "   - **KHÔNG tự bịa tình tiết mới, KHÔNG đổi cốt truyện, KHÔNG đổi cú lật/cái kết, KHÔNG cắt bỏ hoặc tự thêm "
            "sự kiện không có trong video gốc**; giữ đúng từng nhịp hành động thật của bản gốc theo trình tự thời gian "
            "(chỉ phóng đại nhẹ biểu cảm khuôn mặt của `@khi` cho sinh động).\n"
            "   - Nếu video gốc có thêm nhân vật phụ/người ngồi cạnh bắt buộc cho tình huống (vd: khách ngồi bàn bên), "
            "giữ nguyên vai phụ im lặng đúng như video gốc nhưng KHÔNG gắn tag `@nguoi` và KHÔNG có lời thoại; "
            "nhân vật chính gắn tag duy nhất vẫn là `@khi`.\n"
            + count_rule +
            "4. KHUNG CẢNH (SET_LOCK) & ĐẠO CỤ KHỚP Y HỆT VIDEO GỐC:\n"
            "   - Thiết kế `SET_LOCK` tiếng Anh sáng rõ, chân thực, mô tả đúng bối cảnh, bố cục, ánh sáng và đạo cụ của video gốc "
            "(lặp lại y hệt `SET_LOCK`, `OUTFIT LOCK (@khi)` và mô tả ngoại hình `@khi` trong cả "
            f"{count} cảnh để ghép video không bị lệch mặt/đổi đồ).\n"
            "   - An toàn 100% chính sách Google Flow (không bạo lực, không đau đớn thật, không máu me, thân thiện mọi lứa tuổi).\n"
            f"5. CHỈ dùng công cụ `write_file` (Overwrite=true) ghi JSON hợp lệ vào đúng đường dẫn `{out_file}` theo cấu trúc:\n"
            '   {\n'
            '     "title": "<tên video ngắn, cực hút>",\n'
            '     "remake_mode": "silent_monkey",\n'
            '     "setting": "<bối cảnh SET_LOCK khớp video gốc>",\n'
            '     "monkey_outfit": "<English: exact outfit & accessories @khi wears consistently in EVERY scene, matched to video theme>",\n'
            '     "hook_summary": "<hành động gây chú ý ngay 2 giây đầu>",\n'
            '     "twist_summary": "<cú lật hài không lời ở cuối>",\n'
            '     "caption": "<caption Facebook/TikTok hài hước + emoji>",\n'
            '     "hashtags": "#haihuoc #reelsfb #khibietnoi #monkeycomedy #funny",\n'
            '     "engagement_prompt": "<câu mồi comment>",\n'
            '     "viral_score": 9.0,\n'
            '     "youtube_title": "<tiêu đề YouTube Shorts <= 90 ký tự #Shorts>",\n'
            '     "scenes": [\n'
            '       {\n'
            '         "scene_title": "Cảnh 1 — SETUP",\n'
            '         "duration": "10s",\n'
            '         "first_frame": "@khi",\n'
            '         "lines": [],\n'
            '         "dialogue": "",\n'
            '         "type": "dialogue",\n'
            '         "prompt": "<Prompt Google Flow / Veo tiếng Anh đầy đủ: OUTFIT LOCK (@khi), Vertical 9:16, SET_LOCK, SOLO CHARACTER LOCK (@khi wearing exact same outfit), TIMING & PHYSICAL SLAPSTICK ACTION, AUDIO RULES (strictly no speech/no dialogue/no music, realistic SFX only), NEGATIVE PROMPT>"\n'
            '       }\n'
            '     ]\n'
            '   }\n'
            "6. QUAN TRỌNG: KHÔNG chạy bất kỳ lệnh terminal nào (`run_command`). Bot Telegram đang tự theo dõi file JSON đó "
            "và sẽ gửi ngay từng prompt copy-paste + nút tạo video Flow lên Telegram."
        )

    transcript_block = (
        f"\nLời thoại bóc tự động từ video gốc (tham khảo thêm khi xem):\n{transcript_text.strip()[:2500]}\n"
        if (transcript_text or "").strip()
        else ""
    )

    return (
        f"Bạn là đạo diễn hài viral cho dự án tại `{ROOT_DIR}`.\n\n"
        f"NHIỆM VỤ: XEM TRỰC TIẾP video gốc của người khác tại đường dẫn:\n"
        f"  `{video_path}`\n"
        f"(Hãy dùng công cụ `read_file` mở thẳng file video đó để xem hình ảnh, bối cảnh, đạo cụ, nhịp hài và biểu cảm!)"
        f"{transcript_block}\n"
        "QUY TẮC REMAKE & NÂNG CẤP KỊCH BẢN:\n"
        f"1. Đọc kỹ file `{skill_path}` và tuân thủ đầy đủ khóa nhân vật (`@khi` bên TRÁI, `@nguoi` bên PHẢI), "
        "cấu trúc cảnh 10s/cảnh, mốc giây thoại, âm sắc giọng cao lanh lảnh của `@khi`, nụ cười bùng nổ ở cuối, "
        "an toàn chính sách Google Flow (không bạo lực/nhạy cảm) và không nhạc nền. "
        "RIÊNG số cảnh thì theo quy tắc dưới đây (bỏ qua số cảnh mặc định trong SKILL.md):\n"
        + count_rule +
        "2. BÁM SÁT & NÂNG CẤP HÀI CỰC ĐẠI:\n"
        "   - Nếu video gốc đã rất buồn cười: giữ nguyên cái duyên, nhịp miếng hài và tình huống cốt lõi, chuyển sang "
        "bộ đôi `@khi` và `@nguoi`.\n"
        "   - Nếu thấy chỗ nào còn nhạt hoặc chưa đủ bùng nổ: **TỰ DO CHỈNH SỬA, NÂNG CẤP LỜI THOẠI, CÚ BẺ LÁI VÀ BIỂU CẢM "
        "ĐỂ HÀI NHẤT CÓ THỂ — CƯỜI ĐAU BỤNG LUÔN, CHỈ CÓ HAY HƠN THÔI VÀ LINH HOẠT LÊN!**\n"
        "   - Không chép y hệt tên kênh/tên người thật trong video gốc.\n"
        "3. KHUNG CẢNH (SET_LOCK) & KHÓA TRANG PHỤC (`OUTFIT LOCK`) PHÙ HỢP VIDEO GỐC:\n"
        "   - Quan sát bối cảnh thực tế trong video gốc (vd: chợ, quán ăn, tiệm sửa xe, sân nhà, phòng khách, quán cà phê, "
        "công sở, đường làng, phòng gym, đám cưới...) và đạo cụ trong video gốc.\n"
        "   - Thiết kế `SET_LOCK` tiếng Anh sáng rõ, tự nhiên, mang đúng không khí & đạo cụ liên quan mật thiết tới video gốc "
        "(KHÔNG ép cứng về sân nhà nếu video gốc ở bối cảnh khác).\n"
        "   - Chọn **1 bộ trang phục cho `@khi` phù hợp nhất với nội dung/bối cảnh video** (ghi rõ tiếng Anh vào `monkey_outfit`, "
        "luôn che kín thân trên & thân dưới) và **LẶP LẠI NGUYÊN VĂN dòng `OUTFIT LOCK (@khi): <y hệt monkey_outfit>` ở MỌI CẢNH** "
        f"để `@khi` mặc đúng 1 bộ đồ nhất quán xuyên suốt cả {count} cảnh.\n"
        f"4. CHỈ dùng công cụ `write_file` (Overwrite=true) ghi JSON hợp lệ vào đúng đường dẫn `{out_file}` theo cấu trúc:\n"
        '   {\n'
        '     "title": "<tên video ngắn, cực hút, gây tò mò>",\n'
        '     "remake_mode": "dialogue_3scene",\n'
        '     "setting": "<bối cảnh SET_LOCK liên quan trực tiếp tới video gốc>",\n'
        '     "monkey_outfit": "<English: exact outfit & accessories @khi wears consistently in EVERY scene, matched to video theme>",\n'
        '     "hook_summary": "<hook>",\n'
        '     "twist_summary": "<cú chốt lật cực mặn>",\n'
        '     "viral_quote": "<câu chốt đắt nhất khiến người xem cười đau bụng>",\n'
        '     "caption": "<caption Facebook hài hước + emoji>",\n'
        '     "hashtags": "#haihuoc #reelsfb #khibietnoi #chuyendoithuong",\n'
        '     "engagement_prompt": "<câu mồi comment kích tranh luận>",\n'
        '     "viral_score": 9.0,\n'
        '     "youtube_title": "<tiêu đề YouTube Shorts <= 90 ký tự #Shorts>",\n'
        '     "scenes": [\n'
        '       {\n'
        '         "scene_title": "Cảnh 1 — HOOK",\n'
        '         "duration": "10s",\n'
        '         "lines": [\n'
        '           {"speaker": "@nguoi", "text": "<thoại <= 15 chữ>"},\n'
        '           {"speaker": "@khi", "text": "<thoại <= 15 chữ>"}\n'
        '         ],\n'
        '         "type": "dialogue",\n'
        '         "prompt": "<Prompt Veo/Flow tiếng Anh đầy đủ theo SKILL.md, có OUTFIT LOCK (@khi) nhất quán & khung cảnh khớp video gốc>"\n'
        '       }\n'
        '     ]\n'
        '   }\n'
        "5. QUAN TRỌNG: KHÔNG chạy bất kỳ lệnh terminal nào (`run_command`). Bot Telegram đang tự động theo dõi file JSON đó "
        "và sẽ gửi bản nháp kịch bản + nút tạo video Flow lên Telegram ngay sau khi bạn ghi xong file."
    )


def dispatch_video_remake_to_antigravity(
    video_path: Path,
    entry_id: str,
    transcript_text: str = "",
    model: str | None = None,
    timeout: int = 20,
    remake_mode: str | None = None,
) -> dict[str, Any]:
    """Create a local Antigravity conversation to watch `video_path` and write Flow prompts."""
    cfg = load_bridge_config()
    if not cfg["ls_address"] or not cfg["csrf_token"]:
        raise AntigravityBridgeError(
            "Chưa có thông tin kết nối Antigravity (storage/antigravity_bridge.json). "
            "Hãy mở Antigravity IDE trên máy chủ và chạy scripts/save_antigravity_bridge.py từ phiên Antigravity."
        )

    resolved_video = Path(video_path).resolve()
    resolved_mode = (remake_mode or remake_video_mode()).strip().lower()
    out_file = output_file_for(entry_id)
    try:
        out_file.unlink(missing_ok=True)
    except OSError:
        pass

    seconds = video_seconds(resolved_video)
    scene_count = remake_scene_count(seconds)
    prompt_text = build_video_remake_prompt(
        resolved_video, entry_id, transcript_text=transcript_text, remake_mode=resolved_mode,
        scene_count=scene_count, seconds=seconds,
    )
    prefix = "Remake khỉ không lời" if resolved_mode == REMAKE_MODE_SILENT_MONKEY else "Remake video hài"
    body: dict[str, Any] = {
        "title": f"{prefix}: {resolved_video.stem[:40]}",
        "model": (model or cfg["model"] or "flash").strip(),
        "tags": ["telegram-remake", resolved_mode, "automation"],
        "prompt": [{"text": prompt_text}],
    }
    if cfg["project_id"]:
        body["projectId"] = cfg["project_id"]

    url = f"http://{cfg['ls_address']}/product.v1.ConversationService/CreateConversation"
    headers = {
        "Content-Type": "application/json",
        "Connect-Protocol-Version": "1",
        "x-antigravity-csrf-token": cfg["csrf_token"],
    }
    try:
        resp = requests.post(url, json=body, headers=headers, timeout=timeout)
    except requests.RequestException as exc:
        raise AntigravityBridgeError(
            f"Không kết nối được tới Antigravity cục bộ ({cfg['ls_address']}): {exc}"
        ) from exc

    if resp.status_code != 200:
        raise AntigravityBridgeError(
            f"Antigravity từ chối yêu cầu (HTTP {resp.status_code}): {resp.text[:200]}"
        )
    data = resp.json() if resp.content else {}
    conv = data.get("conversation") if isinstance(data, dict) else {}
    conv_id = str((conv or {}).get("id") or "")
    LOGGER.info("Đã đẩy video '%s' sang Antigravity remake conversation %s.", resolved_video.name, conv_id)
    return {
        "ok": True, "conversation_id": conv_id, "output_file": str(out_file),
        "scene_count": scene_count, "video_seconds": seconds,
    }


# ---------------------------------------------------------------- Flow policy prompt rewrite via Antigravity


def policy_rewrite_output_file_for(req_id: str) -> Path:
    safe_id = "".join(ch for ch in (req_id or "pol") if ch.isalnum() or ch in {"-", "_"})[:24] or "pol"
    return STORAGE_DIR / f"antigravity_policy_{safe_id}.txt"


def rewrite_policy_safe_prompt_with_antigravity(
    prompt: str,
    attempt: int = 1,
    timeout_seconds: int = 90,
    http_timeout: int = 20,
) -> str:
    """Use local Antigravity (0 Gemini API key) to rewrite a Flow prompt flagged for policy violation."""
    import uuid

    cfg = load_bridge_config()
    if not cfg["ls_address"] or not cfg["csrf_token"]:
        raise AntigravityBridgeError("Chưa cấu hình Antigravity bridge.")

    req_id = f"{attempt}_{uuid.uuid4().hex[:8]}"
    out_file = policy_rewrite_output_file_for(req_id)
    try:
        out_file.unlink(missing_ok=True)
    except OSError:
        pass

    is_showcase_prompt = any(t in (prompt or "").lower() for t in ("@male", "@female", "lookbook"))
    if is_showcase_prompt:
        instruction = (
            "Google Flow vừa báo lỗi / từ chối lượt tạo video quảng cáo sản phẩm (ví dụ lỗi 'ảnh hưởng tới người nổi tiếng' / chính sách) với prompt dưới đây.\n"
            f"Đây là lần sửa an toàn #{attempt}. Hãy viết lại prompt theo đúng mẫu đã chạy qua Veo 100%:\n"
            "- GIỮ NGUYÊN tag nhân vật (`@male` hoặc `@female`) và màu sắc/kiểu dáng chính của trang phục từ ảnh sản phẩm.\n"
            "- TUYỆT ĐỐI XÓA tên thương hiệu/logo, từ `model`/`fashion model`/`celebrity`/`person in the photo`, mô tả khuôn mặt, từ vùng miền/sắc tộc hoặc từ `NO` viết hoa.\n"
            "- Dùng đúng khung gọn 45–70 từ tiếng Anh: `Vertical 9:16 fashion lookbook shot in a bright outdoor courtyard with stone pavement and green plants, keeping the exact same @male/@female and the <garment> from the uploaded product images. [0s-4s]: ... [4s-8s]: ... Clean image, no text, no watermarks.`\n"
            "- Nếu prompt gốc có thoại hoặc lồng tiếng (voiceover), BẮT BUỘC giữ nguyên tiếng Việt tự nhiên và có câu `Vietnamese language audio only, strictly no English speech`; nếu là bản im lặng thì giữ `natural ambient sound only, no spoken English`.\n"
        )
    else:
        instruction = (
            "Google Flow vừa từ chối prompt tạo video dưới đây với lỗi:\n"
            "'Lượt tạo này có thể vi phạm các chính sách của chúng tôi. Vui lòng thử một câu lệnh khác.'\n"
            f"Đây là lần sửa an toàn #{attempt}. Hãy viết lại prompt để VƯỢT QUA BỘ LỌC AN TOÀN GOOGLE FLOW 100%:\n"
            "- GIỮ NGUYÊN toàn bộ tag nhân vật (`@khi` bên TRÁI, `@nguoi` bên PHẢI, `@Voice_Khi`, `@Voice_Nguoi`), "
            "trang phục, bối cảnh, định dạng Veo/Flow và tinh thần hài hước tiếng Việt.\n"
            "- XÓA hoặc LÀM MỀM mọi từ/hành động có thể bị filter hiểu nhầm là xung đột/bạo lực/nhạy cảm: "
            "cãi nhau/arguing/fighting/anger/scolding/furious, chỉ tay gay gắt, tiền mặt/lừa đảo/nợ nần, "
            "vũ khí/cầm cờ-lê giơ cao, chửi bới/xúc phạm, động vật khó chịu... Chuyển thành không khí hài hước, "
            "vui vẻ, thân thiện cho mọi lứa tuổi.\n"
            "- Nếu câu thoại tiếng Việt có từ hơi gắt, làm mềm nhẹ mà vẫn giữ nguyên miếng hài.\n"
        )
    instruction += (
        f"- CHỈ dùng công cụ `write_file` (Overwrite=true) ghi DUY NHẤT nội dung prompt đã sửa (không markdown ```, "
        f"không giải thích) vào đúng file:\n  `{out_file}`\n"
        "- KHÔNG chạy bất kỳ lệnh terminal nào (`run_command`).\n\n"
        f"PROMPT GỐC BỊ TỪ CHỐI:\n{prompt}"
    )
    body: dict[str, Any] = {
        "title": f"Sửa prompt Flow vi phạm (lần {attempt})",
        "model": cfg["model"] or "flash",
        "tags": ["telegram-policy-fix", "automation"],
        "prompt": [{"text": instruction}],
    }
    if cfg["project_id"]:
        body["projectId"] = cfg["project_id"]

    url = f"http://{cfg['ls_address']}/product.v1.ConversationService/CreateConversation"
    headers = {
        "Content-Type": "application/json",
        "Connect-Protocol-Version": "1",
        "x-antigravity-csrf-token": cfg["csrf_token"],
    }
    try:
        resp = requests.post(url, json=body, headers=headers, timeout=http_timeout)
    except requests.RequestException as exc:
        raise AntigravityBridgeError(f"Không gọi được Antigravity sửa prompt: {exc}") from exc
    if resp.status_code != 200:
        raise AntigravityBridgeError(f"Antigravity trả HTTP {resp.status_code}: {resp.text[:200]}")

    deadline = time.monotonic() + max(10, timeout_seconds)
    while time.monotonic() < deadline:
        text = consume_vibe_output_file(out_file)
        if text:
            return text
        time.sleep(1.5)
    raise AntigravityBridgeError(f"Hết {timeout_seconds}s chờ Antigravity sửa prompt vi phạm chính sách.")


# ---------------------------------------------------------------- Funniest moment & meme picking via Antigravity


def meme_output_file_for(req_id: str = "") -> Path:
    safe_id = "".join(ch for ch in (req_id or "meme") if ch.isalnum() or ch in {"-", "_"})[:24] or "meme"
    return STORAGE_DIR / f"antigravity_meme_{safe_id}.json"


def build_antigravity_meme_prompt(
    video_path: Path,
    duration: float,
    script_text: str,
    memes: list[dict[str, Any]],
    out_file: Path,
    pauses_list: list[tuple[float, float]] | None = None,
) -> str:
    """Build a file-only instruction for Antigravity to watch the logo-free video and pick where to splice a meme."""
    meme_lines = "\n".join(
        f'- id "{m["id"]}": {m["name"]} ({float(m.get("duration") or 0):.1f}s)'
        for m in memes
    )
    pick_block = (
        "\n3. Đồng thời chọn 1 meme phản ứng HỢP NHẤT với khoảnh khắc đó (theo tên/mô tả) trong danh sách:\n"
        f"{meme_lines}\n"
        if memes
        else ""
    )
    pause_items = [
        f"{start:.2f}s–{min(end, duration):.2f}s"
        for start, end in (pauses_list or [])
        if start > 0.3
    ]
    pause_block = (
        "\nCác khoảng ngắt nghỉ âm thanh trong video (ưu tiên chọn mốc ngay đầu một khoảng nghỉ để không cắt ngang lời): "
        + ", ".join(pause_items[:20])
        + "\n"
        if pause_items
        else ""
    )
    example_id = memes[0]["id"] if memes else ""
    return (
        f"Bạn là biên tập viên video hài ngắn tiếng Việt cho dự án tại `{ROOT_DIR}`.\n"
        f"1. Dùng `read_file` để XEM và NGHE trực tiếp video (đã xóa logo) tại `{video_path}` "
        f"(thời lượng {duration:.1f} giây), đồng thời đối chiếu kịch bản ở dưới.\n"
        "2. Tìm KHOẢNH KHẮC MẮC CƯỜI NHẤT — câu thoại / cú bẻ lái / phản ứng khiến người xem cười to nhất. "
        f"Chọn mốc thời gian `seconds` (số thực từ 0.5 đến {duration:.1f}) NGAY SAU KHI câu thoại hoặc hành động đó "
        "kết thúc (không cắt ngang giữa câu nói) để chèn clip meme phản ứng.\n"
        f"{pause_block}"
        f"{pick_block}"
        f"4. CHỈ dùng `write_file` (Overwrite=true) ghi duy nhất 1 JSON object hợp lệ vào `{out_file}`:\n"
        f'   {{"seconds": 12.4, "meme_id": "{example_id}", "reason": "<lý do ngắn gọn tiếng Việt>"}}\n'
        "5. QUAN TRỌNG: KHÔNG chạy bất kỳ lệnh terminal nào (`run_command`).\n\n"
        f"Kịch bản:\n{script_text}"
    )


def find_funniest_moment_with_antigravity(
    video: Path,
    duration: float,
    idea: dict[str, Any] | None,
    memes: list[dict[str, Any]],
    script_text: str = "",
    timeout_seconds: int = 180,
    pauses_list: list[tuple[float, float]] | None = None,
) -> dict[str, Any]:
    """Ask local Antigravity to watch the logo-free video and return {seconds, meme_id, reason}."""
    import re
    import shutil
    import uuid
    from core.meme_library import GEMINI_VIDEO_LIMIT, _analysis_copy, _script_text

    video = Path(video)
    req_id = uuid.uuid4().hex[:10]
    out_file = meme_output_file_for(req_id)
    try:
        out_file.unlink(missing_ok=True)
    except OSError:
        pass

    temp_clip: Path | None = None
    clip_for_ag = video.resolve()
    try:
        if video.stat().st_size > GEMINI_VIDEO_LIMIT // 3:
            STORAGE_DIR.mkdir(parents=True, exist_ok=True)
            proxy_dir = STORAGE_DIR / f"_ag_meme_{req_id}"
            proxy_dir.mkdir(parents=True, exist_ok=True)
            clip = _analysis_copy(video, proxy_dir)
            if clip is not None and clip != video:
                temp_clip = proxy_dir
                clip_for_ag = clip.resolve()
            elif proxy_dir.exists():
                shutil.rmtree(proxy_dir, ignore_errors=True)
    except OSError:
        pass

    resolved_script = script_text or _script_text(idea)
    prompt_text = build_antigravity_meme_prompt(
        clip_for_ag, duration, resolved_script, memes, out_file, pauses_list=pauses_list
    )
    title = f"Chọn đoạn ghép meme: {str((idea or {}).get('title') or video.stem)[:40]}"
    try:
        conv_id = _post_create_conversation(
            title=title,
            prompt_text=prompt_text,
            tags=["telegram-meme", "automation"],
            timeout=20,
        )
        LOGGER.info("Đã gửi video %s sang Antigravity (%s) để tìm đoạn mắc cười & ghép meme.", video.name, conv_id)

        try:
            env_timeout = int(os.getenv("ANTIGRAVITY_MEME_TIMEOUT_SECONDS", str(timeout_seconds)))
        except ValueError:
            env_timeout = timeout_seconds
        deadline = time.monotonic() + max(30, env_timeout)
        while time.monotonic() < deadline:
            time.sleep(2.0)
            if not out_file.is_file() or out_file.stat().st_size == 0:
                continue
            try:
                raw_text = out_file.read_text(encoding="utf-8").strip()
                raw_text = re.sub(r"^```[a-zA-Z]*\s*|\s*```$", "", raw_text).strip()
                data = json.loads(raw_text)
            except (OSError, ValueError):
                continue
            if not isinstance(data, dict):
                continue
            try:
                seconds = float(data.get("seconds"))
            except (TypeError, ValueError):
                continue
            meme_id = str(data.get("meme_id") or "").strip().strip('"') or None
            reason = str(data.get("reason") or "")[:300]
            return {"seconds": seconds, "meme_id": meme_id, "reason": reason, "source": "antigravity"}
        raise AntigravityBridgeError(
            f"Quá thời gian chờ Antigravity chọn đoạn ghép meme ({out_file.name})."
        )
    finally:
        try:
            out_file.unlink(missing_ok=True)
        except OSError:
            pass
        if temp_clip is not None and temp_clip.exists():
            shutil.rmtree(temp_clip, ignore_errors=True)
