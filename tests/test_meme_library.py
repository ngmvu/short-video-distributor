from __future__ import annotations

import asyncio
import json
from datetime import datetime, timedelta
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

from core import meme_library as ml
from core import publish_schedule as ps
from core import storage
from core.tele import meme_bot, schedule_bot
from core.watermark import LogoNotRemovedError
from tests.test_publish_schedule import StorageIsolation, _at, _idea

VERTICAL = {"width": 720, "height": 1280, "fps": "24", "has_audio": True, "duration": 8.0}
MEME = {"width": 640, "height": 360, "fps": "30", "has_audio": True, "duration": 4.0}


def _probe_for(mapping: dict[str, dict]):
    return lambda path: mapping.get(Path(path).name, MEME)


class MemeIsolation(StorageIsolation):
    def setUp(self) -> None:
        super().setUp()
        root = Path(self.tmp.name) / "memes"
        for p in (patch.object(ml, "MEME_DIR", root), patch.object(ml, "INDEX_FILE", root / "memes.json")):
            p.start()
            self.patches.append(p)
        meme_bot._waiting.clear()

    def add(self, name: str = "", duration: float = 3.0) -> dict:
        src = Path(self.tmp.name) / f"src-{len(ml.list_memes())}.mp4"
        src.write_bytes(b"x")
        with patch("core.youtube.outro._probe", return_value={**MEME, "duration": duration}):
            return ml.add_meme(src, name)


