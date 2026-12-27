"""Thuyết minh tiếng Việt đa nhân vật (Nam / Nữ / Trẻ nhỏ / Người già / Dẫn chuyện):
- Hỗ trợ ElevenLabs API & MCP với model hỗ trợ tiếng Việt (`eleven_flash_v2_5` / `eleven_turbo_v2_5` + `language_code="vi"`)
- Hỗ trợ Edge-TTS miễn phí chuẩn tiếng Việt (`vi-VN-HoaiMyNeural`, `vi-VN-NamMinhNeural` + pitch/rate theo vai)
- Tự canh nhịp `atempo` + đổi cao độ nhẹ cho trẻ nhỏ / người già và ghép track khớp timestamp.
"""
from __future__ import annotations

import asyncio
import json
import os
import subprocess
import time
from collections import Counter
from pathlib import Path
from typing import Callable, Optional

import edge_tts
import httpx

from core.studio.config import DEFAULT_ELEVENLABS_VOICES, load_studio_config
from core.studio.translator import bridge_is_ready, call_antigravity_json

# Cấu hình Edge-TTS chuẩn tiếng Việt theo từng vai nhân vật
EDGE_ROLE_PROFILES: dict[str, tuple[str, str, str]] = {
    # role -> (voice_name, rate, pitch)
    "male": ("vi-VN-NamMinhNeural", "+4%", "+0Hz"),
    "female": ("vi-VN-HoaiMyNeural", "+4%", "+0Hz"),
    "child": ("vi-VN-HoaiMyNeural", "+12%", "+26Hz"),
    "elder": ("vi-VN-NamMinhNeural", "-6%", "-18Hz"),
    "narrator": ("vi-VN-HoaiMyNeural", "+5%", "+0Hz"),
}

# Hệ số đổi cao độ nhẹ cho ElevenLabs (chỉ áp dụng cho trẻ nhỏ / người già)
ELEVENLABS_ROLE_PITCH: dict[str, float] = {
    "male": 1.0,
    "female": 1.0,
    "child": 1.15,
    "elder": 0.90,
    "narrator": 1.0,
}

# Các model ElevenLabs hỗ trợ tham số language_code="vi"
_LANG_CODE_MODELS = {"eleven_flash_v2_5", "eleven_turbo_v2_5"}


def _probe_duration(path: Path) -> float:
    cmd = [
        "ffprobe", "-v", "error", "-show_entries", "format=duration",
        "-of", "default=noprint_wrappers=1:nokey=1", str(path),
    ]
    proc = subprocess.run(cmd, capture_output=True, text=True, timeout=30)
    try:
        return float(proc.stdout.strip())
    except ValueError:
        return 0.0


def _synth_elevenlabs_api(
    text: str,
    dst_mp3: Path,
    api_key: str,
    voice_id: str,
    model_id: str = "eleven_flash_v2_5",
) -> bool:
    """Gọi ElevenLabs REST API tiếng Việt (bắt buộc dùng model có has_vi=True như eleven_flash_v2_5)."""
    use_model = (model_id or "eleven_flash_v2_5").strip()
    if use_model == "eleven_multilingual_v2":
        use_model = "eleven_flash_v2_5"

    url = f"https://api.elevenlabs.io/v1/text-to-speech/{voice_id}"
    headers = {"xi-api-key": api_key, "Content-Type": "application/json"}
    payload: dict = {
        "text": text,
        "model_id": use_model,
        "voice_settings": {"stability": 0.45, "similarity_boost": 0.75},
    }
    if use_model in _LANG_CODE_MODELS:
        payload["language_code"] = "vi"

    for attempt in range(3):
        try:
            with httpx.Client(timeout=45.0) as client:
                resp = client.post(url, headers=headers, json=payload)
                if resp.status_code == 200 and resp.content:
                    dst_mp3.write_bytes(resp.content)
                    return True
        except Exception:
            pass
        time.sleep(1.5 * (attempt + 1))
    return False


