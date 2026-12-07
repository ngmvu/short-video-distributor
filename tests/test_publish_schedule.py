from __future__ import annotations

import asyncio
import json
import tempfile
import unittest
from datetime import datetime, time, timedelta, timezone
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

import core.storage as storage
from core import idea_bank
from core import publish_schedule as ps
from core.gemini import idea_generator
from core.tele import approval_bot, schedule_bot

# Slot dates near today: the schedule prunes generated/batch records older than 14 days,
# so fixed calendar dates would start failing two weeks later.
_DAY = datetime.now().date() + timedelta(days=1)


def _at(hour: int, minute: int = 0, days: int = 0) -> datetime:
    return datetime.combine(_DAY + timedelta(days=days), time(hour, minute))



def _run(coro):
    return asyncio.run(coro)


def _idea(title: str, score: float, scenes: int = 3) -> dict:
    return {
        "title": title,
        "viral_score": score,
        "scene_count_reason": f"{scenes} cảnh",
        "scenes": [
            {"prompt": f"scene {n} prompt", "dialogue": f'@nguoi: "câu {n}"', "duration": "10s"}
            for n in range(1, scenes + 1)
        ],
        "social_posts": {"youtube": {"title": f"{title} #Shorts", "caption": "cap", "hashtags": "#haihuoc"}},
    }


