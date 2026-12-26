from __future__ import annotations

import asyncio
import json
import os
import tempfile
import unittest
from datetime import datetime, time, timedelta, timezone
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

import core.storage as storage
from core import idea_bank
from core import publish_schedule as ps
from core import scheduled_posts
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
            # account names from the real .env must not leak into the expected labels
            patch.dict(os.environ, {"FB_PAGE_NAME": "", "FB_PERSONAL_NAME": ""}),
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
            patch.object(scheduled_posts, "POSTS_FILE", root / "scheduled_posts.json"),
            patch.object(scheduled_posts, "STORAGE_DIR", root),
            patch.object(storage, "PUBLISH_REPORTS_FILE", root / "publish_reports.json"),
            patch.object(storage, "PUBLISH_REPORTS_LOCK_FILE", root / "publish_reports.lock"),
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
        ps.update_config(enabled=True, slots=["19:00", "11:30"], lead_hours=3, auto_approve_minutes=0)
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

    def test_timing_counts_back_from_the_post_time(self) -> None:
        # 11:00, tự duyệt 30', tạo video 15' → viết 10:00 · gửi ~10:15 · chốt 10:45 · đăng 11:00
        ps.update_config(enabled=True, slots=["11:00"], auto_approve_minutes=30, make_minutes=15)
        config = ps.load_config()
        slot = _at(11)
        self.assertEqual(ps.generate_at(slot, config), _at(10))
        self.assertEqual(ps.ideas_ready_at(slot, config), _at(10, 15))
        self.assertEqual(ps.approve_deadline(slot, config), _at(10, 45))
        self.assertEqual(ps.due_posts(config, _at(9, 59)), [])
        self.assertEqual(ps.due_posts(config, _at(10)), [slot])

        batch = {"publish_at": slot.astimezone().isoformat(), "sent_at": _at(10, 12).isoformat(),
                 "draft_ids": ["x"], "approved": None}
        ps.update_config(batches={ps._slot_key(slot): batch})
        config = ps.load_config()
        self.assertEqual(ps.overdue_batches(config, _at(10, 44)), [])
        self.assertEqual(len(ps.overdue_batches(config, _at(10, 45))), 1)
        # ideas that only arrive after chốt (bot was off / slot added late) are approved right away
        late = {**batch, "sent_at": _at(10, 50).isoformat()}
        ps.update_config(batches={ps._slot_key(slot): late})
        self.assertEqual(len(ps.overdue_batches(ps.load_config(), _at(10, 50))), 1)
        # tự duyệt off → nothing is auto-approved; ideas come lead_hours before the slot
        ps.update_config(auto_approve_minutes=0, lead_hours=2)
        config = ps.load_config()
        self.assertEqual(ps.overdue_batches(config, _at(12)), [])
        self.assertEqual(ps.generate_at(slot, config), _at(9))

        text = schedule_bot.config_text(ps.update_config(auto_approve_minutes=30), _at(8))
        self.assertIn("10:00", text)
        self.assertIn("~<b>10:15</b> gửi Tele", text)
        self.assertIn("<b>10:45</b> chốt", text)

    def test_slot_video_due_soon_jumps_ahead_in_the_queue(self) -> None:
        soon = datetime.now() + timedelta(hours=1)
        later = datetime.now() + timedelta(hours=2)
        far = datetime.now() + timedelta(hours=6)
        self.drafts.write_text(json.dumps([
            {"id": i, "idea": _idea(i, 7), "state": "pending", "schedule": sched}
            for i, sched in (("soon", ps.schedule_for(soon)), ("later", ps.schedule_for(later)),
                             ("far", ps.schedule_for(far)), ("now", ps.now_schedule(["youtube"])))
        ]), encoding="utf-8")
        self.queue.write_text(json.dumps([{"id": "plain", "idea": _idea("plain", 5)}]), encoding="utf-8")

        def order() -> list[str]:
            return [q["id"] for q in json.loads(self.queue.read_text(encoding="utf-8"))]

        with patch.object(ps, "_worker_running", return_value=False):
            self.assertEqual(storage.enqueue_draft_with_options("later", publish=False), 1)
            self.assertEqual(storage.enqueue_draft_with_options("soon", publish=False), 1)  # earlier slot first
            self.assertEqual(storage.enqueue_draft_with_options("far", publish=False), 4)  # 6h away: no rush
            self.assertEqual(storage.enqueue_draft_with_options("now", publish=False), 5)
        self.assertEqual(order(), ["soon", "later", "plain", "far", "now"])
        # the worker is rendering the first item → never pushed in front of it
        self.queue.write_text(json.dumps([{"id": "plain", "idea": _idea("plain", 5)}]), encoding="utf-8")
        with patch.object(ps, "_worker_running", return_value=True):
            self.assertEqual(storage.enqueue_draft_with_options("soon", publish=False), 2)
        self.assertEqual(order(), ["plain", "soon"])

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
        self.assertEqual(default["facebook_accounts"], ["personal"])  # old facebook_delivery "telegram"
        ps.update_config(youtube_enabled=False, facebook_outro=True)
        only_fb = ps.schedule_for(when)
        self.assertEqual(only_fb["platforms"], ["facebook"])
        self.assertEqual(only_fb["outro"], {"facebook": True})
        self.assertEqual(ps.platforms_label(only_fb), "Facebook Reels (👤 Cá nhân)")
        ps.update_config(youtube_enabled=True, append_outro=False, youtube_outro=None)
        self.assertFalse(ps.schedule_for(when)["outro"]["youtube"])  # old single switch still respected

    def test_each_target_gets_its_own_time(self) -> None:
        ps.update_config(facebook_accounts=["personal", "page"], tiktok_enabled=True,
                         post_offsets={"facebook_page": 60, "tiktok": 30})
        block = ps.schedule_for(_at(19, 0))
        self.assertEqual(ps.schedule_targets(block), ["youtube", "facebook", "facebook_page", "tiktok"])
        times = {t: w.astimezone().replace(tzinfo=None) for t, w in ps.target_times(block).items()}
        self.assertEqual(times, {"youtube": _at(19), "facebook": _at(19), "facebook_page": _at(20),
                                 "tiktok": _at(19, 30)})
        self.assertIn("📄 Page", ps.platforms_label(block))
        old_block = {"publish_at": _at(19).astimezone().isoformat(), "platforms": ["facebook"],
                     "facebook_delivery": "api"}  # queued before this change
        self.assertEqual(list(ps.target_times(old_block)), ["facebook_page"])

    def _publish(self, schedule: dict, results: list[dict], hours: float = -1) -> tuple[dict, MagicMock]:
        """hours: slot time from now (default: already passed → every target posts right away)."""
        item = {"id": "x", "idea": _idea("Khỉ bán vàng", 8), "schedule": {
            "publish_at": (datetime.now() + timedelta(hours=hours)).astimezone().isoformat(), **schedule}}
        with patch.object(ps, "prepare_video", return_value=Path("clean.mp4")), \
                patch.object(ps, "add_outro", return_value=(Path("clean-outro.mp4"), True)) as outro, \
                patch("core.social_uploader.publish_to_social", side_effect=results) as publish, \
                patch("core.social_uploader.check_facebook_api", return_value={"ok": True}), \
                patch("core.meme_library.funniest_moment", return_value={"at": 21.5, "reason": "câu chốt"}), \
                patch("core.meme_library.hook_first",
                      side_effect=lambda video, at: (Path(Path(video).stem + "-hook.mp4"), at - 3, at)), \
                patch.object(Path, "is_file", return_value=True):
            status = ps.publish_scheduled(item, Path("raw.mp4"))
        self.assertLessEqual(outro.call_count, 1)  # the outro is rendered at most once
        return status, publish

    def test_youtube_gets_the_outro_and_the_page_a_hook_first_clean_video(self) -> None:
        status, publish = self._publish(
            {"platforms": ["youtube", "facebook"], "facebook_accounts": ["page"],
             "outro": {"youtube": True, "facebook": False}},
            [{"youtube": {"success": True, "url": "yt"}}, {"facebook": {"success": True, "url": "fb"}}],
        )
        calls = {call.args[0]: call.kwargs["platform_configs"] for call in publish.call_args_list}
        self.assertEqual(set(calls), {"clean-outro.mp4", "clean-hook.mp4"})
        self.assertTrue(calls["clean-outro.mp4"]["youtube"]["enabled"])
        self.assertFalse(calls["clean-outro.mp4"]["facebook"]["enabled"])
        page = calls["clean-hook.mp4"]["facebook"]
        self.assertTrue(page["enabled"])
        self.assertFalse(calls["clean-hook.mp4"]["youtube"]["enabled"])
        self.assertTrue(status["success"] and status["outro"])
        self.assertEqual(status["facebook_page"]["url"], "fb")
        self.assertEqual(status["facebook_page"]["hook"], {"start": 18.5, "end": 21.5, "reason": "câu chốt"})
        self.assertTrue(status["facebook_page"]["distinct"])
        self.assertEqual(page["hashtags"], ["reelsfb"])  # fixed FB tags (no FB_PAGE_NAME in this test)

    def test_page_is_not_sent_an_unchanged_copy_of_the_personal_video(self) -> None:
        with patch("core.meme_library.hook_first", side_effect=RuntimeError("ffmpeg")):
            item = {"id": "x", "idea": _idea("Khỉ bán vàng", 8), "schedule": {
                "publish_at": (datetime.now() - timedelta(hours=1)).astimezone().isoformat(),
                "platforms": ["facebook"], "facebook_accounts": ["personal", "page"], "outro": {}}}
            with patch.object(ps, "prepare_video", return_value=Path("clean.mp4")), \
                    patch("core.meme_library.funniest_moment", return_value={"at": 21.5, "reason": ""}), \
                    patch.object(Path, "is_file", return_value=True), \
                    patch("core.social_uploader.publish_to_social") as publish:
                status = ps.publish_scheduled(item, Path("raw.mp4"))
        publish.assert_not_called()
        self.assertFalse(status["facebook_page"]["success"])
        self.assertIn("hook-first", status["facebook_page"]["error"])
        self.assertTrue(status["facebook"]["manual"])  # the personal pack still goes out

    def test_targets_wait_for_their_time_then_the_bot_posts_them(self) -> None:
        now = datetime.now().astimezone()
        schedule = {
            "platforms": ["youtube", "facebook", "tiktok"], "facebook_accounts": ["personal", "page"],
            "outro": {}, "post_at": {
                "youtube": (now + timedelta(hours=2)).isoformat(),
                "facebook": (now + timedelta(hours=3)).isoformat(),
                "facebook_page": (now - timedelta(minutes=5)).isoformat(),
                "tiktok": (now + timedelta(minutes=30)).isoformat(),
            },
        }
        status, publish = self._publish(
            schedule, [{"youtube": {"success": True}}, {"facebook": {"success": True, "url": "fb"}}], hours=2,
        )
        self.assertEqual(publish.call_count, 2)  # YouTube (scheduled on YouTube) + the Page, now
        self.assertIsNotNone(publish.call_args_list[0].kwargs["platform_configs"]["youtube"]["publish_at"])
        self.assertTrue(status["facebook_page"]["success"])
        self.assertTrue(status["facebook"]["pending"] and status["tiktok"]["pending"])
        self.assertEqual({j["target"] for j in scheduled_posts.waiting()}, {"facebook", "tiktok"})
        storage.save_publish_report({"item_id": "x", "statuses": {"facebook": status["facebook"]}})

        bot = MagicMock(send_message=AsyncMock())
        with tempfile.TemporaryDirectory() as tmp:
            video = Path(tmp) / "clean-nologo.mp4"
            video.write_bytes(b"mp4")
            jobs = scheduled_posts.load()
            for job in jobs:
                job["video_path"] = str(video)
            scheduled_posts._save(jobs)
            with patch("core.social_uploader.publish_to_social",
                       return_value={"tiktok": {"success": True}}) as later, \
                    patch("core.tele.notifier._send_single_video_file", new_callable=AsyncMock) as send_vid:
                self.assertEqual(_run(schedule_bot.run_due_posts(bot, now + timedelta(minutes=40))), 1)
                later.assert_called_once()  # TikTok at +30 min; the personal post still waits
                self.assertEqual([j["target"] for j in scheduled_posts.waiting()], ["facebook"])
                self.assertEqual(_run(schedule_bot.run_due_posts(bot, now + timedelta(hours=4))), 1)
        send_vid.assert_awaited_once()  # 👤 the personal video went to Telegram at its time
        texts = [c.kwargs["text"] for c in bot.send_message.await_args_list]
        self.assertTrue(any("tới giờ đăng" in t and "📲" in t for t in texts))
        self.assertTrue(any("TikTok" in t and "✅ Đã đăng" in t for t in texts))
        self.assertEqual(scheduled_posts.waiting(), [])
        report = storage.read_json(storage.PUBLISH_REPORTS_FILE, [])[0]
        self.assertTrue(report["statuses"]["facebook"]["manual"])
        self.assertNotIn("pending", report["statuses"]["facebook"])

    def test_report_for_facebook_only_does_not_mention_a_youtube_failure(self) -> None:
        import main

        item = {"id": "x", "idea": {"title": "Khỉ bán vàng"}, "schedule": {"publish_at": _at(19, 0).isoformat()}}
        status = {"success": False, "skipped": True, "video": "clean.mp4",
                  "facebook_page": {"success": True, "url": "https://fb.com/reel/1", "outro": False,
                                    "hook": {"start": 18.5, "end": 21.5}}}
        bot = MagicMock(send_message=AsyncMock())
        with patch("core.publish_schedule.publish_scheduled", return_value=status), \
                patch.object(main, "save_publish_report") as report, \
                patch.object(main, "get_setting", return_value="42"):
            _run(main._publish_scheduled_item(item, Path("raw.mp4"), bot))
        text = bot.send_message.call_args.kwargs["text"]
        self.assertNotIn("YouTube", text)
        self.assertIn("<b>📄 Page · Facebook</b> (không outro): ✅ Đã đăng.", text)
        self.assertIn("Hook đầu video: đoạn 18.5–21.5s", text)
        self.assertEqual(set(report.call_args.args[0]["statuses"]), {"facebook_page"})

    def test_facebook_only_skips_youtube(self) -> None:
        status, publish = self._publish(
            {"platforms": ["facebook"], "facebook_accounts": ["page"], "outro": {"facebook": False}},
            [{"facebook": {"success": True}}],
        )
        configs = publish.call_args.kwargs["platform_configs"]
        self.assertFalse(configs["youtube"]["enabled"])
        self.assertTrue(configs["facebook"]["enabled"])
        self.assertTrue(status["skipped"])
        self.assertIsNone(status["publish_at"])
        self.assertTrue(status["facebook_page"]["success"])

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
        self.assertTrue(status["facebook"]["caption"].endswith("#reelsfb"))
        self.assertNotIn("#haihuoc", status["facebook"]["caption"])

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
            self.assertIn("Caption & Hashtag", caption_msg)
            self.assertIn("#haihuoc #reelsfb", caption_msg)

    def test_page_caption_and_hashtags_differ_from_the_personal_post(self) -> None:
        from core.facebook import captions as fb_captions

        idea = _idea("Khỉ bán vàng", 8)
        idea.update(viral_quote="Vàng lên thì cháu giàu, vàng xuống thì chú nghèo!", hook_summary="Chú khoe mua vàng")
        idea["social_posts"]["facebook"] = {"caption": "Chú tưởng hời ai ngờ dính bẫy 😂",
                                            "hashtags": "#haihuoc #reelsfb #khilay"}
        with patch.dict("os.environ", {"FB_PERSONAL_NAME": "Nguyễn Minh Vũ"}):
            personal = fb_captions.personal_post(idea)
        # Facebook hashtags are fixed: #reelsfb + the channel's tag, whatever the script wrote
        self.assertEqual(personal["hashtags"], ["reelsfb", "NguyenMinhVu"])
        same = {"caption": "Chú tưởng hời ai ngờ dính bẫy 😂!", "hashtags": ["haihuoc", "reelsfb", "khilay"]}
        self.assertTrue(fb_captions.check_distinct(personal, same))
        idea["social_posts"]["facebook_page"] = {"caption": "Chú tưởng hời ai ngờ dính bẫy", "hashtags": "#a #b #c"}
        with patch.dict("os.environ", {"FB_PAGE_NAME": "Khỉ Mốc TV"}):
            post = fb_captions.page_post(idea, personal)  # the script copied the caption → template instead
        self.assertEqual(post["source"], "mẫu dự phòng")
        self.assertEqual(fb_captions.check_distinct(personal, post), [])
        self.assertEqual(post["hashtags"], ["reelsfb", "KhiMocTV"])
        self.assertIn("Vàng lên thì cháu giàu", post["caption"])
        idea["social_posts"]["facebook_page"] = {
            "caption": "Cháu bán vàng kiểu này thì chú chỉ có nước khóc 🤣\nBạn đứng về phe ai?",
            "hashtags": "#khimoc #cuoibebung #videohai #giaitri #haihuoc"}
        with patch.dict("os.environ", {"FB_PAGE_NAME": "Khỉ Mốc TV"}), \
                patch("core.gemini.idea_generator._call_gemini_json") as gemini:
            post = fb_captions.page_post(idea, personal)
        gemini.assert_not_called()  # no AI call while posting
        self.assertEqual(post["source"], "kịch bản")
        self.assertEqual(post["hashtags"], ["reelsfb", "KhiMocTV"])  # the script's own tags are not used

    def test_the_page_post_survives_normalization(self) -> None:
        from core.gemini.idea_generator import _normalize_social_posts

        raw = {"facebook": {"caption": "Bản cá nhân", "hashtags": "#a"},
               "facebook_page": {"caption": "Bản Page khác hẳn", "hashtags": ["khimoc", "videohai"]}}
        posts = _normalize_social_posts(raw, fallback_title="Khỉ")
        self.assertEqual(posts["facebook_page"]["caption"], "Bản Page khác hẳn")
        self.assertIn("#khimoc", posts["facebook_page"]["hashtags"])
        self.assertNotIn("facebook_page", _normalize_social_posts({"facebook": {"caption": "x"}}, "Khỉ"))
        self.assertEqual(_normalize_social_posts(posts, "Khỉ")["facebook_page"]["caption"], "Bản Page khác hẳn")

    def test_post_now_schedule_uses_the_chosen_targets_and_skips_the_slot_plan(self) -> None:
        block = ps.now_schedule(["facebook_page", "tiktok"], {"post_offsets": {"tiktok": 60}})
        self.assertTrue(block["now"])
        self.assertEqual(ps.schedule_targets(block), ["facebook_page", "tiktok"])
        self.assertEqual(len(set(block["post_at"].values())), 1)  # no ⏰ offsets: everything right away
        self.assertEqual(ps.mask_targets(ps.targets_mask(["youtube", "facebook"])), ["youtube", "facebook"])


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
        self.assertIn("📘 Facebook Reels: <b>Bật</b> · có outro mời đăng ký", text)
        self.assertIn("👤 Cá nhân: <b>Bật</b> · gửi Tele để bạn tự đăng · ⏰ đúng giờ", text)
        self.assertIn("📄 Page: <b>Tắt</b>", text)
        press("lich:fbacc_page")
        press("lich:fbacc_personal")  # allowed: the Page is still on
        self.assertEqual(ps.facebook_accounts(ps.load_config()), ["page"])
        self.assertTrue(press("lich:fbacc_page").answer.call_args.kwargs.get("show_alert"))  # last one stays
        press("lich:off_facebook_page")
        press("lich:off_facebook_page")
        self.assertEqual(ps.post_offset(ps.load_config(), "facebook_page"), 30)
        text = schedule_bot.config_text(ps.load_config())
        self.assertIn("📄 Page: <b>Bật</b> · Graph API · video hook-first + caption &amp; hashtag riêng · ⏰ +30 phút",
                      text)
        buttons = [b.text for row in schedule_bot.config_markup(ps.load_config()).inline_keyboard for b in row]
        self.assertIn("⏰📄 +30'", buttons)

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
        self.assertEqual(rows["19:00"]["auto_at"], _at(18, 45))  # chốt = slot − 15' tạo video
        self.assertEqual(rows["21:00"]["generate_at"], _at(19, 30))  # 21:00 − 15' − 60' − 15' viết

        self.assertIn("⏰ <b>06:30</b>", text)
        self.assertIn("🎞 <b>Khỉ trả giá</b> · ⭐ 8.5/10", text)
        self.assertIn("📤 ▶️✅ 👤📨", text)
        self.assertIn("🎬 Đang tạo video", text)
        self.assertIn("hàng đợi tạo video #2", text)
        self.assertIn("• Khỉ đi xem bói · ⭐ 8/10", text)
        self.assertIn("tự duyệt ý điểm cao nhất lúc 18:45", text)
        self.assertIn("Gemini viết ý tưởng lúc 19:30", text)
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
        self._generate(bot, _at(17, 30))

        texts = [c.kwargs["text"] for c in bot.send_message.await_args_list]
        self.assertEqual(len(texts), 4)  # 2 scripts, each followed by its raw Flow prompts
        self.assertTrue(texts[1].startswith("📋 <b>Prompt thô cho Flow</b>"))
        self.assertIn("<pre>", texts[1])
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
                await schedule_bot.tick(bot, _at(17, 30))  # 19:00 − 15' tạo video − 60' tự duyệt − 15' viết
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
        sent = bot.send_message.await_args_list[-2].kwargs  # the script; the last one is its raw prompts
        self.assertIn("Vừa quét", sent["text"])
        self.assertIn("Prompt thô cho Flow", bot.send_message.await_args_list[-1].kwargs["text"])
        self.assertTrue(sent["reply_markup"].inline_keyboard[0][0].text.startswith("🗓 Duyệt → đăng"))
        self.assertEqual([e["text"] for e in idea_bank.unused()], ["Ý chú tự gõ"])

    def test_scan_menu_picks_where_videos_go_and_can_auto_post(self) -> None:
        from core.tele import idea_bank_bot

        ps.update_config(youtube_enabled=True, facebook_enabled=True, facebook_accounts=["personal"])
        self.assertEqual(ps.scan_targets(ps.load_config()), ["youtube", "facebook"])  # = Lịch đăng
        self.assertIsNone(idea_bank_bot.scan_post_schedule())  # default: only send the video to Tele

        def press(data: str) -> MagicMock:
            query = MagicMock()
            query.data = data
            query.answer = AsyncMock()
            query.edit_message_text = AsyncMock()
            _run(idea_bank_bot.handle_callback(query))
            return query

        press("kho:st:facebook_page")
        press("kho:st:youtube")
        self.assertEqual(ps.scan_targets(ps.load_config()), ["facebook", "facebook_page"])
        press("kho:st:facebook")
        self.assertTrue(press("kho:st:facebook_page").answer.call_args.kwargs.get("show_alert"))  # keep one
        query = press("kho:sauto")
        text = query.edit_message_text.call_args.args[0]
        self.assertIn("📤 Nơi đăng: <b>📄 Page · Facebook</b>", text)
        self.assertIn("<b>tự đăng</b>", text)
        block = idea_bank_bot.scan_post_schedule()
        self.assertTrue(block["now"])
        self.assertEqual(ps.schedule_targets(block), ["facebook_page"])
        self.assertEqual(approval_bot._default_publish_mask(), ps.TARGET_BITS["facebook_page"])

        idea = _idea("Khỉ bán vàng", 8)
        _run(approval_bot.send_draft_ideas([idea], bot=self._bot(), auto_produce=True, schedule=block))
        queue = json.loads(self.queue.read_text(encoding="utf-8"))
        self.assertEqual(queue[0]["schedule"]["platforms"], ["facebook"])
        self.assertEqual(queue[0]["schedule"]["facebook_accounts"], ["page"])

    def test_raw_prompts_are_split_to_fit_telegram(self) -> None:
        from core.tele import notifier

        idea = _idea("Khỉ <bán> vàng", 8)
        for scene in idea["scenes"]:
            scene["prompt"] = "x" * 2500
        messages = notifier.raw_prompt_messages(idea)
        self.assertGreater(len(messages), 1)
        self.assertTrue(all(len(m) <= notifier.RAW_PROMPT_LIMIT for m in messages))
        self.assertIn("Khỉ &lt;bán&gt; vàng", messages[0])
        self.assertEqual(sum(m.count("<pre>") for m in messages), 3)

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
        self._generate(bot, _at(17, 30))
        sent_at = datetime.fromisoformat(next(iter(ps.load_config()["batches"].values()))["sent_at"])

        with patch.object(approval_bot, "_auto_start_video_worker_if_needed") as start:
            self.assertEqual(_run(schedule_bot.auto_approve_overdue(bot, _at(18, 44))), 0)
            self.assertEqual(_run(schedule_bot.auto_approve_overdue(bot, _at(18, 45))), 1)  # chốt 19:00 − 15'
        start.assert_called_once_with(publish=False)
        queue = json.loads(self.queue.read_text(encoding="utf-8"))
        self.assertEqual([q["idea"]["title"] for q in queue], ["Ý B"])  # score 9.0 beats 7.5
        self.assertIn("tự duyệt", bot.send_message.await_args.kwargs["text"])
        self.assertEqual(next(iter(ps.load_config()["batches"].values()))["approved"], "auto")

    def test_auto_approve_off_never_approves(self) -> None:
        ps.update_config(enabled=True, slots=["19:00"], lead_hours=3, auto_approve_minutes=0)
        bot = self._bot()
        self._generate(bot, _at(17, 30))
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


