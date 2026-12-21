from __future__ import annotations

import asyncio
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from core import antigravity_bridge as ag
from core import flow_runner, kids
from core.gemini.idea_generator import format_flow_agent_prompt
from core.tele import idea_bank_bot


def _kids_json(language: str = "vi", scenes: int = 3) -> dict:
    return {
        "title": "Bé rửa tay 🧼",
        "remake_mode": "kids_baby",
        "language": language,
        "format": "thoi_quen",
        "lesson": "Rửa tay trước khi ăn",
        "rhyme": "Tay sạch thơm tho — ăn ngon no nê!",
        "setting": "cozy kitchen",
        "caption": "Ba mẹ cùng bé rửa tay nha 💛",
        "scenes": [
            {
                "scene_title": f"Cảnh {n}",
                "duration": "10s",
                "location": "a cozy pastel kitchen with a small step stool, a yellow towel and a fruit bowl, soft morning light",
                "narration": f"Lời kể cảnh {n} thật dễ thương",
                "baby_line": "Bé làm được!" if n != 2 else "",
                "prompt": f"Scene {n} (10 seconds) — SITUATION:\nFORMAT: Vertical 9:16, bright 3D cartoon.\n"
                          "ACTION AND TIMING: [0s-3s] @baby toddles to the sink.",
            }
            for n in range(1, scenes + 1)
        ],
    }


class KidsNormalizeTests(unittest.TestCase):
    def test_kids_script_uses_only_baby_and_kids_publish_rules(self) -> None:
        idea = ag.normalize_antigravity_ideas(_kids_json())[0]
        self.assertTrue(kids.is_kids_idea(idea))
        self.assertEqual(idea["character_1"], {"ingredient": "@baby"})
        self.assertNotIn("character_2", idea)
        self.assertTrue(idea["made_for_kids"])
        self.assertTrue(idea["no_outro"])
        self.assertEqual(idea["meme_choice"], "off")
        self.assertFalse(idea["auto_meme"])
        self.assertEqual(idea["duration_seconds"], 30)
        self.assertEqual(idea["scenes"][-1]["type"], "punchline")
        for scene in idea["scenes"]:
            self.assertEqual(scene["first_frame"], "@baby")
            prompt = scene["prompt"]
            self.assertIn("CHARACTER LOCK: @baby", prompt)
            self.assertIn("VOICE (Vietnamese)", prompt)
            self.assertIn(scene["narration"], prompt)
            self.assertIn("NEGATIVE PROMPT", prompt)
            self.assertIn("LOCATION", prompt)
            self.assertNotIn("@khi", prompt)
            self.assertNotIn("@nguoi", prompt)
        self.assertIn("giggles softly", idea["scenes"][1]["prompt"])
        self.assertIn("#thieunhi", idea["social_posts"]["youtube"]["hashtags"])

    def test_english_kids_script(self) -> None:
        idea = ag.normalize_antigravity_ideas(_kids_json("en"))[0]
        self.assertEqual(idea["language"], "en")
        self.assertIn("VOICE (English)", idea["scenes"][0]["prompt"])
        self.assertIn("#kidsstories", idea["social_posts"]["youtube"]["hashtags"])

    def test_comedy_script_is_untouched(self) -> None:
        comedy = {"title": "Hài", "scenes": [{"prompt": "Scene 1: @khi and @nguoi talk", "lines": []}]}
        idea = ag.normalize_antigravity_ideas(comedy)[0]
        self.assertFalse(kids.is_kids_idea(idea))
        self.assertIn("character_2", idea)


