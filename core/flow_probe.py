"""🔎 Check what Google Flow's page looks like now (after a UI change) — read only, uses no credits.

Opens the Flow project with a saved profile (same way core.flow_runner does), then:
  * screenshots the page (and the settings panel / a video tile's menu when they open),
  * tests the selectors core.flow_ui uses (prompt box, Generate, settings, ingredients, download,
    Agent switch, account menu) and the FLOW_*_SELECTOR values from .env,
  * lists the interactive elements (buttons, radios, tabs, menu items, text boxes) with their
    aria-label / text, so new selectors can be written from it.

Run it on the machine that runs the bot:
    python scripts/probe_flow_ui.py --profile g        (or /flowcheck g on Telegram)
Results: storage/flow_debug/probe-<profile>-<time>.png / .json
"""
from __future__ import annotations

import asyncio
import json
import logging
import re
import time
from pathlib import Path
from typing import Any

from core.config import STORAGE_DIR, get_setting

LOGGER = logging.getLogger("short_video_distributor.flow_probe")
PROBE_DIR = STORAGE_DIR / "flow_debug"
SELECTOR_KEYS = (
    "PROMPT", "SUBMIT", "RESULT", "SETTINGS", "VIDEO_MODE", "ASPECT_RATIO", "DURATION",
    "OUTPUT_COUNT", "DOWNLOAD_MENU", "DOWNLOAD", "AGENT_TOGGLE",
)

_DUMP_JS = """
() => {
  const pick = 'button,[role=button],[role=radio],[role=tab],[role=menuitem],[role=option],[role=switch],'
    + '[role=combobox],[role=textbox],textarea,input,[contenteditable=true],a[href*="project"]';
  const out = [];
  for (const el of document.querySelectorAll(pick)) {
    const r = el.getBoundingClientRect();
    const visible = r.width > 0 && r.height > 0 && getComputedStyle(el).visibility !== 'hidden';
    if (!visible) continue;
    out.push({
      tag: el.tagName.toLowerCase(),
      role: el.getAttribute('role') || '',
      aria_label: el.getAttribute('aria-label') || '',
      aria_pressed: el.getAttribute('aria-pressed'),
      aria_checked: el.getAttribute('aria-checked'),
      placeholder: el.getAttribute('placeholder') || el.getAttribute('data-placeholder') || '',
      text: (el.innerText || el.value || '').trim().replace(/\\s+/g, ' ').slice(0, 70),
      x: Math.round(r.x), y: Math.round(r.y), w: Math.round(r.width), h: Math.round(r.height),
    });
    if (out.length >= 250) break;
  }
  const tags = {};
  for (const el of document.querySelectorAll('*')) {
    const t = el.tagName.toLowerCase();
    if (t.includes('-')) tags[t] = (tags[t] || 0) + 1;
  }
  return {elements: out, custom_tags: tags, title: document.title, url: location.href};
}
"""


def configured_selectors() -> dict[str, str]:
    return {key: get_setting(f"FLOW_{key}_SELECTOR", "") for key in SELECTOR_KEYS}


def ui_selectors() -> dict[str, str]:
    """What core.flow_ui / core.flow_runner look for, by name."""
    from core import flow_ui

    return {
        "PROMPT_BOX": flow_ui.PROMPT_BOX,
        "SUBMIT_BUTTON": flow_ui.SUBMIT_BUTTON,
        "SETTINGS_TRIGGER": flow_ui.SETTINGS_TRIGGER,
        "AGENT_CHIP": flow_ui.AGENT_CHIP,
        "ADD_INGREDIENT_BUTTON": flow_ui.ADD_INGREDIENT_BUTTON,
        "DOWNLOAD_BUTTON": flow_ui.DOWNLOAD_BUTTON,
        "ACCOUNT_MENU_BUTTON": flow_ui.ACCOUNT_MENU_BUTTON,
        "VIDEO_TILES": 'flow-grid-tile-container[role="group"]:has(flow-video-tile)',
        "ANY_TILES": 'flow-grid-tile-container[role="group"]',
        "SETTINGS_RADIOS": 'button[role="radio"]',
    }


