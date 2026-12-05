"""Upload Facebook Reels via Playwright (persistent Chrome profile or saved storage_state).

Usage:
  1. Run ``python scripts/save_facebook_auth.py`` once to log in to Facebook (and switch to your
     Page if posting to a Fanpage). This saves ``storage/facebook_profile/`` and
     ``storage/facebook_auth.json``.
  2. ``core.social_uploader._facebook_upload`` calls ``upload_facebook_reel_playwright`` by default
     (unless ``FB_UPLOAD_METHOD=api`` is set).
"""
from __future__ import annotations

import logging
import os
import re
import time
from pathlib import Path
from typing import Any

from core.config import STORAGE_DIR, get_setting, setting_path

LOGGER = logging.getLogger("short_video_distributor.facebook_uploader")

DEFAULT_FB_PROFILE_DIR = STORAGE_DIR / "facebook_profile"
DEFAULT_FB_AUTH_FILE = STORAGE_DIR / "facebook_auth.json"
DEFAULT_FB_REELS_URL = "https://www.facebook.com/reels/create"

_LOGIN_URL_HINTS = ("/login", "checkpoint", "/recover", "facebook.com/r.php")
_NEXT_BUTTON_RE = re.compile(r"^\s*(?:Tiếp|Tiếp tục|Next)\s*$", re.IGNORECASE)
_PUBLISH_BUTTON_RE = re.compile(
    r"^\s*(?:Đăng|Chia sẻ|Chia sẻ ngay|Xuất bản|Publish|Share|Share now|Post)\s*$",
    re.IGNORECASE,
)
_CAPTION_SELECTORS = (
    'div[role="textbox"][contenteditable="true"]:visible',
    'div[contenteditable="true"][aria-label*="Mô tả"]:visible',
    'div[contenteditable="true"][aria-label*="Describe"]:visible',
    'div[contenteditable="true"][aria-label*="caption" i]:visible',
    'div[contenteditable="true"][aria-placeholder*="Mô tả"]:visible',
    'div[contenteditable="true"][aria-placeholder*="Describe"]:visible',
    'textarea[placeholder*="Mô tả"]:visible',
    'textarea[placeholder*="Describe"]:visible',
    '[contenteditable="true"]:visible',
)


class FacebookAuthError(RuntimeError):
    """Raised when the Playwright Facebook session is missing or expired."""


def facebook_profile_dir() -> Path:
    raw = os.getenv("FB_PLAYWRIGHT_PROFILE_DIR", "").strip()
    if not raw:
        try:
            raw = get_setting("FB_PLAYWRIGHT_PROFILE_DIR", "").strip()
        except Exception:
            raw = ""
    return setting_path("FB_PLAYWRIGHT_PROFILE_DIR", str(DEFAULT_FB_PROFILE_DIR)) if raw else DEFAULT_FB_PROFILE_DIR


def facebook_auth_file() -> Path:
    raw = os.getenv("FB_AUTH_FILE", "").strip()
    if not raw:
        try:
            raw = get_setting("FB_AUTH_FILE", "").strip()
        except Exception:
            raw = ""
    return setting_path("FB_AUTH_FILE", str(DEFAULT_FB_AUTH_FILE)) if raw else DEFAULT_FB_AUTH_FILE


def facebook_playwright_ready() -> bool:
    """True when a saved Facebook Playwright profile or auth.json exists on disk."""
    prof = facebook_profile_dir()
    auth = facebook_auth_file()
    return auth.is_file() or (prof.is_dir() and any(prof.iterdir()))


def _fb_headless() -> bool:
    raw = os.getenv("FB_PLAYWRIGHT_HEADLESS", "").strip()
    if not raw:
        try:
            raw = get_setting("FB_PLAYWRIGHT_HEADLESS", "false").strip()
        except Exception:
            raw = "false"
    return raw.lower() in {"1", "true", "yes", "on"}