class KidsFlowPromptTests(unittest.TestCase):
    def setUp(self) -> None:
        self.idea = ag.normalize_antigravity_ideas(_kids_json())[0]

    def test_scene_prompt_has_no_monkey_lock_or_listener(self) -> None:
        prompt = flow_runner._scene_video_prompt(self.idea, self.idea["scenes"][0])
        self.assertIn("@baby", prompt)
        self.assertNotIn("@khi", prompt)
        self.assertNotIn("@nguoi", prompt)
        self.assertNotIn("listener", prompt.lower())
        self.assertEqual(prompt.count("CHARACTER LOCK"), 1)
        self.assertEqual(flow_runner._scene_character_tags(self.idea["scenes"][0]), ["@baby"])

    def test_agent_tab_prompt_names_only_baby(self) -> None:
        text = format_flow_agent_prompt(self.idea)
        self.assertIn("Scene 3 — Input / First Frame: @baby", text)
        self.assertNotIn("@nguoi", text)
        self.assertNotIn("@khi", text)

    def test_combined_prompt_is_kids_story(self) -> None:
        text = flow_runner._combined_video_prompt(self.idea)
        self.assertIn("children's story", text)
        self.assertNotIn("comedy", text)

    def test_gemini_api_is_skipped_for_kids(self) -> None:
        with patch.object(flow_runner.omni_video, "is_enabled", return_value=True), \
                patch.object(flow_runner.omni_video, "generate_scene_clips") as api:
            done, asked = asyncio.run(flow_runner._api_first_clips("id1", self.idea, []))
        self.assertEqual((done, asked), ({}, 0))
        api.assert_not_called()

    def test_kids_use_the_kids_project_of_each_profile(self) -> None:
        profiles = [
            flow_runner.FlowProfile("a", Path("a.json"), Path("a"), "https://flow/comedy-a", "https://flow/kids-a"),
            flow_runner.FlowProfile("b", Path("b.json"), Path("b"), "https://flow/comedy-b", ""),
        ]
        picked = flow_runner.profiles_for_idea(profiles, self.idea)
        self.assertEqual([(p.name, p.project_url) for p in picked], [("a", "https://flow/kids-a")])
        comedy = flow_runner.profiles_for_idea(profiles, {"title": "x"})
        self.assertEqual([p.project_url for p in comedy], ["https://flow/comedy-a", "https://flow/comedy-b"])


class KidsPromptAndHistoryTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        root = Path(self.tmp.name)
        self.patches = [
            patch.object(kids, "HISTORY_FILE", root / "kids_history.json"),
            patch.object(ag, "STORAGE_DIR", root),
        ]
        for p in self.patches:
            p.start()

    def tearDown(self) -> None:
        for p in self.patches:
            p.stop()
        self.tmp.cleanup()

    def test_history_is_sent_to_antigravity_and_steers_format(self) -> None:
        ideas = ag.normalize_antigravity_ideas([_kids_json(), _kids_json("en")])
        kids.remember(ideas)
        self.assertEqual(len(kids.load_history()), 2)
        prompt = ag.build_kids_script_prompt("k1", 2, language="en")
        self.assertIn(str(kids.skill_path()), prompt)
        self.assertIn("Bé rửa tay", prompt)
        self.assertIn("[EN]", prompt)
        self.assertIn('"language": "en"', prompt)
        self.assertIn("TIẾNG ANH", prompt)
        self.assertIn(str(ag.output_file_for("k1")), prompt)
        self.assertEqual(kids.next_format_hint(), kids.FORMAT_FAIRY_TALE)

    def test_parse_kids_args(self) -> None:
        self.assertEqual(idea_bank_bot.parse_kids_args([]), ("vi", ""))
        self.assertEqual(idea_bank_bot.parse_kids_args(["en", "brush", "teeth"]), ("en", "brush teeth"))
        self.assertEqual(idea_bank_bot.parse_kids_args(["rửa", "tay"]), ("vi", "rửa tay"))


class KidsMenuTests(unittest.TestCase):
    def test_bottom_menu_has_kids_and_drops_old_buttons(self) -> None:
        from core.tele import approval_bot

        labels = [label for row in approval_bot.MENU_BUTTONS for label, _ in row]
        self.assertIn("🧒 Video thiếu nhi", labels)
        for removed in ("✍️ Ý tưởng mới", "🎬 Dán kịch bản", "🧾 Skill"):
            self.assertNotIn(removed, labels)
            self.assertIn(removed, approval_bot.MENU_BUTTON_ACTIONS)  # old keyboards still work
        self.assertEqual(approval_bot.MENU_BUTTON_ACTIONS["🧒 Video thiếu nhi"], "kids_menu")

    def test_kids_menu_shows_flow_projects_and_language_buttons(self) -> None:
        profiles = [
            flow_runner.FlowProfile("a", Path("a.json"), Path("a"), "https://flow/c", "https://flow/kids"),
            flow_runner.FlowProfile("b", Path("b.json"), Path("b"), "https://flow/c", ""),
        ]
        with patch.object(flow_runner, "list_flow_profiles", return_value=profiles), \
                patch("core.publish_schedule.load_config", return_value={"slots": ["07:00"]}), \
                patch.object(kids, "load_history", return_value=[]):
            text = idea_bank_bot.kids_menu_text()
        self.assertIn("1/2", text)
        self.assertIn("07:00", text)
        data = [b.callback_data for row in idea_bank_bot.kids_menu_markup().inline_keyboard for b in row]
        self.assertEqual(data, ["kho:kidsidea:vi", "kho:kidsidea:en", "lichk:show"])

    def test_mix_language_alternates(self) -> None:
        with patch.object(kids, "load_history", return_value=[{"language": "vi"}]):
            self.assertEqual(kids.next_language("mix"), "en")
        with patch.object(kids, "load_history", return_value=[{"language": "en"}]):
            self.assertEqual(kids.next_language("mix"), "vi")
        self.assertEqual(kids.next_language("en"), "en")


