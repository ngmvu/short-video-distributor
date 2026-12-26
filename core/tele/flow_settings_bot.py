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

from core import flow_adb, showcase
from core.config import STORAGE_DIR, set_runtime_pref, setting_path
from core.gemini import omni_video
from core.flow_ui import (
    FLOW_SETTING_CHOICES,
    FLOW_SETTINGS_FORM,
    LANE_SETTING_KEYS,
    SETTINGS_KIDS,
    SETTINGS_TIKTOK_ADS,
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
ADS_PREFIX = f"{CALLBACK_PREFIX}ads:"
_FORM = {key: (label, help_text, labels) for key, label, help_text, labels in FLOW_SETTINGS_FORM}
KIDS_FORM = tuple(row for row in FLOW_SETTINGS_FORM if row[0] in LANE_SETTING_KEYS)
ADS_FORM = KIDS_FORM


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


def ads_menu_text() -> str:
    char_tag = showcase.showcase_character()
    style = showcase.showcase_style()
    dur = showcase.showcase_duration()
    adb_proj = showcase.showcase_adb_project()
    lines = [
        "🛍 <b>Cấu hình quảng cáo TikTok (@male / @female) — riêng</b>",
        "<i>Áp dụng riêng cho video quảng cáo sản phẩm (silent-outfit-showcase, 2 cảnh không thoại). "
        "Tài khoản Flow / thiết bị ADB dùng chung.</i>",
        "",
        f"• Nhân vật quảng cáo: <b>{html.escape(showcase.CHARACTER_LABELS[char_tag])}</b>",
        f"• Phong cách: <b>{html.escape(showcase.STYLE_LABELS[style])}</b>",
        f"• Thời lượng showcase: <b>2 cảnh × {dur}s (tổng {dur * 2}s)</b>",
        f"• Dự án Flow (ADB): <b>{html.escape(adb_proj)}</b>",
    ]
    with settings_lane(SETTINGS_TIKTOK_ADS):
        for key, label, _help, _labels in ADS_FORM:
            lines.append(f"• {html.escape(label)}: <b>{html.escape(flow_setting_display(key, flow_setting(key)))}</b>")
    lines += ["", "Bấm vào mục muốn đổi 👇"]
    return "\n".join(lines)


def ads_menu_keyboard() -> InlineKeyboardMarkup:
    char_tag = showcase.showcase_character()
    style = showcase.showcase_style()
    rows: list[list[InlineKeyboardButton]] = [
        [
            InlineKeyboardButton(
                ("✅ " if char_tag == showcase.CHARACTER_MALE else "") + "👨 @male",
                callback_data=f"{ADS_PREFIX}char:@male",
            ),
            InlineKeyboardButton(
                ("✅ " if char_tag == showcase.CHARACTER_FEMALE else "") + "👩 @female",
                callback_data=f"{ADS_PREFIX}char:@female",
            ),
        ],
        [
            InlineKeyboardButton(
                ("✅ " if style == showcase.STYLE_LOOKBOOK else "") + "✨ Lookbook",
                callback_data=f"{ADS_PREFIX}style:lookbook",
            ),
            InlineKeyboardButton(
                ("✅ " if style == showcase.STYLE_DANCE else "") + "💃 Nhảy nhẹ",
                callback_data=f"{ADS_PREFIX}style:dance",
            ),
        ],
    ]
    with settings_lane(SETTINGS_TIKTOK_ADS):
        for key, label, _help, _labels in ADS_FORM:
            value = _short(flow_setting_display(key, flow_setting(key)))
            rows.append([InlineKeyboardButton(f"✏️ {label}: {value}", callback_data=f"{ADS_PREFIX}edit:{key}")])
    rows.append([
        InlineKeyboardButton("📱 Chọn máy ADB", callback_data=f"{CALLBACK_PREFIX}edit:FLOW_ADB_DEVICE"),
        InlineKeyboardButton("📦 App mở Flow", callback_data=f"{CALLBACK_PREFIX}edit:FLOW_ADB_PACKAGE"),
    ])
    rows.append([
        InlineKeyboardButton("⬅️ Chọn 3 cấu hình", callback_data=f"{CALLBACK_PREFIX}home"),
        InlineKeyboardButton("✖️ Đóng", callback_data=f"{CALLBACK_PREFIX}close"),
    ])
    return InlineKeyboardMarkup(rows)


def home_text() -> str:
    """⚙️ Cấu hình: pick which of the 3 configs to change."""
    comedy_model = flow_setting("FLOW_VIDEO_MODEL")
    comedy_runner = "📱 ADB" if flow_setting("FLOW_RUNNER_MODE") == "android_adb" else "💻 Chrome"
    with settings_lane(SETTINGS_KIDS):
        kids_model = flow_setting("FLOW_VIDEO_MODEL")
        kids_runner = "📱 ADB" if flow_setting("FLOW_RUNNER_MODE") == "android_adb" else "💻 Chrome"
    with settings_lane(SETTINGS_TIKTOK_ADS):
        ads_model = flow_setting("FLOW_VIDEO_MODEL")
        ads_runner = "📱 ADB" if flow_setting("FLOW_RUNNER_MODE") == "android_adb" else "💻 Chrome"
    ads_char = showcase.showcase_character()
    devs = flow_adb.list_adb_devices()
    adb_str = ", ".join(html.escape(d.display_label) for d in devs) if devs else "chưa kết nối"
    return "\n".join([
        "⚙️ <b>Cấu hình tạo video</b> — 3 cấu hình riêng, chọn mục muốn đổi 👇",
        "",
        f"🐒 <b>1. Khỉ &amp; người</b>: <b>{html.escape(comedy_model)}</b> · {comedy_runner}",
        f"🧒 <b>2. For kids (@baby)</b>: <b>{html.escape(kids_model)}</b> · {kids_runner}",
        f"🛍 <b>3. Quảng cáo TikTok ({html.escape(ads_char)})</b>: <b>{html.escape(ads_model)}</b> · {ads_runner}",
        "",
        f"📱 <b>Thiết bị ADB</b>: {adb_str}",
        "<i>Tài khoản Flow, credit, thiết bị ADB và Gemini API dùng chung.</i>",
    ])


def home_keyboard() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup([
        [InlineKeyboardButton("🐒 1. Cấu hình khỉ & người", callback_data=f"{CALLBACK_PREFIX}menu")],
        [InlineKeyboardButton("🧒 2. Cấu hình for kids (@baby)", callback_data=f"{KIDS_PREFIX}menu")],
        [InlineKeyboardButton("🛍 3. Cấu hình quảng cáo TikTok (@male/@female)", callback_data=f"{ADS_PREFIX}menu")],
        [
            InlineKeyboardButton("📱 Chọn máy ADB", callback_data=f"{CALLBACK_PREFIX}edit:FLOW_ADB_DEVICE"),
            InlineKeyboardButton("📦 App mở Flow", callback_data=f"{CALLBACK_PREFIX}edit:FLOW_ADB_PACKAGE"),
        ],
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
    if key == "FLOW_ADB_DEVICE":
        return [d.serial for d in flow_adb.list_adb_devices()]
    if key == "FLOW_ADB_PACKAGE":
        choices = list(FLOW_SETTING_CHOICES.get(key, ["auto", "com.android.chrome"]))
        try:
            dev = flow_adb.resolve_adb_device(flow_setting("FLOW_ADB_DEVICE"))
            for pkg in flow_adb.detect_flow_packages(dev.serial):
                if pkg not in choices:
                    choices.insert(1, pkg)
        except Exception:
            pass
        current = flow_setting(key)
        if current and current not in choices:
            choices.append(current)
        return choices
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
    if flow_setting("FLOW_RUNNER_MODE") == "android_adb":
        adb_devs = flow_adb.list_adb_devices()
        if adb_devs:
            dev_summary = ", ".join(html.escape(d.display_label) for d in adb_devs)
            lines += ["", f"📱 <b>Thiết bị ADB đang kết nối:</b> {dev_summary}"]
        else:
            lines += ["", "📱 <b>Thiết bị ADB:</b> <i>chưa phát hiện điện thoại nào (kiểm tra cáp USB &amp; USB Debugging)</i>"]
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
    elif key == "FLOW_ADB_DEVICE":
        lines.append("Chọn điện thoại Android chạy Google Flow khi bật chế độ ADB.")
    elif key == "FLOW_ADB_PACKAGE":
        lines.append("Chọn app Flow đã cài trên điện thoại, hoặc để Tự động (tự ưu tiên app Flow, chưa có sẽ mở Chrome).")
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
    elif key == "FLOW_ADB_DEVICE":
        cur_dev = current.strip()
        mark_auto = "✅ " if not cur_dev else ""
        rows.append([InlineKeyboardButton(
            f"{mark_auto}Tự động (thiết bị đầu tiên)",
            callback_data=f"{CALLBACK_PREFIX}adbdev:",
        )])
        for dev in flow_adb.list_adb_devices():
            mark = "✅ " if dev.serial == cur_dev else ""
            rows.append([InlineKeyboardButton(
                f"{mark}{dev.display_label}",
                callback_data=f"{CALLBACK_PREFIX}adbdev:{dev.serial}",
            )])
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


async def _handle_ads(query: Any, data: str) -> None:
    """🛍 TikTok Ads config: per-video keys saved as ADS_<KEY> + @male/@female + style."""
    action, _, rest = data.partition(":")
    if action == "char":
        tag = showcase.set_showcase_character(rest)
        await query.answer(f"🛍 Đã chọn nhân vật quảng cáo: {tag}")
        await _show(query, ads_menu_text(), ads_menu_keyboard())
        return
    if action == "style":
        st = showcase.set_showcase_style(rest)
        await query.answer(f"🛍 Đã chọn phong cách: {showcase.STYLE_LABELS[st]}")
        await _show(query, ads_menu_text(), ads_menu_keyboard())
        return
    with settings_lane(SETTINGS_TIKTOK_ADS):
        if action == "edit" and rest in LANE_SETTING_KEYS:
            await query.answer()
            await _show(query, "🛍 <b>Quảng cáo TikTok</b>\n" + edit_text(rest), edit_keyboard(rest, ADS_PREFIX))
            return
        if action == "set":
            key, _, index_text = rest.rpartition(":")
            choices = _choices(key)
            if key not in LANE_SETTING_KEYS or not index_text.isdigit() or int(index_text) >= len(choices):
                await query.answer("Lựa chọn không hợp lệ.", show_alert=True)
                return
            value = choices[int(index_text)]
            set_flow_setting(key, value)
            if key == "FLOW_DURATION" and value in {"8", "10"}:
                showcase.set_showcase_duration(value)
            await query.answer(f"🛍 Đã lưu: {_FORM[key][0]} = {flow_setting_display(key, value)}")
        else:
            await query.answer()
    await _show(query, ads_menu_text(), ads_menu_keyboard())


async def handle_callback(query: Any) -> None:
    data = (query.data or "")[len(CALLBACK_PREFIX):]
    if data.startswith("kids:"):
        await _handle_kids(query, data[len("kids:"):])
        return
    if data.startswith("ads:"):
        await _handle_ads(query, data[len("ads:"):])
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
    if action == "adbdev":
        set_runtime_pref("FLOW_ADB_DEVICE", rest.strip())
        if rest.strip():
            await query.answer(f"Đã chọn thiết bị ADB: {rest.strip()}")
        else:
            await query.answer("Đã đặt thiết bị ADB: Tự động")
        await _show(query, menu_text(), menu_keyboard())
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