class KidsScheduleTests(StorageIsolation):
    """🧒 Lịch đăng: slots marked 🧒 make @baby kids videos (Antigravity, Google Flow only)."""

    def _kids_idea(self, title: str = "Bé rửa tay") -> dict:
        from core import antigravity_bridge as ag

        return ag.normalize_antigravity_ideas({
            "title": title, "remake_mode": "kids_baby", "language": "vi", "format": "thoi_quen",
            "scenes": [{"narration": "Bé rửa tay nhé", "baby_line": "Sạch rồi!",
                        "prompt": "FORMAT: Vertical 9:16.\nACTION: @baby washes hands."}],
        })[0]

    def _query(self, data: str, bot: MagicMock | None = None) -> MagicMock:
        query = MagicMock()
        query.data = data
        query.answer = AsyncMock()
        query.edit_message_text = AsyncMock()
        query.message.chat_id = 42
        query.message.reply_text = AsyncMock()
        query.get_bot.return_value = bot
        return query

    def test_kids_schedule_is_separate_from_the_comedy_one(self) -> None:
        ps.update_config(enabled=True, slots=["19:00"])
        with ps.lane(ps.LANE_KIDS):
            self.assertEqual(ps.load_config()["slots"], [])  # its own file
            ps.update_config(enabled=True, slots=["07:00"])
            self.assertTrue(ps.config_file().name.endswith("_kids.json"))
        self.assertEqual(ps.load_config()["slots"], ["19:00"])
        with ps.lane(ps.LANE_KIDS):
            self.assertEqual(ps.load_config()["slots"], ["07:00"])
            self.assertEqual(ps.load_config()["meme"], "off")

    def test_kids_menu_buttons_use_the_kids_prefix(self) -> None:
        with ps.lane(ps.LANE_KIDS):
            ps.update_config(slots=["07:00"])
        query = self._query("lichk:klang")
        _run(schedule_bot.handle_callback(query))
        with ps.lane(ps.LANE_KIDS):
            config = ps.load_config()
            self.assertEqual(ps.kids_language(config), "vi")
            text = schedule_bot.config_text(config)
            data = [b.callback_data for row in schedule_bot.config_markup(config).inline_keyboard for b in row]
        self.assertIn("Lịch thiếu nhi", text)
        self.assertIn("Made for kids", text)
        self.assertIn("lichk:know", data)
        self.assertIn("lichk:toggle", data)
        self.assertFalse(any(d.startswith("lich:") for d in data))
        self.assertFalse(any("outro" in d or d.startswith("meme:") for d in data))
        self.assertEqual(ps.kids_language(ps.load_config()), "mix")  # comedy file untouched

    def test_comedy_slot_mode_toggles_monkey_only(self) -> None:
        ps.update_config(slots=["11:30", "19:00"])
        _run(schedule_bot.handle_callback(self._query("lich:mode:1130")))
        config = ps.load_config()
        self.assertEqual(ps.monkey_only_slots(config), ["11:30"])
        self.assertTrue(ps.is_monkey_only_slot(config, _at(11, 30)))
        self.assertFalse(ps.is_monkey_only_slot(config, _at(19, 0)))
        labels = [b.text for row in schedule_bot.config_markup(config).inline_keyboard for b in row]
        self.assertIn("🐒 11:30", labels)
        self.assertIn("🗣️ 19:00", labels)
        self.assertIn("chỉ khỉ", schedule_bot.config_text(config))

    def test_monkey_only_slot_is_written_silent_by_antigravity(self) -> None:
        from core import antigravity_bridge as ag

        ps.update_config(enabled=True, slots=["11:30"], monkey_only_slots=["11:30"], ideas_per_slot=1, topic="đi chợ")
        bot = MagicMock()
        bot.send_message = AsyncMock()
        silent = ag.normalize_antigravity_ideas({
            "title": "Khỉ đi chợ", "remake_mode": "silent_monkey",
            "scenes": [{"prompt": "OUTFIT LOCK (@khi): apron. @khi picks fruit.", "lines": []}],
        })
        with patch.object(ag, "is_bridge_configured", return_value=True), \
                patch.object(ag, "generate_ideas_with_antigravity", return_value=silent) as writer, \
                patch("core.gemini.idea_generator.generate_skill_ideas") as gemini, \
                patch("core.tele.notifier.send_raw_prompts", new=AsyncMock()):
            self.assertEqual(_run(schedule_bot.generate_for_slot(bot, _at(11, 30))), 1)
        gemini.assert_not_called()
        self.assertEqual(writer.call_args.args[-1], ag.REMAKE_MODE_SILENT_MONKEY)

    def test_kids_lane_schedule_has_no_outro_no_meme(self) -> None:
        ps.update_config(slots=["19:00"], meme="auto", youtube_outro=True)
        with ps.lane(ps.LANE_KIDS):
            ps.update_config(slots=["07:00"], youtube_outro=True)
            kids_block = ps.schedule_for(_at(7, 0))
        self.assertTrue(kids_block["kids"])
        self.assertEqual(kids_block["lane"], "kids")
        self.assertEqual(ps.item_lane(kids_block), "kids")
        self.assertEqual(kids_block["meme"], "off")
        self.assertFalse(any(kids_block["outro"].values()))
        comedy_block = ps.schedule_for(_at(19, 0))
        self.assertNotIn("kids", comedy_block)
        self.assertEqual(comedy_block["meme"], "auto")
        self.assertTrue(comedy_block["outro"]["youtube"])

    def test_kids_lane_is_written_by_antigravity_kids_skill(self) -> None:
        from core import antigravity_bridge as ag

        with ps.lane(ps.LANE_KIDS):
            ps.update_config(enabled=True, slots=["07:00"], ideas_per_slot=2, kids_language="en")
        bot = MagicMock()
        bot.send_message = AsyncMock()
        with patch.object(ag, "is_bridge_configured", return_value=True), \
                patch.object(ag, "generate_kids_ideas_with_antigravity",
                             return_value=[self._kids_idea("A"), self._kids_idea("B")]) as kids_writer, \
                patch.object(ag, "generate_ideas_with_antigravity") as comedy_writer, \
                patch("core.gemini.idea_generator.generate_skill_ideas") as gemini, \
                patch("core.tele.notifier.send_raw_prompts", new=AsyncMock()):
            async def scenario() -> None:
                await schedule_bot.tick(bot, _at(5, 30))  # 07:00 − 15' − 60' − 15'
                await asyncio.gather(*schedule_bot._background_tasks)

            _run(scenario())
        comedy_writer.assert_not_called()
        gemini.assert_not_called()
        self.assertEqual(kids_writer.call_args.args[0], 2)
        self.assertEqual(kids_writer.call_args.args[-1], "en")
        drafts = json.loads(self.drafts.read_text(encoding="utf-8"))
        self.assertTrue(all(d["schedule"]["lane"] == "kids" for d in drafts))
        markup = bot.send_message.await_args_list[0].kwargs["reply_markup"]
        data = [b.callback_data for row in markup.inline_keyboard for b in row]
        self.assertTrue(data[0].startswith("lichk:ok:"))
        self.assertFalse(any(d.startswith("meme:") for d in data))
        with ps.lane(ps.LANE_KIDS):
            self.assertEqual(len(next(iter(ps.load_config()["batches"].values()))["draft_ids"]), 2)
        self.assertEqual(ps.load_config()["batches"], {})  # comedy lane untouched
        # each schedule's plan only lists its own videos
        with ps.lane(ps.LANE_KIDS):
            self.assertTrue(any(row["candidates"] for row in ps.slot_plan(now=_at(6, 0))))
        self.assertFalse(any(row["candidates"] for row in ps.slot_plan(now=_at(6, 0))))

    def test_kids_lane_without_antigravity_reports_error(self) -> None:
        from core import antigravity_bridge as ag

        bot = MagicMock()
        bot.send_message = AsyncMock()
        with ps.lane(ps.LANE_KIDS):
            ps.update_config(enabled=True, slots=["07:00"])
            with patch.object(ag, "is_bridge_configured", return_value=False), \
                    patch("core.gemini.idea_generator.generate_skill_ideas") as gemini:
                self.assertEqual(_run(schedule_bot.generate_for_slot(bot, _at(7, 0))), 0)
        gemini.assert_not_called()
        self.assertIn("thiếu nhi", bot.send_message.await_args.kwargs["text"])
        self.assertIn("lichk:retry", str(bot.send_message.await_args.kwargs["reply_markup"]))

    def test_kids_slot_text_input_goes_to_kids_lane(self) -> None:
        _run(schedule_bot.handle_callback(self._query("lichk:add")))
        message = MagicMock(chat_id=42)
        message.reply_text = AsyncMock()
        self.assertTrue(_run(schedule_bot.handle_text(message, "07:00")))
        with ps.lane(ps.LANE_KIDS):
            self.assertEqual(ps.load_config()["slots"], ["07:00"])
        self.assertEqual(ps.load_config()["slots"], [])

    def test_kids_video_logo_is_erased_never_stickered(self) -> None:
        from core import watermark

        with patch.object(watermark, "is_logo_free", return_value=False), \
                patch.object(watermark, "remove_gemini_watermark",
                             side_effect=watermark.WatermarkError("no luck")), \
                patch.object(watermark, "cover_logo_with_sticker") as sticker:
            with self.assertRaises(watermark.LogoNotRemovedError):
                watermark.ensure_logo_free("video.mp4", prefer="remove_only")
        sticker.assert_not_called()
        with patch("core.watermark.ensure_logo_free", return_value=Path("clean.mp4")) as ensure, \
                patch("core.watermark.is_logo_free", return_value=False):
            ps.prepare_video(Path("v.mp4"), {"kids": True, "logo_mode": "sticker"})
        self.assertEqual(ensure.call_args.kwargs["prefer"], "remove_only")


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