async def _first_visible(page: Any, selector: str, within: Any = None) -> Any | None:
    root = within if within is not None else page
    try:
        loc = root.locator(selector)
        for i in range(min(await loc.count(), 30)):
            if await loc.nth(i).is_visible():
                return loc.nth(i)
    except Exception:  # noqa: BLE001
        return None
    return None


async def _count(page: Any, selector: str) -> tuple[int, int]:
    """(matches, visible matches) — (-1, -1) for a selector Playwright can't parse."""
    if not selector:
        return 0, 0
    try:
        loc = page.locator(selector)
        total = await loc.count()
        visible = 0
        for i in range(min(total, 20)):
            try:
                if await loc.nth(i).is_visible():
                    visible += 1
            except Exception:  # noqa: BLE001
                pass
        return total, visible
    except Exception:  # noqa: BLE001
        return -1, -1


async def _dump(page: Any) -> dict[str, Any]:
    try:
        return await page.evaluate(_DUMP_JS)
    except Exception as exc:  # noqa: BLE001
        return {"error": str(exc)}


async def _dump_within(element: Any) -> list[dict[str, Any]]:
    """Buttons inside one element (e.g. a tile's hover bar)."""
    try:
        return await element.evaluate(
            """el => Array.from(el.querySelectorAll('button,[role=button],a')).map(b => ({
                tag: b.tagName.toLowerCase(), aria_label: b.getAttribute('aria-label') || '',
                text: (b.innerText || '').trim().replace(/\\s+/g, ' ').slice(0, 60),
                haspopup: b.getAttribute('aria-haspopup') || ''}))"""
        )
    except Exception as exc:  # noqa: BLE001
        return [{"error": str(exc)[:200]}]


async def _sliders(page: Any) -> list[dict[str, Any]]:
    """Range inputs / sliders in the open settings panel (the 'Độ dài' duration slider)."""
    try:
        return await page.evaluate(
            """() => Array.from(document.querySelectorAll('input[type=range],[role=slider]')).map(el => ({
                tag: el.tagName.toLowerCase(), aria_label: el.getAttribute('aria-label') || '',
                min: el.getAttribute('min') || el.getAttribute('aria-valuemin'),
                max: el.getAttribute('max') || el.getAttribute('aria-valuemax'),
                step: el.getAttribute('step'), value: el.value ?? el.getAttribute('aria-valuenow'),
                valuetext: el.getAttribute('aria-valuetext') || '',
                parent: (el.closest('mat-slider, [class*=slider], div')?.innerText || '').trim().slice(0, 80)}))"""
        )
    except Exception as exc:  # noqa: BLE001
        return [{"error": str(exc)[:200]}]


async def _menu_items(page: Any) -> list[dict[str, Any]]:
    items = page.locator('[role="menuitem"]:visible, [role="option"]:visible, [role="menuitemradio"]:visible')
    out = []
    for i in range(min(await items.count(), 30)):
        item = items.nth(i)
        try:
            out.append({
                "text": re.sub(r"\s+", " ", (await item.inner_text()).strip())[:80],
                "disabled": (await item.get_attribute("aria-disabled")) or (await item.get_attribute("disabled")),
            })
        except Exception:  # noqa: BLE001
            pass
    return out


async def _model_menu(page: Any) -> list[dict[str, Any]]:
    """Open the model dropdown in the settings panel, list the models, close it again."""
    trigger = await _first_visible(page, 'button[aria-label="Chọn nhóm mô hình"], button[aria-label="Select model group"]')
    if trigger is None:
        return []
    try:
        await trigger.click(timeout=5_000)
        await asyncio.sleep(1.0)
        items = await _menu_items(page)
        await page.keyboard.press("Escape")
        await asyncio.sleep(0.6)
        return items
    except Exception as exc:  # noqa: BLE001
        return [{"error": str(exc)[:200]}]


