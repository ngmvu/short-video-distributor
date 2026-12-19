"""Flow UI probe report, /flowcheck and the Reel video download (no browser, no network)."""
from __future__ import annotations

import asyncio
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

from core import flow_probe, link_transcriber
from core.tele import flowcheck_bot

REPORT = {
    "profile": "g",
    "url": "https://flow.google.com/project/abc",
    "ui": {"PROMPT_BOX": {"selector": "x", "matches": 1, "visible": 1},
           "DOWNLOAD_BUTTON": {"selector": "y", "matches": 0, "visible": 0}},
    "selectors": {"PROMPT": {"selector": "z", "matches": 0, "visible": 0}},
    "models": [{"text": "Omni 1.2 Flash"}, {"text": "Veo 3.1 - Lite"}],
    "sliders": [{"aria_label": "Độ dài", "min": "0", "max": "7", "value": "7"}],
    "tile_url": "https://flow.google.com/project/abc/edit/1",
    "download_menu": [{"text": "720p Kích thước gốc", "disabled": None},
                      {"text": "1080p Đã tăng độ phân giải", "disabled": "true"}],
    "page": {"elements": [
        {"tag": "a", "role": "button", "aria_label": "Tài khoản Google: Ai Đó (ai.do@example.com)"},
        {"tag": "button", "role": "", "aria_label": "Bắt đầu tạo"},
    ]},
}


class FlowProbeReportTests(unittest.TestCase):
    def test_summary_lists_models_slider_download_and_hides_the_account(self) -> None:
        text = flow_probe.summary(REPORT)
        self.assertIn("✅ PROMPT_BOX: 1/1", text)
        self.assertIn("❌ DOWNLOAD_BUTTON: 0/0", text)
        self.assertIn("Omni 1.2 Flash · Veo 3.1 - Lite", text)
        self.assertIn("Thanh Độ dài: 0..7", text)
        self.assertIn("✅ Mở ô video → trang chi tiết", text)
        self.assertIn("1080p Đã tăng độ phân giải (khoá)", text)
        self.assertIn("Bắt đầu tạo", text)
        self.assertNotIn("example.com", text)
        self.assertNotIn("Ai Đó", text)

    def test_redact_masks_emails_everywhere(self) -> None:
        redacted = flow_probe.redact({"a": ["mail me: x.y+z@gmail.com"], "b": {"c": "no mail"}, "n": 3})
        self.assertEqual(redacted, {"a": ["mail me: <email>"], "b": {"c": "no mail"}, "n": 3})


class FlowCheckCommandTests(unittest.TestCase):
    def test_sends_summary_screenshots_and_report(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            shot = Path(tmp) / "probe.png"
            shot.write_bytes(b"png")
            report_file = Path(tmp) / "probe.json"
            report_file.write_text("{}", encoding="utf-8")
            report = {**REPORT, "screenshots": [str(shot)], "report_file": str(report_file)}
            status = MagicMock(edit_text=AsyncMock())
            message = SimpleNamespace(
                reply_text=AsyncMock(return_value=status), reply_media_group=AsyncMock(),
                reply_document=AsyncMock(),
            )

            async def scenario():
                with patch.object(flowcheck_bot, "_run_probe", return_value=report) as run:
                    await flowcheck_bot.handle(message, ["G"])
                    await asyncio.gather(*list(flowcheck_bot._background_tasks))
                return run

            run = asyncio.run(scenario())
        run.assert_called_once_with("g")
        self.assertIn("Omni 1.2 Flash", status.edit_text.await_args.args[0])
        self.assertEqual(len(message.reply_media_group.await_args.args[0]), 1)
        message.reply_document.assert_awaited_once()
        self.assertFalse(flowcheck_bot._running)

    def test_probe_error_is_reported(self) -> None:
        status = MagicMock(edit_text=AsyncMock())
        message = SimpleNamespace(reply_text=AsyncMock(return_value=status))

        async def scenario():
            with patch.object(flowcheck_bot, "_run_probe", side_effect=RuntimeError("hết phiên")):
                await flowcheck_bot.handle(message, ["a"])
                await asyncio.gather(*list(flowcheck_bot._background_tasks))

        asyncio.run(scenario())
        self.assertIn("hết phiên", status.edit_text.await_args.args[0])
        self.assertFalse(flowcheck_bot._running)


class _FakeYDL:
    calls: list[dict] = []
    error: Exception | None = None

    def __init__(self, options):
        self.options = options
        _FakeYDL.calls.append(options)

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def extract_info(self, url, download):
        if _FakeYDL.error:
            raise _FakeYDL.error
        path = Path(self.options["outtmpl"].replace("%(extractor_key)s", "TikTok")
                    .replace("%(id)s", "77").replace("%(ext)s", "mp4"))
        path.write_bytes(b"mp4")
        return {"id": "77", "title": "t", "requested_downloads": [{"filepath": str(path)}]}

    def prepare_filename(self, info):
        return ""


class DownloadVideoTests(unittest.TestCase):
    def setUp(self) -> None:
        _FakeYDL.calls, _FakeYDL.error = [], None
        self.fake = SimpleNamespace(YoutubeDL=_FakeYDL, utils=SimpleNamespace(DownloadError=ValueError))

    def test_downloads_whole_video_as_mp4(self) -> None:
        with tempfile.TemporaryDirectory() as tmp, patch.object(link_transcriber, "_yt_dlp", return_value=self.fake):
            path, info = link_transcriber.download_video("https://www.tiktok.com/@a/video/77", Path(tmp))
            self.assertEqual(path.name, "link_TikTok_77.mp4")
            self.assertTrue(path.is_file())
        options = _FakeYDL.calls[0]
        self.assertEqual(options["merge_output_format"], "mp4")
        self.assertIn("h264", options["format"])
        self.assertTrue(options["noplaylist"])

    def test_download_error_becomes_a_readable_message(self) -> None:
        _FakeYDL.error = ValueError("ERROR: This video is private")
        with tempfile.TemporaryDirectory() as tmp, patch.object(link_transcriber, "_yt_dlp", return_value=self.fake):
            with self.assertRaises(link_transcriber.TranscribeError) as caught:
                link_transcriber.download_video("https://www.tiktok.com/@a/video/77", Path(tmp))
        self.assertIn("This video is private", str(caught.exception))


if __name__ == "__main__":
    unittest.main()
