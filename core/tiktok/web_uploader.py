"""Post a video to TikTok through TikTok Studio in a real Chrome window (no API needed).

TikTok's Content Posting API needs an audited app, so videos go out the way a person posts them:
https://www.tiktok.com/tiktokstudio/upload in Chrome, with a profile you logged into ONCE by hand:

    .venv\\Scripts\\python scripts\\tiktok_login.py      (log in, then close the window)
    .venv\\Scripts\\python scripts\\tiktok_post.py video.mp4 --dry-run   (check without posting)

Profile: storage/tiktok_profile (TIKTOK_PROFILE_DIR). TIKTOK_HEADLESS=false by default (TikTok
Studio's uploader is unreliable without a window). Only one upload runs at a time (file lock).

Never pushes through a check: when TikTok asks to log in again or shows a captcha / verification,
the upload stops at once (screenshot in storage/tiktok_debug) and the error says what to do —
there is no automatic retry.
"""
from __future__ import annotations

import logging
import os
import re
import time
from datetime import datetime
from pathlib import Path
from typing import Any

from filelock import FileLock, Timeout

from core.config import STORAGE_DIR

LOGGER = logging.getLogger("short_video_distributor.tiktok_web")
UPLOAD_URL = "https://www.tiktok.com/tiktokstudio/upload?from=webapp"
LOGIN_URL = "https://www.tiktok.com/login"
DEBUG_DIR = STORAGE_DIR / "tiktok_debug"
CAPTION_LIMIT = 2200
UPLOAD_TIMEOUT_S = 15 * 60
POST_TIMEOUT_S = 4 * 60
LOGIN_SCRIPT = r".venv\Scripts\python scripts\tiktok_login.py"

FILE_INPUT = 'input[type="file"]'
CAPTION_EDITORS = (
    '[data-e2e="caption_container"] [contenteditable="true"]',
    '.caption-editor [contenteditable="true"]',
    'div.public-DraftEditor-content[contenteditable="true"]',
    '[contenteditable="true"][role="combobox"]',
    '[contenteditable="true"][role="textbox"]',
    'div[contenteditable="true"]',
)
POST_BUTTONS = (
    'button[data-e2e="post_video_button"]',
    '[data-e2e="post_video_button"]',
    'button:text-is("Post")',  # exact text: not "Posts" in the side menu
    'button:text-is("Đăng")',
    '[role="button"]:text-is("Post")',
    '[role="button"]:text-is("Đăng")',
)
DISMISS_POPUP_BUTTONS = (
    'button:text-is("Got it")',
    'button:text-is("Đã hiểu")',
    '[role="button"]:text-is("Got it")',
    '[role="button"]:text-is("Đã hiểu")',
    'button:text-is("Skip")',
    'button:text-is("Bỏ qua")',
    'button:text-is("Not now")',
    'button:text-is("Để sau")',
    'button:text-is("Maybe later")',
    'button:text-is("No thanks")',
    'button:text-is("Không, cảm ơn")',
    '[class*="react-joyride"] button[data-action="primary"]',
    '[class*="react-joyride"] button[data-action="close"]',
    'text="Got it"',
    'text="Đã hiểu"',
)
CAPTCHA_SELECTORS = (
    "#captcha-verify-container",
    "#captcha_container",
    '[class*="captcha_verify"]',
    'iframe[src*="captcha"]',
)
UPLOADING_RE = re.compile(r"\b(Uploading|Đang tải lên)\b", re.I)
UPLOAD_FAILED_RE = re.compile(
    r"(Couldn.t upload|Upload failed|Không thể tải lên|Tải lên không thành công|Video không được hỗ trợ)", re.I
)
VERIFY_RE = re.compile(r"(Verify to continue|Xác minh để tiếp tục|Drag the slider|Kéo thanh trượt)", re.I)
POSTED_RE = re.compile(
    r"(Your video (has been|is being) (uploaded|posted)|Video (của bạn )?(đã|đang) được (đăng|tải lên)"
    r"|Manage your posts|Quản lý bài đăng)",
    re.I,
)
POST_NOW_BUTTONS = (
    'button:text-is("Post now")',
    'button:text-is("Đăng ngay")',
    '[role="button"]:text-is("Post now")',
    '[role="button"]:text-is("Đăng ngay")',
    'button:has-text("Post now")',
    'button:has-text("Đăng ngay")',
    '[role="dialog"] >> text="Post now"',
    '[role="dialog"] >> text="Đăng ngay"',
    'text="Post now"',
    'text="Đăng ngay"',
    'button:text-is("Continue to post")',
    'button:text-is("Tiếp tục đăng")',
)
CHROME_ARGS = (
    "--start-maximized",
    "--disable-blink-features=AutomationControlled",
    "--no-first-run",
    "--no-default-browser-check",
)


