"""🎭 Kho meme — short reaction clips spliced into a video right after its funniest moment.

Import from Telegram (/meme or 🎭 Kho meme → send a video / GIF; its caption is the meme's name).
The auto-publish schedule (/lich) picks one per video: off, a fixed meme, random, or "auto" —
Gemini watches the (logo-free, merged) video with its script, says where viewers laugh hardest and
which meme fits best.

Files: storage/memes/<id>.mp4 + storage/memes/memes.json
  [{"id", "name", "file", "duration", "added_at", "uses"}]

insert_meme cuts the video at the chosen second (snapped to the nearest pause so no word is cut
off), plays the meme (≤ MEME_MAX_SECONDS, with its own sound, fitted over a blurred copy of itself so
a landscape meme fills a vertical video) and then resumes the video. The output
"<stem>-meme.mp4" keeps the -nologo / -sticker suffix, so the logo check before upload passes it.
"""
from __future__ import annotations

import logging
import os
import random
import re
import shutil
import subprocess
import tempfile
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from filelock import FileLock

from core.config import STORAGE_DIR
from core.storage import read_json, write_json_atomic

LOGGER = logging.getLogger("short_video_distributor.memes")
MEME_DIR = STORAGE_DIR / "memes"
INDEX_FILE = MEME_DIR / "memes.json"
MEME_SUFFIX = "-meme"
CHOICES = ("off", "auto", "random")  # plus any meme id
CHOICE_LABELS = {"off": "Tắt", "auto": "🤖 AI chọn", "random": "🎲 Ngẫu nhiên"}
MAX_IMPORT_SECONDS = 60.0
END_MARGIN = 0.4  # an insert point this close to the end just appends the meme
SNAP_WINDOW = 1.5  # seconds around Gemini's answer searched for a pause
GEMINI_VIDEO_LIMIT = 18 * 1024 * 1024
_SILENCE_RE = re.compile(r"silence_(start|end):\s*(-?[\d.]+)")


class MemeError(RuntimeError):
    pass


def max_meme_seconds() -> float:
    try:
        return max(1.0, float(os.getenv("MEME_MAX_SECONDS", "6")))
    except ValueError:
        return 6.0


# ---------------------------------------------------------------- library

def _lock() -> FileLock:
    MEME_DIR.mkdir(parents=True, exist_ok=True)
    return FileLock(str(INDEX_FILE) + ".lock", timeout=30)


def _load() -> list[dict[str, Any]]:
    data = read_json(INDEX_FILE, [])
    return [m for m in data if isinstance(m, dict) and m.get("id") and m.get("file")] if isinstance(data, list) else []


def list_memes() -> list[dict[str, Any]]:
    """Memes whose file is still there, oldest first."""
    return [m for m in _load() if (MEME_DIR / m["file"]).is_file()]


def get_meme(meme_id: str) -> dict[str, Any] | None:
    return next((m for m in list_memes() if m["id"] == meme_id), None)


def meme_path(meme: dict[str, Any]) -> Path:
    return MEME_DIR / meme["file"]


def clean_name(name: str) -> str:
    name = re.sub(r"(?i)^/(meme|kho_meme)(@\w+)?", "", str(name or "")).strip()
    return re.sub(r"\s+", " ", name)[:80]


def add_meme(source: Path, name: str = "") -> dict[str, Any]:
    """Copy a video into the library (moved when it already sits in storage/memes)."""
    from core.youtube.outro import OutroError, _probe

    source = Path(source)
    try:
        info = _probe(source)
    except OutroError as exc:
        raise MemeError(f"Không đọc được video meme: {exc}") from exc
    duration = float(info.get("duration") or 0)
    if duration <= 0.2:
        raise MemeError("Video meme quá ngắn hoặc hỏng.")
    if duration > MAX_IMPORT_SECONDS:
        raise MemeError(f"Meme dài {duration:.0f} giây — chỉ nhận meme ≤ {MAX_IMPORT_SECONDS:.0f} giây.")
    with _lock():
        memes = _load()
        meme_id = uuid.uuid4().hex[:8]
        dst = MEME_DIR / f"{meme_id}.mp4"
        if source.parent.resolve() == MEME_DIR.resolve():
            source.replace(dst)
        else:
            shutil.copyfile(source, dst)
        entry = {
            "id": meme_id,
            "name": clean_name(name) or f"Meme {len(memes) + 1}",
            "file": dst.name,
            "duration": round(duration, 2),
            "added_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
            "uses": 0,
        }
        memes.append(entry)
        write_json_atomic(INDEX_FILE, memes)
    LOGGER.info("Đã thêm meme '%s' (%.1fs).", entry["name"], duration)
    return entry


