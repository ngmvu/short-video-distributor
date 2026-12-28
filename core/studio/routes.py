"""Flask Blueprint cho FB Clip Studio (/studio và /api/studio/*), chạy nền bằng ThreadPoolExecutor."""
from __future__ import annotations

import json
import logging
import os
import secrets
import shutil
import threading
import time
import uuid
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any, Optional

from flask import Blueprint, jsonify, render_template, request, send_file, session

from core import antigravity_bridge as ag
from core.config import STORAGE_DIR
from core.studio.clip_planner import generate_clip_caption, plan_clips
from core.studio.config import STUDIO_CONFIG_FILE, load_studio_config, save_studio_config
from core.studio.downloader import DownloadError, download_from_url, save_uploaded_file
from core.studio.transcriber import detect_whisper_device, transcribe_video, write_srt
from core.studio.translator import bridge_is_ready, llm_is_configured, translate_segments
from core.studio.tts import build_clip_voiceover
from core.studio.video_editor import SUB_STYLES, probe_video_info, render_clip

LOGGER = logging.getLogger("short_video_distributor.studio")

INPUT_DIR = STORAGE_DIR / "input"
TEMP_DIR = STORAGE_DIR / "temp"
OUTPUT_DIR = STORAGE_DIR / "output"
MERGE_ASSETS_DIR = STORAGE_DIR / "studio_merge"
PROJECTS_FILE = STORAGE_DIR / "studio_projects.json"
for _d in (INPUT_DIR, TEMP_DIR, OUTPUT_DIR, MERGE_ASSETS_DIR):
    _d.mkdir(parents=True, exist_ok=True)

studio_bp = Blueprint("studio", __name__)
_executor = ThreadPoolExecutor(max_workers=4)
_JOBS: dict[str, dict[str, Any]] = {}
_JOBS_LOCK = threading.Lock()


def _save_projects_unlocked() -> None:
    """Lưu danh sách project ra storage/studio_projects.json (gọi khi đã giữ _JOBS_LOCK)."""
    try:
        tmp = PROJECTS_FILE.with_suffix(".tmp")
        tmp.write_text(json.dumps(_JOBS, ensure_ascii=False, indent=2), encoding="utf-8")
        os.replace(tmp, PROJECTS_FILE)
    except Exception:
        LOGGER.exception("Failed to save studio projects to %s", PROJECTS_FILE)


def _load_projects() -> None:
    """Nạp lịch sử project từ storage/studio_projects.json khi khởi động."""
    if not PROJECTS_FILE.is_file():
        return
    try:
        data = json.loads(PROJECTS_FILE.read_text(encoding="utf-8"))
        if not isinstance(data, dict):
            return
        for jid, job in data.items():
            if not isinstance(job, dict):
                continue
            # Nếu server tắt ngang khi đang chạy, chuyển trạng thái running sang trạng thái an toàn
            stages = job.get("stages") or {}
            for k, v in list(stages.items()):
                if v == "running":
                    stages[k] = "error"
            if job.get("status") in ("queued", "downloading", "selecting", "translating", "rendering"):
                job["status"] = "error"
            # Kiểm tra lại file đã xuất còn tồn tại không
            for clip in job.get("clips") or []:
                fname = clip.get("filename")
                if fname and not (OUTPUT_DIR / jid / Path(fname).name).is_file():
                    clip["rendered"] = False
            _JOBS[jid] = job
    except Exception:
        LOGGER.exception("Failed to load studio projects from %s", PROJECTS_FILE)


_load_projects()


def check_environment() -> dict[str, Any]:
    ffmpeg_ok = bool(shutil.which("ffmpeg"))
    ffprobe_ok = bool(shutil.which("ffprobe"))
    dev, ctype = detect_whisper_device()
    return {
        "ffmpeg": ffmpeg_ok,
        "ffprobe": ffprobe_ok,
        "whisper_device": f"{dev}/{ctype}",
        "antigravity_bridge": bridge_is_ready(),
        "llm_configured": llm_is_configured(),
        "elevenlabs_configured": bool((os.getenv("ELEVENLABS_API_KEY") or "").strip()),
    }


def _log(job_id: str, msg: str, progress: Optional[int] = None, status: Optional[str] = None) -> None:
    stamp = time.strftime("%H:%M:%S")
    with _JOBS_LOCK:
        job = _JOBS.get(job_id)
        if not job:
            return
        job["logs"].append(f"[{stamp}] {msg}")
        job["updated_at"] = int(time.time())
        if progress is not None:
            job["progress"] = progress
        if status is not None:
            job["status"] = status
        if status in ("downloaded", "clips_ready", "vietsub_ready", "ready", "done", "error"):
            _save_projects_unlocked()


def _set_stage(job_id: str, stage_key: str, state: str, step_num: Optional[int] = None) -> None:
    with _JOBS_LOCK:
        job = _JOBS.get(job_id)
        if not job:
            return
        stages = job.setdefault(
            "stages",
            {"download": "pending", "select_clips": "pending", "vietsub": "pending", "dub_export": "pending"},
        )
        stages[stage_key] = state
        job["updated_at"] = int(time.time())
        if step_num is not None:
            job["current_step"] = step_num
        _save_projects_unlocked()


def _run_step1_download(job_id: str) -> None:
    """Quy trình 1: Tải video về (hoặc đọc file upload) và lấy thông tin video gốc."""
    with _JOBS_LOCK:
        job = _JOBS[job_id]
        cfg = dict(job["config"])

    job_temp = TEMP_DIR / job_id
    job_out = OUTPUT_DIR / job_id
    job_temp.mkdir(parents=True, exist_ok=True)
    job_out.mkdir(parents=True, exist_ok=True)
    _set_stage(job_id, "download", "running", step_num=1)

    try:
        video_path = Path(job["source_video"]) if job.get("source_video") else None
        if video_path is None:
            _log(job_id, "[Bước 1/4] Bắt đầu tải video từ link qua yt-dlp...", progress=25, status="downloading")
            cookie_file = Path(cfg["cookies_file"]) if cfg.get("cookies_file") else None
            video_path, dl_meta = download_from_url(
                cfg["video_url"],
                INPUT_DIR,
                cookie_browser=cfg.get("cookie_browser", ""),
                cookies_file=cookie_file,
                log_cb=lambda m: _log(job_id, m),
            )
            with _JOBS_LOCK:
                job["source_video"] = str(video_path)
                if not job.get("custom_title"):
                    job["title"] = dl_meta.get("title") or video_path.stem
        else:
            _log(job_id, f"[Bước 1/4] Đã nhận file tải lên: {video_path.name}", progress=50, status="downloading")

        info = probe_video_info(video_path)
        with _JOBS_LOCK:
            job["video_info"] = info
            job["status"] = "downloaded"
            job["progress"] = 100
        _set_stage(job_id, "download", "done", step_num=1)
        _log(
            job_id,
            f"✅ [Bước 1/4] Hoàn tất tải về: {video_path.name} ({info['width']}x{info['height']}, {info['duration']:.1f}s). "
            "Hãy bấm Bước 2 để phân tích & chọn phân đoạn hay nhất.",
        )
    except (DownloadError, Exception) as exc:  # noqa: BLE001
        LOGGER.exception("Studio step 1 download job %s failed", job_id)
        _set_stage(job_id, "download", "error", step_num=1)
        _log(job_id, f"❌ [Bước 1/4] Lỗi tải video: {exc}", status="error")
        with _JOBS_LOCK:
            _JOBS[job_id]["error"] = str(exc)