async def probe(profile_name: str = "default", headless: bool = True, wait_seconds: float = 8.0) -> dict[str, Any]:
    """Open the profile's Flow project and report the page. Never clicks Generate."""
    from playwright.async_api import async_playwright

    from core import flow_ui
    from core.flow_runner import _build_flow_profile

    profile = _build_flow_profile(profile_name)
    PROBE_DIR.mkdir(parents=True, exist_ok=True)
    stamp = time.strftime("%Y%m%d-%H%M%S")
    base = PROBE_DIR / f"probe-{profile.name}-{stamp}"
    report: dict[str, Any] = {"profile": profile.name, "project_url": profile.project_url, "screenshots": []}
    async with async_playwright() as playwright:
        context = browser = None
        if profile.profile_dir.is_dir():
            try:
                context = await playwright.chromium.launch_persistent_context(
                    user_data_dir=str(profile.profile_dir), channel="chrome", headless=headless,
                    args=["--start-maximized"], no_viewport=not headless,
                    viewport={"width": 1600, "height": 1000} if headless else None,
                )
            except Exception as exc:  # noqa: BLE001 — profile in use by the bot, Chrome missing…
                report["profile_dir_error"] = str(exc)[:300]
        if context is None:
            if not profile.auth_file.is_file():
                raise RuntimeError(f"Profile {profile.name} chưa có phiên đăng nhập (auth.json / chrome_profile).")
            browser = await playwright.chromium.launch(headless=headless)
            context = await browser.new_context(storage_state=str(profile.auth_file),
                                                viewport={"width": 1600, "height": 1000})
        try:
            page = context.pages[0] if context.pages else await context.new_page()
            await page.goto(profile.project_url, wait_until="domcontentloaded", timeout=60_000)
            await asyncio.sleep(wait_seconds)
            report["url"] = page.url
            shot = base.with_suffix(".png")
            await page.screenshot(path=str(shot), full_page=False)
            report["screenshots"].append(str(shot))
            report["selectors"] = {}
            for key, selector in configured_selectors().items():
                total, visible = await _count(page, selector)
                report["selectors"][key] = {"selector": selector, "matches": total, "visible": visible}
            report["ui"] = {}
            for key, selector in ui_selectors().items():
                total, visible = await _count(page, selector)
                report["ui"][key] = {"selector": selector, "matches": total, "visible": visible}
            report["page"] = await _dump(page)

            # the settings panel (aspect ratio / duration / count) — open, record, close
            await flow_ui.close_overlays(page)
            settings = await _first_visible(page, flow_ui.SETTINGS_TRIGGER)
            if settings is not None:
                try:
                    await settings.click(timeout=5_000)
                    await asyncio.sleep(1.5)
                    shot = base.with_name(base.name + "-settings.png")
                    await page.screenshot(path=str(shot))
                    report["screenshots"].append(str(shot))
                    report["settings_panel"] = await _dump(page)
                    report["sliders"] = await _sliders(page)
                    report["models"] = await _model_menu(page)
                    await page.keyboard.press("Escape")
                    await asyncio.sleep(0.8)
                except Exception as exc:  # noqa: BLE001
                    report["settings_error"] = str(exc)[:300]

            # a finished video tile: hover bar, then open it (detail page) and its Download menu
            await flow_ui.close_overlays(page)
            tile = await _first_visible(page, ui_selectors()["VIDEO_TILES"])
            if tile is not None:
                try:
                    await tile.hover(timeout=5_000)
                    await asyncio.sleep(0.8)
                    report["tile_hover"] = await _dump_within(tile)
                    await tile.click(timeout=5_000)
                    await asyncio.sleep(4.0)
                    report["tile_url"] = page.url
                    shot = base.with_name(base.name + "-tile.png")
                    await page.screenshot(path=str(shot))
                    report["screenshots"].append(str(shot))
                    report["tile_page"] = await _dump(page)
                    total, visible = await _count(page, flow_ui.DOWNLOAD_BUTTON)
                    report["ui"]["DOWNLOAD_BUTTON (tile)"] = {
                        "selector": flow_ui.DOWNLOAD_BUTTON, "matches": total, "visible": visible,
                    }
                    menu = await _first_visible(page, flow_ui.DOWNLOAD_BUTTON)
                    if menu is not None:
                        await menu.click(timeout=5_000)
                        await asyncio.sleep(1.2)
                        shot = base.with_name(base.name + "-download-menu.png")
                        await page.screenshot(path=str(shot))
                        report["screenshots"].append(str(shot))
                        report["download_menu"] = await _menu_items(page)
                        await page.keyboard.press("Escape")
                        await asyncio.sleep(0.6)
                except Exception as exc:  # noqa: BLE001
                    report["tile_error"] = str(exc)[:300]
        finally:
            await context.close()
            if browser is not None:
                await browser.close()
    report = redact(report)
    base.with_suffix(".json").write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
    report["report_file"] = str(base.with_suffix(".json"))
    return report


