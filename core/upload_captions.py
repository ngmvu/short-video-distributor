"""📥 Video gửi từ máy lên → 🎙 tách giọng (Whisper) → 🤖 Antigravity viết caption → 🚀 Đăng ngay.

  1. extract_voice: ffmpeg lấy riêng tiếng (16 kHz mono) — Whisper chạy nhanh hơn trên file nhỏ.
  2. transcribe_video: Whisper bóc lời thoại kèm mốc thời gian.
  3. captions_with_antigravity: Antigravity XEM video (read_file) + đọc lời thoại → ghi JSON caption cho
     ▶️ YouTube / 🎵 TikTok / 👤 FB cá nhân / 📄 FB Page + giây "hook_at" (ngay sau câu hay nhất — Page đăng
     bản hook-first cắt từ đó) + "edit": logo thấy trong video (✦ Gemini / chữ Veo ở đáy / không có) và
     🎭 meme nên chèn (meme nào trong kho, ở giây nào) — 🧒 video thiếu nhi: chỉ logo, không meme.
  4. publish_item: khối dữ liệu cho core.publish_schedule.publish_scheduled (cùng đường đăng với 🗓 Lịch
     đăng / 🚀 Đăng ngay), với keep_video=True: video của bạn chỉ được sửa theo "edit" đã bật (xóa logo ✦,
     cắt logo Veo, chèn meme); khỉ & người đăng ▶️ YouTube luôn có đoạn mời đăng ký (outro).
"""
from __future__ import annotations

import json
import logging
import re
import subprocess
import time
import uuid
from pathlib import Path
from typing import Any

from core.config import STORAGE_DIR, get_setting

LOGGER = logging.getLogger("short_video_distributor.upload_captions")
VOICE_DIR = STORAGE_DIR / "downloads" / "upload_voice"
AG_TIMEOUT_SECONDS = 300
TRANSCRIPT_LIMIT = 8000  # characters of timed transcript sent to Antigravity


class UploadCaptionError(RuntimeError):
    """Voice extraction / transcription / Antigravity could not produce captions."""


# ---------------------------------------------------------------- 🎙 voice

def extract_voice(video: Path, out_dir: Path = VOICE_DIR) -> Path:
    """The video's sound as 16 kHz mono WAV (raises UploadCaptionError when there is no sound)."""
    out_dir.mkdir(parents=True, exist_ok=True)
    out = out_dir / f"{Path(video).stem[:60]}_{uuid.uuid4().hex[:6]}.wav"
    cmd = ["ffmpeg", "-v", "error", "-y", "-i", str(video), "-vn", "-ac", "1", "-ar", "16000", str(out)]
    try:
        proc = subprocess.run(cmd, capture_output=True, timeout=600)
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise UploadCaptionError(f"ffmpeg không tách được tiếng: {exc}") from exc
    if proc.returncode != 0 or not out.is_file() or out.stat().st_size < 1024:
        out.unlink(missing_ok=True)
        LOGGER.info("ffmpeg tách tiếng %s: %s", Path(video).name, proc.stderr.decode(errors="replace")[-300:].strip())
        raise UploadCaptionError("Video không có tiếng để tách giọng.")
    return out


def _clock(seconds: float) -> str:
    seconds = max(0, int(seconds))
    return f"{seconds // 60:02d}:{seconds % 60:02d}"


def transcript_text(segments: list[dict[str, Any]], limit: int = TRANSCRIPT_LIMIT) -> str:
    """'[00:03 → 3.1s–5.8s] câu thoại' lines (start/end seconds kept so Antigravity can pick hook_at)."""
    lines = [
        f"[{_clock(float(s.get('start') or 0))} | {float(s.get('start') or 0):.1f}s–{float(s.get('end') or 0):.1f}s] "
        f"{str(s.get('text') or '').strip()}"
        for s in segments
        if str(s.get("text") or "").strip()
    ]
    text = "\n".join(lines)
    return text if len(text) <= limit else text[: limit - 1].rstrip() + "…"


