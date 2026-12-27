"""Telegram "📥 Import video" — bring a video into storage/downloads, then act on it.

Send a video to the bot (as video or file, ≤20 MB — the Bot API download limit), a Reel / TikTok /
YouTube Shorts link (downloaded with yt-dlp, any size up to 200 MB), or a path to a video on this
machine. The bot saves it into storage/downloads (so it also shows up on the Web UI)
and offers buttons:
  🧽 Xóa logo ✦     — remove the Gemini sparkle (result gets the same buttons);
  🎙 Tách giọng → 🤖 Antigravity caption — Whisper takes the speech, Antigravity writes the caption of
                      every target (core.upload_captions) → preview, toggle ▶️ YouTube / 👤 FB cá nhân /
                      📄 FB Page / 🎵 TikTok → 🚀 Đăng ngay (same posting path as 🗓 Lịch đăng, video as is).
                      Runs by itself for a video you send; ✨ Gemini xem video is the other writer.
  🚀 Đăng ngay / 🗓 Lên lịch — right on the imported video: with no caption yet, 🤖 Antigravity writes it
                      first, then the bot posts at once / opens the slot picker.

Every imported video goes to 🤖 Antigravity right away (when the bridge is connected): it WATCHES the
video, writes the captions and proposes the edits — 🧽 erase the ✦ logo / ✂️ cut the Veo logo if it saw
one, 🎭 which meme to splice in and where (khỉ & người only). Each edit is a toggle on the preview; they
are applied when posting. 🐒 Khỉ & người videos posted to ▶️ YouTube always get the subscribe outro.

Videos sent outside any mode are imported too. Button state lives in storage/telegram_imports.json
so buttons keep working after a bot restart.

Callback data: "imp:<action>:<token>"
"""
from __future__ import annotations

import asyncio
import html
import logging
import re
import secrets
import shutil
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from filelock import FileLock
from telegram import InlineKeyboardButton, InlineKeyboardMarkup
from telegram.constants import ParseMode
from telegram.error import BadRequest

from core import publish_schedule as ps
from core.config import DOWNLOADS_DIR, STORAGE_DIR
from core.storage import read_json, save_publish_report, save_video_social_metadata, write_json_atomic
from core.tele import watermark_bot
from core.tele.notifier import send_video_file

LOGGER = logging.getLogger("short_video_distributor.import_bot")
COMMANDS = ["import", "nhap_video"]
CALLBACK_PREFIX = "imp:"
STATE_FILE = STORAGE_DIR / "telegram_imports.json"
MAX_ENTRIES = 60
VIDEO_EXTENSIONS = (".mp4", ".mov", ".webm", ".mkv", ".m4v")
MAX_LINKS = 5  # links imported from one message (one after another: Whisper is heavy)
_waiting: set[str] = set()
_busy: set[str] = set()  # tokens with a caption/publish job running (double-tap guard)
_background_tasks: set[asyncio.Task[None]] = set()

PROMPT = (
    "📥 <b>Import video</b>\n"
    "Gửi video vào đây (dạng video hoặc file, tối đa 1 GB),\n"
    "hoặc dán <b>link Reel</b> Facebook / TikTok / YouTube Shorts (bot tự tải video về),\n"
    "hoặc dán đường dẫn file trên máy (vd: <code>E:\\Videos\\clip.mp4</code>).\n"
    "Video được lưu vào <code>storage/downloads</code> (có luôn trên Web UI) kèm các nút thao tác "
    "(xóa/che logo, tách giọng viết caption, 🚀 đăng ngay / 🗓 lên lịch đăng, hoặc remake prompt Flow) để bạn chọn.\n"
    "<i>⚠️ Đăng lại nguyên video của người khác dễ bị gậy bản quyền / giảm reach — nên remake hoặc dùng video của mình.</i>"
)


# ---------------------------------------------------------------- state

def _load() -> dict[str, dict[str, Any]]:
    data = read_json(STATE_FILE, {})
    return data if isinstance(data, dict) else {}


def _save(state: dict[str, dict[str, Any]]) -> None:
    if len(state) > MAX_ENTRIES:
        newest = sorted(state.items(), key=lambda kv: kv[1].get("created", 0))[-MAX_ENTRIES:]
        state = dict(newest)
    STORAGE_DIR.mkdir(parents=True, exist_ok=True)
    write_json_atomic(STATE_FILE, state)


def _get(token: str) -> dict[str, Any] | None:
    entry = _load().get(token)
    return entry if isinstance(entry, dict) else None


def _lock() -> FileLock:
    # The render worker (scene videos) and the bot poller both write this file.
    STORAGE_DIR.mkdir(parents=True, exist_ok=True)
    return FileLock(str(STATE_FILE) + ".lock", timeout=30)


def _update(token: str, **fields: Any) -> dict[str, Any] | None:
    with _lock():
        state = _load()
        if token not in state:
            return None
        state[token].update(fields)
        _save(state)
        return state[token]


def register(video: Path) -> str:
    """Remember a video in storage/downloads and return the token its buttons carry."""
    token = secrets.token_hex(5)
    with _lock():
        state = _load()
        state[token] = {
            "video": video.name,
            "created": time.time(),
            "social_posts": None,
            "title": video.stem,
            "published": False,
            "crop_veo": True,
        }
        _save(state)
    return token


def _video_path(entry: dict[str, Any]) -> Path | None:
    name = str(entry.get("video") or "")
    if not name or Path(name).name != name:
        return None
    path = DOWNLOADS_DIR / name
    return path if path.is_file() else None


# ---------------------------------------------------------------- import

def safe_video_name(original: str) -> str:
    """Free file name in storage/downloads, keeping the original stem when possible."""
    raw = Path(original or "")
    stem = re.sub(r'[<>:"/\\|?*\x00-\x1f]+', "_", raw.stem).strip(" ._")[:90]
    if not stem:
        stem = "telegram_" + datetime.now().strftime("%Y%m%d_%H%M%S")
    DOWNLOADS_DIR.mkdir(parents=True, exist_ok=True)
    name = f"{stem}.mp4"
    if (DOWNLOADS_DIR / name).exists():
        name = f"{stem}_{int(time.time())}.mp4"
    return name


def resolve_source_path(text: str) -> Path | None:
    """A pasted path (or a file name already in storage/downloads) → existing video file."""
    raw = text.strip().strip('"').strip("'").strip()
    if not raw or "\n" in raw or not raw.lower().endswith(VIDEO_EXTENSIONS):
        return None
    candidate = Path(raw).expanduser()
    if not candidate.is_absolute():
        candidate = DOWNLOADS_DIR / raw
    try:
        resolved = candidate.resolve(strict=True)
    except OSError:
        return None
    return resolved if resolved.is_file() and resolved.stat().st_size > 0 else None


def import_local_file(source: Path) -> Path:
    """Copy a video into storage/downloads (no copy if it is already there)."""
    if source.parent == DOWNLOADS_DIR.resolve():
        return source
    destination = DOWNLOADS_DIR / safe_video_name(source.name)
    shutil.copy2(source, destination)
    return destination


def _attachment(message: Any) -> Any | None:
    if getattr(message, "video", None):
        return message.video
    document = getattr(message, "document", None)
    if document and str(getattr(document, "mime_type", "") or "").startswith("video/"):
        return document
    return None


# ---------------------------------------------------------------- views

def _targets(entry: dict[str, Any]) -> list[str]:
    """Where this video goes: its own picks, else the 🔍 Quét / 🚀 Đăng ngay default."""
    raw = entry.get("targets")
    if isinstance(raw, list):
        return [t for t in ps.TARGETS if t in raw]
    return ps.scan_targets(ps.load_config())