class MemeLibraryTests(MemeIsolation):
    def test_add_rename_use_and_delete(self) -> None:
        first = self.add("/meme ông chú cười sặc")
        second = self.add()
        self.assertEqual(first["name"], "ông chú cười sặc")  # the /meme caption prefix is dropped
        self.assertEqual(second["name"], "Meme 2")
        self.assertEqual([m["id"] for m in ml.list_memes()], [first["id"], second["id"]])
        self.assertTrue(ml.meme_path(first).is_file())
        self.assertEqual(ml.rename_meme(second["id"], "  khỉ   lắc đầu ")["name"], "khỉ lắc đầu")
        ml.mark_used(first["id"])
        self.assertEqual(ml.get_meme(first["id"])["uses"], 1)
        self.assertEqual(ml.choice_label(first["id"]), "🎭 ông chú cười sặc")
        self.assertEqual(ml.choice_label("auto"), "🤖 AI chọn")
        ml.delete_meme(first["id"])
        self.assertFalse(ml.meme_path(first).exists())
        self.assertEqual(ml.choice_label(first["id"]), "(meme đã xóa → AI chọn)")

    def test_too_long_or_broken_videos_are_refused(self) -> None:
        with self.assertRaises(ml.MemeError):
            self.add(duration=ml.MAX_IMPORT_SECONDS + 1)
        with self.assertRaises(ml.MemeError):
            self.add(duration=0)
        self.assertEqual(ml.list_memes(), [])

    def test_snap_moves_to_the_end_of_the_line_only_when_close(self) -> None:
        gaps = [(0.0, 0.2), (3.0, 4.5), (7.6, float("inf"))]
        self.assertAlmostEqual(ml.snap_to_pause(2.6, gaps), 3.12)
        self.assertEqual(ml.snap_to_pause(5.8, gaps), 5.8)  # nothing within 1.5 s
        self.assertAlmostEqual(ml.snap_to_pause(7.0, gaps), 7.72)
        self.assertEqual(ml.snap_to_pause(0.1, [(0.0, 0.2)]), 0.1)  # leading silence is ignored

    def test_plan_off_or_empty_library_means_no_meme(self) -> None:
        self.assertIsNone(ml.plan_meme(Path("v.mp4"), "off"))
        self.assertIsNone(ml.plan_meme(Path("v.mp4"), "auto"))  # library empty

    def test_plan_auto_uses_geminis_moment_and_meme(self) -> None:
        self.add("khỉ lắc đầu")
        laugh = self.add("ông chú cười sặc")
        answer = {"seconds": 5.1, "meme_id": laugh["id"], "reason": "chú bị khỉ lừa"}
        with patch("core.youtube.outro._probe", return_value=VERTICAL), \
                patch.object(ml, "find_funniest_moment", return_value=answer) as ask, \
                patch.object(ml, "pauses", return_value=[(5.4, 6.0)]):
            plan = ml.plan_meme(Path("v.mp4"), "auto", _idea("A", 8))
        self.assertEqual(plan["meme"]["id"], laugh["id"])
        self.assertAlmostEqual(plan["at"], 5.52)
        self.assertEqual(plan["reason"], "chú bị khỉ lừa")
        self.assertEqual(len(ask.call_args.args[3]), 2)  # Gemini is shown the memes to choose from

    def test_plan_fixed_meme_and_gemini_failure_goes_to_the_end(self) -> None:
        fixed = self.add("cười sặc")
        self.add("khác")
        with patch("core.youtube.outro._probe", return_value=VERTICAL), \
                patch.object(ml, "find_funniest_moment", side_effect=RuntimeError("429")) as ask:
            plan = ml.plan_meme(Path("v.mp4"), fixed["id"])
        self.assertEqual(plan["meme"]["id"], fixed["id"])
        self.assertEqual(plan["at"], 8.0)
        self.assertEqual(ask.call_args.args[3], [])  # a fixed meme: Gemini only finds the second

    def test_deleted_fixed_meme_falls_back_to_ai_choice(self) -> None:
        keep = self.add("còn")
        with patch("core.youtube.outro._probe", return_value=VERTICAL), \
                patch.object(ml, "find_funniest_moment", return_value={"seconds": 99, "meme_id": None}):
            plan = ml.plan_meme(Path("v.mp4"), "deadbeef")
        self.assertEqual(plan["meme"]["id"], keep["id"])
        self.assertEqual(plan["at"], 8.0)  # an impossible second → the end

    def test_plan_falls_back_to_script_meme_plan_when_live_analysis_fails(self) -> None:
        self.add("khỉ lắc đầu")
        laugh = self.add("ông chú cười sặc")
        idea = {
            **_idea("Khỉ", 8, scenes=3),
            "skill": "antigravity (SKILL.md)",
            "meme_plan": {
                "funny_scene": 2,
                "funny_after_line": 2,
                "meme_id": laugh["id"],
                "meme_reason": "khỉ bóc mẽ ở cảnh 2",
            },
        }
        with patch("core.youtube.outro._probe", return_value={**VERTICAL, "duration": 24.0}), \
                patch.object(ml, "find_funniest_moment", side_effect=RuntimeError("no key")), \
                patch.object(ml, "pauses", return_value=[(15.2, 16.0)]):
            plan = ml.plan_meme(Path("v-nologo.mp4"), "auto", idea)
        self.assertEqual(plan["meme"]["id"], laugh["id"])
        self.assertAlmostEqual(plan["at"], 15.32)
        self.assertEqual(plan["reason"], "khỉ bóc mẽ ở cảnh 2")

    def test_filter_splits_the_video_around_the_meme(self) -> None:
        middle = ml._insert_filter(VERTICAL, MEME, 3.12, 4.0)
        self.assertIn("[mv0]trim=end=3.120", middle)
        self.assertIn("[mv1]trim=start=3.120", middle)
        self.assertIn("concat=n=3:v=1:a=1", middle)
        self.assertIn("scale=720:1280:force_original_aspect_ratio=decrease", middle)
        end = ml._insert_filter(VERTICAL, {**MEME, "has_audio": False}, 7.9, 2.0)
        self.assertIn("concat=n=2:v=1:a=1", end)  # at the very end: just appended
        self.assertIn("anullsrc=r=48000:cl=stereo,atrim=duration=2.000[a1]", end)

    def test_insert_keeps_the_logo_free_name(self) -> None:
        def fake_run(cmd, **_):
            Path(cmd[-1]).write_bytes(b"out")
            return MagicMock(returncode=0)

        video = Path(self.tmp.name) / "clip-full-nologo.mp4"
        with patch("core.youtube.outro._probe", side_effect=_probe_for({video.name: VERTICAL})), \
                patch.object(ml.subprocess, "run", side_effect=fake_run):
            out = ml.insert_meme(video, Path("m.mp4"), 3.0)
        self.assertEqual(out.name, "clip-full-nologo-meme.mp4")
        from core.watermark import is_logo_free

        self.assertTrue(is_logo_free(out))