def transcribe_video(video: Path, language: str | None = "vi") -> dict[str, Any]:
    """{"language", "duration", "segments": [{start, end, text}], "text"} of the video's speech."""
    from core.link_transcriber import get_whisper_model, release_whisper_models
    from core.storage import read_json
    from core.transcription import TRANSCRIPT_DIR, transcribe_media

    voice = extract_voice(Path(video))
    model_size = get_setting("WHISPER_MODEL", "base") or "base"
    try:
        model = get_whisper_model(model_size)
        out = transcribe_media(model, voice, f"upload://{Path(video).name}", model_size, language, TRANSCRIPT_DIR)
        payload = read_json(out, {})
    except Exception as exc:  # noqa: BLE001 — Whisper / onnx / RAM problems: tell the user why
        raise UploadCaptionError(f"Whisper không bóc được lời thoại: {exc}") from exc
    finally:
        voice.unlink(missing_ok=True)
        release_whisper_models()
    segments = [s for s in payload.get("segments") or [] if isinstance(s, dict)]
    LOGGER.info("Tách giọng %s: %d đoạn thoại (%s).", Path(video).name, len(segments), payload.get("language"))
    return {
        "language": str(payload.get("language") or ""),
        "duration": float(payload.get("duration_seconds") or 0),
        "segments": segments,
        "text": " ".join(str(s.get("text") or "").strip() for s in segments).strip(),
    }


# ---------------------------------------------------------------- 🤖 Antigravity

LOGO_CHOICES = ("gemini", "veo", "none")
LOGO_LABELS = {
    "gemini": "logo ✦ Gemini (góc dưới phải)",
    "veo": "chữ Veo ở đáy video",
    "none": "không thấy logo",
}


def meme_menu(limit: int = 40) -> list[dict[str, str]]:
    """Memes Antigravity may pick from: [{"id", "name"}] (🎭 Kho meme)."""
    try:
        from core import meme_library

        return [{"id": str(m["id"]), "name": str(m.get("name") or "")} for m in meme_library.list_memes()[:limit]]
    except Exception:  # noqa: BLE001 — no library → no meme
        return []


def _edit_instructions(kids: bool) -> str:
    """The "edit" part of the JSON: what Antigravity saw (logo) and the 🎭 meme it would add."""
    logo = (
        '"logo": "gemini" nếu thấy logo ngôi sao ✦ Gemini (thường ở góc dưới bên phải), '
        '"veo" nếu thấy chữ/watermark "Veo" ở mép dưới video, "none" nếu không thấy logo nào'
    )
    head = "Bạn PHẢI `read_file` video để XEM hình (không chỉ đọc lời thoại) rồi thêm vào JSON:\n"
    if kids:
        return head + f'   "edit": {{{logo}}}\n' + "   (video thiếu nhi KHÔNG chèn meme)\n"
    memes = meme_menu()
    if memes:
        menu = "\n".join(f"     - {m['id']}: {m['name']}" for m in memes)
        meme = (
            '"meme": {"meme_id": "<id trong kho bên dưới>", "at": <giây chèn, ngay sau khoảnh khắc buồn cười nhất>, '
            '"reason": "<vì sao>"} — hoặc "meme": null nếu video không hợp chèn meme\n'
            f"   Kho meme (id: tên):\n{menu}\n"
        )
    else:
        meme = '"meme": null   (kho meme đang trống)\n'
    return head + f'   "edit": {{{logo},\n' + f"            {meme}" + "   }\n"


