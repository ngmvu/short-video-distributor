from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from google.auth.exceptions import RefreshError

from core import social_uploader as su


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
            with patch.object(su, "setting_path", return_value=token), \
                    patch.object(su.Credentials, "refresh", side_effect=error), \
                    patch.object(su, "build") as build:
                result = su._attempt_upload(su._youtube_upload, video, "t", "d", [])
            build.assert_not_called()  # nothing is sent to YouTube
            self.assertFalse(result["success"])
            self.assertIn("authorize_youtube.py", result["error"])
            self.assertIn("Publish app", result["error"])
            self.assertEqual(json.loads(token.read_text(encoding="utf-8"))["token"], "old")  # file untouched


class FacebookPlaywrightUploadTests(unittest.TestCase):
    def test_facebook_upload_defaults_to_playwright(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            video = Path(tmp) / "v.mp4"
            video.write_bytes(b"video-bytes")
            with patch.object(su, "get_setting", return_value="playwright"), \
                    patch("core.facebook_uploader.upload_facebook_reel_playwright",
                          return_value={"success": True, "method": "playwright", "url": "https://facebook.com/reel/1"}) as pw:
                result = su._facebook_upload(video, "Khỉ bán vàng", "Mô tả #haihuoc")
            pw.assert_called_once_with(video, title="Khỉ bán vàng", description="Mô tả #haihuoc")
            self.assertTrue(result["success"])
            self.assertEqual(result["method"], "playwright")

    def test_facebook_upload_uses_graph_api_when_configured(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            video = Path(tmp) / "v.mp4"
            video.write_bytes(b"video-bytes")
            with patch.object(su, "get_setting", return_value="api"), \
                    patch.object(su, "_facebook_api_upload",
                                 return_value={"success": True, "id": "123"}) as api_up:
                result = su._facebook_upload(video, "Title", "Desc")
            api_up.assert_called_once_with(video, "Title", "Desc")
            self.assertTrue(result["success"])


if __name__ == "__main__":
    unittest.main()