class SceneLogoThenMergeTests(MemeIsolation):
    def test_each_scene_is_cleaned_before_merging(self) -> None:
        clips = []
        for n in (1, 2, 3):
            clip = Path(self.tmp.name) / f"t-scene{n}.mp4"
            clip.write_bytes(b"x")
            clips.append(clip)
        full = Path(self.tmp.name) / "t-full.mp4"
        clean = lambda path, prefer: path.with_name(path.stem + "-nologo.mp4")  # noqa: E731
        with patch("core.watermark.ensure_logo_free", side_effect=clean) as logo, \
                patch("core.flow_runner.merge_clips", side_effect=lambda c, dst: dst) as merge:
            out = ps.prepare_video(full, {"logo_mode": "sticker"}, clips)
        self.assertEqual([c.args[0] for c in logo.call_args_list], clips)  # never the merged video
        self.assertTrue(all(c.kwargs["prefer"] == "sticker" for c in logo.call_args_list))
        self.assertEqual([p.name for p in merge.call_args.args[0]],
                         ["t-scene1-nologo.mp4", "t-scene2-nologo.mp4", "t-scene3-nologo.mp4"])
        self.assertEqual(out.name, "t-full-nologo.mp4")

    def test_a_scene_that_keeps_its_logo_blocks_the_post(self) -> None:
        clips = []
        for n in (1, 2):
            clip = Path(self.tmp.name) / f"t-scene{n}.mp4"
            clip.write_bytes(b"x")
            clips.append(clip)

        def clean(path, prefer):
            if path.name == "t-scene2.mp4":
                raise LogoNotRemovedError("không thấy logo")
            return path

        with patch("core.watermark.ensure_logo_free", side_effect=clean), \
                patch("core.flow_runner.merge_clips") as merge:
            with self.assertRaises(LogoNotRemovedError) as caught:
                ps.prepare_video(Path("t-full.mp4"), {}, clips)
        self.assertIn("Cảnh 2", str(caught.exception))
        merge.assert_not_called()

    def test_single_video_is_cleaned_as_a_whole(self) -> None:
        with patch("core.watermark.ensure_logo_free", return_value=Path("v-nologo.mp4")) as logo:
            self.assertEqual(ps.prepare_video(Path("v.mp4"), {}), Path("v-nologo.mp4"))
        logo.assert_called_once_with(Path("v.mp4"), prefer="remove")

    def test_meme_goes_in_after_the_logo_and_before_the_outro(self) -> None:
        meme = self.add("cười sặc")
        item = {"id": "x", "idea": _idea("Khỉ", 8), "schedule": {
            "publish_at": (datetime.now() + timedelta(hours=2)).astimezone().isoformat(),
            "platforms": ["youtube"], "outro": {"youtube": True}, "meme": "auto"}}
        order: list[str] = []
        plan = {"meme": meme, "at": 3.1, "reason": "cú bẻ lái"}

        def prepare(path, schedule, clips=None):
            order.append("logo")
            return Path("t-full-nologo.mp4")

        def insert(video, meme_file, at):
            order.append(f"meme:{video.name}@{at}")
            return Path("t-full-nologo-meme.mp4")

        def outro(video, schedule):
            order.append(f"outro:{video.name}")
            return Path("t-full-nologo-meme-outro.mp4"), True

        with patch.object(ps, "prepare_video", side_effect=prepare), \
                patch.object(ml, "plan_meme", return_value=plan), \
                patch.object(ml, "insert_meme", side_effect=insert), \
                patch.object(ps, "add_outro", side_effect=outro), \
                patch("core.social_uploader.publish_to_social",
                      return_value={"youtube": {"success": True}}) as publish:
            status = ps.publish_scheduled(item, Path("t-full.mp4"), [Path("a"), Path("b")])
        self.assertEqual(order, ["logo", "meme:t-full-nologo.mp4@3.1", "outro:t-full-nologo-meme.mp4"])
        self.assertEqual(publish.call_args.args[0], "t-full-nologo-meme-outro.mp4")
        self.assertEqual(status["meme"], {"name": "cười sặc", "at": 3.1, "reason": "cú bẻ lái"})
        self.assertEqual(ml.get_meme(meme["id"])["uses"], 1)

    def test_a_failing_meme_never_blocks_the_post(self) -> None:
        self.add("cười")
        with patch.object(ml, "plan_meme", side_effect=RuntimeError("ffmpeg hỏng")):
            video, info = ps.add_meme(Path("v.mp4"), {"meme": "random"})
        self.assertEqual(video, Path("v.mp4"))
        self.assertIn("ffmpeg hỏng", info["error"])
        self.assertEqual(ps.add_meme(Path("v.mp4"), {}), (Path("v.mp4"), None))  # off by default

    def test_schedule_block_carries_the_meme_choice(self) -> None:
        self.assertEqual(ps.schedule_for(_at(19))["meme"], "off")
        ps.update_config(meme="auto")
        self.assertEqual(ps.schedule_for(_at(19))["meme"], "auto")


