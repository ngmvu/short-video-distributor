"""Telegram /flowcheck [profile] — open Google Flow with one account and report what the page
looks like (selectors found, models, duration slider, download menu) + screenshots.

Read only: it never clicks Generate, so it uses no credits. Use it after Flow changes its UI.
"""
from __future__ import annotations

import asyncio
import html
import logging
from pathlib import Path
from typing import Any

from telegram import InputMediaPhoto
from telegram.constants import ParseMode

LOGGER = logging.getLogger("short_video_distributor")
COMMANDS = ["flowcheck", "kiemtra_flow"]
MESSAGE_LIMIT = 3800
_running = False
_background_tasks: set[asyncio.Task] = set()


def default_profile() -> str:
    from core.flow_runner import list_flow_profiles

    try:
        profiles = list_flow_profiles()
    except Exception:  # noqa: BLE001
        profiles = []
    return profiles[0].name if profiles else "default"


def _run_probe(profile: str) -> dict[str, Any]:
    from core import flow_probe

    return asyncio.run(flow_probe.probe(profile, headless=True, wait_seconds=10.0))


async def handle(message: Any, args: list[str]) -> None:
    """Start the check in the background so the bot keeps answering other messages."""
    global _running
    if _running:
        await message.reply_text("⏳ Đang kiểm tra Flow rồi, đợi lượt trước xong nhé.")
        return
    profile = (args[0] if args else default_profile()).strip().lower()
    _running = True
    task = asyncio.create_task(run_check(message, profile))
    _background_tasks.add(task)
    task.add_done_callback(_background_tasks.discard)


async def run_check(message: Any, profile: str) -> None:
    global _running
    from core import flow_probe

    status = None
    try:
        status = await message.reply_text(
            f"🔎 Đang mở Google Flow bằng profile <b>{html.escape(profile)}</b> để xem giao diện "
            "(chỉ đọc, không bấm Tạo, không tốn credit)… khoảng 1 phút.",
            parse_mode=ParseMode.HTML,
        )
        report = await asyncio.to_thread(_run_probe, profile)
    except Exception as exc:  # noqa: BLE001
        LOGGER.exception("/flowcheck failed for profile %s", profile)
        error = f"❌ Không kiểm tra được Flow ({profile}): {str(exc)[:300]}"
        await (status.edit_text(error) if status is not None else message.reply_text(error))
        return
    finally:
        _running = False
    text = flow_probe.summary(report)
    await status.edit_text(
        f"<pre>{html.escape(text[:MESSAGE_LIMIT])}</pre>", parse_mode=ParseMode.HTML
    )
    shots = [Path(p) for p in report.get("screenshots") or [] if Path(p).is_file()]
    if shots:
        handles = [path.open("rb") for path in shots[:10]]
        try:
            await message.reply_media_group(
                [InputMediaPhoto(handle, caption=path.name) for handle, path in zip(handles, shots)]
            )
        except Exception:  # noqa: BLE001
            LOGGER.exception("/flowcheck: could not send screenshots")
        finally:
            for handle in handles:
                handle.close()
    report_file = Path(str(report.get("report_file") or ""))
    if report_file.is_file():
        with report_file.open("rb") as handle:
            await message.reply_document(handle, filename=report_file.name, caption="Báo cáo đầy đủ (JSON)")
