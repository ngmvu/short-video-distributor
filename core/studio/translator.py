"""Dịch Vietsub & viết lời lồng tiếng tự nhiên qua Antigravity Bridge (save_antigravity_bridge.py),
tự fallback sang OpenAI-compatible hoặc Gemini API nếu Antigravity Bridge chưa kết nối."""
from __future__ import annotations

import json
import os
import re
import time
import uuid
from pathlib import Path
from typing import Callable, Optional

import httpx

from core import antigravity_bridge as ag


def _first_gemini_key() -> str:
    for key in ("GEMINI_API_KEY", "GEMINI_API_KEYS", "GOOGLE_API_KEY"):
        val = (os.getenv(key) or "").strip()
        if val:
            return val.split(",")[0].strip()
    return ""


def bridge_is_ready() -> bool:
    return ag.is_bridge_configured()


def llm_is_configured() -> bool:
    return bridge_is_ready() or bool((os.getenv("OPENAI_API_KEY") or "").strip() or _first_gemini_key())


def _extract_json_obj(raw: str) -> dict:
    txt = (raw or "").strip()
    if txt.startswith("```"):
        txt = re.sub(r"^```(?:json)?\s*|\s*```$", "", txt, flags=re.IGNORECASE | re.DOTALL).strip()
    try:
        return json.loads(txt)
    except json.JSONDecodeError:
        m = re.search(r"\{.*\}", txt, flags=re.DOTALL)
        if m:
            return json.loads(m.group(0))
        raise


def call_antigravity_json(
    title: str,
    instruction: str,
    *,
    timeout_seconds: int = 240,
    log_cb: Optional[Callable[[str], None]] = None,
) -> dict:
    """Đẩy prompt sang Antigravity qua storage/antigravity_bridge.json (save_antigravity_bridge.py) và đợi JSON."""
    req_id = f"studio_{int(time.time())}_{uuid.uuid4().hex[:6]}"
    out_file = ag.output_file_for(req_id)
    try:
        out_file.unlink(missing_ok=True)
    except OSError:
        pass

    full_prompt = (
        f"{instruction}\n\n"
        f"QUAN TRỌNG:\n"
        f"- CHỈ dùng tool `write_file` (Overwrite=true) ghi ĐÚNG 1 JSON object hợp lệ vào file:\n"
        f"  `{out_file}`\n"
        f"- KHÔNG chạy bất kỳ lệnh terminal nào (`run_command`). Web Studio đang theo dõi file JSON này và sẽ đọc ngay khi bạn ghi xong."
    )

    conv_id = ag._post_create_conversation(
        title=title[:80],
        prompt_text=full_prompt,
        tags=["fb-clip-studio", "automation"],
        timeout=25,
    )
    if log_cb:
        log_cb(f"🤖 Đã gửi sang Antigravity Bridge (conv {conv_id[:8]}…), đang chờ kết quả JSON...")

    deadline = time.monotonic() + max(45, int(timeout_seconds))
    while time.monotonic() < deadline:
        time.sleep(2.0)
        if not out_file.is_file() or out_file.stat().st_size == 0:
            continue
        try:
            raw_text = out_file.read_text(encoding="utf-8").strip()
            if not raw_text:
                continue
            parsed = _extract_json_obj(raw_text)
            if isinstance(parsed, dict):
                try:
                    out_file.unlink(missing_ok=True)
                except OSError:
                    pass
                return parsed
        except Exception:
            continue

    try:
        out_file.unlink(missing_ok=True)
    except OSError:
        pass
    raise RuntimeError(f"Quá thời gian chờ ({timeout_seconds}s) phản hồi từ Antigravity Bridge.")


def call_llm_json(
    system_prompt: str,
    user_prompt: str,
    *,
    title: str = "FB Clip Studio",
    temperature: float = 0.5,
    retries: int = 3,
    prefer_antigravity: bool = True,
    log_cb: Optional[Callable[[str], None]] = None,
) -> dict:
    """Ưu tiên Antigravity Bridge (save_antigravity_bridge.py), fallback OpenAI-compatible hoặc Gemini API."""
    if prefer_antigravity and bridge_is_ready():
        try:
            return call_antigravity_json(
                title=title,
                instruction=f"{system_prompt}\n\nDữ liệu đầu vào:\n{user_prompt}",
                log_cb=log_cb,
            )
        except Exception as exc:
            if log_cb:
                log_cb(f"⚠️ Antigravity Bridge lỗi ({exc}), thử fallback sang API trong .env...")

    openai_key = (os.getenv("OPENAI_API_KEY") or "").strip()
    gemini_key = _first_gemini_key()
    if not openai_key and not gemini_key:
        raise RuntimeError(
            "Antigravity Bridge chưa sẵn sàng và cũng chưa có OPENAI_API_KEY / GEMINI_API_KEY trong .env. "
            "Hãy chạy `python scripts/save_antigravity_bridge.py` từ phiên Antigravity."
        )

    last_exc: Exception | None = None
    for attempt in range(retries):
        try:
            if openai_key:
                from core.studio.config import load_studio_config

                cfg = load_studio_config()
                base_url = str(cfg.get("openai_base_url") or "https://api.openai.com/v1").rstrip("/")
                model = str(cfg.get("openai_model") or "gpt-4o-mini").strip()
                with httpx.Client(timeout=90.0) as client:
                    resp = client.post(
                        f"{base_url}/chat/completions",
                        headers={"Authorization": f"Bearer {openai_key}", "Content-Type": "application/json"},
                        json={
                            "model": model,
                            "temperature": temperature,
                            "response_format": {"type": "json_object"},
                            "messages": [
                                {"role": "system", "content": system_prompt},
                                {"role": "user", "content": user_prompt},
                            ],
                        },
                    )
                    resp.raise_for_status()
                    content = resp.json()["choices"][0]["message"]["content"]
                    return _extract_json_obj(content)

            from google import genai
            from google.genai import types

            client = genai.Client(api_key=gemini_key)
            model = (os.getenv("GEMINI_MODEL") or "gemini-2.5-flash").strip()
            resp = client.models.generate_content(
                model=model,
                contents=f"{system_prompt}\n\n{user_prompt}",
                config=types.GenerateContentConfig(
                    temperature=temperature,
                    response_mime_type="application/json",
                ),
            )
            return _extract_json_obj(resp.text or "{}")
        except Exception as exc:
            last_exc = exc
            if attempt < retries - 1:
                time.sleep(2.0 * (2 ** attempt))
    raise RuntimeError(f"Gọi LLM thất bại sau {retries} lần thử: {last_exc}") from last_exc