def _update(meme_id: str, **changes: Any) -> dict[str, Any] | None:
    with _lock():
        memes = _load()
        meme = next((m for m in memes if m["id"] == meme_id), None)
        if meme is None:
            return None
        meme.update(changes)
        write_json_atomic(INDEX_FILE, memes)
        return meme


def rename_meme(meme_id: str, name: str) -> dict[str, Any] | None:
    name = clean_name(name)
    return _update(meme_id, name=name) if name else None


def mark_used(meme_id: str) -> None:
    meme = get_meme(meme_id)
    if meme:
        _update(meme_id, uses=int(meme.get("uses") or 0) + 1)


def delete_meme(meme_id: str) -> dict[str, Any] | None:
    with _lock():
        memes = _load()
        meme = next((m for m in memes if m["id"] == meme_id), None)
        if meme is None:
            return None
        write_json_atomic(INDEX_FILE, [m for m in memes if m["id"] != meme_id])
    (MEME_DIR / meme["file"]).unlink(missing_ok=True)
    return meme


def choice_label(choice: Any) -> str:
    choice = str(choice or "off")
    if choice in CHOICE_LABELS:
        return CHOICE_LABELS[choice]
    meme = get_meme(choice)
    return f"🎭 {meme['name']}" if meme else "(meme đã xóa → AI chọn)"


# ---------------------------------------------------------------- funniest moment

def _script_text(idea: dict[str, Any] | None) -> str:
    idea = idea or {}
    lines = [f"Tiêu đề: {idea.get('title') or ''}".strip()]
    for index, scene in enumerate(idea.get("scenes") or [], start=1):
        if not isinstance(scene, dict):
            continue
        title = scene.get("scene_title") or ""
        dialogue = scene.get("dialogue") or ""
        lines.append(f"Cảnh {index}: {title} — Thoại: {dialogue}".strip(" —"))
    return "\n".join(line for line in lines if line)


def _analysis_copy(video: Path, workdir: Path) -> Path | None:
    """A small 480p copy for Gemini (inline uploads are capped at ~18 MB); None when ffmpeg fails."""
    if video.stat().st_size <= GEMINI_VIDEO_LIMIT // 3:
        return video
    proxy = workdir / "analysis.mp4"
    proc = subprocess.run(
        ["ffmpeg", "-v", "error", "-y", "-i", str(video), "-vf", "scale=-2:480", "-c:v", "libx264",
         "-preset", "veryfast", "-crf", "32", "-c:a", "aac", "-b:a", "64k", str(proxy)],
        capture_output=True, timeout=300,
    )
    if proc.returncode != 0 or not proxy.is_file() or proxy.stat().st_size > GEMINI_VIDEO_LIMIT:
        return None
    return proxy


def _ask_gemini(video: Path, prompt: str) -> dict[str, Any]:
    """Gemini watches the video and answers with JSON (raises on any failure)."""
    from google import genai

    from core.gemini.idea_generator import _call_gemini_json, loads_gemini_json

    with tempfile.TemporaryDirectory() as tmp:
        clip = _analysis_copy(video, Path(tmp))
        if clip is None:
            raise MemeError("không tạo được bản nhỏ của video để Gemini xem")
        part = genai.types.Part.from_bytes(data=clip.read_bytes(), mime_type="video/mp4")
        raw = _call_gemini_json([part, prompt], temperature=0.3)
    data = loads_gemini_json(raw)
    if not isinstance(data, dict):
        raise MemeError("Gemini không trả về JSON")
    return data