def _logo_buttons(token: str) -> list[InlineKeyboardButton]:
    return [
        InlineKeyboardButton("🧽 Xóa logo ✦", callback_data=f"{CALLBACK_PREFIX}logo:{token}"),
        InlineKeyboardButton("✂️ Xóa logo Veo", callback_data=f"{CALLBACK_PREFIX}veo:{token}"),
        InlineKeyboardButton("🐒 Che logo", callback_data=f"{CALLBACK_PREFIX}stk:{token}"),
        InlineKeyboardButton("🔔 Che Đăng ký", callback_data=f"{CALLBACK_PREFIX}sub:{token}"),
    ]


def _caption_buttons(token: str) -> list[InlineKeyboardButton]:
    return [
        InlineKeyboardButton("🎙 Antigravity caption", callback_data=f"{CALLBACK_PREFIX}agc:{token}"),
        InlineKeyboardButton("📖 Caption Cổ Tích (Kids YT)", callback_data=f"{CALLBACK_PREFIX}agk:{token}"),
    ]


def _remake_buttons(token: str) -> list[InlineKeyboardButton]:
    return [
        InlineKeyboardButton(
            "🎬 Remake có thoại (@khi+@nguoi)",
            callback_data=f"{CALLBACK_PREFIX}rmk:{token}",
        ),
        InlineKeyboardButton(
            "🐒 Chỉ @khi (không lời)",
            callback_data=f"{CALLBACK_PREFIX}rmks:{token}",
        ),
    ]


def _post_button_rows(token: str) -> list[list[InlineKeyboardButton]]:
    """🚀 / 🗓 straight from the imported video: separate Khỉ & người vs Thiếu nhi (YouTube only)."""
    return [
        [
            InlineKeyboardButton("🚀 Đăng ngay (Khỉ & người)", callback_data=f"{CALLBACK_PREFIX}pub:{token}"),
            InlineKeyboardButton("🗓 Lịch khỉ & người", callback_data=f"{CALLBACK_PREFIX}sch:{token}"),
        ],
        [
            InlineKeyboardButton("🧒 Đăng ngay Kids (YT)", callback_data=f"{CALLBACK_PREFIX}pubk:{token}"),
            InlineKeyboardButton("🧒 Lịch thiếu nhi (YT)", callback_data=f"{CALLBACK_PREFIX}schk:{token}"),
        ],
    ]


def _aspect_buttons(token: str) -> list[InlineKeyboardButton]:
    return [
        InlineKeyboardButton("📱 Đổi 9:16 (mờ viền)", callback_data=f"{CALLBACK_PREFIX}to916:{token}"),
        InlineKeyboardButton("🖥 Đổi 16:9 (mờ viền)", callback_data=f"{CALLBACK_PREFIX}to169:{token}"),
    ]


def actions_markup(token: str, include_remake: bool = True) -> InlineKeyboardMarkup:
    rows = [_logo_buttons(token), _aspect_buttons(token), _caption_buttons(token), *_post_button_rows(token)]
    if include_remake:
        rows.append(_remake_buttons(token))
    return InlineKeyboardMarkup(rows)


def flow_video_markup(video: str | Path, with_publish: bool = False) -> InlineKeyboardMarkup | None:
    """Buttons for a Flow scene / full video the worker sends to Telegram (None if not in downloads)."""
    video = Path(video)
    if not video.is_file() or video.resolve().parent != DOWNLOADS_DIR.resolve():
        return None
    token = register(video)
    if with_publish:
        return actions_markup(token, include_remake=False)
    return InlineKeyboardMarkup([_logo_buttons(token)])


def _imported_text(video: Path) -> str:
    size_mb = video.stat().st_size / 1024 / 1024
    return (
        f"📥 Đã import <code>{html.escape(video.name)}</code> ({size_mb:.1f} MB) vào "
        "<code>storage/downloads</code> — có trên Web UI.\nChọn việc tiếp theo "
        "(🚀 Đăng ngay / 🗓 Lên lịch: chưa có caption thì 🤖 Antigravity viết trước):"
    )


def _cut(text: str, limit: int) -> str:
    text = str(text or "").strip()
    return text if len(text) <= limit else text[: limit - 1].rstrip() + "…"


CAPTION_BY = {"antigravity": "🤖 Antigravity (xem video + lời thoại)", "gemini": "✨ Gemini (xem video)"}


def _crop_veo(entry: dict[str, Any]) -> bool:
    return bool(entry.get("crop_veo", False))


def _edit_fields(edit: dict[str, Any] | None, kids: bool = False) -> dict[str, Any]:
    """Entry fields from 🤖 Antigravity's "edit" (what it saw / would add) — the toggles' start values."""
    edit = edit if isinstance(edit, dict) else {}
    logo = str(edit.get("logo") or "none")
    fields: dict[str, Any] = {"edit": edit, "erase_logo": logo == "gemini", "crop_veo": logo == "veo"}
    if not kids:
        plan = edit.get("meme") if isinstance(edit.get("meme"), dict) else None
        fields.update(meme_plan=plan, use_meme=bool(plan))
    return fields


def _edit_lines(entry: dict[str, Any]) -> list[str]:
    """🤖 What Antigravity saw + the edits switched on for posting."""
    from core.upload_captions import LOGO_LABELS

    lines: list[str] = []
    edit = entry.get("edit") if isinstance(entry.get("edit"), dict) else None
    if edit:
        lines.append(f"👀 Antigravity xem video: <b>{html.escape(LOGO_LABELS.get(str(edit.get('logo')), 'không rõ logo'))}</b>")
    lines.append(f"🧽 Xóa logo ✦ khi đăng: <b>{'Bật' if entry.get('erase_logo') else 'Tắt'}</b>")
    lines.append(f"✂️ Cắt logo Veo (đáy) khi đăng: <b>{'Bật' if _crop_veo(entry) else 'Tắt'}</b>")
    plan = entry.get("meme_plan") if isinstance(entry.get("meme_plan"), dict) else None
    if plan:
        state = "Bật" if entry.get("use_meme") else "Tắt"
        reason = f" — {html.escape(_cut(plan.get('reason') or '', 120))}" if plan.get("reason") else ""
        lines.append(
            f"🎭 Meme <b>{html.escape(str(plan.get('name') or plan.get('meme_id')))}</b> ở giây "
            f"{float(plan.get('at') or 0):.1f}: <b>{state}</b>{reason}"
        )
    elif edit:
        lines.append("🎭 Antigravity không chèn meme cho video này.")
    lines.append("▶️ YouTube (khỉ &amp; người): tự thêm đoạn mời đăng ký (subscribe) ở cuối video.")
    return lines


def _auto_analyse(message: Any, token: str) -> None:
    """Imported video → 🤖 Antigravity watches it at once (captions + logo / meme edits)."""
    from core import antigravity_bridge as ag

    try:
        if not ag.is_bridge_configured() or token in _busy:
            return
    except Exception:  # noqa: BLE001
        return
    _busy.add(token)
    _spawn(_ag_captions(message, token))


