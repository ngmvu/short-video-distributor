from __future__ import annotations

import asyncio
import json
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import core.storage as storage
from core import flow_runner
from core.tele import agent_bot

TRANSCRIPT = "[0:00] Sống một kiếp người bình an là được\n[0:05] Tiền ít tiền nhiều đủ ăn là được"


class AgentPromptTests(unittest.TestCase):
    def test_idea_and_prompt_match_the_flow_agent_style(self) -> None:
        idea = agent_bot.build_agent_idea(TRANSCRIPT)
        self.assertEqual(len(idea["scenes"]), 3)  # default
        self.assertEqual(idea["character_1"], {"ingredient": "@khi"})
        self.assertEqual(idea["character_2"], {"ingredient": "@nguoi"})
        self.assertEqual(idea["title"], "Agent - Sống một kiếp người bình an là được")
        self.assertEqual(
            flow_runner.simple_agent_prompt(idea),
            "Tạo 3 đoạn để ghép thành một video\n" + TRANSCRIPT,
        )
        # characters are ingredient chips (Flow "select nhân vật"), not typed into the text
        self.assertEqual(flow_runner._idea_character_tags(idea), ["@khi", "@nguoi"])
        self.assertEqual(flow_runner._generation_mode_for_idea(idea, "scene"), "agent")
        self.assertEqual(flow_runner._generation_mode_for_idea({"scenes": []}, "scene"), "scene")

    def test_count_from_text_and_missing_parts_after_account_switch(self) -> None:
        idea = agent_bot.build_agent_idea("Tạo 4 đoạn về khỉ hát\n" + TRANSCRIPT)
        self.assertEqual(len(idea["scenes"]), 4)
        self.assertEqual(len(agent_bot.build_agent_idea(TRANSCRIPT, 5)["scenes"]), 5)
        self.assertTrue(
            flow_runner.simple_agent_prompt(idea, [3, 4]).startswith(
                "Tạo 2 đoạn còn thiếu (đoạn 3, đoạn 4 trong tổng 4 đoạn) để ghép thành một video\n"
            )
        )

    def test_transcript_becomes_agent_prompt(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            (Path(tmp) / "0123456789abcdef.json").write_text(json.dumps({
                "title": "Khỉ hát quá hay",
                "segments": [{"start": 0, "text": " Sống một kiếp người "}, {"start": 65, "text": "Hát hay là được"}],
            }), encoding="utf-8")
            with patch("core.transcription.TRANSCRIPT_DIR", Path(tmp)):
                text, title = agent_bot.transcript_prompt("0123456789abcdef")
        self.assertEqual(text, "Video gốc: Khỉ hát quá hay\nLời thoại:\n[0:00] Sống một kiếp người\n[1:05] Hát hay là được")
        self.assertEqual(title, "Agent - Khỉ hát quá hay")
        with self.assertRaises(ValueError):
            agent_bot.transcript_prompt("../../etc")
        self.assertIsNone(agent_bot.transcript_markup(Path("x/not-a-digest.json")))
        button = agent_bot.transcript_markup(Path("x/0123456789abcdef.json")).inline_keyboard[0][0]
        self.assertEqual(button.callback_data, "agent:tr:0123456789abcdef")


class TranscribeResultButtonTests(unittest.TestCase):
    def test_each_transcribed_video_gets_an_agent_button(self) -> None:
        from core.link_transcriber import TranscriptResult, VideoInfo
        from core.tele import transcribe_bot

        ok = TranscriptResult(
            video=VideoInfo("facebook", "https://www.facebook.com/reel/1", title="Khỉ hát"),
            transcript_path=Path("t/0123456789abcdef.json"),
            segments=[{"start": 0, "text": "Hát hay là được"}],
        )
        failed = TranscriptResult(video=VideoInfo("tiktok", "https://vt.tiktok.com/x/"), error="private")
        message = SimpleNamespace(chat_id=1, reply_text=AsyncMock())
        with patch.object(transcribe_bot, "transcribe_links", return_value=[ok, failed]):
            asyncio.run(transcribe_bot._run_and_reply(message, ["a", "b"]))
        markups = [call.kwargs["reply_markup"] for call in message.reply_text.await_args_list]
        texts = [call.args[0] for call in message.reply_text.await_args_list]
        self.assertEqual(len(texts), 3)  # video 1, video 2 (error), summary
        self.assertEqual(markups[0].inline_keyboard[0][0].callback_data, "agent:tr:0123456789abcdef")
        self.assertIsNone(markups[1])  # no transcript → no Agent button
        self.assertIn("Xong", texts[2])


class AgentDraftTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        root = Path(self.tmp.name)
        self.drafts = root / "drafts.json"
        self.drafts.write_text("[]", encoding="utf-8")
        self.patches = [
            patch.object(storage, "DRAFTS_FILE", self.drafts),
            patch.object(agent_bot, "DRAFTS_FILE", self.drafts),
            patch.object(storage, "QUEUE_LOCK_FILE", root / "queue.lock"),
            patch.object(storage, "ensure_storage", lambda: None),
        ]
        for p in self.patches:
            p.start()
        agent_bot._waiting.clear()

    def tearDown(self) -> None:
        for p in self.patches:
            p.stop()
        self.tmp.cleanup()

    def test_menu_button_opens_paste_mode(self) -> None:
        from core.tele import approval_bot

        message = SimpleNamespace(chat_id=8, text="🤖 Agent", reply_text=AsyncMock())
        self.assertEqual(approval_bot.MENU_BUTTON_ACTIONS["🤖 Agent"], "agent_prompt")
        asyncio.run(approval_bot._run_menu_action(message, "agent_prompt"))
        self.assertTrue(agent_bot.is_waiting(8))
        self.assertIn("Flow Agent", message.reply_text.await_args.args[0])

    def test_paste_then_change_count_keeps_the_usual_create_buttons(self) -> None:
        message = SimpleNamespace(chat_id=7, text="/agent", reply_text=AsyncMock())
        asyncio.run(agent_bot.handle_command(message, []))
        self.assertTrue(agent_bot.is_waiting(7))
        self.assertTrue(asyncio.run(agent_bot.handle_text(message, TRANSCRIPT)))
        self.assertFalse(agent_bot.is_waiting(7))

        draft = json.loads(self.drafts.read_text(encoding="utf-8"))[0]
        self.assertEqual(draft["source"], "telegram_agent")
        markup = message.reply_text.await_args.kwargs["reply_markup"]
        callbacks = [b.callback_data for row in markup.inline_keyboard for b in row]
        self.assertIn(f"prod_tele:{draft['id']}", callbacks)
        self.assertIn(f"prod_pub:{draft['id']}", callbacks)

        query = SimpleNamespace(
            data=f"agent:n:{draft['id']}:5", message=message, answer=AsyncMock(), edit_message_text=AsyncMock()
        )
        asyncio.run(agent_bot.handle_callback(query))
        updated = json.loads(self.drafts.read_text(encoding="utf-8"))
        self.assertEqual(len(updated), 1)
        self.assertEqual(len(updated[0]["idea"]["scenes"]), 5)
        self.assertIn("Tạo 5 đoạn", query.edit_message_text.await_args.args[0])


if __name__ == "__main__":
    unittest.main()