class TikTokUploadError(RuntimeError):
    """The video was not posted (publish_to_social reports it as a failed TikTok upload)."""


class TikTokLoginRequired(TikTokUploadError):
    pass


class TikTokVerificationRequired(TikTokUploadError):
    pass


def profile_dir() -> Path:
    configured = (os.getenv("TIKTOK_PROFILE_DIR") or "").strip().strip('"')
    return Path(configured) if configured else STORAGE_DIR / "tiktok_profile"


def profile_name() -> str:
    return (os.getenv("TIKTOK_PROFILE_NAME") or "Default").strip().strip('"') or "Default"


def headless() -> bool:
    return (os.getenv("TIKTOK_HEADLESS") or "false").strip().lower() in {"1", "true", "yes"}


def build_caption(description: str, title: str = "") -> str:
    """TikTok has no title field: the caption (with its #hashtags) is the whole text."""
    text = (description or "").strip() or (title or "").strip()
    return text[:CAPTION_LIMIT]


def split_hashtags(caption: str) -> tuple[str, list[str]]:
    """'Khỉ lừa chú 😂 #haihuoc #khi' → ('Khỉ lừa chú 😂', ['#haihuoc', '#khi']) — only the trailing tags."""
    words = caption.rstrip().split(" ")
    tags: list[str] = []
    while words and re.fullmatch(r"#[^\s#]+", words[-1].strip()):
        tags.insert(0, words.pop().strip())
    return " ".join(words).rstrip(), tags


def launch(playwright: Any, *, force_window: bool = False) -> Any:
    """Persistent real Chrome window on the TikTok profile (Chromium fallback if Chrome missing)."""
    options: dict[str, Any] = {
        "user_data_dir": str(profile_dir()),
        "headless": False if force_window else headless(),
        "chromium_sandbox": True,
        "ignore_default_args": ["--enable-automation", "--no-sandbox"],
        "args": [*CHROME_ARGS, f"--profile-directory={profile_name()}"],
        "no_viewport": True,
    }
    try:
        return playwright.chromium.launch_persistent_context(channel="chrome", **options)
    except Exception:  # noqa: BLE001 — Chrome missing: bundled Chromium
        return playwright.chromium.launch_persistent_context(**options)


# ---------------------------------------------------------------- page helpers

def _snapshot(page: Any, label: str) -> str:
    """Screenshot for the error message ('' when even that fails)."""
    try:
        DEBUG_DIR.mkdir(parents=True, exist_ok=True)
        path = DEBUG_DIR / f"{datetime.now():%Y%m%d-%H%M%S}-{label}.png"
        page.screenshot(path=str(path), full_page=True)
        return str(path)
    except Exception:  # noqa: BLE001
        return ""


def _body_text(page: Any) -> str:
    try:
        return page.inner_text("body", timeout=3000)
    except Exception:  # noqa: BLE001
        return ""


def _first_visible(page: Any, selectors: tuple[str, ...]) -> Any | None:
    for selector in selectors:
        try:
            locator = page.locator(selector)
            for index in range(min(locator.count(), 5)):
                item = locator.nth(index)
                if item.is_visible():
                    return item
        except Exception:  # noqa: BLE001
            continue
    return None


def _stop_if_blocked(page: Any, step: str) -> None:
    """Login wall or captcha / verification → stop now (never try to get past it)."""
    url = str(page.url or "")
    if "/login" in url:
        shot = _snapshot(page, "login")
        raise TikTokLoginRequired(
            f"TikTok đòi đăng nhập lại ({step}). Trên máy chạy bot, mở: {LOGIN_SCRIPT}, đăng nhập rồi đóng cửa sổ."
            + (f" Ảnh: {shot}" if shot else "")
        )
    if _first_visible(page, CAPTCHA_SELECTORS) is not None or VERIFY_RE.search(_body_text(page)):
        shot = _snapshot(page, "verify")
        raise TikTokVerificationRequired(
            f"TikTok yêu cầu xác minh / captcha ({step}) nên đã DỪNG, chưa đăng. Mở TikTok trên máy chạy bot "
            f"(bằng {LOGIN_SCRIPT}) để tự xác minh, rồi đăng lại." + (f" Ảnh: {shot}" if shot else "")
        )


