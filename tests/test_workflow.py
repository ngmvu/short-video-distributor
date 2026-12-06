from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, Mock, patch

from filelock import FileLock

import main
from core.tele import listener as telegram_listener


def _run_coroutine(coro):
    while True:
        try:
            coro.send(None)
        except StopIteration as exc:
            return exc.value


class ApprovalVideoTests(unittest.TestCase):
    def test_only_one_process_can_start_telegram_polling(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            lock_path = Path(temporary) / "telegram_poll.lock"
            with (
                patch.object(telegram_listener, "TELEGRAM_POLL_LOCK_FILE", lock_path),
                patch.object(telegram_listener, "Application") as application,
                FileLock(str(lock_path), timeout=0),
            ):
                with self.assertRaisesRegex(
                    RuntimeError, "already polling Telegram"
                ):
                    _run_coroutine(main._run_telegram_listener(False, False, None))

        application.builder.assert_not_called()

    def test_failed_approved_item_is_not_retried_by_polling_listener(self) -> None:
        item = {"id": "draft-1", "idea": {"title": "Approved", "scenes": []}}
        bot = Mock()
        failed_ids: set[str] = set()
        with tempfile.TemporaryDirectory() as temporary:
            with (
                patch.object(main, "PROCESS_LOCK_FILE", Path(temporary) / "lock"),
                patch("main.read_approved_queue", return_value=[item]),
                patch(
                    "main._process_one",
                    new_callable=AsyncMock,
                    side_effect=RuntimeError("video could not be uploaded"),
                ) as process,
                patch(
                    "main._notify_processing_failure", new_callable=AsyncMock
                ) as notify,
            ):
                with self.assertRaisesRegex(RuntimeError, "1 approved item"):
                    _run_coroutine(
                        main.process_queue(
                            bot,
                            publish=False,
                            skip_failed_ids=failed_ids,
                        )
                    )
                _run_coroutine(
                    main.process_queue(
                        bot,
                        publish=False,
                        skip_failed_ids=failed_ids,
                    )
                )

        self.assertEqual(failed_ids, {"draft-1"})
        process.assert_awaited_once()
        notify.assert_awaited_once_with("draft-1", bot)

    def test_approved_video_is_sent_to_telegram_without_social_publish(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            video = Path(temporary) / "approved.mp4"
            video.write_bytes(b"mp4")
            bot = Mock()
            idea = {"title": "Approved", "scenes": []}
            with (
                patch("main.generate_video", new_callable=AsyncMock, return_value=video),
                patch("main.send_video_to_telegram", new_callable=AsyncMock) as send,
                patch("main.acknowledge_processed") as acknowledge,
                patch("main.publish_to_social") as publish,
                patch("asyncio.to_thread", side_effect=lambda func, *args, **kwargs: func(*args, **kwargs)),
            ):
                _run_coroutine(
                    main._process_one(
                        {"id": "draft-1", "idea": idea},
                        bot,
                        publish=False,
                    )
                )

        send.assert_awaited_once_with(str(video), "Approved", bot)
        acknowledge.assert_called_once_with("draft-1")
        publish.assert_not_called()

    def test_antigravity_idea_removes_logo_before_inserting_meme(self) -> None:
        from core import publish_schedule as ps
        from core.watermark import LogoNotRemovedError

        with tempfile.TemporaryDirectory() as temporary:
            tmp = Path(temporary)
            raw_full = tmp / "ag-full.mp4"
            clean_full = tmp / "ag-full-nologo.mp4"
            meme_full = tmp / "ag-full-nologo-meme.mp4"
            for p in (raw_full, clean_full, meme_full):
                p.write_bytes(b"mp4")
            scene1 = tmp / "ag-scene1.mp4"
            scene2 = tmp / "ag-scene2.mp4"
            scene1.write_bytes(b"s1")
            scene2.write_bytes(b"s2")

            bot = Mock()
            bot.send_message = AsyncMock()
            idea = {"title": "Khỉ hài", "skill": "antigravity (SKILL.md)", "auto_meme": True, "scenes": []}
            order: list[str] = []

            def fake_prepare(video_path, cfg, clips=None):
                order.append(f"logo:{Path(video_path).name}")
                return clean_full

            def fake_add_meme(video_path, cfg, idea_arg):
                order.append(f"meme:{Path(video_path).name}:{cfg.get('meme')}")
                return meme_full, {"name": "cười sặc", "at": 12.0, "reason": "chốt hay"}

            with (
                patch("main.generate_video", new_callable=AsyncMock, return_value=raw_full),
                patch("main.get_scene_clips_for_item", return_value=[scene1, scene2]),
                patch("main.send_video_to_telegram", new_callable=AsyncMock) as send_tg,
                patch("main.acknowledge_processed"),
                patch("main.save_video_social_metadata"),
                patch.object(ps, "load_config", return_value={"meme": "off", "logo_mode": "remove"}),
                patch.object(ps, "prepare_video", side_effect=fake_prepare),
                patch.object(ps, "add_meme", side_effect=fake_add_meme),
                patch("asyncio.to_thread", side_effect=lambda func, *args, **kwargs: func(*args, **kwargs)),
            ):
                _run_coroutine(main._process_one({"id": "ag-1", "idea": idea}, bot, publish=False))

            self.assertEqual(order, ["logo:ag-full.mp4", "meme:ag-full-nologo.mp4:auto"])
            self.assertEqual(send_tg.await_args.args[0], str(meme_full))
            self.assertIn("cười sặc", send_tg.await_args.kwargs["postprocess_note"])

            # If logo removal fails, meme insertion must NOT run
            with (
                patch.object(ps, "load_config", return_value={"meme": "off", "logo_mode": "remove"}),
                patch.object(ps, "prepare_video", side_effect=LogoNotRemovedError("không thấy logo")),
                patch.object(ps, "add_meme") as never_meme,
            ):
                out, info, note = main._postprocess_video(raw_full, {"idea": idea}, [scene1, scene2], False)
            never_meme.assert_not_called()
            self.assertEqual(out, raw_full)
            self.assertIsNone(info)
            self.assertIn("chưa ghép meme", note)

    def test_run_workflow_executes_connected_nodes_in_order(self) -> None:
        order: list[str] = []
        with tempfile.TemporaryDirectory() as temporary:
            status_file = Path(temporary) / "workflow_status.json"
            generate = AsyncMock(side_effect=lambda **kwargs: order.append("generate"))
            listener = AsyncMock(
                side_effect=lambda *args, **kwargs: order.append("approval-video")
            )
            with (
                patch.object(main, "WORKFLOW_STATUS_FILE", status_file),
                patch.object(main, "generate_and_send", generate),
                patch.object(main, "_run_telegram_listener", listener),
            ):
                _run_coroutine(
                    main._run_workflow(
                        [
                            {"id": "ideas", "type": "generate-ideas"},
                            {"id": "approval", "type": "approval-video"},
                        ],
                        "A story",
                        4,
                        20,
                    )
                )
            status = json.loads(status_file.read_text(encoding="utf-8"))

        self.assertEqual(order, ["generate", "approval-video"])
        self.assertFalse(status["running"])
        self.assertEqual(status["completed_nodes"], ["ideas", "approval"])
        generate.assert_awaited_once_with(
            prompt="A story",
            scene_count=4,
            duration_seconds=20,
            ideas_count=10,
        )
        listener.assert_awaited_once_with(
            False,
            False,
            None,
            process_approved=True,
            publish_approved=False,
            idea_prompt="A story",
            scene_count=4,
            duration_seconds=20,
            schedule_mode="interval",
            schedule_datetime=None,
            schedule_time=None,
            ideas_count=10,
            poll_updates=True,
        )

    def test_run_workflow_uses_dashboard_managed_listener(self) -> None:
        listener = AsyncMock()
        with tempfile.TemporaryDirectory() as temporary:
            status_file = Path(temporary) / "workflow_status.json"
            with (
                patch.object(main, "WORKFLOW_STATUS_FILE", status_file),
                patch.object(main, "_run_telegram_listener", listener),
            ):
                _run_coroutine(
                    main._run_workflow(
                        [{"id": "approval", "type": "approval-video"}],
                        None,
                        3,
                        10,
                        external_telegram_listener=True,
                    )
                )

        listener.assert_awaited_once()
        self.assertFalse(listener.await_args.kwargs["poll_updates"])


if __name__ == "__main__":
    unittest.main()