def _run_step2_select_clips(job_id: str, whisper_model: str, duration_preset: str) -> None:
    """Quy trình 2: Tách lời thoại Whisper & Smart Split chọn phân đoạn hay nhất."""
    with _JOBS_LOCK:
        job = _JOBS[job_id]
        source_video = Path(job["source_video"])
        info = dict(job.get("video_info") or {})

    job_temp = TEMP_DIR / job_id
    job_temp.mkdir(parents=True, exist_ok=True)
    target_min, target_max = (180.0, 300.0) if duration_preset == "180-300" else (60.0, 90.0)
    _set_stage(job_id, "select_clips", "running", step_num=2)

    try:
        if not info.get("duration"):
            info = probe_video_info(source_video)
        _log(job_id, f"[Bước 2/4] Bắt đầu tách audio & chạy faster-whisper ({whisper_model})...", progress=25, status="selecting")
        segments, srt_path, w_meta = transcribe_video(
            source_video,
            job_temp,
            model_size=whisper_model,
            log_cb=lambda m: _log(job_id, m),
        )
        with _JOBS_LOCK:
            job["whisper_meta"] = w_meta
            job["original_srt"] = srt_path.name

        _log(job_id, "[Bước 2/4] Đang chạy Smart Split & chấm điểm tìm phân đoạn hay nhất...", progress=78, status="selecting")
        clips = plan_clips(
            segments,
            total_duration=info.get("duration") or w_meta.get("duration", 0.0),
            target_min=target_min,
            target_max=target_max,
            generate_llm_captions=False,
            log_cb=lambda m: _log(job_id, m),
        )

        # Đánh dấu phân đoạn có điểm cao nhất và tự động chọn nó
        if clips:
            best_score = max(int(c.get("score", 0)) for c in clips)
            best_marked = False
            for c in clips:
                is_best = (int(c.get("score", 0)) == best_score) and not best_marked
                if is_best:
                    best_marked = True
                c["is_best"] = is_best
                c["selected"] = is_best
                c["vietsub_done"] = False

        with _JOBS_LOCK:
            job["clips"] = clips
            job["status"] = "clips_ready"
            job["progress"] = 100
        _set_stage(job_id, "select_clips", "done", step_num=2)
        _log(
            job_id,
            f"✅ [Bước 2/4] Đã tìm thấy {len(clips)} phân đoạn và tự chọn phân đoạn hay nhất! "
            "Bạn có thể xem trước video gốc, tick chọn phân đoạn muốn làm rồi bấm Bước 3 (Vietsub).",
        )
    except Exception as exc:  # noqa: BLE001
        LOGGER.exception("Studio step 2 select_clips job %s failed", job_id)
        _set_stage(job_id, "select_clips", "error", step_num=2)
        _log(job_id, f"❌ [Bước 2/4] Lỗi phân tích phân đoạn: {exc}", status="error")
        with _JOBS_LOCK:
            _JOBS[job_id]["error"] = str(exc)


def _run_step3_vietsub(job_id: str, clip_indices: list[int]) -> None:
    """Quy trình 3: Dịch Vietsub, viết lời lồng tiếng tự nhiên & sinh Caption cho các phân đoạn đã chọn."""
    with _JOBS_LOCK:
        job = _JOBS[job_id]
        clips = [dict(c) for c in job.get("clips", [])]

    job_temp = TEMP_DIR / job_id
    job_temp.mkdir(parents=True, exist_ok=True)
    targets = [c for c in clips if c["index"] in clip_indices] if clip_indices else [c for c in clips if c.get("selected")]
    if not targets:
        targets = clips[:1]
    if not targets:
        _log(job_id, "⚠️ Chưa có phân đoạn nào để chạy Vietsub.", status="clips_ready")
        return

    _set_stage(job_id, "vietsub", "running", step_num=3)
    try:
        _log(job_id, f"[Bước 3/4] Bắt đầu dịch Vietsub & lời lồng tiếng cho {len(targets)} phân đoạn...", progress=15, status="translating")
        for idx_pos, clip in enumerate(targets, start=1):
            c_idx = clip["index"]
            segs = [dict(s) for s in (clip.get("segments") or [])]
            if segs:
                _log(job_id, f"Clip #{c_idx}: đang dịch {len(segs)} câu thoại sang tiếng Việt tự nhiên...")
                translated = translate_segments(segs, log_cb=lambda m: _log(job_id, m))
                write_srt(translated, job_temp / f"clip_{c_idx:02d}_vietsub.srt", text_key="vi_text")
            else:
                translated = []

            caption = generate_clip_caption(c_idx, translated, use_llm=llm_is_configured())
            pct = 15 + int((idx_pos / len(targets)) * 85)
            with _JOBS_LOCK:
                for orig in _JOBS[job_id]["clips"]:
                    if orig["index"] == c_idx:
                        orig["segments"] = translated
                        orig["caption"] = caption
                        orig["vietsub_done"] = True
                        orig["selected"] = True
            _log(job_id, f"✅ Clip #{c_idx}: đã xong Vietsub & lời lồng tiếng!", progress=pct)

        with _JOBS_LOCK:
            _JOBS[job_id]["status"] = "vietsub_ready"
            _JOBS[job_id]["progress"] = 100
        _set_stage(job_id, "vietsub", "done", step_num=3)
        _log(job_id, "✅ [Bước 3/4] Hoàn tất Vietsub! Bạn có thể sửa nhanh phụ đề/lời thoại rồi bấm Bước 4 (Thuyết minh & Xuất).")
    except Exception as exc:  # noqa: BLE001
        LOGGER.exception("Studio step 3 vietsub job %s failed", job_id)
        _set_stage(job_id, "vietsub", "error", step_num=3)
        _log(job_id, f"❌ [Bước 3/4] Lỗi dịch Vietsub: {exc}", status="error")
        with _JOBS_LOCK:
            _JOBS[job_id]["error"] = str(exc)


