from __future__ import annotations

import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import MagicMock, patch

from core import publish_schedule as ps
from core import upload_captions as uc

SEGMENTS = [
    {"start": 0.5, "end": 2.0, "text": "Chú ơi"},
    {"start": 2.1, "end": 4.8, "text": " cho con mượn xe "},
    {"start": 5.0, "end": 5.2, "text": "  "},
]
AG_JSON = {
    "title": "Khỉ mượn xe",
    "summary": "Khỉ xin mượn xe chú",
    "hook_at": 4.9,
    "hook_reason": "câu xin xe",
    "social_posts": {
        "youtube": {"title": "Khỉ mượn xe", "caption": "Cap YT", "hashtags": "#Shorts #haihuoc"},
        "tiktok": {"title": "Khỉ", "caption": "Cap TT", "hashtags": "#xuhuong"},
        "facebook": {"title": "FB", "caption": "Cap FB", "hashtags": "#reelsfb"},
        "facebook_page": {"title": "Page", "caption": "Cap Page", "hashtags": "#reelsfb"},
    },
}


class UploadCaptionTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.video = self.root / "clip.mp4"
        self.video.write_bytes(b"video")
        self.patches = [
            patch.object(ps, "CONFIG_FILE", self.root / "publish_schedule.json"),
            patch.dict(os.environ, {"FB_PAGE_NAME": "", "FB_PERSONAL_NAME": ""}),
        ]
        for p in self.patches:
            p.start()

    def tearDown(self) -> None:
        for p in self.patches:
            p.stop()
        self.tmp.cleanup()

    def test_transcript_text_keeps_seconds_for_the_hook(self) -> None:
        text = uc.transcript_text(SEGMENTS)
        self.assertEqual(text.splitlines(), [
            "[00:00 | 0.5s–2.0s] Chú ơi",
            "[00:02 | 2.1s–4.8s] cho con mượn xe",
        ])
        self.assertTrue(uc.transcript_text(SEGMENTS * 500, limit=100).endswith("…"))

    def test_transcribe_video_extracts_voice_then_whisper(self) -> None:
        voice = self.root / "voice.wav"
        voice.write_bytes(b"wav")

        def fake_transcribe(model, media, url, size, language, out_dir):
            out = self.root / "t.json"
            out.write_text(json.dumps({"language": "vi", "duration_seconds": 6.0, "segments": SEGMENTS}),
                           encoding="utf-8")
            return out

        with patch.object(uc, "extract_voice", return_value=voice) as extract, \
                patch("core.link_transcriber.get_whisper_model", return_value=MagicMock()), \
                patch("core.link_transcriber.release_whisper_models") as release, \
                patch("core.transcription.transcribe_media", side_effect=fake_transcribe) as whisper:
            result = uc.transcribe_video(self.video)
        extract.assert_called_once_with(self.video)
        self.assertEqual(whisper.call_args.args[1], voice)  # Whisper reads the voice-only WAV
        self.assertFalse(voice.exists())  # temp WAV removed
        release.assert_called_once()
        self.assertEqual((result["language"], result["duration"]), ("vi", 6.0))
        self.assertEqual(result["text"], "Chú ơi cho con mượn xe")

    def test_normalize_keeps_four_targets_and_hook(self) -> None:
        result = uc.normalize_caption_output([AG_JSON])
        self.assertEqual(result["title"], "Khỉ mượn xe")
        self.assertEqual(result["hook_at"], 4.9)
        self.assertEqual(set(result["social_posts"]), {"youtube", "tiktok", "facebook", "facebook_page"})
        self.assertEqual(result["social_posts"]["facebook_page"]["caption"], "Cap Page")
        bad_hook = uc.normalize_caption_output({**AG_JSON, "hook_at": "giữa video"})
        self.assertIsNone(bad_hook["hook_at"])
        with self.assertRaises(ValueError):
            uc.normalize_caption_output({"title": "x"})

    def test_prompt_has_transcript_targets_and_output_file(self) -> None:
        out = self.root / "out.json"
        prompt = uc.build_caption_prompt(self.video, {"segments": SEGMENTS, "duration": 6.0}, out, "Tạm")
        for part in ("cho con mượn xe", str(out), '"facebook_page"', "#reelsfb", "hook_at", "KHÔNG chạy lệnh terminal"):
            self.assertIn(part, prompt)

    def test_antigravity_writes_json_and_we_read_it(self) -> None:
        from core import antigravity_bridge as ag

        out = self.root / "ag_out.json"

        def create(**kwargs):
            out.write_text("```json\n" + json.dumps(AG_JSON) + "\n```", encoding="utf-8")
            return "conv1"

        with patch.object(ag, "is_bridge_configured", return_value=True), \
                patch.object(ag, "_post_create_conversation", side_effect=create) as post, \
                patch.object(uc, "output_file_for", return_value=out), \
                patch.object(uc.time, "sleep"):
            result = uc.captions_with_antigravity(self.video, {"segments": SEGMENTS}, "Tạm")
        self.assertEqual(result["social_posts"]["tiktok"]["caption"], "Cap TT")
        self.assertIn(str(out), post.call_args.kwargs["prompt_text"])
        self.assertFalse(out.exists())

        with patch.object(ag, "is_bridge_configured", return_value=False):
            with self.assertRaises(uc.UploadCaptionError):
                uc.captions_with_antigravity(self.video, {"segments": []})

    def test_publish_item_keeps_the_video_as_is(self) -> None:
        entry = {"video": "clip.mp4", "title": "Khỉ", "social_posts": AG_JSON["social_posts"], "hook_at": 4.9}
        item = uc.publish_item("imp_x", entry, ["youtube", "facebook_page"])
        schedule = item["schedule"]
        self.assertTrue(schedule["keep_video"] and schedule["now"])
        self.assertEqual(schedule["meme"], "off")
        # subscribe outro follows 🗓 Lịch đăng like a 🔍 Quét video: YouTube on, FB off by default
        self.assertEqual(schedule["outro"], {"youtube": True, "facebook": False})
        self.assertTrue(schedule["append_outro"])
        self.assertEqual(schedule["hook_at"], 4.9)
        self.assertEqual(ps.schedule_targets(schedule), ["youtube", "facebook_page"])
        self.assertEqual(item["idea"]["social_posts"]["facebook_page"]["caption"], "Cap Page")

    def test_publish_scheduled_skips_logo_and_meme_for_your_video(self) -> None:
        from core import scheduled_posts

        entry = {"video": "clip.mp4", "title": "Khỉ", "social_posts": AG_JSON["social_posts"]}
        item = uc.publish_item("imp_x", entry, ["youtube", "tiktok"])
        outro = self.root / "clip-outro.mp4"
        with patch.object(ps, "prepare_video", side_effect=AssertionError("no logo step")), \
                patch("core.youtube.outro.append_outro", return_value=outro) as add_outro, \
                patch.object(ps, "add_meme", side_effect=AssertionError("no meme")), \
                patch("core.social_uploader.publish_to_social",
                      return_value={"youtube": {"success": True, "url": "u"}}) as upload, \
                patch.object(scheduled_posts, "run_job", return_value={"success": True}) as run_job:
            status = ps.publish_scheduled(item, self.video)
        add_outro.assert_called_once_with(self.video)
        self.assertEqual(upload.call_args.args[0], str(outro))  # YouTube gets the subscribe outro
        self.assertTrue(status["outro"])
        self.assertIsNone(upload.call_args.kwargs["platform_configs"]["youtube"]["publish_at"])  # public now
        self.assertEqual(run_job.call_args.args[0]["video_path"], str(self.video))
        self.assertEqual(run_job.call_args.args[0]["caption"], "Cap TT")
        self.assertTrue(status["success"] and status["tiktok"]["success"])

    def test_page_hook_comes_from_the_transcript_pick(self) -> None:
        from core import meme_library

        entry = {"video": "clip.mp4", "title": "Khỉ", "social_posts": AG_JSON["social_posts"], "hook_at": 4.9}
        item = uc.publish_item("imp_x", entry, ["facebook_page"])
        hooked = self.root / "clip-hook.mp4"
        with patch.object(meme_library, "pauses", return_value=[(5.0, 5.6)]), \
                patch.object(meme_library, "funniest_moment", side_effect=AssertionError("no AI call")), \
                patch.object(meme_library, "hook_first", return_value=(hooked, 1.0, 5.12)) as hook_first:
            job = ps.build_post_job("facebook_page", item, {"facebook": (self.video, False)}, None, self.video)
        self.assertAlmostEqual(hook_first.call_args.args[1], 5.12)  # snapped to the pause after the line
        self.assertEqual(job["video_path"], str(hooked))
        self.assertEqual(job["hook"]["reason"], "đoạn hay nhất theo lời thoại")  # no reason given
        self.assertIn("Cap Page", job["full_caption"])


if __name__ == "__main__":
    unittest.main()