_EMAIL_RE = re.compile(r"[\w.+-]+@[\w-]+(\.[\w-]+)+")
_PRIVATE_LABELS = ("tài khoản google", "google account")


def redact(value: Any) -> Any:
    """Mask e-mail addresses (the account button's label holds the Google account) in the report."""
    if isinstance(value, str):
        return _EMAIL_RE.sub("<email>", value)
    if isinstance(value, list):
        return [redact(item) for item in value]
    if isinstance(value, dict):
        return {key: redact(item) for key, item in value.items()}
    return value


def summary(report: dict[str, Any]) -> str:
    """Short plain-text report for Telegram / the console."""
    lines = [f"🔎 Flow UI — profile {report.get('profile')} · {report.get('url', '')[:80]}"]
    if "/project/" not in str(report.get("url", "")):
        lines.append("⚠️ Không ở trang project (hết phiên đăng nhập / bị chuyển trang?)")
    def mark(info: dict[str, Any]) -> str:
        if info["matches"] < 0:
            return "💥"
        return "✅" if info["visible"] > 0 else ("⚠️" if info["matches"] > 0 else "❌")

    lines.append("\nBot tìm trên trang (khớp / đang hiện):")
    for key, info in (report.get("ui") or {}).items():
        lines.append(f"{mark(info)} {key}: {info['matches']}/{info['visible']}")
    lines.append("\nSelector trong .env:")
    for key, info in (report.get("selectors") or {}).items():
        lines.append(f"{mark(info)} {key}: {info['matches']}/{info['visible']}")
    models = [m.get("text", "") for m in report.get("models") or [] if m.get("text")]
    if models:
        lines.append("\nMô hình trên Flow: " + " · ".join(models))
    for slider in report.get("sliders") or []:
        if slider.get("aria_label"):
            lines.append(f"Thanh {slider['aria_label']}: {slider.get('min')}..{slider.get('max')} (đang {slider.get('value')})")
    if report.get("tile_url"):
        ok = "/edit/" in str(report["tile_url"])
        lines.append(f"{'✅' if ok else '⚠️'} Mở ô video → trang chi tiết{'' if ok else ': ' + str(report['tile_url'])[:60]}")
    downloads = [d.get("text", "") + (" (khoá)" if d.get("disabled") else "") for d in report.get("download_menu") or []]
    if downloads:
        lines.append("Menu tải xuống: " + " · ".join(downloads))
    for key in ("settings_error", "tile_error", "profile_dir_error"):
        if report.get(key):
            lines.append(f"⚠️ {key}: {str(report[key])[:150]}")
    elements = [
        el for el in (report.get("page") or {}).get("elements") or []
        if not any(word in (el.get("aria_label") or "").lower() for word in _PRIVATE_LABELS)
    ]
    lines.append(f"\nPhần tử bấm được trên trang: {len(elements)} (chi tiết trong file .json)")
    for el in elements[:25]:
        label = el.get("aria_label") or el.get("placeholder") or el.get("text")
        lines.append(f"• {el['tag']}{('[' + el['role'] + ']') if el.get('role') else ''} {label[:60]}")
    return redact("\n".join(lines))