def preview_text(entry: dict[str, Any]) -> str:
    posts = entry.get("social_posts") or {}
    chosen = _targets(entry)
    lines = [f"✨ <b>{html.escape(_cut(entry.get('title', ''), 150))}</b>",
             f"🎞 <code>{html.escape(str(entry.get('video', '')))}</code>"]
    if entry.get("caption_by") in CAPTION_BY:
        lines.append(f"✍️ Caption: {CAPTION_BY[entry['caption_by']]}")
    transcript = (entry.get("transcript") or {}).get("text") if isinstance(entry.get("transcript"), dict) else ""
    if transcript:
        lines.append(f"🎙 Lời thoại: <i>{html.escape(_cut(transcript, 300))}</i>")
    lines.append("")
    for target in ps.TARGETS:
        mark = "✅" if target in chosen else "⬜"
        lines.append(f"{mark} <b>{html.escape(ps.target_label(target))}</b>")
        post = posts.get(target) or {}
        if target == "facebook_page" and not post.get("caption"):
            lines.append("<i>(caption Page riêng tự viết lúc đăng, khác bản cá nhân)</i>")
        if post.get("title") and target in {"youtube", "tiktok"}:
            lines.append(html.escape(_cut(post["title"], 150)))
        if post.get("caption"):
            lines.append(html.escape(_cut(post["caption"], 500)))
        if post.get("hashtags"):
            lines.append(f"<i>{html.escape(_cut(post['hashtags'], 200))}</i>")
        if target == "facebook_page" and entry.get("hook_at"):
            lines.append(f"🪝 Page mở đầu bằng đoạn trước giây {float(entry['hook_at']):.1f}")
        lines.append("")
    comedy_slot = assigned_slot(entry.get("_token", ""), lane=ps.LANE_COMEDY)
    if comedy_slot:
        lines.append(
            f"🗓 Đã xếp lịch (<b>Lịch khỉ &amp; người</b>): "
            f"<b>{html.escape(ps.describe_time(comedy_slot.astimezone().isoformat()))}</b> — bot tự đăng."
        )
    kids_slot = assigned_slot(entry.get("_token", ""), lane=ps.LANE_KIDS)
    if kids_slot:
        lines.append(
            f"🧒 Đã xếp lịch (<b>Lịch thiếu nhi · chỉ YouTube</b>): "
            f"<b>{html.escape(ps.describe_time(kids_slot.astimezone().isoformat()))}</b> — bot tự đăng."
        )
    if entry.get("published"):
        lines.append("ℹ️ Video này đã được đăng từ Telegram rồi.")
    lines += _edit_lines(entry)
    lines.append(
        "• <b>Khỉ &amp; người / Đa nền tảng</b>: chọn nơi đăng ở trên (KHÔNG gắn For Kids) rồi bấm 🚀 Đăng ngay hoặc 🗓 Lịch khỉ &amp; người.\n"
        "• <b>Thiếu nhi (For Kids)</b>: luồng riêng hoàn toàn — <b>chỉ đăng YouTube (Made for kids)</b>, caption viết riêng cho Kids."
    )
    return "\n".join(lines)


def preview_markup(token: str, entry: dict[str, Any]) -> InlineKeyboardMarkup:
    chosen = _targets(entry)
    crop_veo = _crop_veo(entry)
    icons = {"youtube": "▶️ YT", "facebook": "👤 FB", "facebook_page": "📄 Page", "tiktok": "🎵 TikTok"}
    toggles = [
        InlineKeyboardButton(
            f"{'✅' if target in chosen else '⬜'} {icons[target]}",
            callback_data=f"{CALLBACK_PREFIX}t_{target}:{token}",
        )
        for target in ps.TARGETS
    ]
    return InlineKeyboardMarkup(
        [
            toggles[:2],
            toggles[2:],
            [
                InlineKeyboardButton(
                    f"{'✅' if entry.get('erase_logo') else '⬜'} 🧽 Xóa logo ✦",
                    callback_data=f"{CALLBACK_PREFIX}elogo:{token}",
                ),
                InlineKeyboardButton(
                    f"{'✅' if crop_veo else '⬜'} ✂️ Cắt logo Veo",
                    callback_data=f"{CALLBACK_PREFIX}cveo:{token}",
                ),
            ],
            *(
                [[InlineKeyboardButton(
                    f"{'✅' if entry.get('use_meme') else '⬜'} 🎭 Chèn meme "
                    f"{_cut(str(entry['meme_plan'].get('name') or ''), 20)} ở giây {float(entry['meme_plan'].get('at') or 0):.1f}",
                    callback_data=f"{CALLBACK_PREFIX}mm:{token}",
                )]]
                if isinstance(entry.get("meme_plan"), dict) else []
            ),
            [
                InlineKeyboardButton("🔄 Viết lại (🤖)", callback_data=f"{CALLBACK_PREFIX}agc:{token}"),
                InlineKeyboardButton("✨ Gemini viết", callback_data=f"{CALLBACK_PREFIX}cap:{token}"),
            ],
            _logo_buttons(token),
            *_post_button_rows(token),
            _remake_buttons(token),
            [InlineKeyboardButton("✖️ Đóng", callback_data=f"{CALLBACK_PREFIX}close:{token}")],
        ]
    )


# ---------------------------------------------------------------- 🗓 put the video in a slot

def item_id(token: str) -> str:
    return f"imp_{token}"


def assigned_slot(token: str, lane: str | None = None) -> datetime | None:
    """The slot this video waits for in `lane` (None: not in that schedule)."""
    if not token:
        return None
    with ps.lane(lane or ps.current_lane()):
        for key, upload in ps.load_config()["uploads"].items():
            if upload.get("id") == item_id(token) and upload.get("state") == "waiting":
                return datetime.strptime(key, "%Y-%m-%d %H:%M")
    return None


def ready_uploads(limit: int = 6) -> list[tuple[str, dict[str, Any]]]:
    """📥 Videos you sent that have captions and were not posted yet, newest first."""
    entries = [
        (token, entry) for token, entry in _load().items()
        if isinstance(entry, dict) and entry.get("social_posts") and not entry.get("published")
        and _video_path(entry) is not None
    ]
    entries.sort(key=lambda te: te[1].get("created", 0), reverse=True)
    return entries[:limit]


def schedule_record(token: str, entry: dict[str, Any], publish_at: datetime, lane: str | None = None) -> dict[str, Any]:
    from core import upload_captions as uc

    active_lane = lane or ps.current_lane()
    targets = ["youtube"] if active_lane == ps.LANE_KIDS else _targets(entry)
    item = uc.publish_item(item_id(token), entry, targets, publish_at=publish_at.astimezone(), lane=active_lane)
    return {"id": item_id(token), "token": token, "video": entry["video"], "title": item["idea"]["title"],
            "item": item}


def _bump_note(result: dict[str, Any]) -> str:
    occupant = result.get("bumped")
    if not occupant:
        return ""
    title = html.escape(_cut(occupant.get("title") or "", 80))
    if result.get("bumped_to"):
        when = ps.describe_time(result["bumped_to"].astimezone().isoformat())
        return f"\n⚠️ Video cũ “{title}” đã chuyển sang khung <b>{when}</b>."
    if occupant["kind"] == "upload":
        return f"\n⚠️ Hôm đó hết giờ trống → video cũ “{title}” đã gửi lên đây (video + caption) để bạn tự đăng."
    return f"\n⚠️ Hôm đó hết giờ trống → video cũ “{title}” sẽ gửi lên đây để bạn tự đăng khi tạo xong."


async def send_upload_pack(bot: Any, chat_id: str, upload: dict[str, Any]) -> None:
    """📨 A 📥 video pushed out of the schedule: video + caption per target, to post by hand."""
    from core.tele.notifier import send_manual_post_pack

    item = upload.get("item") or {}
    await send_manual_post_pack(
        bot, chat_id, str(upload.get("title") or ""), DOWNLOADS_DIR / str(upload.get("video") or ""),
        item.get("idea") or {}, ps.schedule_targets(item.get("schedule") or {}),
        header="📨 Video bị đổi khỏi lịch (hôm đó hết giờ trống) — tự đăng khi bạn muốn",
    )