def _dismiss_overlays(page: Any, *, max_rounds: int = 3) -> int:
    """Dismiss TikTok Studio tour/feature popups (e.g. 'New editing features added' -> 'Got it')
    that cover the form and intercept clicks. Never touches captcha/verification modals."""
    dismissed = 0
    for _ in range(max_rounds):
        btn = _first_visible(page, DISMISS_POPUP_BUTTONS)
        if btn is None:
            break
        try:
            btn.click()
            dismissed += 1
            LOGGER.info("TikTok: đã đóng popup hướng dẫn trên TikTok Studio.")
            page.wait_for_timeout(400)
        except Exception:  # noqa: BLE001
            break
    return dismissed


def _post_button_ready(page: Any) -> Any | None:
    button = _first_visible(page, POST_BUTTONS)
    if button is None:
        return None
    try:
        if button.is_disabled():
            return None
        if (button.get_attribute("aria-disabled") or "").lower() == "true":
            return None
        if (button.get_attribute("data-disabled") or "").lower() == "true":
            return None
    except Exception:  # noqa: BLE001
        return None
    return button


def _wait_until_uploaded(page: Any, timeout_s: float) -> Any:
    """Poll until the file finished uploading and the Post button is enabled; returns the button."""
    deadline = time.monotonic() + timeout_s
    while time.monotonic() < deadline:
        _stop_if_blocked(page, "khi tải video lên")
        text = _body_text(page)
        if UPLOAD_FAILED_RE.search(text):
            shot = _snapshot(page, "upload-failed")
            raise TikTokUploadError("TikTok báo tải video lên thất bại." + (f" Ảnh: {shot}" if shot else ""))
        button = _post_button_ready(page)
        if button is not None and not UPLOADING_RE.search(text):
            return button
        page.wait_for_timeout(2000)
    shot = _snapshot(page, "upload-timeout")
    raise TikTokUploadError(
        f"Quá {timeout_s / 60:.0f} phút mà TikTok chưa xử lý xong video." + (f" Ảnh: {shot}" if shot else "")
    )


def _fill_caption(page: Any, caption: str) -> None:
    _dismiss_overlays(page)
    editor = None
    deadline = time.monotonic() + 60
    while editor is None and time.monotonic() < deadline:
        editor = _first_visible(page, CAPTION_EDITORS)
        if editor is None:
            page.wait_for_timeout(1000)
    if editor is None:
        shot = _snapshot(page, "no-caption-box")
        raise TikTokUploadError("Không thấy ô caption trên TikTok Studio." + (f" Ảnh: {shot}" if shot else ""))
    body, tags = split_hashtags(caption)
    try:
        editor.scroll_into_view_if_needed()
    except Exception:  # noqa: BLE001
        pass
    try:
        editor.click()
    except Exception:  # noqa: BLE001 — overlay may have appeared right before click
        _dismiss_overlays(page)
        try:
            page.keyboard.press("Escape")
            page.wait_for_timeout(300)
        except Exception:  # noqa: BLE001
            pass
        editor.click()
    page.keyboard.press("Control+A")
    page.keyboard.press("Backspace")  # TikTok pre-fills the file name
    if body:
        page.keyboard.insert_text(body)
    for tag in tags:
        # Typed (not pasted) so the editor keeps the space and turns it into a hashtag; the pause
        # lets its suggestion list open, and Space closes it without picking another tag.
        page.keyboard.type(" ", delay=20)
        page.keyboard.type(tag, delay=40)
        page.wait_for_timeout(800)
        page.keyboard.press("Space")
    page.wait_for_timeout(500)