def _synth_clip_via_elevenlabs_mcp(
    lines_spec: list[dict],
    work_dir: Path,
    *,
    model_id: str = "eleven_flash_v2_5",
    log_cb: Optional[Callable[[str], None]] = None,
) -> dict[int, Path]:
    """Đẩy danh sách câu thoại (kèm role & voice_id) sang Antigravity Bridge để gọi ElevenLabs MCP."""
    if not bridge_is_ready() or not lines_spec:
        return {}
    if log_cb:
        log_cb(f"🤖 Đang gửi {len(lines_spec)} câu lồng tiếng sang Antigravity (ElevenLabs MCP, model={model_id})...")

    instruction = (
        "Bạn là trợ lý lồng tiếng tiếng Việt đa nhân vật. Hãy dùng MCP server `elevenlabs` (tool `text_to_speech`) "
        f"với model `{model_id}` và ngôn ngữ tiếng Việt (`language_code='vi'`) để tạo file audio MP3 cho từng câu bên dưới.\n"
        f"Thư mục lưu output: `{work_dir.resolve()}`\n"
        "Mỗi câu đã có sẵn `role` (male/female/child/elder/narrator) và `voice_id` gợi ý — hãy dùng đúng `voice_id` đó.\n\n"
        "Danh sách câu cần tạo:\n"
        f"{json.dumps(lines_spec, ensure_ascii=False, indent=2)}\n\n"
        "Sau khi tạo xong, ghi kết quả JSON dạng:\n"
        '{"files": [{"idx": 1, "path": "<đường dẫn tuyệt đối tới file audio đã tạo>"}, ...]}'
    )
    try:
        parsed = call_antigravity_json(
            title=f"ElevenLabs MCP TTS ({len(lines_spec)} câu)",
            instruction=instruction,
            timeout_seconds=300,
            log_cb=log_cb,
        )
    except Exception as exc:
        if log_cb:
            log_cb(f"⚠️ ElevenLabs MCP qua Antigravity chưa phản hồi ({exc}) → chuyển sang fallback...")
        return {}

    produced: dict[int, Path] = {}
    for row in parsed.get("files", []):
        try:
            idx = int(row["idx"])
            p = Path(str(row.get("path") or ""))
            if p.is_file() and p.stat().st_size > 200:
                produced[idx] = p
        except Exception:
            continue
    for spec in lines_spec:
        idx = int(spec["idx"])
        if idx not in produced:
            p = Path(spec["output_path"])
            if p.is_file() and p.stat().st_size > 200:
                produced[idx] = p
    if log_cb and produced:
        log_cb(f"✅ ElevenLabs MCP đã tạo {len(produced)}/{len(lines_spec)} câu lồng tiếng.")
    return produced


async def _synth_edge_tts_async(text: str, dst_mp3: Path, voice: str, rate: str = "+5%", pitch: str = "+0Hz") -> None:
    comm = edge_tts.Communicate(text=text, voice=voice, rate=rate, pitch=pitch)
    await comm.save(str(dst_mp3))


def _resolve_elevenlabs_voice(role: str, cfg: dict, override_voice: str, auto_role: bool) -> str:
    if not auto_role and override_voice:
        return override_voice
    role_map = cfg.get("elevenlabs_voices") or DEFAULT_ELEVENLABS_VOICES
    if auto_role and role in role_map and str(role_map[role]).strip():
        return str(role_map[role]).strip()
    return (override_voice or str(cfg.get("elevenlabs_voice_id") or DEFAULT_ELEVENLABS_VOICES["female"])).strip()


