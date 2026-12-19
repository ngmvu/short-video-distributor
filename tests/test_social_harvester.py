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

        # the sources panel hands "scan now" and "back" to 🗓 Lịch đăng
        buttons = [b.callback_data for row in idea_bank_bot.sources_markup().inline_keyboard for b in row]
        self.assertIn("lich:scan", buttons)
        self.assertIn("lich:show", buttons)

        # ✖️ by source key (current buttons)
        key = social_harvester.source_key("https://www.facebook.com/bokhi/reels/")
        asyncio.run(idea_bank_bot.handle_callback(query(f"srcdel:{key}")))
        self.assertNotIn("https://www.facebook.com/bokhi/reels/", social_harvester.custom_sources())

    def test_sources_can_be_turned_off_including_defaults_but_not_all(self) -> None:
        import asyncio
        from types import SimpleNamespace
        from unittest.mock import AsyncMock

        from core.tele import idea_bank_bot

        message = SimpleNamespace(chat_id=9, reply_text=AsyncMock())

        def press(data: str) -> SimpleNamespace:
            q = SimpleNamespace(data=f"kho:{data}", message=message, answer=AsyncMock(), edit_message_text=AsyncMock())
            asyncio.run(idea_bank_bot.handle_callback(q))
            return q

        sources = social_harvester.load_sources()
        default = sources[0]
        press(f"srcon:{social_harvester.source_key(default)}")  # turn a default source off
        self.assertNotIn(default, social_harvester.active_sources())
        self.assertIn("⬜ 1.", idea_bank_bot.sources_text())
        with patch("core.link_transcriber._yt_dlp") as ydl:
            ydl.return_value.YoutubeDL.return_value.__enter__.return_value.extract_info.return_value = {"entries": []}
            social_harvester.discover_video_links()
            read = [c.args[0] for c in ydl.return_value.YoutubeDL.return_value.__enter__.return_value.extract_info.call_args_list]
        self.assertNotIn(default, read)  # a scan skips turned-off sources
        self.assertEqual(len(read), len(sources) - 1)
        press(f"srcon:{social_harvester.source_key(default)}")  # back on
        self.assertIn(default, social_harvester.active_sources())

        for source in sources[1:]:
            social_harvester.set_source_enabled(source, False)
        refused = press(f"srcon:{social_harvester.source_key(default)}")  # the last one stays on
        self.assertTrue(refused.answer.call_args.kwargs.get("show_alert"))
        self.assertEqual(social_harvester.active_sources(), [default])

    def test_scanned_videos_are_not_scanned_again(self) -> None:
        def video(n: int) -> social_harvester.DiscoveredVideo:
            return social_harvester.DiscoveredVideo(
                platform="youtube", url=f"https://www.youtube.com/shorts/v{n}", video_id=f"v{n}",
                title=f"Khỉ tấu hài {n}", source="ytsearch30:khỉ", relevance_score=50,
            )

        def ok(url: str, **_: object) -> TranscriptResult:
            return TranscriptResult(video=VideoInfo("youtube", url, video_id=url[-2:], title="Khỉ"),
                                    segments=[{"text": f"lời {url[-2:]}"}])

        bad = TranscriptResult(video=VideoInfo("youtube", "u", title=""), segments=[], error="403")
        situations = {"lời v1": "", "lời v2": "Khỉ chọc chú chuyện tiền điện"}  # v1: not funny
        transcripts = {"https://www.youtube.com/shorts/v3": bad}
        with patch.object(social_harvester, "discover_video_links", return_value=[video(1), video(2), video(3)]), \
                patch("core.link_transcriber.transcribe_link",
                      side_effect=lambda url, **kw: transcripts.get(url) or ok(url)), \
                patch("core.link_transcriber.release_whisper_models"), \
                patch("core.gemini.idea_generator.extract_situation_from_video",
                      side_effect=lambda title, text: situations[text]):
            added = social_harvester.harvest_ideas_from_social(limit=3)
        self.assertEqual([e["text"] for e in added], ["Khỉ chọc chú chuyện tiền điện"])
        seen = social_harvester.load_seen()
        self.assertEqual(
            {k: v["outcome"] for k, v in seen.items()},
            {"youtube:v1": "no_comedy", "youtube:v2": "added", "youtube:v3": "error"},
        )
        skip = social_harvester.scanned_keys()
        self.assertIn("youtube:v1", skip)  # rejected → never again
        self.assertIn("https://www.youtube.com/shorts/v2", skip)
        self.assertNotIn("youtube:v3", skip)  # one error → retried once more
        social_harvester.mark_seen(video(3), "error")
        self.assertIn("youtube:v3", social_harvester.scanned_keys())  # second error → skipped

        # discovery drops what was already processed
        fake_ydl = MagicMock()
        fake_ydl.YoutubeDL.return_value.__enter__.return_value.extract_info.return_value = {"entries": [
            {"id": f"v{n}", "url": f"https://www.youtube.com/shorts/v{n}", "title": f"Khỉ tấu hài {n}"}
            for n in (1, 2, 3, 4)
        ]}
        with patch("core.link_transcriber._yt_dlp", return_value=fake_ydl):
            found = social_harvester.discover_video_links(["ytsearch30:khỉ"])
        self.assertEqual([v.video_id for v in found], ["v4"])
        self.assertEqual(social_harvester.clear_seen(), 3)
        self.assertEqual(social_harvester.scanned_keys(), set())

    def test_viral_score_prefers_fresh_videos_people_react_to(self) -> None:
        def video(**kw: object) -> social_harvester.DiscoveredVideo:
            return social_harvester.DiscoveredVideo(
                platform="tiktok", url="https://www.tiktok.com/@a/video/1", video_id="1", title="Khỉ",
                relevance_score=30, **kw,
            )

        score = social_harvester.compute_viral_score
        viral = video(view_count=200_000, like_count=30_000, comment_count=2_000, age_days=3)
        old_big = video(view_count=2_000_000, like_count=10_000, comment_count=100, age_days=400)
        flat = video(view_count=200_000, like_count=500, comment_count=5, age_days=3)
        self.assertGreater(score(viral), score(old_big))
        self.assertGreater(score(viral), score(flat))
        self.assertLessEqual(score(viral), 100)
        self.assertGreater(score(video(like_count=900, comment_count=50)), score(video()))  # no view count (FB)

    def test_find_best_content_ranks_by_fetched_stats(self) -> None:
        from dataclasses import replace

        def video(n: int) -> social_harvester.DiscoveredVideo:
            return social_harvester.DiscoveredVideo(
                platform="facebook", url=f"https://www.facebook.com/reel/{n}", video_id=str(n),
                title=f"Khỉ tấu hài {n}", source="https://www.facebook.com/bokhi/reels/", relevance_score=40,
            )

        stats = {  # n → (views, likes, comments, age_days)
            "1": (5_000, 50, 2, 300.0),
            "2": (800_000, 90_000, 6_000, 1.0),
            "3": (120_000, 9_000, 400, 10.0),
            "4": (10, 0, 0, 5.0),
        }

        def fetch(v: social_harvester.DiscoveredVideo) -> social_harvester.DiscoveredVideo:
            views, likes, comments, age = stats[v.video_id]
            return replace(v, view_count=views, like_count=likes, comment_count=comments, age_days=age)

        def ok(url: str, **_: object) -> TranscriptResult:
            return TranscriptResult(video=VideoInfo("facebook", url, video_id=url[-1], title="Khỉ"),
                                    segments=[{"text": f"lời {url[-1]}"}])

        with patch.object(social_harvester, "sources_for_platform", return_value=["fb"]), \
                patch.object(social_harvester, "discover_video_links",
                             return_value=[video(1), video(2), video(3), video(4)]), \
                patch.object(social_harvester, "_fetch_stats", side_effect=fetch), \
                patch("core.link_transcriber.transcribe_link", side_effect=lambda url, **kw: ok(url)), \
                patch("core.link_transcriber.release_whisper_models"), \
                patch("core.gemini.idea_generator.extract_situation_from_video",
                      side_effect=lambda title, text: f"Tình huống {text}"):
            best = social_harvester.find_best_content(top_n=2)
        self.assertEqual([e["meta"]["video_id"] for e in best], ["2", "3"])
        self.assertEqual(best[0]["meta"]["likes"], 90_000)
        self.assertGreater(best[0]["meta"]["viral_score"], best[1]["meta"]["viral_score"])
        # only the two winners were transcribed; the others stay unscanned for later
        self.assertEqual(set(social_harvester.load_seen()), {"facebook:2", "facebook:3"})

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

    def test_whole_pasted_facebook_links_resolve_to_the_page_reels(self) -> None:
        share = "https://m.facebook.com/bokhi.official?mibextid=x"
        cases = {
            "https://www.facebook.com/bokhi?mibextid=ZbWKwL": "https://www.facebook.com/bokhi/reels/",
            "facebook.com/bokhi": "https://www.facebook.com/bokhi/reels/",
            "https://web.facebook.com/bokhi/": "https://www.facebook.com/bokhi/reels/",
            "https://fb.com/bokhi": "https://www.facebook.com/bokhi/reels/",
            "https://www.facebook.com/profile.php?id=100012345678&mibextid=abc":
                "https://www.facebook.com/profile.php?id=100012345678&sk=reels_tab",
            "https://www.facebook.com/people/Bo-Khi-Hai/100083123456789/":
                "https://www.facebook.com/profile.php?id=100083123456789&sk=reels_tab",
            "https://www.facebook.com/share/1AbCdEfGh/": "https://www.facebook.com/bokhi.official/reels/",
        }
        with patch.object(social_harvester, "_list_facebook_reels", return_value=["1"]), \
                patch.object(social_harvester, "_resolve_facebook_share", return_value=share):
            for pasted, expected in cases.items():
                self.assertEqual(social_harvester.resolve_source(pasted)[0], expected, pasted)
            self.assertEqual(
                social_harvester.resolve_source("https://www.facebook.com/profile.php?id=100012345678")[1],
                "📘 Facebook (ID 100012345678)",
            )
            for one_video in ("https://www.facebook.com/reel/123456789012", "https://www.facebook.com/share/r/1XyZ/"):
                with self.assertRaises(ValueError) as caught:
                    social_harvester.resolve_source(one_video)
                self.assertIn("link 1 video", str(caught.exception))
        with patch.object(social_harvester, "_resolve_facebook_share", return_value=None):
            with self.assertRaises(ValueError) as caught:
                social_harvester.resolve_source("https://www.facebook.com/share/1AbCdEfGh/")
            self.assertIn("copy link", str(caught.exception))

    def test_discover_reads_a_facebook_page_reels_tab(self) -> None:
        with patch.object(social_harvester, "_list_facebook_reels", return_value=["111", "222"]):
            found = social_harvester.discover_video_links(["https://www.facebook.com/bokhi/reels/"])
        self.assertEqual(
            [v.url for v in found], ["https://www.facebook.com/reel/111", "https://www.facebook.com/reel/222"]
        )
        self.assertEqual({v.platform for v in found}, {"facebook"})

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

    def test_slot_topic_order_typed_idea_then_fresh_scan_then_leftovers(self) -> None:
        when = datetime(2026, 12, 5, 19, 0)
        old, _ = idea_bank.add("tình huống quét hôm qua", "link", {"url": "https://y.com/1"})
        mine, _ = idea_bank.add("Ý chú tự gõ", "user")
        fresh, _ = idea_bank.add("Chú khoe không sợ vợ, khỉ bóc mẽ", "link",
                                 {"url": "https://y.com/2", "platform": "youtube", "uploader": "Kỳ Tuổi Khỉ"})
        with patch.object(idea_bank, "refill_from_social", return_value=[fresh]) as scan:
            self.assertEqual(idea_bank.choose_topic(when)["entry_id"], mine["id"])  # your typed idea first
            scan.assert_not_called()
            topic = idea_bank.choose_topic(when, force_scan=True)  # 🐒 Quét & viết ngay
        self.assertEqual(topic["entry_id"], fresh["id"])
        self.assertEqual(topic["label"], "🐒 Vừa quét (youtube · Kỳ Tuổi Khỉ)")
        idea_bank.mark_used(mine["id"], "x")
        with patch.object(idea_bank, "refill_from_social", return_value=[fresh]):
            self.assertEqual(idea_bank.choose_topic(when)["entry_id"], fresh["id"])  # no typed idea → scan
        with patch.object(idea_bank, "refill_from_social", return_value=[]):
            self.assertEqual(idea_bank.choose_topic(when)["entry_id"], old["id"])  # nothing new → leftover

    def test_rank_best_balances_platforms_and_channels_fairly(self) -> None:
        from dataclasses import replace

        # 6 YouTube videos with high flat relevance/views vs 4 Facebook reels from 2 pages with empty flat metadata
        yt_candidates = [
            social_harvester.DiscoveredVideo(
                platform="youtube", url=f"https://www.youtube.com/shorts/yt{i}", video_id=f"yt{i}",
                title=f"Khỉ tấu hài {i}", source="https://www.youtube.com/@kytuoikhi/shorts",
                relevance_score=60, view_count=100_000 - i * 1_000,
            )
            for i in range(6)
        ]
        fb_candidates = [
            social_harvester.DiscoveredVideo(
                platform="facebook", url=f"https://www.facebook.com/reel/fb_a_{i}", video_id=f"fb_a_{i}",
                title="", source="https://www.facebook.com/pageA/reels/", relevance_score=10, view_count=0,
            )
            for i in range(2)
        ] + [
            social_harvester.DiscoveredVideo(
                platform="facebook", url=f"https://www.facebook.com/reel/fb_b_{i}", video_id=f"fb_b_{i}",
                title="", source="https://www.facebook.com/pageB/reels/", relevance_score=10, view_count=0,
            )
            for i in range(2)
        ]

        # With pool=4, balanced shortlist must take 2 FB (1 from pageA, 1 from pageB) + 2 YT
        shortlist = social_harvester._select_balanced_shortlist(yt_candidates + fb_candidates, pool=4)
        self.assertEqual(len(shortlist), 4)
        self.assertEqual(sum(1 for v in shortlist if v.platform == "facebook"), 2)
        self.assertEqual(sum(1 for v in shortlist if v.platform == "youtube"), 2)
        fb_sources = {v.source for v in shortlist if v.platform == "facebook"}
        self.assertEqual(fb_sources, {"https://www.facebook.com/pageA/reels/", "https://www.facebook.com/pageB/reels/"})

        # And if a Facebook reel has stronger fetched stats, it wins #1
        def fetch(v: social_harvester.DiscoveredVideo) -> social_harvester.DiscoveredVideo:
            if v.video_id == "fb_b_0":
                return replace(v, title="Khỉ sợ vợ", view_count=900_000, like_count=80_000, comment_count=5_000, age_days=1.0, relevance_score=40)
            return replace(v, view_count=50_000, like_count=500, comment_count=10, age_days=60.0)

        with patch.object(social_harvester, "_fetch_stats", side_effect=fetch):
            ranked = social_harvester.rank_best(yt_candidates + fb_candidates, pool=4)
        self.assertEqual(ranked[0].video_id, "fb_b_0")

    def test_refill_from_social_uses_viral_ranking_and_shows_score_in_label(self) -> None:
        when = datetime(2026, 12, 19, 18, 0)
        scored_entry, _ = idea_bank.add(
            "Khỉ trêu chú quên khóa cửa",
            "link",
            {"url": "https://www.facebook.com/reel/999", "platform": "facebook", "uploader": "PageA", "viral_score": 84.5},
        )
        with patch.object(social_harvester, "find_best_content", return_value=[scored_entry]) as best:
            got = idea_bank.refill_from_social(limit=1, skip_gemini_extract=True)
        best.assert_called_once_with(top_n=1, skip_gemini_extract=True)
        self.assertEqual(got, [scored_entry])

        with patch.object(idea_bank, "refill_from_social", return_value=[scored_entry]):
            topic = idea_bank.choose_topic(when, force_scan=True)
        self.assertEqual(topic["label"], "🐒 Vừa quét (facebook · PageA) · 🔥 84.5/100")


if __name__ == "__main__":
    unittest.main()
