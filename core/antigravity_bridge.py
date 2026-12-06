"""Bridge between Telegram bot and local Antigravity ConversationService (0 Gemini API key).

When SCRIPT_WRITER is set to "antigravity" (toggleable in Telegram /y), approving a scanned
idea dispatches a new local Antigravity conversation via Connect HTTP+JSON
(`POST http://<ANTIGRAVITY_LS_ADDRESS>/product.v1.ConversationService/CreateConversation`).
Antigravity reads `video-hai-two-shot-creator/SKILL.md`, writes the 3-scene comedy script,
and runs `scripts/push_script_to_telegram.py` to send the draft back to Telegram for Flow.
"""
from __future__ import annotations

import json
import logging
import os
import time
from pathlib import Path
from typing import Any

import requests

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


def output_file_for(entry_id: str = "") -> Path:
    safe_id = "".join(ch for ch in (entry_id or "req") if ch.isalnum() or ch in {"-", "_"})[:24] or "req"
    return STORAGE_DIR / f"antigravity_out_{safe_id}.json"


def normalize_antigravity_ideas(raw: Any) -> list[dict[str, Any]]:
    """Normalize script JSON written by Antigravity into Flow-ready idea dicts."""
    from core.gemini.idea_generator import (
        SKILL_SCENE_SECONDS,
        _clean_scene_prompt,
        _normalize_social_posts,
        _opt_setting,
        apply_dialogue_block,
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


def build_antigravity_script_prompt(
    idea_text: str,
    entry_id: str = "",
    source_title: str = "",
    source_url: str = "",
) -> str:
    """Build a file-only instruction for Antigravity (NO terminal command needed → zero permission popups)."""
    from core import skill_store

    out_file = output_file_for(entry_id)
    skill_path = skill_store.active_path()
    source_note = ""
    if source_title or source_url:
        source_note = f"\nNguồn tham khảo (chỉ lấy tình huống, KHÔNG chép thoại gốc): {source_title} {source_url}".strip()

    return (
        f"Bạn là biên kịch hài cho dự án tại `{ROOT_DIR}`.\n"
        f"1. Đọc kỹ file `{skill_path}` và tuân thủ 100% mọi quy tắc (2 nhân vật `@khi` bên TRÁI, `@nguoi` bên PHẢI, "
        "3 cảnh × 10 giây, câu chốt vô lý-mà-đúng, không từ bạo lực/nhạy cảm để qua filter Google Flow & bật kiếm tiền).\n"
        f"2. Viết ĐÚNG 1 kịch bản 3 cảnh hoàn chỉnh cho tình huống sau:\n"
        f"   TÌNH HUỐNG: {idea_text}{source_note}\n"
        f"3. CHỈ dùng công cụ ghi file (`write_file`, Overwrite=true) để lưu kết quả JSON hợp lệ vào đúng đường dẫn `{out_file}` với cấu trúc:\n"
        '   {\n'
        '     "title": "<tên video ngắn, gây tò mò>",\n'
        '     "setting": "<bối cảnh SET_LOCK>",\n'
        '     "hook_summary": "<hook>",\n'
        '     "twist_summary": "<cú chốt lật>",\n'
        '     "viral_quote": "<câu chốt đắt nhất>",\n'
        '     "caption": "<caption Facebook hài hước + emoji>",\n'
        '     "hashtags": "#haihuoc #reelsfb #khibietnoi #chuyendoithuong",\n'
        '     "engagement_prompt": "<câu mồi comment>",\n'
        '     "viral_score": 8.5,\n'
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
        '         "prompt": "<Prompt Veo/Flow tiếng Anh đầy đủ theo SKILL.md>"\n'
        '       }\n'
        '     ]\n'
        '   }\n'
        "4. QUAN TRỌNG: KHÔNG chạy bất kỳ lệnh terminal nào (`run_command`). Bot Telegram đang tự động theo dõi file JSON đó "
        "và sẽ gửi kịch bản lên Telegram ngay sau khi bạn ghi xong file."
    )


def dispatch_script_to_antigravity(
    idea_text: str,
    entry_id: str = "",
    source_title: str = "",
    source_url: str = "",
    timeout: int = 20,
) -> dict[str, Any]:
    """Create a local Antigravity conversation that writes the script and pushes it to Telegram."""
    cfg = load_bridge_config()
    if not cfg["ls_address"] or not cfg["csrf_token"]:
        raise AntigravityBridgeError(
            "Chưa có thông tin kết nối Antigravity (storage/antigravity_bridge.json). "
            "Hãy mở Antigravity IDE trên máy này và nhờ Antigravity cập nhật lại bridge."
        )

    prompt_text = build_antigravity_script_prompt(
        idea_text=idea_text,
        entry_id=entry_id,
        source_title=source_title,
        source_url=source_url,
    )
    body: dict[str, Any] = {
        "title": f"Viết kịch bản hài: {(idea_text or source_title)[:45]}",
        "model": cfg["model"],
        "tags": ["telegram-script", "automation"],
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
            f"Không kết nối được tới Antigravity cục bộ ({cfg['ls_address']}). "
            f"Kiểm tra xem Antigravity IDE có đang mở trên máy này không ({exc})."
        ) from exc

    if resp.status_code != 200:
        raise AntigravityBridgeError(
            f"Antigravity từ chối yêu cầu (HTTP {resp.status_code}): {resp.text[:200]}"
        )
    data = resp.json() if resp.content else {}
    conv = data.get("conversation") if isinstance(data, dict) else {}
    conv_id = str((conv or {}).get("id") or "")
    out_file = output_file_for(entry_id)
    try:
        out_file.unlink(missing_ok=True)
    except OSError:
        pass
    LOGGER.info("Đã đẩy ý tưởng '%s' sang Antigravity conversation %s.", idea_text[:60], conv_id)
    return {"ok": True, "conversation_id": conv_id, "title": body["title"], "output_file": str(out_file)}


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
    for pattern in ("*.py", "core/**/*.py", "scripts/*.py", "tests/*.py", "video-hai-two-shot-creator/*.md"):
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
    cfg = load_bridge_config()
    if not cfg["ls_address"] or not cfg["csrf_token"]:
        raise AntigravityBridgeError(
            "Chưa có thông tin kết nối Antigravity (storage/antigravity_bridge.json). "
            "Hãy mở Antigravity IDE trên máy chủ và chạy scripts/save_antigravity_bridge.py từ phiên Antigravity."
        )

    out_file = vibe_output_file_for(req_id)
    try:
        out_file.unlink(missing_ok=True)
    except OSError:
        pass

    prompt_text = build_vibe_code_prompt(instruction, req_id)
    first_line = next((ln.strip() for ln in instruction.splitlines() if ln.strip()), "Vibe code")
    body: dict[str, Any] = {
        "title": f"Vibe code (Tele): {first_line[:45]}",
        "model": (model or cfg["model"] or "flash").strip(),
        "tags": ["telegram-vibecode", "automation"],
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
    LOGGER.info("Đã đẩy yêu cầu vibe code '%s' sang Antigravity conversation %s.", first_line[:60], conv_id)
    return {"ok": True, "conversation_id": conv_id, "output_file": str(out_file)}
