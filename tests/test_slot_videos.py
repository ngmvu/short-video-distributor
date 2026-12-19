"""🗓 Videos you send placed in Lịch đăng slots, and 🔁 swapping videos between slots."""
from __future__ import annotations

import asyncio
import json
from datetime import datetime, timedelta
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

import core.storage as storage
from core import publish_schedule as ps
from core.tele import import_bot, schedule_bot
from tests.test_publish_schedule import StorageIsolation, _at, _idea, _run

POSTS = {
    "youtube": {"title": "Khỉ YT", "caption": "Cap YT", "hashtags": "#Shorts"},
    "tiktok": {"title": "Khỉ TT", "caption": "Cap TT", "hashtags": "#xuhuong"},
    "facebook": {"title": "FB", "caption": "Cap FB", "hashtags": "#reelsfb"},
    "facebook_page": {"title": "Page", "caption": "Cap Page", "hashtags": "#reelsfb"},
}


class SlotVideoTests(StorageIsolation):
    def setUp(self) -> None:
        super().setUp()
        root = Path(self.tmp.name)
        self.downloads = root / "downloads"
        self.downloads.mkdir()
        self.more = [
            patch.object(import_bot, "STORAGE_DIR", root),
            patch.object(import_bot, "DOWNLOADS_DIR", self.downloads),
            patch.object(import_bot, "STATE_FILE", root / "telegram_imports.json"),
            patch("core.config.DOWNLOADS_DIR", self.downloads),
            patch.object(ps, "_worker_running", return_value=False),
        ]
        for p in self.more:
            p.start()
        self.now = _at(8)
        ps.update_config(enabled=True, slots=["11:00", "19:00"], tiktok_enabled=True,
                         post_offsets={"tiktok": 30}, auto_approve_minutes=0)

    def tearDown(self) -> None:
        for p in self.more:
            p.stop()
        super().tearDown()

    # ------------------------------------------------------------ helpers

    def _upload(self, name: str = "clip.mp4", targets: list[str] | None = None) -> str:
        (self.downloads / name).write_bytes(b"video")
        token = import_bot.register(self.downloads / name)
        import_bot._update(token, social_posts=POSTS, title=f"Video {name}", targets=targets or ["youtube", "tiktok"])
        return token

    def _record(self, token: str, when: datetime) -> dict:
        return import_bot.schedule_record(token, import_bot._get(token), when)

    def _flow(self, item_id: str, when: datetime) -> None:
        schedule = ps.schedule_for(when)
        idea = {**_idea(f"Flow {item_id}", 8), "social_posts": POSTS}
        queue = json.loads(self.queue.read_text(encoding="utf-8"))
        queue.append({"id": item_id, "idea": idea, "schedule": schedule})
        self.queue.write_text(json.dumps(queue), encoding="utf-8")
        drafts = json.loads(self.drafts.read_text(encoding="utf-8"))
        drafts.append({"id": item_id, "idea": idea, "state": "approved", "schedule": schedule})
        self.drafts.write_text(json.dumps(drafts), encoding="utf-8")
        batches = ps.load_config()["batches"]
        batches[ps._slot_key(when)] = {"sent_at": self.now.isoformat(), "publish_at": schedule["publish_at"],
                                       "draft_ids": [item_id], "approved": "manual"}
        ps.update_config(batches=batches)

    def _plan(self) -> dict[str, dict]:
        return {r["publish_at"].strftime("%d %H:%M"): r for r in ps.slot_plan(now=self.now)}

    def _row(self, when: datetime) -> dict:
        return self._plan()[when.strftime("%d %H:%M")]

    def _queue_item(self, item_id: str) -> dict:
        return next(q for q in json.loads(self.queue.read_text(encoding="utf-8")) if q["id"] == item_id)

    # ------------------------------------------------------------ core

    def test_video_in_a_free_slot_is_ready_and_needs_no_ideas(self) -> None:
        token = self._upload()
        result = ps.assign_upload(self._record(token, _at(11)), _at(11), self.now)
        self.assertIsNone(result["bumped"])
        row = self._row(_at(11))
        self.assertEqual((row["state"], row["title"]), ("ready", "Video clip.mp4"))
        self.assertEqual(row["times"]["tiktok"], _at(11, 30))  # the slot's ⏰ offset applies
        self.assertEqual(import_bot.assigned_slot(token), _at(11))
        ps.update_config(auto_approve_minutes=30)  # ideas for 11:00 would be due now…
        self.assertNotIn(_at(11), ps.due_posts(ps.load_config(), _at(10)))  # …but the slot has a video
        # moving the same video to another slot frees the first one
        ps.assign_upload(self._record(token, _at(19)), _at(19), self.now)
        self.assertEqual(self._row(_at(19))["state"], "ready")
        self.assertNotEqual(self._row(_at(11)).get("item_id"), import_bot.item_id(token))

    def test_flow_video_in_the_slot_moves_to_the_next_free_time(self) -> None:
        self._flow("f1", _at(11))
        token = self._upload()
        result = ps.assign_upload(self._record(token, _at(11)), _at(11), self.now)
        self.assertEqual((result["bumped"]["id"], result["bumped_to"]), ("f1", _at(19)))
        moved = self._queue_item("f1")["schedule"]
        self.assertEqual(ps._local(moved["publish_at"]), _at(19))
        self.assertEqual(ps._local(moved["post_at"]["youtube"]), _at(19))
        self.assertEqual(self._row(_at(11))["state"], "ready")
        self.assertEqual((self._row(_at(19))["state"], self._row(_at(19))["item_id"]), ("queued", "f1"))
        # a video already being made picks the move up when it is published
        self.assertEqual(ps._local(ps.apply_move({"id": "f1", "schedule": {}})["schedule"]["publish_at"]), _at(19))
        self.assertEqual(ps.apply_move({"id": "f1", "schedule": {"x": 1}})["schedule"], {"x": 1})  # used once

    def test_full_day_sends_the_pushed_out_video_to_telegram(self) -> None:
        self._flow("f1", _at(19))
        first = self._upload("a.mp4")
        ps.assign_upload(self._record(first, _at(11)), _at(11), self.now)
        second = self._upload("b.mp4")
        # 19:00 is the last time today: the Flow video leaves the schedule (📨 manual when made)
        result = ps.assign_upload(self._record(second, _at(19)), _at(19), self.now)
        self.assertIsNone(result["bumped_to"])
        self.assertTrue(self._queue_item("f1")["schedule"]["manual"])
        self.assertNotIn("f1", [r.get("item_id") for r in ps.slot_plan(now=self.now)])
        # an uploaded video pushed out of a full day comes back to be sent to Telegram
        third = self._upload("c.mp4")
        result = ps.assign_upload(self._record(third, _at(11)), _at(11), self.now)
        self.assertIsNone(result["bumped_to"])
        self.assertEqual([u["id"] for u in result["manual"]], [import_bot.item_id(first)])
        self.assertNotIn(import_bot.item_id(first), [u["id"] for u in ps.load_config()["uploads"].values()])

    def test_swap_two_slots_and_posted_videos_stay(self) -> None:
        self._flow("f1", _at(19))
        token = self._upload()
        ps.assign_upload(self._record(token, _at(11)), _at(11), self.now)
        ps.swap_slots(_at(11), _at(19), self.now)
        self.assertEqual(self._row(_at(11))["item_id"], "f1")
        self.assertEqual(self._row(_at(19))["item_id"], import_bot.item_id(token))
        self.assertEqual(self._row(_at(19))["times"]["tiktok"], _at(19, 30))
        # once a report says it went out, the video can't be moved
        reports = Path(self.tmp.name) / "publish_reports.json"
        reports.write_text(json.dumps([{"item_id": import_bot.item_id(token),
                                        "statuses": {"youtube": {"success": True}}}]), encoding="utf-8")
        with self.assertRaises(ps.SlotError):
            ps.swap_slots(_at(11), _at(19), self.now)
        with self.assertRaises(ps.SlotError):
            ps.assign_upload(self._record(self._upload("d.mp4"), _at(19)), _at(19), self.now)

    def test_manual_captions_cover_each_target(self) -> None:
        idea = {"title": "Khỉ", "social_posts": POSTS}
        labels = dict(ps.manual_captions(idea, ["youtube", "tiktok", "facebook"]))
        self.assertIn("Khỉ YT", labels["▶️ YouTube"])
        self.assertIn("#xuhuong", labels["🎵 TikTok"])
        self.assertTrue(any("#reelsfb" in text for label, text in labels.items() if "Facebook" in label))

    # ------------------------------------------------------------ bot

    def test_due_upload_is_posted_and_reported(self) -> None:
        token = self._upload()
        ps.assign_upload(self._record(token, _at(11)), _at(11), self.now)
        bot = MagicMock(send_message=AsyncMock())
        status = {"success": True, "url": "https://youtu.be/x", "tiktok": {"pending": True, "success": None,
                                                                         "post_at": _at(11, 30).isoformat()}}
        with patch.object(ps, "publish_scheduled", return_value=status) as publish:
            self.assertEqual(_run(schedule_bot.run_due_uploads(bot, _at(10, 49))), 0)
            self.assertEqual(_run(schedule_bot.run_due_uploads(bot, _at(10, 50))), 1)  # 10' early
        item, video = publish.call_args.args
        self.assertEqual(video, self.downloads / "clip.mp4")
        self.assertTrue(item["schedule"]["keep_video"])
        self.assertEqual(ps._local(item["schedule"]["publish_at"]), _at(11))
        self.assertIn("Khung", bot.send_message.await_args.kwargs["text"])
        self.assertEqual(self._row(_at(11))["state"], "published")
        self.assertEqual(_run(schedule_bot.run_due_uploads(bot, _at(10, 55))), 0)  # only once

    def test_import_buttons_warn_then_swap(self) -> None:
        self._flow("f1", _at(19))
        token = self._upload()
        message = MagicMock(chat_id=42, edit_text=AsyncMock())

        def press(data: str) -> MagicMock:
            query = MagicMock(data=data, message=message, answer=AsyncMock())
            query.get_bot.return_value = MagicMock(send_message=AsyncMock())
            with patch.object(ps, "slot_times", return_value=[_at(11), _at(19)]), \
                    patch("core.publish_schedule.datetime") as fake_dt:
                fake_dt.now.return_value = self.now
                fake_dt.strptime = datetime.strptime
                fake_dt.fromisoformat = datetime.fromisoformat
                _run(import_bot.handle_callback(query))
            return query

        press(f"imp:sch:{token}")
        labels = [b.text for row in message.edit_text.await_args.kwargs["reply_markup"].inline_keyboard for b in row]
        self.assertTrue(labels[0].startswith("🟢 11:00"))
        self.assertTrue(labels[1].startswith("⚠️ 19:00"))
        press(f"imp:at_{_at(19):%Y%m%d%H%M}:{token}")
        self.assertIn("ĐÃ CÓ video", message.edit_text.await_args.args[0])
        self.assertIn("tự đăng", message.edit_text.await_args.args[0])  # 19:00 is the day's last time
        with patch("core.tele.notifier.send_manual_post_pack", AsyncMock()):
            query = press(f"imp:ok_{_at(19):%Y%m%d%H%M}:{token}")
        self.assertIn("Đã xếp", message.edit_text.await_args.args[0])
        self.assertEqual(import_bot.assigned_slot(token), _at(19))
        self.assertTrue(self._queue_item("f1")["schedule"]["manual"])
        query.answer.assert_awaited()

    def test_worker_sends_a_pushed_out_flow_video_to_telegram_instead_of_posting(self) -> None:
        import main

        self._flow("f1", _at(19))
        ps.assign_upload(self._record(self._upload(), _at(19)), _at(19), self.now)  # day full → f1 manual
        item = self._queue_item("f1")
        item["schedule"] = ps.schedule_for(_at(19))  # the worker read it before the swap
        clean = self.downloads / "f1-nologo.mp4"
        with patch.object(ps, "publish_scheduled") as publish, \
                patch.object(ps, "prepare_video", return_value=clean), \
                patch("core.tele.notifier.send_manual_post_pack", AsyncMock()) as pack, \
                patch.object(main, "get_setting", return_value="42"):
            _run(main._publish_scheduled_item(item, self.downloads / "f1.mp4", MagicMock()))
        publish.assert_not_called()
        args = pack.await_args.args
        self.assertEqual((args[3], args[5]), (clean, ["youtube", "facebook", "tiktok"]))

    def test_self_idea_source_skips_the_scan(self) -> None:
        from core import idea_bank

        with patch.object(idea_bank, "refill_from_social") as scan:
            topic = idea_bank.choose_topic(_at(11), "", False, "self")
        scan.assert_not_called()
        self.assertEqual(topic["source"], "self")
        self.assertIn("bắt trend mạng xã hội Việt Nam", topic["topic"])
        idea_bank.add("Ý chú tự gõ", "user")  # your typed idea still comes first
        self.assertEqual(idea_bank.choose_topic(_at(11), "", False, "self")["topic"], "Ý chú tự gõ")
        # the Lịch đăng button flips the source and the menu says so
        query = MagicMock(data="lich:isrc", answer=AsyncMock(), edit_message_text=AsyncMock())
        query.message.chat_id = 42
        _run(schedule_bot.handle_callback(query))
        self.assertEqual(ps.idea_source(ps.load_config()), "self")
        self.assertIn("🎭 Antigravity tự nghĩ", schedule_bot.config_text(ps.load_config()))

    def test_antigravity_self_ideas_are_sent_as_cards(self) -> None:
        from core import antigravity_bridge as ag
        from core.tele import approval_bot, idea_bank_bot

        status = MagicMock(edit_text=AsyncMock())
        message = MagicMock(reply_text=AsyncMock(return_value=status))
        ideas = [_idea("Khỉ bắt trend", 8), _idea("Chú hết hồn", 7)]
        with patch.object(ag, "is_bridge_configured", return_value=True), \
                patch.object(ag, "generate_ideas_with_antigravity", return_value=ideas) as write, \
                patch.object(approval_bot, "send_draft_ideas", AsyncMock()) as send:
            async def scenario() -> None:
                await idea_bank_bot.start_self_ideas(message)
                await asyncio.gather(*idea_bank_bot._background_tasks)
            _run(scenario())
        self.assertIn("TỰ NGHĨ", write.call_args.args[0])
        self.assertEqual(write.call_args.args[1], 2)
        self.assertEqual(send.await_args.args[0], ideas)
        self.assertIn("🎬 Duyệt → Gửi Tele", status.edit_text.await_args.args[0])

    def test_approving_an_idea_for_a_slot_that_has_a_video_is_refused(self) -> None:
        token = self._upload()
        when = datetime.now().replace(second=0, microsecond=0) + timedelta(hours=2)
        ps.update_config(slots=[when.strftime("%H:%M")])
        ps.assign_upload(self._record(token, when), when)
        drafts = [{"id": "d1", "idea": _idea("Ý", 7), "state": "pending", "schedule": ps.schedule_for(when)}]
        self.drafts.write_text(json.dumps(drafts), encoding="utf-8")
        query = MagicMock(answer=AsyncMock())
        with patch.object(storage, "enqueue_draft_with_options") as enqueue:
            _run(schedule_bot._approve(query, "d1"))
        enqueue.assert_not_called()
        self.assertIn("đã có video", query.answer.await_args.args[0])
