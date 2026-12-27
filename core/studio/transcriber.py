"""Tách audio bằng FFmpeg, nhận diện thoại bằng faster-whisper (auto CUDA / CPU int8) và xuất SRT."""
from __future__ import annotations

import ctypes
import os
import subprocess
from pathlib import Path
from typing import Any, Callable, Optional

import ctranslate2
from faster_whisper import WhisperModel

_MODEL_CACHE: dict[tuple[str, str, str], WhisperModel] = {}


def _cuda_libs_available() -> bool:
    """Trên Windows kiểm tra cublas64_12.dll thực sự load được trước khi dùng CUDA."""
    if os.name != "nt":
        return True
    try:
        ctypes.WinDLL("cublas64_12.dll")
        return True
    except OSError:
        return False


def detect_whisper_device(preferred: str = "") -> tuple[str, str]:
    """Tự động phát hiện GPU CUDA (có đủ cublas64_12.dll); fallback CPU int8 nếu thiếu."""
    from core.studio.config import load_studio_config

    pref = (preferred or str(load_studio_config().get("whisper_device") or "auto")).strip().lower()
    if pref == "cpu":
        return "cpu", "int8"
    if pref == "cuda":
        if _cuda_libs_available():
            return "cuda", "float16"
        return "cpu", "int8"
    try:
        if ctranslate2.get_cuda_device_count() > 0 and _cuda_libs_available():
            return "cuda", "float16"
    except Exception:
        pass
    return "cpu", "int8"


def _get_model(model_size: str, device: str, compute_type: str) -> WhisperModel:
    key = (model_size, device, compute_type)
    if key not in _MODEL_CACHE:
        _MODEL_CACHE[key] = WhisperModel(model_size, device=device, compute_type=compute_type)
    return _MODEL_CACHE[key]


def extract_audio_wav(video_path: Path, dst_wav: Path) -> Path:
    """Dùng FFmpeg tách audio mono 16kHz chuẩn cho Whisper."""
    dst_wav.parent.mkdir(parents=True, exist_ok=True)
    cmd = [
        "ffmpeg", "-v", "error", "-y",
        "-i", str(video_path),
        "-vn", "-acodec", "pcm_s16le", "-ar", "16000", "-ac", "1",
        str(dst_wav),
    ]
    proc = subprocess.run(cmd, capture_output=True, text=True, timeout=600)
    if proc.returncode != 0 or not dst_wav.is_file():
        raise RuntimeError(f"FFmpeg tách audio thất bại: {proc.stderr[-300:]}")
    return dst_wav


def format_srt_time(seconds: float) -> str:
    ms_total = max(0, int(round(seconds * 1000)))
    h = ms_total // 3_600_000
    m = (ms_total % 3_600_000) // 60_000
    s = (ms_total % 60_000) // 1000
    ms = ms_total % 1000
    return f"{h:02d}:{m:02d}:{s:02d},{ms:03d}"


def write_srt(segments: list[dict], dst_srt: Path, text_key: str = "text") -> Path:
    """Xuất danh sách segment thành file .srt."""
    dst_srt.parent.mkdir(parents=True, exist_ok=True)
    lines: list[str] = []
    for idx, seg in enumerate(segments, start=1):
        txt = (seg.get(text_key) or seg.get("text") or "").strip()
        if not txt:
            continue
        lines.append(str(idx))
        lines.append(f"{format_srt_time(float(seg['start']))} --> {format_srt_time(float(seg['end']))}")
        lines.append(txt)
        lines.append("")
    dst_srt.write_text("\n".join(lines), encoding="utf-8")
    return dst_srt


def transcribe_video(
    video_path: Path,
    temp_dir: Path,
    *,
    model_size: str = "small",
    language: Optional[str] = None,
    log_cb: Optional[Callable[[str], None]] = None,
) -> tuple[list[dict], Path, dict]:
    """Chạy full bước tách audio -> Whisper -> xuất original.srt."""
    wav_path = temp_dir / "audio_16k.wav"
    if log_cb:
        log_cb("Đang tách audio từ video bằng FFmpeg...")
    extract_audio_wav(video_path, wav_path)

    device, compute_type = detect_whisper_device()
    if log_cb:
        log_cb(f"Đang nạp faster-whisper ({model_size} | {device}/{compute_type})...")
    model = _get_model(model_size, device, compute_type)

    if log_cb:
        log_cb("Đang nhận diện lời thoại kèm timestamp...")

    def _run_transcribe(m: WhisperModel) -> tuple[list[dict], Any]:
        raw_segments, info_obj = m.transcribe(
            str(wav_path),
            language=language or None,
            vad_filter=True,
            vad_parameters={"min_silence_duration_ms": 400},
            beam_size=5,
        )
        items: list[dict] = []
        for idx, seg in enumerate(raw_segments, start=1):
            txt = (seg.text or "").strip()
            if not txt:
                continue
            items.append({
                "id": idx,
                "start": round(float(seg.start), 3),
                "end": round(float(seg.end), 3),
                "text": txt,
                "vi_text": txt,
            })
        return items, info_obj

    try:
        segments, info = _run_transcribe(model)
    except RuntimeError as exc:
        low = str(exc).lower()
        if device == "cuda" and any(k in low for k in ("cublas", "cudnn", "cuda", "dll")):
            if log_cb:
                log_cb(f"⚠️ CUDA thiếu thư viện ({exc}) → tự chuyển sang CPU (int8)...")
            device, compute_type = "cpu", "int8"
            model = _get_model(model_size, device, compute_type)
            segments, info = _run_transcribe(model)
        else:
            raise

    srt_path = write_srt(segments, temp_dir / "original.srt", text_key="text")
    meta = {
        "language": getattr(info, "language", "unknown"),
        "language_probability": round(float(getattr(info, "language_probability", 0.0)), 3),
        "duration": round(float(getattr(info, "duration", 0.0)), 2),
        "device": f"{device}/{compute_type}",
    }
    if log_cb:
        log_cb(f"Nhận diện xong {len(segments)} câu thoại (ngôn ngữ: {meta['language']}, tổng {meta['duration']}s).")
    return segments, srt_path, meta
