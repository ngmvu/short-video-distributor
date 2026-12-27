"""Merge multiple videos into one, with optional Veo logo crop (1080p), Antigravity-picked meme,
and YouTube intro/outro.

- merge_videos: normalizes all clips to Full HD 1080p (1080×1920 portrait / 1920×1080 landscape by
  default) + first clip's fps + 48 kHz stereo audio (inserting silence for clips without audio) and
  concatenates them into storage/downloads/. When `crop_veo=True`, cuts the bottom Veo watermark
  off each non-cropped clip in the same ffmpeg pass while keeping the exact 1080p frame.
- apply_veo_crop: cuts the bottom Veo watermark off a merged video while keeping 1080×1920 (or
  1920×1080 for landscape) with no black bars.
- apply_antigravity_meme: asks local Antigravity to WATCH the merged video, pick the funniest /
  most engaging moment + matching meme from 🎭 Kho meme, snaps to the nearest audio pause, and
  splices the meme in via core.meme_library.insert_meme.
- apply_youtube_intro: appends the cleaned YouTube subscribe clip via core.youtube.outro.append_outro
  (or prepends YOUTUBE_INTRO_FILE when configured).
"""
from __future__ import annotations

import logging
import os
import random
import secrets
import subprocess
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any

from core.config import DOWNLOADS_DIR, ROOT_DIR

LOGGER = logging.getLogger("short_video_distributor.video_merger")
DEFAULT_PORTRAIT_SIZE = (1080, 1920)
DEFAULT_LANDSCAPE_SIZE = (1920, 1080)


class MergeError(RuntimeError):
    """Raised when merging videos or applying post-merge edits fails."""


def resolve_output_size(
    width: int, height: int, target_size: tuple[int, int] | None = None
) -> tuple[int, int]:
    """Full HD 1080p frame matching the source orientation (1080×1920 portrait / 1920×1080 landscape),
    or an explicit even `target_size` when provided."""
    if target_size is not None:
        return max(2, int(target_size[0]) & ~1), max(2, int(target_size[1]) & ~1)
    return DEFAULT_LANDSCAPE_SIZE if width > height else DEFAULT_PORTRAIT_SIZE


def _default_output_path(prefix: str = "merged", suffix: str = "") -> Path:
    DOWNLOADS_DIR.mkdir(parents=True, exist_ok=True)
    stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
    return DOWNLOADS_DIR / f"{prefix}_{stamp}_{secrets.token_hex(3)}{suffix}.mp4"


