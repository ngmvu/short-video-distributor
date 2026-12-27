"""Flask Blueprint cho FB Clip Studio (/studio và /api/studio/*), chạy nền bằng ThreadPoolExecutor."""
from __future__ import annotations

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
from core.studio.clip_planner import plan_clips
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
for _d in (INPUT_DIR, TEMP_DIR, OUTPUT_DIR):
    _d.mkdir(parents=True, exist_ok=True)

studio_bp = Blueprint("studio", __name__)
_executor = ThreadPoolExecutor(max_workers=2)
_JOBS: dict[str, dict[str, Any]] = {}
_JOBS_LOCK = threading.Lock()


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
        if progress is not None:
            job["progress"] = progress
        if status is not None:
            job["status"] = status


def _run_analysis_pipeline(job_id: str) -> None:
    with _JOBS_LOCK:
        job = _JOBS[job_id]
        cfg = dict(job["config"])

    job_temp = TEMP_DIR / job_id
    job_out = OUTPUT_DIR / job_id
    job_temp.mkdir(parents=True, exist_ok=True)
    job_out.mkdir(parents=True, exist_ok=True)

    try:
        video_path = Path(job["source_video"]) if job.get("source_video") else None
        if video_path is None:
            _log(job_id, "Bắt đầu tải video từ link qua yt-dlp...", progress=10, status="downloading")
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
                job["title"] = dl_meta.get("title") or video_path.stem

        info = probe_video_info(video_path)
        _log(
            job_id,
            f"Video nguồn: {video_path.name} ({info['width']}x{info['height']}, {info['duration']:.1f}s)",
            progress=25,
        )

        _log(job_id, "Bắt đầu tách audio & chạy faster-whisper...", progress=35, status="transcribing")
        segments, srt_path, w_meta = transcribe_video(
            video_path,
            job_temp,
            model_size=cfg.get("whisper_model", "small"),
            log_cb=lambda m: _log(job_id, m),
        )
        with _JOBS_LOCK:
            job["whisper_meta"] = w_meta
            job["original_srt"] = srt_path.name

        if cfg.get("enable_translate"):
            _log(job_id, "Đang dịch Vietsub theo văn phong hài/hoạt hình...", progress=62, status="translating")
            segments = translate_segments(segments, log_cb=lambda m: _log(job_id, m))
            write_srt(segments, job_temp / "vietsub.srt", text_key="vi_text")

        _log(job_id, "Đang phân tích Smart Split & sinh caption Fanpage...", progress=82, status="planning")
        clips = plan_clips(
            segments,
            total_duration=info["duration"] or w_meta.get("duration", 0.0),
            target_min=float(cfg.get("target_min", 60)),
            target_max=float(cfg.get("target_max", 90)),
            generate_llm_captions=llm_is_configured(),
            log_cb=lambda m: _log(job_id, m),
        )

        with _JOBS_LOCK:
            job["clips"] = clips
            job["status"] = "ready"
            job["progress"] = 100
        _log(job_id, f"✅ Hoàn tất phân tích! Chia được {len(clips)} clip. Bạn có thể sửa sub/caption rồi bấm Xuất clip.")
    except (DownloadError, Exception) as exc:  # noqa: BLE001
        LOGGER.exception("Studio analysis job %s failed", job_id)
        _log(job_id, f"❌ Lỗi: {exc}", status="error")
        with _JOBS_LOCK:
            _JOBS[job_id]["error"] = str(exc)


