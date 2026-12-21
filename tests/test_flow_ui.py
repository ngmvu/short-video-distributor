import re
import unittest
from unittest.mock import patch

from core import flow_ui
from core.gemini import idea_generator


class FlowUiTests(unittest.TestCase):
    def _settings(self, duration: str) -> flow_ui.FlowSettings:
        return flow_ui.FlowSettings(
            mode="scene", input_mode="ingredients", aspect_ratio="9:16",
            video_model="Omni 1.1 Flash", resolution="720p", duration=duration,
            output_count="1", download_quality="1080", attach_voice=True,
        )

    def test_fixed_duration(self) -> None:
        self.assertEqual(flow_ui.pick_duration_seconds(self._settings("10"), 3), 10)

    def test_auto_duration_picks_shortest_fit(self) -> None:
        self.assertEqual(flow_ui.pick_duration_seconds(self._settings("auto"), 5), 5)
        self.assertEqual(flow_ui.pick_duration_seconds(self._settings("auto"), 2), 3)
        self.assertEqual(flow_ui.pick_duration_seconds(self._settings("auto"), 30), 10)

    def test_prompt_duration_wins_over_setting(self) -> None:
        scene = {"duration": "auto", "prompt": "Medium two-shot, no cuts, duration 8 seconds. SET: shop"}
        requested = flow_ui.requested_duration_seconds(scene)
        self.assertEqual(requested, 8)
        self.assertEqual(flow_ui.pick_duration_seconds(self._settings("10"), 3, requested), 8)

    def test_prompt_duration_snaps_up_to_flow_options(self) -> None:
        # new UI: "Độ dài" slider 3..10 s in 1 s steps
        for text, expected in (("a 7-second clip", 7), ("duration 15 seconds", 10), ("thời lượng 4 giây", 4)):
            requested = flow_ui.requested_duration_seconds({"prompt": text})
            self.assertEqual(flow_ui.pick_duration_seconds(self._settings("auto"), 6, requested), expected)

    def test_finish_timing_is_not_a_duration(self) -> None:
        scene = {"prompt": "starts speaking immediately at 0s and finishes before 10s, last 2 seconds silent"}
        self.assertIsNone(flow_ui.requested_duration_seconds(scene))

    def test_quality_menu_regex_matches_vietnamese_labels(self) -> None:
        self.assertTrue(flow_ui.quality_menu_regex("1080").search("1080p Đã tăng độ phân giải"))
        self.assertTrue(flow_ui.quality_menu_regex("720").search("720p Kích thước gốc"))
        self.assertFalse(flow_ui.quality_menu_regex("1080").search("720p Kích thước gốc"))

    def test_old_radio_ui_snaps_to_even_lengths(self) -> None:
        self.assertEqual([flow_ui._snap_to_even(n) for n in (3, 5, 7, 9, 12)], [4, 6, 8, 10, 10])

    def test_parse_seconds_from_slider_label(self) -> None:
        self.assertEqual(flow_ui.parse_seconds("Độ dài\n10 giây"), 10)
        self.assertEqual(flow_ui.parse_seconds("Duration 6s"), 6)
        self.assertEqual(flow_ui.parse_seconds("Duration 8 seconds"), 8)
        self.assertIsNone(flow_ui.parse_seconds("360p info 720p x1 9:16"))

    def test_pick_model_falls_back_when_flow_drops_one(self) -> None:
        menu = ["Omni 1.2 Flash", "Veo 3.1 - Lite"]
        self.assertEqual(flow_ui.pick_model("Omni 1.2 Flash", menu), "Omni 1.2 Flash")
        self.assertEqual(flow_ui.pick_model("omni 1.2 flash", menu), "Omni 1.2 Flash")
        self.assertEqual(flow_ui.pick_model("Omni 1.1 Flash", menu), "Omni 1.2 Flash")  # same family
        self.assertEqual(flow_ui.pick_model("Veo 3.1 - Fast", menu), "Veo 3.1 - Lite")
        self.assertEqual(flow_ui.pick_model("Kling 2", menu), "Omni 1.2 Flash")  # unknown -> first
        self.assertIsNone(flow_ui.pick_model("Omni 1.2 Flash", []))
        self.assertEqual(flow_ui._model_text("Omni 1.2 Flash arrow_drop_down"), "Omni 1.2 Flash")
        self.assertEqual(flow_ui._model_text("Veo 3.1 - Lite\ncheck"), "Veo 3.1 - Lite")

    def test_default_model_is_offered_by_flow(self) -> None:
        self.assertEqual(flow_ui.FLOW_SETTING_DEFAULTS["FLOW_VIDEO_MODEL"], "Omni 1.2 Flash")
        self.assertNotIn("Omni 1.1 Flash", flow_ui.FLOW_SETTING_CHOICES["FLOW_VIDEO_MODEL"])
        self.assertEqual(flow_ui.DURATION_OPTIONS, tuple(range(3, 11)))

    def test_duration_regex_matches_both_languages(self) -> None:
        pattern = re.compile(flow_ui._duration_regex(10), re.IGNORECASE)
        self.assertTrue(pattern.search("10 giây"))
        self.assertTrue(pattern.search("10s"))
        self.assertFalse(pattern.search("4 giây"))


