"""Reframe khung hình (Gốc / 9:16 blur / 1:1 / 16:9), tạo phụ đề .ass theo preset, hardsub & trộn voice ducking."""
from __future__ import annotations

import json
import os
import subprocess
from pathlib import Path
from typing import Optional

ASPECT_PRESETS: dict[str, Optional[tuple[int, int]]] = {
    "original": None,
    "9:16": (1080, 1920),
    "1:1": (1080, 1080),
    "16:9": (1920, 1080),
}

# Màu ASS theo định dạng &HAABBGGRR
SUB_STYLES = {
    "fb_bold_outline": {
        "name": "Chữ trắng viền đậm (An toàn Reels)",
        "primary": "&H00FFFFFF",
        "outline_color": "&H00000000",
        "back_color": "&H80000000",
        "border_style": 1,
        "outline": 4,
        "shadow": 2,
        "font_size": 58,
    },
    "fb_glass_box": {
        "name": "Hộp nền tối bán trong suốt",
        "primary": "&H00FFFFFF",
        "outline_color": "&H00000000",
        "back_color": "&H90000000",
        "border_style": 3,
        "outline": 12,
        "shadow": 0,
        "font_size": 52,
    },
    "fb_comic_yellow": {
        "name": "Vàng Vietsub hài nổi bật",
        "primary": "&H0000E5FF",
        "outline_color": "&H00000000",
        "back_color": "&H80000000",
        "border_style": 1,
        "outline": 4,
        "shadow": 2,
        "font_size": 58,
    },
}


def probe_video_info(video_path: Path) -> dict:
    cmd = [
        "ffprobe", "-v", "error",
        "-select_streams", "v:0",
        "-show_entries", "stream=width,height:format=duration",
        "-of", "json", str(video_path),
    ]
    proc = subprocess.run(cmd, capture_output=True, text=True, timeout=30)
    data = json.loads(proc.stdout or "{}")
    stream = (data.get("streams") or [{}])[0]
    fmt = data.get("format") or {}
    return {
        "width": int(stream.get("width") or 1080),
        "height": int(stream.get("height") or 1920),
        "duration": float(fmt.get("duration") or 0.0),
    }


def _ass_time(sec: float) -> str:
    cs = max(0, int(round(sec * 100)))
    h = cs // 360000
    m = (cs % 360000) // 6000
    s = (cs % 6000) // 100
    c = cs % 100
    return f"{h}:{m:02d}:{s:02d}.{c:02d}"


def build_ass_file(
    segments: list[dict],
    dst_ass: Path,
    *,
    play_w: int,
    play_h: int,
    style_key: str = "fb_bold_outline",
    use_translated: bool = True,
) -> Path:
    """Sinh file .ass có safe-zone tránh bị che bởi UI dưới cùng của Facebook."""
    st = SUB_STYLES.get(style_key, SUB_STYLES["fb_bold_outline"])
    margin_v = int(play_h * 0.20) if play_h > play_w else int(play_h * 0.09)
    margin_lr = int(play_w * 0.07)
    font_size = st["font_size"] if play_w >= 1000 else max(34, int(st["font_size"] * play_w / 1080))

    header = f"""[Script Info]
ScriptType: v4.00+
PlayResX: {play_w}
PlayResY: {play_h}
WrapStyle: 2
ScaledBorderAndShadow: yes

[V4+ Styles]
Format: Name, Fontname, Fontsize, PrimaryColour, SecondaryColour, OutlineColour, BackColour, Bold, Italic, Underline, StrikeOut, ScaleX, ScaleY, Spacing, Angle, BorderStyle, Outline, Shadow, Alignment, MarginL, MarginR, MarginV, Encoding
Style: Default,Arial,{font_size},{st['primary']},&H000000FF,{st['outline_color']},{st['back_color']},-1,0,0,0,100,100,0,0,{st['border_style']},{st['outline']},{st['shadow']},2,{margin_lr},{margin_lr},{margin_v},1

[Events]
Format: Layer, Start, End, Style, Name, MarginL, MarginR, MarginV, Effect, Text
"""
    lines = [header]
    for seg in segments:
        txt = (seg.get("vi_text") if use_translated else seg.get("text")) or seg.get("text") or ""
        txt = txt.strip().replace("\r", "").replace("\n", r"\N")
        if not txt:
            continue
        lines.append(
            f"Dialogue: 0,{_ass_time(float(seg['start']))},{_ass_time(float(seg['end']))},Default,,0,0,0,,{txt}"
        )

    dst_ass.parent.mkdir(parents=True, exist_ok=True)
    # Ghi UTF-8 with BOM để libass trên Windows hiển thị chuẩn 100% dấu tiếng Việt
    dst_ass.write_text("\n".join(lines), encoding="utf-8-sig")
    return dst_ass