class KidsAndComedyIsolationTests(StorageIsolation):
    """2 schedules (comedy vs kids) + all options are independent; kids is strictly YouTube-only."""

    def test_kids_lane_forces_youtube_only_and_rejects_comedy_options(self) -> None:
        ps.update_config(
            enabled=True, slots=["19:00"],
            facebook_enabled=True, tiktok_enabled=True,
            facebook_accounts=["personal", "page"],
            youtube_outro=True, meme="auto",
            post_offsets={"youtube": 0, "facebook": 30, "tiktok": 60},
        )
        with ps.lane(ps.LANE_KIDS):
            # Even if legacy values were written, load_config enforces YouTube-only.
            ps.update_config(
                enabled=True, slots=["07:00"],
                facebook_enabled=True, tiktok_enabled=True,
                facebook_accounts=["personal", "page"],
                youtube_outro=True, meme="auto",
                post_offsets={"youtube": 15, "facebook": 30, "tiktok": 60},
            )
            kcfg = ps.load_config()
            self.assertTrue(kcfg["youtube_enabled"])
            self.assertFalse(kcfg["facebook_enabled"])
            self.assertFalse(kcfg["tiktok_enabled"])
            self.assertEqual(kcfg["facebook_accounts"], [])
            self.assertEqual(kcfg["meme"], "off")
            self.assertEqual(kcfg["post_offsets"], {"youtube": 15})
            self.assertEqual(ps.schedule_targets(kcfg), ["youtube"])
            data = [b.callback_data for row in schedule_bot.config_markup(kcfg).inline_keyboard for b in row]
            self.assertIn("lichk:off_youtube", data)
            for forbidden in ("on_facebook", "on_tiktok", "on_youtube", "fbacc_personal", "fbacc_page", "outro_youtube", "off_tiktok"):
                self.assertNotIn(f"lichk:{forbidden}", data)
            # Legacy callback on lichk: is rejected with alert.
            query = MagicMock(data="lichk:on_facebook", answer=AsyncMock(), edit_message_text=AsyncMock())
            query.message.chat_id = 42
            _run(schedule_bot.handle_callback(query))
            self.assertTrue(query.answer.await_args.kwargs.get("show_alert"))
            # Comedy config is completely untouched.
        ccfg = ps.load_config()
        self.assertTrue(ccfg["facebook_enabled"])
        self.assertTrue(ccfg["tiktok_enabled"])
        self.assertEqual(ccfg["meme"], "auto")
        self.assertEqual(ccfg["slots"], ["19:00"])

    def test_kids_publish_scheduled_never_posts_to_facebook_or_tiktok(self) -> None:
        item = {
            "id": "k99",
            "idea": {"title": "Bé rửa tay", "remake_mode": "kids_baby"},
            "schedule": {
                "lane": ps.LANE_KIDS,
                "kids": True,
                "platforms": ["youtube", "facebook", "tiktok"],
                "facebook_accounts": ["personal", "page"],
                "publish_at": _at(19).astimezone().isoformat(),
            },
        }
        with patch.object(ps, "prepare_video", return_value=Path("clean.mp4")), \
                patch.object(ps, "youtube_publish_at", return_value=None), \
                patch("core.social_uploader.publish_to_social", return_value={"youtube": {"success": True}}) as pub, \
                patch.object(ps, "build_post_job") as other_job:
            status = ps.publish_scheduled(item, Path("raw.mp4"))
        self.assertTrue(status["success"])
        self.assertTrue(pub.call_args.kwargs["platform_configs"]["youtube"]["made_for_kids"])
        other_job.assert_not_called()
        self.assertNotIn("facebook", status)
        self.assertNotIn("tiktok", status)

    def test_created_drafts_schedule_and_publish_independently_per_lane(self) -> None:
        from core import storage

        ps.update_config(enabled=True, slots=["19:00"], facebook_enabled=True, tiktok_enabled=True)
        with ps.lane(ps.LANE_KIDS):
            ps.update_config(enabled=True, slots=["19:00"])

        comedy_idea = _idea("Khỉ sửa xe", 8)
        kids_idea = {**_idea("Bé đánh răng", 8), "remake_mode": "kids_baby", "made_for_kids": True}
        storage.append_pending_draft("d_com", comedy_idea, source="test")
        storage.append_pending_draft("d_kid", kids_idea, source="test")
        storage.append_pending_draft("d_kid_now", kids_idea, source="test")

        # Markup checks
        com_btns = [b.callback_data for row in approval_bot._draft_action_markup("d_com", comedy_idea).inline_keyboard for b in row]
        kid_btns = [b.callback_data for row in approval_bot._draft_action_markup("d_kid", kids_idea).inline_keyboard for b in row]
        self.assertIn("prod_pub:d_com", com_btns)
        self.assertIn("prod_schc:d_com", com_btns)
        self.assertIn("prod_schk:d_com", com_btns)
        self.assertIn("prod_pubk:d_kid", kid_btns)
        self.assertIn("prod_schk:d_kid", kid_btns)
        self.assertNotIn("prod_pub:d_kid", kid_btns)
        self.assertNotIn("prod_schc:d_kid", kid_btns)

        # Assign comedy draft to 19:00 in comedy lane, and kids draft to 19:00 in kids lane (same clock time, no collision!)
        slot = datetime.now().replace(hour=19, minute=0, second=0, microsecond=0) + timedelta(days=1)
        with ps.lane(ps.LANE_COMEDY):
            res_c = ps.assign_flow_to_slot("d_com", slot)
        with ps.lane(ps.LANE_KIDS):
            res_k = ps.assign_flow_to_slot("d_kid", slot)
        self.assertIsNone(res_c["bumped"])
        self.assertIsNone(res_k["bumped"])
        self.assertEqual(res_k["schedule"]["lane"], ps.LANE_KIDS)
        self.assertEqual(res_k["schedule"]["platforms"], ["youtube"])
        self.assertIn("facebook", res_c["schedule"]["platforms"])
        self.assertIn("tiktok", res_c["schedule"]["platforms"])

        # Immediate kids publish callback (prod_pubk) queues with YouTube-only kids schedule
        query = MagicMock(data="prod_pubk:d_kid_now", answer=AsyncMock(), edit_message_text=AsyncMock())
        query.message = MagicMock(chat_id=42)
        update = MagicMock(callback_query=query)
        with patch.object(approval_bot, "get_setting", return_value="42"), \
                patch.object(approval_bot, "_auto_start_video_worker_if_needed") as start:
            _run(approval_bot.handle_approval_callback(update, MagicMock()))
        start.assert_called_once_with(publish=False)
        queue = json.loads(self.queue.read_text(encoding="utf-8"))
        queued_now = next(q for q in queue if q["id"] == "d_kid_now")
        self.assertEqual(queued_now["schedule"]["lane"], ps.LANE_KIDS)
        self.assertTrue(queued_now["schedule"]["now"])
        self.assertEqual(queued_now["schedule"]["platforms"], ["youtube"])
        self.assertTrue(queued_now["schedule"]["made_for_kids"])
        self.assertTrue(queued_now["schedule"]["crop_veo"])

    def test_publish_now_for_kids_and_crop_veo_options(self) -> None:
        from core import storage, watermark

        # 1. crop_veo_logo builds bottom-crop + scale-back ffmpeg filter and skips already-cropped files
        src = Path(self.tmp.name) / "clip.mp4"
        src.write_bytes(b"video")
        captured_cmd = []

        def fake_run(cmd, **_kwargs):
            captured_cmd.append(cmd)
            Path(cmd[-1]).write_bytes(b"cropped")
            return MagicMock(returncode=0, stderr=b"")

        with patch.object(watermark, "_probe", return_value=watermark._VideoInfo(1080, 1920, "24/1")), \
                patch.object(watermark.subprocess, "run", side_effect=fake_run):
            out = watermark.crop_veo_logo(src, crop_pct=6.0)
        self.assertEqual(out.name, "clip-noveo.mp4")
        self.assertTrue(out.is_file())
        vf = captured_cmd[0][captured_cmd[0].index("-vf") + 1]
        self.assertIn("crop=1014:1804:32:0", vf)
        self.assertIn("scale=1080:1920", vf)
        # Idempotent: already-cropped file is returned as is
        self.assertEqual(watermark.crop_veo_logo(out, crop_pct=6.0), out)

        # 2. publish_scheduled passes made_for_kids=True and crops Veo logo before YouTube upload
        cropped = Path(self.tmp.name) / "clip-noveo.mp4"
        item = {
            "id": "now_mfk",
            "idea": {"title": "Video thử"},
            "schedule": {
                "platforms": ["youtube"],
                "keep_video": True,
                "now": True,
                "made_for_kids": True,
                "crop_veo": True,
            },
        }
        with patch("core.watermark.crop_veo_logo", return_value=cropped) as crop, \
                patch.object(ps, "youtube_publish_at", return_value=None), \
                patch("core.social_uploader.publish_to_social", return_value={"youtube": {"success": True}}) as pub:
            status = ps.publish_scheduled(item, src)
        crop.assert_called_once_with(src)
        self.assertTrue(status["success"])
        self.assertEqual(pub.call_args.args[0], str(cropped))
        self.assertTrue(pub.call_args.kwargs["platform_configs"]["youtube"]["made_for_kids"])

        # 3. approval_bot pubgo with MADE_FOR_KIDS_BIT sets made_for_kids=True and crop_veo=True (default on)
        storage.append_pending_draft("d_now_opt", _idea("Khỉ vui", 8), source="test")
        mask = ps.TARGET_BITS["youtube"] | approval_bot.MADE_FOR_KIDS_BIT
        query = MagicMock(data=f"pubgo:d_now_opt:{mask}", answer=AsyncMock(), edit_message_text=AsyncMock())
        query.message = MagicMock(chat_id=42)
        update = MagicMock(callback_query=query)
        with patch.object(approval_bot, "get_setting", return_value="42"), \
                patch.object(approval_bot, "_auto_start_video_worker_if_needed"):
            _run(approval_bot.handle_approval_callback(update, MagicMock()))
        queue = json.loads(self.queue.read_text(encoding="utf-8"))
        queued = next(q for q in queue if q["id"] == "d_now_opt")
        self.assertTrue(queued["schedule"]["made_for_kids"])
        self.assertTrue(queued["schedule"]["crop_veo"])


if __name__ == "__main__":
    unittest.main()