def _normalize_edit(raw: Any, kids: bool = False) -> dict[str, Any]:
    """{"logo": "gemini"|"veo"|"none", "meme": {"meme_id", "name", "at", "reason"} | None}."""
    raw = raw if isinstance(raw, dict) else {}
    logo = str(raw.get("logo") or "none").strip().lower()
    logo = logo if logo in LOGO_CHOICES else "none"
    meme: dict[str, Any] | None = None
    plan = raw.get("meme")
    if not kids and isinstance(plan, dict):
        meme_id = str(plan.get("meme_id") or "").strip().strip('"')
        known = {m["id"]: m["name"] for m in meme_menu(limit=500)}
        try:
            at = float(plan.get("at"))
        except (TypeError, ValueError):
            at = None
        if meme_id in known and at is not None and at >= 0:
            meme = {"meme_id": meme_id, "name": known[meme_id], "at": round(at, 2),
                    "reason": str(plan.get("reason") or "").strip()[:200]}
    return {"logo": logo, "meme": meme}


def output_file_for(req_id: str) -> Path:
    safe = "".join(ch for ch in req_id if ch.isalnum() or ch in "-_")[:24] or "upload"
    return STORAGE_DIR / f"antigravity_upload_caption_{safe}.json"


def build_caption_prompt(video: Path, transcript: dict[str, Any], out_file: Path, title: str = "") -> str:
    """File-only instruction (no terminal command → no Allow popups in Antigravity)."""
    from core.facebook import captions as fb_captions
    from core.config import ROOT_DIR

    timed = transcript_text(transcript.get("segments") or []) or "(video không có lời thoại rõ ràng)"
    duration = float(transcript.get("duration") or 0)
    page = fb_captions.account_name("page")
    personal = fb_captions.account_name("personal")
    personal_tag = f" #{fb_captions.channel_tag('personal')}" if fb_captions.channel_tag("personal") else ""
    page_tag = f" #{fb_captions.channel_tag('page')}" if fb_captions.channel_tag("page") else ""
    return (
        f"Bạn là người viết caption mạng xã hội tiếng Việt cho dự án tại `{ROOT_DIR}`.\n"
        f"Chủ kênh vừa gửi 1 video ngắn tự làm (tên file: `{Path(video).name}`"
        + (f", tiêu đề tạm: {title}" if title else "")
        + (f", dài {duration:.1f} giây" if duration else "")
        + ").\n"
        "Dưới đây là LỜI THOẠI đã tách giọng bằng Whisper (có thể sai chính tả vài chữ — hiểu theo ngữ cảnh):\n"
        f"{timed}\n\n"
        f"Video nằm tại `{Path(video).resolve()}`.\n\n"
        "0. " + _edit_instructions(kids=False) +
        "1. Hiểu nội dung, chọn góc hài/đắt nhất. Viết caption ĐÚNG nội dung video, không bịa chi tiết không có.\n"
        "2. Mỗi nền tảng một giọng riêng, caption các tài khoản KHÁC NHAU (khác câu mở, khác góc kể); "
        "không từ ngữ bạo lực/nhạy cảm để giữ bật kiếm tiền.\n"
        "3. Chọn `hook_at`: số giây NGAY SAU KHI câu thoại / khoảnh khắc hay nhất kết thúc (dựa vào mốc thời gian ở trên) — "
        "Page sẽ đăng bản mở đầu bằng đoạn đó.\n"
        f"4. CHỈ dùng `write_file` (Overwrite=true) ghi 1 JSON object hợp lệ vào `{out_file}`:\n"
        "   {\n"
        '     "title": "<tiêu đề chung ngắn, gây tò mò>",\n'
        '     "summary": "<1 câu tóm tắt nội dung video>",\n'
        '     "hook_at": 12.4,\n'
        '     "hook_reason": "<vì sao đoạn đó hay nhất>",\n'
        '     "edit": {"logo": "gemini|veo|none", "meme": {"meme_id": "...", "at": 7.5, "reason": "..."} hoặc null},\n'
        '     "social_posts": {\n'
        '       "youtube": {"title": "<tiêu đề Shorts <= 90 ký tự>", "caption": "<mô tả + câu mồi comment>", "hashtags": "#Shorts #..."},\n'
        '       "tiktok": {"title": "<tiêu đề>", "caption": "<caption ngắn kiểu TikTok + emoji>", "hashtags": "#xuhuong #..."},\n'
        f'       "facebook": {{"title": "<tiêu đề>", "caption": "<caption FB cá nhân ({personal}): giọng kể chuyện thân mật>", "hashtags": "#reelsfb{personal_tag}"}},\n'
        f'       "facebook_page": {{"title": "<tiêu đề>", "caption": "<caption Fanpage {page}: mở bằng câu hay nhất, cuối có câu mồi comment + mời theo dõi Page>", "hashtags": "#reelsfb{page_tag}"}}\n'
        "     }\n"
        "   }\n"
        "5. QUAN TRỌNG: KHÔNG chạy lệnh terminal (`run_command`). Bot Telegram đang chờ file JSON đó."
    )