async def place_upload(
    bot: Any, chat_id: str, token: str, publish_at: datetime, lane: str | None = None
) -> str:
    """Put this 📥 video in `publish_at` of `lane` (a video already there moves on in that lane only).
    Returns the HTML note. Raises ps.SlotError / ValueError when it can't."""
    entry = _get(token)
    if entry is None or _video_path(entry) is None:
        raise ValueError("Video này không còn trong storage/downloads.")
    active_lane = lane or ps.current_lane()
    has_cap = bool(entry.get("kids_posts") or entry.get("social_posts")) if active_lane == ps.LANE_KIDS else bool(entry.get("social_posts"))
    if not has_cap:
        raise ValueError("Video chưa có caption — bấm 🎙 Tách giọng → 🤖 Antigravity caption trước.")
    targets = ["youtube"] if active_lane == ps.LANE_KIDS else _targets(entry)
    if not targets:
        raise ValueError("Chọn ít nhất 1 nơi đăng trước.")

    def _assign() -> tuple[dict[str, Any], dict[str, Any]]:
        with ps.lane(active_lane):
            record = schedule_record(token, entry, publish_at, lane=active_lane)
            return record, ps.assign_upload(record, publish_at)

    record, result = await asyncio.to_thread(_assign)
    for upload in result["manual"]:
        await send_upload_pack(bot, chat_id, upload)
    when = ps.describe_time(publish_at.astimezone().isoformat())
    where = "▶️ YouTube (Made for kids)" if active_lane == ps.LANE_KIDS else ", ".join(ps.target_label(t) for t in targets)
    lane_label = ps.LANE_LABELS[active_lane]
    return (
        f"{lane_label} · Đã xếp “{html.escape(_cut(record['title'], 80))}” vào khung <b>{when}</b> → "
        f"{html.escape(where)}. Bot tự tải lên trước {ps.UPLOAD_LEAD_MINUTES} phút, đăng đúng giờ."
    ) + _bump_note(result)


def _slot_label(when: datetime, occupant: dict[str, Any] | None, own_id: str) -> str:
    text = f"{when:%H:%M %d/%m}"
    if not occupant:
        return f"🟢 {text}"
    if occupant.get("id") == own_id:
        return f"📌 {text} (video này)"
    return f"⚠️ {text} · có video" if occupant["movable"] else f"🔒 {text} · đã đăng"


def slot_picker(token: str, now: datetime | None = None, lane: str | None = None) -> tuple[str, InlineKeyboardMarkup] | None:
    """🗓 Which slot this video goes to in `lane` (None: no post times set up in that lane)."""
    active_lane = lane or ps.current_lane()
    with ps.lane(active_lane):
        times = ps.slot_times(now=now)
        if not times:
            return None
        occupants = ps.slot_occupants(now=now)
    at_prefix = "atk_" if active_lane == ps.LANE_KIDS else "at_"
    buttons = [
        InlineKeyboardButton(_slot_label(when, occupants.get(when), item_id(token)),
                             callback_data=f"{CALLBACK_PREFIX}{at_prefix}{when:%Y%m%d%H%M}:{token}")
        for when in times
    ]
    rows = [buttons[i:i + 2] for i in range(0, len(buttons), 2)]
    rows.append([InlineKeyboardButton("↩️ Quay lại caption", callback_data=f"{CALLBACK_PREFIX}pv:{token}")])
    header = (
        "🧒 <b>Chọn giờ đăng — Lịch thiếu nhi (chỉ YouTube)</b> (hôm nay &amp; ngày mai):"
        if active_lane == ps.LANE_KIDS
        else "🗓 <b>Chọn giờ đăng — Lịch khỉ &amp; người</b> (hôm nay &amp; ngày mai):"
    )
    text = (
        f"{header}\n"
        "🟢 trống · ⚠️ đã có video (vẫn đổi được, video cũ chuyển sang giờ trống kế tiếp) · 🔒 đã đăng"
    )
    return text, InlineKeyboardMarkup(rows)


async def _slot_callback(query: Any, action: str, token: str, entry: dict[str, Any]) -> None:
    if action == "pv":
        await query.answer()
        entry["_token"] = token
        await _edit(query.message, preview_text({**entry, '_token': token}), preview_markup(token, entry))
        return
    is_kids_action = action == "schk" or action.startswith(("atk_", "okk_"))
    has_cap = bool(entry.get("kids_posts") or entry.get("social_posts")) if is_kids_action else bool(entry.get("social_posts"))
    if not has_cap:
        await query.answer("Chưa có caption — bấm 🎙 Tách giọng → 🤖 Antigravity caption trước.", show_alert=True)
        return
    if action in {"sch", "schk"}:
        target_lane = ps.LANE_KIDS if action == "schk" else ps.LANE_COMEDY
        picker = await asyncio.to_thread(slot_picker, token, None, target_lane)
        if picker is None:
            cmd = "/lich_kids" if target_lane == ps.LANE_KIDS else "/lich"
            await query.answer(f"Chưa có giờ đăng — vào {cmd} → ➕ Thêm giờ trước.", show_alert=True)
            return
        await query.answer()
        await _edit(query.message, *picker)
        return
    is_kids = action.startswith(("atk_", "okk_"))
    target_lane = ps.LANE_KIDS if is_kids else ps.LANE_COMEDY
    sch_action = "schk" if is_kids else "sch"
    ok_prefix = "okk_" if is_kids else "ok_"
    raw_time = action[4:] if is_kids else action[3:]
    try:
        when = datetime.strptime(raw_time, "%Y%m%d%H%M")
    except ValueError:
        await query.answer()
        return
    back = InlineKeyboardMarkup([[
        InlineKeyboardButton("🗓 Đổi giờ khác", callback_data=f"{CALLBACK_PREFIX}{sch_action}:{token}"),
        InlineKeyboardButton("↩️ Xem caption", callback_data=f"{CALLBACK_PREFIX}pv:{token}"),
    ]])
    if action.startswith(("at_", "atk_")):
        def _inspect() -> tuple[dict[Any, Any], Any]:
            with ps.lane(target_lane):
                occs = ps.slot_occupants()
                return occs, ps.next_free_slot(when, occs)

        occupants, nxt = await asyncio.to_thread(_inspect)
        occupant = occupants.get(when)
        if occupant and occupant.get("id") == item_id(token):
            await query.answer("Video này đã ở giờ đó rồi.")
            return
        if occupant and not occupant["movable"]:
            await query.answer("Giờ đó đã đăng / đang đăng video khác — không đổi được, chọn giờ khác.", show_alert=True)
            return
        if occupant:
            where = (f"chuyển sang khung <b>{ps.describe_time(nxt.astimezone().isoformat())}</b>" if nxt
                     else "gửi lên đây (video + caption từng nền tảng) để bạn tự đăng — hôm đó hết giờ trống")
            await query.answer()
            await _edit(
                query.message,
                f"⚠️ Khung <b>{ps.describe_time(when.astimezone().isoformat())}</b> ({ps.LANE_LABELS[target_lane]}) "
                f"ĐÃ CÓ video “{html.escape(_cut(occupant['title'], 80))}”.\nVẫn đổi thì video đó sẽ {where}.",
                InlineKeyboardMarkup([[
                    InlineKeyboardButton("✅ Vẫn đổi", callback_data=f"{CALLBACK_PREFIX}{ok_prefix}{raw_time}:{token}"),
                    InlineKeyboardButton("↩️ Chọn giờ khác", callback_data=f"{CALLBACK_PREFIX}{sch_action}:{token}"),
                ]]),
            )
            return
    try:
        note = await place_upload(query.get_bot(), str(query.message.chat_id), token, when, lane=target_lane)
    except (ps.SlotError, ValueError) as exc:
        await query.answer(str(exc)[:190], show_alert=True)
        return
    await query.answer("🗓 Đã xếp lịch")
    await _edit(query.message, note, back)


def _retry_markup(token: str) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup([
        [
            InlineKeyboardButton("🔁 Thử lại 🤖 Antigravity", callback_data=f"{CALLBACK_PREFIX}agc:{token}"),
            InlineKeyboardButton("✨ Gemini xem video", callback_data=f"{CALLBACK_PREFIX}cap:{token}"),
        ],
        _logo_buttons(token),
    ])


