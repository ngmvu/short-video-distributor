"""Telegram /flow — view and change the Google Flow settings (same as dashboard "Cấu hình › Google Flow").

Values are saved to storage/runtime_prefs.json and apply to the next video, no restart needed.
Two video configs: 🐒 Khỉ & người (main menu) and 🧒 Thiếu nhi ("flowcfg:kids:…", saved as KIDS_<KEY>:
model, mode, ratio… of @baby videos; accounts / credits / API stay shared).
⚙️ Cấu hình opens a chooser with two buttons: 🐒 Cấu hình khỉ & người / 🧒 Cấu hình for kids.
Callback data: "flowcfg:home" | "flowcfg:menu" | "flowcfg:edit:<KEY>" | "flowcfg:set:<KEY>:<choice index>"
               | "flowcfg:prof:<profile name>" | "flowcfg:toggleprof:<profile name>"
               | "flowcfg:kids:menu" | "flowcfg:kids:edit:<KEY>" | "flowcfg:kids:set:<KEY>:<index>"
"""
from __future__ import annotations

import html
import time
from typing import Any

from telegram import InlineKeyboardButton, InlineKeyboardMarkup
from telegram.constants import ParseMode
from telegram.error import BadRequest

from core.config import STORAGE_DIR, set_runtime_pref, setting_path
from core.gemini import omni_video
from core.flow_ui import (
    FLOW_SETTING_CHOICES,
    FLOW_SETTINGS_FORM,
    LANE_SETTING_KEYS,
    SETTINGS_KIDS,
    disabled_flow_profiles,
    flow_setting,
    flow_setting_display,
    format_reset,
    load_profile_credits,
    set_disabled_flow_profiles,
    set_flow_setting,
    settings_lane,
    toggle_flow_profile_disabled,
)

CALLBACK_PREFIX = "flowcfg:"
KIDS_PREFIX = f"{CALLBACK_PREFIX}kids:"
_FORM = {key: (label, help_text, labels) for key, label, help_text, labels in FLOW_SETTINGS_FORM}
KIDS_FORM = tuple(row for row in FLOW_SETTINGS_FORM if row[0] in LANE_SETTING_KEYS)


def _short(value: str) -> str:
    return value if len(value) <= 22 else value[:21] + "…"


def kids_menu_text() -> str:
    lines = ["🧒 <b>Cấu hình for kids (@baby) — riêng</b>",
             "<i>Chỉ áp dụng cho video thiếu nhi (luôn chạy Google Flow, project thiếu nhi). "
             "Video khỉ &amp; người dùng cấu hình ở menu chính. Tài khoản Flow / credit dùng chung.</i>", ""]
    with settings_lane(SETTINGS_KIDS):
        for key, label, _help, _labels in KIDS_FORM:
            lines.append(f"• {html.escape(label)}: <b>{html.escape(flow_setting_display(key, flow_setting(key)))}</b>")
        if flow_setting("FLOW_GENERATION_MODE") == "agent":
            lines += ["", "⚠️ <i>Chế độ agent: Flow Agent tự chọn mô hình — muốn đúng mô hình đã chọn thì dùng chế độ scene.</i>"]
    lines += ["", "Bấm vào mục muốn đổi 👇"]
    return "\n".join(lines)


def kids_menu_keyboard() -> InlineKeyboardMarkup:
    rows: list[list[InlineKeyboardButton]] = []
    with settings_lane(SETTINGS_KIDS):
        for key, label, _help, _labels in KIDS_FORM:
            value = _short(flow_setting_display(key, flow_setting(key)))
            rows.append([InlineKeyboardButton(f"✏️ {label}: {value}", callback_data=f"{KIDS_PREFIX}edit:{key}")])
    rows.append([InlineKeyboardButton("🐒 Sang cấu hình khỉ & người", callback_data=f"{CALLBACK_PREFIX}menu")])
    rows.append([InlineKeyboardButton("⬅️ Chọn cấu hình", callback_data=f"{CALLBACK_PREFIX}home"),
                 InlineKeyboardButton("✖️ Đóng", callback_data=f"{CALLBACK_PREFIX}close")])
    return InlineKeyboardMarkup(rows)


def home_text() -> str:
    """⚙️ Cấu hình: pick which config to change."""
    comedy_model = flow_setting("FLOW_VIDEO_MODEL")
    comedy_mode = flow_setting_display("FLOW_GENERATION_MODE", flow_setting("FLOW_GENERATION_MODE"))
    with settings_lane(SETTINGS_KIDS):
        kids_model = flow_setting("FLOW_VIDEO_MODEL")
        kids_mode = flow_setting_display("FLOW_GENERATION_MODE", flow_setting("FLOW_GENERATION_MODE"))
    return "\n".join([
        "⚙️ <b>Cấu hình tạo video</b> — 2 cấu hình riêng, chọn cái muốn đổi 👇",
        "",
        f"🐒 <b>Khỉ &amp; người</b>: mô hình <b>{html.escape(comedy_model)}</b> · {html.escape(comedy_mode)}",
        f"🧒 <b>For kids (@baby)</b>: mô hình <b>{html.escape(kids_model)}</b> · {html.escape(kids_mode)}",
        "",
        "<i>Tài khoản Flow, credit và Gemini API dùng chung — nằm trong cấu hình khỉ &amp; người.</i>",
    ])


