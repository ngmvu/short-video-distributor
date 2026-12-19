from __future__ import annotations

import base64
import os
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from core.gemini import omni_video as ov

VIDEO_BYTES = b"\x00\x00\x00\x18ftypmp42" + b"v" * 4096


class FakeAPIError(Exception):
    def __init__(self, message: str, status_code: int) -> None:
        super().__init__(message)
        self.status_code = status_code


def _reply(data: bytes = VIDEO_BYTES, shape: str = "outputs") -> SimpleNamespace:
    video = {"type": "video", "data": base64.b64encode(data).decode(), "mime_type": "video/mp4"}
    if shape == "steps":  # newer SDK: interaction.steps[].content[]
        body = {"status": "completed", "steps": [{"type": "model_output", "content": [video]}]}
    else:
        body = {"status": "completed", "outputs": [video]}
    return SimpleNamespace(model_dump=lambda: body, status="completed", id="int-1")


class FakeClient:
    """client.interactions.create(...) answers from `script[key]` (an exception or a reply)."""

    def __init__(self, key: str, script: dict, calls: list) -> None:
        self.key, self.script, self.calls = key, script, calls
        self.interactions = SimpleNamespace(create=self._create, get=lambda _id, **_kw: _reply())

    def _create(self, **kwargs):
        self.calls.append((self.key, kwargs))
        answer = self.script[self.key]
        if isinstance(answer, list):
            answer = answer.pop(0)
        if isinstance(answer, Exception):
            raise answer
        return answer


class OmniVideoTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp())
        env = {k: v for k, v in os.environ.items() if not k.startswith("GEMINI_API_KEY")}
        env.update(GEMINI_API_KEY1="k1", GEMINI_API_KEY2="k2", GEMINI_API_KEY10="k10")
        self.patches = [
            patch.dict(os.environ, env, clear=True),
            patch.object(ov, "get_runtime_pref", side_effect=lambda name, default="": default),
        ]
        for p in self.patches:
            p.start()
        ov._dead_keys.clear()
        ov._exhausted_keys.clear()
        ov._speech_config_rejected = False

    def tearDown(self) -> None:
        for p in self.patches:
            p.stop()

    def _factory(self, script: dict):
        calls: list = []
        return (lambda key, _timeout: FakeClient(key, script, calls)), calls

    def test_keys_are_numbered_in_order(self) -> None:
        os.environ["GEMINI_API_KEY"] = "main"
        self.assertEqual(ov.api_keys(), ["main", "k1", "k2", "k10"])

    def test_fixed_characters_ship_with_image_and_voice(self) -> None:
        characters = ov.load_characters()
        self.assertEqual(sorted(characters), ["@khi", "@nguoi"])
        self.assertEqual(characters["@khi"].voice, "Fenrir")
        self.assertTrue(characters["@khi"].image.is_file() and characters["@nguoi"].image.is_file())
        self.assertIn("half-face motorcycle helmet", characters["@nguoi"].description)

    def test_out_of_quota_key_is_skipped_and_next_key_makes_the_clip(self) -> None:
        factory, calls = self._factory({
            "k1": FakeAPIError("429 RESOURCE_EXHAUSTED quota", 429),
            "k2": _reply(shape="steps"),
        })
        out = self.tmp / "x-scene1.mp4"
        path, number = ov.generate_clip("@khi nói: \"Chào chú\"", ["@nguoi", "@khi"], out, factory)
        self.assertEqual((path, number), (out, 2))
        self.assertEqual(out.read_bytes(), VIDEO_BYTES)
        self.assertIn("k1", ov._exhausted_keys)
        kwargs = calls[-1][1]
        self.assertEqual(kwargs["model"], ov.DEFAULT_MODEL)
        self.assertEqual((kwargs["api_version"], kwargs["background"]), ("v1beta", True))
        self.assertEqual(kwargs["response_modalities"], ["video"])
        self.assertEqual(kwargs["response_format"], {"type": "video", "duration": "10s", "aspect_ratio": "9:16",
                                                     "delivery": "inline", "resolution": "720p"})
        images = [part for part in kwargs["input"] if part["type"] == "image"]
        self.assertEqual(len(images), 2)  # both fixed characters attached
        prompt = kwargs["input"][0]["text"]
        self.assertIn("Image 1 = @nguoi", prompt)
        self.assertIn("Image 2 = @khi", prompt)
        self.assertIn("Voice: Fenrir", prompt)
        self.assertEqual(kwargs["generation_config"]["speech_config"],
                         [{"speaker": "@khi", "voice": "Fenrir", "language": "vi-VN"}])
        # the exhausted key is not tried again on the next clip
        ov.generate_clip("@khi", ["@khi"], self.tmp / "x-scene2.mp4", factory)
        self.assertEqual(calls[-1][0], "k2")
        self.assertEqual(len([p for p in calls[-1][1]["input"] if p["type"] == "image"]), 1)

    def test_background_interaction_is_polled_until_the_video_is_ready(self) -> None:
        pending = SimpleNamespace(model_dump=lambda: {"status": "in_progress"}, status="in_progress", id="int-9")
        factory, _ = self._factory({"k1": pending})
        with patch.object(ov, "_POLL_SECONDS", 0):
            path, number = ov.generate_clip("@khi", ["@khi"], self.tmp / "p.mp4", factory)
        self.assertEqual((number, path.read_bytes()), (1, VIDEO_BYTES))

    def test_429_retry_after_keeps_the_key_aside_that_long(self) -> None:
        error = FakeAPIError("429 Too Many Requests", 429)
        error.response = SimpleNamespace(headers={"retry-after": "8424"})
        factory, _ = self._factory({"k1": error, "k2": _reply()})
        ov.generate_clip("@khi", ["@khi"], self.tmp / "r.mp4", factory)
        self.assertGreater(ov._exhausted_keys["k1"] - ov.time.monotonic(), 8000)

    def test_client_has_sdk_retries_off(self) -> None:
        with patch("google.genai.Client") as client:
            ov._make_client("k", 600)
        options = client.call_args.kwargs["http_options"]
        self.assertEqual(options["retry_options"], {"attempts": 1})

    def test_speech_config_rejected_is_retried_without_it(self) -> None:
        factory, calls = self._factory({"k1": [FakeAPIError("400 unknown field speech_config", 400), _reply()]})
        ov.generate_clip("@khi", ["@khi"], self.tmp / "a.mp4", factory)
        self.assertIn("speech_config", calls[0][1]["generation_config"])
        self.assertNotIn("speech_config", calls[1][1]["generation_config"])
        self.assertTrue(ov._speech_config_rejected)

    def test_every_key_failing_raises_with_each_reason(self) -> None:
        factory, _ = self._factory({
            "k1": FakeAPIError("429 quota", 429),
            "k2": FakeAPIError("API key not valid", 400),
            "k10": FakeAPIError("429 quota", 429),
        })
        with self.assertRaises(ov.OmniVideoError) as caught:
            ov.generate_clip("@khi", ["@khi"], self.tmp / "a.mp4", factory)
        self.assertEqual(caught.exception.kind, "credit")
        self.assertIn("key #2", str(caught.exception))
        self.assertIn("k2", ov._dead_keys)
        with self.assertRaises(ov.OmniVideoError):  # nothing left to try
            ov.generate_clip("@khi", ["@khi"], self.tmp / "a.mp4", factory)

    def test_reply_without_video_tries_the_next_key(self) -> None:
        empty = SimpleNamespace(model_dump=lambda: {"status": "completed", "outputs": [
            {"type": "text", "text": "blocked by safety"}]}, status="completed", id="x")
        factory, _ = self._factory({"k1": empty, "k2": _reply()})
        _, number = ov.generate_clip("@khi", ["@khi"], self.tmp / "a.mp4", factory)
        self.assertEqual(number, 2)

    def test_scene_clips_stop_at_the_first_scene_the_api_cannot_make(self) -> None:
        factory, _ = self._factory({
            "k1": [_reply(), FakeAPIError("429 quota", 429)],
            "k2": FakeAPIError("429 quota", 429),
            "k10": FakeAPIError("429 quota", 429),
        })
        jobs = [(1, "scene one @khi", ["@khi"]), (2, "scene two", []), (3, "scene three", [])]
        done, run = ov.generate_scene_clips(jobs, "vid", self.tmp, factory)
        self.assertEqual(list(done), [1])
        self.assertEqual(done[1], self.tmp / "vid-scene1.mp4")
        self.assertEqual((run["profile"], run["requested"], run["done"], run["kind"]),
                         (ov.API_RUN_PROFILE, [1, 2, 3], [1], "credit"))

    def test_engine_flow_turns_the_api_off(self) -> None:
        self.assertTrue(ov.is_enabled())
        with patch.object(ov, "get_runtime_pref", side_effect=lambda n, d="": "flow" if n == "VIDEO_ENGINE" else d):
            self.assertFalse(ov.is_enabled())

    def test_scene_clips_record_account_label_and_notifier_displays_it(self) -> None:
        from core.tele.notifier import format_account_report, made_by_text

        os.environ["GEMINI_API_KEY1"] = "AIzaSyAAAA1111"
        os.environ["GEMINI_API_KEY1_EMAIL"] = "studio1@gmail.com"
        os.environ["GEMINI_API_KEY2"] = "AIzaSyBBBB2222"
        factory, _ = self._factory({
            "AIzaSyAAAA1111": [_reply(), FakeAPIError("429 quota", 429)],
            "AIzaSyBBBB2222": _reply(),
        })
        jobs = [(1, "cảnh 1 @khi", ["@khi"]), (2, "cảnh 2 @khi", ["@khi"])]
        done, run = ov.generate_scene_clips(jobs, "vid", self.tmp, factory)
        self.assertEqual(sorted(done), [1, 2])
        self.assertEqual(
            run["key_scenes"],
            {"studio1@gmail.com (GEMINI_API_KEY1)": [1], "GEMINI_API_KEY2 (…2222)": [2]},
        )
        made = made_by_text([run])
        self.assertIn("studio1@gmail.com (GEMINI_API_KEY1)", made)
        self.assertIn("(cảnh 1)", made)
        self.assertIn("GEMINI_API_KEY2 (…2222)", made)
        self.assertIn("(cảnh 2)", made)
        report = format_account_report("Khỉ tập gym", [run])
        self.assertIn("studio1@gmail.com (GEMINI_API_KEY1)", report)
        self.assertIn("GEMINI_API_KEY2 (…2222)", report)

    def test_primary_key_preference_reorders_keys_and_telegram_flow_menu_controls_api(self) -> None:
        import asyncio
        from unittest.mock import AsyncMock, MagicMock

        from core import config as app_config
        from core.tele import flow_settings_bot as fsb

        os.environ["GEMINI_API_KEY1"] = "AIzaSyAAAA1111"
        os.environ["GEMINI_API_KEY2"] = "AIzaSyBBBB2222"
        prefs_file = self.tmp / "runtime_prefs.json"

        with patch.object(app_config, "RUNTIME_PREFS_FILE", prefs_file), \
                patch.object(ov, "get_runtime_pref", side_effect=app_config.get_runtime_pref):
            # Menu displays Gemini API settings and configured keys
            text = fsb.menu_text()
            self.assertIn("Nguồn tạo video", text)
            self.assertIn("GEMINI_API_KEY1 (…1111)", text)
            self.assertIn("GEMINI_API_KEY2 (…2222)", text)

            # Selecting GEMINI_API_KEY2 as primary key via Telegram callback
            query = MagicMock(
                data="flowcfg:apikey:GEMINI_API_KEY2",
                answer=AsyncMock(),
                edit_message_text=AsyncMock(),
            )
            asyncio.run(fsb.handle_callback(query))
            self.assertEqual(ov.api_key_entries()[0].env_name, "GEMINI_API_KEY2")

            # Switching VIDEO_ENGINE to "flow" via Telegram callback
            query2 = MagicMock(
                data="flowcfg:set:VIDEO_ENGINE:1",
                answer=AsyncMock(),
                edit_message_text=AsyncMock(),
            )
            asyncio.run(fsb.handle_callback(query2))
            self.assertEqual(ov.engine(), ov.ENGINE_FLOW)
            self.assertFalse(ov.is_enabled())

            # Resetting exhausted/dead key states via Telegram callback
            ov._dead_keys.add("AIzaSyAAAA1111")
            query3 = MagicMock(
                data="flowcfg:apireset",
                answer=AsyncMock(),
                edit_message_text=AsyncMock(),
            )
            asyncio.run(fsb.handle_callback(query3))
            self.assertEqual(ov._dead_keys, set())


