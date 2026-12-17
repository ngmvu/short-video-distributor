from __future__ import annotations

import asyncio
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

from core import antigravity_bridge as ag
from core import config as app_config
from core import idea_bank
from core import meme_library as ml
from core.tele import idea_bank_bot
from scripts.push_script_to_telegram import normalize_antigravity_ideas


class AntigravityBridgeTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        root = Path(self.tmp.name)
        self.patches = [
            patch.object(ag, "BRIDGE_FILE", root / "antigravity_bridge.json"),
            patch.object(ag, "STORAGE_DIR", root),
            patch.object(app_config, "RUNTIME_PREFS_FILE", root / "runtime_prefs.json"),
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

    def test_each_scene_prompt_gets_its_own_location(self) -> None:
        yard_prompt = (
            "Scene {n} (10 seconds) — HOOK:\n"
            "FORMAT: Vertical 9:16, bright natural daylight, outdoor Vietnamese house yard with green "
            "plants and light stone pavement, static medium-wide two-shot.\n"
            "DIALOGUE — STRICT SPEAKER ORDER:\n\nAUDIO RULES: Vietnamese only."
        )
        raw = {
            "title": "Đi chợ",
            "setting": "Chợ quê buổi sáng",
            "scenes": [
                {
                    "location": "busy wet market stall with baskets of fish, morning light",
                    "lines": [{"speaker": "@nguoi", "text": "Cá này bao nhiêu?"}],
                    "prompt": yard_prompt.format(n=1),
                },
                {   # location only written inside the prompt
                    "lines": [{"speaker": "@khi", "text": "Rẻ hơn hôm qua!"}],
                    "prompt": "Scene 2 (10 seconds):\nLOCATION: roadside cafe with plastic stools\n"
                    "FORMAT: Vertical 9:16.\nAUDIO RULES: none.",
                },
                {   # nothing given: falls back to the idea's setting
                    "lines": [{"speaker": "@khi", "text": "Chú trả tiền nha!"}],
                    "prompt": "FORMAT: Vertical 9:16.\nAUDIO RULES: none.",
                },
            ],
        }
        scenes = normalize_antigravity_ideas(raw)[0]["scenes"]
        first = scenes[0]["prompt"]
        self.assertTrue(first.startswith("Scene 1 (10 seconds) — HOOK:\nLOCATION (this scene): busy wet market"))
        self.assertLess(first.index("LOCATION"), first.index("FORMAT:"))
        self.assertNotIn("house yard", first)  # the old hard-coded backdrop is gone
        self.assertIn("do not reuse the background", first)
        self.assertEqual(scenes[1]["location"], "roadside cafe with plastic stools")
        self.assertEqual(scenes[1]["prompt"].count("LOCATION"), 1)
        self.assertTrue(scenes[2]["prompt"].startswith("LOCATION (this scene): Chợ quê buổi sáng."))

    def test_script_prompt_asks_for_a_location_per_scene(self) -> None:
        prompt = ag.build_antigravity_script_prompt("Khỉ đi siêu thị", entry_id="loc")
        self.assertIn('"location":', prompt)
        self.assertIn("LUẬT BỐI CẢNH TỪNG CẢNH", prompt)
        self.assertNotIn("SET_LOCK>", prompt)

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

    def test_video_remake_dispatch_and_import_bot_button(self) -> None:
        from core.tele import import_bot

        ag.save_bridge_config("127.0.0.1:43210", "secret-csrf", "proj-1", "flash")
        video = Path(self.tmp.name) / "hai_cho.mp4"
        video.write_bytes(b"mp4-bytes")
        fake_resp = MagicMock(status_code=200, content=b"{}")
        fake_resp.json.return_value = {"conversation": {"id": "conv-rmk1"}}
        with patch.dict("os.environ", {"ANTIGRAVITY_LS_ADDRESS": "", "ANTIGRAVITY_CSRF_TOKEN": "", "ANTIGRAVITY_PROJECT_ID": ""}), \
                patch.object(ag.requests, "post", return_value=fake_resp) as post:
            res = ag.dispatch_video_remake_to_antigravity(video, "rmk_abc", transcript_text="Chú mua rau không")
        self.assertTrue(res["ok"])
        self.assertEqual(res["conversation_id"], "conv-rmk1")
        body = post.call_args.kwargs["json"]
        self.assertIn("telegram-remake", body["tags"])
        prompt_sent = body["prompt"][0]["text"]
        self.assertIn(str(video.resolve()), prompt_sent)
        self.assertIn("cười đau bụng", prompt_sent.lower())
        self.assertIn("SET_LOCK", prompt_sent)
        self.assertIn("Chú mua rau không", prompt_sent)

        # import_bot exposes the remake button on both actions_markup and preview_markup
        action_cbs = [b.callback_data for row in import_bot.actions_markup("tok1").inline_keyboard for b in row]
        self.assertIn("imp:rmk:tok1", action_cbs)
        preview_cbs = [
            b.callback_data
            for row in import_bot.preview_markup("tok1", {"video": "hai_cho.mp4"}).inline_keyboard
            for b in row
        ]
        self.assertIn("imp:rmk:tok1", preview_cbs)

    def test_policy_rewrite_prefers_antigravity_before_gemini(self) -> None:
        from core.gemini import idea_generator as ig

        ag.save_bridge_config("127.0.0.1:43210", "secret-csrf", "proj-1", "flash")
        with patch.object(
            ag, "rewrite_policy_safe_prompt_with_antigravity",
            return_value="Playful scene with @khi on LEFT and @nguoi on RIGHT smiling warmly",
        ) as ag_rw, patch.object(ig, "_call_gemini_api") as gem:
            out = ig.rewrite_policy_safe_prompt("Man and monkey arguing angrily", attempt=1)
        ag_rw.assert_called_once()
        gem.assert_not_called()
        self.assertIn("Playful scene", out)

    def test_antigravity_meme_finder_reads_logo_free_video_and_falls_back_to_gemini(self) -> None:
        ag.save_bridge_config("127.0.0.1:43210", "secret-csrf", "proj-1", "flash")
        root = Path(self.tmp.name)
        video = root / "clip-full-nologo.mp4"
        video.write_bytes(b"clean-video")
        memes = [{"id": "m1", "name": "ông chú cười sặc", "duration": 3.0}]
        idea = {"title": "Khỉ cà khịa", "skill": "antigravity (SKILL.md)", "scenes": []}
        fake_resp = MagicMock(status_code=200, content=b"{}")
        fake_resp.json.return_value = {"conversation": {"id": "conv-meme1"}}

        def fake_post(url, json=None, headers=None, timeout=None):
            # Simulate Antigravity writing the JSON result file as soon as CreateConversation is called.
            for out in root.glob("antigravity_meme_*.json"):
                pass
            prompt_text = json["prompt"][0]["text"]
            import re
            match = re.search(r"vào `([^`]+antigravity_meme_[^`]+\.json)`", prompt_text)
            self.assertIsNotNone(match)
            Path(match.group(1)).write_text(
                '{"seconds": 14.5, "meme_id": "m1", "reason": "khỉ chốt câu quá gắt"}',
                encoding="utf-8",
            )
            return fake_resp

        with patch.dict("os.environ", {"ANTIGRAVITY_LS_ADDRESS": "", "ANTIGRAVITY_CSRF_TOKEN": ""}), \
                patch.object(ag.requests, "post", side_effect=fake_post), \
                patch.object(ag.time, "sleep", return_value=None), \
                patch.object(ml, "pauses", return_value=[(14.3, 15.0)]):
            res = ml.find_funniest_moment(video, 30.0, idea, memes)
        self.assertEqual(
            res,
            {"seconds": 14.5, "meme_id": "m1", "reason": "khỉ chốt câu quá gắt", "source": "antigravity"},
        )
        self.assertEqual(list(root.glob("antigravity_meme_*.json")), [])

        # Fallback to Gemini API when Antigravity fails
        with patch.dict("os.environ", {"ANTIGRAVITY_LS_ADDRESS": "", "ANTIGRAVITY_CSRF_TOKEN": ""}), \
                patch.object(ag, "find_funniest_moment_with_antigravity", side_effect=RuntimeError("bridge down")), \
                patch.object(ml, "_ask_gemini", return_value={"seconds": 9.2, "meme_id": "m1", "reason": "gemini"}) as gem:
            fallback = ml.find_funniest_moment(video, 30.0, idea, memes)
        gem.assert_called_once()
        self.assertEqual(fallback["seconds"], 9.2)

    def test_antigravity_process_one_removes_logo_before_splicing_meme(self) -> None:
        import main
        from core import publish_schedule as ps
        from core.watermark import LogoNotRemovedError

        root = Path(self.tmp.name)
        raw_full = root / "ag-full.mp4"
        nologo = root / "ag-full-nologo.mp4"
        nologo_meme = root / "ag-full-nologo-meme.mp4"
        scene1 = root / "ag-scene1.mp4"
        scene2 = root / "ag-scene2.mp4"
        for f in (raw_full, nologo, nologo_meme, scene1, scene2):
            f.write_bytes(b"mp4")

        idea = {"title": "Ý tưởng Antigravity", "skill": "antigravity (SKILL.md)", "scenes": []}
        order: list[str] = []

        def fake_prepare(video_path, schedule, clips=None):
            order.append(f"logo:{Path(video_path).name}")
            return nologo

        def fake_add_meme(video_path, schedule, idea_arg=None):
            order.append(f"meme:{Path(video_path).name}:{schedule.get('meme')}")
            return nologo_meme, {"name": "cười sặc", "at": 11.2, "reason": "chốt lật"}

        bot = MagicMock(send_message=AsyncMock())
        with patch.object(ps, "CONFIG_FILE", root / "publish_schedule.json"), \
                patch.object(main, "generate_video", AsyncMock(return_value=raw_full)), \
                patch.object(main, "get_scene_clips_for_item", return_value=[scene1, scene2]), \
                patch.object(main, "get_scene_failures_for_item", return_value=[]), \
                patch.object(main, "save_video_social_metadata"), \
                patch.object(main, "acknowledge_processed"), \
                patch.object(main, "send_video_to_telegram", new_callable=AsyncMock) as send_tg, \
                patch.object(ps, "prepare_video", side_effect=fake_prepare), \
                patch.object(ps, "add_meme", side_effect=fake_add_meme), \
                patch("asyncio.to_thread", side_effect=lambda fn, *a, **kw: fn(*a, **kw)):
            asyncio.run(main._process_one({"id": "ag1", "idea": idea, "publish": False}, bot, publish=False))

        self.assertEqual(order, ["logo:ag-full.mp4", "meme:ag-full-nologo.mp4:auto"])
        self.assertEqual(send_tg.await_args.args[0], str(nologo_meme))
        self.assertIn("cười sặc", send_tg.await_args.kwargs["postprocess_note"])

        # Publish=True also runs logo removal -> meme -> publish_to_social
        order.clear()
        with patch.object(ps, "CONFIG_FILE", root / "publish_schedule.json"), \
                patch.object(main, "generate_video", AsyncMock(return_value=raw_full)), \
                patch.object(main, "get_scene_clips_for_item", return_value=[scene1, scene2]), \
                patch.object(main, "get_scene_failures_for_item", return_value=[]), \
                patch.object(main, "save_video_social_metadata"), \
                patch.object(main, "save_publish_report") as save_rep, \
                patch.object(main, "acknowledge_processed"), \
                patch.object(main, "publish_to_social", return_value={"youtube": {"success": True}}) as pub, \
                patch.object(main, "send_final_report", new_callable=AsyncMock), \
                patch.object(main, "get_setting", return_value="42"), \
                patch.object(ps, "prepare_video", side_effect=fake_prepare), \
                patch.object(ps, "add_meme", side_effect=fake_add_meme), \
                patch("asyncio.to_thread", side_effect=lambda fn, *a, **kw: fn(*a, **kw)):
            asyncio.run(main._process_one({"id": "ag2", "idea": idea, "publish": True}, bot, publish=True))

        self.assertEqual(order, ["logo:ag-full.mp4", "meme:ag-full-nologo.mp4:auto"])
        self.assertEqual(pub.call_args.args[0], str(nologo_meme))
        self.assertEqual(save_rep.call_args.args[0]["meme"]["name"], "cười sặc")

        # If logo removal fails, add_meme MUST NOT be called!
        with patch.object(ps, "CONFIG_FILE", root / "publish_schedule.json"), \
                patch.object(ps, "prepare_video", side_effect=LogoNotRemovedError("no logo")), \
                patch.object(ps, "add_meme") as never_meme:
            out_path, meme_info, note = main._postprocess_video(raw_full, {"idea": idea}, [scene1, scene2], False)
        never_meme.assert_not_called()
        self.assertEqual(out_path, raw_full)
        self.assertIsNone(meme_info)
        self.assertIn("Chưa xóa được logo", note.replace("Không", "Chưa"))

    def test_normalize_preserves_meme_plan_and_prompt_lists_memes(self) -> None:
        raw = {
            "title": "Khỉ trêu chú",
            "funny_scene": 3,
            "funny_after_line": 2,
            "meme_id": "m1",
            "meme_reason": "Cú chốt cực gắt",
            "scenes": [
                {
                    "scene_title": "Cảnh 1",
                    "duration": "10s",
                    "lines": [{"speaker": "@khi", "text": "Chú ơi!"}],
                    "prompt": "Medium two-shot.",
                }
            ],
        }
        ideas = normalize_antigravity_ideas(raw)
        self.assertTrue(ideas[0]["auto_meme"])
        self.assertEqual(ideas[0]["source"], "antigravity")
        self.assertEqual(
            ideas[0]["meme_plan"],
            {"funny_scene": 3, "funny_after_line": 2, "meme_id": "m1", "meme_reason": "Cú chốt cực gắt"},
        )
        with patch.object(ml, "list_memes", return_value=[{"id": "m1", "name": "ông chú cười sặc", "duration": 3.2}]):
            prompt = ag.build_antigravity_script_prompt("Chú sĩ diện", entry_id="e2")
        self.assertIn("ông chú cười sặc", prompt)
        self.assertIn('"funny_scene"', prompt)

    def test_remake_mode_toggle_and_silent_monkey_prompt(self) -> None:
        self.assertEqual(ag.remake_video_mode(), ag.REMAKE_MODE_DIALOGUE)
        self.assertEqual(ag.toggle_remake_video_mode(), ag.REMAKE_MODE_SILENT_MONKEY)
        self.assertEqual(ag.remake_video_mode(), ag.REMAKE_MODE_SILENT_MONKEY)
        self.assertEqual(ag.toggle_remake_video_mode(), ag.REMAKE_MODE_DIALOGUE)

        video_file = Path(self.tmp.name) / "ref_monkey.mp4"
        video_file.write_bytes(b"mp4data")

        prompt = ag.build_video_remake_prompt(
            video_file,
            "remake_silent_1",
            remake_mode=ag.REMAKE_MODE_SILENT_MONKEY,
        )
        self.assertIn("@khi", prompt)
        self.assertIn("KHÔNG có `@nguoi`", prompt)
        self.assertIn("KHÔNG LỜI THOẠI", prompt)
        self.assertIn("silent_monkey", prompt)
        self.assertIn("monkey_outfit", prompt)
        self.assertIn("OUTFIT LOCK (@khi)", prompt)
        self.assertIn("GIỐNG Y CHANG", prompt)
        self.assertIn("KHÔNG tự bịa tình tiết mới", prompt)
        self.assertIn("ref_monkey.mp4", prompt)

    def test_normalize_silent_monkey_and_format_copyable_prompts(self) -> None:
        raw = {
            "title": "Khỉ trộm chuối bị trượt vỏ",
            "remake_mode": "silent_monkey",
            "monkey_outfit": "white chef apron over a light blue t-shirt, dark cargo shorts, small white chef hat",
            "description": "Khỉ lén lấy chuối rồi ngã chổng vó",
            "caption": "Cười xỉu với @khi 😂",
            "hashtags": ["#haihuoc", "#khi"],
            "scenes": [
                {
                    "scene_title": "Cảnh 1: Rón rén",
                    "duration": "10s",
                    "action": "Khỉ rón rén tiếp cận nải chuối",
                    "prompt": "Vertical 9:16 realistic daylight. Solo @khi tiptoeing toward bananas. No speech, SFX only.",
                },
                {
                    "scene_title": "Cảnh 2: Trượt vỏ",
                    "duration": "10s",
                    "action": "Khỉ trượt vỏ chuối ngã ngửa",
                    "prompt": "Vertical 9:16 realistic daylight. Solo @khi slips on peel and laughs. No speech, SFX only.",
                },
            ],
        }
        ideas = normalize_antigravity_ideas(raw)
        self.assertEqual(len(ideas), 1)
        idea = ideas[0]
        self.assertEqual(idea["remake_mode"], ag.REMAKE_MODE_SILENT_MONKEY)
        self.assertEqual(idea["character_1"], {"ingredient": "@khi"})
        self.assertNotIn("character_2", idea)
        self.assertEqual(idea["scenes"][0]["first_frame"], "@khi")
        self.assertEqual(idea["scenes"][0]["voice"], "")
        self.assertEqual(idea["scenes"][0]["dialogue"], "")
        self.assertEqual(idea["scenes"][0]["lines"], [])
        for sc in idea["scenes"]:
            self.assertIn("OUTFIT LOCK (@khi): white chef apron over a light blue t-shirt", sc["prompt"])

        msgs = ag.format_copyable_flow_prompts(idea)
        self.assertEqual(len(msgs), 2)  # 1 message per scene
        self.assertIn("Chỉ @khi · Kịch không lời", msgs[0])
        self.assertIn("👕 Trang phục @khi:", msgs[0])
        self.assertIn("OUTFIT LOCK (@khi):", msgs[0])
        self.assertIn("<pre>", msgs[0])
        self.assertIn("Solo @khi tiptoeing toward bananas", msgs[0])
        self.assertIn("Solo @khi slips on peel", msgs[1])

    def test_import_bot_exposes_two_remake_modes(self) -> None:
        from core.tele import import_bot

        markup = import_bot.actions_markup("tok123")
        all_cbs = [btn.callback_data for row in markup.inline_keyboard for btn in row]
        self.assertIn("imp:rmk:tok123", all_cbs)
        self.assertIn("imp:rmks:tok123", all_cbs)

        mode_markup = import_bot._import_mode_markup()
        mode_cbs = [btn.callback_data for row in mode_markup.inline_keyboard for btn in row]
        self.assertIn("imp:mode:0", mode_cbs)

    def test_sync_bridge_from_env_saves_or_preserves_existing(self) -> None:
        with patch.dict(
            "os.environ",
            {
                "ANTIGRAVITY_LS_ADDRESS": "localhost:49766",
                "ANTIGRAVITY_CSRF_TOKEN": "tok-new",
                "ANTIGRAVITY_PROJECT_ID": "proj-9",
            },
        ):
            res = ag.sync_bridge_from_env()
        self.assertTrue(res["saved"])
        self.assertEqual(res["ls_address"], "localhost:49766")
        self.assertIn("Đã lưu kết nối Antigravity (localhost:49766)", res["message"])

        # Without env vars (e.g. GitHub Actions deploy or detached restart): preserves saved file
        with patch.dict(
            "os.environ",
            {"ANTIGRAVITY_LS_ADDRESS": "", "ANTIGRAVITY_CSRF_TOKEN": "", "ANTIGRAVITY_PROJECT_ID": ""},
        ):
            res2 = ag.sync_bridge_from_env()
        self.assertFalse(res2["saved"])
        self.assertTrue(res2["configured"])
        self.assertEqual(res2["ls_address"], "localhost:49766")


        video_file = Path(self.tmp.name) / "ref_monkey.mp4"
        video_file.write_bytes(b"mp4data")

        prompt = ag.build_video_remake_prompt(
            video_file,
            "remake_silent_1",
            remake_mode=ag.REMAKE_MODE_SILENT_MONKEY,
        )
        self.assertIn("@khi", prompt)
        self.assertIn("KHÔNG có `@nguoi`", prompt)
        self.assertIn("KHÔNG LỜI THOẠI", prompt)
        self.assertIn("silent_monkey", prompt)
        self.assertIn("monkey_outfit", prompt)
        self.assertIn("OUTFIT LOCK (@khi)", prompt)
        self.assertIn("GIỐNG Y CHANG", prompt)
        self.assertIn("KHÔNG tự bịa tình tiết mới", prompt)
        self.assertIn("ref_monkey.mp4", prompt)

    def test_normalize_silent_monkey_and_format_copyable_prompts(self) -> None:
        raw = {
            "title": "Khỉ trộm chuối bị trượt vỏ",
            "remake_mode": "silent_monkey",
            "monkey_outfit": "white chef apron over a light blue t-shirt, dark cargo shorts, small white chef hat",
            "description": "Khỉ lén lấy chuối rồi ngã chổng vó",
            "caption": "Cười xỉu với @khi 😂",
            "hashtags": ["#haihuoc", "#khi"],
            "scenes": [
                {
                    "scene_title": "Cảnh 1: Rón rén",
                    "duration": "10s",
                    "action": "Khỉ rón rén tiếp cận nải chuối",
                    "prompt": "Vertical 9:16 realistic daylight. Solo @khi tiptoeing toward bananas. No speech, SFX only.",
                },
                {
                    "scene_title": "Cảnh 2: Trượt vỏ",
                    "duration": "10s",
                    "action": "Khỉ trượt vỏ chuối ngã ngửa",
                    "prompt": "Vertical 9:16 realistic daylight. Solo @khi slips on peel and laughs. No speech, SFX only.",
                },
            ],
        }
        ideas = normalize_antigravity_ideas(raw)
        self.assertEqual(len(ideas), 1)
        idea = ideas[0]
        self.assertEqual(idea["remake_mode"], ag.REMAKE_MODE_SILENT_MONKEY)
        self.assertEqual(idea["character_1"], {"ingredient": "@khi"})
        self.assertNotIn("character_2", idea)
        self.assertEqual(idea["scenes"][0]["first_frame"], "@khi")
        self.assertEqual(idea["scenes"][0]["voice"], "")
        self.assertEqual(idea["scenes"][0]["dialogue"], "")
        self.assertEqual(idea["scenes"][0]["lines"], [])
        for sc in idea["scenes"]:
            self.assertIn("OUTFIT LOCK (@khi): white chef apron over a light blue t-shirt", sc["prompt"])

        msgs = ag.format_copyable_flow_prompts(idea)
        self.assertEqual(len(msgs), 2)  # 1 message per scene
        self.assertIn("Chỉ @khi · Kịch không lời", msgs[0])
        self.assertIn("👕 Trang phục @khi:", msgs[0])
        self.assertIn("OUTFIT LOCK (@khi):", msgs[0])
        self.assertIn("<pre>", msgs[0])
        self.assertIn("Solo @khi tiptoeing toward bananas", msgs[0])
        self.assertIn("Solo @khi slips on peel", msgs[1])

    def test_import_bot_exposes_two_remake_modes(self) -> None:
        from core.tele import import_bot

        markup = import_bot.actions_markup("tok123")
        all_cbs = [btn.callback_data for row in markup.inline_keyboard for btn in row]
        self.assertIn("imp:rmk:tok123", all_cbs)
        self.assertIn("imp:rmks:tok123", all_cbs)

        mode_markup = import_bot._import_mode_markup()
        mode_cbs = [btn.callback_data for row in mode_markup.inline_keyboard for btn in row]
        self.assertIn("imp:mode:0", mode_cbs)

    def test_sync_bridge_from_env_saves_or_preserves_existing(self) -> None:
        with patch.dict(
            "os.environ",
            {
                "ANTIGRAVITY_LS_ADDRESS": "localhost:49766",
                "ANTIGRAVITY_CSRF_TOKEN": "tok-new",
                "ANTIGRAVITY_PROJECT_ID": "proj-9",
            },
        ):
            res = ag.sync_bridge_from_env()
        self.assertTrue(res["saved"])
        self.assertEqual(res["ls_address"], "localhost:49766")
        self.assertIn("Đã lưu kết nối Antigravity (localhost:49766)", res["message"])

        # Without env vars (e.g. GitHub Actions deploy or detached restart): preserves saved file
        with patch.dict(
            "os.environ",
            {"ANTIGRAVITY_LS_ADDRESS": "", "ANTIGRAVITY_CSRF_TOKEN": "", "ANTIGRAVITY_PROJECT_ID": ""},
        ):
            res2 = ag.sync_bridge_from_env()
        self.assertFalse(res2["saved"])
        self.assertTrue(res2["configured"])
        self.assertEqual(res2["ls_address"], "localhost:49766")

        fake_resp = MagicMock(status_code=200)
        with patch.dict("os.environ", {"ANTIGRAVITY_LS_ADDRESS": "", "ANTIGRAVITY_CSRF_TOKEN": ""}), \
                patch.object(ag.requests, "post", return_value=fake_resp):
            health = ag.check_bridge_health()
        self.assertTrue(health["ok"])
        self.assertEqual(health["ls_address"], "localhost:49766")

        from core.tele import system_bot

        kb = system_bot.server_keyboard(False, False)
        cbs = [btn.callback_data for row in kb.inline_keyboard for btn in row]
        self.assertIn("sys:ag_sync", cbs)

        hooks_file = Path(__file__).resolve().parents[1] / ".agents" / "hooks.json"
        self.assertTrue(hooks_file.is_file())
        hooks_data = json.loads(hooks_file.read_text(encoding="utf-8"))
        self.assertIn("SessionStart", hooks_data["sync-antigravity-bridge"])


class RemakeSceneCountTests(unittest.TestCase):
    """1 scene of 10 s per 10 s of the imported video (not always 3)."""

    def test_scene_count_follows_video_length(self) -> None:
        from core import antigravity_bridge as ag

        cases = {0: 3, 5: 1, 10: 1, 12: 1, 13: 2, 20: 2, 22: 2, 25: 3, 30: 3, 41: 4, 59: 6, 120: 6}
        self.assertEqual({sec: ag.remake_scene_count(sec) for sec in cases}, cases)

    def test_both_modes_ask_for_exactly_that_many_scenes(self) -> None:
        from core import antigravity_bridge as ag

        for mode in (ag.REMAKE_MODE_SILENT_MONKEY, ag.REMAKE_MODE_DIALOGUE):
            prompt = ag.build_video_remake_prompt(
                Path("clip.mp4"), "rmk_x", remake_mode=mode, scene_count=1, seconds=9.6
            )
            self.assertIn("ĐÚNG 1 CẢNH × 10s", prompt)
            self.assertIn("video gốc ~10s", prompt)
            self.assertIn("1 cảnh duy nhất", prompt)
            self.assertNotIn("3 cảnh", prompt)
        prompt = ag.build_video_remake_prompt(
            Path("clip.mp4"), "rmk_x", remake_mode=ag.REMAKE_MODE_SILENT_MONKEY, scene_count=4, seconds=40
        )
        self.assertIn("mảng `scenes` phải có ĐÚNG 4 phần tử", prompt)
        self.assertIn("Cảnh 2 → Cảnh 3 (Leo thang dần", prompt)

    def test_length_is_read_from_the_file_when_not_given(self) -> None:
        from core import antigravity_bridge as ag

        with patch.object(ag, "video_seconds", return_value=21.0):
            prompt = ag.build_video_remake_prompt(Path("clip.mp4"), "rmk_x", remake_mode=ag.REMAKE_MODE_SILENT_MONKEY)
        self.assertIn("ĐÚNG 2 CẢNH × 10s", prompt)
        self.assertEqual(ag.video_seconds(Path("khong-co-file.mp4")), 0.0)


if __name__ == "__main__":
    unittest.main()