def home_keyboard() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup([
        [InlineKeyboardButton("🐒 Cấu hình khỉ & người", callback_data=f"{CALLBACK_PREFIX}menu")],
        [InlineKeyboardButton("🧒 Cấu hình for kids", callback_data=f"{KIDS_PREFIX}menu")],
        [InlineKeyboardButton("✖️ Đóng", callback_data=f"{CALLBACK_PREFIX}close")],
    ])


def _available_profiles() -> list[str]:
    names: list[str] = []
    root = STORAGE_DIR / "flow_profiles"
    if root.is_dir():
        names = sorted(
            child.name.lower()
            for child in root.iterdir()
            if child.is_dir() and (child / "auth.json").is_file()
        )
    try:
        if setting_path("FLOW_AUTH_FILE", "auth.json").is_file() and "default" not in names:
            names.append("default")
    except Exception:
        pass
    return names


def _choices(key: str) -> list[str]:
    if key in {"FLOW_PROFILES", "FLOW_DISABLED_PROFILES"}:
        return _available_profiles()
    if key == "OMNI_PRIMARY_KEY":
        return [entry.env_name for entry in omni_video.api_key_entries()]
    choices = list(FLOW_SETTING_CHOICES.get(key, []))
    if key == "OMNI_VIDEO_MODEL":
        current = flow_setting(key)
        if current and current not in choices:
            choices.append(current)
    return choices


def menu_text() -> str:
    lines = ["🎬 <b>Cấu hình tạo video 🐒 Khỉ &amp; người (Gemini API &amp; Google Flow)</b>",
             "<i>Áp dụng cho video tiếp theo, không cần khởi động lại.</i>", ""]
    for key, label, _help, _labels in FLOW_SETTINGS_FORM:
        value = flow_setting(key)
        lines.append(f"• {html.escape(label)}: <b>{html.escape(flow_setting_display(key, value))}</b>")
    with settings_lane(SETTINGS_KIDS):
        kids_model = flow_setting("FLOW_VIDEO_MODEL")
    lines += ["", f"🧒 <b>For kids</b> có cấu hình riêng (mô hình: <b>{html.escape(kids_model)}</b>) "
                  "— bấm 🧒 Sang cấu hình for kids."]
    api_rows = omni_video.key_statuses()
    if api_rows:
        primary = flow_setting("OMNI_PRIMARY_KEY").upper()
        lines += ["", f"🔑 <b>Tài khoản Gemini API</b> ({len(api_rows)} key):"]
        for idx, row in enumerate(api_rows, start=1):
            badge = "⭐ " if (primary and row["env_name"].upper() == primary) else ""
            st = row["status"]
            if st == "dead":
                state = "❌ Key lỗi / hết hạn"
            elif st == "cooldown":
                state = f"⏳ Chờ hồi quota (~{row['cooldown_min']}p)"
            else:
                state = "✅ Sẵn sàng"
            lines.append(f"• {badge}#{idx} <b>{html.escape(row['label'])}</b> — {state}")
    else:
        lines += ["", "🔑 <b>Tài khoản Gemini API:</b> <i>chưa cấu hình GEMINI_API_KEY trong .env</i>"]
    credits = load_profile_credits()
    if credits:
        disabled = disabled_flow_profiles()
        lines += ["", "💳 <b>Credit đọc lần gần nhất</b> (cập nhật mỗi lần tạo cảnh):"]
        for name in sorted(credits):
            info = credits[name]
            when = time.strftime("%d/%m %H:%M", time.localtime(int(info.get("checked_at", 0))))
            reset = format_reset(info)
            off_badge = " · ⏸ đã tắt" if name.lower() in disabled else ""
            lines.append(
                f"• Profile {html.escape(name)}: <b>{int(info.get('credits', 0))}</b> credit ({when})"
                + (f" · {html.escape(reset)}" if reset else "")
                + off_badge
            )
    lines += ["", "Bấm vào mục muốn đổi 👇"]
    return "\n".join(lines)


