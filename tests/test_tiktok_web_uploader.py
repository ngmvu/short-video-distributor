from __future__ import annotations

import asyncio
import os
import tempfile
import unittest
from datetime import datetime, timedelta
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

from core import publish_schedule as ps
from core import social_uploader
from core.tiktok import uploader as tt_uploader
from core.tiktok import web_uploader as tt
from tests.test_publish_schedule import StorageIsolation, _at, _idea


class FakeLocator:
    def __init__(self, page: "FakeStudio", selector: str) -> None:
        self.page, self.selector = page, selector

    def _matches(self) -> bool:
        p, s = self.page, self.selector
        if s == tt.FILE_INPUT:
            return True
        if s in tt.CAPTION_EDITORS:
            return p.uploaded_at is not None
        if s in tt.POST_BUTTONS:
            return p.uploaded_at is not None and not p.posted and s == tt.POST_BUTTONS[0]
        if s in tt.POST_NOW_BUTTONS:
            return p.post_now_modal and s == 'text="Post now"'
        if s in tt.DISMISS_POPUP_BUTTONS:
            return p.tour_popup and s == tt.DISMISS_POPUP_BUTTONS[0]
        if s in tt.CAPTCHA_SELECTORS:
            return p.captcha and s == tt.CAPTCHA_SELECTORS[0]
        return False

    @property
    def first(self) -> "FakeLocator":
        return self

    def count(self) -> int:
        return 1 if self._matches() else 0

    def nth(self, _index: int) -> "FakeLocator":
        return self

    def is_visible(self) -> bool:
        return self._matches()

    def is_disabled(self) -> bool:
        return self.page.polls < 2  # still processing for the first polls

    def get_attribute(self, _name: str) -> str | None:
        return None

    def wait_for(self, **_kw) -> None:
        return None

    def set_input_files(self, path: str) -> None:
        self.page.uploaded_at = path

    def click(self) -> None:
        if self.selector in tt.DISMISS_POPUP_BUTTONS:
            self.page.tour_popup = False
            self.page.clicks.append(self.selector)
            return
        if self.selector in tt.POST_NOW_BUTTONS:
            self.page.post_now_modal = False
            self.page.posted = True
            self.page.url = "https://www.tiktok.com/tiktokstudio/content"
            self.page.clicks.append(self.selector)
            return
        if self.page.tour_popup:
            raise RuntimeError("Locator.click: Timeout 30000ms exceeded (overlay intercepting pointer events)")
        self.page.clicks.append(self.selector)
        if self.selector in tt.POST_BUTTONS:
            if self.page.confirm_post_now:
                self.page.post_now_modal = True
            else:
                self.page.posted = True
                self.page.url = "https://www.tiktok.com/tiktokstudio/content"

    def scroll_into_view_if_needed(self) -> None:
        return None


class FakeStudio:
    def __init__(
        self,
        *,
        login_wall: bool = False,
        captcha_after_upload: bool = False,
        tour_popup: bool = False,
        confirm_post_now: bool = False,
    ) -> None:
        self.url = ""
        self.login_wall, self.captcha_after_upload = login_wall, captcha_after_upload
        self.tour_popup = tour_popup
        self.confirm_post_now = confirm_post_now
        self.post_now_modal = False
        self.captcha = False
        self.uploaded_at: str | None = None
        self.posted = False
        self.polls = 0
        self.clicks: list[str] = []
        self.typed: list[str] = []
        self.keyboard = MagicMock()
        self.keyboard.insert_text.side_effect = self.typed.append
        self.keyboard.type.side_effect = lambda text, **_: self.typed.append(text)

    def goto(self, url: str, **_kw) -> None:
        self.url = tt.LOGIN_URL + "?redirect" if self.login_wall else url

    def wait_for_timeout(self, _ms: int) -> None:
        if self.uploaded_at:
            self.polls += 1
            if self.captcha_after_upload and self.polls >= 1:
                self.captcha = True

    def locator(self, selector: str) -> FakeLocator:
        return FakeLocator(self, selector)

    def inner_text(self, *_a, **_kw) -> str:
        return "Uploading 40%" if self.uploaded_at and self.polls < 1 else "TikTok Studio"

    def screenshot(self, path: str, **_kw) -> None:
        Path(path).write_bytes(b"png")


class UploaderTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        root = Path(self.tmp.name)
        self.video = root / "clip-nologo.mp4"
        self.video.write_bytes(b"x")
        self.profile = root / "tiktok_profile"
        self.profile.mkdir()
        self.patches = [
            patch.dict(os.environ, {"TIKTOK_PROFILE_DIR": str(self.profile)}),
            patch.object(tt, "DEBUG_DIR", root / "debug"),
        ]
        for p in self.patches:
            p.start()

    def tearDown(self) -> None:
        for p in self.patches:
            p.stop()
        self.tmp.cleanup()

    def _run(self, page: FakeStudio, **kwargs):
        context = MagicMock(pages=[page])
        playwright = MagicMock()
        playwright.chromium.launch_persistent_context.return_value = context
        manager = MagicMock()
        manager.__enter__.return_value = playwright
        with patch("playwright.sync_api.sync_playwright", return_value=manager):
            result = tt.upload_video(self.video, "Khỉ lừa chú 😂 #haihuoc #khi", **kwargs)
        context.close.assert_called_once()
        return result

    def test_posts_after_the_upload_finishes_with_caption_and_tags(self) -> None:
        page = FakeStudio()
        result = self._run(page)
        self.assertTrue(result["success"])
        self.assertEqual(page.uploaded_at, str(self.video))
        self.assertEqual(page.typed, ["Khỉ lừa chú 😂", " ", "#haihuoc", " ", "#khi"])
        self.assertEqual(page.clicks, [tt.CAPTION_EDITORS[0], tt.POST_BUTTONS[0]])
        self.assertGreaterEqual(page.polls, 2)  # waited while "Uploading" / the button was disabled

    def test_dismisses_tour_popup_before_clicking_caption_and_post(self) -> None:
        page = FakeStudio(tour_popup=True)
        result = self._run(page)
        self.assertTrue(result["success"])
        self.assertFalse(page.tour_popup)
        self.assertEqual(page.clicks[0], tt.DISMISS_POPUP_BUTTONS[0])
        self.assertIn(tt.CAPTION_EDITORS[0], page.clicks)
        self.assertIn(tt.POST_BUTTONS[0], page.clicks)

    def test_clicks_post_now_on_continue_to_post_modal_even_when_not_button_tag(self) -> None:
        page = FakeStudio(confirm_post_now=True)
        result = self._run(page)
        self.assertTrue(result["success"])
        self.assertFalse(page.post_now_modal)
        self.assertIn('text="Post now"', page.clicks)

    def test_launch_uses_real_chrome_profile_args_without_automation_banner(self) -> None:
        playwright = MagicMock()
        tt.launch(playwright)
        kwargs = playwright.chromium.launch_persistent_context.call_args.kwargs
        self.assertEqual(kwargs["channel"], "chrome")
        self.assertFalse(kwargs["headless"])
        self.assertTrue(kwargs["chromium_sandbox"])
        self.assertIn("--enable-automation", kwargs["ignore_default_args"])
        self.assertIn("--no-sandbox", kwargs["ignore_default_args"])
        self.assertIn("--disable-blink-features=AutomationControlled", kwargs["args"])
        self.assertIn("--profile-directory=Default", kwargs["args"])
        self.assertIn("--start-maximized", kwargs["args"])

    def test_dry_run_never_presses_post(self) -> None:
        page = FakeStudio()
        result = self._run(page, dry_run=True)
        self.assertTrue(result["dry_run"])
        self.assertNotIn(tt.POST_BUTTONS[0], page.clicks)
        self.assertFalse(page.posted)

    def test_login_wall_stops_before_uploading(self) -> None:
        page = FakeStudio(login_wall=True)
        with self.assertRaises(tt.TikTokLoginRequired) as caught:
            self._run(page)
        self.assertIsNone(page.uploaded_at)
        self.assertIn("tiktok_login.py", str(caught.exception))

    def test_a_captcha_stops_everything_and_nothing_is_posted(self) -> None:
        page = FakeStudio(captcha_after_upload=True)
        with self.assertRaises(tt.TikTokVerificationRequired):
            self._run(page)
        self.assertFalse(page.posted)
        self.assertEqual(page.clicks, [])
        self.assertTrue(list((Path(self.tmp.name) / "debug").glob("*-verify.png")))

    def test_no_login_yet_means_no_browser_at_all(self) -> None:
        self.profile.rmdir()
        with patch("playwright.sync_api.sync_playwright") as launch:
            with self.assertRaises(tt.TikTokLoginRequired):
                tt.upload_video(self.video, "x")
        launch.assert_not_called()

    def test_trailing_hashtags_are_split_from_the_caption(self) -> None:
        self.assertEqual(tt.split_hashtags("Khỉ #1 lừa chú #haihuoc #khi"), ("Khỉ #1 lừa chú", ["#haihuoc", "#khi"]))
        self.assertEqual(tt.split_hashtags("không tag"), ("không tag", []))
        self.assertEqual(tt.build_caption("", "Tiêu đề"), "Tiêu đề")
        self.assertEqual(len(tt.build_caption("a" * 3000)), tt.CAPTION_LIMIT)

    def test_upload_method_browser_unless_an_api_token_is_set(self) -> None:
        settings = {}
        with patch.object(tt_uploader, "get_setting", side_effect=lambda k, d=None: settings.get(k, d)):
            self.assertEqual(social_uploader.tiktok_upload_method(), "browser")
            settings["TIKTOK_ACCESS_TOKEN"] = "tok"
            self.assertEqual(social_uploader.tiktok_upload_method(), "api")
            settings["TIKTOK_UPLOAD_METHOD"] = "browser"
            self.assertEqual(social_uploader.tiktok_upload_method(), "browser")
            with patch("core.tiktok.web_uploader.upload_video", return_value={"success": True}) as web:
                social_uploader._tiktok_upload(self.video, "Tiêu đề", "Cap #tag")
            web.assert_called_once_with(self.video, "Cap #tag")

    def test_browser_errors_become_a_failed_status_not_a_crash(self) -> None:
        with patch.object(tt_uploader, "tiktok_upload_method", return_value="browser"), \
                patch("core.tiktok.web_uploader.upload_video", side_effect=tt.TikTokVerificationRequired("captcha")):
            status = social_uploader._attempt_upload(social_uploader._tiktok_upload, self.video, "t", "d")
        self.assertEqual(status, {"success": False, "error": "captcha"})