def _run_render_pipeline(job_id: str, clip_indices: list[int], render_cfg: dict) -> None:
    """Quy trình 4: Thuyết minh (TTS + Ducking) & Xuất video (.mp4)."""
    with _JOBS_LOCK:
        job = _JOBS[job_id]
        source_video = Path(job["source_video"])
        clips = [dict(c) for c in job["clips"]]

    job_temp = TEMP_DIR / job_id
    job_out = OUTPUT_DIR / job_id
    job_out.mkdir(parents=True, exist_ok=True)

    targets = [c for c in clips if c["index"] in clip_indices] if clip_indices else [c for c in clips if c.get("selected")]
    if not targets:
        targets = clips
    if not targets:
        _log(job_id, "⚠️ Không có clip nào được chọn để thuyết minh & xuất.", status="vietsub_ready")
        return

    _set_stage(job_id, "dub_export", "running", step_num=4)
    try:
        _log(job_id, f"[Bước 4/4] Bắt đầu thuyết minh & xuất {len(targets)} clip...", progress=10, status="rendering")
        for idx_pos, clip in enumerate(targets, start=1):
            c_idx = clip["index"]
            c_work = job_temp / f"clip_{c_idx:02d}"
            c_work.mkdir(parents=True, exist_ok=True)

            voice_wav = None
            if render_cfg.get("enable_tts") and clip.get("segments"):
                tts_engine = str(render_cfg.get("tts_engine") or "elevenlabs_api")
                _log(job_id, f"Clip #{c_idx}: đang tạo thuyết minh 100% ElevenLabs [{tts_engine}]...")
                voice_wav = build_clip_voiceover(
                    clip["segments"],
                    clip["duration"],
                    c_work / "tts",
                    tts_engine=tts_engine,
                    elevenlabs_voice=str(render_cfg.get("elevenlabs_voice") or ""),
                    elevenlabs_model_id=str(render_cfg.get("elevenlabs_model_id") or ""),
                    auto_role_voices=render_cfg.get("auto_role_voices"),
                    log_cb=lambda m: _log(job_id, m),
                )

            out_mp4 = job_out / clip["filename"]
            clip_src = Path(str(clip.get("source_video") or source_video))
            _log(job_id, f"Clip #{c_idx}: đang render FFmpeg ({render_cfg.get('aspect_ratio')}, {render_cfg.get('sub_style')})...")
            render_clip(
                clip_src,
                out_mp4,
                start=float(clip["start"]),
                end=float(clip["end"]),
                segments=clip.get("segments", []),
                aspect_ratio=render_cfg.get("aspect_ratio", "9:16"),
                sub_style=render_cfg.get("sub_style", "fb_bold_outline"),
                burn_subtitles=bool(render_cfg.get("burn_subtitles", True)),
                use_translated_sub=bool(render_cfg.get("use_translated_sub", True)),
                voice_wav=voice_wav,
                work_dir=c_work,
            )

            write_srt(
                clip.get("segments", []),
                job_out / f"clip_{c_idx:02d}.srt",
                text_key="vi_text" if render_cfg.get("use_translated_sub", True) else "text",
            )

            # Ghép thêm video Intro / Outro nếu người dùng cấu hình trước khi gửi Tele & đăng
            merge_pos = str(render_cfg.get("merge_position") or "none").strip().lower()
            merge_src = Path(str(render_cfg.get("merge_video_path") or "").strip()) if render_cfg.get("merge_video_path") else None
            if merge_pos in ("prepend", "append") and merge_src and merge_src.is_file():
                from core.studio.video_editor import ASPECT_PRESETS
                from core.video_merger import merge_videos

                pos_label = "đầu" if merge_pos == "prepend" else "cuối"
                _log(job_id, f"🎞️ Clip #{c_idx}: đang ghép video '{merge_src.name}' vào {pos_label} clip...")
                pair = [merge_src, out_mp4] if merge_pos == "prepend" else [out_mp4, merge_src]
                merged_tmp = c_work / f"merged_{clip['filename']}"
                target_sz = ASPECT_PRESETS.get(render_cfg.get("aspect_ratio", "9:16"))
                merge_videos(pair, dst=merged_tmp, crop_veo=False, target_size=target_sz)
                merged_tmp.replace(out_mp4)
                _log(job_id, f"✅ Clip #{c_idx}: đã ghép xong với '{merge_src.name}'!")

            size_mb = round(out_mp4.stat().st_size / 1024 / 1024, 2)
            pct = 10 + int((idx_pos / len(targets)) * 90)
            with _JOBS_LOCK:
                for orig in _JOBS[job_id]["clips"]:
                    if orig["index"] == c_idx:
                        orig["rendered"] = True
                        orig["size_mb"] = size_mb
                        orig["rendered_at"] = int(time.time())
            _log(job_id, f"✅ Đã xuất xong {clip['filename']} ({size_mb} MB)", progress=pct)

            # Chỉ tự gửi Telegram nếu người dùng chủ động bật trong Cấu hình (mặc định TẮT để xem/ghép trước)
            if render_cfg.get("auto_send_telegram_approve", False):
                try:
                    from core.tele.studio_approve_bot import send_clip_for_approval

                    _log(job_id, f"📨 Đang gửi {clip['filename']} lên Telegram chờ duyệt đăng Fanpage (gắn nhãn AI)...")
                    send_clip_for_approval(
                        job_id=job_id,
                        clip_index=c_idx,
                        video_path=out_mp4,
                        title=str(job.get("title") or clip["filename"]),
                        caption=str(clip.get("caption") or ""),
                    )
                    _log(job_id, f"✅ Đã gửi {clip['filename']} lên Telegram! Bấm 'Duyệt & Đăng Fanpage (Gắn nhãn AI)' trên Tele để đăng ngay.")
                except Exception as tg_exc:  # noqa: BLE001
                    _log(job_id, f"⚠️ Chưa gửi được {clip['filename']} lên Telegram: {tg_exc}")

        _set_stage(job_id, "dub_export", "done", step_num=4)
        _log(job_id, "🎉 [Bước 4/4] Hoàn tất thuyết minh & xuất tất cả clip đã chọn!", progress=100, status="done")
    except Exception as exc:  # noqa: BLE001
        LOGGER.exception("Studio render job %s failed", job_id)
        _set_stage(job_id, "dub_export", "error", step_num=4)
        _log(job_id, f"❌ [Bước 4/4] Lỗi thuyết minh/render: {exc}", status="error")
        with _JOBS_LOCK:
            _JOBS[job_id]["error"] = str(exc)


def _run_full_4steps(job_id: str) -> None:
    """Chạy tự động 1 mạch đủ cả 4 quy trình: 1. Tải về -> 2. Chọn đoạn hay -> 3. Vietsub -> 4. Thuyết minh & Gửi Tele."""
    _log(job_id, "⚡ Kích hoạt chế độ chạy tự động Full 4 bước (1 → 2 → 3 → 4)...")
    with _JOBS_LOCK:
        job = _JOBS.get(job_id)
        if not job:
            return
        stages = dict(job.get("stages") or {})
        cfg = dict(job.get("config") or {})

    saved_cfg = load_studio_config()
    if stages.get("download") != "done":
        _run_step1_download(job_id)
        with _JOBS_LOCK:
            if _JOBS[job_id].get("status") == "error":
                return

    with _JOBS_LOCK:
        stages = dict(_JOBS[job_id].get("stages") or {})
    if stages.get("select_clips") != "done":
        _run_step2_select_clips(
            job_id,
            str(cfg.get("whisper_model") or saved_cfg.get("whisper_model", "small")),
            str(cfg.get("duration_preset") or saved_cfg.get("duration_preset", "60-90")),
        )
        with _JOBS_LOCK:
            if _JOBS[job_id].get("status") == "error":
                return

    with _JOBS_LOCK:
        stages = dict(_JOBS[job_id].get("stages") or {})
    if stages.get("vietsub") != "done":
        _run_step3_vietsub(job_id, [])
        with _JOBS_LOCK:
            if _JOBS[job_id].get("status") == "error":
                return

    render_cfg = {
        "aspect_ratio": saved_cfg.get("aspect_ratio", "9:16"),
        "sub_style": saved_cfg.get("sub_style", "fb_bold_outline"),
        "burn_subtitles": saved_cfg.get("burn_subtitles", True),
        "use_translated_sub": saved_cfg.get("enable_translate", True),
        "enable_tts": saved_cfg.get("enable_tts", True),
        "tts_engine": saved_cfg.get("tts_engine", "elevenlabs_api"),
        "elevenlabs_voice": saved_cfg.get("elevenlabs_voice_id", ""),
        "elevenlabs_model_id": saved_cfg.get("elevenlabs_model_id", "eleven_flash_v2_5"),
        "auto_role_voices": saved_cfg.get("auto_role_voices", True),
        "auto_send_telegram_approve": saved_cfg.get("auto_send_telegram_approve", False),
        "merge_position": saved_cfg.get("merge_position", "none"),
        "merge_video_path": saved_cfg.get("merge_video_path", ""),
    }
    _run_render_pipeline(job_id, [], render_cfg)


