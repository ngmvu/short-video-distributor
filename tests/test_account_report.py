from __future__ import annotations

import asyncio
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import main
from core import flow_runner
from core.tele.notifier import format_account_report

RUNS = [
    {"profile": "e", "email": "flow.e@gmail.com", "requested": [1, 2, 3], "done": [1], "kind": "generation",
     "error": "x"},
    {"profile": "b", "email": "flow.b@gmail.com", "requested": [2, 3], "done": [], "kind": "credit",
     "error": "chỉ còn 5 credit (< 20)"},
    {"profile": "a", "requested": [2, 3], "done": [2, 3], "kind": "", "error": ""},  # email unknown
]


class AccountReportTests(unittest.TestCase):
    def test_report_names_failed_accounts_and_reasons(self) -> None:
        text = format_account_report("Khỉ <hát>", RUNS)
        self.assertIn("2/3 tài khoản lỗi", text)
        self.assertIn("Khỉ &lt;hát&gt;", text)
        self.assertIn("<b>flow.e@gmail.com</b>: ❌ Flow báo tạo video thất bại", text)
        self.assertIn("tạo được 1/3 video", text)
        self.assertIn("chỉ còn 5 credit (&lt; 20)", text)
        self.assertIn("✅ <b>profile a (chưa đọc được email)</b>: tạo được 2/2 video", text)
        self.assertIn("không có tài khoản lỗi", format_account_report("t", RUNS[2:]))

    def test_video_message_says_which_email_made_which_scenes(self) -> None:
        from core.tele.notifier import made_by_text

        text = made_by_text(RUNS)
        self.assertIn("👤 Tạo bằng tài khoản Flow: <b>flow.e@gmail.com</b> (cảnh 1)", text)
        self.assertIn("(cảnh 2, 3)", text)
        self.assertNotIn("flow.b@gmail.com", text)  # made nothing
        self.assertEqual(made_by_text([]), "")

    def test_run_records_the_profile_email(self) -> None:
        from pathlib import Path

        from core import flow_accounts

        profile = flow_runner.FlowProfile("c", Path("auth_c.json"), Path("chrome_c"))
        with patch.object(flow_accounts, "read_chrome_identity", return_value=("", "")), \
                patch.object(flow_accounts, "load_status", return_value={"c": {"email": "flow.c@gmail.com"}}):
            self.assertEqual(flow_runner._profile_email(profile), "flow.c@gmail.com")

    def _process(self, bot) -> None:
        item = {"id": "i1", "idea": {"title": "T", "scenes": []}, "notify_progress": False}
        flow_runner._last_account_runs["i1"] = list(RUNS)
        with patch.object(main, "generate_video", AsyncMock(side_effect=RuntimeError("all accounts failed"))), \
                patch.object(main, "get_setting", return_value="42"):
            asyncio.run(main._process_one(item, bot))

    def test_report_is_sent_even_when_the_run_fails(self) -> None:
        bot = SimpleNamespace(send_message=AsyncMock())
        with self.assertRaisesRegex(RuntimeError, "all accounts failed"):
            self._process(bot)
        bot.send_message.assert_awaited_once()
        self.assertIn("2/3 tài khoản lỗi", bot.send_message.await_args.kwargs["text"])

    def test_telegram_error_does_not_hide_the_real_error(self) -> None:
        bot = SimpleNamespace(send_message=AsyncMock(side_effect=OSError("network")))
        with self.assertRaisesRegex(RuntimeError, "all accounts failed"):
            self._process(bot)


if __name__ == "__main__":
    unittest.main()
