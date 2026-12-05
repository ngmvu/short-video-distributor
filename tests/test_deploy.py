from __future__ import annotations

import importlib.util
import unittest
from pathlib import Path
from unittest.mock import MagicMock, patch

from core import server_control
from core.server_control import ProcInfo

ROOT = Path(__file__).resolve().parents[1]
_spec = importlib.util.spec_from_file_location("deploy_script", ROOT / "scripts" / "deploy.py")
deploy = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(deploy)

OLD, NEW = "a" * 40, "b" * 40


def fake_git(branch: str = "feat/x", dirty: str = "", new: str = NEW, changed: str = "core/a.py"):
    calls: list[tuple[str, ...]] = []

    def git(*args: str, check: bool = True) -> str:
        calls.append(args)
        answers = {
            ("rev-parse", "--abbrev-ref", "HEAD"): branch,
            ("status", "--porcelain", "--untracked-files=no"): dirty,
            ("rev-parse", "HEAD"): OLD,
            ("rev-parse", "FETCH_HEAD"): new,
            ("log", "-1", "--format=%s", new): "Thêm tính năng mới",
            ("diff", "--name-only", OLD, new): changed,
        }
        return answers.get(args, "")

    return git, calls


class DeployScriptTests(unittest.TestCase):
    def run_deploy(self, git, *argv: str, tests_ok: bool = True, idle: bool = True):
        restart = MagicMock()
        with patch.object(deploy, "git", git), \
                patch.object(deploy, "notify") as notify, \
                patch.object(deploy, "run_tests", return_value=(tests_ok, "Ran 5 tests\nOK")) as tests, \
                patch.object(deploy, "wait_for_idle_worker", return_value=idle), \
                patch.object(deploy.subprocess, "run", return_value=MagicMock(returncode=0)), \
                patch("sys.argv", ["deploy.py", "--branch", "feat/x", *argv]), \
                patch("core.server_control.request_restart", restart), \
                patch("core.server_control.list_processes", return_value=[]), \
                patch("core.config.get_setting", return_value="123"):
            code = deploy.main()
        return code, notify, tests, restart

    def test_other_branch_or_up_to_date_does_nothing(self) -> None:
        git, calls = fake_git(branch="main")
        code, _, tests, restart = self.run_deploy(git)
        self.assertEqual(code, 0)
        self.assertNotIn(("fetch", "origin", "feat/x"), calls)
        git, calls = fake_git(new=OLD)
        code, _, tests, restart = self.run_deploy(git)
        self.assertEqual(code, 0)
        tests.assert_not_called()
        restart.assert_not_called()

    def test_local_edits_block_the_deploy(self) -> None:
        git, calls = fake_git(dirty=" M core/watermark.py")
        code, notify, _, restart = self.run_deploy(git)
        self.assertEqual(code, 1)
        self.assertIn("core/watermark.py", notify.call_args.args[0])
        self.assertFalse(any(c[0] == "merge" for c in calls))
        restart.assert_not_called()

    def test_failing_tests_keep_the_old_version(self) -> None:
        git, calls = fake_git()
        code, notify, _, restart = self.run_deploy(git, tests_ok=False)
        self.assertEqual(code, 1)
        self.assertIn("Unit test lỗi", notify.call_args.args[0])
        self.assertFalse(any(c[0] == "merge" for c in calls))
        restart.assert_not_called()

    def test_busy_video_job_postpones_the_deploy(self) -> None:
        git, calls = fake_git()
        code, notify, _, restart = self.run_deploy(git, idle=False)
        self.assertEqual(code, 1)
        self.assertFalse(any(c[0] == "merge" for c in calls))
        restart.assert_not_called()

    def test_happy_path_fast_forwards_then_restarts_with_a_note(self) -> None:
        git, calls = fake_git()
        code, _, tests, restart = self.run_deploy(git)
        self.assertEqual(code, 0)
        tests.assert_called_once_with(NEW)
        self.assertIn(("merge", "--ff-only", NEW), calls)
        self.assertEqual(restart.call_args.args[0], "123")
        self.assertIn("bbbbbbb", restart.call_args.kwargs["note"])
        self.assertIn("Thêm tính năng mới", restart.call_args.kwargs["note"])

    def test_relaunch_dashboard_else_listener_command_else_dashboard(self) -> None:
        root = str(server_control.ROOT_DIR)
        py = f"{root}\\.venv\\Scripts\\python.exe"
        listener = ProcInfo(10, 1, "python.exe", py, f'"{py}" "{root}\\main.py" --telegram-poll --process-approved')
        dashboard = ProcInfo(11, 1, "python.exe", py, f'"{py}" "{root}\\web_app.py"')
        self.assertTrue(server_control.deploy_relaunch_command([listener, dashboard])[1].endswith("web_app.py"))
        command = server_control.deploy_relaunch_command([listener])
        self.assertTrue(command[1].endswith("main.py"))
        self.assertEqual(command[2:], ["--telegram-poll", "--process-approved"])
        self.assertTrue(server_control.deploy_relaunch_command([])[1].endswith("web_app.py"))


if __name__ == "__main__":
    unittest.main()
