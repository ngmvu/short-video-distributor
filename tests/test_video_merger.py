from __future__ import annotations

import asyncio
import os
import subprocess
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

from core import video_merger as vm
from core.youtube.outro import _probe
from core.tele import approval_bot, import_bot, merge_bot


def _run(coro):
    return asyncio.run(coro)


def _buttons(markup) -> list[str]:
    return [button.callback_data for row in markup.inline_keyboard for button in row]


def _make_clip(path: Path, *, duration: float = 1.0, size: str = "160x280", with_audio: bool = True) -> Path:
    cmd = [
        "ffmpeg", "-v", "error", "-y",
        "-f", "lavfi", "-i", f"color=c=blue:s={size}:r=24:d={duration}",
    ]
    if with_audio:
        cmd += ["-f", "lavfi", "-i", f"sine=frequency=440:sample_rate=48000:duration={duration}"]
    cmd += ["-c:v", "libx264", "-preset", "ultrafast", "-pix_fmt", "yuv420p"]
    if with_audio:
        cmd += ["-c:a", "aac", "-shortest"]
    cmd.append(str(path))
    subprocess.run(cmd, check=True, capture_output=True)
    return path


class VideoMergerCoreTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def test_merge_videos_requires_at_least_two_clips(self) -> None:
        one = self.root / "only.mp4"
        one.write_bytes(b"x")
        with self.assertRaises(vm.MergeError):
            vm.merge_videos([one])

    def test_merge_videos_combines_mixed_size_and_silent_clip_at_1080p(self) -> None:
        clip1 = _make_clip(self.root / "c1.mp4", duration=1.0, size="160x280", with_audio=True)
        clip2 = _make_clip(self.root / "c2.mp4", duration=1.2, size="320x180", with_audio=False)
        dst = self.root / "merged.mp4"

        out = vm.merge_videos([clip1, clip2], dst=dst)

        self.assertEqual(out, dst)
        self.assertTrue(out.is_file())
        info = _probe(out)
        self.assertEqual((info["width"], info["height"]), (1080, 1920))
        self.assertTrue(info["has_audio"])
        self.assertGreaterEqual(info["duration"], 1.9)

    def test_merge_videos_with_crop_veo_keeps_exact_1080x1920_and_skips_noveo_clip(self) -> None:
        clip1 = _make_clip(self.root / "c1.mp4", duration=0.8, size="180x320", with_audio=True)
        clip2 = _make_clip(self.root / "c2-noveo.mp4", duration=0.8, size="180x320", with_audio=True)
        dst = self.root / "merged-noveo.mp4"

        out = vm.merge_videos([clip1, clip2], dst=dst, crop_veo=True, crop_pct=6.0)

        self.assertEqual(out, dst)
        info = _probe(out)
        self.assertEqual((info["width"], info["height"]), (1080, 1920))
        self.assertTrue(info["has_audio"])
        self.assertGreaterEqual(info["duration"], 1.4)

    def test_merge_videos_default_path_gets_noveo_suffix_when_crop_veo(self) -> None:
        clip1 = self.root / "c1.mp4"
        clip2 = self.root / "c2-noveo.mp4"
        clip1.write_bytes(b"a")
        clip2.write_bytes(b"b")
        captured: list[list[str]] = []

        def fake_run(cmd, **_kwargs):
            captured.append(cmd)
            Path(cmd[-1]).write_bytes(b"out")
            return MagicMock(returncode=0, stderr=b"")

        with (
            patch.object(vm, "DOWNLOADS_DIR", self.root),
            patch("core.youtube.outro._probe", return_value={"width": 720, "height": 1280, "fps": "24", "has_audio": True, "duration": 2.0}),
            patch.object(vm.subprocess, "run", side_effect=fake_run),
        ):
            out = vm.merge_videos([clip1, clip2], crop_veo=True, crop_pct=6.0)

        self.assertTrue(out.stem.endswith("-noveo"))
        fc = captured[0][captured[0].index("-filter_complex") + 1]
        # Clip 1 gets bottom crop + scale to 1080x1920; clip 2 (-noveo) is not cropped again
        self.assertIn("[0:v]crop=676:1202:22:0,scale=1080:1920:flags=lanczos", fc)
        self.assertIn("[1:v]scale=1080:1920:flags=lanczos", fc)
        self.assertNotIn("[1:v]crop=", fc)

    def test_apply_veo_crop_scales_720p_to_1080x1920(self) -> None:
        src = _make_clip(self.root / "clip.mp4", duration=0.6, size="180x320", with_audio=True)

        out = vm.apply_veo_crop(src, crop_pct=6.0)

        self.assertEqual(out.name, "clip-noveo.mp4")
        info = _probe(out)
        self.assertEqual((info["width"], info["height"]), (1080, 1920))

    def test_apply_antigravity_meme_uses_antigravity_and_inserts_meme(self) -> None:
        video = self.root / "merged.mp4"
        video.write_bytes(b"fake")
        meme_file = self.root / "m1.mp4"
        meme_file.write_bytes(b"meme")
        meme_entry = {"id": "m1", "name": "Cười sặc", "file": "m1.mp4", "duration": 2.0}
        out_path = self.root / "merged-meme.mp4"

        with (
            patch("core.meme_library.list_memes", return_value=[meme_entry]),
            patch("core.meme_library.meme_path", return_value=meme_file),
            patch("core.meme_library.pauses", return_value=[(4.0, 4.6)]),
            patch("core.meme_library.insert_meme", return_value=out_path) as insert_mock,
            patch("core.meme_library.mark_used") as mark_mock,
            patch("core.antigravity_bridge.is_bridge_configured", return_value=True),
            patch(
                "core.antigravity_bridge.find_funniest_moment_with_antigravity",
                return_value={"seconds": 4.2, "meme_id": "m1", "reason": "cú bẻ lái cực gắt", "source": "antigravity"},
            ) as ag_mock,
            patch("core.youtube.outro._probe", return_value={"duration": 10.0}),
        ):
            res_path, info = vm.apply_antigravity_meme(video)

        self.assertEqual(res_path, out_path)
        self.assertEqual(info["meme_id"], "m1")
        self.assertEqual(info["meme_name"], "Cười sặc")
        self.assertAlmostEqual(info["at"], 4.12, places=2)
        self.assertEqual(info["source"], "antigravity")
        ag_mock.assert_called_once()
        insert_mock.assert_called_once_with(video, meme_file, 4.12, dst=None)
        mark_mock.assert_called_once_with("m1")

    def test_apply_antigravity_meme_errors_when_no_memes(self) -> None:
        video = self.root / "merged.mp4"
        video.write_bytes(b"fake")
        with patch("core.meme_library.list_memes", return_value=[]):
            with self.assertRaises(vm.MergeError) as ctx:
                vm.apply_antigravity_meme(video)
        self.assertIn("Kho meme", str(ctx.exception))

    def test_apply_youtube_intro_uses_outro_by_default(self) -> None:
        video = self.root / "merged.mp4"
        video.write_bytes(b"fake")
        expected = self.root / "merged-outro.mp4"
        with (
            patch.dict(os.environ, {"YOUTUBE_INTRO_FILE": ""}),
            patch("core.youtube.outro.append_outro", return_value=expected) as append_mock,
        ):
            out, kind = vm.apply_youtube_intro(video)
        self.assertEqual(out, expected)
        self.assertEqual(kind, "outro")
        append_mock.assert_called_once_with(video, dst=None)

    def test_apply_youtube_intro_prepends_custom_intro_when_configured(self) -> None:
        video = self.root / "merged.mp4"
        video.write_bytes(b"fake")
        intro = self.root / "my_intro.mp4"
        intro.write_bytes(b"intro")
        expected = self.root / "merged-intro.mp4"
        with (
            patch.dict(os.environ, {"YOUTUBE_INTRO_FILE": str(intro)}),
            patch.object(vm, "merge_videos", return_value=expected) as merge_mock,
        ):
            out, kind = vm.apply_youtube_intro(video)
        self.assertEqual(out, expected)
        self.assertEqual(kind, "intro")
        merge_mock.assert_called_once_with([intro, video], dst=expected)

    def test_publish_schedule_add_outro_skips_already_outro_video(self) -> None:
        from core import publish_schedule as ps

        already = self.root / "merged_123-outro.mp4"
        already.write_bytes(b"x")
        with patch("core.youtube.outro.append_outro") as append_mock:
            out, has_outro = ps.add_outro(already, {"append_outro": True, "platform": "youtube"})
        self.assertEqual(out, already)
        self.assertTrue(has_outro)
        append_mock.assert_not_called()


class MergeBotTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        root = Path(self.tmp.name)
        self.storage = root / "storage"
        self.downloads = self.storage / "downloads"
        self.downloads.mkdir(parents=True)
        self.patches = [
            patch.object(merge_bot, "STORAGE_DIR", self.storage),
            patch.object(merge_bot, "DOWNLOADS_DIR", self.downloads),
            patch.object(merge_bot, "STATE_FILE", self.storage / "telegram_merges.json"),
            patch.object(merge_bot, "STAGING_DIR", self.storage / "merges"),
            patch.object(merge_bot, "send_video_file", AsyncMock()),
            patch.object(merge_bot, "video_duration", return_value=5.0),
            patch.object(import_bot, "STORAGE_DIR", self.storage),
            patch.object(import_bot, "DOWNLOADS_DIR", self.downloads),
            patch.object(import_bot, "STATE_FILE", self.storage / "telegram_imports.json"),
            patch.object(import_bot, "_auto_analyse"),
        ]
        for p in self.patches:
            p.start()
        merge_bot._sessions.clear()
        merge_bot._chat_locks.clear()
        merge_bot._busy.clear()

    def tearDown(self) -> None:
        for p in self.patches:
            p.stop()
        self.tmp.cleanup()

    def _message(self, chat_id: int = 7) -> SimpleNamespace:
        status = MagicMock(edit_text=AsyncMock())
        return SimpleNamespace(
            chat_id=chat_id,
            reply_text=AsyncMock(return_value=status),
            edit_text=AsyncMock(),
            status=status,
            get_bot=MagicMock(return_value="bot"),
        )

    def _query(self, data: str, message=None) -> MagicMock:
        query = MagicMock()
        query.data = data
        query.answer = AsyncMock()
        query.edit_message_reply_markup = AsyncMock()
        query.message = message or self._message()
        return query

    def test_menu_and_command_registered(self) -> None:
        self.assertIn("🎞 Ghép video", approval_bot.MENU_BUTTON_ACTIONS)
        self.assertEqual(approval_bot.MENU_BUTTON_ACTIONS["🎞 Ghép video"], "merge_videos")
        cmds = {c.command for c in approval_bot.TELEGRAM_BOT_COMMANDS}
        self.assertIn("ghep", cmds)

    def test_session_collects_videos_toggles_options_and_runs_merge(self) -> None:
        c1 = self.downloads / "a.mp4"
        c2 = self.downloads / "b.mp4"
        c1.write_bytes(b"aaa")
        c2.write_bytes(b"bbb")
        merged = self.downloads / "merged_out.mp4"
        merged.write_bytes(b"merged")

        msg = self._message()
        _run(merge_bot.start_mode(msg))
        self.assertTrue(merge_bot.is_waiting(7))

        self.assertTrue(_run(merge_bot.handle_text(msg, "a.mp4")))
        self.assertTrue(_run(merge_bot.handle_text(msg, "b.mp4")))
        self.assertEqual(len(merge_bot._sessions["7"]["clips"]), 2)

        # Toggle all three pre-merge options on, then back off to test post-merge buttons
        _run(merge_bot.handle_callback(self._query("merge:opt:veo")))
        _run(merge_bot.handle_callback(self._query("merge:opt:meme")))
        _run(merge_bot.handle_callback(self._query("merge:opt:yt")))
        self.assertTrue(merge_bot._sessions["7"]["crop_veo"])
        self.assertTrue(merge_bot._sessions["7"]["use_meme"])
        self.assertTrue(merge_bot._sessions["7"]["use_yt_intro"])
        _run(merge_bot.handle_callback(self._query("merge:opt:veo")))
        _run(merge_bot.handle_callback(self._query("merge:opt:meme")))
        _run(merge_bot.handle_callback(self._query("merge:opt:yt")))

        with patch.object(merge_bot, "merge_videos", return_value=merged) as merge_mock:
            _run(merge_bot._run_merge_job(msg, list(merge_bot._sessions["7"]["clips"]), use_meme=False, use_yt_intro=False))

        merge_mock.assert_called_once()
        send_call = merge_bot.send_video_file.call_args
        markup = send_call.args[4]
        cbs = _buttons(markup)
        self.assertTrue(any(c.startswith("merge:veo:") for c in cbs))
        self.assertTrue(any(c.startswith("merge:meme:") for c in cbs))
        self.assertTrue(any(c.startswith("merge:yt:") for c in cbs))
        self.assertTrue(any(c.startswith("merge:imp:") for c in cbs))

    def test_merge_with_auto_veo_meme_and_yt_intro_runs_full_pipeline(self) -> None:
        c1 = self.downloads / "a.mp4"
        c2 = self.downloads / "b.mp4"
        c1.write_bytes(b"aaa")
        c2.write_bytes(b"bbb")
        merged = self.downloads / "merged_out-noveo.mp4"
        memed = self.downloads / "merged_out-noveo-meme.mp4"
        final = self.downloads / "merged_out-noveo-meme-outro.mp4"
        for f in (merged, memed, final):
            f.write_bytes(b"vid")

        msg = self._message()
        clips = [{"path": str(c1), "name": "a.mp4", "staged": False}, {"path": str(c2), "name": "b.mp4", "staged": False}]
        meme_info = {"meme_id": "m1", "meme_name": "Cười té ghế", "at": 6.5, "reason": "đoạn chốt hài"}

        with (
            patch.object(merge_bot, "merge_videos", return_value=merged) as merge_mock,
            patch.object(merge_bot, "apply_antigravity_meme", return_value=(memed, meme_info)) as meme_mock,
            patch.object(merge_bot, "apply_youtube_intro", return_value=(final, "outro")) as yt_mock,
        ):
            _run(merge_bot._run_merge_job(msg, clips, crop_veo=True, use_meme=True, use_yt_intro=True))

        merge_mock.assert_called_once_with([c1, c2], crop_veo=True)
        meme_mock.assert_called_once_with(merged)
        yt_mock.assert_called_once_with(memed)
        send_call = merge_bot.send_video_file.call_args
        self.assertEqual(send_call.args[0], final)
        cbs = _buttons(send_call.args[4])
        # Already applied all three → only import & new merge remain
        self.assertFalse(any(c.startswith("merge:veo:") for c in cbs))
        self.assertFalse(any(c.startswith("merge:meme:") for c in cbs))
        self.assertFalse(any(c.startswith("merge:yt:") for c in cbs))
        self.assertTrue(any(c.startswith("merge:imp:") for c in cbs))

    def test_post_merge_veo_meme_and_yt_buttons(self) -> None:
        merged = self.downloads / "merged_out.mp4"
        cropped = self.downloads / "merged_out-noveo.mp4"
        memed = self.downloads / "merged_out-noveo-meme.mp4"
        yt_done = self.downloads / "merged_out-noveo-meme-outro.mp4"
        for f in (merged, cropped, memed, yt_done):
            f.write_bytes(b"vid")

        token = merge_bot.register_result(merged)
        msg = self._message()
        meme_info = {"meme_id": "m1", "meme_name": "Ồ wow", "at": 3.2, "reason": "cao trào"}

        with patch.object(merge_bot, "apply_veo_crop", return_value=cropped) as veo_mock:
            _run(merge_bot._run_post_veo_job(msg, token))

        veo_mock.assert_called_once_with(merged)
        send_call0 = merge_bot.send_video_file.call_args
        self.assertEqual(send_call0.args[0], cropped)
        cbs0 = _buttons(send_call0.args[4])
        self.assertFalse(any(c.startswith("merge:veo:") for c in cbs0))
        meme_cb = next(c for c in cbs0 if c.startswith("merge:meme:"))
        veo_token = meme_cb.split(":")[2]

        with patch.object(merge_bot, "apply_antigravity_meme", return_value=(memed, meme_info)):
            _run(merge_bot._run_post_meme_job(msg, veo_token))

        send_call = merge_bot.send_video_file.call_args
        self.assertEqual(send_call.args[0], memed)
        cbs = _buttons(send_call.args[4])
        self.assertFalse(any(c.startswith("merge:veo:") for c in cbs))
        yt_cb = next(c for c in cbs if c.startswith("merge:yt:"))
        new_token = yt_cb.split(":")[2]

        with patch.object(merge_bot, "apply_youtube_intro", return_value=(yt_done, "outro")):
            _run(merge_bot._run_post_yt_job(msg, new_token))

        send_call2 = merge_bot.send_video_file.call_args
        self.assertEqual(send_call2.args[0], yt_done)

    def test_post_merge_import_handoff_disables_duplicate_veo_crop(self) -> None:
        merged = self.downloads / "merged_out-noveo.mp4"
        merged.write_bytes(b"vid")
        token = merge_bot.register_result(merged, has_veo_crop=True)
        query = self._query(f"merge:imp:{token}")

        _run(merge_bot.handle_callback(query))

        query.message.reply_text.assert_awaited_once()
        import_bot._auto_analyse.assert_called_once()
        imp_entries = list(import_bot._load().values())
        self.assertEqual(len(imp_entries), 1)
        self.assertFalse(imp_entries[0]["crop_veo"])


if __name__ == "__main__":
    unittest.main()