def normalize_caption_output(raw: Any, fallback_title: str = "", kids: bool = False) -> dict[str, Any]:
    """Antigravity's JSON → {"title", "summary", "hook_at", "hook_reason", "social_posts", "edit"}."""
    from core.gemini.idea_generator import _normalize_social_posts

    if isinstance(raw, list) and raw and isinstance(raw[0], dict):
        raw = raw[0]
    if not isinstance(raw, dict) or not isinstance(raw.get("social_posts"), dict):
        raise ValueError("JSON thiếu social_posts")
    title = str(raw.get("title") or fallback_title or "Video ngắn").strip()[:150]
    posts = _normalize_social_posts(raw["social_posts"], title)
    try:
        hook_at = float(raw.get("hook_at"))
    except (TypeError, ValueError):
        hook_at = None
    return {
        "title": title,
        "summary": str(raw.get("summary") or "").strip()[:300],
        "hook_at": hook_at if hook_at is not None and hook_at > 0 else None,
        "hook_reason": str(raw.get("hook_reason") or "").strip()[:200],
        "social_posts": posts,
        "edit": _normalize_edit(raw.get("edit"), kids=kids),
    }


def _read_output(out_file: Path) -> Any | None:
    if not out_file.is_file() or out_file.stat().st_size == 0:
        return None
    try:
        text = out_file.read_text(encoding="utf-8").strip()
        return json.loads(re.sub(r"^```[a-zA-Z]*\s*|\s*```$", "", text).strip())
    except (OSError, ValueError):
        return None  # still being written