class StorageIsolation(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        root = Path(self.tmp.name)
        self.drafts = root / "drafts.json"
        self.queue = root / "queue.json"
        self.drafts.write_text("[]", encoding="utf-8")
        self.queue.write_text("[]", encoding="utf-8")
        from core import antigravity_bridge as ag
        from core import config as app_config

        self.patches = [
            patch.object(ps, "CONFIG_FILE", root / "publish_schedule.json"),
            patch.object(ps, "STORAGE_DIR", root),
            patch.object(app_config, "RUNTIME_PREFS_FILE", root / "runtime_prefs.json"),
            patch.object(ag, "BRIDGE_FILE", root / "antigravity_bridge.json"),
            patch.object(ag, "STORAGE_DIR", root),
            patch.object(idea_bank, "BANK_FILE", root / "idea_bank.json"),
            patch.object(idea_bank, "STORAGE_DIR", root),
            patch.object(idea_bank, "refill_from_social", return_value=[]),
            patch.object(idea_bank, "refill_from_trends", return_value=0),
            patch.object(storage, "DRAFTS_FILE", self.drafts),
            patch.object(storage, "APPROVED_QUEUE_FILE", self.queue),
            patch.object(storage, "QUEUE_LOCK_FILE", root / "queue.lock"),
            patch.object(storage, "ensure_storage", lambda: None),
            patch.object(approval_bot, "DRAFTS_FILE", self.drafts),
            patch("core.config.get_setting", return_value="42"),
        ]
        for p in self.patches:
            p.start()
        schedule_bot._running.clear()
        schedule_bot._waiting.clear()

    def tearDown(self) -> None:
        for p in self.patches:
            p.stop()
        self.tmp.cleanup()


class ScheduleConfigTests(StorageIsolation):
    def test_logo_is_always_hidden_never_kept(self) -> None:
        self.assertEqual(ps.logo_mode({}), "remove")
        self.assertEqual(ps.logo_mode({"remove_logo": False}), "remove")  # old "keep the logo" → remove
        self.assertEqual(ps.logo_mode({"logo_mode": "none"}), "remove")
        self.assertEqual(ps.logo_mode({"remove_logo": True, "logo_mode": "sticker"}), "sticker")
        self.assertEqual(ps.LOGO_MODES, ("remove", "sticker"))
        ps.update_config(logo_mode="sticker")
        schedule = ps.schedule_for(_at(19, 0))
        self.assertEqual((schedule["logo_mode"], schedule["remove_logo"]), ("sticker", True))

        from core import watermark
        sticker_out = MagicMock(output=Path("v-sticker.mp4"))
        with patch.object(watermark, "cover_logo_with_sticker", return_value=sticker_out) as cover, \
                patch.object(watermark, "remove_gemini_watermark") as remove:
            self.assertEqual(ps.prepare_video(Path("v.mp4"), schedule), Path("v-sticker.mp4"))
        cover.assert_called_once_with(Path("v.mp4"), force=False)
        remove.assert_not_called()

    def test_ensure_logo_free_falls_back_then_refuses(self) -> None:
        from core import watermark

        err = watermark.WatermarkError("Không thấy logo ✦")
        self.assertEqual(watermark.ensure_logo_free(Path("v-nologo-outro.mp4")), Path("v-nologo-outro.mp4"))
        removed = MagicMock(output=Path("v-nologo.mp4"))
        covered = MagicMock(output=Path("v-sticker.mp4"))
        with patch.object(watermark, "remove_gemini_watermark", return_value=removed), \
                patch.object(watermark, "cover_logo_with_sticker") as cover:
            self.assertEqual(watermark.ensure_logo_free(Path("v.mp4")), Path("v-nologo.mp4"))
        cover.assert_not_called()
        # not found → sticker on the detected logo, then a sticker forced on its usual spot
        with patch.object(watermark, "remove_gemini_watermark", side_effect=err), \
                patch.object(watermark, "cover_logo_with_sticker", side_effect=[err, covered]) as cover:
            self.assertEqual(watermark.ensure_logo_free(Path("v.mp4")), Path("v-sticker.mp4"))
        self.assertEqual([c.kwargs["force"] for c in cover.call_args_list], [False, True])
        with patch.object(watermark, "remove_gemini_watermark", side_effect=err), \
                patch.object(watermark, "cover_logo_with_sticker", side_effect=err):
            with self.assertRaises(watermark.LogoNotRemovedError):
                watermark.ensure_logo_free(Path("v.mp4"))

    def test_nothing_is_published_while_the_logo_is_still_there(self) -> None:
        from core import social_uploader, watermark

        with tempfile.TemporaryDirectory() as tmp:
            video = Path(tmp) / "raw.mp4"
            video.write_bytes(b"x")
            with patch.object(watermark, "ensure_logo_free", side_effect=watermark.LogoNotRemovedError("CHƯA ĐĂNG")), \
                    patch.object(social_uploader, "_youtube_upload") as yt, \
                    patch.object(social_uploader, "_facebook_upload") as fb:
                statuses = social_uploader.publish_to_social(
                    str(video), platform_configs={"youtube": {"enabled": True}, "facebook": {"enabled": False}},
                )
        yt.assert_not_called()
        fb.assert_not_called()
        self.assertIn("CHƯA ĐĂNG", statuses["youtube"]["error"])
        self.assertTrue(statuses["facebook"]["skipped"])

    def test_parse_slots(self) -> None:
        self.assertEqual(ps.parse_slots("11:30, 19h 7.05 21 25:00 abc"), ["11:30", "19:00", "07:05", "21:00"])

    def test_ideas_are_due_lead_hours_before_each_slot_once(self) -> None:
        ps.update_config(enabled=True, slots=["19:00", "11:30"], lead_hours=3)
        config = ps.load_config()
        self.assertEqual(config["slots"], ["11:30", "19:00"])
        self.assertEqual(ps.due_posts(config, _at(15, 59)), [])
        due = ps.due_posts(config, _at(16, 0))
        self.assertEqual(due, [_at(19, 0)])
        ps.mark_generated(due[0])
        self.assertEqual(ps.due_posts(ps.load_config(), _at(16, 5)), [])
        # disabled -> nothing
        ps.update_config(enabled=False)
        self.assertEqual(ps.due_posts(ps.load_config(), _at(16, 0, days=1)), [])

    def test_youtube_publish_at_is_none_when_the_slot_passed(self) -> None:
        now = datetime(2026, 11, 21, 12, 0, tzinfo=timezone.utc)
        future = {"publish_at": (now + timedelta(hours=3)).isoformat()}
        self.assertEqual(ps.youtube_publish_at(future, now), now + timedelta(hours=3))
        self.assertIsNone(ps.youtube_publish_at({"publish_at": (now - timedelta(minutes=5)).isoformat()}, now))

    def test_pick_best_uses_viral_score_and_ignores_skipped(self) -> None:
        drafts = [
            {"id": "a", "state": "pending", "idea": _idea("A", 7)},
            {"id": "b", "state": "skipped", "idea": _idea("B", 9.5)},
            {"id": "c", "state": "pending", "idea": _idea("C", 8.2)},
        ]
        self.assertEqual(ps.pick_best(drafts)["id"], "c")
        self.assertIsNone(ps.pick_best([{"id": "b", "state": "skipped", "idea": _idea("B", 9)}]))

    def test_publish_scheduled_sends_youtube_only_with_publish_at(self) -> None:
        publish_at = (datetime.now() + timedelta(hours=2)).astimezone()
        item = {"id": "x", "idea": _idea("Khỉ bán vàng", 8), "schedule": {
            "publish_at": publish_at.isoformat(), "remove_logo": True, "platforms": ["youtube"]}}
        with patch.object(ps, "prepare_video", return_value=Path("clean.mp4")), \
                patch("core.social_uploader.publish_to_social",
                      return_value={"youtube": {"success": True, "url": "https://youtu.be/x"}}) as publish:
            status = ps.publish_scheduled(item, Path("raw.mp4"))
        configs = publish.call_args.kwargs["platform_configs"]
        self.assertEqual(publish.call_args.args[0], "clean.mp4")
        self.assertTrue(configs["youtube"]["enabled"])
        self.assertFalse(configs["tiktok"]["enabled"] or configs["facebook"]["enabled"])
        self.assertEqual(configs["youtube"]["title"], "Khỉ bán vàng #Shorts")
        self.assertAlmostEqual(configs["youtube"]["publish_at"].timestamp(), publish_at.timestamp(), delta=1)
        self.assertTrue(status["success"])
        self.assertEqual(status["video"], "clean.mp4")

    def test_schedule_block_carries_platforms_and_per_platform_outro(self) -> None:
        when = _at(19, 0)
        default = ps.schedule_for(when)
        self.assertEqual(default["platforms"], ["youtube", "facebook"])
        self.assertEqual(default["outro"], {"youtube": True, "facebook": False})  # Reels: no outro by default
        ps.update_config(youtube_enabled=False, facebook_outro=True)
        only_fb = ps.schedule_for(when)
        self.assertEqual(only_fb["platforms"], ["facebook"])
        self.assertEqual(only_fb["outro"], {"facebook": True})
        self.assertEqual(ps.platforms_label(only_fb), "Facebook Reels")
        ps.update_config(youtube_enabled=True, append_outro=False, youtube_outro=None)
        self.assertFalse(ps.schedule_for(when)["outro"]["youtube"])  # old single switch still respected

    def _publish(self, schedule: dict, results: list[dict]) -> tuple[dict, MagicMock]:
        item = {"id": "x", "idea": _idea("Khỉ bán vàng", 8), "schedule": {
            "publish_at": (datetime.now() + timedelta(hours=2)).astimezone().isoformat(), **schedule}}
        with patch.object(ps, "prepare_video", return_value=Path("clean.mp4")), \
                patch.object(ps, "add_outro", return_value=(Path("clean-outro.mp4"), True)) as outro, \
                patch("core.social_uploader.publish_to_social", side_effect=results) as publish:
            status = ps.publish_scheduled(item, Path("raw.mp4"))
        self.assertLessEqual(outro.call_count, 1)  # the outro is rendered at most once
        return status, publish

    def test_youtube_gets_the_outro_and_facebook_the_clean_video(self) -> None:
        status, publish = self._publish(
            {"platforms": ["youtube", "facebook"], "outro": {"youtube": True, "facebook": False}},
            [{"youtube": {"success": True, "url": "yt"}}, {"facebook": {"success": True, "url": "fb"}}],
        )
        calls = {call.args[0]: call.kwargs["platform_configs"] for call in publish.call_args_list}
        self.assertEqual(set(calls), {"clean-outro.mp4", "clean.mp4"})
        self.assertTrue(calls["clean-outro.mp4"]["youtube"]["enabled"])
        self.assertFalse(calls["clean-outro.mp4"]["facebook"]["enabled"])
        self.assertTrue(calls["clean.mp4"]["facebook"]["enabled"])
        self.assertFalse(calls["clean.mp4"]["youtube"]["enabled"])
        self.assertTrue(status["success"] and status["outro"])
        self.assertEqual(status["facebook"], {"success": True, "url": "fb", "outro": False})

    def test_same_video_for_both_platforms_is_one_upload_call(self) -> None:
        status, publish = self._publish(
            {"platforms": ["youtube", "facebook"], "outro": {"youtube": True, "facebook": True}},
            [{"youtube": {"success": True}, "facebook": {"success": True}}],
        )
        self.assertEqual(publish.call_count, 1)
        self.assertEqual(publish.call_args.args[0], "clean-outro.mp4")
        self.assertTrue(status["facebook"]["outro"])

    def test_report_for_facebook_only_does_not_mention_a_youtube_failure(self) -> None:
        import main

        item = {"id": "x", "idea": {"title": "Khỉ bán vàng"}, "schedule": {"publish_at": _at(19, 0).isoformat()}}
        status = {"success": False, "skipped": True, "video": "clean.mp4",
                  "facebook": {"success": True, "url": "https://fb.com/reel/1", "outro": False}}
        bot = MagicMock(send_message=AsyncMock())
        with patch("core.publish_schedule.publish_scheduled", return_value=status), \
                patch.object(main, "save_publish_report") as report, \
                patch.object(main, "get_setting", return_value="42"):
            _run(main._publish_scheduled_item(item, Path("raw.mp4"), bot))
        text = bot.send_message.call_args.kwargs["text"]
        self.assertNotIn("YouTube", text)
        self.assertIn("📘 <b>Facebook Reels</b> (không outro): ✅ Đã đăng.", text)
        self.assertEqual(set(report.call_args.args[0]["statuses"]), {"facebook"})

    def test_facebook_only_skips_youtube(self) -> None:
        status, publish = self._publish(
            {"platforms": ["facebook"], "outro": {"facebook": False}}, [{"facebook": {"success": True}}],
        )
        configs = publish.call_args.kwargs["platform_configs"]
        self.assertFalse(configs["youtube"]["enabled"])
        self.assertTrue(configs["facebook"]["enabled"])
        self.assertTrue(status["skipped"])
        self.assertIsNone(status["publish_at"])
        self.assertTrue(status["facebook"]["success"])

    def test_facebook_manual_telegram_delivery_skips_fb_api_and_sends_video_caption(self) -> None:
        import main

        idea = _idea("Khỉ bán vàng", 8)
        idea["social_posts"]["facebook"] = {
            "title": "Khỉ bán vàng",
            "caption": "Chú tưởng hời ai ngờ dính bẫy!",
            "hashtags": "#haihuoc #reelsfb #khibietnoi",
        }
        status, publish = self._publish(
            {
                "platforms": ["youtube", "facebook"],
                "facebook_delivery": "telegram",
                "outro": {"youtube": True, "facebook": False},
            },
            [{"youtube": {"success": True, "url": "https://youtu.be/x"}}],
        )
        # Only YouTube API is called; Facebook Graph API is NOT called
        self.assertEqual(publish.call_count, 1)
        configs = publish.call_args.kwargs["platform_configs"]
        self.assertTrue(configs["youtube"]["enabled"])
        self.assertFalse(configs["facebook"]["enabled"])
        self.assertTrue(status["facebook"]["manual"])
        self.assertEqual(status["facebook"]["video"], "clean.mp4")
        self.assertIn("#haihuoc", status["facebook"]["caption"])

        # _publish_scheduled_item sends video + copy-ready caption/hashtag to Telegram
        with tempfile.TemporaryDirectory() as tmp:
            fb_file = Path(tmp) / "clean.mp4"
            fb_file.write_bytes(b"mp4-bytes")
            status["facebook"]["video_path"] = str(fb_file)
            status["facebook"]["caption"] = "Chú tưởng hời!\n\n#haihuoc #reelsfb"
            item = {"id": "x", "idea": idea, "schedule": {"publish_at": _at(19, 0).isoformat()}}
            bot = MagicMock(send_message=AsyncMock())
            with patch("core.publish_schedule.publish_scheduled", return_value=status), \
                    patch.object(main, "save_publish_report"), \
                    patch.object(main, "get_setting", return_value="42"), \
                    patch("core.tele.notifier._send_single_video_file", new_callable=AsyncMock) as send_vid:
                _run(main._publish_scheduled_item(item, Path("raw.mp4"), bot))
            send_vid.assert_awaited_once()
            self.assertEqual(bot.send_message.await_count, 2)
            caption_msg = bot.send_message.await_args_list[1].kwargs["text"]
            self.assertIn("Caption &amp; Hashtag" if "&amp;" in caption_msg else "Caption & Hashtag", caption_msg)
            self.assertIn("#haihuoc #reelsfb", caption_msg)


class ScheduleBotTests(StorageIsolation):
    def _bot(self) -> MagicMock:
        bot = MagicMock()
        bot.send_message = AsyncMock()
        return bot

    def _generate(self, bot, now) -> None:
        async def scenario() -> None:
            await schedule_bot.tick(bot, now)
            await asyncio.gather(*schedule_bot._background_tasks)

        with patch("core.gemini.idea_generator.generate_skill_ideas",
                   return_value=[_idea("Ý A", 7.5), _idea("Ý B", 9.0)]):
            _run(scenario())

    def test_menu_toggles_each_platform_and_its_outro_but_keeps_one_on(self) -> None:
        def press(data: str) -> MagicMock:
            query = MagicMock()
            query.data = data
            query.answer = AsyncMock()
            query.edit_message_text = AsyncMock()
            _run(schedule_bot.handle_callback(query))
            return query

        buttons = [b.callback_data for row in schedule_bot.config_markup(ps.load_config()).inline_keyboard for b in row]
        for data in ("lich:on_youtube", "lich:outro_youtube", "lich:on_facebook", "lich:outro_facebook"):
            self.assertIn(data, buttons)
        press("lich:outro_facebook")
        press("lich:on_youtube")  # YouTube off, Facebook only
        config = ps.load_config()
        self.assertFalse(ps.platform_enabled(config, "youtube"))
        self.assertTrue(ps.platform_outro(config, "facebook"))
        refused = press("lich:on_facebook")  # would leave nothing to publish to
        self.assertTrue(refused.answer.call_args.kwargs.get("show_alert"))
        self.assertTrue(ps.platform_enabled(ps.load_config(), "facebook"))
        text = schedule_bot.config_text(ps.load_config())
        self.assertIn("▶️ YouTube (API, hẹn đúng giờ): <b>Tắt</b>", text)
        self.assertIn("📘 Facebook Reels (gửi Tele tự đăng): <b>Bật</b> · có outro mời đăng ký", text)

    def test_plan_shows_which_video_goes_out_in_each_slot(self) -> None:
        now = _at(11)
        reports_file = Path(self.tmp.name) / "publish_reports.json"

        def draft(draft_id: str, title: str, score: float, state: str, when: datetime) -> dict:
            return {"id": draft_id, "idea": _idea(title, score), "state": state, "source": "schedule",
                    "schedule": ps.schedule_for(when)}

        ps.update_config(
            enabled=True, slots=["06:30", "08:00", "12:00", "19:00", "21:00"], lead_hours=3,
            auto_approve_minutes=60,
            batches={
                ps._slot_key(_at(6, 30)): {"sent_at": _at(3, 30).isoformat(), "draft_ids": ["a1", "a2"],
                                            "approved": "manual"},
                ps._slot_key(_at(12)): {"sent_at": _at(9).isoformat(), "draft_ids": ["b1"], "approved": "auto"},
                ps._slot_key(_at(19)): {"sent_at": (now - timedelta(minutes=10)).isoformat(),
                                        "draft_ids": ["c1", "c2"], "approved": None},
            },
        )
        drafts = [
            draft("a1", "Khỉ trả giá", 8.5, "processed", _at(6, 30)),
            draft("a2", "Ý bị loại", 6.0, "pending", _at(6, 30)),
            draft("b1", "Khỉ đi siêu thị", 9.0, "approved", _at(12)),
            draft("c1", "Khỉ học lái xe", 7.0, "pending", _at(19)),
            draft("c2", "Khỉ đi xem bói", 8.0, "pending", _at(19)),
            draft("e1", "Video lẻ", 6.5, "approved", _at(15, 45)),
        ]
        self.drafts.write_text(json.dumps(drafts), encoding="utf-8")
        self.queue.write_text(json.dumps([
            {"id": "b1", "idea": drafts[2]["idea"], "schedule": drafts[2]["schedule"]},
            {"id": "e1", "idea": drafts[5]["idea"], "schedule": drafts[5]["schedule"]},
        ]), encoding="utf-8")
        reports_file.write_text(json.dumps([{
            "item_id": "a1",
            "statuses": {"youtube": {"success": True}, "facebook": {"success": True, "manual": True}},
        }]), encoding="utf-8")

        with patch.object(storage, "PUBLISH_REPORTS_FILE", reports_file), \
                patch.object(ps, "_worker_running", return_value=True):
            plan = ps.slot_plan(now=now)
            text = schedule_bot.plan_text(ps.load_config(), now)

        today = [(r["publish_at"].strftime("%H:%M"), r["state"]) for r in plan if r["publish_at"].date() == _DAY]
        self.assertEqual(today, [
            ("06:30", "published"), ("08:00", "missed"), ("12:00", "rendering"), ("15:45", "queued"),
            ("19:00", "choosing"), ("21:00", "waiting"),
        ])
        tomorrow = [r for r in plan if r["publish_at"].date() != _DAY]
        self.assertEqual([r["state"] for r in tomorrow], ["waiting"] * 5)  # every slot of the next day
        rows = {r["publish_at"].strftime("%H:%M"): r for r in plan if r["publish_at"].date() == _DAY}
        self.assertEqual(rows["06:30"]["title"], "Khỉ trả giá")
        self.assertEqual(rows["15:45"]["queue_pos"], 2)
        self.assertEqual(rows["19:00"]["auto_at"], now + timedelta(minutes=50))
        self.assertEqual(rows["21:00"]["generate_at"], _at(18))

        self.assertIn("⏰ <b>06:30</b>", text)
        self.assertIn("🎞 <b>Khỉ trả giá</b> · ⭐ 8.5/10", text)
        self.assertIn("✅ Đã đăng ▶️✅ 📘📨", text)
        self.assertIn("🎬 Đang tạo video", text)
        self.assertIn("hàng đợi tạo video #2", text)
        self.assertIn("• Khỉ đi xem bói · ⭐ 8/10", text)
        self.assertIn("tự duyệt ý điểm cao nhất lúc 11:50", text)
        self.assertIn("Gemini viết ý tưởng lúc 18:00", text)
        self.assertIn("Đã qua giờ, không có video", text)

        query = MagicMock()
        query.data = "lich:plan"
        query.answer = AsyncMock()
        query.edit_message_text = AsyncMock()
        with patch.object(storage, "PUBLISH_REPORTS_FILE", reports_file), \
                patch.object(ps, "_worker_running", return_value=False):
            _run(schedule_bot.handle_callback(query))
        self.assertIn("Lịch video sắp đăng", query.edit_message_text.await_args.args[0])
        buttons = [b.callback_data for row in schedule_bot.config_markup(ps.load_config()).inline_keyboard for b in row]
        self.assertIn("lich:plan", buttons)

    def test_tick_sends_ideas_with_schedule_then_manual_approval_queues_it(self) -> None:
        ps.update_config(enabled=True, slots=["19:00"], lead_hours=3, ideas_per_slot=2)
        bot = self._bot()
        self._generate(bot, _at(16, 0))

        self.assertEqual(bot.send_message.await_count, 2)
        drafts = json.loads(self.drafts.read_text(encoding="utf-8"))
        self.assertEqual([d["source"] for d in drafts], ["schedule", "schedule"])
        self.assertTrue(drafts[0]["schedule"]["publish_at"].startswith(f"{_DAY.isoformat()}T19:00"))
        markup = bot.send_message.await_args_list[0].kwargs["reply_markup"]
        ok = markup.inline_keyboard[0][0]
        self.assertTrue(ok.text.startswith("🗓 Duyệt → đăng 19:00"))

        query = MagicMock()
        query.data = ok.callback_data
        query.answer = AsyncMock()
        query.edit_message_text = AsyncMock()
        with patch.object(approval_bot, "_auto_start_video_worker_if_needed") as start:
            _run(schedule_bot.handle_callback(query))
        start.assert_called_once_with(publish=False)
        queue = json.loads(self.queue.read_text(encoding="utf-8"))
        self.assertEqual(queue[0]["schedule"]["publish_at"], drafts[0]["schedule"]["publish_at"])
        self.assertFalse(queue[0]["publish"])
        batch = next(iter(ps.load_config()["batches"].values()))
        self.assertEqual(batch["approved"], "manual")

        # a manual approval means no auto-approval later
        with patch.object(approval_bot, "_auto_start_video_worker_if_needed"):
            self.assertEqual(_run(schedule_bot.auto_approve_overdue(bot, datetime.now() + timedelta(hours=2))), 0)

    def test_slot_takes_topic_from_idea_bank_and_alt_keeps_it(self) -> None:
        ps.update_config(enabled=True, slots=["19:00"], lead_hours=3, ideas_per_slot=1)
        idea_bank.add("trend ABC", "trend")
        mine, _ = idea_bank.add("Lương không tăng mà giá tăng là đang được giảm giá chính mình", "user")
        bot = self._bot()
        with patch("core.gemini.idea_generator.generate_skill_ideas",
                   return_value=[_idea("Ý A", 8)]) as generate:
            async def scenario() -> None:
                await schedule_bot.tick(bot, _at(16, 0))
                await asyncio.gather(*schedule_bot._background_tasks)
                # 🔄 Thêm ý khác for the same slot → same topic, no second bank idea burned
                await schedule_bot.generate_for_slot(bot, _at(19, 0), count=1)

            _run(scenario())
        topics = [c.args[0] for c in generate.call_args_list]
        self.assertEqual(topics, [mine["text"], mine["text"]])  # the user's idea beats the trend
        self.assertEqual([e["text"] for e in idea_bank.unused()], ["trend ABC"])
        self.assertIn("Kho ý tưởng", bot.send_message.await_args_list[0].kwargs["text"])

    def test_scan_now_button_scans_and_sends_a_script_for_the_next_slot(self) -> None:
        ps.update_config(enabled=True, slots=["19:00"], lead_hours=3, ideas_per_slot=1)
        idea_bank.add("Ý chú tự gõ", "user")
        fresh, _ = idea_bank.add("Khỉ bán vé số chọc chú", "link", {"url": "https://y.com/9", "platform": "tiktok"})
        bot = self._bot()
        query = MagicMock()
        query.data = "lich:scan"
        query.answer = AsyncMock()
        query.message.reply_text = AsyncMock()
        query.get_bot.return_value = bot
        with patch.object(idea_bank, "refill_from_social", return_value=[fresh]) as scan, \
                patch("core.gemini.idea_generator.generate_skill_ideas", return_value=[_idea("Ý quét", 8)]) as generate:
            async def scenario() -> None:
                await schedule_bot.handle_callback(query)
                await asyncio.gather(*schedule_bot._background_tasks)

            _run(scenario())
        scan.assert_called_once_with(1)
        self.assertEqual(generate.call_args.args[0], fresh["text"])  # the fresh video, not the typed idea
        sent = bot.send_message.await_args_list[-1].kwargs
        self.assertIn("Vừa quét", sent["text"])
        self.assertTrue(sent["reply_markup"].inline_keyboard[0][0].text.startswith("🗓 Duyệt → đăng"))
        self.assertEqual([e["text"] for e in idea_bank.unused()], ["Ý chú tự gõ"])

    def test_empty_bank_falls_back_to_weekday_theme(self) -> None:
        topic = idea_bank.choose_topic(datetime(2026, 11, 25, 19, 0))  # a Wednesday
        self.assertEqual(topic["source"], "weekday")
        self.assertIn("tục ngữ", topic["topic"])
        self.assertIsNone(topic["entry_id"])
        fixed = idea_bank.choose_topic(datetime(2026, 11, 25, 19, 0), "giá vàng")
        self.assertEqual((fixed["source"], fixed["topic"]), ("config", "giá vàng"))

    def test_unapproved_slot_auto_approves_best_idea_after_an_hour(self) -> None:
        ps.update_config(enabled=True, slots=["19:00"], lead_hours=3, auto_approve_minutes=60)
        bot = self._bot()
        self._generate(bot, _at(16, 0))
        sent_at = datetime.fromisoformat(next(iter(ps.load_config()["batches"].values()))["sent_at"])

        with patch.object(approval_bot, "_auto_start_video_worker_if_needed") as start:
            self.assertEqual(_run(schedule_bot.auto_approve_overdue(bot, sent_at + timedelta(minutes=59))), 0)
            self.assertEqual(_run(schedule_bot.auto_approve_overdue(bot, sent_at + timedelta(minutes=60))), 1)
        start.assert_called_once_with(publish=False)
        queue = json.loads(self.queue.read_text(encoding="utf-8"))
        self.assertEqual([q["idea"]["title"] for q in queue], ["Ý B"])  # score 9.0 beats 7.5
        self.assertIn("tự duyệt", bot.send_message.await_args.kwargs["text"])
        self.assertEqual(next(iter(ps.load_config()["batches"].values()))["approved"], "auto")

    def test_auto_approve_off_never_approves(self) -> None:
        ps.update_config(enabled=True, slots=["19:00"], lead_hours=3, auto_approve_minutes=0)
        bot = self._bot()
        self._generate(bot, _at(16, 0))
        with patch.object(approval_bot, "_auto_start_video_worker_if_needed"):
            self.assertEqual(_run(schedule_bot.auto_approve_overdue(bot, datetime.now() + timedelta(days=1))), 0)

    def test_typed_times_are_added_to_the_config(self) -> None:
        message = MagicMock(chat_id=42)
        message.reply_text = AsyncMock()
        schedule_bot._waiting["42"] = "slots"
        self.assertTrue(_run(schedule_bot.handle_text(message, "19:00 11h30")))
        self.assertEqual(ps.load_config()["slots"], ["11:30", "19:00"])
        self.assertFalse(schedule_bot.is_waiting(42))
        self.assertFalse(_run(schedule_bot.handle_text(message, "19:00")))  # not waiting anymore


class SkillIdeaGeneratorTests(unittest.TestCase):
    def setUp(self) -> None:
        # Always the repo SKILL.md (v16.6), even on a machine where a skill was imported via /skill.
        from core import skill_store

        self._tmp = tempfile.TemporaryDirectory()
        self._override = patch.object(skill_store, "OVERRIDE_SKILL", Path(self._tmp.name) / "none.md")
        self._override.start()

    def tearDown(self) -> None:
        self._override.stop()
        self._tmp.cleanup()

    TWO = [{"speaker": "@nguoi", "text": "Giảm 70% mà không mua thì phí!"},
           {"speaker": "@khi", "text": "Không mua là tiết kiệm 100% đấy chú!"}]

    def _scene(self, lines=None, prompt=None) -> dict:
        return {
            "prompt": prompt or (
                "Scene 1 (10 seconds) — [HOOK]:\nFORMAT: Vertical 9:16, outdoor yard.\n\n"
                "CHARACTER LOCK:\n@khi — LEFT SIDE: macaque, white tank top.\n@nguoi — RIGHT SIDE: man.\n\n"
                "DIALOGUE — STRICT SPEAKER ORDER:\n[0s-4s]: Left monkey (@khi) speaks: Monkey: \"câu bị gán nhầm\"\n\n"
                "ACTING AND TIMING:\n[0s-4s] the man raises his phone, Vietnamese dialogue continues.\n\n"
                "AUDIO RULES:\nOnly the speaker moves their mouth; no extra dialogue.\n\n"
                "NEGATIVE PROMPT:\nNo subtitles."
            ),
            "lines": lines or self.TWO,
        }

    def test_skill_drives_prompt_and_output_shape(self) -> None:
        reply = json.dumps([{
            "title": "Lương và giá",
            "viral_score": 8.5,
            "caption": "Khỉ nói đúng 🔧😂",
            "hashtags": "#haihuoc #reelsfb",
            "engagement_prompt": "Khỉ nói sai chỗ nào?",
            "youtube_title": "Lương không tăng",
            "scenes": [self._scene(), self._scene(),
                       self._scene([{"speaker": "@khi", "text": "Sale săn hết tiền của chú!"}])],
        }])
        with patch.object(idea_generator, "_call_gemini_json", return_value=reply) as call, \
                patch.object(idea_generator, "_load_recent_draft_titles", return_value=[]):
            ideas = idea_generator.generate_skill_ideas("giá vàng", 1)
        prompt = call.call_args.args[0]
        self.assertIn("VIDEO-HÀI-KHỈ-NGƯỜI v16.6", prompt)
        self.assertIn("Nếu bắt trend: chỉ mượn chủ đề", prompt)  # social-trend rule kept in code  # the SKILL.md content is sent
        self.assertIn("TOPIC / INPUT: giá vàng", prompt)
        self.assertIn("LUẬT CHỐNG LỘN VAI", prompt)
        idea = ideas[0]
        self.assertEqual(idea["duration_seconds"], 30)
        self.assertIn("ĐÚNG 3 cảnh", prompt)
        self.assertEqual(idea["scenes"][-1]["type"], "punchline")
        self.assertEqual(idea["scenes"][0]["duration"], "10s")
        self.assertEqual(idea["viral_score"], 8.5)
        youtube = idea["social_posts"]["youtube"]
        self.assertIn("Khỉ nói sai chỗ nào?", youtube["caption"])
        self.assertIn("#Shorts", youtube["hashtags"])

        two, _, last = idea["scenes"]
        # code rewrites the DIALOGUE block from `lines`: Gemini's mislabelled line is gone
        self.assertNotIn("câu bị gán nhầm", two["prompt"])
        self.assertIn(
            '[0s-4s]: Right man (@nguoi) speaks: Man: "Giảm 70% mà không mua thì phí!" '
            "while left monkey (@khi) listens.", two["prompt"],
        )
        self.assertIn(
            '[5s-9s]: Left monkey (@khi) speaks with a high-pitched lively voice: Monkey: '
            '"Không mua là tiết kiệm 100% đấy chú!" while right man (@nguoi) listens.', two["prompt"],
        )
        # the sections after DIALOGUE (v16.6 mục 6) survive the rewrite, in order
        for section in ("CHARACTER LOCK:", "ACTING AND TIMING:", "AUDIO RULES:", "NEGATIVE PROMPT:"):
            self.assertEqual(two["prompt"].count(section), 1, section)
        self.assertLess(two["prompt"].index("DIALOGUE"), two["prompt"].index("ACTING AND TIMING"))
        self.assertIn('[0s-6s]: Left monkey (@khi) speaks with a high-pitched lively voice: Monkey: '
                      '"Sale săn hết tiền của chú!"', last["prompt"])
        self.assertEqual(two["speakers"], ["@nguoi", "@khi"])
        self.assertEqual(two["voice"], "")  # two speakers → no single voice asset
        self.assertEqual(two["dialogue"], '@nguoi: "Giảm 70% mà không mua thì phí!" | @khi: "Không mua là tiết kiệm 100% đấy chú!"')
        self.assertEqual((last["speakers"], last["first_frame"]), (["@khi"], "@khi + @nguoi"))
        self.assertTrue(last["voice"])  # one speaker keeps that speaker's voice asset

    def test_swapped_or_bad_lines_are_rejected(self) -> None:
        validate = idea_generator._validate_skill_ideas
        swapped = list(reversed(self.TWO))
        for scenes in (
            [self._scene()] * 2,  # 2 scenes
            [self._scene()] * 4,  # 4 scenes
            [self._scene(swapped), self._scene(), self._scene()],  # @khi before @nguoi
            [self._scene([self.TWO[0], self.TWO[0]]), self._scene(), self._scene()],  # same speaker twice
            [self._scene(), self._scene(), self._scene([self.TWO[0]])],  # punchline not by @khi
            [self._scene([{"speaker": "Monkey", "text": "x"}]), self._scene(), self._scene()],
        ):
            with self.assertRaises(ValueError):
                validate([{"title": "x", "scenes": [dict(s) for s in scenes]}], 1)

    def test_flow_prompt_for_two_speakers_has_no_single_speaker_rule_or_old_outfit(self) -> None:
        from core import flow_runner

        scene = {
            "prompt": "CHARACTER LOCK:\n@khi — LEFT SIDE: macaque ...\n\n"
                      + idea_generator.build_dialogue_block(self.TWO),
            "speakers": ["@nguoi", "@khi"], "first_frame": "@nguoi + @khi",
            "dialogue": "d", "voice": "",
        }
        prompt = flow_runner._scene_video_prompt({}, scene)
        self.assertNotIn("only speaker", prompt)
        self.assertNotIn("mechanic", prompt)  # old outfit lock not appended
        self.assertIn("@nguoi speaks first, then @khi answers", prompt)


if __name__ == "__main__":
    unittest.main()
