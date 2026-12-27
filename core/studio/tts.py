"""Thuyết minh tiếng Việt 100% bằng ElevenLabs (API hoặc MCP), đa nhân vật (Nam / Nữ / Trẻ nhỏ / Người già / Dẫn chuyện).
Không fallback sang Edge-TTS — báo lỗi rõ ràng nếu thiếu ELEVENLABS_API_KEY hoặc gọi API thất bại.
"""
from __future__ import annotations

import json
import os
import subprocess
import time
from collections import Counter
from pathlib import Path
from typing import Callable, Optional

import httpx

from core.studio.config import DEFAULT_ELEVENLABS_VOICES, load_studio_config
from core.studio.translator import bridge_is_ready, call_antigravity_json

VALID_ROLES = {"male", "female", "child", "elder", "narrator"}

# Hệ số đổi cao độ nhẹ cho trẻ nhỏ / người già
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
) -> Path:
    """Gọi ElevenLabs REST API tiếng Việt (model có has_vi=True như eleven_flash_v2_5)."""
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

    last_err = ""
    for attempt in range(3):
        try:
            with httpx.Client(timeout=45.0) as client:
                resp = client.post(url, headers=headers, json=payload)
                if resp.status_code == 200 and resp.content:
                    dst_mp3.write_bytes(resp.content)
                    return dst_mp3
                last_err = f"HTTP {resp.status_code}: {resp.text[:200]}"
        except Exception as exc:
            last_err = str(exc)
        if attempt < 2:
            time.sleep(1.5 * (attempt + 1))
    raise RuntimeError(f"ElevenLabs API lỗi (voice={voice_id}, model={use_model}): {last_err}")


def _synth_clip_via_elevenlabs_mcp(
    lines_spec: list[dict],
    work_dir: Path,
    *,
    model_id: str = "eleven_flash_v2_5",
    log_cb: Optional[Callable[[str], None]] = None,
) -> dict[int, Path]:
    """Đẩy danh sách câu thoại (kèm role & voice_id) sang Antigravity Bridge để gọi ElevenLabs MCP."""
    if not bridge_is_ready():
        raise RuntimeError("Antigravity Bridge chưa kết nối để gọi ElevenLabs MCP.")
    if not lines_spec:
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
    parsed = call_antigravity_json(
        title=f"ElevenLabs MCP TTS ({len(lines_spec)} câu)",
        instruction=instruction,
        timeout_seconds=300,
        log_cb=log_cb,
    )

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
    if log_cb:
        log_cb(f"✅ ElevenLabs MCP đã tạo {len(produced)}/{len(lines_spec)} câu lồng tiếng.")
    return produced


def _resolve_elevenlabs_voice(role: str, cfg: dict, override_voice: str, auto_role: bool) -> str:
    if not auto_role and override_voice:
        return override_voice
    role_map = cfg.get("elevenlabs_voices") or DEFAULT_ELEVENLABS_VOICES
    if auto_role and role in role_map and str(role_map[role]).strip():
        return str(role_map[role]).strip()
    return (override_voice or str(cfg.get("elevenlabs_voice_id") or DEFAULT_ELEVENLABS_VOICES["female"])).strip()