def translate_segments(
    segments: list[dict],
    *,
    style: str = "hài hước, hoạt hình tự nhiên như người Việt nói chuyện",
    batch_size: int = 40,
    log_cb: Optional[Callable[[str], None]] = None,
) -> list[dict]:
    """Dịch Vietsub + viết lời lồng tiếng tự nhiên (vi_text & dub_text), giữ nguyên số lượng & timestamp."""
    if not segments:
        return segments

    translated = [dict(s) for s in segments]
    total_batches = (len(translated) + batch_size - 1) // batch_size

    system_prompt = (
        "Bạn là biên dịch viên & đạo diễn lồng tiếng chuyên xử lý video hài / hoạt hình Trung Quốc sang tiếng Việt "
        "để đăng Facebook Reels & Fanpage.\n"
        f"Văn phong: {style}.\n"
        "Yêu cầu BẮT BUỘC:\n"
        "1. Dịch thoát ý, dí dỏm, tự nhiên, KHÔNG dịch word-by-word cứng nhắc.\n"
        "2. Với mỗi câu, xuất 3 trường:\n"
        "   - `vi`: phụ đề Vietsub ngắn gọn, rõ ý để hiển thị trên màn hình.\n"
        "   - `dub`: lời thoại lồng tiếng tiếng Việt cực kỳ tự nhiên, có nhịp điệu & biểu cảm để đọc TTS khớp đúng `duration_s`.\n"
        "   - `role`: phân loại nhân vật đang nói câu đó để chọn đúng giọng lồng tiếng, BẮT BUỘC là 1 trong 5 giá trị:\n"
        "       * `child` (trẻ nhỏ / con nít / bé trai / bé gái, vd: gọi 'Mẹ ơi', 'Bố ơi', 'Ông ơi'...)\n"
        "       * `female` (nữ trưởng thành / mẹ / cô gái / chị)\n"
        "       * `male` (nam trưởng thành / bố / thanh niên / anh)\n"
        "       * `elder` (người già / ông nội / bà ngoại / cụ)\n"
        "       * `narrator` (người dẫn chuyện / thuyết minh ngoài khung hình)\n"
        "3. Giữ ĐÚNG số lượng phần tử và đúng `id` đầu vào.\n"
        '4. Chỉ trả về JSON hợp lệ dạng: {"items": [{"id": 1, "vi": "...", "dub": "...", "role": "child"}, ...]}.'
    )

    for b_idx in range(total_batches):
        chunk = translated[b_idx * batch_size : (b_idx + 1) * batch_size]
        payload = [
            {
                "id": item["id"],
                "duration_s": round(max(0.3, float(item["end"]) - float(item["start"])), 2),
                "text": item["text"],
            }
            for item in chunk
        ]
        if log_cb:
            engine_label = "Antigravity Bridge" if bridge_is_ready() else "LLM API"
            log_cb(f"Đang dịch Vietsub & viết lời lồng tiếng qua {engine_label} (batch {b_idx + 1}/{total_batches}, {len(chunk)} câu)...")

        parsed = call_llm_json(
            system_prompt,
            json.dumps({"items": payload}, ensure_ascii=False),
            title=f"Dịch Vietsub & Lồng tiếng ({b_idx + 1}/{total_batches})",
            temperature=0.5,
            log_cb=log_cb,
        )
        valid_roles = {"male", "female", "child", "elder", "narrator"}
        mapping = {}
        for row in parsed.get("items", []):
            if "id" not in row:
                continue
            vi_val = str(row.get("vi") or "").strip()
            dub_val = str(row.get("dub") or vi_val).strip()
            role_val = str(row.get("role") or "narrator").strip().lower()
            if role_val not in valid_roles:
                role_val = "narrator"
            mapping[int(row["id"])] = (vi_val, dub_val, role_val)

        for item in chunk:
            vi, dub, role = mapping.get(int(item["id"]), ("", "", "narrator"))
            item["vi_text"] = vi or item["text"]
            item["dub_text"] = dub or item["vi_text"]
            item["role"] = role

    return translated