# ---------------------------------------------------------------- entry points

def is_waiting(chat_id: str | int) -> bool:
    return str(chat_id) in _waiting


def cancel(chat_id: str | int) -> None:
    _waiting.discard(str(chat_id))


def _import_mode_text() -> str:
    from core import antigravity_bridge as ag

    mode = ag.remake_video_mode()
    return (
        f"{PROMPT}\n\n"
        f"⚙️ <b>Cấu hình tạo prompt Remake mặc định:</b> {html.escape(ag.REMAKE_MODE_LABELS[mode])}\n"
        "<i>Gửi video hoặc dán link Facebook Reels / TikTok / YouTube Shorts — sau khi tải xong bạn có thể chọn "
        "1 trong 2 chế độ để Antigravity xem video và xuất prompt dán vào Google Flow.</i>"
    )


def _import_mode_markup() -> InlineKeyboardMarkup:
    from core import antigravity_bridge as ag

    mode = ag.remake_video_mode()
    other = "🐒 Đổi sang: Chỉ @khi không lời" if mode == ag.REMAKE_MODE_DIALOGUE else "🗣️ Đổi sang: Có thoại (@khi+@nguoi)"
    return InlineKeyboardMarkup([[InlineKeyboardButton(other, callback_data=f"{CALLBACK_PREFIX}mode:0")]])


async def start_mode(message: Any) -> None:
    _waiting.add(str(message.chat_id))
    await message.reply_text(_import_mode_text(), parse_mode=ParseMode.HTML, reply_markup=_import_mode_markup())


async def handle_command(message: Any, args: list[str]) -> None:
    """/import [link Reel | đường dẫn] — with a link or path: import now; else wait for a video."""
    if args:
        text = " ".join(args)
        if not await _import_links(message, text):
            await _import_path(message, text)
        return
    await start_mode(message)


async def handle_text(message: Any, text: str) -> bool:
    """While waiting: a pasted Reel / TikTok / Shorts link, or a path. True when consumed."""
    if not is_waiting(message.chat_id):
        return False
    if not await _import_links(message, text):
        await _import_path(message, text)
    return True


def video_links(text: str) -> list[str]:
    """Reel / TikTok / YouTube Shorts links in a message (same rules as /thoai)."""
    from core.link_transcriber import extract_video_links

    return extract_video_links(text or "")[0]


async def _import_links(message: Any, text: str) -> bool:
    """Start importing the video links in text. False when the text has none."""
    links = video_links(text)
    if not links:
        return False
    if len(links) > MAX_LINKS:
        await message.reply_text(f"⚠️ Mỗi lần tối đa {MAX_LINKS} link; bot lấy {MAX_LINKS} link đầu.")
    _spawn(_import_links_job(message, links[:MAX_LINKS]))
    return True


async def _import_links_job(message: Any, links: list[str]) -> None:
    for url in links:
        await import_link(message, url)


def download_link_video(url: str) -> tuple[Path, dict[str, Any]]:
    from core.link_transcriber import download_video

    return download_video(url, DOWNLOADS_DIR)


async def import_link(message: Any, url: str) -> str | None:
    """Download the video of one link into storage/downloads, show it with the buttons, then
    🎙 tách giọng → 🤖 Antigravity caption (same as a video sent to the bot). Returns the token."""
    from core.link_transcriber import PLATFORM_LABELS, TranscribeError, video_platform

    label = PLATFORM_LABELS.get(video_platform(url) or "", "video")
    status = await message.reply_text(
        f"⏳ Đang tải video {label} từ link…\n<code>{html.escape(url[:200])}</code>",
        parse_mode=ParseMode.HTML, disable_web_page_preview=True,
    )
    try:
        video, info = await asyncio.to_thread(download_link_video, url)
    except TranscribeError as exc:
        await _edit(status, f"❌ {html.escape(str(exc)[:400])}")
        return None
    except Exception as exc:  # noqa: BLE001
        LOGGER.exception("Tải video từ link %s thất bại.", url)
        await _edit(status, f"❌ Không tải được video từ link: {html.escape(str(exc)[:300])}")
        return None
    token = register(video)
    title = re.sub(r"\s+", " ", str(info.get("title") or "")).strip()
    fields: dict[str, Any] = {"source_url": url, "source_platform": video_platform(url) or ""}
    if title and not re.fullmatch(r"(Video|Reel|TikTok) by .*|\d+", title, re.IGNORECASE):
        fields["title"] = title[:120]
    _update(token, **fields)
    sent = False
    if video.stat().st_size <= watermark_bot.MAX_SEND_BYTES:
        try:
            await send_video_file(video, _imported_text(video), message.get_bot(), message.chat_id,
                                  actions_markup(token))
            sent = True
        except Exception:  # noqa: BLE001
            LOGGER.exception("Không gửi được video tải từ link lên Telegram.")
    if sent:
        await _edit(status, f"✅ Đã tải video {label}: <code>{html.escape(video.name)}</code>")
    else:
        await _edit(status, _imported_text(video), actions_markup(token))
    _auto_analyse(message, token)
    return token


async def _import_path(message: Any, text: str) -> None:
    source = resolve_source_path(text)
    if source is None:
        await message.reply_text(
            "⚠️ Không thấy file video ở đường dẫn đó (.mp4, .mov, .webm, .mkv, .m4v).",
        )
        return
    try:
        video = await asyncio.to_thread(import_local_file, source)
    except OSError as exc:
        await message.reply_text(f"❌ Không chép được video: {html.escape(str(exc))}", parse_mode=ParseMode.HTML)
        return
    await _announce(message, video)


async def handle_video(message: Any) -> bool:
    """Import a video sent to the bot, then 🎙 tách giọng → 🤖 Antigravity caption right away.
    Returns True when it was a video."""
    attachment = _attachment(message)
    if attachment is None:
        return False
    size = int(getattr(attachment, "file_size", 0) or 0)
    if size > watermark_bot.MAX_DOWNLOAD_BYTES:
        await message.reply_text(
            f"⚠️ Video {size / 1024 / 1024:.0f} MB vượt giới hạn 1 GB. "
            "Hãy dán đường dẫn file trên máy (sau /import) thay vì gửi video."
        )
        return True
    status = await message.reply_text("⏳ Đang tải video về…")
    video = DOWNLOADS_DIR / safe_video_name(str(getattr(attachment, "file_name", "") or ""))
    try:
        tg_file = await attachment.get_file()
        await tg_file.download_to_drive(custom_path=video)
    except Exception as exc:  # noqa: BLE001
        LOGGER.exception("Tải video từ Telegram thất bại.")
        video.unlink(missing_ok=True)
        err_msg = str(exc)
        if "file is too big" in err_msg.lower():
            await _edit(
                status,
                f"⚠️ Video {size / 1024 / 1024:.0f} MB vượt giới hạn tải trực tiếp qua chat của Telegram (~20 MB).\n"
                "👉 Với video CapCut lớn (tới <b>1 GB</b>), hãy <b>dán đường dẫn file trên máy</b> "
                "(vd: <code>E:\\Videos\\clip.mp4</code>) ngay vào đây hoặc tải lên Web Dashboard <code>http://127.0.0.1:5000</code>.",
            )
        else:
            await _edit(status, f"❌ Không tải được video: {html.escape(err_msg[:300])}")
        return True
    token = register(video)
    await _edit(status, _imported_text(video), actions_markup(token))
    _auto_analyse(message, token)
    return True