class FlowCreditsTests(unittest.TestCase):
    def test_parse_credits_vietnamese_and_english(self) -> None:
        menu = "Nguyễn Minh Vũ\nChuyển đổi tài khoản\nmovie_filter_auto\n491 tín dụng Google Flow\nĐặt lại lúc 01:27"
        self.assertEqual(flow_ui.parse_credits(menu), 491)
        self.assertEqual(flow_ui.parse_credits("1,250 Google Flow credits"), 1250)
        self.assertEqual(flow_ui.parse_credits("12 credits remaining"), 12)
        self.assertIsNone(flow_ui.parse_credits("Đặt lại lúc 01:27 vào 7 thg 12"))

    def test_parse_reset_time_from_account_menu(self) -> None:
        from datetime import datetime

        now = datetime(2026, 11, 15, 10, 0).timestamp()
        menu = "Nguyễn Minh Vũ\n1 tín dụng Google Flow\nĐặt lại lúc 01:27 vào 7 thg 12\nNâng cấp"
        info = flow_ui.parse_account_menu(menu, now)
        self.assertEqual(info.credits, 1)
        self.assertEqual(info.reset_at, int(datetime(2026, 12, 7, 1, 27).timestamp()))
        self.assertEqual(info.reset_text, "Đặt lại lúc 01:27 vào 7 thg 12")
        # a date already passed this year means next year
        reset_at, _ = flow_ui.parse_reset("Đặt lại lúc 08:00 vào 3 thg 1", now)
        self.assertEqual(reset_at, int(datetime(2027, 1, 3, 8, 0).timestamp()))
        reset_at, _ = flow_ui.parse_reset("Resets at 1:27 PM on Dec 7", now)
        self.assertEqual(reset_at, int(datetime(2026, 12, 7, 13, 27).timestamp()))
        self.assertEqual(flow_ui.parse_reset("491 tín dụng Google Flow", now), (None, ""))

    def test_parse_daily_refresh_from_new_account_panel(self) -> None:
        from datetime import datetime

        # Text of the new (Nov 2026) account panel, as read from the live page.
        panel = (
            "close\nHương Nguyễn Thị Thu\nChuyển đổi tài khoản\nmovie_filter_auto\n"
            "50 tín dụng Google Flow\nSố tín dụng được làm mới hằng ngày vào lúc 17:54\nNâng cấp\n"
            "Hình mờ có thể nhìn thấy"
        )
        before = datetime(2026, 11, 20, 10, 0).timestamp()
        info = flow_ui.parse_account_menu(panel, before)
        self.assertEqual(info.credits, 50)
        self.assertEqual(info.reset_at, int(datetime(2026, 11, 20, 17, 54).timestamp()))
        self.assertEqual(info.reset_text, "Số tín dụng được làm mới hằng ngày vào lúc 17:54")
        after = datetime(2026, 11, 20, 18, 0).timestamp()  # already refreshed today -> tomorrow
        self.assertEqual(
            flow_ui.parse_account_menu(panel, after).reset_at,
            int(datetime(2026, 11, 21, 17, 54).timestamp()),
        )
        reset_at, _ = flow_ui.parse_reset("Credits refresh daily at 5:54 PM", before)
        self.assertEqual(reset_at, int(datetime(2026, 11, 20, 17, 54).timestamp()))

    def test_profile_tiers_put_free_daily_accounts_first(self) -> None:
        now = 1_000_000.0
        daily = {"credits": 50, "reset_at": now + 3600, "reset_text": "Số tín dụng được làm mới hằng ngày vào lúc 17:54"}
        paid = {"credits": 845, "reset_at": now + 86400 * 20, "reset_text": "Resets Dec 19 at 10:22 AM"}
        empty_paid = {"credits": 6, "reset_at": now + 86400 * 10, "reset_text": "Resets Dec 5 at 4:12 PM"}
        empty_daily_refreshed = {**daily, "credits": 3, "reset_at": now - 60}  # refresh time passed
        tier = lambda info: flow_ui.profile_tier(info, now=now, threshold=20)  # noqa: E731
        self.assertEqual(tier(daily), flow_ui.TIER_DAILY)
        self.assertEqual(tier(None), flow_ui.TIER_UNKNOWN)
        self.assertEqual(tier(paid), flow_ui.TIER_PAID)
        self.assertEqual(tier(empty_paid), flow_ui.TIER_EXHAUSTED)
        self.assertEqual(tier({**daily, "credits": 3}), flow_ui.TIER_EXHAUSTED)
        self.assertEqual(tier(empty_daily_refreshed), flow_ui.TIER_DAILY)
        self.assertTrue(flow_ui.is_daily_plan({"reset_text": "Credits refresh daily at 5:54 PM"}))

    def test_waits_before_typing_the_prompt(self) -> None:
        import asyncio

        from core import flow_runner as fr

        for raw, expected in (("45", 45), ("60", 60), ("abc", 45), ("9999", 300)):
            with patch.object(flow_ui, "flow_setting", return_value=raw), \
                    patch.object(fr.asyncio, "sleep") as sleep:
                asyncio.run(fr._wait_before_prompt("d"))
            sleep.assert_awaited_once_with(expected)
        with patch.object(flow_ui, "flow_setting", return_value="0"), \
                patch.object(fr.asyncio, "sleep") as sleep:
            asyncio.run(fr._wait_before_prompt("d"))
        sleep.assert_not_awaited()

    def test_accounts_under_50_credits_count_as_free_and_run_first(self) -> None:
        """Free = 0 < credits <= 50 (runs first); > 50 = paid (runs after, lowest first); <= 0 / < min = exhausted."""
        import time

        now = time.time()
        hour, day = 3600, 86400
        accounts = {
            "e": (50, 20 * hour), "c": (675, 25 * day), "a": (300, 21 * day), "b": (45, 7 * day),
            "d": (50, 9 * day), "default": (53, 7 * day), "f": (5, 58 * 60), "zero": (0, 2 * hour),
        }
        credits = {
            name: {"credits": c, "reset_at": now + left, "reset_text": "Resets Dec 5 at 4:12 PM"}
            for name, (c, left) in accounts.items()
        }
        with patch.object(flow_ui, "flow_setting", side_effect=lambda k: flow_ui.FLOW_SETTING_DEFAULTS[k]):
            order = sorted(["d", "a", "b", "c", "e", "f", "default", "zero"],
                           key=lambda name: flow_ui.profile_sort_key(credits[name]))
            self.assertEqual(flow_ui.profile_tier({"credits": 50, "reset_text": "x"}), flow_ui.TIER_DAILY)
            self.assertEqual(flow_ui.profile_tier({"credits": 51, "reset_text": "x"}), flow_ui.TIER_PAID)
            self.assertEqual(flow_ui.profile_tier({"credits": 0, "reset_text": "x"}, threshold=0), flow_ui.TIER_EXHAUSTED)
            self.assertEqual(
                flow_ui.profile_tier({"credits": 50, "reset_text": "x"}, free_max=0), flow_ui.TIER_PAID
            )
        # free (<= 50, soonest refresh first) → many credits (> 50, lowest credits first) → out of credits
        self.assertEqual(order, ["e", "b", "d", "default", "a", "c", "f", "zero"])

    def test_paid_accounts_run_lowest_credits_first_regardless_of_configured_order(self) -> None:
        import time

        now = time.time()
        credits = {
            "big": {"credits": 1000, "reset_at": now + 86400 * 10, "reset_text": "Resets Dec 20"},
            "mid": {"credits": 300, "reset_at": now + 86400 * 20, "reset_text": "Resets Dec 25"},
            "small_paid": {"credits": 80, "reset_at": now + 86400 * 15, "reset_text": "Resets Dec 22"},
            "free_low": {"credits": 35, "reset_at": None, "reset_text": ""},
            "free_high": {"credits": 50, "reset_at": None, "reset_text": ""},
            "empty": {"credits": 5, "reset_at": now + 3600, "reset_text": "Resets soon"},
        }
        with patch.object(flow_ui, "flow_setting", side_effect=lambda k: flow_ui.FLOW_SETTING_DEFAULTS[k]):
            order = sorted(
                ["big", "mid", "small_paid", "free_high", "free_low", "empty"],
                key=lambda name: flow_ui.profile_sort_key(credits[name]),
            )
        self.assertEqual(order, ["free_low", "free_high", "small_paid", "mid", "big", "empty"])

    def test_list_flow_profiles_orders_by_tier_keeping_configured_order(self) -> None:
        import tempfile
        from pathlib import Path

        from core import flow_runner as fr

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            for name in ("a", "b", "d", "g", "x"):
                (root / "flow_profiles" / name).mkdir(parents=True)
                (root / "flow_profiles" / name / "auth.json").write_text("{}", encoding="utf-8")
            far = 4_000_000_000
            credits = {
                "a": {"credits": 845, "reset_at": far, "reset_text": "Resets Dec 19 at 10:22 AM"},
                "b": {"credits": 6, "reset_at": far, "reset_text": "Resets Dec 5 at 4:12 PM"},
                "d": {"credits": 50, "reset_at": far, "reset_text": "Làm mới hằng ngày vào lúc 01:27"},
                "g": {"credits": 40, "reset_at": far, "reset_text": "Số tín dụng được làm mới hằng ngày vào lúc 17:54"},
            }
            with patch.object(fr, "STORAGE_DIR", root), \
                    patch.object(fr, "setting_path", return_value=root / "no-default-auth.json"), \
                    patch.object(fr.flow_ui, "flow_setting", side_effect=lambda k: "a,b,g,d,x" if k == "FLOW_PROFILES" else ""), \
                    patch.object(fr.flow_ui, "load_profile_credits", return_value=credits), \
                    patch.object(fr.flow_ui, "min_credits", return_value=20), \
                    patch.object(fr, "_active_profile_name", None):
                names = [p.name for p in fr.list_flow_profiles()]
                order = fr.describe_profile_order(fr.list_flow_profiles())
        self.assertEqual(names, ["g", "d", "x", "a", "b"])
        self.assertTrue(order.startswith("g (miễn phí"))

    def test_list_flow_profiles_skips_disabled_profiles(self) -> None:
        import tempfile
        from pathlib import Path

        from core import flow_runner as fr

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            for name in ("a", "b", "d"):
                (root / "flow_profiles" / name).mkdir(parents=True)
                (root / "flow_profiles" / name / "auth.json").write_text("{}", encoding="utf-8")

            def fake_setting(key: str) -> str:
                if key == "FLOW_PROFILES":
                    return "d,a,b"
                if key == "FLOW_DISABLED_PROFILES":
                    return "d, b"
                return ""

            with patch.object(fr, "STORAGE_DIR", root), \
                    patch.object(fr, "setting_path", return_value=root / "no-default-auth.json"), \
                    patch.object(fr.flow_ui, "flow_setting", side_effect=fake_setting), \
                    patch.object(fr.flow_ui, "load_profile_credits", return_value={}), \
                    patch.object(fr, "_active_profile_name", "d"):
                enabled_names = [p.name for p in fr.list_flow_profiles()]
                all_names = [p.name for p in fr.list_flow_profiles(include_disabled=True)]
        self.assertEqual(enabled_names, ["a"])
        self.assertEqual(all_names, ["d", "a", "b"])

    def test_all_profiles_disabled_returns_empty_and_raises_clear_error(self) -> None:
        import asyncio
        import tempfile
        from pathlib import Path
        from unittest.mock import AsyncMock

        from core import flow_runner as fr

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            for name in ("a", "b"):
                (root / "flow_profiles" / name).mkdir(parents=True)
                (root / "flow_profiles" / name / "auth.json").write_text("{}", encoding="utf-8")

            def fake_setting(key: str) -> str:
                if key == "FLOW_PROFILES":
                    return "a,b"
                if key == "FLOW_DISABLED_PROFILES":
                    return "a,b"
                return ""

            with patch.object(fr, "STORAGE_DIR", root), \
                    patch.object(fr, "setting_path", return_value=root / "no-default-auth.json"), \
                    patch.object(fr.flow_ui, "flow_setting", side_effect=fake_setting), \
                    patch.object(fr.flow_ui, "load_profile_credits", return_value={}), \
                    patch.object(fr, "_active_profile_name", None):
                self.assertEqual(fr.list_flow_profiles(), [])
                with patch.object(fr, "_api_first_clips", AsyncMock(return_value=({}, 0))):
                    with self.assertRaises(fr.FlowAuthError) as ctx:
                        asyncio.run(fr.generate_video_clips("item1", {"title": "Test", "scenes": []}))
        self.assertIn("đang bị tắt trong cấu hình", str(ctx.exception))
        self.assertIn("a, b", str(ctx.exception))

    def test_toggle_disabled_profile_overrides_env_when_cleared(self) -> None:
        import os
        import tempfile
        from pathlib import Path

        from core import config as app_config

        with tempfile.TemporaryDirectory() as tmp:
            prefs_file = Path(tmp) / "runtime_prefs.json"
            with patch.object(app_config, "RUNTIME_PREFS_FILE", prefs_file), \
                    patch.dict(os.environ, {"FLOW_DISABLED_PROFILES": "a"}, clear=False):
                self.assertEqual(flow_ui.disabled_flow_profiles(), {"a"})
                self.assertFalse(flow_ui.toggle_flow_profile_disabled("a"))
                self.assertEqual(flow_ui.disabled_flow_profiles(), set())
                self.assertTrue(flow_ui.toggle_flow_profile_disabled("b"))
                self.assertEqual(flow_ui.disabled_flow_profiles(), {"b"})
                flow_ui.set_disabled_flow_profiles([])
                self.assertEqual(flow_ui.disabled_flow_profiles(), set())

    def test_flow_settings_bot_toggle_profile_callbacks(self) -> None:
        import asyncio
        import tempfile
        from pathlib import Path
        from unittest.mock import AsyncMock

        from core import config as app_config
        from core.tele import flow_settings_bot as fsb

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            prefs_file = root / "runtime_prefs.json"
            for name in ("a", "b"):
                (root / "flow_profiles" / name).mkdir(parents=True)
                (root / "flow_profiles" / name / "auth.json").write_text("{}", encoding="utf-8")

            class FakeQuery:
                def __init__(self, data: str) -> None:
                    self.data = data
                    self.answer = AsyncMock()
                    self.edit_message_text = AsyncMock()

            with patch.object(app_config, "RUNTIME_PREFS_FILE", prefs_file), \
                    patch.object(fsb, "STORAGE_DIR", root), \
                    patch.object(fsb, "setting_path", return_value=root / "no-default.json"):
                kb = fsb.edit_keyboard("FLOW_DISABLED_PROFILES")
                cb_data = [btn.callback_data for row in kb.inline_keyboard for btn in row]
                self.assertIn("flowcfg:toggleprof:a", cb_data)
                self.assertIn("flowcfg:toggleprof:b", cb_data)

                q1 = FakeQuery("flowcfg:toggleprof:a")
                asyncio.run(fsb.handle_callback(q1))
                self.assertEqual(flow_ui.disabled_flow_profiles(), {"a"})

                q2 = FakeQuery("flowcfg:toggleprof:__all_on__")
                asyncio.run(fsb.handle_callback(q2))
                self.assertEqual(flow_ui.disabled_flow_profiles(), set())

    def test_new_ui_locators(self) -> None:
        self.assertIn("flow-agent-mode-switch button", flow_ui.AGENT_CHIP)
        self.assertIn("flow-agent-mode-toggle-chip button", flow_ui.AGENT_CHIP)
        self.assertTrue(flow_ui.ACCOUNT_MENU_BUTTON.startswith("flow-header-user-icon"))

    def test_format_reset(self) -> None:
        from datetime import datetime

        now = datetime(2026, 11, 15, 10, 0).timestamp()
        reset = int(datetime(2026, 12, 7, 1, 27).timestamp())
        self.assertEqual(flow_ui.format_reset({"reset_at": reset}, now), "hồi credit 01:27 07/12 (còn 21 ngày)")
        self.assertIn("còn 3 giờ", flow_ui.format_reset({"reset_at": now + 3 * 3600 + 60}, now))
        self.assertIn("kiểm tra lại", flow_ui.format_reset({"reset_at": now - 5}, now))
        self.assertEqual(flow_ui.format_reset({"credits": 5}, now), "")

    def test_save_keeps_known_reset_when_not_read(self) -> None:
        import tempfile
        import time
        from pathlib import Path

        with tempfile.TemporaryDirectory() as tmp, patch("core.config.STORAGE_DIR", Path(tmp)):
            flow_ui.save_profile_credits("a", 10, int(time.time()) + 3600, "Đặt lại …")
            flow_ui.save_profile_credits("a", 9)
            info = flow_ui.load_profile_credits()["a"]
        self.assertEqual(info["credits"], 9)
        self.assertEqual(info["reset_text"], "Đặt lại …")

    def _run_check(self, credits, threshold="20"):
        import asyncio

        from core import flow_runner

        async def fake_read(_page):
            return flow_ui.AccountMenuInfo(credits)

        with patch.object(flow_ui, "read_account_menu", fake_read), \
                patch.object(flow_ui, "get_runtime_pref", return_value=threshold), \
                patch.object(flow_ui, "save_profile_credits"):
            return asyncio.run(flow_runner._ensure_enough_credits(object(), "d"))

    def test_low_credits_switch_profile(self) -> None:
        from core.flow_runner import FlowCreditExhaustedError

        with self.assertRaises(FlowCreditExhaustedError):
            self._run_check(19)

    def test_enough_credits_continue(self) -> None:
        self.assertIsNone(self._run_check(20))
        self.assertIsNone(self._run_check(491))

    def test_unknown_or_disabled_continue(self) -> None:
        self.assertIsNone(self._run_check(None))
        self.assertIsNone(self._run_check(3, threshold="0"))