def _run_add_episode_pipeline(
    job_id: str,
    *,
    video_url: str = "",
    uploaded_video: Optional[Path] = None,
    run_all_steps: bool = True,
) -> None:
    """Thêm Tập tiếp theo (link hoặc file .mp4) vào ngay trong Project hiện tại, tự đánh số Tập N+1 liên tiếp."""
    saved_cfg = load_studio_config()
    with _JOBS_LOCK:
        job = _JOBS.get(job_id)
        if not job:
            return
        existing_clips = list(job.get("clips") or [])
        next_idx = max([int(c.get("index", 0)) for c in existing_clips], default=0) + 1
        cfg = dict(job.get("config") or {})

    job_temp = TEMP_DIR / job_id / f"ep_{next_idx:02d}"
    job_temp.mkdir(parents=True, exist_ok=True)

    try:
        _log(job_id, f"➕ [Tập {next_idx}] Bắt đầu thêm video mới vào dự án...", progress=10, status="downloading")
        if uploaded_video is not None and uploaded_video.is_file():
            ep_video = uploaded_video
            ep_title = uploaded_video.stem
        else:
            cookie_file = Path(cfg["cookies_file"]) if cfg.get("cookies_file") else None
            ep_video, dl_meta = download_from_url(
                video_url,
                INPUT_DIR,
                cookie_browser=str(cfg.get("cookie_browser") or saved_cfg.get("cookie_browser") or ""),
                cookies_file=cookie_file,
                log_cb=lambda m: _log(job_id, m),
            )
            ep_title = str(dl_meta.get("title") or ep_video.stem)

        info = probe_video_info(ep_video)
        _log(
            job_id,
            f"✅ [Tập {next_idx}] Đã tải xong: {ep_video.name} ({info['width']}x{info['height']}, {info['duration']:.1f}s). Đang tách thoại Whisper...",
            progress=30,
            status="selecting",
        )

        whisper_model = str(cfg.get("whisper_model") or saved_cfg.get("whisper_model", "small"))
        duration_preset = str(cfg.get("duration_preset") or saved_cfg.get("duration_preset", "60-90"))
        target_min, target_max = (180.0, 300.0) if duration_preset == "180-300" else (60.0, 90.0)

        segments, _srt_path, w_meta = transcribe_video(
            ep_video,
            job_temp,
            model_size=whisper_model,
            log_cb=lambda m: _log(job_id, m),
        )
        new_clips = plan_clips(
            segments,
            total_duration=info.get("duration") or w_meta.get("duration", 0.0),
            target_min=target_min,
            target_max=target_max,
            start_index=next_idx,
            generate_llm_captions=False,
            log_cb=lambda m: _log(job_id, m),
        )
        new_indices: list[int] = []
        for nc in new_clips:
            nc["source_video"] = str(ep_video.resolve())
            nc["episode_title"] = ep_title
            nc["selected"] = True
            nc["vietsub_done"] = False
            new_indices.append(int(nc["index"]))

        with _JOBS_LOCK:
            job = _JOBS[job_id]
            # Bỏ chọn các tập cũ đã xong để tập mới nổi bật, giữ nguyên lịch sử clip cũ
            for old_c in job.get("clips", []):
                old_c["selected"] = False
            job["clips"].extend(new_clips)
            if not job.get("source_video"):
                job["source_video"] = str(ep_video.resolve())
                job["video_info"] = info
            job["status"] = "clips_ready"
            job["progress"] = 55
            _save_projects_unlocked()

        _log(job_id, f"✅ Đã thêm {len(new_clips)} clip mới (Tập {', '.join(str(i) for i in new_indices)}) vào dự án!")

        if run_all_steps and new_indices:
            _run_step3_vietsub(job_id, new_indices)
            with _JOBS_LOCK:
                if _JOBS[job_id].get("status") == "error":
                    return
            render_cfg = {
                "aspect_ratio": saved_cfg.get("aspect_ratio", "9:16"),
                "sub_style": saved_cfg.get("sub_style", "fb_bold_outline"),
                "burn_subtitles": saved_cfg.get("burn_subtitles", True),
                "use_translated_sub": saved_cfg.get("enable_translate", True),
                "enable_tts": saved_cfg.get("enable_tts", True),
                "tts_engine": saved_cfg.get("tts_engine", "elevenlabs_api"),
                "elevenlabs_voice": saved_cfg.get("elevenlabs_voice_id", ""),
                "elevenlabs_model_id": saved_cfg.get("elevenlabs_model_id", "eleven_flash_v2_5"),
                "auto_role_voices": saved_cfg.get("auto_role_voices", True),
                "auto_send_telegram_approve": saved_cfg.get("auto_send_telegram_approve", False),
                "merge_position": saved_cfg.get("merge_position", "none"),
                "merge_video_path": saved_cfg.get("merge_video_path", ""),
            }
            _run_render_pipeline(job_id, new_indices, render_cfg)
    except (DownloadError, Exception) as exc:  # noqa: BLE001
        LOGGER.exception("Add episode to job %s failed", job_id)
        _log(job_id, f"❌ Lỗi thêm tập mới: {exc}", status="error")
        with _JOBS_LOCK:
            _JOBS[job_id]["error"] = str(exc)


@studio_bp.route("/studio")
def studio_page():
    csrf = session.get("_dashboard_csrf")
    if not csrf:
        csrf = secrets.token_urlsafe(32)
        session["_dashboard_csrf"] = csrf
    return render_template(
        "studio.html",
        env=check_environment(),
        cfg=load_studio_config(),
        config_file=str(STUDIO_CONFIG_FILE.relative_to(STORAGE_DIR.parent)),
        sub_styles=SUB_STYLES,
        csrf_token=csrf,
    )


@studio_bp.route("/api/studio/config", methods=["GET", "POST"])
def studio_config_api():
    """Đọc hoặc lưu cấu hình vào storage/studio_config.json (chỉ API key nằm trong .env)."""
    if request.method == "GET":
        return jsonify({"ok": True, "config": load_studio_config()})
    payload = request.get_json(silent=True) or {}
    saved = save_studio_config(payload)
    return jsonify({"ok": True, "config": saved, "message": "Đã lưu cấu hình vào storage/studio_config.json!"})


@studio_bp.route("/api/studio/health")
def studio_health():
    return jsonify(check_environment())


@studio_bp.route("/api/studio/sync-bridge", methods=["POST"])
def studio_sync_bridge():
    """Đồng bộ Antigravity Bridge từ biến môi trường (giống scripts/save_antigravity_bridge.py)."""
    res = ag.sync_bridge_from_env()
    return jsonify({"ok": bool(res.get("saved") or bridge_is_ready()), "message": res.get("message", ""), "env": check_environment()})


@studio_bp.route("/api/studio/jobs", methods=["GET", "POST"])
def studio_jobs_collection():
    if request.method == "GET":
        with _JOBS_LOCK:
            items = list(_JOBS.values())
        items.sort(key=lambda x: int(x.get("created_at") or 0), reverse=True)
        summaries = []
        for j in items:
            clips = j.get("clips") or []
            rendered_clips = [c for c in clips if c.get("rendered")]
            first_rendered = rendered_clips[0] if rendered_clips else None
            summaries.append({
                "job_id": j.get("job_id"),
                "title": j.get("title") or "Untitled Project",
                "status": j.get("status") or "queued",
                "current_step": j.get("current_step") or 1,
                "stages": j.get("stages") or {},
                "progress": j.get("progress") or 0,
                "created_at": j.get("created_at") or 0,
                "updated_at": j.get("updated_at") or 0,
                "has_source": bool(j.get("source_video") and Path(str(j.get("source_video"))).is_file()),
                "video_info": j.get("video_info") or {},
                "clip_count": len(clips),
                "rendered_count": len(rendered_clips),
                "first_rendered_filename": first_rendered.get("filename") if first_rendered else "",
                "first_rendered_at": first_rendered.get("rendered_at") if first_rendered else 0,
                "first_clip_start": first_rendered.get("start") if first_rendered else (clips[0].get("start") if clips else 0),
                "first_clip_end": first_rendered.get("end") if first_rendered else (clips[0].get("end") if clips else 0),
            })
        return jsonify({"ok": True, "projects": summaries})

    env = check_environment()
    if not env["ffmpeg"]:
        return jsonify({"detail": "Thiếu FFmpeg trên PATH. Hãy cài đặt FFmpeg trước."}), 400

    saved_cfg = load_studio_config()
    video_file = request.files.get("video_file")
    cookies_file = request.files.get("cookies_file")
    project_name = (request.form.get("project_name") or "").strip()
    video_url = (request.form.get("video_url") or "").strip()
    cookie_browser = (request.form.get("cookie_browser") or saved_cfg.get("cookie_browser") or "").strip()
    whisper_model = (request.form.get("whisper_model") or saved_cfg.get("whisper_model") or "small").strip()
    duration_preset = (request.form.get("duration_preset") or saved_cfg.get("duration_preset") or "60-90").strip()
    raw_translate = request.form.get("enable_translate")
    enable_translate = (
        str(raw_translate).lower() in ("true", "1", "on", "yes")
        if raw_translate is not None
        else bool(saved_cfg.get("enable_translate", True))
    )

    has_upload = bool(video_file and video_file.filename)
    if not has_upload and not video_url:
        return jsonify({"detail": "Hãy chọn file .mp4 hoặc nhập link video."}), 400

    job_id = uuid.uuid4().hex[:10]
    job_temp = TEMP_DIR / job_id
    job_temp.mkdir(parents=True, exist_ok=True)

    saved_video: Optional[Path] = None
    title = project_name or video_url[:80]
    if has_upload and video_file is not None:
        saved_video = save_uploaded_file(video_file.stream, video_file.filename or "upload.mp4", INPUT_DIR)
        if not project_name:
            title = saved_video.stem

    saved_cookie: Optional[Path] = None
    if cookies_file and cookies_file.filename:
        saved_cookie = job_temp / "cookies.txt"
        cookies_file.save(str(saved_cookie))

    target_min, target_max = (180.0, 300.0) if duration_preset == "180-300" else (60.0, 90.0)
    now_ts = int(time.time())

    with _JOBS_LOCK:
        _JOBS[job_id] = {
            "job_id": job_id,
            "title": title,
            "custom_title": bool(project_name),
            "created_at": now_ts,
            "updated_at": now_ts,
            "status": "queued",
            "current_step": 1,
            "stages": {
                "download": "pending",
                "select_clips": "pending",
                "vietsub": "pending",
                "dub_export": "pending",
            },
            "progress": 5,
            "error": "",
            "source_video": str(saved_video) if saved_video else "",
            "video_info": {},
            "clips": [],
            "logs": [f"[{time.strftime('%H:%M:%S')}] Đã khởi tạo project {job_id} — Quy trình 1: Tải video về."],
            "config": {
                "video_url": video_url,
                "cookie_browser": cookie_browser,
                "cookies_file": str(saved_cookie) if saved_cookie else "",
                "whisper_model": whisper_model,
                "duration_preset": duration_preset,
                "target_min": target_min,
                "target_max": target_max,
                "enable_translate": enable_translate,
            },
        }
        _save_projects_unlocked()

    run_all_steps = str(request.form.get("run_all_steps", "false")).lower() in ("true", "1", "on", "yes")
    if run_all_steps:
        _executor.submit(_run_full_4steps, job_id)
    else:
        _executor.submit(_run_step1_download, job_id)
    return jsonify({"job_id": job_id})


