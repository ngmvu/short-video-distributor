from __future__ import annotations

import asyncio
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

from core.tele import post_video_bot


def _run(coro):
    return asyncio.run(coro)


def _buttons(markup) -> list[str]:
    return [button.callback_data for row in markup.inline_keyboard for button in row]


class PostVideoBotTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        root = Path(self.tmp.name)
        self.storage = root / "storage"
        self.downloads = self.storage / "downloads"
        self.downloads.mkdir(parents=True)
        self.patches = [
            patch.object(post_video_bot, "STORAGE_DIR", self.storage),
            patch.object(post_video_bot, "DOWNLOADS_DIR", self.downloads),
            patch.object(post_video_bot, "STATE_FILE", self.storage / "telegram_post_videos.json"),
            patch.object(post_video_bot.import_bot, "DOWNLOADS_DIR", self.downloads),
            patch.object(post_video_bot, "save_publish_report"),
        ]
        self.mocks = [p.start() for p in self.patches]
        post_video_bot._waiting.clear()
        post_video_bot._busy.clear()

    def tearDown(self) -> None:
        for p in self.patches:
            p.stop()
        self.tmp.cleanup()

    def _message(self, chat_id: int = 7) -> SimpleNamespace:
        status = MagicMock(edit_text=AsyncMock())
        return SimpleNamespace(
            chat_id=chat_id,
            reply_text=AsyncMock(return_value=status),
            status=status,
            get_bot=MagicMock(return_value="bot"),
            caption="",
        )

    def _query(self, data: str, message=None) -> MagicMock:
        query = MagicMock()
        query.data = data
        query.answer = AsyncMock()
        query.edit_message_reply_markup = AsyncMock()
        query.message = message or self._message()
        query.message.edit_text = AsyncMock()
        return query

    def test_hyphenated_post_video_command_enters_waiting_mode(self) -> None:
        msg = self._message()
        self.assertTrue(_run(post_video_bot.handle_text(msg, "/post-video")))
        self.assertTrue(post_video_bot.is_waiting(7))
        self.assertIn("/post-video", msg.reply_text.await_args.args[0])

    def test_video_download_auto_covers_logo_and_splices_meme_then_offers_3_options(self) -> None:
        async def fake_download(custom_path):
            Path(custom_path).write_bytes(b"raw-video")

        sticker_out = self.downloads / "clip-sticker.mp4"
        meme_out = self.downloads / "clip-sticker-meme.mp4"

        def fake_cover(src, prefer="sticker"):
            self.assertEqual(prefer, "sticker")
            sticker_out.write_bytes(b"sticker-video")
            return sticker_out

        def fake_meme(src, title=""):
            self.assertEqual(src, sticker_out)
            meme_out.write_bytes(b"meme-video")
            return meme_out, {"meme_name": "Haha", "at": 4.2}

        tg_file = SimpleNamespace(download_to_drive=AsyncMock(side_effect=fake_download))
        msg = self._message()
        msg.video = SimpleNamespace(file_size=1024, file_name="clip.mp4", get_file=AsyncMock(return_value=tg_file))

        post_video_bot._waiting.add("7")
        with patch.object(post_video_bot, "ensure_logo_free", side_effect=fake_cover) as cover, \
                patch("core.meme_library.list_memes", return_value=[{"id": "m1", "name": "Haha"}]), \
                patch("core.antigravity_bridge.is_bridge_configured", return_value=True), \
                patch.object(post_video_bot, "apply_antigravity_meme", side_effect=fake_meme) as splice:
            async def go() -> None:
                self.assertTrue(await post_video_bot.handle_video(msg))
                await asyncio.gather(*list(post_video_bot._background_tasks))
            _run(go())

        self.assertFalse(post_video_bot.is_waiting(7))
        cover.assert_called_once()
        splice.assert_called_once()
        last_edit = msg.status.edit_text.await_args
        self.assertIn("Video đã xử lý xong", last_edit.args[0])
        self.assertIn("Haha", last_edit.args[0])
        btns = _buttons(last_edit.kwargs["reply_markup"])
        self.assertEqual([b.split(":")[1] for b in btns], ["yt", "yt_sub", "fb", "both", "close"])
        token = btns[0].split(":")[2]
        self.assertEqual(post_video_bot._get(token)["video"], "clip-sticker-meme.mp4")

    def _ready_token(self) -> tuple[str, Path]:
        processed = self.downloads / "clip-sticker-meme.mp4"
        processed.write_bytes(b"processed")
        token = post_video_bot.register(processed, title="Khỉ hài")
        post_video_bot._update(
            token,
            social_posts={
                "youtube": {"title": "Khỉ hài #Shorts", "caption": "Cap YT", "hashtags": "#Shorts"},
                "facebook": {"title": "Khỉ hài", "caption": "Cap FB", "hashtags": "#reelsfb"},
            },
        )
        return token, processed

    def test_youtube_option_adds_intro_and_uploads_only_youtube(self) -> None:
        token, processed = self._ready_token()
        intro_video = self.downloads / "clip-sticker-meme-outro.mp4"
        intro_video.write_bytes(b"with-intro")
        query = self._query(f"pv:yt:{token}")

        with patch.object(post_video_bot, "apply_youtube_intro", return_value=(intro_video, "outro")) as add_intro, \
                patch("core.social_uploader.publish_to_social",
                      return_value={"youtube": {"success": True, "url": "https://youtu.be/1"}}) as pub, \
                patch.object(post_video_bot, "send_facebook_manual_pack", AsyncMock()) as fb_pack:
            async def go() -> None:
                await post_video_bot.handle_callback(query)
                await asyncio.gather(*list(post_video_bot._background_tasks))
            _run(go())

        add_intro.assert_called_once_with(processed)
        self.assertEqual(pub.call_args.args[0], str(intro_video))
        self.assertFalse(pub.call_args.kwargs["platform_configs"]["youtube"]["made_for_kids"])
        fb_pack.assert_not_awaited()
        self.assertIn("https://youtu.be/1", query.message.reply_text.return_value.edit_text.await_args.args[0])

    def test_facebook_option_sends_logo_and_meme_video_without_intro(self) -> None:
        token, processed = self._ready_token()
        query = self._query(f"pv:fb:{token}")

        with patch.object(post_video_bot, "apply_youtube_intro") as add_intro, \
                patch("core.social_uploader.publish_to_social") as pub, \
                patch.object(post_video_bot, "send_facebook_manual_pack", AsyncMock()) as fb_pack:
            async def go() -> None:
                await post_video_bot.handle_callback(query)
                await asyncio.gather(*list(post_video_bot._background_tasks))
            _run(go())

        add_intro.assert_not_called()
        pub.assert_not_called()
        fb_pack.assert_awaited_once()
        fb_status = fb_pack.await_args.args[3]
        self.assertEqual(fb_status["video_path"], str(processed))
        self.assertFalse(fb_status["outro"])
        self.assertIn("Cap FB", fb_status["caption"])

    def test_both_option_runs_youtube_with_intro_and_facebook_without_intro_concurrently(self) -> None:
        token, processed = self._ready_token()
        intro_video = self.downloads / "clip-sticker-meme-intro.mp4"
        intro_video.write_bytes(b"with-intro")
        query = self._query(f"pv:both:{token}")

        with patch.object(post_video_bot, "apply_youtube_intro", return_value=(intro_video, "intro")) as add_intro, \
                patch("core.social_uploader.publish_to_social",
                      return_value={"youtube": {"success": True, "url": "https://youtu.be/both"}}) as pub, \
                patch.object(post_video_bot, "send_facebook_manual_pack", AsyncMock()) as fb_pack:
            async def go() -> None:
                await post_video_bot.handle_callback(query)
                await asyncio.gather(*list(post_video_bot._background_tasks))
            _run(go())

        add_intro.assert_called_once_with(processed)
        self.assertEqual(pub.call_args.args[0], str(intro_video))
        fb_pack.assert_awaited_once()
        self.assertEqual(fb_pack.await_args.args[3]["video_path"], str(processed))
        report = self.mocks[4].call_args.args[0]
        self.assertEqual(sorted(report["statuses"]), ["facebook", "youtube"])
        text = query.message.reply_text.return_value.edit_text.await_args.args[0]
        self.assertIn("https://youtu.be/both", text)
        self.assertIn("Facebook", text)


if __name__ == "__main__":
    unittest.main()
