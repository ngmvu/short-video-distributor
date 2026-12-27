"""Smart Split theo ranh giới kết thúc câu, chấm điểm từng đoạn và sinh caption Fanpage Facebook."""
from __future__ import annotations

import re
from typing import Callable, Optional

from core.studio.translator import call_llm_json, llm_is_configured


def _score_clip(clip_segs: list[dict], duration: float, target_min: float, target_max: float) -> tuple[int, list[str]]:
    """Chấm điểm độ phù hợp (0-100) của một đoạn clip cho Facebook Reels / Fanpage."""
    score = 55
    reasons: list[str] = []

    if target_min <= duration <= target_max:
        score += 18
        reasons.append("Thời lượng chuẩn khung đăng FB")
    elif duration >= target_min * 0.7:
        score += 8
        reasons.append("Thời lượng chấp nhận được")
    else:
        score -= 10
        reasons.append("Đoạn hơi ngắn")

    if clip_segs:
        first_txt = (clip_segs[0].get("vi_text") or clip_segs[0].get("text") or "").strip()
        if 4 <= len(first_txt) <= 85:
            score += 12
            reasons.append("Câu mở đầu gọn, dễ giữ chân")
        if first_txt.endswith(("?", "!", "…")):
            score += 5
            reasons.append("Hook có câu hỏi/cảm thán")

    turns_per_min = (len(clip_segs) / max(1.0, duration)) * 60.0
    if 10.0 <= turns_per_min <= 32.0:
        score += 10
        reasons.append(f"Nhịp thoại đều ({turns_per_min:.0f} câu/phút)")
    elif turns_per_min < 5.0:
        score -= 8
        reasons.append("Ít thoại / nhiều khoảng lặng")

    return max(10, min(100, score)), reasons


def _ensure_episode_prefix(clip_index: int, caption: str) -> str:
    """Đảm bảo mọi caption đều mở đầu theo thứ tự liên tiếp: Tập 1 | ..., Tập 2 | ..."""
    text = (caption or "").strip()
    prefix_re = re.compile(rf"^(?:🎬|🔥|😂|✨)?\s*Tập\s+{clip_index}\b", re.IGNORECASE)
    if prefix_re.search(text):
        return text
    return f"🎬 Tập {clip_index} | {text}" if text else f"🎬 Tập {clip_index}"


def _fallback_caption(clip_index: int, clip_segs: list[dict]) -> str:
    hook = ""
    for s in clip_segs[:3]:
        t = (s.get("vi_text") or s.get("text") or "").strip()
        if len(t) >= 8:
            hook = t
            break
    hook = hook[:110] if hook else f"Tình huống cười xỉu khó đỡ"
    return (
        f"🎬 Tập {clip_index} | {hook}\n\n"
        f"Xem hết Tập {clip_index} mới thấy cái kết không đỡ nổi! "
        "Follow trang để đón xem Tập tiếp theo nhé 👇\n\n"
        "#hoathinhhai #haihuoc #videogiaitri #reelsfb #fanpage"
    )


def _generate_caption_llm(clip_index: int, clip_segs: list[dict]) -> str:
    if not llm_is_configured():
        return _fallback_caption(clip_index, clip_segs)
    sample_text = "\n".join(
        (s.get("vi_text") or s.get("text") or "").strip() for s in clip_segs[:12]
    )[:1500]
    try:
        data = call_llm_json(
            (
                f"Viết caption đăng Fanpage Facebook tiếng Việt ngắn gọn, bắt trend cho Tập {clip_index}.\n"
                f"BẮT BUỘC mở đầu đúng mẫu: `🎬 Tập {clip_index} | <tiêu đề/hook ngắn gây tò mò>`.\n"
                f"Sau đó có 1 câu kêu gọi bình luận + theo dõi Tập {clip_index + 1} và 4-5 hashtag. "
                'Chỉ trả JSON: {"caption": "..."}.'
            ),
            f"Đây là thoại của Tập {clip_index}:\n{sample_text}",
            title=f"Viết Caption Tập {clip_index}",
            temperature=0.7,
            retries=2,
        )
        cap = str(data.get("caption") or "").strip()
        return _ensure_episode_prefix(clip_index, cap) if cap else _fallback_caption(clip_index, clip_segs)
    except Exception:
        return _fallback_caption(clip_index, clip_segs)