def _wait_until_posted(page: Any, timeout_s: float) -> None:
    deadline = time.monotonic() + timeout_s
    while time.monotonic() < deadline:
        _stop_if_blocked(page, "sau khi bấm Đăng")
        # "Continue to post?" (content check still running) → post now.
        post_now = _first_visible(page, POST_NOW_BUTTONS)
        if post_now is not None:
            try:
                post_now.click()
                LOGGER.info("TikTok: đã bấm 'Post now / Đăng ngay' trên hộp thoại xác nhận.")
                page.wait_for_timeout(1500)
            except Exception:  # noqa: BLE001 — modal may be animating; retry next poll
                pass
        url = str(page.url or "")
        if "/tiktokstudio/content" in url or "/tiktokstudio/upload" not in url:
            return
        if POSTED_RE.search(_body_text(page)) and _first_visible(page, POST_BUTTONS) is None:
            return
        page.wait_for_timeout(2000)
    shot = _snapshot(page, "post-timeout")
    raise TikTokUploadError(
        "Đã bấm Đăng nhưng không thấy TikTok xác nhận — kiểm tra trên app trước khi đăng lại "
        "(tránh đăng trùng)." + (f" Ảnh: {shot}" if shot else "")
    )


# ---------------------------------------------------------------- entry point

def upload_video(video_path: str | Path, caption: str, *, dry_run: bool = False) -> dict[str, Any]:
    """Post `video_path` with `caption` (hashtags at the end). dry_run: stop before pressing Đăng.

    Returns {"success": True, "id": None, "url": "<profile videos page>", "message"}; raises
    TikTokUploadError (or a subclass) when it was not posted."""
    video = Path(video_path)
    if not video.is_file():
        raise TikTokUploadError(f"Không thấy file video: {video}")
    if not profile_dir().is_dir():
        raise TikTokLoginRequired(
            f"Chưa đăng nhập TikTok cho bot. Trên máy chạy bot, mở: {LOGIN_SCRIPT}, đăng nhập rồi đóng cửa sổ."
        )
    from playwright.sync_api import Error as PlaywrightError
    from playwright.sync_api import sync_playwright

    lock = FileLock(str(profile_dir()) + ".lock", timeout=30 * 60)
    try:
        lock.acquire()
    except Timeout as exc:
        raise TikTokUploadError("Một lượt đăng TikTok khác chạy quá 30 phút chưa xong.") from exc
    try:
        with sync_playwright() as playwright:
            context = launch(playwright)
            try:
                page = context.pages[0] if context.pages else context.new_page()
                try:
                    page.bring_to_front()
                except Exception:  # noqa: BLE001
                    pass
                page.goto(UPLOAD_URL, wait_until="domcontentloaded", timeout=90_000)
                page.wait_for_timeout(3000)
                _stop_if_blocked(page, "mở trang tải lên")
                _dismiss_overlays(page)
                file_input = page.locator(FILE_INPUT).first
                file_input.wait_for(state="attached", timeout=60_000)
                file_input.set_input_files(str(video))
                LOGGER.info("TikTok: đang tải %s lên…", video.name)
                button = _wait_until_uploaded(page, UPLOAD_TIMEOUT_S)
                _dismiss_overlays(page)
                _fill_caption(page, build_caption(caption))
                if dry_run:
                    shot = _snapshot(page, "dry-run")
                    return {"success": True, "dry_run": True, "id": None, "url": None,
                            "message": f"Chạy thử: đã tải lên và điền caption, CHƯA bấm Đăng. Ảnh: {shot}"}
                _dismiss_overlays(page)
                button = _post_button_ready(page) or button
                button.scroll_into_view_if_needed()
                try:
                    button.click()
                except Exception:  # noqa: BLE001 — popup appeared right before clicking Post
                    _dismiss_overlays(page)
                    button = _post_button_ready(page) or button
                    button.scroll_into_view_if_needed()
                    button.click()
                _wait_until_posted(page, POST_TIMEOUT_S)
                LOGGER.info("TikTok: đã đăng %s.", video.name)
                return {"success": True, "id": None, "url": "https://www.tiktok.com/tiktokstudio/content",
                        "message": "Đã đăng lên TikTok (xem trong TikTok Studio → Bài đăng)."}
            except TikTokUploadError:
                raise
            except PlaywrightError as exc:
                shot = _snapshot(page, "error") if "page" in locals() else ""
                raise TikTokUploadError(
                    f"Lỗi trình duyệt khi đăng TikTok: {str(exc).splitlines()[0][:300]}"
                    + (f" Ảnh: {shot}" if shot else "")
                ) from exc
            finally:
                try:
                    context.close()
                except Exception:  # noqa: BLE001
                    pass
    finally:
        lock.release()