def _clip_video_filter(
    src_w: int,
    src_h: int,
    out_w: int,
    out_h: int,
    fps: str,
    *,
    crop_pct: float = 0.0,
) -> str:
    """Build per-clip video filter: optional Veo bottom crop + Lanczos scale to exact `out_w×out_h`."""
    same_aspect = abs((src_w / max(1, src_h)) - (out_w / max(1, out_h))) < 0.05
    steps: list[str] = []
    if crop_pct > 0:
        crop_h = max(2, int(round(src_h * (1.0 - crop_pct / 100.0))) & ~1)
        ref_ratio = (out_w / out_h) if same_aspect else (src_w / max(1, src_h))
        crop_w = max(2, min(src_w, int(round(crop_h * ref_ratio)) & ~1))
        crop_x = max(0, ((src_w - crop_w) // 2) & ~1)
        steps.append(f"crop={crop_w}:{crop_h}:{crop_x}:0")
    if same_aspect:
        steps.append(f"scale={out_w}:{out_h}:flags=lanczos")
    else:
        steps.append(
            f"scale={out_w}:{out_h}:force_original_aspect_ratio=decrease:flags=lanczos,"
            f"pad={out_w}:{out_h}:(ow-iw)/2:(oh-ih)/2"
        )
    steps.append(f"setsar=1,fps={fps},format=yuv420p")
    return ",".join(steps)


def merge_videos(
    clips: list[Path],
    dst: Path | None = None,
    *,
    crop_veo: bool = False,
    crop_pct: float | None = None,
    target_size: tuple[int, int] | None = None,
) -> Path:
    """Concatenate 2+ video files into one 1080p MP4 (1080×1920 portrait / 1920×1080 landscape).

    When `crop_veo=True`, crops the bottom Veo watermark off each clip (unless already `-noveo`)
    and scales directly to the exact 1080p frame in a single pass with no black bars.
    """
    from core.youtube.outro import OutroError, _probe
    from core.watermark import CROP_SUFFIX, is_veo_cropped, veo_crop_pct

    resolved = [Path(c) for c in clips]
    if len(resolved) < 2:
        raise MergeError("Cần ít nhất 2 video để ghép.")
    for clip in resolved:
        if not clip.is_file():
            raise MergeError(f"Không tìm thấy file video: {clip.name}")

    infos: list[dict[str, Any]] = []
    for clip in resolved:
        try:
            infos.append(_probe(clip))
        except OutroError as exc:
            raise MergeError(str(exc)) from exc

    pct = 0.0
    if crop_veo:
        pct = veo_crop_pct() if crop_pct is None else max(0.0, min(20.0, float(crop_pct)))

    if dst is not None:
        dst = Path(dst)
    else:
        dst = _default_output_path("merged", suffix=CROP_SUFFIX if pct > 0 else "")
    dst.parent.mkdir(parents=True, exist_ok=True)

    base = infos[0]
    w, h = resolve_output_size(base["width"], base["height"], target_size)
    fps = base["fps"]
    audio_fmt = "aresample=48000,aformat=sample_fmts=fltp:channel_layouts=stereo"

    parts: list[str] = []
    concat_inputs: list[str] = []
    for index, (clip, info) in enumerate(zip(resolved, infos)):
        clip_pct = pct if (pct > 0 and not is_veo_cropped(clip)) else 0.0
        vf = _clip_video_filter(info["width"], info["height"], w, h, fps, crop_pct=clip_pct)
        parts.append(f"[{index}:v]{vf}[v{index}]")
        if info["has_audio"]:
            parts.append(f"[{index}:a]{audio_fmt}[a{index}]")
        else:
            dur = max(0.1, float(info.get("duration") or 0.1))
            parts.append(f"anullsrc=r=48000:cl=stereo,atrim=duration={dur:.3f}[a{index}]")
        concat_inputs.append(f"[v{index}][a{index}]")
    parts.append(f"{''.join(concat_inputs)}concat=n={len(infos)}:v=1:a=1[v][a]")

    tmp = dst.with_name(dst.stem + ".part.mp4")
    cmd = ["ffmpeg", "-v", "error", "-y"]
    for clip in resolved:
        cmd.extend(["-i", str(clip)])
    cmd.extend([
        "-filter_complex", ";".join(parts),
        "-map", "[v]", "-map", "[a]",
        "-c:v", "libx264", "-crf", os.getenv("WATERMARK_CRF", "16"), "-preset", "medium",
        "-c:a", "aac", "-b:a", "192k", "-movflags", "+faststart", str(tmp),
    ])
    try:
        proc = subprocess.run(cmd, capture_output=True, timeout=900)
        if proc.returncode != 0 or not tmp.is_file():
            raise MergeError(f"ffmpeg ghép video lỗi: {proc.stderr.decode(errors='replace')[-300:]}")
        tmp.replace(dst)
    except subprocess.TimeoutExpired as exc:
        raise MergeError("Ghép video quá thời gian chờ (ffmpeg timeout).") from exc
    except OSError as exc:
        raise MergeError(f"Không chạy được ffmpeg: {exc}") from exc
    finally:
        tmp.unlink(missing_ok=True)

    total_dur = sum(float(i.get("duration") or 0) for i in infos)
    LOGGER.info(
        "Đã ghép %d video thành %s (%dx%d%s, ~%.1fs).",
        len(resolved), dst.name, w, h, f", cắt logo Veo {pct:.1f}%" if pct > 0 else "", total_dur,
    )
    return dst


def apply_veo_crop(
    video: Path,
    dst: Path | None = None,
    *,
    crop_pct: float | None = None,
    target_size: tuple[int, int] | None = None,
) -> Path:
    """Cut the bottom Veo watermark off `video` while keeping exact 1080p (1080×1920 / 1920×1080)."""
    from core.youtube.outro import OutroError, _probe
    from core.watermark import WatermarkError, crop_veo_logo

    video = Path(video)
    if not video.is_file():
        raise MergeError(f"Không tìm thấy video: {video.name}")
    try:
        info = _probe(video)
        out_size = resolve_output_size(info["width"], info["height"], target_size)
        return crop_veo_logo(video, dst=dst, crop_pct=crop_pct, target_size=out_size)
    except (OutroError, WatermarkError) as exc:
        raise MergeError(str(exc)) from exc


def apply_antigravity_meme(
    video: Path,
    dst: Path | None = None,
    title: str = "",
) -> tuple[Path, dict[str, Any]]:
    """Ask Antigravity to WATCH `video`, pick the best moment + meme from 🎭 Kho meme, and splice it in."""
    from core import antigravity_bridge as ag
    from core import meme_library as ml
    from core.youtube.outro import OutroError, _probe

    video = Path(video)
    if not video.is_file():
        raise MergeError(f"Không tìm thấy video: {video.name}")
    memes = ml.list_memes()
    if not memes:
        raise MergeError("Kho meme đang trống — hãy thêm meme bằng /meme trước.")
    if not ag.is_bridge_configured():
        raise MergeError(
            "Antigravity chưa kết nối (storage/antigravity_bridge.json) — hãy mở Antigravity IDE trên máy chủ."
        )
    try:
        duration = float(_probe(video)["duration"])
    except OutroError as exc:
        raise MergeError(str(exc)) from exc
    if duration <= 0.5:
        raise MergeError("Video quá ngắn để chèn meme.")

    gaps = ml.pauses(video)
    idea = {"title": title or video.stem}
    try:
        answer = ag.find_funniest_moment_with_antigravity(
            video,
            duration,
            idea,
            memes,
            script_text=f"Tiêu đề: {idea['title']} (video tự ghép, hãy xem trực tiếp video để chọn đoạn hay/hài nhất)",
            pauses_list=gaps,
        )
    except Exception as exc:  # noqa: BLE001
        raise MergeError(f"Antigravity chưa phân tích được video để chèn meme: {exc}") from exc

    raw_seconds = answer.get("seconds")
    try:
        seconds = float(raw_seconds)
    except (TypeError, ValueError) as exc:
        raise MergeError(f"Antigravity trả mốc thời gian không hợp lệ: {raw_seconds!r}") from exc
    if not 0.5 <= seconds <= duration + 0.5:
        seconds = max(0.5, min(duration, seconds))

    at = round(min(ml.snap_to_pause(seconds, gaps), duration), 2)
    meme = next((m for m in memes if m["id"] == answer.get("meme_id")), None) or random.choice(memes)
    reason = str(answer.get("reason") or "đoạn hay nhất theo Antigravity").strip()[:300]

    try:
        out = ml.insert_meme(video, ml.meme_path(meme), at, dst=dst)
    except ml.MemeError as exc:
        raise MergeError(str(exc)) from exc
    ml.mark_used(meme["id"])
    return out, {
        "meme": meme,
        "meme_id": meme["id"],
        "meme_name": meme["name"],
        "at": at,
        "reason": reason,
        "source": "antigravity",
    }


def find_youtube_intro_source() -> Path | None:
    """Optional dedicated intro clip configured via YOUTUBE_INTRO_FILE (prepended when set)."""
    configured = (os.getenv("YOUTUBE_INTRO_FILE") or "").strip().strip('"')
    if not configured:
        return None
    path = Path(configured)
    path = path if path.is_absolute() else ROOT_DIR / path
    return path if path.is_file() else None


def apply_youtube_intro(video: Path, dst: Path | None = None) -> tuple[Path, str]:
    """Attach the YouTube intro/outro clip to `video`.

    If `YOUTUBE_INTRO_FILE` is configured, prepends that intro clip; otherwise appends the
    cleaned YouTube subscribe clip (`core.youtube.outro.append_outro`). Returns `(output_path, kind)`.
    """
    from core.youtube.outro import OutroError, append_outro

    video = Path(video)
    if not video.is_file():
        raise MergeError(f"Không tìm thấy video: {video.name}")

    intro_src = find_youtube_intro_source()
    if intro_src is not None:
        target = dst or video.with_name(f"{video.stem}-intro.mp4")
        return merge_videos([intro_src, video], dst=target), "intro"

    try:
        out = append_outro(video, dst=dst)
    except OutroError as exc:
        raise MergeError(str(exc)) from exc
    return out, "outro"


@dataclass(frozen=True)
class AspectConvertResult:
    output: Path
    target_aspect: str  # "9:16" | "16:9"
    width: int
    height: int
    src_width: int
    src_height: int


_NVENC_AVAILABLE: bool | None = None


def _has_nvenc() -> bool:
    """Return True if h264_nvenc actually opens on this machine's NVIDIA driver (cached)."""
    global _NVENC_AVAILABLE
    if _NVENC_AVAILABLE is not None:
        return _NVENC_AVAILABLE
    try:
        proc = subprocess.run(
            [
                "ffmpeg", "-v", "error", "-f", "lavfi",
                "-i", "color=black:s=256x256:d=0.1",
                "-c:v", "h264_nvenc", "-preset", "p4", "-cq", "20",
                "-f", "null", "-",
            ],
            capture_output=True,
            timeout=10,
        )
        _NVENC_AVAILABLE = proc.returncode == 0
    except Exception:  # noqa: BLE001
        _NVENC_AVAILABLE = False
    return _NVENC_AVAILABLE


def convert_aspect_ratio_blur(
    video: Path,
    target_aspect: str = "auto",
    dst: Path | None = None,
    *,
    blur_sigma: float = 24.0,
) -> AspectConvertResult:
    """Convert a video between 16:9 and 9:16 WITHOUT cropping the foreground.

    Fills top/bottom (16:9 -> 9:16) or left/right (9:16 -> 16:9) margins with a smooth
    blurred, subtly darkened copy of the video itself at Full HD 1080p.
    Blurs the background at 1/4 resolution before upscaling so it runs ~15-20x faster
    without overloading CPU/RAM even on long 300+ MB videos.
    `target_aspect`: "9:16", "16:9", or "auto" (flips landscape -> 9:16 and portrait -> 16:9).
    """
    from core.youtube.outro import OutroError, _probe

    video = Path(video)
    if not video.is_file():
        raise MergeError(f"Không tìm thấy video: {video.name}")
    try:
        info = _probe(video)
    except OutroError as exc:
        raise MergeError(str(exc)) from exc

    src_w = int(info["width"])
    src_h = int(info["height"])
    norm = str(target_aspect or "auto").strip().lower().replace("x", ":").replace("/", ":")
    if norm in ("9:16", "portrait", "vertical", "shorts", "doc", "916"):
        chosen = "9:16"
        out_w, out_h = DEFAULT_PORTRAIT_SIZE
        suffix = "-9x16"
    elif norm in ("16:9", "landscape", "horizontal", "wide", "ngang", "169"):
        chosen = "16:9"
        out_w, out_h = DEFAULT_LANDSCAPE_SIZE
        suffix = "-16x9"
    elif norm == "auto":
        if src_w >= src_h:
            chosen = "9:16"
            out_w, out_h = DEFAULT_PORTRAIT_SIZE
            suffix = "-9x16"
        else:
            chosen = "16:9"
            out_w, out_h = DEFAULT_LANDSCAPE_SIZE
            suffix = "-16x9"
    else:
        raise MergeError(f"Tỉ lệ khung không hỗ trợ: {target_aspect!r} (chỉ hỗ trợ 9:16, 16:9 hoặc auto).")

    if dst is not None:
        out = Path(dst)
    else:
        DOWNLOADS_DIR.mkdir(parents=True, exist_ok=True)
        out = DOWNLOADS_DIR / f"{video.stem}{suffix}.mp4"
    out.parent.mkdir(parents=True, exist_ok=True)

    # Blur at 1/4 resolution (e.g. 270x480 / 480x270) with O(1) boxblur then upscale:
    # visually identical smooth blurred border, ~15-20x lighter on CPU & RAM.
    bg_w = max(64, (out_w // 4) & ~1)
    bg_h = max(64, (out_h // 4) & ~1)
    box_radius = max(3, min(16, int(round(float(blur_sigma) / 4.0))))
    filter_complex = (
        f"[0:v]split=2[bg][fg];"
        f"[bg]scale={bg_w}:{bg_h}:force_original_aspect_ratio=increase:flags=fast_bilinear,"
        f"crop={bg_w}:{bg_h},boxblur={box_radius}:2,eq=brightness=-0.06:saturation=1.05,"
        f"scale={out_w}:{out_h}:flags=bilinear,setsar=1[bgblur];"
        f"[fg]scale={out_w}:{out_h}:force_original_aspect_ratio=decrease:flags=bicubic,setsar=1[fgfit];"
        f"[bgblur][fgfit]overlay=(W-w)/2:(H-h)/2:shortest=1,format=yuv420p[v]"
    )

    tmp = out.with_name(out.stem + ".part.mp4")
    cpu_threads = max(2, (os.cpu_count() or 4) - 2)
    cmd = [
        "ffmpeg", "-v", "error", "-y",
        "-threads", str(cpu_threads),
        "-i", str(video),
        "-filter_complex", filter_complex,
        "-map", "[v]",
    ]
    if info.get("has_audio"):
        if video.suffix.lower() in (".mp4", ".m4v"):
            cmd.extend(["-map", "0:a?", "-c:a", "copy"])
        else:
            cmd.extend(["-map", "0:a?", "-c:a", "aac", "-b:a", "192k"])
    if _has_nvenc():
        cmd.extend(["-c:v", "h264_nvenc", "-preset", "p4", "-cq", "20"])
    else:
        cmd.extend([
            "-c:v", "libx264",
            "-crf", os.getenv("ASPECT_CRF", "18"),
            "-preset", os.getenv("ASPECT_PRESET", "veryfast"),
            "-threads", str(cpu_threads),
        ])
    cmd.extend(["-movflags", "+faststart", str(tmp)])

    timeout_s = max(900, int(float(info.get("duration") or 0) * 3))
    try:
        proc = subprocess.run(cmd, capture_output=True, timeout=timeout_s)
        if proc.returncode != 0 or not tmp.is_file():
            raise MergeError(f"ffmpeg đổi khung hình lỗi: {proc.stderr.decode(errors='replace')[-300:]}")
        tmp.replace(out)
    except subprocess.TimeoutExpired as exc:
        raise MergeError("Đổi khung hình quá thời gian chờ (ffmpeg timeout).") from exc
    except OSError as exc:
        raise MergeError(f"Không chạy được ffmpeg: {exc}") from exc
    finally:
        tmp.unlink(missing_ok=True)

    LOGGER.info(
        "Đã đổi khung hình %s (%dx%d → %dx%d %s, mờ viền không cắt ảnh): %s",
        video.name, src_w, src_h, out_w, out_h, chosen, out.name,
    )
    return AspectConvertResult(
        output=out,
        target_aspect=chosen,
        width=out_w,
        height=out_h,
        src_width=src_w,
        src_height=src_h,
    )