def generate_clip_caption(clip_index: int, clip_segs: list[dict], *, use_llm: bool = True) -> str:
    """Sinh caption Fanpage Facebook cho một clip (ưu tiên LLM nếu bật, fallback template)."""
    if use_llm and llm_is_configured():
        return _generate_caption_llm(clip_index, clip_segs)
    return _fallback_caption(clip_index, clip_segs)


def plan_clips(
    segments: list[dict],
    total_duration: float,
    *,
    target_min: float = 60.0,
    target_max: float = 90.0,
    start_index: int = 1,
    generate_llm_captions: bool = True,
    log_cb: Optional[Callable[[str], None]] = None,
) -> list[dict]:
    """Chia video thành các đoạn vừa đăng Facebook, căn đúng mốc kết thúc câu (Smart Split)."""
    if not segments:
        clips: list[dict] = []
        cur = 0.0
        idx = max(1, int(start_index))
        dur = max(1.0, total_duration)
        while cur < dur:
            end = min(dur, cur + target_max)
            clips.append({
                "index": idx,
                "filename": f"clip_{idx:02d}.mp4",
                "start": round(cur, 3),
                "end": round(end, 3),
                "duration": round(end - cur, 2),
                "score": 65,
                "reasons": ["Chia đều (video không có thoại)"],
                "segments": [],
                "caption": _fallback_caption(idx, []),
                "rendered": False,
            })
            cur = end
            idx += 1
        return clips

    clips = []
    bucket: list[dict] = []
    clip_start = max(0.0, float(segments[0]["start"]) - 0.15)
    clip_idx = max(1, int(start_index))

    def _flush(buf: list[dict], start_t: float, end_t: float) -> None:
        nonlocal clip_idx
        dur = round(max(0.5, end_t - start_t), 2)
        score, reasons = _score_clip(buf, dur, target_min, target_max)
        rel_segs = [
            {
                "id": s["id"],
                "start": round(max(0.0, float(s["start"]) - start_t), 3),
                "end": round(max(0.1, float(s["end"]) - start_t), 3),
                "text": s["text"],
                "vi_text": s.get("vi_text") or s["text"],
                "dub_text": s.get("dub_text") or s.get("vi_text") or s["text"],
            }
            for s in buf
        ]
        caption = _generate_caption_llm(clip_idx, buf) if generate_llm_captions else _fallback_caption(clip_idx, buf)
        clips.append({
            "index": clip_idx,
            "filename": f"clip_{clip_idx:02d}.mp4",
            "start": round(start_t, 3),
            "end": round(end_t, 3),
            "duration": dur,
            "score": score,
            "reasons": reasons,
            "segments": rel_segs,
            "caption": caption,
            "rendered": False,
        })
        clip_idx += 1

    for i, seg in enumerate(segments):
        bucket.append(seg)
        cur_end = float(seg["end"])
        elapsed = cur_end - clip_start
        txt = (seg.get("vi_text") or seg.get("text") or "").strip()
        is_sentence_end = bool(re.search(r"[.!?。！？…]$", txt))
        next_gap = (float(segments[i + 1]["start"]) - cur_end) if i + 1 < len(segments) else 99.0

        should_cut = (
            (elapsed >= target_min and (is_sentence_end or next_gap >= 0.45))
            or elapsed >= target_max
        )
        if should_cut and i < len(segments) - 1:
            cut_end = min(total_duration or cur_end, cur_end + min(0.2, next_gap / 2.0))
            _flush(bucket, clip_start, cut_end)
            bucket = []
            clip_start = max(cut_end, float(segments[i + 1]["start"]) - 0.15)

    if bucket:
        final_end = (
            min(total_duration, float(bucket[-1]["end"]) + 0.25)
            if total_duration
            else float(bucket[-1]["end"]) + 0.2
        )
        _flush(bucket, clip_start, final_end)

    if log_cb:
        log_cb(f"Smart Split hoàn tất: chia được {len(clips)} clip theo đúng ranh giới câu.")
    return clips
