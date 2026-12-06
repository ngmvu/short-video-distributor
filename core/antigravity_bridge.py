"""Bridge between Telegram bot and local Antigravity ConversationService (0 Gemini API key).

When SCRIPT_WRITER is set to "antigravity" (toggleable in Telegram /y), approving a scanned
idea dispatches a new local Antigravity conversation via Connect HTTP+JSON
(`POST http://<ANTIGRAVITY_LS_ADDRESS>/product.v1.ConversationService/CreateConversation`).
Antigravity reads `video-hai-two-shot-creator/SKILL.md`, writes the 3-scene comedy script,
and runs `scripts/push_script_to_telegram.py` to send the draft back to Telegram for Flow.
"""
from __future__ import annotations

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


def build_antigravity_script_prompt(
    idea_text: str,
    entry_id: str = "",
    source_title: str = "",
    source_url: str = "",
) -> str:
    """Build the self-contained instruction for Antigravity to write a SKILL script and push it to Telegram."""
    from core import skill_store

    safe_id = "".join(ch for ch in (entry_id or "req") if ch.isalnum() or ch in {"-", "_"})[:24] or "req"
    out_file = STORAGE_DIR / f"antigravity_out_{safe_id}.json"
    skill_path = skill_store.active_path()
    push_script = ROOT_DIR / "scripts" / "push_script_to_telegram.py"
    source_note = ""
    if source_title or source_url:
        source_note = f"\nNguồn tham khảo (chỉ lấy tình huống, KHÔNG chép thoại gốc): {source_title} {source_url}".strip()

    return (
        f"Bạn là biên kịch hài cho dự án tại `{ROOT_DIR}`.\n"
        f"1. Đọc kỹ file `{skill_path}` và tuân thủ 100% mọi quy tắc (2 nhân vật `@khi` bên TRÁI, `@nguoi` bên PHẢI, "
        "3 cảnh × 10 giây, câu chốt vô lý-mà-đúng, không từ bạo lực/nhạy cảm để qua filter Google Flow & bật kiếm tiền).\n"
        f"2. Viết ĐÚNG 1 kịch bản 3 cảnh hoàn chỉnh cho tình huống sau:\n"
        f"   TÌNH HUỐNG: {idea_text}{source_note}\n"
        f"3. Ghi kết quả JSON (object hoặc list 1 object) vào file `{out_file}` với đúng cấu trúc:\n"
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
        f"4. Chạy ngay lệnh sau để gửi kịch bản vừa viết thẳng lên Telegram cho người dùng bấm tạo video Flow:\n"
        f'   `"{ROOT_DIR / ".venv" / "Scripts" / "python.exe"}" "{push_script}" "{out_file}"`\n'
        "5. Thực hiện luôn không cần hỏi lại người dùng."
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
    LOGGER.info("Đã đẩy ý tưởng '%s' sang Antigravity conversation %s.", idea_text[:60], conv_id)
    return {"ok": True, "conversation_id": conv_id, "title": body["title"]}