@studio_bp.route("/api/studio/jobs/<job_id>/run-all", methods=["POST"])
def studio_run_all_steps(job_id: str):
    """Chạy tự động 1 mạch tất cả các bước còn lại (1 → 2 → 3 → 4) cho project."""
    with _JOBS_LOCK:
        job = _JOBS.get(job_id)
        if not job:
            return jsonify({"detail": "Không tìm thấy project."}), 404
    _executor.submit(_run_full_4steps, job_id)
    return jsonify({"ok": True})


@studio_bp.route("/api/studio/jobs/<job_id>/add-episode", methods=["POST"])
def studio_add_episode(job_id: str):
    """Dán thêm link video (vd Tập 2, Tập 3...) hoặc upload file .mp4 nối tiếp vào ngay Project này."""
    with _JOBS_LOCK:
        if job_id not in _JOBS:
            return jsonify({"detail": "Không tìm thấy project."}), 404

    video_url = (request.form.get("video_url") or "").strip()
    video_file = request.files.get("video_file")
    run_all_steps = str(request.form.get("run_all_steps", "true")).lower() in ("true", "1", "on", "yes")
    has_upload = bool(video_file and video_file.filename)
    if not has_upload and not video_url:
        return jsonify({"detail": "Hãy dán link video tập tiếp theo hoặc chọn file .mp4."}), 400

    saved_video: Optional[Path] = None
    if has_upload and video_file is not None:
        saved_video = save_uploaded_file(video_file.stream, video_file.filename or "episode.mp4", INPUT_DIR)

    _executor.submit(
        _run_add_episode_pipeline,
        job_id,
        video_url=video_url,
        uploaded_video=saved_video,
        run_all_steps=run_all_steps,
    )
    return jsonify({"ok": True})


@studio_bp.route("/api/studio/jobs/<job_id>/clips/<int:clip_index>/source")
def studio_stream_clip_source(job_id: str, clip_index: int):
    """Stream video gốc của đúng tập chứa clip_index (hỗ trợ nhiều tập trong 1 project)."""
    with _JOBS_LOCK:
        job = _JOBS.get(job_id)
        if not job:
            return jsonify({"detail": "Không tìm thấy project."}), 404
        clip = next((c for c in job.get("clips", []) if c["index"] == clip_index), None)
        src = str((clip or {}).get("source_video") or job.get("source_video") or "")
    if not src:
        return jsonify({"detail": "Video gốc chưa sẵn sàng."}), 404
    path = Path(src)
    if not path.is_file():
        return jsonify({"detail": "Không tìm thấy file video gốc."}), 404
    return send_file(str(path), conditional=True)


@studio_bp.route("/api/studio/jobs/<job_id>/title", methods=["PUT"])
def studio_rename_project(job_id: str):
    """Đổi tên phim / tên dự án để dùng trong Caption (Tập 1 + Tập 2 | <Tên phim>)."""
    payload = request.get_json(silent=True) or {}
    new_title = str(payload.get("title") or "").strip()[:150]
    if not new_title:
        return jsonify({"detail": "Tên phim / dự án không được để trống."}), 400
    with _JOBS_LOCK:
        job = _JOBS.get(job_id)
        if not job:
            return jsonify({"detail": "Không tìm thấy project."}), 404
        old_title = str(job.get("title") or "")
        job["title"] = new_title
        job["custom_title"] = True
        job["updated_at"] = int(time.time())
        for m in job.get("merged_videos") or []:
            if old_title and old_title in str(m.get("caption") or ""):
                m["caption"] = str(m["caption"]).replace(old_title, new_title)
        _save_projects_unlocked()
    return jsonify({"ok": True, "title": new_title})


@studio_bp.route("/api/studio/jobs/<job_id>", methods=["GET", "DELETE"])
def studio_job_item(job_id: str):
    if request.method == "DELETE":
        with _JOBS_LOCK:
            job = _JOBS.pop(job_id, None)
            if not job:
                return jsonify({"detail": "Không tìm thấy project."}), 404
            _save_projects_unlocked()
        shutil.rmtree(TEMP_DIR / job_id, ignore_errors=True)
        shutil.rmtree(OUTPUT_DIR / job_id, ignore_errors=True)
        return jsonify({"ok": True})

    with _JOBS_LOCK:
        job = _JOBS.get(job_id)
        if not job:
            return jsonify({"detail": "Không tìm thấy project."}), 404
        return jsonify(job)


@studio_bp.route("/api/studio/jobs/<job_id>/split", methods=["POST"])
def studio_step2_split(job_id: str):
    """Quy trình 2: Chạy Whisper + Smart Split để tìm & chọn phân đoạn hay nhất."""
    payload = request.get_json(silent=True) or {}
    saved_cfg = load_studio_config()
    with _JOBS_LOCK:
        job = _JOBS.get(job_id)
        if not job or not job.get("source_video"):
            return jsonify({"detail": "Chưa có video gốc. Hãy hoàn tất Bước 1 (Tải về) trước."}), 400
        whisper_model = str(payload.get("whisper_model") or saved_cfg.get("whisper_model") or job["config"].get("whisper_model") or "small").strip()
        duration_preset = str(payload.get("duration_preset") or saved_cfg.get("duration_preset") or job["config"].get("duration_preset") or "60-90").strip()
        job["config"]["whisper_model"] = whisper_model
        job["config"]["duration_preset"] = duration_preset
        _save_projects_unlocked()
    _executor.submit(_run_step2_select_clips, job_id, whisper_model, duration_preset)
    return jsonify({"ok": True})


@studio_bp.route("/api/studio/jobs/<job_id>/vietsub", methods=["POST"])
def studio_step3_vietsub(job_id: str):
    """Quy trình 3: Chạy Vietsub & viết lời thoại lồng tiếng cho các phân đoạn đã chọn."""
    payload = request.get_json(silent=True) or {}
    with _JOBS_LOCK:
        job = _JOBS.get(job_id)
        if not job or not job.get("clips"):
            return jsonify({"detail": "Chưa có phân đoạn nào. Hãy chạy Bước 2 (Chọn phân đoạn hay nhất) trước."}), 400
        clip_indices = [int(x) for x in (payload.get("clip_indices") or [])]
        if clip_indices:
            for c in job["clips"]:
                c["selected"] = c["index"] in clip_indices
        _save_projects_unlocked()
    _executor.submit(_run_step3_vietsub, job_id, clip_indices)
    return jsonify({"ok": True})


@studio_bp.route("/api/studio/jobs/<job_id>/clips/<int:clip_index>", methods=["PUT"])
def studio_update_clip(job_id: str, clip_index: int):
    payload = request.get_json(silent=True) or {}
    with _JOBS_LOCK:
        job = _JOBS.get(job_id)
        if not job:
            return jsonify({"detail": "Không tìm thấy job."}), 404
        for clip in job["clips"]:
            if clip["index"] == clip_index:
                if "caption" in payload:
                    clip["caption"] = str(payload.get("caption") or "")
                if "selected" in payload:
                    clip["selected"] = bool(payload.get("selected"))
                if isinstance(payload.get("segments"), list):
                    clip["segments"] = payload["segments"]
                _save_projects_unlocked()
                return jsonify({"ok": True})
    return jsonify({"detail": "Không tìm thấy clip."}), 404