class ApiSceneJobsTests(unittest.TestCase):
    def test_scene_prompts_and_tags_match_what_flow_gets(self) -> None:
        from core import flow_runner as fr

        idea = {"title": "T", "scenes": [
            {"prompt": "Khỉ chào", "first_frame": "@khi", "dialogue": "Chào chú"},
            {"prompt": "Chú cười", "first_frame": "@nguoi + @khi"},
        ]}
        jobs = fr.api_scene_jobs(idea)
        self.assertEqual([(n, tags) for n, _, tags in jobs], [(1, ["@khi"]), (2, ["@nguoi", "@khi"])])
        self.assertEqual(jobs[0][1], fr._scene_video_prompt(idea, idea["scenes"][0]))

    def test_agent_idea_is_split_into_parts(self) -> None:
        from core import flow_runner as fr

        idea = {"title": "A", "agent_prompt": "Khỉ sửa xe cho chú", "character_1": {"ingredient": "@khi"},
                "scenes": [{"prompt": "", "first_frame": "@nguoi + @khi"} for _ in range(2)]}
        jobs = fr.api_scene_jobs(idea)
        self.assertEqual(len(jobs), 2)
        self.assertIn("part 2 of 2", jobs[1][1])
        self.assertTrue(jobs[1][1].endswith("Khỉ sửa xe cho chú"))


if __name__ == "__main__":
    unittest.main()