def find_funniest_moment(
    video: Path, duration: float, idea: dict[str, Any] | None, memes: list[dict[str, Any]]
) -> dict[str, Any]:
    """{"seconds": float, "meme_id": str | None, "reason": str} from Antigravity or Gemini watching the video."""
    from core import antigravity_bridge as ag

    use_ag = (
        ag.is_antigravity_idea(idea) or ag.script_writer_mode() == ag.WRITER_ANTIGRAVITY
    ) and ag.is_bridge_configured()
    if use_ag:
        try:
            return ag.find_funniest_moment_with_antigravity(
                Path(video), duration, idea, memes, script_text=_script_text(idea),
                pauses_list=pauses(Path(video)),
            )
        except Exception as exc:  # noqa: BLE001 — fall back to Gemini API if configured
            LOGGER.warning("Antigravity không chọn được đoạn chèn meme (%s) — thử Gemini API.", exc)

    meme_lines = "\n".join(f'- id "{m["id"]}": {m["name"]} ({float(m.get("duration") or 0):.1f}s)' for m in memes)
    pick = (
        "\nĐồng thời chọn 1 meme phản ứng HỢP NHẤT với khoảnh khắc đó (theo tên/mô tả) trong danh sách:\n"
        f"{meme_lines}\n"
        if memes else ""
    )
    prompt = (
        "Bạn là biên tập viên video hài ngắn tiếng Việt. Xem video đính kèm (kịch bản ở dưới) và tìm "
        "KHOẢNH KHẮC BUỒN CƯỜI NHẤT — câu thoại / cú bẻ lái / phản ứng khiến người xem cười to nhất.\n"
        "Trả về số giây NGAY SAU KHI câu thoại hoặc hành động đó kết thúc (không cắt ngang câu nói) — "
        f"chỗ đó sẽ chèn 1 clip meme phản ứng. Video dài {duration:.1f} giây.\n"
        f"{pick}"
        'Chỉ trả JSON: {"seconds": 12.4, "meme_id": "' + (memes[0]["id"] if memes else "") + '", '
        '"reason": "lý do ngắn gọn tiếng Việt"}\n\n'
        f"Kịch bản:\n{_script_text(idea)}"
    )
    data = _ask_gemini(video, prompt)
    try:
        seconds = float(data.get("seconds"))
    except (TypeError, ValueError) as exc:
        raise MemeError(f"Gemini trả số giây không hợp lệ: {data.get('seconds')!r}") from exc
    meme_id = str(data.get("meme_id") or "").strip().strip('"') or None
    return {"seconds": seconds, "meme_id": meme_id, "reason": str(data.get("reason") or "")[:300]}


def _fallback_from_script_meme_plan(
    idea: dict[str, Any] | None,
    duration: float,
    gaps: list[tuple[float, float]],
) -> dict[str, Any]:
    """Use `idea['meme_plan']` (written by Antigravity with the script) + audio pauses when live video analysis failed."""
    if not isinstance(idea, dict):
        return {}
    plan = idea.get("meme_plan")
    if not isinstance(plan, dict) or not plan:
        return {}
    scenes = [s for s in (idea.get("scenes") or []) if isinstance(s, dict)]
    try:
        scene_num = int(plan.get("funny_scene") or 0)
    except (TypeError, ValueError):
        scene_num = 0
    meme_id = str(plan.get("meme_id") or "").strip().strip('"') or None
    reason = str(plan.get("meme_reason") or "").strip()[:300]

    seconds: float | None = None
    if scenes and 1 <= scene_num <= len(scenes):
        per_scene = duration / len(scenes)
        scene_start = (scene_num - 1) * per_scene
        scene_end = min(duration, scene_num * per_scene)
        scene_pauses = [
            min(start + 0.12, end)
            for start, end in gaps
            if scene_start + 0.5 <= start <= scene_end + 0.25
        ]
        try:
            after_line = int(plan.get("funny_after_line") or 0)
        except (TypeError, ValueError):
            after_line = 0
        if scene_pauses:
            if after_line == 1 and len(scene_pauses) >= 2:
                seconds = scene_pauses[0]
            else:
                seconds = min(scene_pauses, key=lambda c: abs(c - (scene_end - 0.3)))
        else:
            seconds = scene_end
        if not reason:
            reason = f"đoạn cười nhất ở Cảnh {scene_num} theo kịch bản Antigravity"

    out: dict[str, Any] = {"meme_id": meme_id, "reason": reason, "source": "script_plan"}
    if seconds is not None:
        out["seconds"] = seconds
    return out


def pauses(video: Path) -> list[tuple[float, float]]:
    """(start, end) of the quiet gaps in the video's sound (empty without sound / on error)."""
    try:
        proc = subprocess.run(
            ["ffmpeg", "-hide_banner", "-nostats", "-i", str(video), "-af",
             "silencedetect=noise=-32dB:d=0.25", "-f", "null", "-"],
            capture_output=True, timeout=300,
        )
    except (OSError, subprocess.SubprocessError):
        return []
    result: list[tuple[float, float]] = []
    start: float | None = None
    for kind, value in _SILENCE_RE.findall(proc.stderr.decode(errors="replace")):
        if kind == "start":
            start = max(0.0, float(value))
        elif start is not None:
            result.append((start, float(value)))
            start = None
    if start is not None:
        result.append((start, float("inf")))
    return result


