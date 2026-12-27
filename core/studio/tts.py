"""Thuyết minh tiếng Việt (ElevenLabs API hoặc fallback miễn phí edge-tts) + tự canh nhịp theo câu."""
from __future__ import annotations

import asyncio
import os
import subprocess
import time
from pathlib import Path
from typing import Callable, Optional

import edge_tts
import httpx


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


def _synth_elevenlabs(text: str, dst_mp3: Path, api_key: str, voice_id: str) -> bool:
    """Gọi ElevenLabs TTS API với retry."""
    url = f"https://api.elevenlabs.io/v1/text-to-speech/{voice_id}"
    headers = {"xi-api-key": api_key, "Content-Type": "application/json"}
    payload = {
        "text": text,
        "model_id": "eleven_multilingual_v2",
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


async def _synth_edge_tts_async(text: str, dst_mp3: Path, voice: str) -> None:
    comm = edge_tts.Communicate(text=text, voice=voice, rate="+5%")
    await comm.save(str(dst_mp3))


def _synth_line(text: str, dst_mp3: Path, voice: str, use_elevenlabs: bool = False) -> Path:
    api_key = (os.getenv("ELEVENLABS_API_KEY") or "").strip()
    voice_id = (os.getenv("ELEVENLABS_VOICE_ID") or "").strip()
    if use_elevenlabs and api_key and voice_id:
        if _synth_elevenlabs(text, dst_mp3, api_key, voice_id):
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
    use_elevenlabs: bool = False,
    log_cb: Optional[Callable[[str], None]] = None,
) -> Optional[Path]:
    """Tạo file voiceover khớp từng mốc thời gian cho 1 clip."""
    work_dir.mkdir(parents=True, exist_ok=True)
    rendered_lines: list[tuple[float, Path]] = []

    for idx, seg in enumerate(clip_segments, start=1):
        txt = (seg.get("dub_text") or seg.get("vi_text") or seg.get("text") or "").strip()
        if not txt:
            continue
        start_s = max(0.0, float(seg["start"]))
        end_s = max(start_s + 0.3, float(seg["end"]))
        raw_mp3 = work_dir / f"line_{idx:03d}.mp3"
        fit_wav = work_dir / f"line_{idx:03d}.wav"
        try:
            _synth_line(txt, raw_mp3, voice=voice, use_elevenlabs=use_elevenlabs)
            _fit_tempo(raw_mp3, fit_wav, target_dur=end_s - start_s)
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
