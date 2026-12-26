"""Android ADB runner for Google Flow (native app ``com.google.android.apps.labs.whisk`` or Chrome).

Used when ``FLOW_RUNNER_MODE=android_adb`` (configurable in Telegram ``/flow`` or ``.env``).
Verified against the real Google Flow Android app (``com.google.android.apps.labs.whisk``):
  1. Wakes and auto-unlocks the phone using ``FLOW_ADB_PIN`` (e.g. ``121002``).
  2. Launches Google Flow, opens the configured project (or first project).
  3. Taps ``Tạo``, switches to ``Video`` mode (``creation_mode_video``), opens Video settings,
     selects ``Veo 3.1 - Lite`` (or configured model) + aspect ratio + output count.
  4. Enters the prompt into the ``EditText`` and taps ``Tạo``.
  5. Waits for the new video tile to finish rendering, opens it, taps ``⋮`` -> ``Tải xuống`` ->
     selects resolution -> confirms ``Tải xuống``.
  6. Locates the saved ``.mp4`` in ``/storage/emulated/0/Download`` (or MediaStore) and pulls it
     to ``storage/downloads/``.
"""
from __future__ import annotations

import asyncio
import base64
import logging
import os
import re
import shutil
import subprocess
import time
import xml.etree.ElementTree as ET
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from core import flow_ui, kids, showcase
from core.config import DOWNLOADS_DIR, STORAGE_DIR, get_setting
from core.storage import ensure_storage

LOGGER = logging.getLogger("short_video_distributor")

FLOW_NATIVE_PACKAGE = "com.google.android.apps.labs.whisk"
CHROME_PACKAGE = "com.android.chrome"
DEFAULT_FLOW_URL = "https://flow.google.com"
DEFAULT_ADB_MODEL = "Veo 3.1 - Lite"
FLOW_CLIP_LOCAL_DEX = Path(__file__).resolve().parent / "assets" / "flow_clip.dex"
FLOW_CLIP_REMOTE_DEX = "/data/local/tmp/flow_clip.dex"
_FLOW_CLIP_PUSHED: set[str] = set()
# Use /storage/emulated/0/... (not /sdcard) because toybox `find` does not follow symlink root /sdcard
DEFAULT_REMOTE_DIRS = (
    "/storage/emulated/0/Download",
    "/storage/emulated/0/Movies",
    "/storage/emulated/0/DCIM",
)

# Package name patterns that indicate the Google Flow Android app or WebAPK
_FLOW_PACKAGE_HINTS = (
    "labs.whisk",
    "labs.flow",
    "google.android.apps.flow",
    "google.flow",
    "flow.google",
    "labs.veo",
    "webapk",
)
_IGNORED_PACKAGE_PREFIXES = (
    "com.samsung.",
    "com.sec.",
    "com.android.systemui",
    "com.android.settings",
    "com.google.android.gms",
    "com.google.android.gsf",
    "com.google.mainline",
)

_BOUNDS_RE = re.compile(r"\[(\d+),(\d+)\]\[(\d+),(\d+)\]")
_WM_SIZE_RE = re.compile(r"(\d+)x(\d+)")
_MEDIASTORE_DATA_RE = re.compile(r"_data=([^,\r\n]+)")

_PROMPT_HINTS = (
    "what do you want to create",
    "describe your video",
    "describe what you want",
    "enter a prompt",
    "type a prompt",
    "prompt",
    "bạn muốn tạo",
    "mô tả video",
    "mô tả",
    "nhập câu lệnh",
)
_CREATE_BUTTON_EXACT = ("tạo", "create")
_SUBMIT_HINTS = (
    "start generation",
    "generate",
    "create",
    "send",
    "submit",
    "tạo video",
    "tạo",
    "gửi",
)
_DOWNLOAD_HINTS = (
    "tải xuống",
    "download",
    "tải về",
    "save video",
    "lưu video",
)
_MORE_OPTIONS_HINTS = (
    "tuỳ chọn khác",
    "tùy chọn khác",
    "more options",
    "thêm tùy chọn",
)
_CLOSE_HINTS = ("đóng", "close")
_POLICY_MARKERS = (
    "might violate our policies",
    "violate our policies",
    "failed video generation",
    "có thể vi phạm các chính sách",
    "vi phạm chính sách",
    "try a different prompt",
    "thử một câu lệnh khác",
    "không tạo được âm thanh",
)
_CREDIT_MARKERS = (
    "out of credits",
    "not enough credits",
    "run out of credits",
    "insufficient credits",
    "no credits remaining",
    "credit limit",
    "hết tín dụng",
    "không đủ tín dụng",
)
_FAILED_MARKERS = (
    "unusual activity",
    "hoạt động bất thường",
    "failed to generate",
    "generation failed",
    "could not generate",
    "something went wrong",
    "không tạo được",
    "không thành công",
)
_IN_PROGRESS_MARKERS = (
    "đang tạo",
    "generating",
    "creating",
    "queued",
    "đang chờ",
    "%",
)


class FlowAdbError(RuntimeError):
    """Raised when ADB device communication or Android Flow automation fails."""


@dataclass(frozen=True)
class AdbDevice:
    serial: str
    state: str
    model: str = ""
    product: str = ""

    @property
    def online(self) -> bool:
        return self.state == "device"

    @property
    def display_label(self) -> str:
        name = f"{self.serial} ({self.model})" if self.model else self.serial
        if self.state == "device":
            return f"🟢 {name}"
        if self.state in {"unauthorized", "authorizing"}:
            return f"🔒 {name} — chưa cho phép USB"
        return f"⚪ {name} ({self.state})"


@dataclass(frozen=True)
class UiNode:
    text: str
    content_desc: str
    resource_id: str
    cls: str
    package: str
    clickable: bool
    editable: bool
    enabled: bool
    bounds: tuple[int, int, int, int]

    @property
    def center(self) -> tuple[int, int]:
        x1, y1, x2, y2 = self.bounds
        return (x1 + x2) // 2, (y1 + y2) // 2

    @property
    def label(self) -> str:
        return " ".join(part for part in (self.text, self.content_desc) if part).strip()


# ---------------------------------------------------------------------------
# Low-level ADB helpers
# ---------------------------------------------------------------------------


def _adb_bin() -> str:
    configured = (os.getenv("FLOW_ADB_BIN") or "").strip()
    if configured:
        return configured
    return shutil.which("adb") or "adb"


def _run_adb(
    args: list[str],
    serial: str | None = None,
    *,
    timeout: float = 30.0,
    binary: bool = False,
) -> subprocess.CompletedProcess[Any]:
    cmd = [_adb_bin()]
    if serial:
        cmd += ["-s", serial]
    cmd += args
    try:
        return subprocess.run(
            cmd,
            capture_output=True,
            text=not binary,
            encoding=None if binary else "utf-8",
            errors=None if binary else "replace",
            timeout=timeout,
            check=False,
        )
    except FileNotFoundError as exc:
        raise FlowAdbError(
            "Không tìm thấy lệnh `adb` trong PATH. Hãy cài Android Platform-Tools hoặc đặt FLOW_ADB_BIN trong .env."
        ) from exc
    except subprocess.TimeoutExpired as exc:
        raise FlowAdbError(f"Lệnh ADB quá thời gian ({timeout:.0f}s): {' '.join(args[:4])}") from exc


def list_adb_devices() -> list[AdbDevice]:
    """Return every device reported by `adb devices -l`."""
    try:
        proc = _run_adb(["devices", "-l"], timeout=15.0)
    except FlowAdbError:
        return []
    devices: list[AdbDevice] = []
    for raw in (proc.stdout or "").splitlines():
        line = raw.strip()
        if not line or line.startswith("List of devices") or line.startswith("*"):
            continue
        parts = line.split()
        if len(parts) < 2:
            continue
        serial, state = parts[0], parts[1]
        meta: dict[str, str] = {}
        for token in parts[2:]:
            if ":" in token:
                k, v = token.split(":", 1)
                meta[k] = v
        devices.append(
            AdbDevice(
                serial=serial,
                state=state,
                model=meta.get("model", ""),
                product=meta.get("product", ""),
            )
        )
    return devices


def resolve_adb_device(preferred_serial: str = "") -> AdbDevice:
    """Resolve the target Android device, raising a clear Vietnamese error if unavailable."""
    devices = list_adb_devices()
    if not devices:
        raise FlowAdbError(
            "Không tìm thấy điện thoại Android nào qua ADB (`adb devices` trống). "
            "Hãy cắm cáp USB và bật Gỡ lỗi USB (USB Debugging)."
        )
    pref = (preferred_serial or "").strip()
    if pref:
        for dev in devices:
            if dev.serial == pref:
                if not dev.online:
                    raise FlowAdbError(
                        f"Thiết bị ADB '{dev.serial}' đang ở trạng thái '{dev.state}'. "
                        "Hãy mở khóa điện thoại và bấm 'Cho phép gỡ lỗi USB'."
                    )
                return dev
        available = ", ".join(f"{d.serial} ({d.state})" for d in devices)
        raise FlowAdbError(
            f"Không thấy thiết bị ADB '{pref}'. Các thiết bị đang cắm: {available}."
        )
    for dev in devices:
        if dev.online:
            return dev
    first = devices[0]
    raise FlowAdbError(
        f"Điện thoại '{first.serial}' đang ở trạng thái '{first.state}'. "
        "Hãy bấm 'Cho phép gỡ lỗi USB' trên màn hình điện thoại rồi thử lại."
    )