async def _announce(message: Any, video: Path) -> None:
    """Imported from a path on this machine: send the video itself, with the action buttons,
    then 🤖 Antigravity watches it."""
    token = register(video)
    sent = False
    if video.stat().st_size <= watermark_bot.MAX_SEND_BYTES:
        try:
            await send_video_file(video, _imported_text(video), message.get_bot(), message.chat_id,
                                  actions_markup(token))
            sent = True
        except Exception:  # noqa: BLE001
            LOGGER.exception("Không gửi được video vừa import lên Telegram.")
    if not sent:
        await message.reply_text(_imported_text(video), parse_mode=ParseMode.HTML, reply_markup=actions_markup(token))
    _auto_analyse(message, token)


async def _edit(message: Any, text: str, markup: InlineKeyboardMarkup | None = None) -> None:
    try:
        await message.edit_text(text, parse_mode=ParseMode.HTML, reply_markup=markup,
                                disable_web_page_preview=True)
    except BadRequest as exc:
        if "not modified" not in str(exc).lower():
            LOGGER.warning("Không sửa được tin nhắn import: %s", exc)


def _spawn(coro: Any) -> None:
    task = asyncio.create_task(coro)
    _background_tasks.add(task)
    task.add_done_callback(_background_tasks.discard)


# ---------------------------------------------------------------- callbacks

async def handle_callback(query: Any) -> None:
    try:
        action, token = str(query.data or "")[len(CALLBACK_PREFIX):].split(":", 1)
    except ValueError:
        await query.answer()
        return
    if action == "mode":
        from core import antigravity_bridge as ag

        new_mode = ag.toggle_remake_video_mode()
        await query.answer(f"Đã chuyển sang {ag.REMAKE_MODE_LABELS[new_mode]}")
        await _edit(query.message, _import_mode_text(), _import_mode_markup())
        return
    entry = _get(token)
    if entry is None or (action != "close" and _video_path(entry) is None):
        await query.answer("Video này không còn trong storage/downloads, hãy import lại.", show_alert=True)
        return
    if action in {"cap", "agc", "pub", "pubk", "rmk", "rmks"} and token in _busy:
        await query.answer("⏳ Đang xử lý, chờ chút…")
        return

    if action == "close":
        await query.answer()
        try:
            await query.edit_message_reply_markup(reply_markup=None)
        except BadRequest:
            pass
        return
    if action in {"logo", "veo", "stk", "sub", "to916", "to169"}:
        mode = {
            "sub": "subscribe",
            "stk": "sticker",
            "veo": "veo",
            "logo": "remove",
            "to916": "to_916",
            "to169": "to_169",
        }[action]
        notice = {
            "subscribe": "🔔 Đang che logo bằng nút ▶ Đăng ký…",
            "sticker": "🐒 Đang che logo bằng nhãn dán…",
            "veo": "✂️ Đang xóa logo Veo ở đáy…",
            "remove": "🧽 Đang xóa logo ✦…",
            "to_916": "📱 Đang đổi sang 9:16 (mờ viền trên dưới)…",
            "to_169": "🖥 Đang đổi sang 16:9 (mờ viền hai bên)…",
        }[mode]
        await query.answer(notice)
        watermark_bot.start_job(
            query.message, local_path=_video_path(entry),
            markup_for=lambda output: _markup_for_cleaned(output, token),
            mode=mode,
        )
        return
    if action in {"cveo", "elogo", "mm"}:
        field, label = {
            "cveo": ("crop_veo", "✂️ Cắt logo Veo khi đăng"),
            "elogo": ("erase_logo", "🧽 Xóa logo ✦ khi đăng"),
            "mm": ("use_meme", "🎭 Chèn meme khi đăng"),
        }[action]
        if action == "mm" and not isinstance(entry.get("meme_plan"), dict):
            await query.answer("Antigravity chưa chọn meme cho video này.", show_alert=True)
            return
        new_val = not (_crop_veo(entry) if action == "cveo" else bool(entry.get(field)))
        entry = _update(token, **{field: new_val}) or entry
        await query.answer(f"{label}: {'Bật' if new_val else 'Tắt'}")
        await _edit(query.message, preview_text({**entry, '_token': token}), preview_markup(token, entry))
        return
    if action.startswith("t_"):
        target = action[2:]
        if target not in ps.TARGETS:
            await query.answer()
            return
        chosen = _targets(entry)
        chosen = [t for t in chosen if t != target] if target in chosen else chosen + [target]
        entry = _update(token, targets=[t for t in ps.TARGETS if t in chosen]) or entry
        await query.answer()
        await _edit(query.message, preview_text({**entry, '_token': token}), preview_markup(token, entry))
        return
    if action in {"pub", "sch"} and not entry.get("social_posts"):
        await _caption_then(query, action, token, entry)
        return
    if action in {"pubk", "schk"} and not entry.get("kids_posts"):
        await _caption_then(query, action, token, entry)
        return
    if action in {"sch", "schk", "pv"} or action.startswith(("at_", "ok_", "atk_", "okk_")):
        await _slot_callback(query, action, token, entry)
        return
    if action in {"rmk", "rmks"}:
        from core import antigravity_bridge as ag

        mode = ag.REMAKE_MODE_SILENT_MONKEY if action == "rmks" else ag.REMAKE_MODE_DIALOGUE
        await query.answer(
            "🐒 Đang gửi video sang 🤖 Antigravity tạo prompt khỉ không lời…"
            if mode == ag.REMAKE_MODE_SILENT_MONKEY
            else "🎬 Đang gửi video sang 🤖 Antigravity remake có thoại…"
        )
        _busy.add(token)
        _spawn(_remake_with_antigravity(query.message, token, remake_mode=mode))
        return
    if action == "agc":
        await query.answer("🎙 Đang tách giọng → 🤖 Antigravity viết caption…")
        _busy.add(token)
        _spawn(_ag_captions(query.message, token))
        return
    if action == "agk":
        await query.answer("📖 Đang gửi video sang 🤖 Antigravity xem & viết caption Cổ Tích (Kids YT)…")
        _busy.add(token)
        _spawn(_ag_captions(query.message, token, kids=True))
        return
    if action == "cap":
        await query.answer("✨ Gemini đang viết caption…")
        _busy.add(token)
        _spawn(_generate_captions(query.message, token))
        return
    if action in {"pub", "pubk"}:
        target_lane = ps.LANE_KIDS if action == "pubk" else ps.LANE_COMEDY
        has_cap = bool(entry.get("kids_posts") or entry.get("social_posts")) if target_lane == ps.LANE_KIDS else bool(entry.get("social_posts"))
        if not has_cap:
            await query.answer("Chưa có caption — bấm 🎙 Tách giọng → 🤖 Antigravity caption trước.", show_alert=True)
            return
        if target_lane == ps.LANE_COMEDY and not _targets(entry):
            await query.answer("Chọn ít nhất 1 nơi đăng.", show_alert=True)
            return
        await query.answer("🧒 Đang đăng YouTube (Kids)…" if target_lane == ps.LANE_KIDS else "🚀 Đang đăng…")
        _busy.add(token)
        _spawn(_publish(query.message, token, lane=target_lane))
        return
    await query.answer()


async def _caption_then(query: Any, action: str, token: str, entry: dict[str, Any]) -> None:
    """🚀 / 🗓 on a video with no caption yet: 🤖 Antigravity writes it, then post / pick a slot."""
    if token in _busy:
        await query.answer("⏳ Đang xử lý, chờ chút…")
        return
    target_lane = ps.LANE_KIDS if action in {"pubk", "schk"} else ps.LANE_COMEDY
    if target_lane == ps.LANE_COMEDY and not _targets(entry):
        await query.answer("Chọn ít nhất 1 nơi đăng.", show_alert=True)
        return
    if action in {"sch", "schk"}:
        def _has_slots() -> bool:
            with ps.lane(target_lane):
                return bool(ps.slot_times())

        if not await asyncio.to_thread(_has_slots):
            cmd = "/lich_kids" if target_lane == ps.LANE_KIDS else "/lich"
            await query.answer(f"Chưa có giờ đăng — vào {cmd} → ➕ Thêm giờ trước.", show_alert=True)
            return
    then = "đăng ngay" if action in {"pub", "pubk"} else "mở bảng chọn giờ đăng"
    is_kids = target_lane == ps.LANE_KIDS
    await query.answer(
        f"🎙 Chưa có caption {'Kids (YT)' if is_kids else ''} → 🤖 Antigravity viết trước, xong bot tự {then}…"
    )
    _busy.add(token)
    _spawn(_ag_captions(query.message, token, then=action, kids=is_kids))


