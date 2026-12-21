from __future__ import annotations

import asyncio
import os
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

from core.tele import import_bot


def _run(coro):
    return asyncio.run(coro)


def _buttons(markup) -> list[str]:
    return [button.callback_data for row in markup.inline_keyboard for button in row]


def ps_targets(schedule) -> list[str]:
    from core import publish_schedule

    return publish_schedule.schedule_targets(schedule)


class ImportBotTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        root = Path(self.tmp.name)
        self.storage = root / "storage"
        self.downloads = self.storage / "downloads"
        self.downloads.mkdir(parents=True)
        self.outside = root / "Videos"
        self.outside.mkdir()
        self.patches = [
            patch.object(import_bot, "STORAGE_DIR", self.storage),
            patch.object(import_bot, "DOWNLOADS_DIR", self.downloads),
            patch.object(import_bot, "STATE_FILE", self.storage / "telegram_imports.json"),
            patch.object(import_bot, "save_video_social_metadata"),
            patch.object(import_bot, "save_publish_report"),
            patch.object(import_bot, "send_video_file", AsyncMock()),
            patch.object(import_bot.ps, "CONFIG_FILE", self.storage / "publish_schedule.json"),
            patch.dict(os.environ, {"FB_PAGE_NAME": "", "FB_PERSONAL_NAME": ""}),
        ]
        self.mocks = [p.start() for p in self.patches]
        import_bot._waiting.clear()
        import_bot._busy.clear()

    def tearDown(self) -> None:
        for p in self.patches:
            p.stop()
        self.tmp.cleanup()

    def _message(self) -> SimpleNamespace:
        status = MagicMock(edit_text=AsyncMock())
        return SimpleNamespace(
            chat_id=7, reply_text=AsyncMock(return_value=status), status=status,
            get_bot=MagicMock(return_value="bot"),
        )

    def _query(self, data: str, message=None) -> MagicMock:
        query = MagicMock()
        query.data = data
        query.answer = AsyncMock()
        query.edit_message_reply_markup = AsyncMock()
        query.message = message or self._message()
        query.message.edit_text = AsyncMock()
        return query

    def _imported(self, name: str = "clip.mp4") -> str:
        (self.downloads / name).write_bytes(b"video")
        return import_bot.register(self.downloads / name)

    def test_sent_video_is_downloaded_into_downloads_with_action_buttons(self) -> None:
        async def download_to_drive(custom_path):
            Path(custom_path).write_bytes(b"video-bytes")

        tg_file = SimpleNamespace(download_to_drive=AsyncMock(side_effect=download_to_drive))
        video = SimpleNamespace(file_size=1000, file_name="My clip?.mp4", get_file=AsyncMock(return_value=tg_file))
        message = self._message()
        message.video = video

        from core import antigravity_bridge as ag

        with patch.object(import_bot, "_ag_captions", AsyncMock()) as ag_captions, \
                patch.object(ag, "is_bridge_configured", return_value=True):
            async def send() -> None:
                self.assertTrue(await import_bot.handle_video(message))
                await asyncio.gather(*import_bot._background_tasks)
            _run(send())

        self.assertTrue((self.downloads / "My clip.mp4").is_file())
        text = message.status.edit_text.await_args.args[0]
        self.assertIn("Đã import", text)
        markup = message.status.edit_text.await_args.kwargs["reply_markup"]
        token = _buttons(markup)[0].split(":")[-1]
        self.assertEqual(import_bot._get(token)["video"], "My clip.mp4")
        # Imported → 🤖 Antigravity watches it right away (captions + logo / meme edits).
        ag_captions.assert_awaited_once()
        self.assertEqual(ag_captions.await_args.args[1], token)

    def test_text_message_is_not_a_video(self) -> None:
        message = self._message()
        message.video = None
        message.document = None
        self.assertFalse(_run(import_bot.handle_video(message)))

    def test_pasted_path_is_copied_only_in_import_mode(self) -> None:
        source = self.outside / "ngoai.mp4"
        source.write_bytes(b"video")
        message = self._message()
        self.assertFalse(_run(import_bot.handle_text(message, str(source))))

        _run(import_bot.start_mode(message))
        self.assertTrue(_run(import_bot.handle_text(message, f'"{source}"')))
        self.assertTrue((self.downloads / "ngoai.mp4").is_file())
        self.assertTrue(source.is_file())  # copied, not moved

    def test_file_already_in_downloads_is_not_copied(self) -> None:
        (self.downloads / "a.mp4").write_bytes(b"video")
        message = self._message()
        _run(import_bot.handle_command(message, ["a.mp4"]))
        self.assertEqual(sorted(p.name for p in self.downloads.iterdir()), ["a.mp4"])
        # The imported video itself is sent back, carrying the action buttons.
        send = self.mocks[5]
        path, caption, _bot, chat_id, markup = send.await_args.args
        self.assertEqual((Path(path).resolve(), chat_id), ((self.downloads / "a.mp4").resolve(), 7))
        self.assertIn("Đã import", caption)
        self.assertTrue(_buttons(markup)[0].startswith("imp:logo:"))

    def test_voice_to_antigravity_captions_then_pick_targets_then_publish(self) -> None:
        from core import upload_captions as uc

        token = self._imported()
        transcript = {"text": "Chú ơi cho con mượn xe", "duration": 20.0, "language": "vi",
                      "segments": [{"start": 1.0, "end": 3.5, "text": "Chú ơi cho con mượn xe"}]}
        result = {
            "title": "Khỉ mượn xe", "summary": "", "hook_at": 3.6, "hook_reason": "câu xin xe",
            "social_posts": {
                "youtube": {"title": "Khỉ mượn xe #Shorts", "caption": "Cap YT", "hashtags": "#Shorts"},
                "tiktok": {"title": "Khỉ", "caption": "Cap TT", "hashtags": "#xuhuong"},
                "facebook": {"title": "FB", "caption": "Cap FB cá nhân", "hashtags": "#reelsfb"},
                "facebook_page": {"title": "Page", "caption": "Cap Page riêng", "hashtags": "#reelsfb"},
            },
        }
        query = self._query(f"imp:agc:{token}")
        with patch.object(uc, "transcribe_video", return_value=transcript) as transcribe, \
                patch.object(uc, "captions_with_antigravity", return_value=result) as write:
            async def caption() -> None:
                await import_bot.handle_callback(query)
                await asyncio.gather(*import_bot._background_tasks)
            _run(caption())
        transcribe.assert_called_once_with(self.downloads / "clip.mp4")
        self.assertEqual(write.call_args.args[1]["text"], "Chú ơi cho con mượn xe")
        entry = import_bot._get(token)
        self.assertEqual((entry["title"], entry["caption_by"], entry["hook_at"]), ("Khỉ mượn xe", "antigravity", 3.6))
        preview = query.message.reply_text.return_value.edit_text.await_args
        self.assertIn("Cap Page riêng", preview.args[0])
        self.assertIn("🎙 Lời thoại", preview.args[0])
        self.assertIn("🤖 Antigravity", preview.args[0])
        buttons = _buttons(preview.kwargs["reply_markup"])
        for target in ("youtube", "facebook", "facebook_page", "tiktok"):
            self.assertIn(f"imp:t_{target}:{token}", buttons)

        import_bot._update(token, targets=["youtube"])
        _run(import_bot.handle_callback(self._query(f"imp:t_facebook_page:{token}")))
        _run(import_bot.handle_callback(self._query(f"imp:t_facebook:{token}")))
        self.assertEqual(import_bot._get(token)["targets"], ["youtube", "facebook", "facebook_page"])

        status = {
            "success": True, "url": "https://youtu.be/x",
            "facebook": {"success": True, "manual": True, "video_path": "v.mp4", "caption": "Cap"},
            "facebook_page": {"success": False, "error": "token"},
        }
        pub_query = self._query(f"imp:pub:{token}")
        with patch.object(import_bot.ps, "publish_scheduled", return_value=status) as publish, \
                patch("core.tele.notifier.send_facebook_manual_pack", AsyncMock()) as pack:
            async def publish_now() -> None:
                await import_bot.handle_callback(pub_query)
                await asyncio.gather(*import_bot._background_tasks)
            _run(publish_now())
        item, video = publish.call_args.args
        self.assertEqual(video, self.downloads / "clip.mp4")
        schedule = item["schedule"]
        self.assertTrue(schedule["keep_video"] and schedule["now"])
        self.assertEqual(schedule["meme"], "off")
        self.assertEqual(schedule["hook_at"], 3.6)
        self.assertEqual(ps_targets(schedule), ["youtube", "facebook", "facebook_page"])
        self.assertEqual(item["idea"]["social_posts"]["facebook_page"]["caption"], "Cap Page riêng")
        text = pub_query.message.reply_text.return_value.edit_text.await_args.args[0]
        self.assertIn("✅ Đã đăng", text)
        self.assertIn("Chưa đăng: token", text)
        pack.assert_awaited_once()
        report = self.mocks[4].call_args.args[0]
        self.assertEqual((report["source"], sorted(report["statuses"])),
                         ("telegram_upload", ["facebook", "facebook_page", "youtube"]))
        self.assertTrue(import_bot._get(token)["published"])

    def test_antigravity_failure_offers_retry_and_gemini(self) -> None:
        from core import upload_captions as uc

        token = self._imported()
        query = self._query(f"imp:agc:{token}")
        with patch.object(uc, "transcribe_video", side_effect=uc.UploadCaptionError("Video không có tiếng")), \
                patch.object(uc, "captions_with_antigravity", side_effect=uc.UploadCaptionError("chưa kết nối")):
            async def caption() -> None:
                await import_bot.handle_callback(query)
                await asyncio.gather(*import_bot._background_tasks)
            _run(caption())
        edit = query.message.reply_text.return_value.edit_text.await_args
        self.assertIn("chưa kết nối", edit.args[0])
        self.assertEqual(_buttons(edit.kwargs["reply_markup"])[:2], [f"imp:agc:{token}", f"imp:cap:{token}"])
        self.assertNotIn(token, import_bot._busy)

    def test_gemini_captions_also_publish_through_the_targets(self) -> None:
        token = self._imported()
        generated = {
            "general_title": "Khỉ sửa xe",
            "tiktok": {"title": "Hook", "caption": "Cap TT", "hashtags": "#xuhuong #haihuoc"},
            "facebook": {"title": "FB", "caption": "Cap FB", "hashtags": "#reelsvn"},
            "youtube": {"title": "Khỉ sửa xe", "caption": "Cap YT", "hashtags": "#Shorts #haihuoc"},
        }
        cap_query = self._query(f"imp:cap:{token}")
        with patch("core.gemini.idea_generator.generate_social_posts_for_video", return_value=generated):
            async def caption() -> None:
                await import_bot.handle_callback(cap_query)
                await asyncio.gather(*import_bot._background_tasks)
            _run(caption())
        entry = import_bot._get(token)
        self.assertEqual((entry["title"], entry["caption_by"]), ("Khỉ sửa xe", "gemini"))
        preview = cap_query.message.reply_text.return_value.edit_text.await_args
        self.assertIn("Cap FB", preview.args[0])
        self.assertIn("caption Page riêng tự viết lúc đăng", preview.args[0])

        import_bot._update(token, targets=["tiktok"])
        pub_query = self._query(f"imp:pub:{token}")
        with patch.object(import_bot.ps, "publish_scheduled",
                          return_value={"skipped": True, "tiktok": {"success": True}}) as publish:
            async def publish_now() -> None:
                await import_bot.handle_callback(pub_query)
                await asyncio.gather(*import_bot._background_tasks)
            _run(publish_now())
        self.assertEqual(ps_targets(publish.call_args.args[0]["schedule"]), ["tiktok"])
        text = pub_query.message.reply_text.return_value.edit_text.await_args.args[0]
        self.assertIn("TikTok", text)
        self.assertNotIn("YouTube", text)

    def _caption_result(self) -> dict:
        return {
            "title": "Khỉ mượn xe", "summary": "", "hook_at": 0.0, "hook_reason": "",
            "social_posts": {"youtube": {"title": "Khỉ #Shorts", "caption": "Cap YT", "hashtags": "#Shorts"}},
        }

    def test_publish_now_without_captions_writes_them_then_posts(self) -> None:
        from core import upload_captions as uc

        token = self._imported()
        import_bot._update(token, targets=["youtube"])
        query = self._query(f"imp:pub:{token}")
        with patch.object(uc, "transcribe_video", return_value={"text": "", "segments": []}), \
                patch.object(uc, "captions_with_antigravity", return_value=self._caption_result()), \
                patch.object(import_bot.ps, "publish_scheduled",
                             return_value={"success": True, "url": "https://youtu.be/x"}) as publish:
            async def go() -> None:
                await import_bot.handle_callback(query)
                await asyncio.gather(*import_bot._background_tasks)
            _run(go())
        self.assertIn("Antigravity viết trước", query.answer.await_args.args[0])
        publish.assert_called_once()
        self.assertEqual(publish.call_args.args[0]["idea"]["social_posts"]["youtube"]["caption"], "Cap YT")
        self.assertTrue(import_bot._get(token)["published"])
        self.assertNotIn(token, import_bot._busy)

    def test_schedule_without_captions_writes_them_then_offers_slots(self) -> None:
        from datetime import datetime
        from core import upload_captions as uc

        token = self._imported()
        slots = [datetime(2030, 1, 1, 9, 0), datetime(2030, 1, 1, 20, 0)]
        query = self._query(f"imp:sch:{token}")
        with patch.object(uc, "transcribe_video", return_value={"text": "", "segments": []}), \
                patch.object(uc, "captions_with_antigravity", return_value=self._caption_result()), \
                patch.object(import_bot.ps, "slot_times", return_value=slots), \
                patch.object(import_bot.ps, "slot_occupants", return_value={}), \
                patch.object(import_bot.ps, "publish_scheduled") as publish:
            async def go() -> None:
                await import_bot.handle_callback(query)
                await asyncio.gather(*import_bot._background_tasks)
            _run(go())
        publish.assert_not_called()
        picker = query.message.reply_text.await_args_list[-1]
        self.assertIn("Chọn giờ đăng", picker.args[0])
        self.assertIn(f"imp:at_203001010900:{token}", _buttons(picker.kwargs["reply_markup"]))
        self.assertNotIn(token, import_bot._busy)

    def test_schedule_without_post_times_alerts_before_captioning(self) -> None:
        token = self._imported()
        query = self._query(f"imp:sch:{token}")
        with patch.object(import_bot.ps, "slot_times", return_value=[]):
            _run(import_bot.handle_callback(query))
        self.assertTrue(query.answer.await_args.kwargs.get("show_alert"))
        self.assertFalse(import_bot._background_tasks)

    def test_double_tap_while_busy_is_ignored(self) -> None:
        token = self._imported()
        import_bot._busy.add(token)
        query = self._query(f"imp:cap:{token}")
        _run(import_bot.handle_callback(query))
        self.assertIn("Đang xử lý", query.answer.await_args.args[0])
        self.assertFalse(import_bot._background_tasks)

    def test_logo_button_runs_removal_and_offers_buttons_for_the_clean_copy(self) -> None:
        token = self._imported()
        query = self._query(f"imp:logo:{token}")
        with patch.object(import_bot.watermark_bot, "start_job") as start_job:
            _run(import_bot.handle_callback(query))
        kwargs = start_job.call_args.kwargs
        self.assertEqual(kwargs["local_path"], self.downloads / "clip.mp4")
        cleaned = self.downloads / "clip-nologo.mp4"
        cleaned.write_bytes(b"clean")
        new_token = _buttons(kwargs["markup_for"](cleaned))[0].split(":")[-1]
        self.assertEqual(import_bot._get(new_token)["video"], "clip-nologo.mp4")
        # captions already written for the original carry over to the clean copy
        import_bot._update(token, social_posts={"youtube": {"caption": "Cap"}}, title="Khỉ", targets=["tiktok"])
        markup = kwargs["markup_for"](cleaned)
        carried = import_bot._get(_buttons(markup)[-1].split(":")[-1])
        self.assertEqual((carried["title"], carried["targets"]), ("Khỉ", ["tiktok"]))
        self.assertIn(f"imp:pub:{_buttons(markup)[-1].split(':')[-1]}", _buttons(markup))

    def test_flow_scene_videos_get_logo_button_and_full_video_also_publish(self) -> None:
        (self.downloads / "x-scene1.mp4").write_bytes(b"v")
        (self.downloads / "x-full.mp4").write_bytes(b"v")
        scene = _buttons(import_bot.flow_video_markup(self.downloads / "x-scene1.mp4"))
        full = _buttons(import_bot.flow_video_markup(self.downloads / "x-full.mp4", with_publish=True))
        self.assertEqual([b.split(":")[1] for b in scene], ["logo", "veo", "stk"])
        self.assertTrue(scene[0].startswith("imp:logo:"))
        self.assertEqual([b.split(":")[1] for b in full], ["logo", "veo", "stk", "agc", "cap", "pub", "sch", "pubk", "schk"])
        self.assertEqual(import_bot._get(scene[0].split(":")[-1])["video"], "x-scene1.mp4")
        self.assertIsNone(import_bot.flow_video_markup(self.outside / "missing.mp4"))

    def test_notifier_sends_each_scene_with_logo_button(self) -> None:
        from core.tele import notifier

        clips = []
        for n in (1, 2):
            clip = self.downloads / f"x-scene{n}.mp4"
            clip.write_bytes(b"v")
            clips.append(clip)
        full = self.downloads / "x-full.mp4"
        full.write_bytes(b"v")
        with (
            patch.object(notifier, "get_setting", return_value="1"),
            patch.object(notifier, "_send_single_video_file", AsyncMock()) as send,
            patch.object(notifier, "_send_scene_failure_notice", AsyncMock()),
            patch.object(notifier.asyncio, "sleep", AsyncMock()),
        ):
            _run(notifier.send_video_to_telegram(str(full), "Khỉ", MagicMock(), scene_clips=clips))
        markups = [call.args[5] for call in send.await_args_list]
        self.assertEqual([len(_buttons(m)) for m in markups], [3, 3, 9])  # scene: logo/veo/stk; full: + caption + comedy/kids post
        self.assertTrue(all(_buttons(m)[0].startswith("imp:logo:") for m in markups))

    def _fake_download(self, name: str = "link_Facebook_123.mp4", title: str = "Khỉ đòi nợ chú"):
        def download(url):
            path = self.downloads / name
            path.write_bytes(b"reel-video")
            return path, {"title": title, "id": "123"}

        return download

    def test_reel_link_is_downloaded_without_auto_captioning_when_antigravity_is_off(self) -> None:
        from core import antigravity_bridge as ag

        message = self._message()
        url = "https://www.facebook.com/reel/1234567890"
        with patch.object(import_bot, "download_link_video", side_effect=self._fake_download()) as download, \
                patch.object(import_bot, "_ag_captions", AsyncMock()) as captions, \
                patch.object(ag, "is_bridge_configured", return_value=False):
            token = _run(import_bot.import_link(message, url))
        download.assert_called_once_with(url)
        entry = import_bot._get(token)
        self.assertEqual(entry["video"], "link_Facebook_123.mp4")
        self.assertEqual(entry["title"], "Khỉ đòi nợ chú")
        self.assertEqual((entry["source_url"], entry["source_platform"]), (url, "facebook"))
        path, caption, _bot, chat_id, markup = self.mocks[5].await_args.args
        self.assertEqual((Path(path).name, chat_id), ("link_Facebook_123.mp4", 7))
        self.assertTrue(_buttons(markup)[0].startswith("imp:logo:"))
        captions.assert_not_awaited()
        self.assertNotIn(token, import_bot._busy)

    def test_generic_link_title_keeps_file_name(self) -> None:
        message = self._message()
        with patch.object(import_bot, "download_link_video",
                          side_effect=self._fake_download(title="Video by someone")), \
                patch.object(import_bot, "_ag_captions", AsyncMock()):
            token = _run(import_bot.import_link(message, "https://www.tiktok.com/@a/video/123"))
        self.assertEqual(import_bot._get(token)["title"], "link_Facebook_123")

    def test_link_download_error_is_reported(self) -> None:
        from core.link_transcriber import TranscribeError

        message = self._message()
        with patch.object(import_bot, "download_link_video",
                          side_effect=TranscribeError("Không tải được video: riêng tư")), \
                patch.object(import_bot, "_ag_captions", AsyncMock()) as captions:
            self.assertIsNone(_run(import_bot.import_link(message, "https://fb.watch/abc/")))
        self.assertIn("riêng tư", message.status.edit_text.await_args.args[0])
        captions.assert_not_awaited()
        self.assertEqual(list(self.downloads.iterdir()), [])

    def test_link_in_import_mode_or_after_command_starts_import(self) -> None:
        message = self._message()
        url = "https://www.tiktok.com/@khi/video/7400000000000000000"

        async def scenario():
            with patch.object(import_bot, "import_link", AsyncMock()) as imported:
                self.assertFalse(await import_bot.handle_text(message, url))  # not in import mode
                await import_bot.start_mode(message)
                self.assertTrue(await import_bot.handle_text(message, f"xem cái này {url}"))
                await import_bot.handle_command(message, ["https://youtube.com/shorts/abcDEF12345"])
                await asyncio.gather(*list(import_bot._background_tasks))
                return [call.args[1] for call in imported.await_args_list]

        self.assertEqual(_run(scenario()), [url, "https://youtube.com/shorts/abcDEF12345"])

    def test_text_without_link_in_import_mode_is_still_a_path(self) -> None:
        message = self._message()
        _run(import_bot.start_mode(message))
        self.assertTrue(_run(import_bot.handle_text(message, "E:/khong/co.mp4")))
        self.assertIn("Không thấy file video", message.reply_text.await_args.args[0])

    def test_missing_video_or_unknown_token_alerts(self) -> None:
        query = self._query("imp:cap:deadbeef00")
        _run(import_bot.handle_callback(query))
        self.assertTrue(query.answer.await_args.kwargs.get("show_alert"))

    def test_remake_with_antigravity_does_not_duplicate_prompts(self) -> None:
        from core import antigravity_bridge as ag

        token = self._imported()
        message = self._message()
        out_file = self.storage / "antigravity_out_rmk_test.json"
        idea = {
            "title": "Khỉ uống trộm nước ngọt",
            "remake_mode": ag.REMAKE_MODE_SILENT_MONKEY,
            "monkey_outfit": "white waiter shirt, black bow tie",
            "scenes": [
                {"scene_title": "Cảnh 1", "duration": "10s", "first_frame": "@khi", "prompt": "Solo @khi scene 1"},
            ],
        }
        with patch.object(
            ag, "dispatch_video_remake_to_antigravity",
            return_value={"conversation_id": "conv1234", "output_file": str(out_file), "scene_count": 1, "video_seconds": 10.0},
        ), patch.object(ag, "consume_output_file", return_value=[idea]), \
                patch("core.tele.approval_bot.send_draft_ideas", AsyncMock()) as send_drafts, \
                patch.object(import_bot.asyncio, "sleep", AsyncMock()):
            _run(import_bot._remake_with_antigravity(message, token, remake_mode=ag.REMAKE_MODE_SILENT_MONKEY))

        # 1 status reply + 1 copyable prompt reply (not duplicated by send_draft_ideas)
        self.assertEqual(message.reply_text.await_count, 2)
        self.assertIn("Solo @khi scene 1", message.reply_text.await_args_list[1].args[0])
        send_drafts.assert_awaited_once_with([idea], bot="bot", send_prompts=False)

    def test_kids_publish_now_and_schedule_are_youtube_only_and_independent(self) -> None:
        from datetime import datetime
        from core import publish_schedule as ps

        token = self._imported()
        import_bot._update(
            token,
            social_posts={"youtube": {"title": "Baby YT", "caption": "Cap", "hashtags": "#Shorts"}},
            title="Baby clip",
            targets=["tiktok", "facebook", "facebook_page"],  # comedy picks must NOT affect kids!
        )
        # Immediate kids publish → YouTube only, Made for kids, lane="kids"
        pubk = self._query(f"imp:pubk:{token}")
        with patch.object(ps, "publish_scheduled", return_value={"success": True, "url": "https://youtu.be/k"}) as pub:
            async def go() -> None:
                await import_bot.handle_callback(pubk)
                await asyncio.gather(*import_bot._background_tasks)
            _run(go())
        item = pub.call_args.args[0]
        self.assertEqual(item["schedule"]["lane"], ps.LANE_KIDS)
        self.assertTrue(item["schedule"]["kids"])
        self.assertEqual(item["schedule"]["platforms"], ["youtube"])
        self.assertEqual(ps_targets(item["schedule"]), ["youtube"])
        self.assertTrue(item["idea"]["made_for_kids"])
        self.assertTrue(item["idea"]["no_outro"])

        # Schedule kids → uses publish_schedule_kids.json only, comedy schedule untouched
        with ps.lane(ps.LANE_COMEDY):
            ps.update_config(enabled=True, slots=["19:00"])
        with ps.lane(ps.LANE_KIDS):
            ps.update_config(enabled=True, slots=["07:00"])
        slot = datetime(2030, 1, 1, 7, 0)
        schk = self._query(f"imp:schk:{token}")
        with patch.object(ps, "slot_times", return_value=[slot]), \
                patch.object(ps, "slot_occupants", return_value={}):
            _run(import_bot.handle_callback(schk))
        btns = _buttons(schk.message.edit_text.await_args.kwargs["reply_markup"])
        self.assertIn(f"imp:atk_203001010700:{token}", btns)
        with patch.object(ps, "slot_occupants", return_value={}), \
                patch.object(ps, "next_free_slot", return_value=None):
            _run(import_bot.handle_callback(self._query(f"imp:atk_203001010700:{token}")))
        self.assertEqual(import_bot.assigned_slot(token, lane=ps.LANE_KIDS), slot)
        self.assertIsNone(import_bot.assigned_slot(token, lane=ps.LANE_COMEDY))

    def test_veo_logo_button_runs_veo_mode_and_kids_caption_is_separate(self) -> None:
        from core import upload_captions as uc

        token = self._imported()
        veo_query = self._query(f"imp:veo:{token}")
        with patch.object(import_bot.watermark_bot, "start_job") as start_job:
            _run(import_bot.handle_callback(veo_query))
        self.assertEqual(start_job.call_args.kwargs["mode"], "veo")

        # Kids publish without caption writes a dedicated Kids YouTube-only caption
        kids_result = {
            "title": "Baby Brush Teeth", "summary": "", "hook_at": None, "hook_reason": "",
            "social_posts": {"youtube": {"title": "Baby Brush Teeth #Shorts", "caption": "Parent tip", "hashtags": "#Shorts #kidsstories"}},
        }
        pubk = self._query(f"imp:pubk:{token}")
        with patch.object(uc, "transcribe_video", return_value={"text": "Brush brush", "segments": []}), \
                patch.object(uc, "captions_with_antigravity", return_value=kids_result) as write, \
                patch.object(import_bot.ps, "publish_scheduled", return_value={"success": True}) as pub:
            async def go() -> None:
                await import_bot.handle_callback(pubk)
                await asyncio.gather(*import_bot._background_tasks)
            _run(go())
        self.assertTrue(write.call_args.kwargs["kids"])
        self.assertEqual(import_bot._get(token)["kids_title"], "Baby Brush Teeth")
        self.assertIsNone(import_bot._get(token)["social_posts"])  # multi-platform caption untouched
        item = pub.call_args.args[0]
        self.assertTrue(item["idea"]["made_for_kids"])
        self.assertEqual(item["schedule"]["platforms"], ["youtube"])