def _fb_reels_url() -> str:
    raw = os.getenv("FB_REELS_CREATE_URL", "").strip()
    if not raw:
        try:
            raw = get_setting("FB_REELS_CREATE_URL", DEFAULT_FB_REELS_URL).strip()
        except Exception:
            raw = DEFAULT_FB_REELS_URL
    return raw or DEFAULT_FB_REELS_URL


def _fb_timeout_seconds() -> int:
    raw = os.getenv("FB_UPLOAD_TIMEOUT_SECONDS", "").strip()
    if not raw:
        try:
            raw = get_setting("FB_UPLOAD_TIMEOUT_SECONDS", "180").strip()
        except Exception:
            raw = "180"
    try:
        return max(30, int(raw))
    except ValueError:
        return 180


def _is_login_url(url: str) -> bool:
    lowered = (url or "").lower()
    return any(hint in lowered for hint in _LOGIN_URL_HINTS)


def _format_caption(title: str, description: str) -> str:
    clean_title = (title or "").strip()
    clean_desc = (description or "").strip()
    if clean_title and clean_desc and clean_title != clean_desc and not clean_desc.startswith(clean_title):
        return f"{clean_title}\n\n{clean_desc}".strip()
    return clean_desc or clean_title


def _save_debug_screenshot(page: Any, prefix: str = "fb-upload-error") -> None:
    try:
        debug_dir = STORAGE_DIR / "flow_debug"
        debug_dir.mkdir(parents=True, exist_ok=True)
        out = debug_dir / f"{prefix}-{int(time.time())}.png"
        page.screenshot(path=str(out), full_page=False)
        LOGGER.info("Đã lưu ảnh debug Facebook tại %s", out)
    except Exception:
        pass


def _find_visible_button(page: Any, pattern: re.Pattern[str]) -> Any | None:
    for role in ("button",):
        locator = page.locator(f'div[role="{role}"], button').filter(has_text=pattern)
        try:
            count = locator.count()
        except Exception:
            count = 0
        for idx in range(count):
            candidate = locator.nth(idx)
            try:
                if not candidate.is_visible():
                    continue
                if candidate.get_attribute("aria-disabled") == "true":
                    continue
                if candidate.get_attribute("disabled") is not None:
                    continue
                return candidate
            except Exception:
                continue
    return None


def _fill_caption(page: Any, text: str) -> bool:
    if not text:
        return False
    for selector in _CAPTION_SELECTORS:
        locator = page.locator(selector).first
        try:
            if locator.count() and locator.is_visible():
                locator.click(timeout=5_000)
                time.sleep(0.3)
                try:
                    locator.fill(text, timeout=5_000)
                except Exception:
                    page.keyboard.insert_text(text)
                return True
        except Exception:
            continue
    return False


def _open_fb_context(playwright: Any, headless: bool) -> tuple[Any, Any]:
    profile_dir = facebook_profile_dir()
    auth_file = facebook_auth_file()
    if not facebook_playwright_ready():
        raise FacebookAuthError(
            "Chưa có phiên đăng nhập Facebook cho Playwright. "
            "Chạy: python scripts/save_facebook_auth.py để đăng nhập Facebook (và chuyển sang Fanpage nếu cần)."
        )
    if profile_dir.is_dir():
        try:
            context = playwright.chromium.launch_persistent_context(
                user_data_dir=str(profile_dir),
                channel="chrome",
                headless=headless,
                chromium_sandbox=True,
                no_viewport=not headless,
            )
            return None, context
        except Exception as exc:
            LOGGER.info("Không mở được Chrome profile Facebook (%s); thử mở bằng auth.json.", exc)
    if not auth_file.is_file():
        raise FacebookAuthError(
            f"Không mở được profile Facebook ({profile_dir}) và không thấy {auth_file.name}. "
            "Chạy lại: python scripts/save_facebook_auth.py"
        )
    try:
        browser = playwright.chromium.launch(channel="chrome", headless=headless, chromium_sandbox=True)
    except Exception:
        browser = playwright.chromium.launch(headless=headless, chromium_sandbox=True)
    context = browser.new_context(storage_state=str(auth_file))
    return browser, context


