"""Telegram "🤖 Agent" (/agent) — one short prompt to Flow's Agent tab instead of a full script.

  /agent                 then paste a transcript / idea (e.g. a 🎵 Bóc thoại result)
  /agent <text>          same, in one message ("Tạo 4 đoạn …" in the text sets the count)
  🎬 Agent button        under every 🎵 Bóc thoại result: use that video's transcript

The draft shows the exact prompt with buttons 2 / 3 / 4 / 5 đoạn, then the usual
"🎬 Tạo video → gửi Tele" / "🚀 Tạo + Đăng MXH". Flow gets:

    [@nguoi][@khi] (character chips)  Tạo N đoạn để ghép thành một video
    <your text>

and the runner waits for N videos, downloads them in order and merges them (…-full.mp4).

Callback data: "agent:n:<draft_id>:<count>" | "agent:tr:<transcript id>" | "agent:done"
"""
from __future__ import annotations

import html
import re
import uuid
from pathlib import Path
from typing import Any

from telegram import InlineKeyboardButton, InlineKeyboardMarkup
from telegram.constants import ParseMode
from telegram.error import BadRequest

from core.storage import DRAFTS_FILE, append_pending_draft, read_json

COMMANDS = ["agent", "tacnhan"]
CALLBACK_PREFIX = "agent:"
COUNTS = (2, 3, 4, 5)
DEFAULT_COUNT = 3
MAX_PROMPT_CHARS = 3500
_COUNT_IN_TEXT = re.compile(r"\b([2-6])\s*(?:đoạn|doan|cảnh|canh|scenes?|clips?)\b", re.IGNORECASE)
_waiting: set[str] = set()

PROMPT = (
    "🤖 <b>Tạo video bằng Flow Agent (1 prompt)</b>\n"
    "Dán lời thoại (vd kết quả 🎵 Bóc thoại) hoặc ý tưởng vào đây. Bot gửi cho tab Tác nhân:\n"
    "<code>@nguoi @khi  Tạo 3 đoạn để ghép thành một video</code> + nội dung bạn dán,\n"
    "chờ đủ số đoạn, tải về đúng thứ tự rồi ghép lại."
)


def is_waiting(chat_id: str | int) -> bool:
    return str(chat_id) in _waiting


def cancel(chat_id: str | int) -> None:
    _waiting.discard(str(chat_id))


def _character_tags() -> tuple[str, str]:
    from core.tele.approval_bot import _opt_setting

    return _opt_setting("CHARACTER_1_TAG", "@khi"), _opt_setting("CHARACTER_2_TAG", "@nguoi")


def build_agent_idea(text: str, count: int | None = None, title: str = "") -> dict[str, Any]:
    """A queue idea for the simple Agent mode (core.flow_runner.simple_agent_prompt)."""
    text = text.strip()[:MAX_PROMPT_CHARS]
    if count is None:
        found = _COUNT_IN_TEXT.search(text)
        count = int(found.group(1)) if found else DEFAULT_COUNT
    count = max(1, min(int(count), 6))
    khi, nguoi = _character_tags()
    first_line = next((line.strip() for line in text.splitlines() if line.strip()), "")
    first_line = re.sub(r"^\[[\d:]+\]\s*", "", first_line)  # drop a "[0:05]" timestamp
    title = title or f"Agent - {first_line[:50] or 'video'}"
    return {
        "title": title,
        "source": "telegram_agent",
        "agent_prompt": text,
        "character_1": {"ingredient": khi},
        "character_2": {"ingredient": nguoi},
        "scenes": [
            {"scene_title": f"Đoạn {n}/{count}", "prompt": "", "dialogue": "", "first_frame": f"{nguoi} + {khi}"}
            for n in range(1, count + 1)
        ],
    }


def _preview_text(idea: dict[str, Any]) -> str:
    from core.flow_runner import simple_agent_prompt

    khi = idea["character_1"]["ingredient"]
    nguoi = idea["character_2"]["ingredient"]
    prompt = simple_agent_prompt(idea)
    if len(prompt) > 1500:
        prompt = prompt[:1500] + "…"
    return (
        f"🤖 <b>Flow Agent — {len(idea['scenes'])} đoạn</b> · <i>{html.escape(idea['title'])}</i>\n"
        f"Nhân vật chọn sẵn: <b>{html.escape(nguoi)}</b> <b>{html.escape(khi)}</b>\n"
        f"<pre>{html.escape(prompt)}</pre>\n"
        "Chọn số đoạn rồi bấm tạo. Bot chờ đủ số đoạn, tải đúng thứ tự và ghép thành 1 video."
    )


def _markup(draft_id: str, count: int) -> InlineKeyboardMarkup:
    p = CALLBACK_PREFIX
    return InlineKeyboardMarkup(
        [
            [
                InlineKeyboardButton(f"{'✅ ' if n == count else ''}{n} đoạn", callback_data=f"{p}n:{draft_id}:{n}")
                for n in COUNTS
            ],
            [
                InlineKeyboardButton("🎬 Tạo video → gửi Tele", callback_data=f"prod_tele:{draft_id}"),
                InlineKeyboardButton("🚀 Tạo + Đăng MXH", callback_data=f"prod_pub:{draft_id}"),
            ],
            [InlineKeyboardButton("❌ Hủy bỏ", callback_data=f"skip:{draft_id}")],
        ]
    )