@studio_bp.route("/api/studio/jobs/<job_id>/render", methods=["POST"])
def studio_start_render(job_id: str):
    payload = request.get_json(silent=True) or {}
    saved_cfg = load_studio_config()
    with _JOBS_LOCK:
        job = _JOBS.get(job_id)
        if not job or not job.get("clips"):
            return jsonify({"detail": "Job chưa sẵn sàng để render."}), 400
    merged = {
        "aspect_ratio": payload.get("aspect_ratio") or saved_cfg.get("aspect_ratio", "9:16"),
        "sub_style": payload.get("sub_style") or saved_cfg.get("sub_style", "fb_bold_outline"),
        "burn_subtitles": payload.get("burn_subtitles") if "burn_subtitles" in payload else saved_cfg.get("burn_subtitles", True),
        "use_translated_sub": payload.get("use_translated_sub") if "use_translated_sub" in payload else saved_cfg.get("enable_translate", True),
        "enable_tts": payload.get("enable_tts") if "enable_tts" in payload else saved_cfg.get("enable_tts", True),
        "tts_engine": payload.get("tts_engine") or saved_cfg.get("tts_engine", "elevenlabs_api"),
        "elevenlabs_voice": payload.get("elevenlabs_voice") if "elevenlabs_voice" in payload else saved_cfg.get("elevenlabs_voice_id", ""),
        "elevenlabs_model_id": payload.get("elevenlabs_model_id") or saved_cfg.get("elevenlabs_model_id", "eleven_flash_v2_5"),
        "auto_role_voices": payload.get("auto_role_voices") if "auto_role_voices" in payload else saved_cfg.get("auto_role_voices", True),
        "auto_send_telegram_approve": payload.get("auto_send_telegram_approve") if "auto_send_telegram_approve" in payload else saved_cfg.get("auto_send_telegram_approve", False),
        "merge_position": payload.get("merge_position") or saved_cfg.get("merge_position", "none"),
        "merge_video_path": payload.get("merge_video_path") if "merge_video_path" in payload else saved_cfg.get("merge_video_path", ""),
    }
    clip_indices = [int(x) for x in (payload.get("clip_indices") or [])]
    _executor.submit(_run_render_pipeline, job_id, clip_indices, merged)
    return jsonify({"ok": True})


@studio_bp.route("/api/studio/merge-video", methods=["POST", "DELETE"])
def studio_merge_video_asset():
    """Upload hoặc xóa video ghép mặc định (Intro / Outro) dùng trước khi gửi Telegram & đăng FB."""
    if request.method == "DELETE":
        cfg = save_studio_config({"merge_video_path": "", "merge_position": "none"})
        return jsonify({"ok": True, "config": cfg, "message": "Đã bỏ video ghép mặc định."})
    f = request.files.get("merge_file")
    pos = (request.form.get("merge_position") or "append").strip().lower()
    if pos not in ("prepend", "append", "none"):
        pos = "append"
    if not f or not f.filename:
        return jsonify({"detail": "Chưa chọn file video để ghép."}), 400
    saved = save_uploaded_file(f.stream, f.filename, MERGE_ASSETS_DIR)
    cfg = save_studio_config({"merge_video_path": str(saved.resolve()), "merge_position": pos})
    return jsonify({
        "ok": True,
        "filename": saved.name,
        "path": str(saved.resolve()),
        "config": cfg,
        "message": f"Đã lưu video ghép '{saved.name}' ({'vào đầu' if pos == 'prepend' else 'vào cuối'} clip)!",
    })


@studio_bp.route("/api/studio/jobs/<job_id>/clips/<int:clip_index>/merge-with", methods=["POST"])
def studio_merge_one_clip(job_id: str, clip_index: int):
    """Ghép thêm 1 video upload trực tiếp vào đầu/cuối clip đã xuất (trước khi gửi Tele & đăng FB)."""
    with _JOBS_LOCK:
        job = _JOBS.get(job_id)
        if not job:
            return jsonify({"detail": "Không tìm thấy job."}), 404
        clip = next((dict(c) for c in job.get("clips", []) if c["index"] == clip_index), None)
    if not clip:
        return jsonify({"detail": "Không tìm thấy clip."}), 404
    out_mp4 = OUTPUT_DIR / job_id / str(clip.get("filename") or f"clip_{clip_index:02d}.mp4")
    if not out_mp4.is_file():
        return jsonify({"detail": "Clip chưa được xuất (.mp4). Hãy chạy Bước 4 trước."}), 400

    f = request.files.get("merge_file")
    pos = (request.form.get("merge_position") or "append").strip().lower()
    if pos not in ("prepend", "append"):
        pos = "append"
    if not f or not f.filename:
        return jsonify({"detail": "Hãy chọn file video .mp4 muốn ghép."}), 400

    saved_extra = save_uploaded_file(f.stream, f.filename, TEMP_DIR / job_id / "extra_merge")
    try:
        from core.video_merger import merge_videos

        pair = [saved_extra, out_mp4] if pos == "prepend" else [out_mp4, saved_extra]
        merged_tmp = TEMP_DIR / job_id / f"merged_c{clip_index}_{int(time.time())}.mp4"
        merge_videos(pair, dst=merged_tmp, crop_veo=False)
        merged_tmp.replace(out_mp4)
        size_mb = round(out_mp4.stat().st_size / 1024 / 1024, 2)
        with _JOBS_LOCK:
            for orig in _JOBS[job_id]["clips"]:
                if orig["index"] == clip_index:
                    orig["size_mb"] = size_mb
                    orig["rendered_at"] = int(time.time())
            _save_projects_unlocked()
        pos_label = "đầu" if pos == "prepend" else "cuối"
        _log(job_id, f"🎞️ Đã ghép '{saved_extra.name}' vào {pos_label} Clip #{clip_index} ({size_mb} MB) — sẵn sàng gửi Tele & đăng FB!")
        return jsonify({"ok": True, "size_mb": size_mb, "filename": out_mp4.name})
    except Exception as exc:  # noqa: BLE001
        return jsonify({"detail": f"Ghép video thất bại: {exc}"}), 500