class ScheduleTikTokTests(StorageIsolation):
    def test_tiktok_is_off_until_switched_on(self) -> None:
        self.assertNotIn("tiktok", ps.schedule_for(_at(19))["platforms"])
        self.assertNotIn("TikTok", ps.platforms_label({"youtube_enabled": True}))
        ps.update_config(tiktok_enabled=True)
        block = ps.schedule_for(_at(19))
        self.assertIn("tiktok", block["platforms"])
        self.assertFalse(block["outro"]["tiktok"])

    def test_tiktok_gets_its_own_caption_and_report(self) -> None:
        idea = _idea("Khỉ", 8)
        idea["social_posts"]["tiktok"] = {"title": "hook", "caption": "Chú bị lừa 😂", "hashtags": "#haihuoc #khi"}
        item = {"id": "x", "idea": idea, "schedule": {
            "publish_at": (datetime.now() - timedelta(hours=1)).astimezone().isoformat(),
            "platforms": ["youtube", "tiktok"], "outro": {"youtube": True, "tiktok": False}}}
        results = [{"youtube": {"success": True}}, {"tiktok": {"success": False, "error": "captcha"}}]
        with patch.object(ps, "prepare_video", return_value=Path("clean.mp4")), \
                patch.object(ps, "add_outro", return_value=(Path("clean-outro.mp4"), True)), \
                patch("core.social_uploader.publish_to_social", side_effect=results) as publish,                 patch.object(Path, "is_file", return_value=True):
            status = ps.publish_scheduled(item, Path("raw.mp4"))
        calls = {c.args[0]: c.kwargs["platform_configs"] for c in publish.call_args_list}
        tiktok = calls["clean.mp4"]["tiktok"]
        self.assertTrue(tiktok["enabled"])
        self.assertEqual(tiktok["caption"], "Chú bị lừa 😂")
        self.assertEqual(tiktok["hashtags"], ["haihuoc", "khi"])
        self.assertFalse(calls["clean-outro.mp4"]["tiktok"]["enabled"])
        self.assertEqual(
            {k: status["tiktok"][k] for k in ("success", "error", "outro", "target")},
            {"success": False, "error": "captcha", "outro": False, "target": "tiktok"},
        )

        import main

        bot = MagicMock(send_message=AsyncMock())
        with patch("core.publish_schedule.publish_scheduled", return_value={**status, "success": True}), \
                patch.object(main, "save_publish_report") as report, \
                patch.object(main, "get_setting", return_value="42"):
            asyncio.run(main._publish_scheduled_item(item, Path("raw.mp4"), bot))
        self.assertIn("<b>🎵 TikTok</b> (không outro): ❌ Chưa đăng: captcha", bot.send_message.call_args.kwargs["text"])
        self.assertIn("tiktok", report.call_args.args[0]["statuses"])