def build_kids_caption_prompt(video: Path, transcript: dict[str, Any], out_file: Path, title: str = "") -> str:
    """File-only instruction for a YouTube Made-for-Kids video (YouTube ONLY, parent-friendly)."""
    from core.config import ROOT_DIR

    timed = transcript_text(transcript.get("segments") or []) or "(video không có lời thoại rõ ràng)"
    duration = float(transcript.get("duration") or 0)
    return (
        f"Bạn là người viết tiêu đề & mô tả YouTube THIẾU NHI (Made for Kids — kênh Hoạt Hình Cổ Tích Việt Nam 3D / Thiếu Nhi) cho dự án tại `{ROOT_DIR}`.\n"
        f"Chủ kênh vừa import 1 video thiếu nhi / truyện cổ tích (tên file: `{Path(video).name}`"
        + (f", tiêu đề tạm: {title}" if title else "")
        + (f", dài {duration:.1f} giây" if duration else "")
        + ").\n"
        "Lời thoại tách giọng từ video:\n"
        f"{timed}\n\n"
        f"Video nằm tại `{Path(video).resolve()}`.\n\n"
        "0. " + _edit_instructions(kids=True) +
        "1. HÃY XEM TRỰC TIẾP VIDEO (dùng `read_file`) kết hợp lời thoại để nhận diện chính xác tên truyện cổ tích / nhân vật / bối cảnh trong video.\n"
        "2. **MẪU CHUẨN CHO TRUYỆN CỔ TÍCH / HOẠT HÌNH 3D TIẾNG VIỆT** (giống hệt video mẫu của kênh):\n"
        "   • Ví dụ tiêu đề chuẩn (<= 100 ký tự, KHÔNG gắn `#Shorts` nếu video ngang hoặc dài > 60s):\n"
        "     `Sơn Tinh Thủy Tinh | Đại Chiến Thần Núi Và Thần Biển | Hoạt Hình Cổ Tích Việt Nam 3D`\n"
        "     → Cấu trúc: `<Tên Truyện Cổ Tích> | <Điểm Nhấn Kịch Tính / Bài Học Chính> | Hoạt Hình Cổ Tích Việt Nam 3D`\n"
        "   • Ví dụ mô tả (`caption`) chuẩn gồm 2 đoạn:\n"
        "     `Phim hoạt hình cổ tích 3D: SƠN TINH THỦY TINH - ĐẠI CHIẾN THẦN NÚI VÀ THẦN BIỂN.`\n\n"
        "     `Khám phá truyền thuyết kén rể kỳ diệu dưới thời Vua Hùng Vương thứ 18, cuộc so tài kinh thiên động địa giữa Thần Núi Tản Viên (Sơn Tinh) dâng non chặn lũ và Thần Biển (Thủy Tinh) hô mưa gọi gió dâng nước. Câu chuyện biểu trưng cho ý chí kiên cường chống chọi bão lũ của tổ tiên ta từ ngàn đời nay.`\n"
        "   • Ví dụ hashtags chuẩn:\n"
        "     `#SonTinhThuyTinh #CoTichVietNam #PhimHoatHinh3D #TruyenThuyet` (chỉ thêm `#Shorts` nếu là video dọc ngắn <= 60s).\n"
        "   (Nếu video là clip bé `@baby` ngắn bằng tiếng Anh không phải cổ tích Việt Nam thì viết tiếng Anh ngắn gọn, ấm áp cho phụ huynh kèm `#Shorts #kidsstories`.)\n"
        "3. Nội dung an toàn tuyệt đối cho trẻ em (Made for Kids), ấm áp, giáo dục, KHÔNG kêu gọi trẻ em bấm đăng ký/bình luận.\n"
        "4. Video thiếu nhi CHỈ đăng YouTube kênh Kids — KHÔNG viết cho Facebook hay TikTok.\n"
        f"5. CHỈ dùng `write_file` (Overwrite=true) ghi 1 JSON object hợp lệ vào `{out_file}`:\n"
        "   {\n"
        '     "title": "<Tên Truyện | Điểm Nhấn | Hoạt Hình Cổ Tích Việt Nam 3D (<= 100 ký tự)>",\n'
        '     "summary": "<1 câu tóm tắt bài học / câu chuyện>",\n'
        '     "edit": {"logo": "gemini|veo|none"},\n'
        '     "social_posts": {\n'
        '       "youtube": {\n'
        '         "title": "<Tên Truyện | Điểm Nhấn | Hoạt Hình Cổ Tích Việt Nam 3D (<= 100 ký tự)>",\n'
        '         "caption": "Phim hoạt hình cổ tích 3D: <TÊN TRUYỆN IN HOA> - <ĐIỂM NHẤN IN HOA>.\\n\\n<2-3 câu hấp dẫn tóm tắt cốt truyện và ý nghĩa nhân văn>",\n'
        '         "hashtags": "#<TenTruyen> #CoTichVietNam #PhimHoatHinh3D #TruyenThuyet"\n'
        '       }\n'
        "     }\n"
        "   }\n"
        "6. QUAN TRỌNG: KHÔNG chạy lệnh terminal (`run_command`). Bot Telegram đang chờ file JSON đó."
    )