def menu_keyboard() -> InlineKeyboardMarkup:
    rows: list[list[InlineKeyboardButton]] = []
    for key, label, _help, _labels in FLOW_SETTINGS_FORM:
        value = flow_setting_display(key, flow_setting(key))
        rows.append([InlineKeyboardButton(f"✏️ {label}: {_short(value)}", callback_data=f"{CALLBACK_PREFIX}edit:{key}")])
    rows.append([InlineKeyboardButton("🧒 Sang cấu hình for kids", callback_data=f"{KIDS_PREFIX}menu")])
    if any(r["status"] != "ok" for r in omni_video.key_statuses()):
        rows.append([InlineKeyboardButton("🔄 Làm mới trạng thái Gemini API key", callback_data=f"{CALLBACK_PREFIX}apireset")])
    rows.append([InlineKeyboardButton("⬅️ Chọn cấu hình", callback_data=f"{CALLBACK_PREFIX}home"),
                 InlineKeyboardButton("✖️ Đóng", callback_data=f"{CALLBACK_PREFIX}close")])
    return InlineKeyboardMarkup(rows)


def edit_text(key: str) -> str:
    label, help_text, _labels = _FORM[key]
    current = flow_setting(key)
    lines = [
        f"🎬 <b>{html.escape(label)}</b>",
        f"Hiện tại: <b>{html.escape(flow_setting_display(key, current))}</b>",
    ]
    if help_text:
        lines.append(f"<i>{html.escape(help_text)}</i>")
    if key == "FLOW_PROFILES":
        lines.append("Chọn profile dùng TRƯỚC; các profile còn lại xếp sau làm dự phòng khi hết credit.")
    elif key == "FLOW_DISABLED_PROFILES":
        lines.append("Bấm vào từng profile để BẬT hoặc TẮT khi chạy Google Flow (áp dụng ngay cho video tiếp theo).")
    elif key == "OMNI_PRIMARY_KEY":
        lines.append("Chọn tài khoản/key Gemini API dùng TRƯỚC; các key còn lại tự động xoay vòng dự phòng.")
    return "\n".join(lines)


def edit_keyboard(key: str, prefix: str = CALLBACK_PREFIX) -> InlineKeyboardMarkup:
    current = flow_setting(key)
    rows: list[list[InlineKeyboardButton]] = []
    if key == "FLOW_PROFILES":
        first = current.split(",")[0].strip().lower() if current else ""
        disabled = disabled_flow_profiles()
        for name in _available_profiles():
            mark = "✅ " if name == first else ""
            suffix = " (đã tắt)" if name in disabled else ""
            rows.append([InlineKeyboardButton(f"{mark}Dùng profile {name} trước{suffix}", callback_data=f"{CALLBACK_PREFIX}prof:{name}")])
    elif key == "FLOW_DISABLED_PROFILES":
        disabled = disabled_flow_profiles()
        profiles = _available_profiles()
        for name in profiles:
            if name in disabled:
                label = f"⏸ Profile {name} — Đã tắt (bấm để bật)"
            else:
                label = f"🟢 Profile {name} — Đang bật (bấm để tắt)"
            rows.append([InlineKeyboardButton(label, callback_data=f"{CALLBACK_PREFIX}toggleprof:{name}")])
        if disabled:
            rows.append([InlineKeyboardButton("✅ Bật lại tất cả profile", callback_data=f"{CALLBACK_PREFIX}toggleprof:__all_on__")])
    elif key == "OMNI_PRIMARY_KEY":
        cur_upper = current.strip().upper()
        mark_default = "✅ " if not cur_upper else ""
        rows.append([InlineKeyboardButton(f"{mark_default}Mặc định (theo thứ tự .env)", callback_data=f"{CALLBACK_PREFIX}apikey:")])
        for entry in omni_video.api_key_entries():
            mark = "✅ " if entry.env_name.upper() == cur_upper else ""
            rows.append([InlineKeyboardButton(
                f"{mark}Dùng {entry.label} trước",
                callback_data=f"{CALLBACK_PREFIX}apikey:{entry.env_name}",
            )])
    else:
        buttons = [
            InlineKeyboardButton(
                ("✅ " if choice == current else "") + flow_setting_display(key, choice),
                callback_data=f"{prefix}set:{key}:{index}",
            )
            for index, choice in enumerate(_choices(key))
        ]
        per_row = 1 if any(len(b.text) > 18 for b in buttons) else 2
        rows = [buttons[i : i + per_row] for i in range(0, len(buttons), per_row)]
    rows.append([InlineKeyboardButton("⬅️ Quay lại", callback_data=f"{prefix}menu")])
    return InlineKeyboardMarkup(rows)


async def send_menu(message: Any) -> None:
    """⚙️ Cấu hình → choose 🐒 khỉ & người or 🧒 for kids."""
    await message.reply_text(home_text(), parse_mode=ParseMode.HTML, reply_markup=home_keyboard())


