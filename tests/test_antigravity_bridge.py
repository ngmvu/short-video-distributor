from __future__ import annotations

import asyncio
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

from core import antigravity_bridge as ag
from core import idea_bank
from core.tele import idea_bank_bot
from scripts.push_script_to_telegram import normalize_antigravity_ideas


class AntigravityBridgeTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        root = Path(self.tmp.name)
        self.patches = [
            patch.object(ag, "BRIDGE_FILE", root / "antigravity_bridge.json"),
            patch.object(ag, "STORAGE_DIR", root),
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

    def test_save_load_and_dispatch_creates_conversation(self) -> None:
        ag.save_bridge_config("127.0.0.1:43210", "secret-csrf", "proj-1", "flash")
        fake_resp = MagicMock(status_code=200, content=b"{}")
        fake_resp.json.return_value = {"conversation": {"id": "conv-abc123"}}
        with patch.dict("os.environ", {"ANTIGRAVITY_LS_ADDRESS": "", "ANTIGRAVITY_CSRF_TOKEN": "", "ANTIGRAVITY_PROJECT_ID": ""}), \
                patch.object(ag.requests, "post", return_value=fake_resp) as post:
            res = ag.dispatch_script_to_antigravity("Chú khoe không sợ vợ", entry_id="e1")
        self.assertTrue(res["ok"])
        self.assertEqual(res["conversation_id"], "conv-abc123")
        url = post.call_args.args[0]
        self.assertEqual(url, "http://127.0.0.1:43210/product.v1.ConversationService/CreateConversation")
        self.assertEqual(post.call_args.kwargs["headers"]["x-antigravity-csrf-token"], "secret-csrf")
        self.assertEqual(post.call_args.kwargs["json"]["projectId"], "proj-1")

    def test_telegram_approve_uses_antigravity_when_selected(self) -> None:
        entry, _ = idea_bank.add("Khỉ bán vàng cho chú", "link", {"title": "Khỉ hài", "url": "https://yt/1"})
        query = MagicMock()
        query.data = f"kho:gen:{entry['id']}"
        query.message = MagicMock(chat_id=42)
        query.answer = AsyncMock()
        query.edit_message_text = AsyncMock()
        with patch.object(ag, "script_writer_mode", return_value=ag.WRITER_ANTIGRAVITY), \
                patch.object(ag, "dispatch_script_to_antigravity",
                             return_value={"ok": True, "conversation_id": "conv-999"}) as dispatch:
            asyncio.run(idea_bank_bot.handle_callback(query))
        dispatch.assert_called_once()
        self.assertEqual(idea_bank.stats()["total"], 0)
        edited = query.edit_message_text.await_args.args[0]
        self.assertIn("Antigravity", edited)

    def test_normalize_antigravity_ideas_prepares_flow_ready_scenes(self) -> None:
        raw = {
            "title": "Thơ sợ vợ",
            "caption": "Chú quê độ!",
            "hashtags": "#haihuoc #reelsfb",
            "scenes": [
                {
                    "scene_title": "Cảnh 1",
                    "duration": "10s",
                    "lines": [{"speaker": "@nguoi", "text": "Nhà này tao là nóc!"}],
                    "prompt": "Medium two-shot in shop.\n\nDIALOGUE — STRICT SPEAKER ORDER:\n\nAUDIO RULES: Vietnamese only.",
                }
            ],
        }
        ideas = normalize_antigravity_ideas(raw)
        self.assertEqual(len(ideas), 1)
        self.assertEqual(ideas[0]["scenes"][0]["first_frame"], "@nguoi + @khi")
        self.assertIn("Nhà này tao là nóc!", ideas[0]["scenes"][0]["prompt"])
        self.assertIn("youtube", ideas[0]["social_posts"])

    def test_vibe_code_dispatch_and_consume_report(self) -> None:
        from core.tele import vibe_bot

        ag.save_bridge_config("127.0.0.1:43210", "secret-csrf", "proj-1", "flash")
        fake_resp = MagicMock(status_code=200, content=b"{}")
        fake_resp.json.return_value = {"conversation": {"id": "conv-vibe1"}}
        with patch.dict("os.environ", {"ANTIGRAVITY_LS_ADDRESS": "", "ANTIGRAVITY_CSRF_TOKEN": "", "ANTIGRAVITY_PROJECT_ID": ""}), \
                patch.object(ag.requests, "post", return_value=fake_resp) as post:
            res = ag.dispatch_vibe_code_to_antigravity("Đổi timeout sang 60s", req_id="r1")
        self.assertTrue(res["ok"])
        self.assertEqual(res["conversation_id"], "conv-vibe1")
        self.assertIn("telegram-vibecode", post.call_args.kwargs["json"]["tags"])

        out = Path(res["output_file"])
        self.assertIsNone(ag.consume_vibe_output_file(out))
        out.write_text("Đã sửa timeout thành 60s, test pass.", encoding="utf-8")
        report = ag.consume_vibe_output_file(out)
        self.assertIn("Đã sửa timeout", report)
        self.assertFalse(out.exists())

        vibe_bot._waiting.clear()
        msg = MagicMock(chat_id=42, reply_text=AsyncMock())
        asyncio.run(vibe_bot.start_mode(msg))
        self.assertTrue(vibe_bot.is_waiting(42))
        vibe_bot.cancel(42)
        self.assertFalse(vibe_bot.is_waiting(42))


if __name__ == "__main__":
    unittest.main()