@studio_bp.route("/api/studio/jobs/<job_id>/merge-timeline", methods=["POST"])
def studio_merge_timeline(job_id: str):
    """Ghép 2+ tập đã xuất theo đúng thứ tự kéo thả trên Timeline (kiểu CapCut), tùy chọn gửi Telegram duyệt đăng FB."""
    payload = request.get_json(silent=True) or {}
    indices = [int(x) for x in (payload.get("clip_indices") or [])]
    if len(indices) < 2:
        return jsonify({"detail": "Cần kéo ít nhất 2 tập đã xuất vào Timeline để ghép."}), 400

    with _JOBS_LOCK:
        job = _JOBS.get(job_id)
        if not job:
            return jsonify({"detail": "Không tìm thấy project."}), 404
        clips_by_idx = {int(c["index"]): dict(c) for c in job.get("clips", [])}
        job_title = str(job.get("title") or job_id)

    src_paths: list[Path] = []
    total_dur = 0.0
    for idx in indices:
        c = clips_by_idx.get(idx)
        if not c:
            return jsonify({"detail": f"Không tìm thấy Tập #{idx}."}), 404
        p = OUTPUT_DIR / job_id / str(c.get("filename") or f"clip_{idx:02d}.mp4")
        if not p.is_file():
            return jsonify({"detail": f"Tập #{idx} ({p.name}) chưa được xuất (.mp4). Hãy chạy Bước 4 trước."}), 400
        src_paths.append(p)
        total_dur += float(c.get("duration") or 0.0)

    tag = "_".join(str(i) for i in indices)
    out_name = f"merged_tap_{tag}.mp4"
    out_mp4 = OUTPUT_DIR / job_id / out_name
    caption = str(payload.get("caption") or "").strip()
    if not caption:
        ep_label = " + ".join(f"Tập {i}" for i in indices)
        caption = (
            f"🎬 {ep_label} | {job_title}\n\n"
            "Trọn bộ các tập nối tiếp siêu cuốn — follow trang để đón xem tập tiếp theo nhé 👇\n\n"
            "#hoathinhhai #haihuoc #videogiaitri #reelsfb #fanpage"
        )
    send_tg = bool(payload.get("send_telegram", False))

    def _worker() -> None:
        try:
            _log(job_id, f"🎞️ [Timeline CapCut] Đang ghép {len(src_paths)} tập ({' → '.join(f'Tập {i}' for i in indices)})...", progress=30, status="rendering")
            from core.video_merger import merge_videos

            merge_videos(src_paths, dst=out_mp4, crop_veo=False)
            size_mb = round(out_mp4.stat().st_size / 1024 / 1024, 2)
            record = {
                "filename": out_name,
                "clip_indices": indices,
                "duration": round(total_dur, 1),
                "size_mb": size_mb,
                "caption": caption,
                "created_at": int(time.time()),
            }
            with _JOBS_LOCK:
                merged_list = list(_JOBS[job_id].get("merged_videos") or [])
                merged_list = [m for m in merged_list if m.get("filename") != out_name]
                merged_list.insert(0, record)
                _JOBS[job_id]["merged_videos"] = merged_list[:10]
                _JOBS[job_id]["status"] = "done"
                _JOBS[job_id]["progress"] = 100
                _save_projects_unlocked()
            _log(job_id, f"✅ [Timeline] Đã ghép xong {out_name} ({size_mb} MB)!")

            if send_tg:
                try:
                    from core.tele.studio_approve_bot import send_clip_for_approval

                    _log(job_id, f"📨 Đang gửi {out_name} lên Telegram chờ duyệt đăng Fanpage (gắn nhãn AI)...")
                    send_clip_for_approval(
                        job_id=job_id,
                        clip_index=indices[0],
                        video_path=out_mp4,
                        title=f"{' + '.join(f'Tập {i}' for i in indices)} — {job_title}",
                        caption=caption,
                    )
                    _log(job_id, f"✅ Đã gửi {out_name} lên Telegram chờ duyệt đăng Fanpage (gắn nhãn AI)!")
                except Exception as tg_exc:  # noqa: BLE001
                    _log(job_id, f"⚠️ Ghép xong nhưng gửi Telegram lỗi: {tg_exc}")
        except Exception as exc:  # noqa: BLE001
            LOGGER.exception("Timeline merge failed for job %s", job_id)
            _log(job_id, f"❌ Lỗi ghép Timeline: {exc}", status="error")

    _executor.submit(_worker)
    return jsonify({"ok": True, "filename": out_name})


@studio_bp.route("/api/studio/jobs/<job_id>/merged/<filename>/send-telegram", methods=["POST"])
def studio_send_merged_telegram(job_id: str, filename: str):
    """Gửi thủ công video đã ghép trên Timeline lên Telegram chờ duyệt đăng Fanpage (luôn gắn nhãn AI)."""
    safe_name = Path(filename).name
    out_mp4 = (OUTPUT_DIR / job_id / safe_name).resolve()
    if out_mp4.parent != (OUTPUT_DIR / job_id).resolve() or not out_mp4.is_file():
        return jsonify({"detail": "Không tìm thấy video đã ghép."}), 404
    with _JOBS_LOCK:
        job = _JOBS.get(job_id)
        if not job:
            return jsonify({"detail": "Không tìm thấy project."}), 404
        rec = next((m for m in (job.get("merged_videos") or []) if m.get("filename") == safe_name), {})
        title = str(job.get("title") or safe_name)
    try:
        from core.tele.studio_approve_bot import send_clip_for_approval

        res = send_clip_for_approval(
            job_id=job_id,
            clip_index=int((rec.get("clip_indices") or [1])[0]),
            video_path=out_mp4,
            title=title,
            caption=str(rec.get("caption") or title),
        )
        _log(job_id, f"📨 Đã gửi {safe_name} lên Telegram chờ duyệt đăng Fanpage (luôn gắn nhãn AI)!")
        return jsonify({"ok": True, **res})
    except Exception as exc:  # noqa: BLE001
        return jsonify({"detail": f"Không gửi được lên Telegram: {exc}"}), 500


@studio_bp.route("/api/studio/jobs/<job_id>/clips/<int:clip_index>/send-telegram", methods=["POST"])
def studio_send_clip_telegram(job_id: str, clip_index: int):
    """Gửi thủ công 1 clip đã xuất lên Telegram để duyệt đăng Fanpage (gắn nhãn AI)."""
    with _JOBS_LOCK:
        job = _JOBS.get(job_id)
        if not job:
            return jsonify({"detail": "Không tìm thấy job."}), 404
        clip = next((dict(c) for c in job.get("clips", []) if c["index"] == clip_index), None)
        title = str(job.get("title") or "")
    if not clip:
        return jsonify({"detail": "Không tìm thấy clip."}), 404
    out_mp4 = OUTPUT_DIR / job_id / str(clip.get("filename") or f"clip_{clip_index:02d}.mp4")
    if not out_mp4.is_file():
        return jsonify({"detail": "Clip chưa được xuất (.mp4). Hãy chạy Bước 4 trước."}), 400
    try:
        from core.tele.studio_approve_bot import send_clip_for_approval

        res = send_clip_for_approval(
            job_id=job_id,
            clip_index=clip_index,
            video_path=out_mp4,
            title=title or out_mp4.stem,
            caption=str(clip.get("caption") or ""),
        )
        _log(job_id, f"📨 Đã gửi thủ công {out_mp4.name} lên Telegram chờ duyệt đăng Fanpage (gắn nhãn AI)!")
        return jsonify({"ok": True, **res})
    except Exception as exc:  # noqa: BLE001
        return jsonify({"detail": f"Không gửi được lên Telegram: {exc}"}), 500


@studio_bp.route("/api/studio/jobs/<job_id>/source")
def studio_stream_source(job_id: str):
    """Stream video gốc (trước khi xuất) để xem trước trong trình duyệt."""
    with _JOBS_LOCK:
        job = _JOBS.get(job_id)
        src = str(job.get("source_video") or "") if job else ""
    if not src:
        return jsonify({"detail": "Video gốc chưa sẵn sàng."}), 404
    target = Path(src).resolve()
    if not target.is_file():
        return jsonify({"detail": "File video gốc không tồn tại."}), 404
    return send_file(str(target), conditional=True)


@studio_bp.route("/api/studio/jobs/<job_id>/preview/<filename>")
def studio_preview_output(job_id: str, filename: str):
    """Stream video thành phẩm (sau khi xuất) để xem trước trực tiếp."""
    safe_name = Path(filename).name
    target = (OUTPUT_DIR / job_id / safe_name).resolve()
    if target.parent != (OUTPUT_DIR / job_id).resolve() or not target.is_file():
        return jsonify({"detail": "File chưa tồn tại."}), 404
    return send_file(str(target), conditional=True)


@studio_bp.route("/api/studio/jobs/<job_id>/download/<filename>")
def studio_download_output(job_id: str, filename: str):
    safe_name = Path(filename).name
    target = (OUTPUT_DIR / job_id / safe_name).resolve()
    if target.parent != (OUTPUT_DIR / job_id).resolve() or not target.is_file():
        return jsonify({"detail": "File chưa tồn tại."}), 404
    return send_file(str(target), as_attachment=True, download_name=safe_name)


# =============================================================================
# Reusable synchronous helpers for Telegram bot (core/tele/studio_tele_bot.py)
# =============================================================================