CARRY_FIELDS = (
    "social_posts", "title", "kids_posts", "kids_title", "targets", "transcript",
    "hook_at", "hook_reason", "caption_by", "crop_veo", "edit", "erase_logo", "meme_plan", "use_meme",
)


def _markup_for_cleaned(output: Path, source_token: str | None = None) -> InlineKeyboardMarkup | None:
    """After logo removal: the -nologo copy gets its own buttons — and keeps the captions, picks and
    transcript already made for the original, so 🚀 Đăng ngay works on it straight away."""
    if output.parent.resolve() != DOWNLOADS_DIR.resolve():
        return None
    token = register(output)
    source = _get(source_token) if source_token else None
    if source and source.get("social_posts"):
        entry = _update(token, **{k: source[k] for k in CARRY_FIELDS if k in source}) or {}
        return preview_markup(token, entry)
    return actions_markup(token)


async def _remake_with_antigravity(
    message: Any, token: str, remake_mode: str | None = None
) -> None:
    """Send imported video to local Antigravity to watch & generate Flow prompts (dialogue_3scene or
    silent_monkey) → send copy-ready prompts + Flow draft buttons straight to Telegram."""
    from core import antigravity_bridge as ag
    from core import upload_captions as uc
    from core.tele.approval_bot import send_draft_ideas

    status = None
    try:
        entry = _get(token) or {}
        video = _video_path(entry)
        if video is None:
            return
        mode = remake_mode or ag.remake_video_mode()
        is_silent = mode == ag.REMAKE_MODE_SILENT_MONKEY
        mode_label = ag.REMAKE_MODE_LABELS[mode]

        transcript_text = ""
        if is_silent:
            status = await message.reply_text(
                f"🐒 <b>Đang gửi video sang Antigravity ({html.escape(mode_label)})…</b>\n"
                "Không cần tách lời thoại — Antigravity sẽ xem trực tiếp hình ảnh &amp; hành động của video gốc.",
                parse_mode=ParseMode.HTML,
            )
        else:
            status = await message.reply_text(
                f"🎬 <b>Đang chuẩn bị remake video ({html.escape(mode_label)})…</b>\n"
                "🎙 Đang bóc lời thoại (Whisper) để Antigravity nắm chính xác từng câu…",
                parse_mode=ParseMode.HTML,
            )
            transcript = entry.get("transcript") if isinstance(entry.get("transcript"), dict) else None
            if transcript is None:
                try:
                    transcript = await asyncio.to_thread(uc.transcribe_video, video)
                    transcript["segments"] = list(transcript.get("segments") or [])[:400]
                    entry = _update(token, transcript=transcript) or entry
                except Exception as exc:  # noqa: BLE001 — Antigravity still watches the video directly
                    LOGGER.warning("Tách giọng trước khi remake %s thất bại: %s", video.name, exc)
                    transcript = {"text": "", "segments": []}
            transcript_text = str((transcript or {}).get("text") or "").strip()

        try:
            res = await asyncio.to_thread(
                ag.dispatch_video_remake_to_antigravity,
                video,
                f"rmk_{token}_{'s' if is_silent else 'd'}",
                transcript_text,
                None,
                20,
                mode,
            )
        except Exception as exc:  # noqa: BLE001
            await _edit(
                status,
                f"❌ <b>Chưa gửi được sang Antigravity:</b> {html.escape(str(exc)[:400])}",
                actions_markup(token),
            )
            return

        conv_short = str(res.get("conversation_id") or "")[:8]
        out_file = Path(str(res["output_file"]))
        scene_count = int(res.get("scene_count") or 0)
        seconds = float(res.get("video_seconds") or 0)
        scenes_line = (
            f"🎞 Video gốc ~{round(seconds)}s → <b>{scene_count} cảnh × 10s</b>\n" if scene_count and seconds
            else (f"🎞 <b>{scene_count} cảnh × 10s</b>\n" if scene_count else "")
        )
        await _edit(
            status,
            f"🤖 <b>Antigravity đang XEM VIDEO gốc &amp; viết prompt Flow ({html.escape(mode_label)})</b>"
            + (f" (phiên <code>{html.escape(conv_short)}</code>)" if conv_short else "")
            + f"\n🎞 <code>{html.escape(video.name)}</code>\n"
            + scenes_line
            + "⏳ Đợi ~30–60 giây, từng prompt để dán vào Google Flow sẽ tự gửi lên đây…",
        )

        deadline = asyncio.get_running_loop().time() + 240
        while asyncio.get_running_loop().time() < deadline:
            await asyncio.sleep(2.0)
            try:
                ideas = await asyncio.to_thread(ag.consume_output_file, out_file)
            except Exception as exc:  # noqa: BLE001
                LOGGER.warning("File JSON remake từ Antigravity (%s) chưa hợp lệ: %s", out_file.name, exc)
                continue
            if ideas:
                got = len(ideas[0].get("scenes") or [])
                mismatch = (
                    f"⚠️ Antigravity viết {got} cảnh thay vì {scene_count} cảnh như yêu cầu.\n"
                    if scene_count and got != scene_count else ""
                )
                await _edit(
                    status,
                    f"✅ <b>Antigravity đã phân tích xong video ({html.escape(mode_label)})!</b>\n"
                    f"🎞 Nguồn: <code>{html.escape(video.name)}</code> · {got} cảnh × 10s\n"
                    + mismatch
                    + "👇 Copy từng prompt bên dưới dán vào Google Flow (hoặc bấm nút tạo tự động).",
                )
                for idea in ideas:
                    for prompt_msg in ag.format_copyable_flow_prompts(idea):
                        try:
                            await message.reply_text(
                                prompt_msg[:4000],
                                parse_mode=ParseMode.HTML,
                                disable_web_page_preview=True,
                            )
                        except Exception:  # noqa: BLE001
                            LOGGER.warning("Không gửi được prompt copy-paste lên Telegram.", exc_info=True)
                        await asyncio.sleep(0.25)
                await send_draft_ideas(ideas, bot=message.get_bot(), send_prompts=False)
                return

        await _edit(
            status,
            f"⏱ Quá 4 phút chưa thấy Antigravity ghi xong <code>{html.escape(out_file.name)}</code>. "
            "Kiểm tra cửa sổ Antigravity trên máy chủ.",
            actions_markup(token),
        )
    except Exception as exc:  # noqa: BLE001
        LOGGER.exception("Remake video bằng Antigravity thất bại.")
        if status is not None:
            await _edit(status, f"❌ Lỗi remake: {html.escape(str(exc)[:400])}", actions_markup(token))
    finally:
        _busy.discard(token)