class ProfileFailoverTests(unittest.TestCase):
    """Any error on one account (unusual activity, timeouts...) -> next account renders the rest."""

    def _run(self, failures: dict, api_scenes: tuple[int, ...] = ()):
        import asyncio
        from unittest.mock import AsyncMock
        import tempfile
        from pathlib import Path

        from core import flow_runner as fr

        tmp = Path(tempfile.mkdtemp())
        profiles = [
            fr.FlowProfile(name=name, auth_file=tmp / f"{name}.json", profile_dir=tmp / f"missing-{name}")
            for name in ("d", "a")
        ]
        for prof in profiles:
            prof.auth_file.write_text('{"cookies": []}', encoding="utf-8")
        calls: list[tuple[str, int]] = []

        async def fake_clip(*args, **kwargs):
            filename = args[8]
            scene = int(filename.rsplit("scene", 1)[1].split(".")[0])
            calls.append((kwargs["profile_name"], scene))
            error = failures.get((kwargs["profile_name"], scene))
            if error:
                raise error
            path = tmp / filename
            path.write_bytes(f"{kwargs['profile_name']}-{scene}".encode())
            return path

        class FakeContext:
            pages = [object()]

            async def close(self):
                pass

        class FakeBrowser:
            async def new_context(self, **_):
                return FakeContext()

            async def close(self):
                pass

        class FakeChromium:
            async def launch(self, **_):
                return FakeBrowser()

        class FakePlaywright:
            chromium = FakeChromium()

            async def __aenter__(self):
                return self

            async def __aexit__(self, *exc):
                return False

        idea = {
            "title": "Test",
            "scenes": [
                {"prompt": f"Scene {i}", "first_frame": "@nguoi + @khi + @Voice_Nguoi", "duration": "auto"}
                for i in (1, 2, 3)
            ],
        }
        api_clips = {}
        for scene in api_scenes:  # made by 🎬 Gemini API before Flow
            api_clips[scene] = tmp / f"api-scene{scene}.mp4"
            api_clips[scene].write_bytes(f"api-{scene}".encode())
        api_result = (api_clips, 3) if api_scenes else ({}, 0)
        with patch.object(fr, "list_flow_profiles", return_value=profiles), \
                patch.object(fr, "_api_first_clips", AsyncMock(return_value=api_result)), \
                patch.object(fr, "async_playwright", lambda: FakePlaywright()), \
                patch.object(fr, "_generate_one_clip", fake_clip), \
                patch.object(fr, "ensure_storage"), \
                patch.object(flow_ui, "save_debug_screenshot"), \
                patch.object(flow_ui, "get_runtime_pref", side_effect=lambda k, d="": {"FLOW_GENERATION_MODE": "scene"}.get(k, d)):
            clips = asyncio.run(fr.generate_video_clips("item1", idea))
        return calls, clips

    def test_unusual_activity_switches_account_and_keeps_done_scenes(self) -> None:
        from core.flow_runner import FlowGenerationFailedError

        calls, clips = self._run({("d", 2): FlowGenerationFailedError("unusual activity")})
        self.assertEqual(calls, [("d", 1), ("d", 2), ("a", 2), ("a", 3)])
        self.assertEqual([c.read_bytes().decode() for c in clips], ["d-1", "a-2", "a-3"])

    def test_scenes_made_by_gemini_api_are_kept_and_flow_does_the_rest(self) -> None:
        calls, clips = self._run({}, api_scenes=(1,))
        self.assertEqual(calls, [("d", 2), ("d", 3)])
        self.assertEqual([c.read_bytes().decode() for c in clips], ["api-1", "d-2", "d-3"])

    def test_every_scene_from_gemini_api_skips_flow(self) -> None:
        calls, clips = self._run({}, api_scenes=(1, 2, 3))
        self.assertEqual(calls, [])
        self.assertEqual([c.read_bytes().decode() for c in clips], ["api-1", "api-2", "api-3"])

    def test_each_account_result_is_recorded_for_the_report(self) -> None:
        from core import flow_runner as fr

        self._run({("d", 2): fr.FlowGenerationFailedError("unusual activity")})
        runs = fr.pop_account_runs_for_item("item1")
        self.assertEqual(
            [(r["profile"], r["requested"], r["done"], r["kind"]) for r in runs],
            [("d", [1, 2, 3], [1], "generation"), ("a", [2, 3], [2, 3], "")],
        )
        self.assertEqual(fr.pop_account_runs_for_item("item1"), [])  # reported once

        with self.assertRaises(fr.FlowCreditExhaustedError):  # every account failed
            self._run({
                ("d", 1): fr.FlowAuthError("het phien"),
                ("a", 1): fr.FlowCreditExhaustedError("con 5 credit"),
            })
        runs = fr.pop_account_runs_for_item("item1")
        self.assertEqual([(r["kind"], r["error"]) for r in runs], [("auth", "het phien"), ("credit", "con 5 credit")])

    def test_any_playwright_error_switches_account(self) -> None:
        from playwright.async_api import TimeoutError as PlaywrightTimeoutError

        calls, clips = self._run({("d", 1): PlaywrightTimeoutError("Locator.click: Timeout 8000ms exceeded.")})
        self.assertEqual(calls, [("d", 1), ("a", 1), ("a", 2), ("a", 3)])
        self.assertEqual(len(clips), 3)