def _run_render_pipeline(job_id: str, clip_indices: list[int], render_cfg: dict) -> None:
    with _JOBS_LOCK:
        job = _JOBS[job_id]
        source_video = Path(job["source_video"])
        clips = [dict(c) for c in job["clips"]]

    job_temp = TEMP_DIR / job_id
    job_out = OUTPUT_DIR / job_id
    job_out.mkdir(parents=True, exist_ok=True)

    targets = [c for c in clips if c["index"] in clip_indices] if clip_indices else clips
    if not targets:
        _log(job_id, "⚠️ Không có clip nào được chọn để xuất.", status="ready")
        return

    try:
        _log(job_id, f"Bắt đầu xuất {len(targets)} clip...", progress=10, status="rendering")
        for idx_pos, clip in enumerate(targets, start=1):
            c_idx = clip["index"]
            c_work = job_temp / f"clip_{c_idx:02d}"
            c_work.mkdir(parents=True, exist_ok=True)

            voice_wav = None
            if render_cfg.get("enable_tts") and clip.get("segments"):
                tts_engine = str(render_cfg.get("tts_engine") or ("elevenlabs_mcp" if render_cfg.get("use_elevenlabs") else "edge_tts"))
                _log(job_id, f"Clip #{c_idx}: đang tạo thuyết minh [{tts_engine}] ({render_cfg.get('tts_voice')})...")
                voice_wav = build_clip_voiceover(
                    clip["segments"],
                    clip["duration"],
                    c_work / "tts",
                    voice=render_cfg.get("tts_voice", "vi-VN-HoaiMyNeural"),
                    tts_engine=tts_engine,
                    elevenlabs_voice=str(render_cfg.get("elevenlabs_voice") or ""),
                    use_elevenlabs=bool(render_cfg.get("use_elevenlabs", False)),
                    log_cb=lambda m: _log(job_id, m),
                )

            out_mp4 = job_out / clip["filename"]
            _log(job_id, f"Clip #{c_idx}: đang render FFmpeg ({render_cfg.get('aspect_ratio')}, {render_cfg.get('sub_style')})...")
            render_clip(
                source_video,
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

            size_mb = round(out_mp4.stat().st_size / 1024 / 1024, 2)
            pct = 10 + int((idx_pos / len(targets)) * 90)
            with _JOBS_LOCK:
                for orig in _JOBS[job_id]["clips"]:
                    if orig["index"] == c_idx:
                        orig["rendered"] = True
                        orig["size_mb"] = size_mb
            _log(job_id, f"✅ Đã xuất xong {clip['filename']} ({size_mb} MB)", progress=pct)

        _log(job_id, "🎉 Hoàn tất xuất tất cả clip đã chọn!", progress=100, status="done")
    except Exception as exc:  # noqa: BLE001
        LOGGER.exception("Studio render job %s failed", job_id)
        _log(job_id, f"❌ Lỗi render: {exc}", status="error")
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


@studio_bp.route("/api/studio/jobs", methods=["POST"])
def studio_create_job():
    env = check_environment()
    if not env["ffmpeg"]:
        return jsonify({"detail": "Thiếu FFmpeg trên PATH. Hãy cài đặt FFmpeg trước."}), 400

    video_file = request.files.get("video_file")
    cookies_file = request.files.get("cookies_file")
    video_url = (request.form.get("video_url") or "").strip()
    cookie_browser = (request.form.get("cookie_browser") or "").strip()
    whisper_model = (request.form.get("whisper_model") or "small").strip()
    duration_preset = (request.form.get("duration_preset") or "60-90").strip()
    enable_translate = str(request.form.get("enable_translate", "true")).lower() in ("true", "1", "on", "yes")

    has_upload = bool(video_file and video_file.filename)
    if not has_upload and not video_url:
        return jsonify({"detail": "Hãy chọn file .mp4 hoặc nhập link video."}), 400

    job_id = uuid.uuid4().hex[:10]
    job_temp = TEMP_DIR / job_id
    job_temp.mkdir(parents=True, exist_ok=True)

    saved_video: Optional[Path] = None
    title = video_url[:80]
    if has_upload and video_file is not None:
        saved_video = save_uploaded_file(video_file.stream, video_file.filename or "upload.mp4", INPUT_DIR)
        title = saved_video.stem

    saved_cookie: Optional[Path] = None
    if cookies_file and cookies_file.filename:
        saved_cookie = job_temp / "cookies.txt"
        cookies_file.save(str(saved_cookie))

    target_min, target_max = (180.0, 300.0) if duration_preset == "180-300" else (60.0, 90.0)

    with _JOBS_LOCK:
        _JOBS[job_id] = {
            "job_id": job_id,
            "title": title,
            "status": "queued",
            "progress": 5,
            "error": "",
            "source_video": str(saved_video) if saved_video else "",
            "clips": [],
            "logs": [f"[{time.strftime('%H:%M:%S')}] Đã khởi tạo job {job_id}."],
            "config": {
                "video_url": video_url,
                "cookie_browser": cookie_browser,
                "cookies_file": str(saved_cookie) if saved_cookie else "",
                "whisper_model": whisper_model,
                "target_min": target_min,
                "target_max": target_max,
                "enable_translate": enable_translate,
            },
        }

    _executor.submit(_run_analysis_pipeline, job_id)
    return jsonify({"job_id": job_id})


@studio_bp.route("/api/studio/jobs/<job_id>")
def studio_get_job(job_id: str):
    with _JOBS_LOCK:
        job = _JOBS.get(job_id)
        if not job:
            return jsonify({"detail": "Không tìm thấy job."}), 404
        return jsonify(job)


@studio_bp.route("/api/studio/jobs/<job_id>/clips/<int:clip_index>", methods=["PUT"])
def studio_update_clip(job_id: str, clip_index: int):
    payload = request.get_json(silent=True) or {}
    with _JOBS_LOCK:
        job = _JOBS.get(job_id)
        if not job:
            return jsonify({"detail": "Không tìm thấy job."}), 404
        for clip in job["clips"]:
            if clip["index"] == clip_index:
                clip["caption"] = str(payload.get("caption") or "")
                if isinstance(payload.get("segments"), list):
                    clip["segments"] = payload["segments"]
                return jsonify({"ok": True})
    return jsonify({"detail": "Không tìm thấy clip."}), 404


@studio_bp.route("/api/studio/jobs/<job_id>/render", methods=["POST"])
def studio_start_render(job_id: str):
    payload = request.get_json(silent=True) or {}
    with _JOBS_LOCK:
        job = _JOBS.get(job_id)
        if not job or not job.get("clips"):
            return jsonify({"detail": "Job chưa sẵn sàng để render."}), 400
    clip_indices = [int(x) for x in (payload.get("clip_indices") or [])]
    _executor.submit(_run_render_pipeline, job_id, clip_indices, payload)
    return jsonify({"ok": True})


@studio_bp.route("/api/studio/jobs/<job_id>/download/<filename>")
def studio_download_output(job_id: str, filename: str):
    safe_name = Path(filename).name
    target = (OUTPUT_DIR / job_id / safe_name).resolve()
    if target.parent != (OUTPUT_DIR / job_id).resolve() or not target.is_file():
        return jsonify({"detail": "File chưa tồn tại."}), 404
    return send_file(str(target), as_attachment=True, download_name=safe_name)
