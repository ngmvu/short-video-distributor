"""Thuyết minh tiếng Việt: hỗ trợ ElevenLabs qua Antigravity MCP / API, fallback miễn phí edge-tts + canh nhịp atempo."""
from __future__ import annotations

import asyncio
import json
import os
import subprocess
import time
from pathlib import Path
from typing import Callable, Optional

import edge_tts
import httpx

from core.studio.config import load_studio_config
from core.studio.translator import bridge_is_ready, call_antigravity_json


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


def _synth_elevenlabs_api(text: str, dst_mp3: Path, api_key: str, voice_id: str, model_id: str = "eleven_multilingual_v2") -> bool:
    """Gọi ElevenLabs REST API trực tiếp (API key từ .env, voice/model từ studio_config.json) với retry."""
    url = f"https://api.elevenlabs.io/v1/text-to-speech/{voice_id}"
    headers = {"xi-api-key": api_key, "Content-Type": "application/json"}
    payload = {
        "text": text,
        "model_id": model_id or "eleven_multilingual_v2",
        "voice_settings": {"stability": 0.45, "similarity_boost": 0.75},
    }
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
    voice_hint: str = "",
    log_cb: Optional[Callable[[str], None]] = None,
) -> dict[int, Path]:
    """Đẩy danh sách câu thoại sang Antigravity Bridge để gọi ElevenLabs MCP (text_to_speech) xuất MP3."""
    if not bridge_is_ready() or not lines_spec:
        return {}
    if log_cb:
        log_cb(f"🤖 Đang gửi {len(lines_spec)} câu lồng tiếng sang Antigravity (ElevenLabs MCP)...")

    instruction = (
        "Bạn là trợ lý lồng tiếng tiếng Việt. Hãy dùng MCP server `elevenlabs` (tool `text_to_speech` hoặc tương đương) "
        "để tạo file audio MP3 tiếng Việt tự nhiên (model `eleven_multilingual_v2` nếu có) cho từng câu bên dưới.\n"
        f"Thư mục lưu output: `{work_dir.resolve()}`\n"
        f"Gợi ý giọng (nếu chọn được giọng phù hợp trong tài khoản ElevenLabs): `{voice_hint or 'Vietnamese natural narrator'}`\n\n"
        "Danh sách câu cần tạo:\n"
        f"{json.dumps(lines_spec, ensure_ascii=False, indent=2)}\n\n"
        "Sau khi tạo xong (hoặc lưu vào đúng đường dẫn `output_path` của từng câu), ghi kết quả JSON dạng:\n"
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
    # Kiểm tra cả trường hợp MCP lưu thẳng vào output_path mà quên liệt kê
    for spec in lines_spec:
        idx = int(spec["idx"])
        if idx not in produced:
            p = Path(spec["output_path"])
            if p.is_file() and p.stat().st_size > 200:
                produced[idx] = p
    if log_cb and produced:
        log_cb(f"✅ ElevenLabs MCP đã tạo {len(produced)}/{len(lines_spec)} câu lồng tiếng.")
    return produced


async def _synth_edge_tts_async(text: str, dst_mp3: Path, voice: str) -> None:
    comm = edge_tts.Communicate(text=text, voice=voice, rate="+5%")
    await comm.save(str(dst_mp3))


def _synth_line_fallback(
    text: str,
    dst_mp3: Path,
    voice: str,
    *,
    allow_elevenlabs_api: bool = False,
    elevenlabs_voice: str = "",
) -> Path:
    cfg = load_studio_config()
    api_key = (os.getenv("ELEVENLABS_API_KEY") or "").strip()
    voice_id = (elevenlabs_voice or str(cfg.get("elevenlabs_voice_id") or "")).strip()
    model_id = str(cfg.get("elevenlabs_model_id") or "eleven_multilingual_v2").strip()
    if allow_elevenlabs_api and api_key and voice_id:
        if _synth_elevenlabs_api(text, dst_mp3, api_key, voice_id, model_id=model_id):
            return dst_mp3
    asyncio.run(_synth_edge_tts_async(text, dst_mp3, voice))
    return dst_mp3


def _fit_tempo(src_audio: Path, dst_wav: Path, target_dur: float) -> Path:
    """Tự canh tốc độ giọng đọc (atempo 0.85..1.45) nếu câu đọc bị dài hơn khung thời gian gốc."""
    actual = _probe_duration(src_audio)
    tempo = 1.0
    if actual > 0.1 and target_dur > 0.2 and actual > target_dur * 1.05:
        tempo = min(1.45, max(0.85, actual / target_dur))

    af = f"atempo={tempo:.3f},aresample=48000" if abs(tempo - 1.0) > 0.03 else "aresample=48000"
    cmd = [
        "ffmpeg", "-v", "error", "-y",
        "-i", str(src_audio),
        "-af", af, "-ac", "2", "-c:a", "pcm_s16le",
        str(dst_wav),
    ]
    proc = subprocess.run(cmd, capture_output=True, text=True, timeout=60)
    if proc.returncode != 0 or not dst_wav.is_file():
        raise RuntimeError(f"Lỗi canh tốc độ TTS: {proc.stderr[-200:]}")
    return dst_wav


def build_clip_voiceover(
    clip_segments: list[dict],
    clip_duration: float,
    work_dir: Path,
    *,
    voice: str = "vi-VN-HoaiMyNeural",
    tts_engine: str = "edge_tts",
    elevenlabs_voice: str = "",
    use_elevenlabs: bool = False,
    log_cb: Optional[Callable[[str], None]] = None,
) -> Optional[Path]:
    """Tạo file voiceover khớp từng mốc thời gian cho 1 clip theo công nghệ TTS người dùng chọn:
    - edge_tts: Edge-TTS miễn phí (vi-VN-HoaiMyNeural / vi-VN-NamMinhNeural)
    - elevenlabs_mcp: ElevenLabs qua Antigravity Bridge + MCP (fallback API -> edge-tts)
    - elevenlabs_api: ElevenLabs REST API từ ELEVENLABS_API_KEY (fallback edge-tts)
    - auto: ElevenLabs MCP -> ElevenLabs API -> Edge-TTS
    """
    work_dir.mkdir(parents=True, exist_ok=True)
    items: list[tuple[int, float, float, str, Path]] = []
    for idx, seg in enumerate(clip_segments, start=1):
        txt = (seg.get("dub_text") or seg.get("vi_text") or seg.get("text") or "").strip()
        if not txt:
            continue
        start_s = max(0.0, float(seg["start"]))
        end_s = max(start_s + 0.3, float(seg["end"]))
        items.append((idx, start_s, end_s, txt, work_dir / f"line_{idx:03d}.mp3"))

    if not items:
        return None

    engine = (tts_engine or ("elevenlabs_mcp" if use_elevenlabs else "edge_tts")).strip().lower()
    want_mcp = engine in ("elevenlabs_mcp", "auto")
    want_api = engine in ("elevenlabs_api", "elevenlabs_mcp", "auto")

    mcp_files: dict[int, Path] = {}
    if want_mcp and bridge_is_ready():
        spec = [
            {"idx": idx, "text": txt, "output_path": str(raw_mp3.resolve())}
            for idx, _s, _e, txt, raw_mp3 in items
        ]
        mcp_files = _synth_clip_via_elevenlabs_mcp(
            spec, work_dir, voice_hint=elevenlabs_voice or voice, log_cb=log_cb
        )
    elif want_mcp and log_cb:
        log_cb("⚠️ Antigravity Bridge chưa kết nối → chuyển sang fallback ElevenLabs API / Edge-TTS...")

    rendered_lines: list[tuple[float, Path]] = []
    for idx, start_s, end_s, txt, raw_mp3 in items:
        fit_wav = work_dir / f"line_{idx:03d}.wav"
        try:
            src_audio = mcp_files.get(idx)
            if src_audio is None:
                src_audio = _synth_line_fallback(
                    txt,
                    raw_mp3,
                    voice=voice,
                    allow_elevenlabs_api=want_api,
                    elevenlabs_voice=elevenlabs_voice,
                )
            _fit_tempo(src_audio, fit_wav, target_dur=end_s - start_s)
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