class _FakeResponse:
    def __init__(self, text: str) -> None:
        self.text = text


class GeminiKeyRotationTests(unittest.TestCase):
    def setUp(self) -> None:
        idea_generator._EXHAUSTED_API_KEYS.clear()
        idea_generator._DEAD_API_KEYS.clear()

    def tearDown(self) -> None:
        idea_generator._EXHAUSTED_API_KEYS.clear()
        idea_generator._DEAD_API_KEYS.clear()

    def test_quota_exhausted_key_is_skipped_on_next_call(self) -> None:
        calls: list[str] = []

        class FakeModels:
            def __init__(self, key: str) -> None:
                self.key = key

            def generate_content(self, **_: object) -> _FakeResponse:
                calls.append(self.key)
                if self.key == "key-1":
                    raise RuntimeError("429 RESOURCE_EXHAUSTED: quota exceeded")
                return _FakeResponse('{"ok": true}')

        class FakeClient:
            def __init__(self, api_key: str, **_: object) -> None:
                self.models = FakeModels(api_key)

            def close(self) -> None:
                pass

        with patch.object(idea_generator, "_candidate_api_keys", return_value=["key-1", "key-2"]), \
                patch.object(idea_generator, "_candidate_models", return_value=["m"]), \
                patch.object(idea_generator.genai, "Client", FakeClient):
            self.assertEqual(idea_generator._call_gemini_json("x"), '{"ok": true}')
            self.assertEqual(calls, ["key-1", "key-2"])
            calls.clear()
            idea_generator._call_gemini_json("y")
            self.assertEqual(calls, ["key-2"])  # key-1 is cooling down after the 429


if __name__ == "__main__":
    unittest.main()
