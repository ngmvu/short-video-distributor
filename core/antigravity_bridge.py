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
        _normalize_social_posts,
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
        own = idea.get("social_posts") if isinstance(idea.get("social_posts"), dict) else {}
        for platform, post in own.items():  # Antigravity's own post per platform / account wins
            if isinstance(post, dict) and str(post.get("caption") or "").strip():
                posts[platform] = {**posts.get(platform, {}), **{k: v for k, v in post.items() if v}}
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
    from core import fb_captions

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


def dispatch_script_to_antigravity(
    idea_text: str,
    entry_id: str = "",
    source_title: str = "",
    source_url: str = "",
    timeout: int = 20,
    ideas_count: int = 1,
) -> dict[str, Any]:
    """Create a local Antigravity conversation that writes the script and pushes it to Telegram."""
    out_file = output_file_for(entry_id)
    try:
        out_file.unlink(missing_ok=True)
    except OSError:
        pass

    prompt_text = build_antigravity_script_prompt(
        idea_text=idea_text,
        entry_id=entry_id,
        source_title=source_title,
        source_url=source_url,
        ideas_count=ideas_count,
    )
    title = f"Viết kịch bản hài: {(idea_text or source_title)[:45]}"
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
) -> list[dict[str, Any]]:
    """Blocking helper: dispatch a topic to Antigravity and wait for the normalized script list."""
    req_id = entry_id or f"slot_{int(time.time())}"
    res = dispatch_script_to_antigravity(
        idea_text=topic,
        entry_id=req_id,
        ideas_count=ideas_count,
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


def build_video_remake_prompt(
    video_path: Path,
    entry_id: str,
    transcript_text: str = "",
) -> str:
    """Build a prompt for Antigravity to WATCH an imported reference video, upgrade its comedy
    to be even funnier for @khi & @nguoi (keeping the setting faithful to the reference video),
    and output Flow-ready 3-scene JSON via write_file (zero terminal commands)."""
    from core import skill_store

    out_file = output_file_for(entry_id)
    skill_path = skill_store.active_path()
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
        "an toàn chính sách Google Flow (không bạo lực/nhạy cảm) và không nhạc nền.\n"
        "2. BÁM SÁT & NÂNG CẤP HÀI CỰC ĐẠI:\n"
        "   - Nếu video gốc đã rất buồn cười: giữ nguyên cái duyên, nhịp miếng hài và tình huống cốt lõi, chuyển sang "
        "bộ đôi `@khi` và `@nguoi`.\n"
        "   - Nếu thấy chỗ nào còn nhạt hoặc chưa đủ bùng nổ: **TỰ DO CHỈNH SỬA, NÂNG CẤP LỜI THOẠI, CÚ BẺ LÁI VÀ BIỂU CẢM "
        "ĐỂ HÀI NHẤT CÓ THỂ — CƯỜI ĐAU BỤNG LUÔN, CHỈ CÓ HAY HƠN THÔI VÀ LINH HOẠT LÊN!**\n"
        "   - Không chép y hệt tên kênh/tên người thật trong video gốc.\n"
        "3. KHUNG CẢNH (SET_LOCK) PHẢI LIÊN QUAN TRỰC TIẾP TỚI VIDEO GỐC:\n"
        "   - Quan sát bối cảnh thực tế trong video gốc (vd: chợ, quán ăn, tiệm sửa xe, sân nhà, phòng khách, quán cà phê, "
        "công sở, đường làng, phòng gym, đám cưới...) và đạo cụ trong video gốc.\n"
        "   - Thiết kế `SET_LOCK` tiếng Anh sáng rõ, tự nhiên, mang đúng không khí & đạo cụ liên quan mật thiết tới video gốc "
        "(KHÔNG ép cứng về sân nhà nếu video gốc ở bối cảnh khác), đồng thời giữ nguyên trang phục khóa của `@khi` và `@nguoi`.\n"
        f"4. CHỈ dùng công cụ `write_file` (Overwrite=true) ghi JSON hợp lệ vào đúng đường dẫn `{out_file}` theo cấu trúc:\n"
        '   {\n'
        '     "title": "<tên video ngắn, cực hút, gây tò mò>",\n'
        '     "setting": "<bối cảnh SET_LOCK liên quan trực tiếp tới video gốc>",\n'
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
        '         "prompt": "<Prompt Veo/Flow tiếng Anh đầy đủ theo SKILL.md, khung cảnh & đạo cụ khớp video gốc>"\n'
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
) -> dict[str, Any]:
    """Create a local Antigravity conversation to watch `video_path` and write a funnier @khi & @nguoi Flow script."""
    cfg = load_bridge_config()
    if not cfg["ls_address"] or not cfg["csrf_token"]:
        raise AntigravityBridgeError(
            "Chưa có thông tin kết nối Antigravity (storage/antigravity_bridge.json). "
            "Hãy mở Antigravity IDE trên máy chủ và chạy scripts/save_antigravity_bridge.py từ phiên Antigravity."
        )

    resolved_video = Path(video_path).resolve()
    out_file = output_file_for(entry_id)
    try:
        out_file.unlink(missing_ok=True)
    except OSError:
        pass

    prompt_text = build_video_remake_prompt(resolved_video, entry_id, transcript_text=transcript_text)
    body: dict[str, Any] = {
        "title": f"Remake video hài: {resolved_video.stem[:42]}",
        "model": (model or cfg["model"] or "flash").strip(),
        "tags": ["telegram-remake", "automation"],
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
    return {"ok": True, "conversation_id": conv_id, "output_file": str(out_file)}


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