def _fit_tempo_and_pitch(src_audio: Path, dst_wav: Path, target_dur: float, *, pitch_factor: float = 1.0) -> Path:
    """Canh tốc độ giọng đọc (atempo) khớp độ dài câu + đổi cao độ nhẹ cho trẻ nhỏ / người già."""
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
    tts_engine: str = "elevenlabs_api",
    elevenlabs_voice: str = "",
    elevenlabs_model_id: str = "",
    auto_role_voices: Optional[bool] = None,
    log_cb: Optional[Callable[[str], None]] = None,
) -> Optional[Path]:
    """Tạo file voiceover tiếng Việt 100% bằng ElevenLabs (API hoặc MCP), đa nhân vật."""
    work_dir.mkdir(parents=True, exist_ok=True)
    cfg = load_studio_config()
    auto_role = bool(cfg.get("auto_role_voices", True)) if auto_role_voices is None else bool(auto_role_voices)
    model_id = (elevenlabs_model_id or str(cfg.get("elevenlabs_model_id") or "eleven_flash_v2_5")).strip()
    if model_id == "eleven_multilingual_v2":
        model_id = "eleven_flash_v2_5"

    items: list[tuple[int, float, float, str, str, Path, dict]] = []
    for idx, seg in enumerate(clip_segments, start=1):
        txt = (seg.get("dub_text") or seg.get("vi_text") or seg.get("text") or "").strip()
        if not txt:
            continue
        role = str(seg.get("role") or "narrator").strip().lower()
        if role not in VALID_ROLES:
            role = "narrator"
        start_s = max(0.0, float(seg["start"]))
        end_s = max(start_s + 0.3, float(seg["end"]))
        items.append((idx, start_s, end_s, txt, role, work_dir / f"line_{idx:03d}.mp3", seg))

    if not items:
        return None

    engine = (tts_engine or "elevenlabs_api").strip().lower()
    if engine not in ("elevenlabs_api", "elevenlabs_mcp"):
        engine = "elevenlabs_api"

    if log_cb:
        counts = Counter(r for _, _, _, _, r, _, _ in items)
        summary = ", ".join(f"{r}×{n}" for r, n in counts.most_common())
        log_cb(
            f"🎙️ ElevenLabs [{engine} | {model_id}] — "
            + (f"Phân vai: {summary}" if auto_role else f"1 giọng mặc định ({elevenlabs_voice or cfg.get('elevenlabs_voice_id')})")
        )

    api_key = (os.getenv("ELEVENLABS_API_KEY") or "").strip()
    mcp_files: dict[int, Path] = {}
    if engine == "elevenlabs_mcp":
        spec = [
            {
                "idx": idx,
                "role": role,
                "voice_id": _resolve_elevenlabs_voice(role, cfg, elevenlabs_voice, auto_role),
                "text": txt,
                "output_path": str(raw_mp3.resolve()),
            }
            for idx, _s, _e, txt, role, raw_mp3, _seg in items
        ]
        mcp_files = _synth_clip_via_elevenlabs_mcp(spec, work_dir, model_id=model_id, log_cb=log_cb)
        if not mcp_files:
            raise RuntimeError("ElevenLabs MCP không tạo được file audio nào. Hãy kiểm tra kết nối MCP hoặc chuyển sang ElevenLabs REST API.")
    elif not api_key:
        raise RuntimeError("Thiếu ELEVENLABS_API_KEY trong file .env để chạy thuyết minh ElevenLabs.")

    rendered_lines: list[tuple[float, Path]] = []
    for idx, start_s, end_s, txt, role, raw_mp3, seg_ref in items:
        fit_wav = work_dir / f"line_{idx:03d}.wav"
        src_audio = mcp_files.get(idx)
        if src_audio is None:
            if not api_key:
                raise RuntimeError(f"Thiếu file audio câu #{idx} từ ElevenLabs MCP và không có ELEVENLABS_API_KEY.")
            el_vid = _resolve_elevenlabs_voice(role, cfg, elevenlabs_voice, auto_role)
            src_audio = _synth_elevenlabs_api(txt, raw_mp3, api_key, el_vid, model_id=model_id)

        pitch_factor = ELEVENLABS_ROLE_PITCH.get(role, 1.0) if auto_role else 1.0
        _fit_tempo_and_pitch(src_audio, fit_wav, target_dur=end_s - start_s, pitch_factor=pitch_factor)
        # Lưu lại thời lượng đọc thực tế để phụ đề Karaoke highlight khớp từng chữ
        seg_ref["_tts_duration"] = round(_probe_duration(fit_wav), 3)
        rendered_lines.append((start_s, fit_wav))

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
