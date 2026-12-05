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