def captions_with_antigravity(
    video: Path, transcript: dict[str, Any], title: str = "", timeout_seconds: int = AG_TIMEOUT_SECONDS,
    *, kids: bool = False,
) -> dict[str, Any]:
    """Blocking: ask local Antigravity for captions (4 comedy targets or YouTube-only Kids) and wait."""
    from core import antigravity_bridge as ag

    if not ag.is_bridge_configured():
        raise UploadCaptionError(
            "Antigravity chưa kết nối (storage/antigravity_bridge.json) — mở Antigravity trên máy chủ "
            "và chạy scripts/save_antigravity_bridge.py."
        )
    req_id = uuid.uuid4().hex[:10]
    out_file = output_file_for(req_id)
    out_file.unlink(missing_ok=True)
    prompt_text = (
        build_kids_caption_prompt(video, transcript, out_file, title)
        if kids
        else build_caption_prompt(video, transcript, out_file, title)
    )
    try:
        ag._post_create_conversation(
            title=f"{'Caption Kids YT' if kids else 'Caption video'}: {(title or Path(video).stem)[:45]}",
            prompt_text=prompt_text,
            tags=["telegram-upload-caption", "kids" if kids else "comedy", "automation"],
        )
        deadline = time.monotonic() + max(30, int(timeout_seconds))
        last_error = ""
        while time.monotonic() < deadline:
            time.sleep(2.0)
            raw = _read_output(out_file)
            if raw is None:
                continue
            try:
                return normalize_caption_output(raw, title or Path(video).stem, kids=kids)
            except ValueError as exc:
                last_error = str(exc)
        raise UploadCaptionError(
            f"Quá {timeout_seconds // 60} phút chưa thấy Antigravity ghi caption"
            + (f" hợp lệ ({last_error})" if last_error else "") + "."
        )
    except ag.AntigravityBridgeError as exc:
        raise UploadCaptionError(str(exc)) from exc
    finally:
        out_file.unlink(missing_ok=True)


# ---------------------------------------------------------------- 🚀 publish

def publish_item(item_id: str, entry: dict[str, Any], targets: list[str],
                 publish_at: Any = None, lane: str | None = None) -> dict[str, Any]:
    """Queue-item shape core.publish_schedule.publish_scheduled expects, posting the video as is —
    right away, or at a 🗓 slot `publish_at` (each target keeps its ⏰ offset). In the kids lane,
    only YouTube (Made for kids, no outro) is allowed and comedy options are ignored."""
    from core import publish_schedule as ps

    active_lane = lane or ps.current_lane()
    with ps.lane(active_lane):
        is_kids = ps.is_kids_lane()
        effective_targets = ["youtube"] if is_kids else list(targets)
        schedule = (
            ps.targets_schedule(effective_targets, publish_at)
            if publish_at is not None
            else ps.now_schedule(effective_targets)
        )
        made_for_kids = True if is_kids else False
        crop_veo = bool(entry.get("crop_veo", False))
        schedule.update(
            keep_video=True,  # your video: only the edits switched on (🤖 Antigravity's picks) are applied
            meme="off",
            crop_veo=crop_veo,
            erase_logo=bool(entry.get("erase_logo")),
            made_for_kids=made_for_kids,
        )
        if not is_kids:
            plan = entry.get("meme_plan")
            if entry.get("use_meme") and isinstance(plan, dict) and plan.get("meme_id"):
                schedule["meme_plan"] = dict(plan)
            if "youtube" in effective_targets:  # 🐒 khỉ & người on YouTube: always the subscribe outro
                schedule["outro"] = {**(schedule.get("outro") or {}), "youtube": True}
                schedule["append_outro"] = True
        if not is_kids and entry.get("hook_at"):
            schedule["hook_at"] = float(entry["hook_at"])
            schedule["hook_reason"] = str(entry.get("hook_reason") or "")
        posts = (entry.get("kids_posts") or entry.get("social_posts") or {}) if is_kids else (entry.get("social_posts") or {})
        title = str(
            (entry.get("kids_title") if is_kids else None)
            or entry.get("title")
            or Path(str(entry.get("video") or "video")).stem
        )
        fb = posts.get("facebook") or {}
        idea: dict[str, Any] = {
            "title": title,
            "social_posts": posts,
            "caption": str(fb.get("caption") or ""),
            "hashtags": str(fb.get("hashtags") or ""),
            "made_for_kids": made_for_kids,
        }
        if is_kids:
            idea["no_outro"] = True
        return {
            "id": item_id,
            "idea": idea,
            "schedule": schedule,
        }