def list_installed_packages(serial: str) -> list[str]:
    proc = _run_adb(["shell", "pm", "list", "packages"], serial=serial, timeout=20.0)
    packages: list[str] = []
    for line in (proc.stdout or "").splitlines():
        line = line.strip()
        if line.startswith("package:"):
            packages.append(line[len("package:") :].strip())
    return packages


def detect_flow_packages(serial: str) -> list[str]:
    """Detect installed packages that look like Google Flow (`labs.whisk` / `labs.flow` / WebAPK)."""
    packages = list_installed_packages(serial)
    found: list[str] = []
    for pkg in packages:
        low = pkg.lower()
        if any(low.startswith(prefix) for prefix in _IGNORED_PACKAGE_PREFIXES):
            continue
        if any(hint in low for hint in _FLOW_PACKAGE_HINTS) or (
            "flow" in low and ("google" in low or "labs" in low or "ai" in low)
        ):
            found.append(pkg)
    # Always prioritize the official Google Flow app package first if present
    found.sort(key=lambda p: (0 if p == FLOW_NATIVE_PACKAGE else 1, p))
    return found


def resolve_adb_package(serial: str, configured: str = "auto") -> str:
    """Choose which Android package to launch for Google Flow."""
    pkg = (configured or "auto").strip()
    installed = set(list_installed_packages(serial))
    if pkg and pkg.lower() != "auto":
        if installed and pkg not in installed:
            LOGGER.warning(
                "⚠️ Package '%s' chưa thấy cài trên thiết bị %s; vẫn thử mở hoặc chuyển sang Chrome.",
                pkg,
                serial,
            )
        return pkg
    candidates = detect_flow_packages(serial)
    if candidates:
        return candidates[0]
    if CHROME_PACKAGE in installed:
        return CHROME_PACKAGE
    raise FlowAdbError(
        f"Không tìm thấy app Flow ({FLOW_NATIVE_PACKAGE}) hoặc Chrome ({CHROME_PACKAGE}) trên điện thoại {serial}."
    )


def get_screen_size(serial: str) -> tuple[int, int]:
    proc = _run_adb(["shell", "wm", "size"], serial=serial, timeout=10.0)
    matches = _WM_SIZE_RE.findall(proc.stdout or "")
    if matches:
        w, h = matches[-1]
        return int(w), int(h)
    return 720, 1560


def _screen_lock_state(serial: str) -> tuple[bool, bool]:
    """Return (is_awake, is_keyguard_showing) from `dumpsys window`."""
    proc = _run_adb(["shell", "dumpsys", "window"], serial=serial, timeout=12.0)
    out = proc.stdout or ""
    awake = "mAwake=true" in out
    locked = (
        "isKeyguardShowing=true" in out
        or "mShowingLockscreen=true" in out
        or "mDreamingLockscreen=true" in out
    )
    return awake, locked