async def _ag_captions(message: Any, token: str, then: str | None = None, *, kids: bool = False) -> None:
    """🎙 Tách giọng (Whisper) → 🤖 Antigravity viết caption → preview + 🚀 Đăng ngay / 🗓 Lên lịch.
    kids=True writes a dedicated YouTube Made-for-Kids caption (separate from multi-platform comedy)."""
    from core import upload_captions as uc

    status = None
    try:
        entry = _get(token) or {}
        video = _video_path(entry)
        if video is None:
            return
        status = await message.reply_text("🎙 Đang tách giọng + bóc lời thoại (Whisper)…")
        transcript = entry.get("transcript") if isinstance(entry.get("transcript"), dict) else None
        note = ""
        if transcript is None:
            try:
                transcript = await asyncio.to_thread(uc.transcribe_video, video)
            except uc.UploadCaptionError as exc:  # no sound / Whisper broke: Antigravity can still watch it
                LOGGER.warning("Tách giọng %s thất bại: %s", video.name, exc)
                transcript, note = {"text": "", "segments": [], "duration": 0}, f"⚠️ {exc}\n"
            transcript["segments"] = list(transcript.get("segments") or [])[:400]
            entry = _update(token, transcript=transcript) or entry
        count = len(transcript.get("segments") or [])
        await _edit(
            status,
            f"{html.escape(note)}🎙 Đã tách giọng: <b>{count}</b> câu thoại.\n"
            + (
                "🤖 Antigravity đang xem video, viết caption riêng cho 🧒 YouTube thiếu nhi (Made for kids)…"
                if kids
                else "🤖 Antigravity đang xem video: caption YouTube · TikTok · 👤 FB cá nhân · 📄 Page "
                     "+ xem có logo cần xóa / chỗ chèn 🎭 meme…"
            ),
        )
        try:
            result = await asyncio.to_thread(
                uc.captions_with_antigravity, video, transcript, str(entry.get("title") or ""), kids=kids
            )
        except uc.UploadCaptionError as exc:
            await _edit(status, f"❌ Antigravity chưa viết được caption: {html.escape(str(exc)[:400])}",
                        _retry_markup(token))
            return
        edit_fields = _edit_fields(result.get("edit"), kids=kids) if result.get("edit") else {}
        if kids:
            edit_fields.pop("edit", None)  # the comedy analysis (with its meme) stays the one shown
            entry = _update(
                token, kids_posts=result["social_posts"], kids_title=result["title"], caption_by="antigravity",
                **edit_fields,
            ) or entry
        else:
            entry = _update(
                token, social_posts=result["social_posts"], title=result["title"], hook_at=result["hook_at"],
                hook_reason=result["hook_reason"], caption_by="antigravity", **edit_fields,
            ) or entry
            await asyncio.to_thread(save_video_social_metadata, entry["video"], entry["social_posts"], entry["title"])
        await _edit(status, preview_text({**entry, '_token': token}), preview_markup(token, entry))
        if then in {"pub", "pubk"}:
            await _publish(message, token, lane=ps.LANE_KIDS if then == "pubk" else ps.LANE_COMEDY)
        elif then in {"sch", "schk"}:
            target_lane = ps.LANE_KIDS if then == "schk" else ps.LANE_COMEDY
            picker = await asyncio.to_thread(slot_picker, token, None, target_lane)
            if picker is None:
                cmd = "/lich_kids" if target_lane == ps.LANE_KIDS else "/lich"
                await message.reply_text(f"⚠️ Chưa có giờ đăng — vào {cmd} → ➕ Thêm giờ rồi bấm lại.")
            else:
                await message.reply_text(picker[0], parse_mode=ParseMode.HTML, reply_markup=picker[1])
    except Exception as exc:  # noqa: BLE001
        LOGGER.exception("Caption Antigravity cho video import thất bại.")
        if status is not None:
            await _edit(status, f"❌ Lỗi: {html.escape(str(exc)[:400])}", _retry_markup(token))
    finally:
        _busy.discard(token)


async def _generate_captions(message: Any, token: str) -> None:
    from core.gemini.idea_generator import generate_social_posts_for_video

    try:
        entry = _get(token) or {}
        video = _video_path(entry)
        status = await message.reply_text("⏳ Gemini đang xem video và viết caption…")
        try:
            generated = await asyncio.to_thread(
                generate_social_posts_for_video, video, video_title=video.stem if video else ""
            )
        except Exception as exc:  # noqa: BLE001
            LOGGER.exception("Tạo caption bằng Gemini thất bại.")
            await _edit(status, f"❌ Gemini lỗi: {html.escape(str(exc)[:400])}", actions_markup(token))
            return
        raw_title = generated.get("general_title")
        title = (raw_title.get("title") if isinstance(raw_title, dict) else raw_title) or entry.get("title", "")
        posts = {key: generated[key] for key in ps.TARGETS if isinstance(generated.get(key), dict)}
        entry = _update(token, social_posts=posts, title=str(title).strip(), caption_by="gemini") or entry
        await asyncio.to_thread(save_video_social_metadata, entry["video"], posts, entry["title"])
        await _edit(status, preview_text({**entry, '_token': token}), preview_markup(token, entry))
    finally:
        _busy.discard(token)


def result_text(title: str, status: dict[str, Any]) -> str:
    lines = [f"🚀 <b>Kết quả đăng</b> — {html.escape(_cut(title, 150))}"]
    if not status.get("skipped"):
        lines.append(ps.target_status_line("youtube", status))
    for target in ("facebook", "facebook_page", "tiktok"):
        if isinstance(status.get(target), dict):
            lines.append(ps.target_status_line(target, status[target]))
    return "\n".join(lines)


async def _publish(message: Any, token: str, lane: str = ps.LANE_COMEDY) -> None:
    """Same posting path as 🗓 Lịch đăng / 🚀 Đăng ngay, with the video kept as is.
    In `kids` lane, posts ONLY to YouTube (Made for kids, no outro) and never touches comedy slots."""
    from core import upload_captions as uc
    from core.tele.notifier import send_facebook_manual_pack

    try:
        entry = _get(token) or {}
        video = _video_path(entry)
        if video is None:
            await message.reply_text("❌ Không còn file video để đăng.")
            return
        is_kids = lane == ps.LANE_KIDS
        targets = ["youtube"] if is_kids else _targets(entry)

        def _unassign() -> None:
            with ps.lane(lane):
                ps.unassign_upload(item_id(token))

        await asyncio.to_thread(_unassign)  # posting now instead of at its slot in this lane
        item = uc.publish_item(item_id(token), entry, targets, lane=lane)
        title = item["idea"]["title"]
        where = "▶️ YouTube (Made for kids)" if is_kids else ", ".join(ps.target_label(t) for t in targets)
        status_msg = await message.reply_text(f"⏳ Đang đăng lên {where}…")
        try:
            status = await asyncio.to_thread(ps.publish_scheduled, item, video)
        except Exception as exc:  # noqa: BLE001
            LOGGER.exception("Đăng video từ Telegram thất bại.")
            await _edit(status_msg, f"❌ Đăng thất bại: {html.escape(str(exc)[:400])}")
            return
        _update(token, published=True)
        statuses: dict[str, Any] = {} if status.get("skipped") else {"youtube": status}
        statuses.update({t: status[t] for t in ("facebook", "facebook_page", "tiktok") if isinstance(status.get(t), dict)})
        await asyncio.to_thread(
            save_publish_report,
            {
                "id": f"pub_{int(time.time())}_{secrets.token_hex(3)}",
                "item_id": item["id"],
                "title": title,
                "video_path": str(video),
                "video_name": video.name,
                "published_at": datetime.now(timezone.utc).astimezone().strftime("%Y-%m-%d %H:%M:%S"),
                "source": "telegram_upload_kids" if is_kids else "telegram_upload",
                "schedule": item["schedule"],
                "statuses": statuses,
            },
        )
        await _edit(status_msg, result_text(title, status))
        fb_status = status.get("facebook")
        if isinstance(fb_status, dict) and fb_status.get("manual") and not fb_status.get("pending"):
            await send_facebook_manual_pack(message.get_bot(), message.chat_id, title, fb_status)
    finally:
        _busy.discard(token)
