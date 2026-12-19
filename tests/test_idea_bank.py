from __future__ import annotations

import asyncio
import tempfile
import unittest
from datetime import date
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

from core import idea_bank
from core.link_transcriber import TranscriptResult, VideoInfo
from core.tele import idea_bank_bot
from core.trend_radar import TrendSignal


def _signal(title: str, fit: int) -> TrendSignal:
    return TrendSignal(title, "1000+", "", "", (), 1, fit, "")


class IdeaBankTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        root = Path(self.tmp.name)
        self.patches = [
            patch.object(idea_bank, "BANK_FILE", root / "idea_bank.json"),
            patch.object(idea_bank, "STORAGE_DIR", root),
            patch("core.storage.ensure_storage", lambda: None),
        ]
        for p in self.patches:
            p.start()
        idea_bank_bot._waiting.clear()

    def tearDown(self) -> None:
        for p in self.patches:
            p.stop()
        self.tmp.cleanup()

    def test_order_user_then_link_then_trend_and_duplicates(self) -> None:
        idea_bank.add("trend 1", "trend")
        idea_bank.add("tình huống từ video", "link", {"url": "https://vt.tiktok.com/x/"})
        idea_bank.add("Ý của tôi", "user")
        _, created = idea_bank.add("  ý CỦA toi!! ", "user")  # same text, other case/accents
        self.assertFalse(created)
        _, created = idea_bank.add("khác chữ", "link", {"url": "https://vt.tiktok.com/x/"})
        self.assertFalse(created)  # same video link
        self.assertEqual([e["source"] for e in idea_bank.unused()], ["user", "link", "trend"])

        first = idea_bank.unused()[0]
        idea_bank.mark_used(first["id"], "2026-11-22 19:00")
        self.assertEqual(idea_bank.stats()["total"], 2)
        self.assertTrue(idea_bank.remove(idea_bank.unused()[0]["id"]))
        self.assertEqual([e["source"] for e in idea_bank.unused()], ["trend"])

    def test_choose_topic_refills_one_fitting_trend_when_empty(self) -> None:
        with patch.object(idea_bank, "refill_from_social", return_value=[]), \
                patch("core.trend_radar.get_trend_signals",
                      return_value=[_signal("Bóng đá U23", 0), _signal("Giá xăng tăng", 25)]):
            topic = idea_bank.choose_topic(__import__("datetime").datetime(2026, 11, 23, 19))
        self.assertEqual(topic["source"], "trend")
        self.assertIn("Giá xăng tăng", topic["topic"])
        self.assertNotIn("U23", topic["topic"])

    def test_seasonal_hints(self) -> None:
        self.assertIn("Tết", idea_bank.seasonal_hint(date(2027, 1, 25)))
        self.assertIn("Black Friday", idea_bank.seasonal_hint(date(2026, 11, 25)))  # BF 2026 = 27/11
        self.assertIn("Noel", idea_bank.seasonal_hint(date(2026, 12, 22)))
        self.assertEqual(idea_bank.seasonal_hint(date(2026, 7, 15)), "")

    def test_bot_adds_typed_idea_and_link_situation(self) -> None:
        message = MagicMock()
        message.chat_id = 42
        message.reply_text = AsyncMock()

        asyncio.run(idea_bank_bot.handle_command(message, ["Có", "tiền", "thì", "sợ", "mất"]))
        self.assertEqual(idea_bank.unused()[0]["text"], "Có tiền thì sợ mất")

        # not in add mode → ordinary chat text is left to other handlers
        self.assertFalse(asyncio.run(idea_bank_bot.handle_text(message, "xin chào")))

        result = TranscriptResult(
            video=VideoInfo("tiktok", "https://vt.tiktok.com/abc/", title="Video hot", view_count=5),
            segments=[{"text": "câu một"}, {"text": "câu hai"}],
        )

        async def scenario() -> None:
            idea_bank_bot._waiting.add("42")
            self.assertTrue(await idea_bank_bot.handle_text(message, "https://vt.tiktok.com/abc/"))
            await asyncio.gather(*idea_bank_bot._background_tasks)

        with patch("core.link_transcriber.transcribe_links", return_value=[result]), \
                patch("core.gemini.idea_generator.extract_situation_from_video",
                      return_value="Chú khoe xe mới, khỉ hỏi giá") as extract:
            asyncio.run(scenario())
        extract.assert_called_once_with("Video hot", "câu một câu hai")
        link_entry = [e for e in idea_bank.unused() if e["source"] == "link"][0]
        self.assertEqual(link_entry["text"], "Chú khoe xe mới, khỉ hỏi giá")
        self.assertEqual(link_entry["meta"]["url"], "https://vt.tiktok.com/abc/")

    def test_harvest_sends_approve_cards_and_gen_calls_gemini(self) -> None:
        entry, _ = idea_bank.add(
            "Chú khoe không sợ vợ, khỉ đọc thơ bóc mẽ",
            "link",
            {"url": "https://youtube.com/shorts/1", "title": "Khỉ nhà thơ", "platform": "youtube"},
        )
        message = MagicMock()
        message.chat_id = 42
        message.reply_text = AsyncMock()
        with patch("core.social_harvester.harvest_ideas_from_social", return_value=[entry]):
            asyncio.run(idea_bank_bot._run_social_harvest_job(message, limit=1))

        message.reply_text.assert_awaited_once()
        sent_kwargs = message.reply_text.await_args.kwargs
        buttons = [b for row in sent_kwargs["reply_markup"].inline_keyboard for b in row]
        self.assertEqual(buttons[0].callback_data, f"kho:gen:{entry['id']}")
        self.assertEqual(buttons[1].callback_data, f"kho:skip:{entry['id']}")

        query = MagicMock()
        query.data = f"kho:gen:{entry['id']}"
        query.message = message
        query.answer = AsyncMock()
        query.edit_message_text = AsyncMock()
        query.get_bot.return_value = MagicMock()
        fake_ideas = [{"title": "Thơ sợ vợ", "scenes": []}]
        with patch("core.antigravity_bridge.script_writer_mode", return_value="gemini"), \
                patch("core.gemini.idea_generator.generate_skill_ideas", return_value=fake_ideas) as gen, \
                patch("core.tele.approval_bot.send_draft_ideas", new_callable=AsyncMock) as send_drafts:
            asyncio.run(idea_bank_bot.handle_callback(query))

        gen.assert_called_once_with(entry["text"], 1)
        send_drafts.assert_awaited_once()
        self.assertEqual(idea_bank.stats()["total"], 0)  # marked used after approval

    def test_best_content_cards_make_the_video_right_away(self) -> None:
        entry, _ = idea_bank.add(
            "Khỉ đi chợ trả giá bằng thơ",
            "link",
            {"url": "https://www.tiktok.com/@a/video/1", "title": "Khỉ trả giá", "platform": "tiktok",
             "views": 1_250_000, "likes": 98_000, "comments": 4_100, "age_days": 2.4, "viral_score": 87.5},
        )
        message = MagicMock()
        message.chat_id = 42
        message.reply_text = AsyncMock()
        with patch("core.antigravity_bridge.script_writer_mode", return_value="gemini"), \
                patch("core.social_harvester.find_best_content", return_value=[entry]) as best:
            asyncio.run(idea_bank_bot._run_best_content_job(message))
        best.assert_called_once()
        self.assertFalse(best.call_args.args[3])  # Gemini writer → Gemini extracts the situation
        card = message.reply_text.await_args_list[-1]
        text = card.args[0]
        self.assertIn("🏆 #1", text)
        self.assertIn("87.5/100", text)
        self.assertIn("👁 1.2M", text)
        self.assertIn("❤️ 98K", text)
        self.assertIn("💬 4.1K", text)
        self.assertIn("2 ngày trước", text)
        buttons = [b.callback_data for row in card.kwargs["reply_markup"].inline_keyboard for b in row]
        self.assertEqual(buttons, [f"kho:make:{entry['id']}", f"kho:gen:{entry['id']}", f"kho:skip:{entry['id']}"])

        query = MagicMock()
        query.data = f"kho:make:{entry['id']}"
        query.message = message
        query.answer = AsyncMock()
        query.edit_message_text = AsyncMock()
        query.get_bot.return_value = MagicMock()
        with patch("core.antigravity_bridge.script_writer_mode", return_value="gemini"), \
                patch("core.gemini.idea_generator.generate_skill_ideas", return_value=[{"title": "x", "scenes": []}]), \
                patch("core.tele.approval_bot.send_draft_ideas", new_callable=AsyncMock) as send_drafts:
            asyncio.run(idea_bank_bot.handle_callback(query))
        self.assertTrue(send_drafts.await_args.kwargs["auto_produce"])
        self.assertIn("hàng đợi tạo video", query.edit_message_text.await_args_list[-1].args[0])

    def test_empty_best_scan_says_so(self) -> None:
        message = MagicMock()
        message.reply_text = AsyncMock()
        with patch("core.social_harvester.find_best_content", return_value=[]):
            asyncio.run(idea_bank_bot._run_best_content_job(message))
        self.assertIn("Không còn video", message.reply_text.await_args.args[0])


if __name__ == "__main__":
    unittest.main()