def unlock_device(serial: str, pin: str = "") -> None:
    """Wake the Android screen and unlock the lockscreen using the configured PIN."""
    effective_pin = (pin or flow_ui.flow_setting("FLOW_ADB_PIN") or os.getenv("FLOW_ADB_PIN") or "").strip()
    awake, locked = _screen_lock_state(serial)
    if awake and not locked:
        return

    w, h = get_screen_size(serial)
    for attempt in range(2):
        if not awake:
            LOGGER.info("📱 [ADB %s] Đánh thức màn hình điện thoại...", serial)
            _run_adb(["shell", "input", "keyevent", "KEYCODE_WAKEUP"], serial=serial, timeout=10.0)
            time.sleep(0.8)

        awake, locked = _screen_lock_state(serial)
        if not locked:
            return

        LOGGER.info("🔓 [ADB %s] Tự mở khóa màn hình (lần %d/2)...", serial, attempt + 1)
        # Swipe up to bring up the PIN pad (works on Samsung OneUI & stock Android)
        _run_adb(
            ["shell", "input", "swipe", str(w // 2), str(int(h * 0.83)), str(w // 2), str(int(h * 0.25)), "300"],
            serial=serial,
            timeout=10.0,
        )
        time.sleep(1.0)

        if effective_pin:
            _run_adb(["shell", "input", "text", effective_pin], serial=serial, timeout=10.0)
            time.sleep(0.6)
            _run_adb(["shell", "input", "keyevent", "KEYCODE_ENTER"], serial=serial, timeout=10.0)
            time.sleep(1.5)
        else:
            _run_adb(["shell", "wm", "dismiss-keyguard"], serial=serial, timeout=10.0)
            time.sleep(1.0)

        awake, locked = _screen_lock_state(serial)
        if not locked:
            LOGGER.info("🔓 [ADB %s] Đã mở khóa điện thoại thành công.", serial)
            return

    raise FlowAdbError(
        f"Không thể tự mở khóa điện thoại {serial}. Hãy kiểm tra lại FLOW_ADB_PIN trong .env hoặc mở khóa tay."
    )


def save_adb_screenshot(serial: str, label: str) -> Path | None:
    """Capture a PNG screenshot from the phone into storage/debug/ for diagnostics."""
    try:
        debug_dir = STORAGE_DIR / "debug"
        debug_dir.mkdir(parents=True, exist_ok=True)
        safe = re.sub(r"[^a-zA-Z0-9_-]+", "_", label).strip("_") or "adb"
        out_path = debug_dir / f"adb-{safe}-{int(time.time())}.png"
        proc = _run_adb(["exec-out", "screencap", "-p"], serial=serial, timeout=15.0, binary=True)
        if proc.returncode == 0 and proc.stdout:
            out_path.write_bytes(proc.stdout)
            LOGGER.info("📸 Đã lưu ảnh chụp màn hình điện thoại: %s", out_path)
            return out_path
    except Exception as exc:  # noqa: BLE001
        LOGGER.debug("Không chụp được màn hình ADB: %s", exc)
    return None


def wake_and_open_flow(serial: str, package: str, project_url: str) -> None:
    """Unlock the phone and launch Google Flow app (or Chrome mobile)."""
    unlock_device(serial)

    url = (project_url or "").strip() or DEFAULT_FLOW_URL
    if package == CHROME_PACKAGE:
        LOGGER.info("📱 [ADB %s] Mở Google Flow trong Chrome: %s", serial, url)
        proc = _run_adb(
            ["shell", "am", "start", "-a", "android.intent.action.VIEW", "-d", url, "-p", CHROME_PACKAGE],
            serial=serial,
            timeout=15.0,
        )
        if proc.returncode != 0:
            raise FlowAdbError(f"Không mở được Chrome trên điện thoại: {(proc.stderr or proc.stdout).strip()}")
        return

    LOGGER.info("📱 [ADB %s] Mở app Google Flow (%s)...", serial, package)
    proc = _run_adb(
        ["shell", "monkey", "-p", package, "-c", "android.intent.category.LAUNCHER", "1"],
        serial=serial,
        timeout=15.0,
    )
    if proc.returncode != 0:
        raise FlowAdbError(
            f"Không mở được app '{package}' trên điện thoại {serial}: {(proc.stderr or proc.stdout).strip()}"
        )


# ---------------------------------------------------------------------------
# UIAutomator XML inspection & input
# ---------------------------------------------------------------------------


def dump_ui_nodes(serial: str, retries: int = 2) -> list[UiNode]:
    """Dump the current Android UI hierarchy cleanly (never returning stale XML)."""
    remote_xml = "/sdcard/window_dump.xml"
    for attempt in range(retries):
        try:
            dump_proc = _run_adb(
                ["shell", f"rm -f {remote_xml} && uiautomator dump --compressed {remote_xml}"],
                serial=serial,
                timeout=10.0,
            )
            out = (dump_proc.stdout or "") + (dump_proc.stderr or "")
            if dump_proc.returncode == 0 and "dumped to:" in out.lower():
                break
            LOGGER.debug("uiautomator dump thử %d/%d chưa sẵn sàng: %s", attempt + 1, retries, out.strip())
        except FlowAdbError as exc:
            LOGGER.debug("uiautomator dump thử %d/%d timeout/lỗi: %s", attempt + 1, retries, exc)
        time.sleep(1.0)
    else:
        return []

    cat_proc = _run_adb(["exec-out", "cat", remote_xml], serial=serial, timeout=15.0)
    xml_text = (cat_proc.stdout or "").strip()
    if not xml_text.startswith("<"):
        return []
    try:
        root = ET.fromstring(xml_text)
    except ET.ParseError:
        return []
    nodes: list[UiNode] = []
    for elem in root.iter("node"):
        m = _BOUNDS_RE.match(elem.attrib.get("bounds", ""))
        if not m:
            continue
        bounds = (int(m.group(1)), int(m.group(2)), int(m.group(3)), int(m.group(4)))
        if bounds[2] <= bounds[0] or bounds[3] <= bounds[1]:
            continue
        nodes.append(
            UiNode(
                text=elem.attrib.get("text", ""),
                content_desc=elem.attrib.get("content-desc", ""),
                resource_id=elem.attrib.get("resource-id", ""),
                cls=elem.attrib.get("class", ""),
                package=elem.attrib.get("package", ""),
                clickable=elem.attrib.get("clickable") == "true",
                editable=elem.attrib.get("editable") == "true" or "EditText" in elem.attrib.get("class", ""),
                enabled=elem.attrib.get("enabled", "true") == "true",
                bounds=bounds,
            )
        )
    return nodes


def _tap(serial: str, x: int, y: int) -> None:
    _run_adb(["shell", "input", "tap", str(x), str(y)], serial=serial, timeout=10.0)


def _find_by_resource_id(nodes: list[UiNode], suffix: str) -> UiNode | None:
    low = suffix.lower()
    for node in nodes:
        if node.resource_id.lower().endswith(low):
            return node
    return None


def _find_exact_desc(nodes: list[UiNode], exact_values: tuple[str, ...], *, clickable_only: bool = False) -> UiNode | None:
    targets = {v.lower() for v in exact_values}
    for node in nodes:
        if clickable_only and not node.clickable:
            continue
        if node.content_desc.strip().lower() in targets or node.text.strip().lower() in targets:
            return node
    return None


def _find_button_by_hints(
    nodes: list[UiNode],
    hints: tuple[str, ...],
    *,
    clickable_only: bool = False,
) -> UiNode | None:
    for node in nodes:
        if not node.enabled:
            continue
        if clickable_only and not node.clickable:
            continue
        haystack = f"{node.text} {node.content_desc}".strip().lower()
        if not haystack:
            continue
        if any(hint in haystack for hint in hints):
            return node
    return None


def _find_prompt_node(nodes: list[UiNode]) -> UiNode | None:
    # 1. Editable EditText (skipping Chrome URL bar / search box)
    edit_candidates = [
        n
        for n in nodes
        if n.editable
        and n.enabled
        and "url_bar" not in n.resource_id.lower()
        and "search_box" not in n.resource_id.lower()
    ]
    if edit_candidates:
        edit_candidates.sort(
            key=lambda n: (n.bounds[2] - n.bounds[0]) * (n.bounds[3] - n.bounds[1]),
            reverse=True,
        )
        return edit_candidates[0]
    # 2. Fallback: node matching prompt hint text
    for node in nodes:
        haystack = f"{node.text} {node.content_desc} {node.resource_id}".lower()
        if any(hint in haystack for hint in _PROMPT_HINTS):
            return node
    return None


def _escape_adb_input_text(chunk: str) -> str:
    """Escape a single ASCII chunk for `adb shell input text`."""
    escaped_chars: list[str] = []
    for ch in chunk:
        if ch == " ":
            escaped_chars.append("%s")
        elif ch in {'"', "'", "\\", "&", "|", ";", "(", ")", "<", ">", "$", "`", "*", "?", "!", "~", "#"}:
            escaped_chars.append("\\" + ch)
        else:
            escaped_chars.append(ch)
    return "".join(escaped_chars)


def _has_adb_keyboard(serial: str) -> bool:
    proc = _run_adb(["shell", "ime", "list", "-s"], serial=serial, timeout=10.0)
    return "adbkeyboard" in (proc.stdout or "").lower()


def _ensure_flow_clip_dex(serial: str) -> bool:
    """Push the tiny Android UiAutomation/Clipboard helper DEX once per device."""
    if serial in _FLOW_CLIP_PUSHED:
        return True
    if not FLOW_CLIP_LOCAL_DEX.is_file():
        return False
    proc = _run_adb(["push", str(FLOW_CLIP_LOCAL_DEX), FLOW_CLIP_REMOTE_DEX], serial=serial, timeout=15.0)
    if proc.returncode == 0:
        _FLOW_CLIP_PUSHED.add(serial)
        return True
    return False


def _paste_text_via_flow_clip(serial: str, text: str) -> bool:
    """Set focused EditText directly via UiAutomation ACTION_SET_TEXT (instant, full UTF-8, no typing)."""
    if not _ensure_flow_clip_dex(serial):
        return False
    b64 = base64.b64encode(text.encode("utf-8")).decode("ascii")
    proc = _run_adb(
        ["shell", f"CLASSPATH={FLOW_CLIP_REMOTE_DEX} app_process /data/local/tmp FlowClip {b64}"],
        serial=serial,
        timeout=15.0,
    )
    if proc.returncode == 0 and "OK" in (proc.stdout or ""):
        return True
    LOGGER.debug("FlowClip ACTION_SET_TEXT chưa áp dụng được (%s): %s", proc.returncode, (proc.stderr or proc.stdout).strip())
    return False


def _finger_tap(serial: str, x: int, y: int) -> None:
    """Tap with TOOL_TYPE_FINGER (required by Android 11+ DocumentsUI RecyclerView picker)."""
    if _ensure_flow_clip_dex(serial):
        proc = _run_adb(
            ["shell", f"CLASSPATH={FLOW_CLIP_REMOTE_DEX} app_process /data/local/tmp FlowClip --tap {x} {y}"],
            serial=serial,
            timeout=10.0,
        )
        if proc.returncode == 0 and "OK" in (proc.stdout or ""):
            return
    _tap(serial, x, y)


def _enter_prompt_text(serial: str, text: str) -> None:
    """Paste prompt text directly into the focused Android input box (no slow keystroke typing)."""
    clean = " ".join((text or "").splitlines()).strip()
    if not clean:
        return

    # 1. Instant paste via FlowClip (UiAutomation ACTION_SET_TEXT: replaces existing text in 1 shot, full UTF-8)
    if _paste_text_via_flow_clip(serial, clean):
        LOGGER.info("📋 [ADB %s] Đã dán nhanh prompt (%d ký tự) không cần gõ.", serial, len(clean))
        return

    # 2. Fallback: ADBKeyboard broadcast
    _run_adb(["shell", "input", "keyevent", "KEYCODE_MOVE_END"], serial=serial, timeout=10.0)
    _run_adb(["shell", "input", "keyevent", "--longpress", "KEYCODE_DEL"], serial=serial, timeout=10.0)

    if _has_adb_keyboard(serial):
        proc = _run_adb(
            ["shell", "am", "broadcast", "-a", "ADB_INPUT_TEXT", "--es", "msg", clean],
            serial=serial,
            timeout=15.0,
        )
        if proc.returncode == 0:
            return

    # 3. Last resort: ASCII input text
    ascii_text = clean.encode("ascii", "ignore").decode("ascii").strip()
    if ascii_text != clean:
        LOGGER.warning(
            "⚠️ Prompt có ký tự Unicode/tiếng Việt nhưng không dùng được FlowClip/ADBKeyboard — đang nhập ASCII."
        )
    chunk_size = 90
    for start in range(0, len(ascii_text), chunk_size):
        chunk = ascii_text[start : start + chunk_size]
        _run_adb(["shell", "input", "text", _escape_adb_input_text(chunk)], serial=serial, timeout=15.0)
        time.sleep(0.15)


# ---------------------------------------------------------------------------
# Device video discovery & pull
# ---------------------------------------------------------------------------


def _remote_download_dirs() -> tuple[str, ...]:
    raw = (os.getenv("FLOW_ADB_DOWNLOAD_DIRS") or "").strip()
    if not raw:
        return DEFAULT_REMOTE_DIRS
    dirs = tuple(part.strip() for part in raw.split(",") if part.strip())
    return dirs or DEFAULT_REMOTE_DIRS


def _list_remote_mp4s(serial: str) -> dict[str, int]:
    """Return {remote_path: size_bytes} for .mp4 files in Android download/video folders."""
    dirs = " ".join(f'"{d}"' for d in _remote_download_dirs())
    cmd = (
        f'for d in {dirs}; do '
        f'[ -d "$d" ] && find "$d" -maxdepth 3 -type f -name "*.mp4" -exec ls -ln {{}} +; '
        f'done 2>/dev/null'
    )
    proc = _run_adb(["shell", cmd], serial=serial, timeout=15.0)
    files: dict[str, int] = {}
    for line in (proc.stdout or "").splitlines():
        parts = line.strip().split()
        if len(parts) < 8:
            continue
        try:
            size = int(parts[4])
        except ValueError:
            continue
        path = " ".join(parts[7:])
        if path.lower().endswith(".mp4"):
            files[path] = size

    # Also query MediaStore in case the app saved into an unexpected subfolder
    ms_proc = _run_adb(
        ["shell", "content", "query", "--uri", "content://media/external/video/media", "--projection", "_data:_size"],
        serial=serial,
        timeout=10.0,
    )
    for line in (ms_proc.stdout or "").splitlines():
        m_path = _MEDIASTORE_DATA_RE.search(line)
        if not m_path:
            continue
        p = m_path.group(1).strip()
        if p.lower().endswith(".mp4") and p not in files:
            m_sz = re.search(r"_size=(\d+)", line)
            files[p] = int(m_sz.group(1)) if m_sz else 0
    return files


def _cleanup_product_images_on_device(serial: str) -> None:
    """Delete temporary flow_ref_* product images from the phone and clear stale MediaStore entries."""
    _run_adb(["shell", "rm -f /storage/emulated/0/Download/flow_ref_*"], serial=serial, timeout=10.0)
    _run_adb(
        [
            "shell",
            'content delete --uri content://media/external/images/media --where "_display_name LIKE \'flow_ref_%\'"',
        ],
        serial=serial,
        timeout=10.0,
    )
    LOGGER.info("🧹 [ADB %s] Đã dọn sạch ảnh sản phẩm tạm (flow_ref_*) trên điện thoại.", serial)


def _push_product_images_to_device(serial: str, image_paths: list[str]) -> list[str]:
    """Replace old flow_ref_* files on the phone with the current Telegram product images and scan media."""
    _cleanup_product_images_on_device(serial)
    pushed: list[str] = []
    for raw in image_paths:
        src = Path(raw)
        if not src.is_file():
            continue
        remote = f"/storage/emulated/0/Download/flow_ref_{src.name}"
        proc = _run_adb(["push", str(src), remote], serial=serial, timeout=30.0)
        if proc.returncode == 0:
            # Update mtime to NOW so the newly pushed photo always sorts first in Android 'Gần đây'
            _run_adb(["shell", f'touch "{remote}"'], serial=serial, timeout=10.0)
            _run_adb(
                [
                    "shell",
                    "am",
                    "broadcast",
                    "-a",
                    "android.intent.action.MEDIA_SCANNER_SCAN_FILE",
                    "-d",
                    f"file://{remote}",
                ],
                serial=serial,
                timeout=10.0,
            )
            pushed.append(remote)
            LOGGER.info("📸 [ADB %s] Đã đẩy ảnh sản phẩm mới lên điện thoại: %s", serial, remote)
    return pushed


def _pull_file(serial: str, remote_path: str, local_path: Path) -> Path:
    local_path.parent.mkdir(parents=True, exist_ok=True)
    proc = _run_adb(["pull", remote_path, str(local_path)], serial=serial, timeout=120.0)
    if proc.returncode != 0 or not local_path.is_file() or local_path.stat().st_size == 0:
        raise FlowAdbError(
            f"Không kéo được file '{remote_path}' từ điện thoại {serial}: {(proc.stderr or proc.stdout).strip()}"
        )
    return local_path


# ---------------------------------------------------------------------------
# Native Google Flow Android app (com.google.android.apps.labs.whisk) workflow
# ---------------------------------------------------------------------------


def _count_ui_error_matches(nodes: list[UiNode]) -> tuple[int, int, int]:
    """Return (credit_hits, policy_hits, failed_hits) across visible UI nodes."""
    credit_hits = 0
    policy_hits = 0
    failed_hits = 0
    for n in nodes:
        low = n.label.lower()
        if not low:
            continue
        if any(m in low for m in _CREDIT_MARKERS):
            credit_hits += 1
        if any(m in low for m in _POLICY_MARKERS):
            policy_hits += 1
        if any(m in low for m in _FAILED_MARKERS):
            failed_hits += 1
    return credit_hits, policy_hits, failed_hits


def _check_ui_errors(
    nodes: list[UiNode],
    *,
    baseline: tuple[int, int, int] = (0, 0, 0),
) -> None:
    """Inspect visible UI text for NEW Flow credit/policy/failure messages above baseline."""
    from core.flow_runner import (
        FlowCreditExhaustedError,
        FlowGenerationFailedError,
        FlowPolicyViolationError,
    )

    credit_hits, policy_hits, failed_hits = _count_ui_error_matches(nodes)
    base_credit, base_policy, base_failed = baseline
    if credit_hits > base_credit:
        raise FlowCreditExhaustedError("Google Flow trên điện thoại báo hết credit.")
    if policy_hits > base_policy:
        raise FlowPolicyViolationError("Google Flow trên điện thoại từ chối prompt do chính sách.")
    if failed_hits > base_failed:
        raise FlowGenerationFailedError("Google Flow trên điện thoại báo tạo video thất bại.")


def _ensure_in_project_native(serial: str, project_name_hint: str) -> list[UiNode]:
    """Ensure the native Google Flow app is inside a project screen (with 'Tạo' button visible)."""
    for _ in range(6):
        nodes = dump_ui_nodes(serial, retries=1)
        if not nodes:
            # Often happens when a video is actively playing in the detail viewer (uiautomator waits for idle).
            # Press BACK once to exit the video player back to the project grid.
            LOGGER.debug("ADB %s: uiautomator không dump được (có thể đang phát video) → gửi KEYCODE_BACK...", serial)
            _run_adb(["shell", "input", "keyevent", "KEYCODE_BACK"], serial=serial, timeout=10.0)
            time.sleep(1.8)
            continue

        # Already inside composer? Close composer first so we can snapshot the grid cleanly.
        if _find_by_resource_id(nodes, "creation_mode_video") is not None:
            close_btn = _find_exact_desc(nodes, _CLOSE_HINTS, clickable_only=True)
            if close_btn is not None:
                _tap(serial, *close_btn.center)
                time.sleep(1.5)
                continue

        # Inside a video detail player or a failed-generation detail screen? Press back to return to project grid.
        if _find_exact_desc(nodes, ("chỉnh sửa", "mở rộng", "edit", "extend")) or any(
            "không tạo được" in n.label.lower()
            or "couldn't generate" in n.label.lower()
            or "có thể vi phạm các chính sách" in n.label.lower()
            for n in nodes
        ):
            _run_adb(["shell", "input", "keyevent", "KEYCODE_BACK"], serial=serial, timeout=10.0)
            time.sleep(1.5)
            continue

        # Inside a project grid (has 'Tạo' + 'Tải lên' / 'Video' tabs)
        if _find_exact_desc(nodes, _CREATE_BUTTON_EXACT, clickable_only=True) is not None and (
            _find_exact_desc(nodes, ("tải lên", "upload", "nhân vật", "characters")) is not None
        ):
            return nodes

        # On Home / Projects list ('Dự án' / 'Projects')
        project_nodes = [
            n
            for n in nodes
            if n.content_desc.lower().startswith("tên dự án ")
            or n.content_desc.lower().startswith("project name ")
        ]
        if project_nodes:
            chosen = project_nodes[0]
            hint = (project_name_hint or "").strip().lower()
            if hint:
                for pnode in project_nodes:
                    if hint in pnode.content_desc.lower():
                        chosen = pnode
                        break
            LOGGER.info("📱 [ADB %s] Mở dự án Flow: %s", serial, chosen.content_desc)
            _tap(serial, *chosen.center)
            time.sleep(3.0)
            continue

        time.sleep(2.0)

    return dump_ui_nodes(serial)


def _grid_tile_signatures(nodes: list[UiNode]) -> list[tuple[str, UiNode]]:
    """Return ordered list of (desc, node) for media tiles in the project grid."""
    tiles: list[tuple[str, UiNode]] = []
    for n in nodes:
        d = n.content_desc.strip()
        if not n.clickable or not d:
            continue
        low = d.lower()
        if any(skip in low for skip in ("tìm kiếm", "tạo", "tải lên", "quay lại", "tuỳ chọn khác", "tùy chọn khác")):
            continue
        # Grid tiles occupy the middle area (2-, 3-, or 4-column grid: w >= 120, h >= 140)
        w = n.bounds[2] - n.bounds[0]
        h = n.bounds[3] - n.bounds[1]
        if n.bounds[1] >= 250 and n.bounds[3] <= 1320 and w >= 120 and h >= 140:
            tiles.append((d, n))
    tiles.sort(key=lambda item: (item[1].bounds[1], item[1].bounds[0]))
    return tiles


def _configure_video_composer_native(
    serial: str,
    *,
    target_model: str,
    aspect_ratio: str,
    resolution: str,
    output_count: str,
) -> list[UiNode]:
    """Select Video mode and ensure Veo 3.1 - Lite + ratio + output count in the native Flow composer."""
    nodes = dump_ui_nodes(serial)

    # 1. Switch to Video mode (id=creation_mode_video) so model picker is available
    video_tab = _find_by_resource_id(nodes, "creation_mode_video")
    if video_tab is not None:
        _tap(serial, *video_tab.center)
        time.sleep(1.5)
        nodes = dump_ui_nodes(serial)

    # 2. Check settings pill (e.g. "Omni 1.2 Flash\nx1" or "Veo 3.1 - Lite\nx1")
    settings_pill = None
    for n in nodes:
        if n.clickable and n.cls.endswith("Button"):
            low = n.content_desc.lower()
            if any(k in low for k in ("omni", "veo", "\nx1", "\nx2", "\nx3", "\nx4")):
                settings_pill = n
                break

    desired_model = (target_model or DEFAULT_ADB_MODEL).strip()
    desired_model_low = desired_model.lower()
    desired_count = f"x{output_count.strip()}" if output_count.strip().isdigit() else "x1"

    need_settings = True
    if settings_pill is not None:
        pill_low = settings_pill.content_desc.lower()
        if desired_model_low in pill_low and desired_count.lower() in pill_low:
            LOGGER.info("📱 [ADB %s] Cài đặt Flow đã đúng: %s", serial, settings_pill.content_desc.replace("\n", " "))
            need_settings = False

    if need_settings and settings_pill is not None:
        LOGGER.info("📱 [ADB %s] Mở cài đặt Video để chọn model '%s' (%s, %s)...", serial, desired_model, aspect_ratio, desired_count)
        _tap(serial, *settings_pill.center)
        time.sleep(1.5)
        s_nodes = dump_ui_nodes(serial)

        # Aspect ratio (e.g. "9:16\nTab 2 trong tổng số 2")
        if aspect_ratio:
            ratio_node = next(
                (n for n in s_nodes if n.clickable and n.content_desc.lower().startswith(aspect_ratio.lower())),
                None,
            )
            if ratio_node is not None:
                _tap(serial, *ratio_node.center)
                time.sleep(0.5)

        # Resolution (e.g. "720p\nTab 2 trong tổng số 2")
        if resolution:
            res_node = next(
                (n for n in s_nodes if n.clickable and n.content_desc.lower().startswith(resolution.lower())),
                None,
            )
            if res_node is not None:
                _tap(serial, *res_node.center)
                time.sleep(0.5)

        # Output count (e.g. "x1\nTab 1 trong tổng số 4")
        count_node = next(
            (n for n in s_nodes if n.clickable and n.content_desc.lower().startswith(desired_count.lower())),
            None,
        )
        if count_node is not None:
            _tap(serial, *count_node.center)
            time.sleep(0.5)

        # Model dropdown row at the bottom (e.g. desc='Omni 1.2 Flash' or 'Veo 3.1 - Lite')
        s_nodes = dump_ui_nodes(serial)
        model_dropdown = None
        for n in s_nodes:
            if not n.clickable:
                continue
            low = n.content_desc.strip().lower()
            if n.bounds[1] >= 1200 and any(k in low for k in ("omni", "veo")) and "\n" not in low:
                model_dropdown = n
                break

        if model_dropdown is not None and desired_model_low not in model_dropdown.content_desc.lower():
            LOGGER.info("📱 [ADB %s] Đổi model từ '%s' → '%s'...", serial, model_dropdown.content_desc, desired_model)
            _tap(serial, *model_dropdown.center)
            time.sleep(1.5)
            m_nodes = dump_ui_nodes(serial)
            model_option = next(
                (
                    n
                    for n in m_nodes
                    if n.clickable
                    and desired_model_low in n.content_desc.lower()
                    and ("\n" in n.content_desc or n.bounds[1] < 1375)
                ),
                None,
            )
            if model_option is not None:
                _tap(serial, *model_option.center)
                time.sleep(1.2)
            else:
                LOGGER.warning("⚠️ [ADB %s] Không thấy tùy chọn model '%s' trong menu.", serial, desired_model)

        nodes = dump_ui_nodes(serial)

    return nodes


def _download_from_video_player_native(serial: str, download_quality: str) -> None:
    """From the native video player screen, tap ⋮ -> Tải xuống -> pick quality -> Tải xuống."""
    w, h = get_screen_size(serial)

    # Tap More options (⋮) at top-right. When video is playing, uiautomator dump may be busy,
    # so we try UI node first and fall back to the verified top-right coordinates (w*0.883, h*0.082).
    nodes = dump_ui_nodes(serial, retries=1)
    if nodes:
        try:
            _check_ui_errors(nodes)
        except Exception:
            _run_adb(["shell", "input", "keyevent", "KEYCODE_BACK"], serial=serial, timeout=10.0)
            time.sleep(1.2)
            raise
    more_btn = _find_button_by_hints(nodes, _MORE_OPTIONS_HINTS, clickable_only=True) if nodes else None
    if more_btn is not None:
        _tap(serial, *more_btn.center)
    else:
        _tap(serial, int(w * 0.883), int(h * 0.082))
    time.sleep(1.8)

    menu_nodes = dump_ui_nodes(serial)
    dl_btn = _find_button_by_hints(menu_nodes, _DOWNLOAD_HINTS, clickable_only=True)
    if dl_btn is None:
        try:
            _check_ui_errors(menu_nodes)
        except Exception:
            _run_adb(["shell", "input", "keyevent", "KEYCODE_BACK"], serial=serial, timeout=10.0)
            time.sleep(1.2)
            raise
        save_adb_screenshot(serial, "no-download-menu")
        raise FlowAdbError("Không thấy nút 'Tải xuống' trong menu video trên app Flow.")
    LOGGER.info("📱 [ADB %s] Bấm '%s' trong menu video...", serial, dl_btn.content_desc)
    _tap(serial, *dl_btn.center)
    time.sleep(2.0)

    # Quality dialog: "Tải video xuống" -> 720p / 1080p / 4K -> confirm "Tải xuống"
    q_nodes = dump_ui_nodes(serial)
    raw_q = download_quality.strip().lower().rstrip("p")
    target_q = "4k" if raw_q == "4k" else f"{raw_q}p"
    q_option = next(
        (n for n in q_nodes if n.clickable and n.content_desc.lower().startswith(target_q)),
        None,
    )
    if q_option is None:
        q_option = next(
            (n for n in q_nodes if n.clickable and n.content_desc.lower().startswith("720p")),
            None,
        )
    if q_option is not None:
        LOGGER.info("📱 [ADB %s] Chọn chất lượng tải: %s", serial, q_option.content_desc.replace("\n", " "))
        _tap(serial, *q_option.center)
        time.sleep(0.8)

    confirm_dl = _find_button_by_hints(q_nodes, _DOWNLOAD_HINTS, clickable_only=True)
    if confirm_dl is not None:
        LOGGER.info("📱 [ADB %s] Xác nhận '%s'...", serial, confirm_dl.content_desc)
        _tap(serial, *confirm_dl.center)


def _wait_and_pull_new_mp4(
    serial: str,
    before_files: dict[str, int],
    local_output: Path,
    timeout_s: float = 90.0,
) -> Path:
    """Wait for a newly downloaded .mp4 on the phone to appear & stabilize, then pull to PC."""
    deadline = time.monotonic() + timeout_s
    candidate_sizes: dict[str, tuple[int, int]] = {}
    while time.monotonic() < deadline:
        time.sleep(3.0)
        current = _list_remote_mp4s(serial)
        new_paths = [p for p, sz in current.items() if p not in before_files and sz >= 10_000]
        if not new_paths:
            continue
        newest = max(new_paths, key=lambda p: current[p])
        cur_size = current[newest]
        prev_size, stable = candidate_sizes.get(newest, (-1, 0))
        stable = stable + 1 if cur_size == prev_size else 0
        candidate_sizes[newest] = (cur_size, stable)
        if stable >= 1:
            LOGGER.info(
                "📱 [ADB %s] Đã tải xong trên điện thoại: %s (%.2f MB) → đang kéo về PC...",
                serial,
                newest,
                cur_size / (1024 * 1024),
            )
            return _pull_file(serial, newest, local_output)
    save_adb_screenshot(serial, "download-pull-timeout")
    raise FlowAdbError(f"Đã bấm tải nhưng sau {int(timeout_s)}s chưa thấy file .mp4 mới trong Download trên {serial}.")


def _open_library_sheet_native(serial: str) -> list[UiNode] | None:
    """From the native Flow composer, tap 'Thêm nội dung nghe nhìn' -> 'Thư viện'."""
    nodes = dump_ui_nodes(serial)
    # If library sheet is already open, return it immediately
    if any("danh mục" in n.content_desc.lower() or "category" in n.content_desc.lower() for n in nodes):
        return nodes

    add_btn = next(
        (
            n
            for n in nodes
            if n.clickable
            and ("thêm nội dung nghe nhìn" in n.content_desc.lower() or "add media" in n.content_desc.lower())
        ),
        None,
    )
    if add_btn is None:
        return None
    # If soft keyboard is open (add_btn sits above y=1050), dismiss keyboard first so popup coords stay stable
    if add_btn.bounds[1] < 1050:
        _run_adb(["shell", "input", "keyevent", "KEYCODE_BACK"], serial=serial, timeout=10.0)
        time.sleep(0.8)
        nodes = dump_ui_nodes(serial)
        add_btn = next(
            (
                n
                for n in nodes
                if n.clickable
                and ("thêm nội dung nghe nhìn" in n.content_desc.lower() or "add media" in n.content_desc.lower())
            ),
            None,
        )
        if add_btn is None:
            return None

    _tap(serial, *add_btn.center)
    time.sleep(1.4)
    menu_nodes = dump_ui_nodes(serial)
    lib_opt = next(
        (n for n in menu_nodes if n.clickable and n.content_desc.strip().lower() in ("thư viện", "library")),
        None,
    )
    if lib_opt is None:
        _run_adb(["shell", "input", "keyevent", "KEYCODE_BACK"], serial=serial, timeout=10.0)
        time.sleep(0.6)
        return None
    _tap(serial, *lib_opt.center)
    time.sleep(2.0)
    return dump_ui_nodes(serial)


def _close_library_sheet_native(serial: str) -> None:
    """Close the Library sheet if still visible."""
    nodes = dump_ui_nodes(serial)
    if any("danh mục" in n.content_desc.lower() or "category" in n.content_desc.lower() for n in nodes):
        close_btns = [n for n in nodes if n.clickable and n.content_desc.strip().lower() in _CLOSE_HINTS]
        if close_btns:
            # Bottom-left Đóng closes the library sheet without exiting the composer
            bottom_close = max(close_btns, key=lambda n: n.bounds[1])
            _tap(serial, *bottom_close.center)
            time.sleep(1.0)


def _attach_character_native(serial: str, character_tag: str) -> bool:
    """Select a saved character (@male, @female, @khi, @baby...) from Library -> Nhân vật into the prompt."""
    query = (character_tag or "").strip().lstrip("@")
    if not query:
        return False

    lib_nodes = _open_library_sheet_native(serial)
    if not lib_nodes:
        LOGGER.warning("⚠️ [ADB %s] Không mở được Thư viện để chọn nhân vật %s.", serial, character_tag)
        return False

    # Switch category dropdown to Nhân vật / Characters
    cat_btn = next(
        (n for n in lib_nodes if "danh mục" in n.content_desc.lower() or "category" in n.content_desc.lower()),
        None,
    )
    if cat_btn is not None and "nhân vật" not in cat_btn.content_desc.lower() and "character" not in cat_btn.content_desc.lower():
        _tap(serial, *cat_btn.center)
        time.sleep(1.2)
        c_nodes = dump_ui_nodes(serial)
        char_opt = next(
            (n for n in c_nodes if "nhân vật" in n.content_desc.lower() or "character" in n.content_desc.lower()),
            None,
        )
        if char_opt is not None:
            _tap(serial, *char_opt.center)
            time.sleep(1.6)
            lib_nodes = dump_ui_nodes(serial)

    # Search by character name (e.g. 'male', 'female', 'khi', 'baby')
    # Search box is the wide bar (width >= 220, empty desc) next to 'Tải lên' — never match top-left 'Đóng'.
    search_box = next(
        (
            n
            for n in lib_nodes
            if 70 <= n.bounds[1] <= 210
            and (n.bounds[2] - n.bounds[0]) >= 220
            and not n.content_desc
            and (n.editable or n.clickable)
        ),
        None,
    )
    if search_box is not None:
        _tap(serial, *search_box.center)
        time.sleep(0.6)
        _enter_prompt_text(serial, query)
        time.sleep(1.5)
        lib_nodes = dump_ui_nodes(serial)

    # Pick the first matching character tile in the grid
    tiles = [
        n
        for n in lib_nodes
        if n.clickable
        and n.bounds[1] >= 280
        and (n.bounds[2] - n.bounds[0]) >= 170
        and (n.bounds[3] - n.bounds[1]) >= 170
        and not n.content_desc
    ]
    tiles.sort(key=lambda n: (n.bounds[1], n.bounds[0]))
    if not tiles:
        LOGGER.warning("⚠️ [ADB %s] Không thấy nhân vật '%s' trong Thư viện Flow.", serial, character_tag)
        _close_library_sheet_native(serial)
        return False

    LOGGER.info("👤 [ADB %s] Đang chọn nhân vật %s vào prompt...", serial, character_tag)
    _tap(serial, *tiles[0].center)
    time.sleep(2.0)
    _close_library_sheet_native(serial)
    return True


def _attach_product_image_native(serial: str, remote_filename: str) -> bool:
    """Attach a pushed product image (flow_ref_...) directly into the Flow prompt via '+' -> 'Hình ảnh'."""
    fname = (remote_filename or "").strip()
    if not fname:
        return False

    nodes = dump_ui_nodes(serial)
    add_btn = next(
        (
            n
            for n in nodes
            if n.clickable
            and ("thêm nội dung nghe nhìn" in n.content_desc.lower() or "add media" in n.content_desc.lower())
        ),
        None,
    )
    if add_btn is None:
        LOGGER.warning("⚠️ [ADB %s] Không thấy nút '+' để gắn ảnh sản phẩm %s.", serial, fname)
        return False

    # Dismiss keyboard first so the '+' popup menu coordinates never shift
    if add_btn.bounds[1] < 1050:
        _run_adb(["shell", "input", "keyevent", "KEYCODE_BACK"], serial=serial, timeout=10.0)
        time.sleep(0.9)
        nodes = dump_ui_nodes(serial)
        add_btn = next(
            (
                n
                for n in nodes
                if n.clickable
                and ("thêm nội dung nghe nhìn" in n.content_desc.lower() or "add media" in n.content_desc.lower())
            ),
            None,
        )
        if add_btn is None:
            return False

    _tap(serial, *add_btn.center)
    time.sleep(1.5)
    m_nodes = dump_ui_nodes(serial)
    img_opt = next(
        (
            n
            for n in m_nodes
            if n.clickable
            and not n.resource_id
            and n.content_desc.strip().lower() in ("hình ảnh", "images", "photos")
        ),
        None,
    )
    if img_opt is None:
        _run_adb(["shell", "input", "keyevent", "KEYCODE_BACK"], serial=serial, timeout=10.0)
        time.sleep(0.8)
        return False

    _tap(serial, *img_opt.center)
    time.sleep(2.5)
    p_nodes = dump_ui_nodes(serial)

    # Match the pushed filename in Android DocumentsUI (grid or list view), skipping preview_icon
    fname_low = fname.lower()
    target = next(
        (
            n
            for n in p_nodes
            if "preview_icon" not in n.resource_id.lower()
            and (fname_low in n.content_desc.lower() or fname_low in n.text.lower())
        ),
        None,
    )
    if target is None:
        LOGGER.warning("⚠️ [ADB %s] Không thấy ảnh '%s' trong bộ chọn tệp Android.", serial, fname)
        _run_adb(["shell", "input", "keyevent", "KEYCODE_BACK"], serial=serial, timeout=10.0)
        time.sleep(1.0)
        return False

    x1, y1, x2, y2 = target.bounds
    # Tap lower-left third to avoid hitting the top-right preview_icon in grid view
    tx = x1 + max(20, (x2 - x1) // 3)
    ty = y1 + max(20, (y2 - y1) * 2 // 3)
    LOGGER.info("🖼️ [ADB %s] Gắn ảnh sản phẩm '%s' vào prompt...", serial, fname)
    _finger_tap(serial, tx, ty)
    time.sleep(5.0)

    # If still in DocumentsUI for any reason, back out cleanly
    check_nodes = dump_ui_nodes(serial)
    if any("documentsui" in n.package.lower() for n in check_nodes):
        _run_adb(["shell", "input", "keyevent", "KEYCODE_BACK"], serial=serial, timeout=10.0)
        time.sleep(1.0)
    return True


def _attach_library_images_native(serial: str, count: int) -> int:
    """Attach the newest `count` uploaded product images from Flow's Library -> Hình ảnh (no re-upload)."""
    target_count = max(0, int(count))
    if target_count <= 0:
        return 0

    attached = 0
    for idx in range(target_count):
        lib_nodes = _open_library_sheet_native(serial)
        if not lib_nodes:
            LOGGER.warning("⚠️ [ADB %s] Không mở được Thư viện để lấy ảnh sản phẩm #%d.", serial, idx + 1)
            break

        # Switch category dropdown to Hình ảnh / Images so generated videos don't shift indices
        cat_btn = next(
            (n for n in lib_nodes if "danh mục" in n.content_desc.lower() or "category" in n.content_desc.lower()),
            None,
        )
        if cat_btn is not None:
            cat_desc_low = cat_btn.content_desc.lower()
            if "hình ảnh" not in cat_desc_low and "image" not in cat_desc_low:
                _tap(serial, *cat_btn.center)
                time.sleep(1.2)
                c_nodes = dump_ui_nodes(serial)
                img_cat = next(
                    (
                        n
                        for n in c_nodes
                        if ("hình ảnh" in n.content_desc.lower() or "image" in n.content_desc.lower())
                        and "hình đại diện" not in n.content_desc.lower()
                        and "avatar" not in n.content_desc.lower()
                    ),
                    None,
                )
                if img_cat is not None:
                    _tap(serial, *img_cat.center)
                    time.sleep(1.6)
                    lib_nodes = dump_ui_nodes(serial)

        tiles = [
            n
            for n in lib_nodes
            if n.clickable
            and n.bounds[1] >= 280
            and (n.bounds[2] - n.bounds[0]) >= 170
            and (n.bounds[3] - n.bounds[1]) >= 170
            and not n.content_desc
        ]
        tiles.sort(key=lambda n: (n.bounds[1], n.bounds[0]))
        if idx >= len(tiles):
            LOGGER.warning(
                "⚠️ [ADB %s] Chỉ thấy %d ảnh trong Thư viện -> Hình ảnh (cần ảnh #%d).",
                serial,
                len(tiles),
                idx + 1,
            )
            break

        LOGGER.info("🖼️ [ADB %s] Chọn ảnh sản phẩm #%d/%d từ Thư viện Flow...", serial, idx + 1, target_count)
        _tap(serial, *tiles[idx].center)
        time.sleep(1.8)
        attached += 1

    _close_library_sheet_native(serial)
    return attached


def _generate_one_scene_adb_sync(
    serial: str,
    package: str,
    project_url: str,
    prompt: str,
    local_output: Path,
    *,
    label: str,
    prompt_wait_s: int,
    render_timeout_s: float,
    download_quality: str,
    target_model: str,
    aspect_ratio: str,
    resolution: str,
    output_count: str,
    project_name_hint: str,
    character_tags: list[str] | None = None,
    product_image_names: list[str] | None = None,
    library_image_count: int = 0,
    uploaded_product_count_out: list[int] | None = None,
) -> Path:
    """Synchronous ADB workflow for one scene (run via asyncio.to_thread)."""
    before_files = _list_remote_mp4s(serial)
    wake_and_open_flow(serial, package, project_url)
    time.sleep(3.0)

    is_native = package != CHROME_PACKAGE
    before_top_tile_desc = ""
    error_baseline = (0, 0, 0)

    if is_native:
        grid_nodes = _ensure_in_project_native(serial, project_name_hint)
        before_tiles = _grid_tile_signatures(grid_nodes)
        before_top_tile_desc = before_tiles[0][0] if before_tiles else ""
        error_baseline = _count_ui_error_matches(grid_nodes)

        create_btn = _find_exact_desc(grid_nodes, _CREATE_BUTTON_EXACT, clickable_only=True)
        if create_btn is None:
            save_adb_screenshot(serial, f"no-create-btn-{label}")
            raise FlowAdbError(
                f"Không tìm thấy nút 'Tạo' trong dự án Google Flow trên {serial}. "
                "Hãy kiểm tra app Flow đã đăng nhập và có ít nhất 1 dự án."
            )
        LOGGER.info("📱 [ADB %s] Bấm 'Tạo' để mở trình tạo video cho %s...", serial, label)
        _tap(serial, *create_btn.center)
        time.sleep(2.0)

        nodes = _configure_video_composer_native(
            serial,
            target_model=target_model,
            aspect_ratio=aspect_ratio,
            resolution=resolution,
            output_count=output_count,
        )

        # Attach saved character(s) and product reference image(s) BEFORE pasting prompt
        for tag in dict.fromkeys(t.strip() for t in (character_tags or []) if t.strip()):
            if not tag.lower().startswith("@voice"):
                _attach_character_native(serial, tag)
        if library_image_count > 0:
            _attach_library_images_native(serial, library_image_count)
        else:
            uploaded_now = 0
            for img_name in dict.fromkeys(n.strip() for n in (product_image_names or []) if n.strip()):
                if _attach_product_image_native(serial, img_name):
                    uploaded_now += 1
            if uploaded_product_count_out is not None and uploaded_now > 0:
                uploaded_product_count_out.append(uploaded_now)
        if character_tags or product_image_names or library_image_count > 0:
            nodes = dump_ui_nodes(serial)
    else:
        wait_s = max(5, min(prompt_wait_s, 60)) if prompt_wait_s > 0 else 5
        LOGGER.info("📱 [ADB %s] Chờ %ds để Chrome tải Flow cho %s...", serial, wait_s, label)
        time.sleep(wait_s)
        nodes = dump_ui_nodes(serial)

    # Locate prompt box
    prompt_node: UiNode | None = _find_prompt_node(nodes)
    for attempt in range(4):
        if prompt_node is not None:
            break
        time.sleep(2.0)
        nodes = dump_ui_nodes(serial)
        prompt_node = _find_prompt_node(nodes)

    if prompt_node is None:
        save_adb_screenshot(serial, f"no-prompt-{label}")
        raise FlowAdbError(
            f"Không tìm thấy ô nhập prompt trên màn hình điện thoại ({serial}, app: {package})."
        )

    px, py = prompt_node.center
    LOGGER.info("📱 [ADB %s] Nhập prompt vào (%d, %d) cho %s...", serial, px, py, label)
    _tap(serial, px, py)
    time.sleep(1.0)
    _enter_prompt_text(serial, prompt)
    time.sleep(1.2)

    # Tap Generate / Submit button (the rightmost 'Tạo' button on the composer row)
    nodes = dump_ui_nodes(serial)
    submit_candidates = [
        n
        for n in nodes
        if n.content_desc.strip().lower() in _CREATE_BUTTON_EXACT
        or any(h in f"{n.text} {n.content_desc}".lower() for h in ("start generation", "generate", "tạo video"))
    ]
    if submit_candidates:
        submit_node = max(submit_candidates, key=lambda n: n.bounds[0])
        sx, sy = submit_node.center
        LOGGER.info("📱 [ADB %s] Bấm nút tạo video '%s' tại (%d, %d)...", serial, submit_node.label or "Tạo", sx, sy)
        _tap(serial, sx, sy)
    else:
        LOGGER.info("📱 [ADB %s] Không thấy nút Tạo; gửi phím ENTER...", serial)
        _run_adb(["shell", "input", "keyevent", "KEYCODE_ENTER"], serial=serial, timeout=10.0)

    time.sleep(3.0)

    # For native app: close composer if still open so we can monitor the project grid
    if is_native:
        post_nodes = dump_ui_nodes(serial)
        _check_ui_errors(post_nodes, baseline=error_baseline)
        if _find_by_resource_id(post_nodes, "creation_mode_video") is not None:
            close_btn = _find_exact_desc(post_nodes, _CLOSE_HINTS, clickable_only=True)
            if close_btn is not None:
                _tap(serial, *close_btn.center)
                time.sleep(2.0)

    # Monitor generation progress
    deadline = time.monotonic() + max(90.0, render_timeout_s)
    LOGGER.info(
        "📱 [ADB %s] Đang chờ Flow (%s) render xong video (tối đa %ds)...",
        serial,
        target_model,
        int(render_timeout_s),
    )

    while time.monotonic() < deadline:
        time.sleep(8.0)
        # Keep screen awake during long renders
        awake, locked = _screen_lock_state(serial)
        if not awake or locked:
            unlock_device(serial)

        # Check if an .mp4 already appeared (e.g. Chrome auto-download or manual tap)
        current_files = _list_remote_mp4s(serial)
        new_paths = [p for p, sz in current_files.items() if p not in before_files and sz >= 10_000]
        if new_paths:
            return _wait_and_pull_new_mp4(serial, before_files, local_output, timeout_s=30.0)

        nodes = dump_ui_nodes(serial)
        if not nodes:
            continue
        _check_ui_errors(nodes, baseline=error_baseline)

        if is_native:
            tiles = _grid_tile_signatures(nodes)
            if not tiles:
                continue
            top_desc, top_node = tiles[0]
            top_low = top_desc.lower()
            if any(m in top_low for m in _IN_PROGRESS_MARKERS):
                LOGGER.debug("ADB %s: video đang render (%s)...", serial, top_desc)
                continue
            # A new tile appeared at top-left: verify it did not fail before trying to download!
            if top_desc != before_top_tile_desc:
                from core.flow_runner import FlowGenerationFailedError, FlowPolicyViolationError

                if any(m in top_low for m in _POLICY_MARKERS):
                    raise FlowPolicyViolationError(f"Flow Android từ chối prompt: {top_desc}")
                if any(m in top_low for m in _FAILED_MARKERS):
                    raise FlowGenerationFailedError(f"Flow Android tạo video thất bại: {top_desc}")
                LOGGER.info("📱 [ADB %s] Video mới đã render xong: '%s' → mở để tải xuống...", serial, top_desc)
                _tap(serial, *top_node.center)
                time.sleep(3.0)
                _download_from_video_player_native(serial, download_quality)
                pull_timeout = 180.0 if download_quality.strip().lower().rstrip("p") in {"1080", "4k"} else 90.0
                return _wait_and_pull_new_mp4(serial, before_files, local_output, timeout_s=pull_timeout)
        else:
            dl_node = _find_button_by_hints(nodes, _DOWNLOAD_HINTS, clickable_only=True)
            if dl_node is not None:
                _tap(serial, *dl_node.center)
                return _wait_and_pull_new_mp4(serial, before_files, local_output, timeout_s=90.0)

    save_adb_screenshot(serial, f"timeout-{label}")
    raise FlowAdbError(
        f"Quá thời gian chờ ({int(render_timeout_s)}s) mà chưa tải được video từ điện thoại {serial} cho {label}."
    )


async def generate_video_clips_adb(
    item_id: str,
    idea: dict[str, Any],
    *,
    existing_clips: dict[int, Path] | None = None,
    account_runs: list[dict[str, Any]] | None = None,
) -> list[Path]:
    """Generate missing scene clips via Android ADB Flow automation."""
    from core.flow_runner import (
        FlowGenerationFailedError,
        FlowPolicyViolationError,
        _account_failure,
        _combined_video_prompt,
        _dedupe_clip_files,
        _generation_mode_for_idea,
        _last_scene_failures,
        _safe_filename,
        _scene_character_tags,
        _scene_failures_for_missing,
        _scene_video_prompt,
        simple_agent_prompt,
    )
    from core.gemini.idea_generator import format_flow_agent_prompt, rewrite_policy_safe_prompt

    ensure_storage()
    preferred_serial = flow_ui.flow_setting("FLOW_ADB_DEVICE")
    configured_pkg = flow_ui.flow_setting("FLOW_ADB_PACKAGE")
    is_showcase = showcase.is_showcase_idea(idea)
    project_name_hint = (
        showcase.showcase_adb_project()
        if is_showcase
        else (os.getenv("FLOW_ADB_PROJECT_NAME") or "").strip()
    )

    device = await asyncio.to_thread(resolve_adb_device, preferred_serial)
    package = await asyncio.to_thread(resolve_adb_package, device.serial, configured_pkg)

    pushed_product_names: list[str] = []
    if is_showcase:
        product_imgs = [str(p) for p in (idea.get("product_images") or []) if p]
        if product_imgs:
            pushed_paths = await asyncio.to_thread(_push_product_images_to_device, device.serial, product_imgs)
            try:
                max_attach = max(1, int(os.getenv("FLOW_ADB_MAX_PRODUCT_IMAGES", "2")))
            except ValueError:
                max_attach = 2
            pushed_product_names = [Path(r).name for r in pushed_paths][-max_attach:]

    if kids.is_kids_idea(idea):
        project_url = (os.getenv("FLOW_KIDS_PROJECT_URL") or os.getenv("FLOW_PROJECT_URL") or "").strip()
    elif is_showcase:
        project_url = showcase.showcase_project_url()
    else:
        project_url = (os.getenv("FLOW_PROJECT_URL") or "").strip()

    flow_settings = flow_ui.flow_settings()
    # Always default to Veo 3.1 - Lite on ADB unless user explicitly overrides FLOW_ADB_MODEL
    target_model = (os.getenv("FLOW_ADB_MODEL") or DEFAULT_ADB_MODEL).strip() or DEFAULT_ADB_MODEL
    mode = _generation_mode_for_idea(idea, flow_settings.mode)
    scenes = [scene for scene in idea.get("scenes", []) if isinstance(scene, dict)]
    total_scenes = len(scenes) if (mode != "combined" and scenes) else 1
    base_name = _safe_filename(idea["title"], item_id)
    render_timeout_s = max(90.0, int(get_setting("FLOW_RENDER_TIMEOUT_MS", "900000")) / 1000.0)
    try:
        prompt_wait_s = max(0, int(flow_ui.flow_setting("FLOW_PROMPT_WAIT")))
    except ValueError:
        prompt_wait_s = 15
    try:
        max_policy_rewrites = max(0, int(get_setting("FLOW_POLICY_REWRITE_RETRIES", "2")))
    except (KeyError, ValueError):
        max_policy_rewrites = 2

    completed_scene_clips: dict[int, Path] = dict(existing_clips or {})
    missing_scene_nums = [
        s_num for s_num in range(1, total_scenes + 1) if s_num not in completed_scene_clips
    ]
    if not missing_scene_nums:
        return _dedupe_clip_files([completed_scene_clips[k] for k in sorted(completed_scene_clips)])

    run_record: dict[str, Any] = {
        "profile": f"adb:{device.serial}",
        "email": f"{device.model or device.serial} ({package} · {target_model})",
        "requested": list(missing_scene_nums),
        "done": [],
        "kind": "",
        "error": "",
    }
    if account_runs is not None:
        account_runs.append(run_record)

    LOGGER.info(
        "📱 Chạy Google Flow qua Android ADB: thiết bị %s (%s), app=%s, model=%s, các cảnh=%s",
        device.serial,
        device.model or "Android",
        package,
        target_model,
        missing_scene_nums,
    )

    try:
        flow_library_product_count = 0
        for s_num in missing_scene_nums:
            scene_characters: list[str] = []
            if mode == "combined" or not scenes:
                prompt = _combined_video_prompt(idea)
                label = f"video cho '{idea.get('title', item_id)}'"
                filename = base_name + ".mp4"
                if is_showcase and idea.get("character_tag"):
                    scene_characters = [str(idea["character_tag"]).strip()]
            elif mode == "agent":
                sub_idea = dict(idea)
                sub_scene = dict(scenes[s_num - 1])
                sub_scene["_original_scene_number"] = s_num
                sub_idea["scenes"] = [sub_scene]
                prompt = (
                    simple_agent_prompt(idea, [s_num])
                    if str(idea.get("agent_prompt") or "").strip()
                    else format_flow_agent_prompt(sub_idea)
                )
                label = f"Scene {s_num}/{len(scenes)} (ADB) của '{idea.get('title', item_id)}'"
                filename = f"{base_name}-scene{s_num}.mp4"
                scene_characters = _scene_character_tags(sub_scene)
            else:
                scene = scenes[s_num - 1]
                prompt = _scene_video_prompt(idea, scene)
                label = f"Scene {s_num}/{len(scenes)} ({scene.get('duration', '')}) của '{idea.get('title', item_id)}'"
                filename = f"{base_name}-scene{s_num}.mp4"
                scene_characters = _scene_character_tags(scene)
            if is_showcase and not scene_characters and idea.get("character_tag"):
                scene_characters = [str(idea["character_tag"]).strip()]

            current_prompt = prompt
            clip: Path | None = None
            for rewrite_attempt in range(max_policy_rewrites + 1):
                uploaded_tracker: list[int] = []
                use_library_count = flow_library_product_count if flow_library_product_count > 0 else 0
                use_upload_names = [] if use_library_count > 0 else pushed_product_names
                try:
                    clip = await asyncio.to_thread(
                        _generate_one_scene_adb_sync,
                        device.serial,
                        package,
                        project_url,
                        current_prompt,
                        DOWNLOADS_DIR / filename,
                        label=label,
                        prompt_wait_s=prompt_wait_s,
                        render_timeout_s=render_timeout_s,
                        download_quality=flow_settings.download_quality,
                        target_model=target_model,
                        aspect_ratio=flow_settings.aspect_ratio,
                        resolution=flow_settings.resolution,
                        output_count=flow_settings.output_count,
                        project_name_hint=project_name_hint,
                        character_tags=scene_characters,
                        product_image_names=use_upload_names,
                        library_image_count=use_library_count,
                        uploaded_product_count_out=uploaded_tracker,
                    )
                    if uploaded_tracker:
                        flow_library_product_count = max(flow_library_product_count, uploaded_tracker[-1])
                    break
                except (FlowPolicyViolationError, FlowGenerationFailedError) as gen_exc:
                    if uploaded_tracker:
                        flow_library_product_count = max(flow_library_product_count, uploaded_tracker[-1])
                    if rewrite_attempt >= max_policy_rewrites:
                        raise
                    LOGGER.warning(
                        "⚠️ [ADB %s] %s gặp lỗi tạo video (%s). Sửa lại prompt sạch & ngắn gọn hơn rồi thử lại (lần %d/%d)...",
                        device.serial,
                        label,
                        str(gen_exc).splitlines()[0][:120],
                        rewrite_attempt + 1,
                        max_policy_rewrites,
                    )
                    current_prompt = await asyncio.to_thread(
                        rewrite_policy_safe_prompt, current_prompt, rewrite_attempt + 1
                    )
            assert clip is not None
            completed_scene_clips[s_num] = clip
            LOGGER.info("✓ [ADB %s] Đã tải xong %s: %s", device.serial, label, clip.name)
    except Exception as exc:  # noqa: BLE001
        run_record["kind"], run_record["error"] = _account_failure(exc)
        if not completed_scene_clips:
            raise
    finally:
        run_record["done"] = [n for n in missing_scene_nums if n in completed_scene_clips]
        if pushed_product_names:
            try:
                await asyncio.to_thread(_cleanup_product_images_on_device, device.serial)
            except Exception as clean_exc:  # noqa: BLE001
                LOGGER.debug("Không dọn được ảnh tạm trên điện thoại %s: %s", device.serial, clean_exc)

    ordered_clips = [completed_scene_clips[k] for k in sorted(completed_scene_clips)]
    _last_scene_failures[item_id] = (
        _scene_failures_for_missing(scenes, set(completed_scene_clips))
        if (mode != "combined" and scenes)
        else []
    )
    return _dedupe_clip_files(ordered_clips)


# ---------------------------------------------------------------------------
# CLI quick-check: python -m core.flow_adb [--unlock] [--open]
# ---------------------------------------------------------------------------


def _main() -> None:
    import argparse

    parser = argparse.ArgumentParser(description="Kiểm tra kết nối Android ADB, mở khóa và mở app Google Flow.")
    parser.add_argument("--device", default="", help="Serial thiết bị ADB (mặc định: theo cấu hình / tự động)")
    parser.add_argument("--package", default="", help="Package app Flow (mặc định: theo cấu hình / auto)")
    parser.add_argument("--pin", default="", help="PIN mở khóa màn hình (mặc định: FLOW_ADB_PIN)")
    parser.add_argument("--unlock", action="store_true", help="Mở khóa điện thoại bằng PIN")
    parser.add_argument("--open", action="store_true", help="Mở khóa và mở thử app Google Flow trên điện thoại")
    args = parser.parse_args()

    devices = list_adb_devices()
    print(f"ADB devices ({len(devices)}):")
    for dev in devices:
        print(" -", dev.display_label)

    if not devices:
        return
    try:
        dev = resolve_adb_device(args.device or flow_ui.flow_setting("FLOW_ADB_DEVICE"))
        detected = detect_flow_packages(dev.serial)
        pkg = resolve_adb_package(dev.serial, args.package or flow_ui.flow_setting("FLOW_ADB_PACKAGE"))
        print(f"Selected device : {dev.serial} ({dev.model or 'Android'})")
        print(f"Detected Flow   : {detected or '(chưa cài app riêng, dùng Chrome)'}")
        print(f"Resolved package: {pkg}")
        if args.unlock or args.open:
            unlock_device(dev.serial, pin=args.pin)
            print("Unlocked device : OK")
        if args.open:
            url = (os.getenv("FLOW_PROJECT_URL") or "").strip() or DEFAULT_FLOW_URL
            wake_and_open_flow(dev.serial, pkg, url)
            print(f"Opened {pkg}")
    except FlowAdbError as exc:
        print(f"ERROR: {exc}")


if __name__ == "__main__":
    _main()
