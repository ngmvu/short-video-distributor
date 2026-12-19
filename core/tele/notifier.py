from __future__ import annotations

import asyncio
import html
import json
import logging
import re
from pathlib import Path
from typing import Any

import requests
from telegram import Bot, InlineKeyboardMarkup
from telegram.error import NetworkError, TimedOut

from core.config import get_setting

LOGGER = logging.getLogger("short_video_distributor")
TELEGRAM_UPLOAD_LIMIT = 50 * 1024 * 1024
TELEGRAM_WRITE_TIMEOUT = 300.0
TELEGRAM_READ_TIMEOUT = 180.0
TELEGRAM_CONNECT_TIMEOUT = 60.0
TELEGRAM_POOL_TIMEOUT = 60.0


def _report_caption(title: str, status_dict: dict[str, Any]) -> str:
    labels = {
        "youtube": "YouTube Shorts",
        "tiktok": "TikTok",
        "facebook": "Facebook Reels",
    }

    def build(title_limit: int, detail_limit: int, url_limit: int) -> str:
        lines = [f"<b>Kết quả đăng video: {html.escape(title[:title_limit])}</b>"]
        for platform, label in labels.items():
            result = status_dict.get(
                platform, {"success": False, "error": "Không có kết quả"}
            )
            if result.get("skipped"):
                lines.append(f"⏭️ <b>{label}:</b> Bỏ qua")
            elif result.get("success"):
                url = result.get("url")
                if isinstance(url, str) and url.startswith("https://") and len(url) <= url_limit:
                    detail = (
                        f'<a href="{html.escape(url, quote=True)}">Xem bài đăng</a>'
                    )
                else:
                    detail = html.escape(
                        str(
                            result.get("message")
                            or f"Mã: {result.get('id', 'đã gửi')}"
                        )[:detail_limit]
                    )
                lines.append(f"✅ <b>{label}:</b> {detail}")
            else:
                error = str(result.get("error", "Không rõ nguyên nhân"))[
                    :detail_limit
                ]
                lines.append(f"❌ <b>{label}:</b> {html.escape(error)}")
        return "\n".join(lines)

    title_limit, detail_limit, url_limit = 180, 300, 200
    while True:
        caption = build(title_limit, detail_limit, url_limit)
        if len(caption.encode("utf-16-le")) // 2 <= 1000:
            return caption
        title_limit = max(20, title_limit // 2)
        detail_limit = max(20, detail_limit // 2)
        url_limit = max(40, url_limit // 2)


def _scene_number_for_clip(clip: Path, fallback: int) -> int:
    match = re.search(r"-scene(\d+)$", clip.stem)
    return int(match.group(1)) if match else fallback


_ACCOUNT_FAILURE_LABELS = {
    "auth": "🔑 Hết phiên / không mở được project — cần đăng nhập lại",
    "credit": "💳 Hết credit",
    "policy": "🚫 Flow từ chối prompt (nội dung, hoặc tài khoản hết credit)",
    "generation": "❌ Flow báo tạo video thất bại (có thể do unusual activity)",
    "timeout": "⏱ Trang Flow không phản hồi kịp",
    "incomplete": "⚠️ Agent dừng sớm, thiếu cảnh",
    "other": "❌ Lỗi khác",
}


RAW_PROMPT_LIMIT = 3900  # Telegram allows 4096 characters per message


def raw_prompt_messages(idea: dict[str, Any]) -> list[str]:
    """HTML messages with the raw Flow prompt of every scene, each in a tap-to-copy <pre> block."""
    from core.flow_runner import manual_flow_prompts

    title = str(idea.get("title") or "Video").strip()
    parts = []
    for item in manual_flow_prompts(idea):
        tags = " ".join(str(t) for t in item.get("tags") or [])
        head = f"🎬 <b>{html.escape(str(item['label']))}</b>"
        if tags:
            head += f" · gắn nhân vật ở Ingredients: {html.escape(tags)}"
        budget = RAW_PROMPT_LIMIT - len(head) - 200
        parts.append(f"{head}\n<pre>{html.escape(str(item['prompt'])[:budget])}</pre>")
    if not parts:
        return []
    header = f"📋 <b>Prompt thô cho Flow</b> — {html.escape(title[:120])}\n<i>Chạm vào khung để copy, dán vào Google Flow nếu muốn tạo bằng tay.</i>"
    messages, current = [], header
    for part in parts:
        if len(current) + len(part) + 2 > RAW_PROMPT_LIMIT:
            messages.append(current)
            current = part
        else:
            current = f"{current}\n\n{part}"
    messages.append(current)
    return messages


async def send_raw_prompts(bot: Bot, chat_id: str | int, idea: dict[str, Any]) -> None:
    """Send the raw Flow prompts of a script. Never raises: the script card already went out."""
    try:
        messages = raw_prompt_messages(idea)
    except Exception:  # noqa: BLE001
        LOGGER.warning("Không dựng được prompt thô cho Flow.", exc_info=True)
        return
    for text in messages:
        try:
            await bot.send_message(chat_id=chat_id, text=text, parse_mode="HTML")
        except Exception:  # noqa: BLE001
            LOGGER.warning("Không gửi được prompt thô lên Telegram.", exc_info=True)
            return


def account_display(run: dict[str, Any]) -> str:
    """The Google email of the Flow account (the profile letter only when the email is unknown)."""
    email = str(run.get("email") or "").strip()
    return email or f"profile {run.get('profile') or '?'} (chưa đọc được email)"


def made_by_text(runs: list[dict[str, Any]]) -> str:
    """HTML: which Google account / Gemini API key made which scenes of the video ("" when none)."""
    lines = []
    for run in runs:
        done = sorted(int(n) for n in (run.get("done") or []))
        if done:
            scenes = ", ".join(str(n) for n in done)
            if run.get("profile") == "Gemini API":  # core.gemini.omni_video, before Google Flow
                key_scenes = run.get("key_scenes") or {}
                if isinstance(key_scenes, dict) and key_scenes:
                    for key_label, key_done in key_scenes.items():
                        nums = sorted(int(n) for n in (key_done or []))
                        if nums:
                            s = ", ".join(str(n) for n in nums)
                            lines.append(
                                f"🎬 Tạo bằng <b>{html.escape(account_display(run))}</b> · "
                                f"tài khoản <b>{html.escape(str(key_label))}</b> (cảnh {s})"
                            )
                    continue
                lines.append(f"🎬 Tạo bằng <b>{html.escape(account_display(run))}</b> (cảnh {scenes})")
                continue
            lines.append(f"👤 Tạo bằng tài khoản Flow: <b>{html.escape(account_display(run))}</b> (cảnh {scenes})")
    return "\n".join(lines)


def format_account_report(title: str, runs: list[dict[str, Any]]) -> str:
    """HTML report of one Flow/API run: which accounts failed (and why), which ones made the video."""
    failed = [run for run in runs if run.get("kind")]
    head = f"❗ {len(failed)}/{len(runs)} tài khoản lỗi" if failed else "không có tài khoản lỗi"
    lines = [f"👤 <b>Tài khoản Flow: {head}</b>", f"🎬 {html.escape(title[:150])}"]
    for run in runs:
        done, requested = run.get("done") or [], run.get("requested") or []
        made = f"tạo được {len(done)}/{len(requested)} video"
        name = html.escape(account_display(run))
        kind = run.get("kind")
        if not kind:
            lines.append(f"✅ <b>{name}</b>: {made}")
        else:
            label = _ACCOUNT_FAILURE_LABELS.get(str(kind), _ACCOUNT_FAILURE_LABELS["other"])
            lines.append(f"• <b>{name}</b>: {label} · {made}")
            if run.get("error") and kind not in {"generation", "policy"}:  # those labels say it all
                lines.append(f"   <i>{html.escape(str(run['error']))}</i>")
        key_scenes = run.get("key_scenes") or {}
        if isinstance(key_scenes, dict) and key_scenes:
            for key_label, key_done in key_scenes.items():
                nums = sorted(int(n) for n in (key_done or []))
                if nums:
                    s = ", ".join(str(n) for n in nums)
                    lines.append(f"   ↳ 🔑 <b>{html.escape(str(key_label))}</b>: cảnh {s}")
    return "\n".join(lines)[:3900]


async def _send_scene_failure_notice(
    failures: list[dict[str, Any]], bot: Bot | None
) -> None:
    if not failures:
        return

    lines = ["⚠️ <b>Các cảnh không tạo được video:</b>"]
    for failure in failures:
        scene_number = failure.get("scene_number", "?")
        scene_title = str(failure.get("scene_title") or "").strip()
        detail = str(failure.get("error") or "Không có video tải về.")
        label = f"Cảnh {scene_number}"
        if scene_title:
            label += f" — {scene_title}"
        lines.append(f"❌ <b>{html.escape(label)}</b>: {html.escape(detail[:500])}")
    text = "\n".join(lines)
    chat_id = get_setting("TELEGRAM_CHAT_ID")

    if bot is not None:
        try:
            await bot.send_message(
                chat_id=chat_id,
                text=text,
                parse_mode="HTML",
            )
            return
        except (TimedOut, NetworkError) as exc:
            LOGGER.warning(
                "Không gửi được thông báo lỗi cảnh qua bot (%s), thử HTTP trực tiếp.",
                exc,
            )

    token = get_setting("TELEGRAM_BOT_TOKEN")

    def _post_failure_notice() -> None:
        response = requests.post(
            f"https://api.telegram.org/bot{token}/sendMessage",
            data={"chat_id": chat_id, "text": text, "parse_mode": "HTML"},
            timeout=60,
        )
        response.raise_for_status()
        payload = response.json()
        if not payload.get("ok"):
            raise RuntimeError(f"Telegram scene failure notice failed: {payload}")

    await asyncio.to_thread(_post_failure_notice)


async def _send_single_video_file(
    path: Path,
    caption: str,
    bot: Bot,
    chat_id: str,
    token: str,
    reply_markup: InlineKeyboardMarkup | None = None,
) -> None:
    if not path.is_file():
        LOGGER.warning("Tệp video không tồn tại để gửi: %s", path)
        return
    method = (
        "sendDocument"
        if path.stat().st_size > TELEGRAM_UPLOAD_LIMIT
        else "sendVideo"
    )
    field = "document" if method == "sendDocument" else "video"

    try:
        with path.open("rb") as f:
            if method == "sendDocument":
                await bot.send_document(
                    chat_id=chat_id,
                    document=f,
                    caption=caption,
                    parse_mode="HTML",
                    reply_markup=reply_markup,
                    write_timeout=TELEGRAM_WRITE_TIMEOUT,
                    read_timeout=TELEGRAM_READ_TIMEOUT,
                    connect_timeout=TELEGRAM_CONNECT_TIMEOUT,
                    pool_timeout=TELEGRAM_POOL_TIMEOUT,
                )
            else:
                await bot.send_video(
                    chat_id=chat_id,
                    video=f,
                    caption=caption,
                    parse_mode="HTML",
                    supports_streaming=True,
                    reply_markup=reply_markup,
                    write_timeout=TELEGRAM_WRITE_TIMEOUT,
                    read_timeout=TELEGRAM_READ_TIMEOUT,
                    connect_timeout=TELEGRAM_CONNECT_TIMEOUT,
                    pool_timeout=TELEGRAM_POOL_TIMEOUT,
                )
        return
    except (TimedOut, NetworkError) as exc:
        LOGGER.warning(
            "Gửi video '%s' lên Telegram qua httpx bị timeout (%s), đang thử gửi lại qua HTTP trực tiếp...",
            path.name,
            exc,
        )

    def _sync_upload() -> None:
        with path.open("rb") as f:
            response = requests.post(
                f"https://api.telegram.org/bot{token}/{method}",
                data={
                    "chat_id": chat_id,
                    "caption": caption,
                    "parse_mode": "HTML",
                    **({"supports_streaming": "true"} if method == "sendVideo" else {}),
                    **({"reply_markup": json.dumps(reply_markup.to_dict())} if reply_markup else {}),
                },
                files={field: f},
                timeout=300,
            )
        response.raise_for_status()
        payload = response.json()
        if not payload.get("ok"):
            raise RuntimeError(f"Telegram video upload failed: {payload}")

    await asyncio.to_thread(_sync_upload)


def _flow_buttons(path: Path, with_publish: bool = False) -> InlineKeyboardMarkup | None:
    """🧽 Xóa logo (and ✨ Caption & đăng) under a Flow video; never blocks sending the video."""
    try:
        from core.tele.import_bot import flow_video_markup  # lazy: import_bot imports this module

        return flow_video_markup(path, with_publish=with_publish)
    except Exception:  # noqa: BLE001
        LOGGER.warning("Không tạo được nút xóa logo cho %s", path.name, exc_info=True)
        return None


async def send_final_report(
    video_path: str,
    title: str,
    status_dict: dict[str, Any],
    bot: Bot | None = None,
    scene_clips: list[str | Path] | None = None,
    scenes_info: list[dict[str, Any]] | None = None,
    scene_failures: list[dict[str, Any]] | None = None,
    made_by: str = "",
) -> None:
    path = Path(video_path)
    if not path.is_file():
        raise FileNotFoundError(f"Video file does not exist: {path}")
    chat_id = get_setting("TELEGRAM_CHAT_ID")
    token = get_setting("TELEGRAM_BOT_TOKEN")

    valid_clips = [
        Path(c)
        for c in (scene_clips or [])
        if Path(c).is_file() and Path(c).resolve() != path.resolve()
    ]
    if valid_clips and bot is not None:
        for idx, clip in enumerate(valid_clips, start=1):
            scene_number = _scene_number_for_clip(clip, idx)
            dialogue = ""
            if scenes_info and scene_number - 1 < len(scenes_info):
                sc = scenes_info[scene_number - 1]
                if isinstance(sc, dict):
                    dialogue = str(sc.get("dialogue") or "").strip()
            clip_caption = (
                f"🎬 <b>Cảnh {scene_number} — {html.escape(title[:300])}</b>"
            )
            if dialogue:
                clip_caption += f'\n💬 <i>"{html.escape(dialogue[:300])}"</i>'
            clip_caption += "\n📁 <i>Clip gốc từng cảnh (dùng để sửa bằng CapCut)</i>"
            try:
                await _send_single_video_file(
                    clip, clip_caption, bot, chat_id, token, _flow_buttons(clip)
                )
                await asyncio.sleep(0.5)
            except Exception as clip_exc:
                LOGGER.warning("Không gửi được clip cảnh %d: %s", idx, clip_exc)

    caption = _report_caption(title, status_dict)
    if made_by:
        caption = f"{caption}\n{made_by}"[:1024]
    method = "sendDocument" if path.stat().st_size > TELEGRAM_UPLOAD_LIMIT else "sendVideo"

    if bot is not None:
        try:
            with path.open("rb") as video:
                if method == "sendDocument":
                    await bot.send_document(
                        chat_id=chat_id,
                        document=video,
                        caption=caption,
                        parse_mode="HTML",
                        write_timeout=TELEGRAM_WRITE_TIMEOUT,
                        read_timeout=TELEGRAM_READ_TIMEOUT,
                        connect_timeout=TELEGRAM_CONNECT_TIMEOUT,
                        pool_timeout=TELEGRAM_POOL_TIMEOUT,
                    )
                else:
                    await bot.send_video(
                        chat_id=chat_id,
                        video=video,
                        caption=caption,
                        parse_mode="HTML",
                        write_timeout=TELEGRAM_WRITE_TIMEOUT,
                        read_timeout=TELEGRAM_READ_TIMEOUT,
                        connect_timeout=TELEGRAM_CONNECT_TIMEOUT,
                        pool_timeout=TELEGRAM_POOL_TIMEOUT,
                    )
        except (TimedOut, NetworkError) as exc:
            LOGGER.warning(
                "Gửi báo cáo video qua httpx/Telegram bị timeout (%s), đang thử lại qua HTTP trực tiếp (timeout 300s)...",
                exc,
            )
        else:
            await _send_scene_failure_notice(scene_failures or [], bot)
            return

    def _post_report_sync() -> None:
        with path.open("rb") as video:
            response = requests.post(
                f"https://api.telegram.org/bot{token}/{method}",
                data={"chat_id": chat_id, "caption": caption, "parse_mode": "HTML"},
                files={"document" if method == "sendDocument" else "video": video},
                timeout=300,
            )
        response.raise_for_status()
        payload = response.json()
        if not payload.get("ok"):
            raise RuntimeError(f"Telegram report upload failed: {payload}")

    await asyncio.to_thread(_post_report_sync)
    await _send_scene_failure_notice(scene_failures or [], bot)


async def send_video_to_telegram(
    video_path: str,
    title: str,
    bot: Bot,
    scene_clips: list[str | Path] | None = None,
    scenes_info: list[dict[str, Any]] | None = None,
    scene_failures: list[dict[str, Any]] | None = None,
    postprocess_note: str = "",
    made_by: str = "",
) -> None:
    path = Path(video_path)
    if not path.is_file():
        raise FileNotFoundError(f"Video file does not exist: {path}")
    chat_id = get_setting("TELEGRAM_CHAT_ID")
    token = get_setting("TELEGRAM_BOT_TOKEN")

    valid_clips = [
        Path(c)
        for c in (scene_clips or [])
        if Path(c).is_file() and Path(c).resolve() != path.resolve()
    ]

    # 1. Gửi từng cảnh riêng lẻ (clip gốc không sửa gì để tự sửa bằng CapCut)
    if valid_clips:
        for idx, clip in enumerate(valid_clips, start=1):
            scene_number = _scene_number_for_clip(clip, idx)
            dialogue = ""
            if scenes_info and scene_number - 1 < len(scenes_info):
                sc = scenes_info[scene_number - 1]
                if isinstance(sc, dict):
                    dialogue = str(sc.get("dialogue") or "").strip()

            clip_caption = (
                f"🎬 <b>Cảnh {scene_number} — {html.escape(title[:300])}</b>"
            )
            if dialogue:
                clip_caption += f'\n💬 <i>"{html.escape(dialogue[:300])}"</i>'
            clip_caption += "\n📁 <i>Clip gốc từng cảnh (dùng để xem & sửa bằng CapCut)</i>"

            try:
                await _send_single_video_file(
                    clip, clip_caption, bot, chat_id, token, _flow_buttons(clip)
                )
                await asyncio.sleep(0.5)
            except Exception as clip_exc:
                LOGGER.warning(
                    "Không gửi được clip cảnh %d (%s): %s",
                    idx,
                    clip.name,
                    clip_exc,
                )

    # 2. Gửi video đã gộp hoàn chỉnh bằng FFmpeg (hoặc bản đã xóa logo + ghép meme)
    note_safe = html.escape(postprocess_note[:350]) if postprocess_note else ""
    if valid_clips:
        tail = (
            note_safe
            if note_safe
            else f"🎞️ <b>Video hoàn chỉnh (Ghép nối {len(valid_clips)} cảnh bằng FFmpeg — Gốc không chỉnh sửa)</b>"
        )
        full_caption = f"✅ <b>Kịch bản đã duyệt: {html.escape(title[:600])}</b>\n{tail}"
    else:
        full_caption = f"✅ Kịch bản đã duyệt: {html.escape(title[:700])}"
        if note_safe:
            full_caption += f"\n{note_safe}"

    if made_by:
        full_caption += f"\n{made_by}"
    await _send_single_video_file(
        path, full_caption[:1024], bot, chat_id, token, _flow_buttons(path, with_publish=True)
    )
    await _send_scene_failure_notice(scene_failures or [], bot)


async def send_video_file(
    path: str | Path,
    caption: str,
    bot: Bot,
    chat_id: str | int,
    reply_markup: InlineKeyboardMarkup | None = None,
) -> None:
    """Send one video (playable inline; as a file above 50 MB) with a retry over plain HTTP."""
    await _send_single_video_file(
        Path(path), caption, bot, str(chat_id), get_setting("TELEGRAM_BOT_TOKEN"), reply_markup
    )


async def send_manual_post_pack(
    bot: Bot, chat_id: str, title: str, video: Path | None, idea: dict[str, Any], targets: list[str],
    header: str = "",
) -> None:
    """📨 A video out of the schedule: the video once + a copy-ready caption block per target, to post
    whenever you like. Never raises."""
    from telegram.constants import ParseMode

    from core.publish_schedule import manual_captions

    if video is not None and Path(video).is_file():
        try:
            await _send_single_video_file(
                Path(video), ((header or "📨 Video để bạn tự đăng") + f": {title}")[:900], bot, chat_id,
                get_setting("TELEGRAM_BOT_TOKEN"),
            )
        except Exception:  # noqa: BLE001
            LOGGER.warning("Không gửi được video tự đăng lên Telegram (%s).", video, exc_info=True)
    elif header:
        try:
            await bot.send_message(chat_id=chat_id, text=f"{header}: {title}")
        except Exception:  # noqa: BLE001
            LOGGER.warning("Không gửi được thông báo tự đăng lên Telegram.", exc_info=True)
    for label, text in manual_captions(idea, targets):
        try:
            await bot.send_message(
                chat_id=chat_id,
                text=f"📋 <b>{html.escape(label)}</b> (chạm để copy):\n\n<pre>{html.escape(text[:3500])}</pre>",
                parse_mode=ParseMode.HTML,
                disable_web_page_preview=True,
            )
        except Exception:  # noqa: BLE001
            LOGGER.warning("Không gửi được caption %s lên Telegram.", label, exc_info=True)


async def send_facebook_manual_pack(bot: Bot, chat_id: str, title: str, fb_status: dict[str, Any]) -> None:
    """👤 Personal Facebook (no API): send the ready video + copy-ready caption & hashtags to Telegram."""
    from telegram.constants import ParseMode

    raw = fb_status.get("video_path")
    video = Path(str(raw)) if raw else None
    account = str(fb_status.get("account") or "Facebook").strip()
    if video is not None and video.is_file():
        try:
            await _send_single_video_file(
                video, f"📘 Video sẵn sàng đăng {account}: {title}", bot, chat_id, get_setting("TELEGRAM_BOT_TOKEN"),
            )
        except Exception:  # noqa: BLE001
            LOGGER.warning("Không gửi được video Facebook lên Telegram (%s).", video, exc_info=True)
    caption = str(fb_status.get("caption") or "").strip()
    if caption:
        try:
            await bot.send_message(
                chat_id=chat_id,
                text=f"📋 <b>Caption & Hashtag đăng {html.escape(account)} (chạm để copy):</b>\n\n"
                f"<pre>{html.escape(caption[:3500])}</pre>",
                parse_mode=ParseMode.HTML,
                disable_web_page_preview=True,
            )
        except Exception:  # noqa: BLE001
            LOGGER.warning("Không gửi được caption/hashtag Facebook lên Telegram.", exc_info=True)