def snap_to_pause(at: float, gaps: list[tuple[float, float]], window: float = SNAP_WINDOW) -> float:
    """Move `at` to just after the line ends (start of the nearest pause) when one is close."""
    candidates = [min(start + 0.12, end) for start, end in gaps if start > 0.3]
    best = min(candidates, key=lambda c: abs(c - at), default=None)
    return best if best is not None and abs(best - at) <= window else at


def plan_meme(video: Path, choice: str, idea: dict[str, Any] | None = None) -> dict[str, Any] | None:
    """Which meme goes where: {"meme", "at", "reason"} — None when off or the library is empty.

    choice: "off" | "auto" (AI picks the meme) | "random" | a meme id (a deleted one → auto).
    AI always picks the second; when it fails, falls back to script meme_plan, then the end of the video.
    """
    from core.youtube.outro import OutroError, _probe

    choice = str(choice or "off")
    if choice == "off":
        return None
    memes = list_memes()
    if not memes:
        LOGGER.warning("Kho meme trống — đăng không chèn meme.")
        return None
    fixed = get_meme(choice) if choice not in CHOICES else None
    if choice not in CHOICES and fixed is None:
        choice = "auto"
    try:
        duration = float(_probe(Path(video))["duration"])
    except OutroError as exc:
        raise MemeError(str(exc)) from exc
    answer: dict[str, Any] = {}
    try:
        answer = find_funniest_moment(Path(video), duration, idea, memes if choice == "auto" else [])
    except Exception as exc:  # noqa: BLE001 — quota / network: fall back to script plan or end of video
        LOGGER.warning("AI không tìm được đoạn cười nhất (%s) — dùng phương án dự phòng.", exc)
    gaps = pauses(Path(video))
    seconds = answer.get("seconds")
    if seconds is None or not 0.5 <= float(seconds) <= duration + 0.5:
        script_fallback = _fallback_from_script_meme_plan(idea, duration, gaps)
        if script_fallback:
            answer = {
                **script_fallback,
                **({"meme_id": answer["meme_id"]} if answer.get("meme_id") else {}),
            }
            seconds = answer.get("seconds")
    meme = fixed
    if meme is None and choice == "auto":
        meme = next((m for m in memes if m["id"] == answer.get("meme_id")), None)
        if meme is None and isinstance((idea or {}).get("meme_plan"), dict):
            plan_id = str(idea["meme_plan"].get("meme_id") or "").strip().strip('"')
            meme = next((m for m in memes if m["id"] == plan_id), None)
    meme = meme or random.choice(memes)
    if seconds is None or not 0.5 <= float(seconds) <= duration + 0.5:
        at, reason = duration, "chèn cuối video (Gemini không chỉ được chỗ cười nhất)"
    else:
        at = min(snap_to_pause(float(seconds), gaps), duration)
        default_reason = "đoạn cười nhất theo Antigravity" if answer.get("source") == "antigravity" else "đoạn cười nhất theo Gemini"
        reason = answer.get("reason") or default_reason
    return {"meme": meme, "at": round(at, 2), "reason": reason, "duration": duration}


# ---------------------------------------------------------------- splice