def upload_facebook_reel_playwright(
    video_path: Path,
    title: str = "",
    description: str = "",
    headless: bool | None = None,
) -> dict[str, Any]:
    """Upload a vertical short video as a Facebook Reel using Playwright."""
    from playwright.sync_api import sync_playwright

    video_path = Path(video_path).resolve()
    if not video_path.is_file():
        raise FileNotFoundError(f"Video file does not exist: {video_path}")

    use_headless = _fb_headless() if headless is None else headless
    reels_url = _fb_reels_url()
    timeout_s = _fb_timeout_seconds()
    caption = _format_caption(title, description)

    browser = context = page = None
    with sync_playwright() as playwright:
        try:
            browser, context = _open_fb_context(playwright, use_headless)
            page = context.pages[0] if context.pages else context.new_page()
            LOGGER.info("Mở trang đăng Facebook Reels: %s", reels_url)
            page.goto(reels_url, wait_until="domcontentloaded", timeout=60_000)
            time.sleep(4.0)

            if _is_login_url(page.url):
                _save_debug_screenshot(page, "fb-login-required")
                raise FacebookAuthError(
                    "Phiên đăng nhập Facebook đã hết hạn. "
                    "Chạy lại: python scripts/save_facebook_auth.py để đăng nhập lại."
                )

            # 1. Attach video file
            file_input = page.locator('input[type="file"][accept*="video"]').first
            if not file_input.count():
                file_input = page.locator('input[type="file"]').first
            if not file_input.count():
                _save_debug_screenshot(page, "fb-no-file-input")
                raise RuntimeError("Không tìm thấy ô chọn file video trên trang Facebook Reels.")
            file_input.set_input_files(str(video_path))
            LOGGER.info("Đã chọn file video Facebook Reels: %s", video_path.name)

            # 2. Click through Next / Tiếp steps (usually 1 or 2 steps before Caption + Publish)
            deadline = time.monotonic() + timeout_s
            caption_filled = False
            published = False

            while time.monotonic() < deadline:
                if _is_login_url(page.url):
                    raise FacebookAuthError("Facebook yêu cầu đăng nhập lại trong lúc đăng Reels.")

                if not caption_filled:
                    publish_btn = _find_visible_button(page, _PUBLISH_BUTTON_RE)
                    if publish_btn is not None:
                        caption_filled = _fill_caption(page, caption) or not caption
                        time.sleep(1.0)
                        publish_btn = _find_visible_button(page, _PUBLISH_BUTTON_RE) or publish_btn
                        publish_btn.click(timeout=10_000)
                        published = True
                        LOGGER.info("Đã bấm nút Đăng Facebook Reels.")
                        break

                next_btn = _find_visible_button(page, _NEXT_BUTTON_RE)
                if next_btn is not None:
                    next_btn.click(timeout=10_000)
                    time.sleep(2.5)
                    continue

                time.sleep(2.0)

            if not published:
                _save_debug_screenshot(page, "fb-publish-timeout")
                raise RuntimeError(
                    f"Hết thời gian chờ ({timeout_s}s) khi đăng Facebook Reels (không thấy nút Đăng/Publish)."
                )

            # 3. Wait for Facebook to finish submitting the reel
            confirm_deadline = time.monotonic() + 60
            while time.monotonic() < confirm_deadline:
                if "/reels/create" not in (page.url or "").lower() and "reels_composer" not in (page.url or "").lower():
                    break
                time.sleep(2.0)

            try:
                auth_file = facebook_auth_file()
                auth_file.parent.mkdir(parents=True, exist_ok=True)
                context.storage_state(path=str(auth_file))
            except Exception:
                pass

            final_url = page.url or reels_url
            return {
                "success": True,
                "method": "playwright",
                "url": final_url,
                "message": "Đã đăng Facebook Reels thành công qua Playwright.",
            }
        except Exception:
            if page is not None:
                _save_debug_screenshot(page, "fb-upload-error")
            raise
        finally:
            for closer in (context, browser):
                if closer is not None:
                    try:
                        closer.close()
                    except Exception:
                        pass