class MemeTelegramTests(MemeIsolation):
    def _query(self, data: str) -> MagicMock:
        query = MagicMock()
        query.data = data
        query.message.chat_id = 42
        query.answer = AsyncMock()
        query.edit_message_reply_markup = AsyncMock()
        query.edit_message_text = AsyncMock()
        query.message.reply_text = AsyncMock()
        return query

    def _buttons(self, markup) -> dict[str, str]:
        return {b.text: b.callback_data for row in markup.inline_keyboard for b in row}

    def test_each_scheduled_idea_can_pick_its_own_meme(self) -> None:
        meme = self.add("cười sặc")
        publish_at = _at(19)
        schedule = ps.schedule_for(publish_at)
        storage.append_pending_draft("d1", _idea("A", 8), source="schedule", schedule=schedule)
        buttons = self._buttons(schedule_bot.draft_markup("d1", publish_at, "off"))
        self.assertEqual(buttons["🎭 Meme video này: Tắt"], "meme:d:d1")

        query = self._query("meme:d:d1")
        asyncio.run(meme_bot.handle_callback(query))
        picker = self._buttons(query.edit_message_reply_markup.call_args.kwargs["reply_markup"])
        self.assertEqual(picker["✅ Tắt"], "meme:dset:d1:off")
        self.assertEqual(picker["🎭 cười sặc"], f"meme:dset:d1:{meme['id']}")

        query = self._query(f"meme:dset:d1:{meme['id']}")
        asyncio.run(meme_bot.handle_callback(query))
        draft = json.loads(self.drafts.read_text(encoding="utf-8"))[0]
        self.assertEqual(draft["schedule"]["meme"], meme["id"])
        restored = self._buttons(query.edit_message_reply_markup.call_args.kwargs["reply_markup"])
        self.assertIn("🎭 Meme video này: 🎭 cười sặc", restored)
        self.assertEqual(ps.meme_choice(ps.load_config()), "off")  # the schedule default is untouched

    def test_meme_change_reaches_an_approved_queue_item(self) -> None:
        schedule = ps.schedule_for(_at(19))
        storage.append_pending_draft("d2", _idea("B", 8), source="schedule", schedule=schedule)
        storage.enqueue_draft_with_options("d2", publish=False)
        self.assertEqual(storage.update_draft_schedule("d2", meme="random")["meme"], "random")
        queue = json.loads(self.queue.read_text(encoding="utf-8"))
        self.assertEqual(queue[0]["schedule"]["meme"], "random")
        self.assertIsNone(storage.update_draft_schedule("nope", meme="auto"))

    def test_schedule_menu_sets_the_default_meme(self) -> None:
        self.add("cười sặc")
        buttons = self._buttons(schedule_bot.config_markup(ps.load_config()))
        self.assertEqual(buttons["🎭 Meme: Tắt"], "meme:pick:l")
        self.assertEqual(buttons["🎭 Kho meme"], "meme:list")
        query = self._query("meme:set:l:auto")
        asyncio.run(meme_bot.handle_callback(query))
        self.assertEqual(ps.meme_choice(ps.load_config()), "auto")
        self.assertIn("🎭 Meme chèn sau đoạn cười nhất: <b>🤖 AI chọn</b>",
                      query.edit_message_text.call_args.args[0])

    def test_deleting_the_schedule_meme_switches_to_ai_choice(self) -> None:
        meme = self.add("cười sặc")
        ps.update_config(meme=meme["id"])
        asyncio.run(meme_bot.handle_callback(self._query(f"meme:delyes:{meme['id']}")))
        self.assertEqual(ml.list_memes(), [])
        self.assertEqual(ps.meme_choice(ps.load_config()), "auto")

    def test_videos_are_memes_only_in_add_mode_or_with_a_meme_caption(self) -> None:
        message = MagicMock(chat_id=42, caption="", video=MagicMock(file_size=10, file_name="a.mp4"))
        self.assertFalse(asyncio.run(meme_bot.handle_video(message)))

        async def download(custom_path):
            Path(custom_path).write_bytes(b"x")

        message = MagicMock(chat_id=42, caption="/meme ông chú cười sặc", video=None, document=None)
        message.animation = MagicMock(file_size=10, file_name="gif.mp4")
        message.animation.get_file = AsyncMock(return_value=MagicMock(download_to_drive=download))
        message.reply_text = AsyncMock(return_value=MagicMock(edit_text=AsyncMock()))
        with patch("core.youtube.outro._probe", return_value=MEME):
            self.assertTrue(asyncio.run(meme_bot.handle_video(message)))
        self.assertEqual([m["name"] for m in ml.list_memes()], ["ông chú cười sặc"])
        self.assertEqual(list(ml.MEME_DIR.glob("_incoming-*")), [])  # moved into the library

    def test_antigravity_draft_can_pick_meme_via_meme_bot(self) -> None:
        meme = self.add("cười sặc")
        idea = {**_idea("Khỉ", 8), "skill": "antigravity (SKILL.md)", "auto_meme": True}
        storage.append_pending_draft("ag1", idea, source="antigravity")

        query = self._query("meme:a:ag1")
        asyncio.run(meme_bot.handle_callback(query))
        picker = self._buttons(query.edit_message_reply_markup.call_args.kwargs["reply_markup"])
        self.assertEqual(picker["🎭 cười sặc"], f"meme:aset:ag1:{meme['id']}")

        query = self._query(f"meme:aset:ag1:{meme['id']}")
        asyncio.run(meme_bot.handle_callback(query))
        draft = json.loads(self.drafts.read_text(encoding="utf-8"))[0]
        self.assertEqual(draft["idea"]["meme_choice"], meme["id"])
        restored = self._buttons(query.edit_message_reply_markup.call_args.kwargs["reply_markup"])
        self.assertEqual(restored["🎭 Meme (sau xóa logo): 🎭 cười sặc"], "meme:a:ag1")