def _resolve_edge_profile(role: str, default_voice: str, auto_role: bool) -> tuple[str, str, str]:
    if not auto_role:
        return (default_voice or "vi-VN-HoaiMyNeural", "+5%", "+0Hz")
    if role == "narrator":
        return (default_voice or "vi-VN-HoaiMyNeural", "+5%", "+0Hz")
    return EDGE_ROLE_PROFILES.get(role, (default_voice or "vi-VN-HoaiMyNeural", "+5%", "+0Hz"))


def _fit_tempo_and_pitch(src_audio: Path, dst_wav: Path, target_dur: float, *, pitch_factor: float = 1.0) -> Path:
    """Canh tốc độ giọng đọc (atempo) khớp độ dài câu + đổi cao độ nhẹ nếu là trẻ nhỏ/người già."""
    actual = _probe_duration(src_audio)
    tempo = 1.0
    if actual > 0.1 and target_dur > 0.2 and actual > target_dur * 1.05:
        tempo = min(1.45, max(0.85, actual / target_dur))

    af_parts = ["aresample=48000"]
    if abs(pitch_factor - 1.0) > 0.02:
        new_sr = int(round(48000 * pitch_factor))
        comp_tempo = max(0.5, min(2.0, 1.0 / pitch_factor))
        af_parts.append(f"asetrate={new_sr},aresample=48000,atempo={comp_tempo:.3f}")
    if abs(tempo - 1.0) > 0.03:
        af_parts.append(f"atempo={tempo:.3f}")

    cmd = [
        "ffmpeg", "-v", "error", "-y",
        "-i", str(src_audio),
        "-af", ",".join(af_parts), "-ac", "2", "-c:a", "pcm_s16le",
        str(dst_wav),
    ]
    proc = subprocess.run(cmd, capture_output=True, text=True, timeout=60)
    if proc.returncode != 0 or not dst_wav.is_file():
        raise RuntimeError(f"Lỗi canh tốc độ/cao độ TTS: {proc.stderr[-200:]}")
    return dst_wav


