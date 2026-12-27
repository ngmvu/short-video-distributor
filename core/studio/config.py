"""Cấu hình riêng cho FB Clip Studio lưu tại storage/studio_config.json.
File .env chỉ giữ các API Key bí mật (ELEVENLABS_API_KEY, GEMINI_API_KEY, OPENAI_API_KEY...)."""
from __future__ import annotations

import json
import os
import threading
from pathlib import Path
from typing import Any

from core.config import STORAGE_DIR

STUDIO_CONFIG_FILE = STORAGE_DIR / "studio_config.json"
_LOCK = threading.Lock()

DEFAULT_STUDIO_CONFIG: dict[str, Any] = {
    "whisper_model": "small",
    "whisper_device": "auto",  # auto | cpu | cuda
    "duration_preset": "60-90",  # 60-90 | 180-300
    "enable_translate": True,
    "aspect_ratio": "9:16",  # 9:16 | original | 1:1 | 16:9
    "sub_style": "fb_bold_outline",
    "burn_subtitles": True,
    "enable_tts": True,
    "tts_engine": "edge_tts",  # edge_tts | elevenlabs_api | elevenlabs_mcp | auto
    "tts_voice": "vi-VN-HoaiMyNeural",
    "elevenlabs_voice_id": "pNInz6obpgDQGcFmaJgB",
    "elevenlabs_model_id": "eleven_multilingual_v2",
    "openai_base_url": "https://api.openai.com/v1",
    "openai_model": "gpt-4o-mini",
    "cookie_browser": "",
    "default_cookies_file": "",
}


def load_studio_config() -> dict[str, Any]:
    """Đọc cấu hình từ storage/studio_config.json, tự tạo file mặc định nếu chưa có."""
    cfg = dict(DEFAULT_STUDIO_CONFIG)
    with _LOCK:
        if STUDIO_CONFIG_FILE.is_file():
            try:
                raw = json.loads(STUDIO_CONFIG_FILE.read_text(encoding="utf-8"))
                if isinstance(raw, dict):
                    for k in DEFAULT_STUDIO_CONFIG:
                        if k in raw and raw[k] is not None:
                            cfg[k] = raw[k]
            except Exception:
                pass
        else:
            # Nếu máy có biến cũ trong .env thì lấy làm giá trị khởi tạo 1 lần rồi lưu sang studio_config.json
            if os.getenv("ELEVENLABS_VOICE_ID"):
                cfg["elevenlabs_voice_id"] = os.getenv("ELEVENLABS_VOICE_ID", "").strip()
            if os.getenv("ELEVENLABS_API_KEY"):
                cfg["tts_engine"] = "elevenlabs_api"
            _write_unlocked(cfg)
    return cfg


def _write_unlocked(cfg: dict[str, Any]) -> None:
    STUDIO_CONFIG_FILE.parent.mkdir(parents=True, exist_ok=True)
    tmp = STUDIO_CONFIG_FILE.with_suffix(".tmp")
    tmp.write_text(json.dumps(cfg, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    tmp.replace(STUDIO_CONFIG_FILE)


def save_studio_config(updates: dict[str, Any]) -> dict[str, Any]:
    """Cập nhật và lưu cấu hình vào storage/studio_config.json (không đụng tới .env)."""
    with _LOCK:
        cfg = dict(DEFAULT_STUDIO_CONFIG)
        if STUDIO_CONFIG_FILE.is_file():
            try:
                raw = json.loads(STUDIO_CONFIG_FILE.read_text(encoding="utf-8"))
                if isinstance(raw, dict):
                    cfg.update({k: raw[k] for k in DEFAULT_STUDIO_CONFIG if k in raw})
            except Exception:
                pass
        for k, v in (updates or {}).items():
            if k in DEFAULT_STUDIO_CONFIG and v is not None:
                cfg[k] = v
        _write_unlocked(cfg)
        return cfg