def _insert_filter(main: dict[str, Any], meme: dict[str, Any], at: float, length: float) -> str:
    w, h, fps = main["width"], main["height"], main["fps"]
    fit = f"setsar=1,fps={fps},format=yuv420p"
    audio = "aresample=48000,aformat=sample_fmts=fltp:channel_layouts=stereo"
    at_end = at >= main["duration"] - END_MARGIN
    parts: list[str] = []
    if at_end:
        parts.append(f"[0:v]scale={w}:{h},{fit}[v0]")
        parts.append(f"[0:a]{audio}[a0]" if main["has_audio"]
                     else f"anullsrc=r=48000:cl=stereo,atrim=duration={main['duration']:.3f}[a0]")
    else:
        parts.append("[0:v]split=2[mv0][mv1]")
        parts.append(f"[mv0]trim=end={at:.3f},setpts=PTS-STARTPTS,{fit}[v0]")
        parts.append(f"[mv1]trim=start={at:.3f},setpts=PTS-STARTPTS,{fit}[v2]")
        if main["has_audio"]:
            parts.append("[0:a]asplit=2[ma0][ma1]")
            parts.append(f"[ma0]atrim=end={at:.3f},asetpts=PTS-STARTPTS,{audio}[a0]")
            parts.append(f"[ma1]atrim=start={at:.3f},asetpts=PTS-STARTPTS,{audio}[a2]")
        else:
            parts.append(f"anullsrc=r=48000:cl=stereo,atrim=duration={at:.3f}[a0]")
            parts.append(f"anullsrc=r=48000:cl=stereo,atrim=duration={main['duration'] - at:.3f}[a2]")
    # The meme, fitted inside the frame over a blurred, frame-filling copy of itself.
    parts.append(f"[1:v]trim=end={length:.3f},setpts=PTS-STARTPTS,format=yuv420p,split=2[mb][mf]")
    parts.append(f"[mb]scale={w}:{h}:force_original_aspect_ratio=increase,crop={w}:{h},boxblur=20:2[mbg]")
    parts.append(f"[mf]scale={w}:{h}:force_original_aspect_ratio=decrease[mfg]")
    parts.append(f"[mbg][mfg]overlay=(W-w)/2:(H-h)/2,{fit}[v1]")
    parts.append(f"[1:a]atrim=end={length:.3f},asetpts=PTS-STARTPTS,{audio}[a1]" if meme["has_audio"]
                 else f"anullsrc=r=48000:cl=stereo,atrim=duration={length:.3f}[a1]")
    if at_end:
        parts.append("[v0][a0][v1][a1]concat=n=2:v=1:a=1[v][a]")
    else:
        parts.append("[v0][a0][v1][a1][v2][a2]concat=n=3:v=1:a=1[v][a]")
    return ";".join(parts)


def insert_meme(video: Path, meme_file: Path, at: float, dst: Path | None = None) -> Path:
    """video[0:at] + meme (≤ MEME_MAX_SECONDS) + video[at:] → "<stem>-meme.mp4" (video's size/fps)."""
    from core.youtube.outro import OutroError, _probe

    video, meme_file = Path(video), Path(meme_file)
    dst = dst or video.with_name(f"{video.stem}{MEME_SUFFIX}.mp4")
    try:
        main, meme = _probe(video), _probe(meme_file)
    except OutroError as exc:
        raise MemeError(str(exc)) from exc
    at = max(0.0, min(float(at), main["duration"]))
    length = min(meme["duration"] or max_meme_seconds(), max_meme_seconds())
    tmp = dst.with_name(dst.stem + ".part.mp4")
    cmd = [
        "ffmpeg", "-v", "error", "-y", "-i", str(video), "-i", str(meme_file),
        "-filter_complex", _insert_filter(main, meme, at, length), "-map", "[v]", "-map", "[a]",
        "-c:v", "libx264", "-crf", os.getenv("WATERMARK_CRF", "16"), "-preset", "medium",
        "-c:a", "aac", "-b:a", "192k", "-movflags", "+faststart", str(tmp),
    ]
    try:
        proc = subprocess.run(cmd, capture_output=True)
        if proc.returncode != 0:
            raise MemeError(f"ffmpeg chèn meme lỗi: {proc.stderr.decode(errors='replace')[-300:]}")
        tmp.replace(dst)
    finally:
        tmp.unlink(missing_ok=True)
    LOGGER.info("Đã chèn meme %s vào %s ở giây %.1f (%.1fs).", meme_file.name, dst.name, at, length)
    return dst


# ---------------------------------------------------------------- hook-first cut (📄 Facebook Page)

HOOK_SUFFIX = "-hook"


def hook_seconds() -> float:
    """Length of the funniest bit replayed at the start (env FB_PAGE_HOOK_SECONDS, 1.5–6, default 3)."""
    try:
        value = float(os.getenv("FB_PAGE_HOOK_SECONDS", "3"))
    except ValueError:
        value = 3.0
    return max(1.5, min(6.0, value))


