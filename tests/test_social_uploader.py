from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from google.auth.exceptions import RefreshError

from core import social_uploader as su
from core.facebook import uploader as fb_uploader
from core.youtube import uploader as yt_uploader


class YouTubeTokenTests(unittest.TestCase):
    def test_revoked_refresh_token_explains_how_to_reauthorize(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            token = Path(tmp) / "yt_token.json"
            token.write_text(json.dumps({
                "token": "old", "refresh_token": "r", "client_id": "c", "client_secret": "s",
                "token_uri": "https://oauth2.googleapis.com/token",
                "expiry": "2026-11-06T17:29:37Z", "scopes": [su.YOUTUBE_SCOPE],
            }), encoding="utf-8")
            video = Path(tmp) / "v.mp4"
            video.write_bytes(b"x")
            error = RefreshError("invalid_grant: Bad Request", {"error": "invalid_grant"})
            with patch.object(yt_uploader, "setting_path", return_value=token), \
                    patch.object(yt_uploader.Credentials, "refresh", side_effect=error), \
                    patch.object(yt_uploader, "build") as build:
                result = su._attempt_upload(su._youtube_upload, video, "t", "d", [])
            build.assert_not_called()  # nothing is sent to YouTube
            self.assertFalse(result["success"])
            self.assertIn("authorize_youtube.py", result["error"])
            self.assertIn("Publish app", result["error"])
            self.assertEqual(json.loads(token.read_text(encoding="utf-8"))["token"], "old")  # file untouched


class FacebookGraphApiUploadTests(unittest.TestCase):
    def test_facebook_upload_uses_graph_api_reels(self) -> None:
        from unittest.mock import MagicMock

        with tempfile.TemporaryDirectory() as tmp:
            video = Path(tmp) / "v.mp4"
            video.write_bytes(b"video-bytes")
            start_resp = MagicMock()
            start_resp.json.return_value = {"video_id": "vid-123", "upload_url": "https://rupload.facebook.com/up"}
            upload_resp = MagicMock()
            finish_resp = MagicMock()
            finish_resp.json.return_value = {"success": True}
            lookup_resp = MagicMock()
            lookup_resp.json.return_value = {"permalink_url": "https://www.facebook.com/reel/vid-123"}

            settings = {"FB_PAGE_ID": "page-1", "FB_PAGE_ACCESS_TOKEN": "tok-xyz"}
            with patch.object(fb_uploader, "get_setting", side_effect=lambda k, *a: settings[k]), \
                    patch.object(fb_uploader.requests, "post", side_effect=[start_resp, upload_resp, finish_resp]) as post, \
                    patch.object(fb_uploader.requests, "get", return_value=lookup_resp):
                result = su._facebook_upload(video, "Khỉ bán vàng", "Mô tả #haihuoc")

            self.assertEqual(post.call_count, 3)
            self.assertTrue(result["success"])
            self.assertEqual(result["id"], "vid-123")
            self.assertEqual(result["url"], "https://www.facebook.com/reel/vid-123")


class SocialApiHealthCheckTests(unittest.TestCase):
    def test_check_youtube_api_ok(self) -> None:
        from unittest.mock import MagicMock

        with tempfile.TemporaryDirectory() as tmp:
            token = Path(tmp) / "yt_token.json"
            token.write_text("{}", encoding="utf-8")
            fake_creds = MagicMock(valid=True, expired=False, token="access-123")
            info_resp = MagicMock(status_code=200)
            info_resp.json.return_value = {"scope": su.YOUTUBE_SCOPE, "expires_in": "3500"}
            with patch.object(yt_uploader, "setting_path", return_value=token), \
                    patch.object(yt_uploader.Credentials, "from_authorized_user_file", return_value=fake_creds), \
                    patch.object(yt_uploader.requests, "get", return_value=info_resp):
                res = su.check_youtube_api()
            self.assertTrue(res["ok"])
            self.assertIn("youtube.upload", res["detail"])

    def test_check_facebook_api_ok_and_personal_id_guard(self) -> None:
        from unittest.mock import MagicMock

        settings = {"FB_PAGE_ID": "999888", "FB_PAGE_ACCESS_TOKEN": "tok-page"}
        page_resp = MagicMock(status_code=200)
        page_resp.json.return_value = {"id": "999888", "name": "Hài Khỉ", "category": "Entertainment"}
        reels_resp = MagicMock(status_code=200)
        reels_resp.json.return_value = {"data": []}
        with patch.object(fb_uploader, "get_setting", side_effect=lambda k, *a: settings.get(k, "")), \
                patch.object(fb_uploader.requests, "get", side_effect=[page_resp, reels_resp]):
            res = su.check_facebook_api()
        self.assertTrue(res["ok"])
        self.assertIn("Hài Khỉ", res["detail"])

        # Personal user ID (no category) should warn clearly
        personal_resp = MagicMock(status_code=200)
        personal_resp.json.return_value = {"id": "12216555", "name": "Nguyen Van A"}
        with patch.object(fb_uploader, "get_setting", side_effect=lambda k, *a: settings.get(k, "")), \
                patch.object(fb_uploader.requests, "get", return_value=personal_resp):
            bad = su.check_facebook_api()
        self.assertFalse(bad["ok"])
        self.assertIn("tài khoản cá nhân", bad["error"])

    def test_telegram_check_api_command_formats_and_edits(self) -> None:
        import asyncio
        from unittest.mock import AsyncMock, MagicMock

        from core.tele import system_bot

        status_msg = MagicMock()
        status_msg.edit_text = AsyncMock()
        message = MagicMock()
        message.reply_text = AsyncMock(return_value=status_msg)

        fake_results = {
            "youtube": {"ok": True, "detail": "Token hợp lệ"},
            "facebook": {"ok": False, "error": "Chưa điền FB_PAGE_ID"},
        }
        with patch("core.social_uploader.check_social_apis", return_value=fake_results):
            asyncio.run(system_bot.send_social_api_check(message))

        status_msg.edit_text.assert_awaited_once()
        sent_text = status_msg.edit_text.await_args.args[0]
        self.assertIn("YouTube API", sent_text)
        self.assertIn("✅ Hoạt động tốt", sent_text)
        self.assertIn("Facebook Reels API", sent_text)
        self.assertIn("Chưa điền FB_PAGE_ID", sent_text)


if __name__ == "__main__":
    unittest.main()
