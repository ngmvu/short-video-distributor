"""Merge multiple videos into one, with optional Antigravity-picked meme & YouTube intro/outro.

- merge_videos: normalizes all clips to the first clip's resolution/fps + 48 kHz stereo audio
  (inserting silence for clips without audio) and concatenates them into storage/downloads/.
- apply_antigravity_meme: asks local Antigravity to WATCH the merged video, pick the funniest /
  most engaging moment + matching meme from 🎭 Kho meme, snaps to the nearest audio pause, and
  splices the meme in via core.meme_library.insert_meme.
- apply_youtube_intro: appends the cleaned YouTube subscribe clip via core.outro.append_outro
  (or prepends YOUTUBE_INTRO_FILE when configured).
"""
from __future__ import annotations

import logging
import os
import random
import secrets
import subprocess
from datetime import datetime
from pathlib import Path
from typing import Any

from core.config import DOWNLOADS_DIR, ROOT_DIR

LOGGER = logging.getLogger("short_video_distributor.video_merger")


class MergeError(RuntimeError):
    """Raised when merging videos or applying post-merge edits fails."""


def _default_output_path(prefix: str = "merged") -> Path:
    DOWNLOADS_DIR.mkdir(parents=True, exist_ok=True)
    stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
    return DOWNLOADS_DIR / f"{prefix}_{stamp}_{secrets.token_hex(3)}.mp4"


def merge_videos(clips: list[Path], dst: Path | None = None) -> Path:
    """Concatenate 2+ video files into one MP4 normalized to the first clip's size & fps."""
    from core.outro import OutroError, _probe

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

    dst = Path(dst) if dst is not None else _default_output_path("merged")
    dst.parent.mkdir(parents=True, exist_ok=True)

    base = infos[0]
    w, h, fps = base["width"], base["height"], base["fps"]
    fit = (
        f"scale={w}:{h}:force_original_aspect_ratio=decrease,"
        f"pad={w}:{h}:(ow-iw)/2:(oh-ih)/2,setsar=1,fps={fps},format=yuv420p"
    )
    audio_fmt = "aresample=48000,aformat=sample_fmts=fltp:channel_layouts=stereo"

    parts: list[str] = []
    concat_inputs: list[str] = []
    for index, info in enumerate(infos):
        parts.append(f"[{index}:v]{fit}[v{index}]")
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
    LOGGER.info("Đã ghép %d video thành %s (~%.1fs).", len(resolved), dst.name, total_dur)
    return dst


def apply_antigravity_meme(
    video: Path,
    dst: Path | None = None,
    title: str = "",
) -> tuple[Path, dict[str, Any]]:
    """Ask Antigravity to WATCH `video`, pick the best moment + meme from 🎭 Kho meme, and splice it in."""
    from core import antigravity_bridge as ag
    from core import meme_library as ml
    from core.outro import OutroError, _probe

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
    cleaned YouTube subscribe clip (`core.outro.append_outro`). Returns `(output_path, kind)`.
    """
    from core.outro import OutroError, append_outro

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