if __name__ == "__main__":
    unittest.main()


class ImportEditTests(unittest.TestCase):
    """🤖 Antigravity's edit plan (logo / meme) → toggles → applied when posting; YouTube subscribe outro."""

    def test_edit_plan_becomes_toggles_and_publish_schedule(self) -> None:
        from core import upload_captions as uc

        with patch.object(uc, "meme_menu", return_value=[{"id": "m1", "name": "Cười đau bụng"}]):
            out = uc.normalize_caption_output({
                "title": "Khỉ", "social_posts": {"youtube": {"title": "t", "caption": "c", "hashtags": "#Shorts"}},
                "edit": {"logo": "gemini", "meme": {"meme_id": "m1", "at": 6.2, "reason": "chỗ té"}},
            })
            ghost = uc.normalize_caption_output({
                "title": "Khỉ", "social_posts": {"youtube": {"title": "t"}},
                "edit": {"logo": "??", "meme": {"meme_id": "nope", "at": 3}},
            })
            kids_out = uc.normalize_caption_output({
                "title": "Bé", "social_posts": {"youtube": {"title": "t"}},
                "edit": {"logo": "veo", "meme": {"meme_id": "m1", "at": 3}},
            }, kids=True)
        self.assertEqual(out["edit"], {"logo": "gemini", "meme": {
            "meme_id": "m1", "name": "Cười đau bụng", "at": 6.2, "reason": "chỗ té"}})
        self.assertEqual(ghost["edit"], {"logo": "none", "meme": None})
        self.assertEqual(kids_out["edit"], {"logo": "veo", "meme": None})

        fields = import_bot._edit_fields(out["edit"])
        self.assertTrue(fields["erase_logo"] and fields["use_meme"])
        self.assertFalse(fields["crop_veo"])
        entry = {"video": "clip.mp4", "title": "Khỉ", "social_posts": out["social_posts"], **fields}
        text = import_bot.preview_text(entry)
        self.assertIn("Cười đau bụng", text)
        self.assertIn("subscribe", text)
        data = [b.callback_data for row in import_bot.preview_markup("tok", entry).inline_keyboard for b in row]
        self.assertIn("imp:elogo:tok", data)
        self.assertIn("imp:mm:tok", data)

        item = uc.publish_item("upload_tok", entry, ["youtube", "tiktok"])
        schedule = item["schedule"]
        self.assertTrue(schedule["erase_logo"])
        self.assertEqual(schedule["meme_plan"]["meme_id"], "m1")
        self.assertTrue(schedule["outro"]["youtube"])  # khỉ & người on YouTube: subscribe outro

        kids_item = uc.publish_item("upload_tok", {**entry, "kids_posts": out["social_posts"]}, ["youtube"],
                                    lane=import_bot.ps.LANE_KIDS)
        self.assertNotIn("meme_plan", kids_item["schedule"])
        self.assertFalse(any((kids_item["schedule"].get("outro") or {}).values()))

    def test_publish_applies_logo_and_meme_edits(self) -> None:
        from core import publish_schedule as ps

        schedule = {"keep_video": True, "erase_logo": True, "meme_plan": {"meme_id": "m1", "at": 4.0},
                    "platforms": ["youtube"], "outro": {"youtube": False}, "publish_at": None}
        item = {"id": "x", "idea": {"title": "Khỉ"}, "schedule": schedule}
        with patch.object(ps, "erase_logo_if_any", return_value=Path("v-nologo.mp4")) as erase, \
                patch.object(ps, "add_planned_meme", return_value=(Path("v-nologo-meme.mp4"), {"name": "m"})) as meme, \
                patch("core.social_uploader.publish_to_social", return_value={"youtube": {"success": True}}) as post:
            status = ps.publish_scheduled(item, Path("v.mp4"))
        erase.assert_called_once_with(Path("v.mp4"))
        meme.assert_called_once_with(Path("v-nologo.mp4"), schedule["meme_plan"])
        self.assertEqual(post.call_args.args[0], "v-nologo-meme.mp4")
        self.assertEqual(status["meme"], {"name": "m"})

