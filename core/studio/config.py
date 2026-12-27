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

DEFAULT_ELEVENLABS_VOICES: dict[str, str] = {
    "male": "TX3LPaxmHKxFdv7VOQHJ",      # Liam (Nam trẻ năng động)
    "female": "EXAVITQu4vr4xnSDxMaL",    # Sarah (Nữ ấm áp)
    "child": "cgSgspJ2msm6clMCkdW9",     # Jessica (Sáng vui + nâng tone trẻ nhỏ)
    "elder": "JBFqnCBsd6RMkjVDRZzb",     # George (Trầm ấm + hạ tone người già)
    "narrator": "cjVigY5qzO86Huf0OWal",  # Eric (Dẫn chuyện)
}

DEFAULT_STUDIO_CONFIG: dict[str, Any] = {
    "whisper_model": "small",
    "whisper_device": "auto",  # auto | cpu | cuda
    "duration_preset": "60-90",  # 60-90 | 180-300
    "enable_translate": True,
    "aspect_ratio": "9:16",  # 9:16 | original | 1:1 | 16:9
    "sub_style": "fb_bold_outline",
    "burn_subtitles": True,
    "enable_tts": True,
    "auto_role_voices": True,  # Tự phân biệt giọng Nam / Nữ / Trẻ nhỏ / Người già
    "auto_send_telegram_approve": True,  # Xuất xong Bước 4 -> tự gửi Telegram duyệt đăng Fanpage (gắn nhãn AI)
    "merge_position": "none",  # none | prepend (đầu) | append (cuối)
    "merge_video_path": "",  # Đường dẫn video ghép kèm trước khi gửi Tele & đăng FB
    "tts_engine": "elevenlabs_api",  # elevenlabs_api | elevenlabs_mcp
    "elevenlabs_voice_id": "EXAVITQu4vr4xnSDxMaL",
    "elevenlabs_model_id": "eleven_flash_v2_5",  # Model hỗ trợ tiếng Việt (has_vi=True)
    "elevenlabs_voices": dict(DEFAULT_ELEVENLABS_VOICES),
    "openai_base_url": "https://api.openai.com/v1",
    "openai_model": "gpt-4o-mini",
    "cookie_browser": "",
    "default_cookies_file": "",
}


def load_studio_config() -> dict[str, Any]:
    """Đọc cấu hình từ storage/studio_config.json, tự tạo file mặc định nếu chưa có."""
    cfg = dict(DEFAULT_STUDIO_CONFIG)
    cfg["elevenlabs_voices"] = dict(DEFAULT_ELEVENLABS_VOICES)
    changed = False
    with _LOCK:
        if STUDIO_CONFIG_FILE.is_file():
            try:
                raw = json.loads(STUDIO_CONFIG_FILE.read_text(encoding="utf-8"))
                if isinstance(raw, dict):
                    for k in DEFAULT_STUDIO_CONFIG:
                        if k in raw and raw[k] is not None:
                            if k == "elevenlabs_voices" and isinstance(raw[k], dict):
                                merged = dict(DEFAULT_ELEVENLABS_VOICES)
                                merged.update({rk: str(rv).strip() for rk, rv in raw[k].items() if str(rv).strip()})
                                cfg[k] = merged
                            else:
                                cfg[k] = raw[k]
                    # Tự nâng cấp model cũ eleven_multilingual_v2 -> eleven_flash_v2_5 & bỏ edge_tts
                    if cfg.get("elevenlabs_model_id") == "eleven_multilingual_v2":
                        cfg["elevenlabs_model_id"] = "eleven_flash_v2_5"
                        changed = True
                    if cfg.get("tts_engine") not in ("elevenlabs_api", "elevenlabs_mcp"):
                        cfg["tts_engine"] = "elevenlabs_api"
                        changed = True
                    if "elevenlabs_voices" not in raw or "auto_role_voices" not in raw:
                        changed = True
            except Exception:
                pass
            if changed:
                _write_unlocked(cfg)
        else:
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
        cfg["elevenlabs_voices"] = dict(DEFAULT_ELEVENLABS_VOICES)
        if STUDIO_CONFIG_FILE.is_file():
            try:
                raw = json.loads(STUDIO_CONFIG_FILE.read_text(encoding="utf-8"))
                if isinstance(raw, dict):
                    for k in DEFAULT_STUDIO_CONFIG:
                        if k in raw and raw[k] is not None:
                            cfg[k] = raw[k]
            except Exception:
                pass
        for k, v in (updates or {}).items():
            if k in DEFAULT_STUDIO_CONFIG and v is not None:
                if k == "elevenlabs_voices" and isinstance(v, dict):
                    merged = dict(cfg.get("elevenlabs_voices") or DEFAULT_ELEVENLABS_VOICES)
                    merged.update({rk: str(rv).strip() for rk, rv in v.items() if str(rv).strip()})
                    cfg[k] = merged
                else:
                    cfg[k] = v
        _write_unlocked(cfg)
        return cfg
