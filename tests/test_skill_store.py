from __future__ import annotations

import asyncio
import json
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

from core import skill_store
from core.gemini import idea_generator
from core.tele import skill_bot

OUTRO = "Nghĩa từ câu chuyện. Nếu thấy video dễ thương, hãy nhấn *Like* và *Đăng ký kênh* để ủng hộ nhé!"
# Shortened v16.9.4 with the same markers — and the "\!", "\~", "\[ \]" escapes a chat copy adds.
SKILL_V1694 = (
    "# SKILL: VIDEO-HÀI-KHỈ-NGƯỜI v16.9.4 — AI COMEDY DIRECTOR (3-SCENE DEFAULT)\n\n"
    "## 0. THAM SỐ\n  - `SCENE_COUNT`: 3 cảnh (10s/scene, \\~30s)\n"
    "## 2. NHÂN VẬT\n  - **@khi — LEFT SIDE**: khỉ.\n  - **@nguoi — RIGHT SIDE**: ông chú.\n"
    "## 6. FORMAT\n  - `DIALOGUE — STRICT SPEAKER ORDER:` (`[0s-4s]: Right man (@nguoi) speaks: Man: \"...\" "
    "while left monkey (@khi) listens.` / `[5s-9s]: Left monkey (@khi) speaks with a medium-to-low pitch, "
    "lively, cheeky, persistent male voice: Monkey: \"...\" while right man (@nguoi) listens.`)\n"
    "## 4. CẤU TRÚC\n  - **Scene 1 \\[HOOK\\]**: chú hỏi.\n"
    f"## 14. YOUTUBE\nMọi phần mô tả PHẢI kết thúc bằng đúng câu: `{OUTRO}`\n"
    "Cú chốt: \"cháu đang giàu kiểu an toàn nhất\\!\"\n" + "Thêm nội dung cho đủ dài. " * 20
)


class SkillStoreTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        root = Path(self.tmp.name)
        self.repo = root / "repo" / "SKILL.md"
        self.repo.parent.mkdir()
        self.repo.write_text("# SKILL: VIDEO-HÀI-KHỈ-NGƯỜI v16.6\n@khi @nguoi " + "x" * 400, encoding="utf-8")
        self.patches = [
            patch.object(skill_store, "REPO_SKILL", self.repo),
            patch.object(skill_store, "SKILL_DIR", root / "skill"),
            patch.object(skill_store, "OVERRIDE_SKILL", root / "skill" / "SKILL.md"),
            patch.object(skill_store, "HISTORY_DIR", root / "skill" / "history"),
        ]
        for p in self.patches:
            p.start()
        skill_bot._buffers.clear()
        skill_bot._pending.clear()

    def tearDown(self) -> None:
        for p in self.patches:
            p.stop()
        self.tmp.cleanup()

    def test_reads_rules_from_the_skill_and_cleans_chat_escapes(self) -> None:
        text = skill_store.clean_text(SKILL_V1694)
        self.assertIn("~30s", text)
        self.assertIn("Scene 1 [HOOK]", text)
        self.assertIn("an toàn nhất!", text)
        self.assertEqual(skill_store.skill_version(text), "v16.9.4")
        self.assertEqual(
            skill_store.khi_voice_phrase(text), "medium-to-low pitch, lively, cheeky, persistent male voice"
        )
        self.assertEqual(skill_store.youtube_outro(text), OUTRO)
        self.assertEqual(skill_store.check(text), ([], []))
        errors, _ = skill_store.check("ngắn quá")
        self.assertTrue(any("ngắn" in e for e in errors))
        self.assertTrue(any("@khi" in e for e in skill_store.check("x" * 500)[0]))

    def test_import_wins_over_repo_keeps_history_and_can_be_reset(self) -> None:
        self.assertEqual(skill_store.skill_version(), "v16.6")
        skill_store.save_import(SKILL_V1694)
        self.assertTrue(skill_store.is_imported())
        self.assertEqual(skill_store.skill_version(), "v16.9.4")
        skill_store.save_import(SKILL_V1694.replace("v16.9.4", "v16.9.5"))
        self.assertEqual(len(list(skill_store.HISTORY_DIR.glob("*v16.9.4-replaced.md"))), 1)
        self.assertTrue(skill_store.reset_to_repo())
        self.assertFalse(skill_store.is_imported())
        self.assertEqual(skill_store.skill_version(), "v16.6")
        with self.assertRaises(ValueError):
            skill_store.save_import("quá ngắn")

    def test_generator_uses_imported_voice_solo_mode_and_youtube_outro(self) -> None:
        skill_store.save_import(SKILL_V1694)
        solo = [{"speaker": "@khi", "text": f"Câu độc thoại {n}"} for n in range(3)]
        reply = json.dumps([{
            "title": "Khỉ than đời", "viral_score": 8, "caption": f"Rửa bát mãi 🔧😂\n{OUTRO}",
            "hashtags": "#haihuoc", "engagement_prompt": "Ai cũng vậy không?", "youtube_title": "Khỉ than",
            "scenes": [
                {"prompt": "CHARACTER LOCK:\n@khi — LEFT SIDE: macaque.\n\nDIALOGUE — STRICT SPEAKER ORDER:\n\n"
                           "NEGATIVE PROMPT:\nNo text.", "lines": [line]}
                for line in solo
            ],
        }])
        with patch.object(idea_generator, "_call_gemini_json", return_value=reply) as call, \
                patch.object(idea_generator, "_load_recent_draft_titles", return_value=[]):
            idea = idea_generator.generate_skill_ideas("", 1)[0]
        self.assertIn("v16.9.4", call.call_args.args[0])  # the imported skill is what Gemini reads
        self.assertEqual(idea["skill"], "video-hai-two-shot-creator v16.9.4")
        self.assertNotIn("character_2", idea)  # solo: @nguoi is not attached in Flow
        self.assertEqual(idea["scenes"][0]["first_frame"], "@khi")
        self.assertIn(
            "Left monkey (@khi) speaks with a medium-to-low pitch, lively, cheeky, persistent male voice: "
            'Monkey: "Câu độc thoại 0"', idea["scenes"][0]["prompt"],
        )
        youtube = idea["social_posts"]["youtube"]["caption"]
        self.assertTrue(youtube.endswith(OUTRO), youtube)
        self.assertEqual(youtube.count(OUTRO), 1)
        self.assertLess(youtube.index("Ai cũng vậy không?"), youtube.index(OUTRO))

    def test_telegram_import_by_pasting_several_parts(self) -> None:
        message = SimpleNamespace(chat_id=5, reply_text=AsyncMock(), reply_document=AsyncMock())

        def query(action: str) -> SimpleNamespace:
            return SimpleNamespace(
                data=f"skill:{action}", message=message, answer=AsyncMock(),
                edit_message_reply_markup=AsyncMock(),
            )

        half = len(SKILL_V1694) // 2
        asyncio.run(skill_bot.handle_callback(query("import")))
        self.assertTrue(asyncio.run(skill_bot.handle_text(message, SKILL_V1694[:half])))
        self.assertTrue(asyncio.run(skill_bot.handle_text(message, SKILL_V1694[half:])))
        asyncio.run(skill_bot.handle_callback(query("finish")))
        self.assertIn("Skill mới: v16.9.4", message.reply_text.await_args.args[0])
        self.assertFalse(skill_store.is_imported())  # nothing saved before "💾 Lưu & dùng ngay"
        asyncio.run(skill_bot.handle_callback(query("save")))
        self.assertTrue(skill_store.is_imported())
        self.assertEqual(skill_store.skill_version(), "v16.9.4")
        self.assertFalse(skill_bot.is_waiting(5))
        self.assertFalse(asyncio.run(skill_bot.handle_text(message, "tin nhắn thường")))

    def test_telegram_import_from_file(self) -> None:
        tg_file = MagicMock(download_as_bytearray=AsyncMock(return_value=bytearray(SKILL_V1694.encode("utf-8"))))
        document = SimpleNamespace(file_name="SKILL.md", file_size=20_000, get_file=AsyncMock(return_value=tg_file))
        message = SimpleNamespace(chat_id=6, document=document, caption="/skill", reply_text=AsyncMock())
        self.assertTrue(asyncio.run(skill_bot.handle_document(message)))
        self.assertIn("v16.9.4", message.reply_text.await_args.args[0])
        plain = SimpleNamespace(chat_id=7, document=document, caption="", reply_text=AsyncMock())
        self.assertFalse(asyncio.run(skill_bot.handle_document(plain)))  # not in import mode, no caption


if __name__ == "__main__":
    unittest.main()