class KidsPublishTests(unittest.TestCase):
    def test_youtube_made_for_kids_without_meme_or_outro(self) -> None:
        from core import publish_schedule as ps

        idea = ag.normalize_antigravity_ideas(_kids_json())[0]
        item = {"id": "k1", "idea": idea, "schedule": {"platforms": ["youtube"], "append_outro": True}}
        with patch.object(ps, "prepare_video", return_value=Path("clean.mp4")), \
                patch.object(ps, "add_meme") as add_meme, \
                patch.object(ps, "add_outro") as add_outro, \
                patch.object(ps, "youtube_publish_at", return_value=None), \
                patch("core.social_uploader.publish_to_social", return_value={"youtube": {"success": True}}) as pub:
            status = ps.publish_scheduled(item, Path("raw.mp4"))
        add_meme.assert_not_called()
        add_outro.assert_not_called()
        self.assertTrue(pub.call_args.kwargs["platform_configs"]["youtube"]["made_for_kids"])
        self.assertFalse(status["outro"])


if __name__ == "__main__":
    unittest.main()


class KidsFlowConfigTests(unittest.TestCase):
    """🧒 kids videos have their own Flow config (Veo 3.1 - Lite), separate from khỉ & người."""

    def test_kids_config_is_separate_and_saved_under_kids_keys(self) -> None:
        import asyncio
        from unittest.mock import AsyncMock, MagicMock

        from core import flow_ui
        from core.tele import flow_settings_bot as bot

        prefs: dict[str, str] = {}

        def get_pref(name: str, default: str = "") -> str:
            return prefs.get(name, default)

        def set_pref(name: str, value: str) -> None:
            prefs[name] = value

        with patch.object(flow_ui, "get_runtime_pref", side_effect=get_pref), \
                patch.object(flow_ui, "set_runtime_pref", side_effect=set_pref), \
                patch.object(bot, "set_runtime_pref", side_effect=set_pref):
            self.assertEqual(flow_ui.flow_settings().video_model, "Omni 1.2 Flash")
            with flow_ui.settings_lane(flow_ui.SETTINGS_KIDS):
                self.assertEqual(flow_ui.flow_settings().video_model, "Veo 3.1 - Lite")
                self.assertEqual(flow_ui.flow_settings().mode, "scene")
                self.assertEqual(flow_ui.flow_setting("FLOW_MIN_CREDITS"), "20")  # shared keys stay shared

            choices = flow_ui.FLOW_SETTING_CHOICES["FLOW_VIDEO_MODEL"]
            query = MagicMock()
            query.data = f"flowcfg:kids:set:FLOW_VIDEO_MODEL:{choices.index('Veo 3.1 - Fast')}"
            query.answer = AsyncMock()
            query.edit_message_text = AsyncMock()
            asyncio.run(bot.handle_callback(query))
            self.assertEqual(prefs, {"KIDS_FLOW_VIDEO_MODEL": "Veo 3.1 - Fast"})
            self.assertEqual(flow_ui.flow_settings().video_model, "Omni 1.2 Flash")  # comedy untouched
            self.assertIn("Veo 3.1 - Fast", query.edit_message_text.await_args.args[0])

            home = [b.callback_data for row in bot.home_keyboard().inline_keyboard for b in row]
            self.assertEqual(home, ["flowcfg:menu", "flowcfg:kids:menu", "flowcfg:close"])
            self.assertIn("Veo 3.1 - Fast", bot.home_text())
            self.assertIn("Omni 1.2 Flash", bot.home_text())
            message = MagicMock()
            message.reply_text = AsyncMock()
            asyncio.run(bot.send_menu(message))
            self.assertIn("2 cấu hình riêng", message.reply_text.await_args.args[0])

    def test_kids_idea_runs_flow_with_kids_config(self) -> None:
        import asyncio

        from core import flow_runner as fr
        from core import flow_ui

        seen: list[str] = []

        async def fake_generate(item_id, idea):
            seen.append(flow_ui.settings_lane_name())
            return []

        idea = {"title": "Bé rửa tay", "remake_mode": kids.KIDS_MODE,
                "scenes": [{"narration": "Bé rửa tay", "prompt": "Baby washes hands"}]}
        with patch.object(fr, "_generate_video_clips", side_effect=fake_generate):
            asyncio.run(fr.generate_video_clips("k1", idea))
            asyncio.run(fr.generate_video_clips("c1", {"title": "Khỉ", "scenes": []}))
        self.assertEqual(seen, ["kids", "comedy"])
        self.assertEqual(flow_ui.settings_lane_name(), "comedy")