async def send_draft(message: Any, text: str, count: int | None = None, title: str = "") -> str:
    if not text.strip():
        await message.reply_text("⚠️ Nội dung trống, hãy dán lời thoại hoặc ý tưởng.")
        return ""
    idea = build_agent_idea(text, count, title)
    draft_id = uuid.uuid4().hex[:16]
    append_pending_draft(draft_id, idea, source="telegram_agent")
    await message.reply_text(
        _preview_text(idea), parse_mode=ParseMode.HTML, reply_markup=_markup(draft_id, len(idea["scenes"]))
    )
    return draft_id


async def handle_command(message: Any, args: list[str]) -> None:
    text = str(getattr(message, "text", "") or "")
    body = text.split(maxsplit=1)[1] if args and len(text.split(maxsplit=1)) > 1 else ""
    if body.strip():
        cancel(message.chat_id)
        await send_draft(message, body)
        return
    await start_mode(message)


async def start_mode(message: Any) -> None:
    """Menu "🤖 Agent" / bare /agent: the next message is the transcript or idea."""
    _waiting.add(str(message.chat_id))
    await message.reply_text(
        PROMPT, parse_mode=ParseMode.HTML,
        reply_markup=InlineKeyboardMarkup([[InlineKeyboardButton("❌ Hủy", callback_data=f"{CALLBACK_PREFIX}done")]]),
    )


async def handle_text(message: Any, text: str) -> bool:
    if not is_waiting(message.chat_id):
        return False
    cancel(message.chat_id)
    await send_draft(message, text)
    return True


# ---------------------------------------------------------------- 🎵 Bóc thoại → Agent

def transcript_markup(transcript_path: Path | None) -> InlineKeyboardMarkup | None:
    """Button under a 🎵 Bóc thoại result: build an Agent draft from that transcript."""
    if transcript_path is None or not re.fullmatch(r"[0-9a-f]{16}", transcript_path.stem):
        return None
    return InlineKeyboardMarkup(
        [[InlineKeyboardButton("🤖 Agent: tạo 3 đoạn từ lời thoại này", callback_data=f"{CALLBACK_PREFIX}tr:{transcript_path.stem}")]]
    )


def transcript_prompt(transcript_id: str) -> tuple[str, str]:
    """(prompt text, title) from storage/transcripts/<id>.json — the same lines 🎵 Bóc thoại shows."""
    from core.link_transcriber import _clock
    from core.transcription import TRANSCRIPT_DIR

    if not re.fullmatch(r"[0-9a-f]{16}", transcript_id):
        raise ValueError("Mã lời thoại không hợp lệ.")
    payload = read_json(TRANSCRIPT_DIR / f"{transcript_id}.json", {})
    lines = [
        f"[{_clock(s.get('start', 0))}] {str(s.get('text') or '').strip()}"
        for s in payload.get("segments") or []
        if str(s.get("text") or "").strip()
    ]
    if not lines:
        raise ValueError("Video này không có lời thoại để tạo kịch bản.")
    title = str(payload.get("title") or "").strip()
    head = f"Video gốc: {title}\n" if title else ""
    return f"{head}Lời thoại:\n" + "\n".join(lines), (f"Agent - {title[:50]}" if title else "")


async def handle_callback(query: Any) -> None:
    data = str(query.data or "")[len(CALLBACK_PREFIX):]
    action, _, arg = data.partition(":")
    if action == "done":
        cancel(query.message.chat_id)
        await query.answer("Đã hủy")
        try:
            await query.edit_message_reply_markup(reply_markup=None)
        except BadRequest:
            pass
        return
    if action == "tr":
        try:
            text, title = transcript_prompt(arg)
        except ValueError as exc:
            await query.answer(str(exc), show_alert=True)
            return
        await query.answer("🤖 Đã tạo bản nháp Agent")
        await send_draft(query.message, text, DEFAULT_COUNT, title)
        return
    if action == "n":
        draft_id, _, raw = arg.partition(":")
        draft = next(
            (d for d in read_json(DRAFTS_FILE, []) if isinstance(d, dict) and d.get("id") == draft_id), None
        )
        if not draft or draft.get("state") != "pending" or not draft.get("idea", {}).get("agent_prompt"):
            await query.answer("Bản nháp này không còn khả dụng.", show_alert=True)
            return
        old = draft["idea"]
        idea = build_agent_idea(old["agent_prompt"], int(raw), old.get("title", ""))
        append_pending_draft(draft_id, idea, source="telegram_agent")
        await query.answer(f"{len(idea['scenes'])} đoạn")
        try:
            await query.edit_message_text(
                _preview_text(idea), parse_mode=ParseMode.HTML, reply_markup=_markup(draft_id, len(idea["scenes"]))
            )
        except BadRequest:
            pass
        return
    await query.answer()