def create_and_run_episode1_sync(
    video_url: str,
    *,
    project_name: str = "",
    status_cb: Optional[Any] = None,
) -> dict[str, Any]:
    """Tạo 1 project mới từ link và chạy liền Full 4 bước (KHÔNG tự gửi video lên Telegram)."""
    _load_projects()
    saved_cfg = load_studio_config()
    whisper_model = str(saved_cfg.get("whisper_model") or "small")
    duration_preset = str(saved_cfg.get("duration_preset") or "60-90")
    cookie_browser = str(saved_cfg.get("cookie_browser") or "")
    target_min, target_max = (180.0, 300.0) if duration_preset == "180-300" else (60.0, 90.0)

    job_id = uuid.uuid4().hex[:10]
    (TEMP_DIR / job_id).mkdir(parents=True, exist_ok=True)
    now_ts = int(time.time())
    clean_name = (project_name or "").strip()[:150]

    with _JOBS_LOCK:
        _JOBS[job_id] = {
            "job_id": job_id,
            "title": clean_name or video_url[:80],
            "custom_title": bool(clean_name),
            "created_at": now_ts,
            "updated_at": now_ts,
            "status": "queued",
            "current_step": 1,
            "stages": {
                "download": "pending",
                "select_clips": "pending",
                "vietsub": "pending",
                "dub_export": "pending",
            },
            "progress": 5,
            "error": "",
            "source_video": "",
            "video_info": {},
            "clips": [],
            "merged_videos": [],
            "logs": [f"[{time.strftime('%H:%M:%S')}] [Telegram] Khởi tạo project {job_id}."],
            "config": {
                "video_url": video_url.strip(),
                "cookie_browser": cookie_browser,
                "cookies_file": "",
                "whisper_model": whisper_model,
                "duration_preset": duration_preset,
                "target_min": target_min,
                "target_max": target_max,
                "enable_translate": True,
            },
        }
        _save_projects_unlocked()

    if status_cb:
        status_cb("⏳ [1/4] Đang tải video Tập 1...")
    _run_step1_download(job_id)
    with _JOBS_LOCK:
        if _JOBS[job_id].get("status") == "error":
            raise RuntimeError(_JOBS[job_id].get("error") or "Lỗi Bước 1 (Tải video)")

    if status_cb:
        status_cb("⏳ [2/4] Đang tách thoại Whisper & chọn phân đoạn hay nhất...")
    _run_step2_select_clips(job_id, whisper_model, duration_preset)
    with _JOBS_LOCK:
        if _JOBS[job_id].get("status") == "error":
            raise RuntimeError(_JOBS[job_id].get("error") or "Lỗi Bước 2 (Chọn đoạn)")

    if status_cb:
        status_cb("⏳ [3/4] Đang dịch Vietsub & phân vai lồng tiếng (Antigravity Bridge)...")
    _run_step3_vietsub(job_id, [])
    with _JOBS_LOCK:
        if _JOBS[job_id].get("status") == "error":
            raise RuntimeError(_JOBS[job_id].get("error") or "Lỗi Bước 3 (Vietsub)")

    if status_cb:
        status_cb("⏳ [4/4] Đang thuyết minh ElevenLabs & render Karaoke Vietsub...")
    render_cfg = {
        "aspect_ratio": saved_cfg.get("aspect_ratio", "9:16"),
        "sub_style": saved_cfg.get("sub_style", "fb_bold_outline"),
        "burn_subtitles": saved_cfg.get("burn_subtitles", True),
        "use_translated_sub": True,
        "enable_tts": saved_cfg.get("enable_tts", True),
        "tts_engine": saved_cfg.get("tts_engine", "elevenlabs_api"),
        "elevenlabs_voice": saved_cfg.get("elevenlabs_voice_id", ""),
        "elevenlabs_model_id": saved_cfg.get("elevenlabs_model_id", "eleven_flash_v2_5"),
        "auto_role_voices": saved_cfg.get("auto_role_voices", True),
        "auto_send_telegram_approve": False,  # Khoan gửi — để Telegram hỏi dừng hay làm tiếp
        "merge_position": saved_cfg.get("merge_position", "none"),
        "merge_video_path": saved_cfg.get("merge_video_path", ""),
    }
    _run_render_pipeline(job_id, [], render_cfg)
    with _JOBS_LOCK:
        if _JOBS[job_id].get("status") == "error":
            raise RuntimeError(_JOBS[job_id].get("error") or "Lỗi Bước 4 (Thuyết minh & Render)")
        return dict(_JOBS[job_id])


def add_and_run_next_episode_sync(
    job_id: str,
    video_url: str,
    *,
    status_cb: Optional[Any] = None,
) -> dict[str, Any]:
    """Thêm Tập tiếp theo vào project đang làm và chạy liền 4 bước (KHÔNG tự gửi video lên Telegram)."""
    _load_projects()
    saved_cfg = load_studio_config()
    with _JOBS_LOCK:
        if job_id not in _JOBS:
            raise RuntimeError(f"Không tìm thấy project {job_id}.")
        next_idx = max([int(c.get("index", 0)) for c in _JOBS[job_id].get("clips", [])], default=0) + 1

    if status_cb:
        status_cb(f"⏳ [Tập {next_idx}] Đang chạy 4 bước (Tải → Whisper → Vietsub → ElevenLabs + Karaoke)...")

    # Đảm bảo không tự gửi Telegram giữa chừng
    _run_add_episode_pipeline(job_id, video_url=video_url.strip(), run_all_steps=True)
    with _JOBS_LOCK:
        if _JOBS[job_id].get("status") == "error":
            raise RuntimeError(_JOBS[job_id].get("error") or f"Lỗi xử lý Tập {next_idx}")
        return dict(_JOBS[job_id])


def merge_all_rendered_clips_sync(job_id: str) -> tuple[Path, dict[str, Any]]:
    """Ghép toàn bộ các tập đã xuất trong project thành 1 video duy nhất để gửi duyệt đăng Fanpage."""
    _load_projects()
    with _JOBS_LOCK:
        job = _JOBS.get(job_id)
        if not job:
            raise RuntimeError(f"Không tìm thấy project {job_id}.")
        rendered = [dict(c) for c in job.get("clips", []) if c.get("rendered")]
        job_title = str(job.get("title") or job_id)

    if len(rendered) < 2:
        raise RuntimeError("Cần ít nhất 2 tập đã xuất để ghép.")

    indices = [int(c["index"]) for c in rendered]
    src_paths: list[Path] = []
    total_dur = 0.0
    for c in rendered:
        p = OUTPUT_DIR / job_id / str(c.get("filename") or f"clip_{int(c['index']):02d}.mp4")
        if not p.is_file():
            raise RuntimeError(f"Thiếu file {p.name}.")
        src_paths.append(p)
        total_dur += float(c.get("duration") or 0.0)

    tag = "_".join(str(i) for i in indices)
    out_name = f"merged_tap_{tag}.mp4"
    out_mp4 = OUTPUT_DIR / job_id / out_name
    ep_label = " + ".join(f"Tập {i}" for i in indices)
    caption = (
        f"🎬 {ep_label} | {job_title}\n\n"
        "Trọn bộ các tập nối tiếp siêu cuốn — follow trang để đón xem tập tiếp theo nhé 👇\n\n"
        "#hoathinhhai #haihuoc #videogiaitri #reelsfb #fanpage"
    )

    from core.video_merger import merge_videos

    merge_videos(src_paths, dst=out_mp4, crop_veo=False)
    size_mb = round(out_mp4.stat().st_size / 1024 / 1024, 2)
    record = {
        "filename": out_name,
        "clip_indices": indices,
        "duration": round(total_dur, 1),
        "size_mb": size_mb,
        "caption": caption,
        "created_at": int(time.time()),
    }
    with _JOBS_LOCK:
        merged_list = list(_JOBS[job_id].get("merged_videos") or [])
        merged_list = [m for m in merged_list if m.get("filename") != out_name]
        merged_list.insert(0, record)
        _JOBS[job_id]["merged_videos"] = merged_list[:10]
        _save_projects_unlocked()
    return out_mp4, record


def rename_project_sync(job_id: str, new_title: str) -> str:
    """Đổi tên phim / dự án từ Telegram."""
    _load_projects()
    clean = (new_title or "").strip()[:150]
    if not clean:
        raise ValueError("Tên phim không được trống.")
    with _JOBS_LOCK:
        job = _JOBS.get(job_id)
        if not job:
            raise RuntimeError(f"Không tìm thấy project {job_id}.")
        job["title"] = clean
        job["custom_title"] = True
        job["updated_at"] = int(time.time())
        _save_projects_unlocked()
    return clean