def funniest_moment(video: Path, idea: dict[str, Any] | None = None) -> dict[str, Any]:
    """{"at", "reason", "duration"}: the second right after the funniest line (AI watching the video,
    else the script's meme_plan, else the punchline near the end) — no meme library needed."""
    from core.youtube.outro import OutroError, _probe

    try:
        duration = float(_probe(Path(video))["duration"])
    except OutroError as exc:
        raise MemeError(str(exc)) from exc
    answer: dict[str, Any] = {}
    try:
        answer = find_funniest_moment(Path(video), duration, idea, [])
    except Exception as exc:  # noqa: BLE001 — quota / network: use the script plan or the punchline
        LOGGER.warning("AI không tìm được đoạn cười nhất (%s) — dùng phương án dự phòng.", exc)
    gaps = pauses(Path(video))
    seconds = answer.get("seconds")
    if seconds is None or not 0.5 <= float(seconds) <= duration + 0.5:
        answer = _fallback_from_script_meme_plan(idea, duration, gaps) or {}
        seconds = answer.get("seconds")
    if seconds is None or not 0.5 <= float(seconds) <= duration + 0.5:
        # the punchline is the last line of the last scene, before the laugh at the very end
        seconds = max(0.5, duration - 2.0)
        answer["reason"] = "câu chốt cuối video (AI không chỉ được chỗ cười nhất)"
    at = min(snap_to_pause(float(seconds), gaps), duration)
    return {"at": round(at, 2), "reason": str(answer.get("reason") or "đoạn cười nhất theo AI"), "duration": duration}


def _hook_filter(main: dict[str, Any], start: float, end: float) -> str:
    w, h, fps = main["width"], main["height"], main["fps"]
    fit = f"scale={w}:{h},setsar=1,fps={fps},format=yuv420p"
    audio = "aresample=48000,aformat=sample_fmts=fltp:channel_layouts=stereo"
    length = end - start
    parts = [
        "[0:v]split=2[hv][fv]",
        f"[hv]trim=start={start:.3f}:end={end:.3f},setpts=PTS-STARTPTS,{fit}[v0]",
        f"[fv]setpts=PTS-STARTPTS,{fit}[v1]",
    ]
    if main["has_audio"]:
        parts += [
            "[0:a]asplit=2[ha][fa]",
            f"[ha]atrim=start={start:.3f}:end={end:.3f},asetpts=PTS-STARTPTS,{audio}[a0]",
            f"[fa]asetpts=PTS-STARTPTS,{audio}[a1]",
        ]
    else:
        parts += [
            f"anullsrc=r=48000:cl=stereo,atrim=duration={length:.3f}[a0]",
            f"anullsrc=r=48000:cl=stereo,atrim=duration={main['duration']:.3f}[a1]",
        ]
    parts.append("[v0][a0][v1][a1]concat=n=2:v=1:a=1[v][a]")
    return ";".join(parts)


def hook_first(video: Path, at: float, dst: Path | None = None, length: float | None = None) -> tuple[Path, float, float]:
    """video[at-length : at] (the funniest bit) + the whole video → "<stem>-hook.mp4".

    Returns (path, hook_start, hook_end). The file keeps the input's -nologo / -sticker stem, so
    the publish-time logo check still passes."""
    from core.youtube.outro import OutroError, _probe

    video = Path(video)
    dst = dst or video.with_name(f"{video.stem}{HOOK_SUFFIX}.mp4")
    try:
        main = _probe(video)
    except OutroError as exc:
        raise MemeError(str(exc)) from exc
    end = max(0.0, min(float(at), main["duration"]))
    start = max(0.0, end - (length or hook_seconds()))
    if end - start < 1.0:
        raise MemeError(f"đoạn hook quá ngắn ({end - start:.1f}s) — chỗ cười nhất ở ngay đầu video")
    tmp = dst.with_name(dst.stem + ".part.mp4")
    cmd = [
        "ffmpeg", "-v", "error", "-y", "-i", str(video),
        "-filter_complex", _hook_filter(main, start, end), "-map", "[v]", "-map", "[a]",
        "-c:v", "libx264", "-crf", os.getenv("WATERMARK_CRF", "16"), "-preset", "medium",
        "-c:a", "aac", "-b:a", "192k", "-movflags", "+faststart", str(tmp),
    ]
    try:
        proc = subprocess.run(cmd, capture_output=True)
        if proc.returncode != 0:
            raise MemeError(f"ffmpeg dựng hook lỗi: {proc.stderr.decode(errors='replace')[-300:]}")
        tmp.replace(dst)
    finally:
        tmp.unlink(missing_ok=True)
    LOGGER.info("Đã dựng bản hook-first %s (hook %.1f–%.1fs).", dst.name, start, end)
    return dst, round(start, 2), round(end, 2)