async def _show(query: Any, text: str, keyboard: InlineKeyboardMarkup) -> None:
    try:
        await query.edit_message_text(text, parse_mode=ParseMode.HTML, reply_markup=keyboard)
    except BadRequest as exc:  # "message is not modified" when the same option is tapped again
        if "not modified" not in str(exc).lower():
            raise


async def _handle_kids(query: Any, data: str) -> None:
    """🧒 kids config: only the per-video keys, saved as KIDS_<KEY>."""
    action, _, rest = data.partition(":")
    with settings_lane(SETTINGS_KIDS):
        if action == "edit" and rest in LANE_SETTING_KEYS:
            await query.answer()
            await _show(query, "🧒 <b>Video thiếu nhi</b>\n" + edit_text(rest), edit_keyboard(rest, KIDS_PREFIX))
            return
        if action == "set":
            key, _, index_text = rest.rpartition(":")
            choices = _choices(key)
            if key not in LANE_SETTING_KEYS or not index_text.isdigit() or int(index_text) >= len(choices):
                await query.answer("Lựa chọn không hợp lệ.", show_alert=True)
                return
            value = choices[int(index_text)]
            set_flow_setting(key, value)
            await query.answer(f"🧒 Đã lưu: {_FORM[key][0]} = {flow_setting_display(key, value)}")
        else:  # "menu" / unknown → the kids config
            await query.answer()
    await _show(query, kids_menu_text(), kids_menu_keyboard())


async def handle_callback(query: Any) -> None:
    data = (query.data or "")[len(CALLBACK_PREFIX):]
    if data.startswith("kids:"):
        await _handle_kids(query, data[len("kids:"):])
        return
    action, _, rest = data.partition(":")

    if action == "close":
        await query.answer()
        await query.edit_message_reply_markup(reply_markup=None)
        return
    if action == "home":
        await query.answer()
        await _show(query, home_text(), home_keyboard())
        return
    if action == "menu":
        await query.answer()
        await _show(query, menu_text(), menu_keyboard())
        return
    if action == "edit" and rest in _FORM:
        await query.answer()
        await _show(query, edit_text(rest), edit_keyboard(rest))
        return
    if action == "set":
        key, _, index_text = rest.rpartition(":")
        choices = _choices(key)
        if key not in _FORM or not index_text.isdigit() or int(index_text) >= len(choices):
            await query.answer("Lựa chọn không hợp lệ.", show_alert=True)
            return
        value = choices[int(index_text)]
        set_runtime_pref(key, value)
        await query.answer(f"Đã lưu: {_FORM[key][0]} = {flow_setting_display(key, value)}")
        await _show(query, menu_text(), menu_keyboard())
        return
    if action == "prof":
        profiles = _available_profiles()
        if rest not in profiles:
            await query.answer("Không tìm thấy profile này.", show_alert=True)
            return
        order = [rest] + [name for name in profiles if name != rest]
        set_runtime_pref("FLOW_PROFILES", ",".join(order))
        await query.answer(f"Đã lưu thứ tự profile: {','.join(order)}")
        await _show(query, menu_text(), menu_keyboard())
        return
    if action == "toggleprof":
        if rest == "__all_on__":
            set_disabled_flow_profiles([])
            await query.answer("Đã bật lại tất cả profile Flow.")
            await _show(query, edit_text("FLOW_DISABLED_PROFILES"), edit_keyboard("FLOW_DISABLED_PROFILES"))
            return
        profiles = _available_profiles()
        if rest not in profiles:
            await query.answer("Không tìm thấy profile này.", show_alert=True)
            return
        now_disabled = toggle_flow_profile_disabled(rest)
        msg = f"Đã tắt profile {rest} khỏi luồng chạy Flow." if now_disabled else f"Đã bật lại profile {rest}."
        await query.answer(msg)
        await _show(query, edit_text("FLOW_DISABLED_PROFILES"), edit_keyboard("FLOW_DISABLED_PROFILES"))
        return
    if action == "apikey":
        if rest:
            valid = {e.env_name.upper(): e for e in omni_video.api_key_entries()}
            entry = valid.get(rest.upper())
            if not entry:
                await query.answer("Không tìm thấy Gemini API key này.", show_alert=True)
                return
            set_runtime_pref("OMNI_PRIMARY_KEY", entry.env_name)
            await query.answer(f"Đã ưu tiên {entry.label}")
        else:
            set_runtime_pref("OMNI_PRIMARY_KEY", "")
            await query.answer("Đã đặt lại thứ tự Gemini API key theo .env")
        await _show(query, menu_text(), menu_keyboard())
        return
    if action == "apireset":
        omni_video.reset_key_states()
        await query.answer("Đã làm mới trạng thái toàn bộ Gemini API key.")
        await _show(query, menu_text(), menu_keyboard())
        return
    await query.answer()