def _escape_ffmpeg_ass_path(path: Path) -> str:
    """Escape đường dẫn Windows (E:\\... -> E\\:/...) cho bộ lọc ass= của FFmpeg."""
    s = str(path.resolve()).replace("\\", "/")
    s = s.replace(":", r"\:").replace("'", r"\'")
    return s


def render_clip(
    source_video: Path,
    dst_mp4: Path,
    *,
    start: float,
    end: float,
    segments: list[dict],
    aspect_ratio: str = "9:16",
    sub_style: str = "fb_bold_outline",
    burn_subtitles: bool = True,
    use_translated_sub: bool = True,
    voice_wav: Optional[Path] = None,
    work_dir: Path,
) -> Path:
    """Cắt đoạn, reframe (blur 1/4-res nhẹ CPU), hardsub .ass và trộn voice + ducking."""
    work_dir.mkdir(parents=True, exist_ok=True)
    dst_mp4.parent.mkdir(parents=True, exist_ok=True)

    info = probe_video_info(source_video)
    target_size = ASPECT_PRESETS.get(aspect_ratio)
    out_w, out_h = target_size if target_size else (info["width"], info["height"])
    clip_dur = max(0.5, float(end) - float(start))

    filters: list[str] = []
    if target_size is not None:
        bg_w = max(64, (out_w // 4) & ~1)
        bg_h = max(64, (out_h // 4) & ~1)
        filters.append(
            f"[0:v]split=2[bg][fg];"
            f"[bg]scale={bg_w}:{bg_h}:force_original_aspect_ratio=increase:flags=fast_bilinear,"
            f"crop={bg_w}:{bg_h},boxblur=6:2,eq=brightness=-0.07:saturation=1.05,"
            f"scale={out_w}:{out_h}:flags=bilinear,setsar=1[bgblur];"
            f"[fg]scale={out_w}:{out_h}:force_original_aspect_ratio=decrease:flags=bicubic,setsar=1[fgfit];"
            f"[bgblur][fgfit]overlay=(W-w)/2:(H-h)/2:shortest=1[vbase]"
        )
    else:
        filters.append("[0:v]setsar=1[vbase]")

    if burn_subtitles and segments:
        ass_path = build_ass_file(
            segments,
            work_dir / "subs.ass",
            play_w=out_w,
            play_h=out_h,
            style_key=sub_style,
            use_translated=use_translated_sub,
        )
        escaped = _escape_ffmpeg_ass_path(ass_path)
        filters.append(f"[vbase]ass='{escaped}',format=yuv420p[vout]")
    else:
        filters.append("[vbase]format=yuv420p[vout]")

    cmd = [
        "ffmpeg", "-v", "error", "-y",
        "-ss", f"{max(0.0, start):.3f}",
        "-t", f"{clip_dur:.3f}",
        "-i", str(source_video),
    ]
    if voice_wav and voice_wav.is_file():
        cmd.extend(["-i", str(voice_wav)])
        filters.append(
            "[0:a]aresample=48000,volume=0.35[bgm];"
            "[1:a]aresample=48000,asplit=2[vo_sc][vo_mix];"
            "[bgm][vo_sc]sidechaincompress=threshold=0.02:ratio=6:attack=20:release=250[bgm_duck];"
            "[bgm_duck][vo_mix]amix=inputs=2:duration=first:normalize=0[aout]"
        )
        audio_map = ["-map", "[aout]"]
    else:
        audio_map = ["-map", "0:a?"]

    cpu_threads = max(2, (os.cpu_count() or 4) - 2)
    cmd.extend([
        "-filter_complex", ";".join(filters),
        "-map", "[vout]", *audio_map,
        "-c:v", "libx264", "-preset", "veryfast", "-crf", "18", "-threads", str(cpu_threads),
        "-c:a", "aac", "-b:a", "192k",
        "-movflags", "+faststart",
        str(dst_mp4),
    ])

    proc = subprocess.run(cmd, capture_output=True, text=True, timeout=900)
    if proc.returncode != 0 or not dst_mp4.is_file():
        raise RuntimeError(f"FFmpeg render clip lỗi: {proc.stderr[-350:]}")
    return dst_mp4