def build_clip_voiceover(
    clip_segments: list[dict],
    clip_duration: float,
    work_dir: Path,
    *,
    voice: str = "vi-VN-HoaiMyNeural",
    tts_engine: str = "edge_tts",
    elevenlabs_voice: str = "",
    elevenlabs_model_id: str = "",
    auto_role_voices: Optional[bool] = None,
    use_elevenlabs: bool = False,
    log_cb: Optional[Callable[[str], None]] = None,
) -> Optional[Path]:
    """Tạo file voiceover tiếng Việt đa nhân vật (Nam / Nữ / Trẻ nhỏ / Người già / Dẫn chuyện)."""
    work_dir.mkdir(parents=True, exist_ok=True)
    cfg = load_studio_config()
    auto_role = bool(cfg.get("auto_role_voices", True)) if auto_role_voices is None else bool(auto_role_voices)
    model_id = (elevenlabs_model_id or str(cfg.get("elevenlabs_model_id") or "eleven_flash_v2_5")).strip()
    if model_id == "eleven_multilingual_v2":
        model_id = "eleven_flash_v2_5"

    items: list[tuple[int, float, float, str, str, Path]] = []
    for idx, seg in enumerate(clip_segments, start=1):
        txt = (seg.get("dub_text") or seg.get("vi_text") or seg.get("text") or "").strip()
        if not txt:
            continue
        role = str(seg.get("role") or "narrator").strip().lower()
        if role not in EDGE_ROLE_PROFILES:
            role = "narrator"
        start_s = max(0.0, float(seg["start"]))
        end_s = max(start_s + 0.3, float(seg["end"]))
        items.append((idx, start_s, end_s, txt, role, work_dir / f"line_{idx:03d}.mp3"))

    if not items:
        return None

    if log_cb and auto_role:
        counts = Counter(r for _, _, _, _, r, _ in items)
        summary = ", ".join(f"{r}×{n}" for r, n in counts.most_common())
        log_cb(f"🎭 Phân vai giọng đọc tự động: {summary} (model ElevenLabs: {model_id})")

    engine = (tts_engine or ("elevenlabs_mcp" if use_elevenlabs else "edge_tts")).strip().lower()
    want_mcp = engine in ("elevenlabs_mcp", "auto")
    want_api = engine in ("elevenlabs_api", "elevenlabs_mcp", "auto")
    api_key = (os.getenv("ELEVENLABS_API_KEY") or "").strip()

    mcp_files: dict[int, Path] = {}
    if want_mcp and bridge_is_ready():
        spec = [
            {
                "idx": idx,
                "role": role,
                "voice_id": _resolve_elevenlabs_voice(role, cfg, elevenlabs_voice, auto_role),
                "text": txt,
                "output_path": str(raw_mp3.resolve()),
            }
            for idx, _s, _e, txt, role, raw_mp3 in items
        ]
        mcp_files = _synth_clip_via_elevenlabs_mcp(spec, work_dir, model_id=model_id, log_cb=log_cb)
    elif want_mcp and log_cb:
        log_cb("⚠️ Antigravity Bridge chưa kết nối → chuyển sang fallback ElevenLabs API / Edge-TTS...")

    rendered_lines: list[tuple[float, Path]] = []
    for idx, start_s, end_s, txt, role, raw_mp3 in items:
        fit_wav = work_dir / f"line_{idx:03d}.wav"
        try:
            used_elevenlabs = False
            src_audio = mcp_files.get(idx)
            if src_audio is not None:
                used_elevenlabs = True
            else:
                el_vid = _resolve_elevenlabs_voice(role, cfg, elevenlabs_voice, auto_role)
                if want_api and api_key and el_vid:
                    if _synth_elevenlabs_api(txt, raw_mp3, api_key, el_vid, model_id=model_id):
                        src_audio = raw_mp3
                        used_elevenlabs = True
                if src_audio is None:
                    e_voice, e_rate, e_pitch = _resolve_edge_profile(role, voice, auto_role)
                    asyncio.run(_synth_edge_tts_async(txt, raw_mp3, e_voice, rate=e_rate, pitch=e_pitch))
                    src_audio = raw_mp3

            pitch_factor = ELEVENLABS_ROLE_PITCH.get(role, 1.0) if (used_elevenlabs and auto_role) else 1.0
            _fit_tempo_and_pitch(src_audio, fit_wav, target_dur=end_s - start_s, pitch_factor=pitch_factor)
            rendered_lines.append((start_s, fit_wav))
        except Exception as exc:
            if log_cb:
                log_cb(f"⚠️ Bỏ qua câu TTS #{idx}: {exc}")

    if not rendered_lines:
        return None

    out_voice = work_dir / "voice_track.wav"
    cmd = [
        "ffmpeg", "-v", "error", "-y",
        "-f", "lavfi", "-t", f"{max(1.0, clip_duration):.2f}", "-i", "anullsrc=r=48000:cl=stereo",
    ]
    filters: list[str] = []
    mix_inputs = ["[0:a]"]

    for i, (start_s, wav) in enumerate(rendered_lines, start=1):
        cmd.extend(["-i", str(wav)])
        delay_ms = max(0, int(round(start_s * 1000)))
        filters.append(f"[{i}:a]adelay={delay_ms}|{delay_ms}[d{i}]")
        mix_inputs.append(f"[d{i}]")

    filters.append(
        f"{''.join(mix_inputs)}amix=inputs={len(mix_inputs)}:duration=first:normalize=0,volume=1.35[vout]"
    )
    cmd.extend(["-filter_complex", ";".join(filters), "-map", "[vout]", "-c:a", "pcm_s16le", str(out_voice)])

    proc = subprocess.run(cmd, capture_output=True, text=True, timeout=300)
    if proc.returncode != 0 or not out_voice.is_file():
        raise RuntimeError(f"FFmpeg ghép track thuyết minh lỗi: {proc.stderr[-300:]}")
    return out_voice
