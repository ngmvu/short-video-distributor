from __future__ import annotations

import tempfile
import unittest
from datetime import datetime
from pathlib import Path
from unittest.mock import MagicMock, patch

from core import idea_bank, social_harvester
from core.link_transcriber import TranscriptResult, VideoInfo


class SocialHarvesterTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        root = Path(self.tmp.name)
        self.patches = [
            patch.object(social_harvester, "SOURCES_FILE", root / "social_sources.json"),
            patch.object(social_harvester, "STORAGE_DIR", root),
            patch.object(idea_bank, "BANK_FILE", root / "idea_bank.json"),
            patch.object(idea_bank, "STORAGE_DIR", root),
            patch("core.storage.ensure_storage", lambda: None),
        ]
        for p in self.patches:
            p.start()

    def tearDown(self) -> None:
        for p in self.patches:
            p.stop()
        self.tmp.cleanup()

    def test_sources_add_remove_and_defaults(self) -> None:
        defaults = social_harvester.load_sources()
        self.assertTrue(any("kytuoikhi" in s for s in defaults))
        self.assertTrue(any("Bố Khỉ" in s for s in defaults))

        _, created = social_harvester.add_source("https://www.facebook.com/bokhi/reels/")
        self.assertTrue(created)
        _, created_again = social_harvester.add_source("https://www.facebook.com/bokhi/reels/")
        self.assertFalse(created_again)
        self.assertEqual(social_harvester.load_sources()[0], "https://www.facebook.com/bokhi/reels/")
        self.assertTrue(social_harvester.remove_source("https://www.facebook.com/bokhi/reels/"))

    def test_telegram_sources_menu_add_by_message_delete_and_scan(self) -> None:
        import asyncio
        from types import SimpleNamespace
        from unittest.mock import AsyncMock

        from core.tele import idea_bank_bot

        idea_bank_bot.cancel(9)
        message = SimpleNamespace(chat_id=9, reply_text=AsyncMock())

        def query(data: str) -> SimpleNamespace:
            return SimpleNamespace(
                data=f"kho:{data}", message=message, answer=AsyncMock(), edit_message_text=AsyncMock(),
            )

        # /y nguon <link> adds; plain words become a YouTube keyword search (no link needed)
        with patch.object(social_harvester, "_probe", return_value=3):
            asyncio.run(idea_bank_bot.handle_command(message, ["nguon", "https://www.tiktok.com/@khihai"]))
        self.assertIn("✅ Đã thêm: 🎵 TikTok @khihai", message.reply_text.await_args.args[0])
        asyncio.run(idea_bank_bot.handle_command(message, ["nguon", "khỉ", "làm", "thơ,", "x"]))
        self.assertIn("≥ 3 ký tự", message.reply_text.await_args.args[0])  # "x" is too short
        self.assertIn("🔎 khỉ làm thơ (tìm trên YouTube)", message.reply_text.await_args.args[0])

        # ➕ Thêm nguồn → the next message is taken as sources (one per line)
        asyncio.run(idea_bank_bot.handle_callback(query("srcadd")))
        with patch.object(social_harvester, "_list_facebook_reels", return_value=["1", "2"]):
            consumed = asyncio.run(idea_bank_bot.handle_text(
                message, "https://www.facebook.com/bokhi/reels/\nkhỉ sợ vợ"))
        self.assertTrue(consumed)
        self.assertEqual(
            social_harvester.custom_sources(),
            ["ytsearch30:khỉ sợ vợ", "https://www.facebook.com/bokhi/reels/",
             "ytsearch30:khỉ làm thơ", "https://www.tiktok.com/@khihai"],
        )
        self.assertFalse(idea_bank_bot.is_waiting(9))

        # ✖️ 1 removes the first custom source
        asyncio.run(idea_bank_bot.handle_callback(query("srcdel:0")))
        self.assertNotIn("ytsearch30:khỉ sợ vợ", social_harvester.custom_sources())

        # /y quet 2 starts a harvest of 2 (capped at MAX_HARVEST)
        with patch.object(idea_bank_bot, "start_social_harvest", AsyncMock()) as start:
            asyncio.run(idea_bank_bot.handle_command(message, ["quet", "2"]))
            asyncio.run(idea_bank_bot.handle_callback(query("social:1")))
        self.assertEqual([c.args[1] for c in start.await_args_list], [2, 1])

    def test_channel_names_resolve_to_youtube_tiktok_facebook_sources(self) -> None:
        def probe(url: str, platform: str, count: int = 3) -> int:
            return 0 if url.endswith("/shorts") and "UCnoShorts" in url else 3

        channels = [("https://www.youtube.com/channel/UCkytuoi", "Kỳ Tuổi Khỉ")]
        with patch.object(social_harvester, "_probe", side_effect=probe), \
                patch.object(social_harvester, "_search_youtube_channels", return_value=channels) as search, \
                patch.object(social_harvester, "_list_facebook_reels", return_value=["111"]):
            self.assertEqual(
                social_harvester.resolve_source("yt Kỳ Tuổi Khỉ"),
                ("https://www.youtube.com/channel/UCkytuoi/shorts", "▶️ YouTube Kỳ Tuổi Khỉ"),
            )
            search.assert_called_once_with("Kỳ Tuổi Khỉ")
            self.assertEqual(
                social_harvester.resolve_source("youtube @kytuoikhi")[0], "https://www.youtube.com/@kytuoikhi/shorts"
            )
            self.assertEqual(  # no Shorts tab → falls back to the Videos tab
                social_harvester.resolve_source("yt https://www.youtube.com/channel/UCnoShorts")[0],
                "https://www.youtube.com/channel/UCnoShorts/videos",
            )
            self.assertEqual(
                social_harvester.resolve_source("tt @khihai"), ("https://www.tiktok.com/@khihai", "🎵 TikTok @khihai")
            )
            self.assertEqual(
                social_harvester.resolve_source("fb bokhi"),
                ("https://www.facebook.com/bokhi/reels/", "📘 Facebook bokhi"),
            )
            self.assertEqual(  # a page link → its Reels tab
                social_harvester.resolve_source("https://www.facebook.com/bokhi")[0],
                "https://www.facebook.com/bokhi/reels/",
            )
            for bad, hint in [("@khihai", "Ghi rõ nền tảng"), ("tt Khỉ Hài", "ID kênh"), ("fb Bố Khỉ", "tên trang")]:
                with self.assertRaises(ValueError) as caught:
                    social_harvester.resolve_source(bad)
                self.assertIn(hint, str(caught.exception))
            source, label, created = social_harvester.add_resolved_source("yt Kỳ Tuổi Khỉ")
        self.assertTrue(created)
        self.assertEqual(social_harvester.describe_source(source), "▶️ YouTube Kỳ Tuổi Khỉ")  # label is kept

        with patch.object(social_harvester, "_probe", return_value=0):
            with self.assertRaises(ValueError):
                social_harvester.resolve_source("tt @khongtontai")
        with patch.object(social_harvester, "_list_facebook_reels", return_value=[]):
            with self.assertRaises(ValueError) as caught:
                social_harvester.resolve_source("fb trangkin")
            self.assertIn("đăng nhập", str(caught.exception))

    def test_discover_reads_a_facebook_page_reels_tab(self) -> None:
        with patch.object(social_harvester, "_list_facebook_reels", return_value=["111", "222"]):
            found = social_harvester.discover_video_links(["https://www.facebook.com/bokhi/reels/"])
        self.assertEqual(
            [v.url for v in found], ["https://www.facebook.com/reel/111", "https://www.facebook.com/reel/222"]
        )
        self.assertEqual({v.platform for v in found}, {"facebook"})

    def test_daily_auto_scan_runs_once_after_the_set_time_and_reports(self) -> None:
        import asyncio
        from types import SimpleNamespace
        from unittest.mock import AsyncMock

        from core.tele import idea_bank_bot

        self.assertTrue(social_harvester.load_auto()["enabled"])  # on by default, 02:00, 3 ideas
        message = SimpleNamespace(chat_id=9, reply_text=AsyncMock())
        asyncio.run(idea_bank_bot.handle_command(message, ["tudong", "on", "06:30", "5"]))
        self.assertEqual(
            {k: social_harvester.load_auto()[k] for k in ("enabled", "time", "count")},
            {"enabled": True, "time": "06:30", "count": 5},
        )

        bot = SimpleNamespace(send_message=AsyncMock())
        harvested = [{"text": "Chú bắt khỉ rửa bát", "meta": {"title": "Khỉ rửa bát", "platform": "youtube"}}]

        async def run(now: datetime) -> bool:
            started = await idea_bank_bot.auto_harvest_tick(bot, now)
            await asyncio.gather(*list(idea_bank_bot._background_tasks))
            return started

        with patch.object(social_harvester, "harvest_ideas_from_social", return_value=harvested) as harvest, \
                patch.object(idea_bank_bot, "get_setting", return_value="123"):
            self.assertFalse(asyncio.run(run(datetime(2026, 12, 5, 6, 0))))   # before 06:30
            self.assertTrue(asyncio.run(run(datetime(2026, 12, 5, 6, 31))))
            self.assertFalse(asyncio.run(run(datetime(2026, 12, 5, 9, 0))))   # once a day
            asyncio.run(idea_bank_bot.handle_command(message, ["tudong", "off"]))
            self.assertFalse(asyncio.run(run(datetime(2026, 12, 6, 7, 0))))   # turned off
        harvest.assert_called_once_with(5)
        self.assertIn("Chú bắt khỉ rửa bát", bot.send_message.await_args.kwargs["text"])
        self.assertEqual(bot.send_message.await_args.kwargs["chat_id"], "123")

    def test_discover_ranks_monkey_comedy_and_filters_seen_long_sensitive(self) -> None:
        fake_ydl = MagicMock()
        fake_ydl.__enter__.return_value = fake_ydl
        fake_ydl.extract_info.return_value = {
            "entries": [
                {"id": "v1", "title": "Tin tai nạn giao thông", "duration": 25, "view_count": 99999},
                {"id": "v2", "title": "Bố khỉ tấu hài sợ vợ", "duration": 28, "view_count": 50000},
                {"id": "v3", "title": "Video quá dài", "duration": 600, "view_count": 100000},
                {"id": "v4", "title": "Đã xem rồi", "duration": 20, "view_count": 80000},
            ]
        }
        fake_mod = MagicMock()
        fake_mod.YoutubeDL.return_value = fake_ydl
        with patch("core.link_transcriber._yt_dlp", return_value=fake_mod):
            found = social_harvester.discover_video_links(
                sources=["https://www.youtube.com/@kytuoikhi/shorts"],
                seen_ids={"v4"},
            )
        self.assertEqual(len(found), 1)
        self.assertEqual(found[0].video_id, "v2")
        self.assertEqual(found[0].url, "https://www.youtube.com/shorts/v2")

    def test_harvest_transcribes_voice_and_adds_to_idea_bank(self) -> None:
        candidate = social_harvester.DiscoveredVideo(
            platform="youtube",
            url="https://www.youtube.com/shorts/abc123",
            video_id="abc123",
            title="Khỉ nhà thơ: Thương thay số phận đàn ông",
            uploader="Kỳ Tuổi Khỉ",
            duration=30,
            view_count=45000,
            source="https://www.youtube.com/@kytuoikhi/shorts",
            relevance_score=55,
        )
        transcript_res = TranscriptResult(
            video=VideoInfo("youtube", candidate.url, video_id="abc123", title=candidate.title, uploader="Kỳ Tuổi Khỉ"),
            segments=[{"text": "Ra đường làm hổ"}, {"text": "Về nhà vợ quát hóa mèo"}],
        )
        with patch.object(social_harvester, "discover_video_links", return_value=[candidate]), \
                patch("core.link_transcriber.transcribe_link", return_value=transcript_res) as transcribe, \
                patch("core.link_transcriber.release_whisper_models"), \
                patch("core.gemini.idea_generator.extract_situation_from_video",
                      return_value="Chú khoe không sợ vợ, khỉ đọc thơ bóc mẽ ngay tại tiệm") as extract:
            added = social_harvester.harvest_ideas_from_social(limit=1)

        transcribe.assert_called_once()
        extract.assert_called_once_with(candidate.title, "Ra đường làm hổ Về nhà vợ quát hóa mèo")
        self.assertEqual(len(added), 1)
        self.assertEqual(added[0]["source"], "link")
        self.assertEqual(added[0]["meta"]["platform"], "youtube")

        # choose_topic picks the harvested social idea (not Google Trends)
        topic = idea_bank.choose_topic(datetime(2026, 12, 5, 19, 0))
        self.assertEqual(topic["source"], "link")
        self.assertIn("khỉ đọc thơ bóc mẽ", topic["topic"])


if __name__ == "__main__":
    unittest.main()
