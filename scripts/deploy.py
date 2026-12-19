"""Auto-deploy on the bot server — run by the GitHub Actions self-hosted runner after each push
(.github/workflows/deploy.yml), or by hand:

    .venv\\Scripts\\python scripts\\deploy.py --branch feat/telegram-account-server-control

1. Only deploys the branch this server is checked out on, and refuses when tracked files have
   local edits (commit & push them first) or when the server has commits that are not pushed.
2. Fetches the new commit and runs the unit tests on it in a temporary git worktree, so the live
   folder is not touched when they fail.
3. Waits for a running video job (worker lock) to finish, fast-forwards the live folder,
   pip-installs when requirements.txt changed, then restarts the dashboard + Telegram listener
   with the same helper as Telegram /server → Restart. The restarted bot reports in Telegram.
Exit code 0 = deployed or nothing to do, 1 = failed (the job turns red in the Actions tab).
"""
from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
import tempfile
import time
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

TEST_TIMEOUT = 1800


def log(text: str) -> None:
    try:
        print(text, flush=True)
    except UnicodeEncodeError:  # a cp1252 console; the Actions log is UTF-8 (see __main__)
        encoding = getattr(sys.stdout, "encoding", None) or "ascii"
        print(text.encode(encoding, "replace").decode(encoding), flush=True)


def git(*args: str, check: bool = True) -> str:
    result = subprocess.run(
        ["git", *args], cwd=ROOT, capture_output=True, text=True, encoding="utf-8", errors="replace",
    )
    if check and result.returncode != 0:
        raise RuntimeError(f"git {' '.join(args)}: {(result.stderr or result.stdout).strip()}")
    return result.stdout.strip()


def notify(text: str) -> None:
    """Best-effort Telegram message (HTML) to TELEGRAM_CHAT_ID."""
    try:
        from core.config import get_setting

        token, chat_id = get_setting("TELEGRAM_BOT_TOKEN"), get_setting("TELEGRAM_CHAT_ID")
    except Exception as exc:  # noqa: BLE001
        log(f"(không gửi Telegram được: {exc})")
        return
    if not token or not chat_id:
        return
    body = json.dumps({"chat_id": chat_id, "text": text[:3900], "parse_mode": "HTML"}).encode("utf-8")
    request = urllib.request.Request(
        f"https://api.telegram.org/bot{token}/sendMessage", data=body, headers={"Content-Type": "application/json"},
    )
    try:
        urllib.request.urlopen(request, timeout=20).read()
    except Exception as exc:  # noqa: BLE001
        log(f"(không gửi Telegram được: {exc})")


def _escape(text: str) -> str:
    return text.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")


def fail(text: str) -> int:
    log(f"❌ {text}")
    notify(f"🚀❌ <b>Deploy thất bại</b>\n{_escape(text)}")
    return 1


def pip_install(requirements: Path) -> None:
    log("📦 requirements.txt đổi → pip install")
    subprocess.run([sys.executable, "-m", "pip", "install", "-r", str(requirements)], cwd=ROOT, check=True)


def run_tests(commit: str) -> tuple[bool, str]:
    """Unit tests of `commit` in a throwaway worktree (the live folder stays as it is)."""
    work = Path(tempfile.mkdtemp(prefix="deploy-tests-"))
    try:
        git("worktree", "add", "--detach", str(work), commit)
        env = {**os.environ, "PYTHONIOENCODING": "utf-8", "PYTHONUTF8": "1"}
        try:  # the worktree has no .env (gitignored): hand its settings over as environment variables
            from dotenv import dotenv_values

            env.update({k: v for k, v in dotenv_values(ROOT / ".env").items() if v is not None and k not in env})
        except Exception:  # noqa: BLE001
            pass
        result = subprocess.run(
            [sys.executable, "-m", "unittest", "discover", "-s", "tests"],
            cwd=work, capture_output=True, text=True, encoding="utf-8", errors="replace",
            timeout=TEST_TIMEOUT, env=env,
        )
        output = (result.stdout + result.stderr).strip()
        return result.returncode == 0, output
    finally:
        git("worktree", "remove", "--force", str(work), check=False)
        git("worktree", "prune", check=False)


def wait_for_idle_worker(minutes: float) -> bool:
    from core.server_control import worker_lock_busy

    deadline = time.monotonic() + minutes * 60
    announced = False
    while worker_lock_busy():
        if time.monotonic() > deadline:
            return False
        if not announced:
            log(f"⏳ Đang có job tạo video chạy — chờ tối đa {minutes:g} phút cho xong rồi mới restart…")
            announced = True
        time.sleep(30)
    return True


def main() -> int:
    parser = argparse.ArgumentParser(description="Auto-deploy the bot server after a git push.")
    parser.add_argument("--branch", required=True, help="the branch that was pushed")
    parser.add_argument("--wait-minutes", type=float, default=45, help="max wait for a running video job")
    parser.add_argument("--skip-tests", action="store_true")
    parser.add_argument("--no-restart", action="store_true")
    args = parser.parse_args()
    os.chdir(ROOT)

    current = git("rev-parse", "--abbrev-ref", "HEAD")
    if current != args.branch:
        log(f"ℹ️ Server đang ở nhánh {current}, push vào {args.branch} → bỏ qua.")
        return 0
    dirty = git("status", "--porcelain", "--untracked-files=no")
    if dirty:
        return fail(f"Server có file sửa tay chưa commit — commit & push trước rồi chạy lại deploy:\n{dirty}")

    git("fetch", "origin", args.branch)
    old, new = git("rev-parse", "HEAD"), git("rev-parse", "FETCH_HEAD")
    if old == new:
        log(f"✅ Đã ở commit mới nhất {new[:7]} — không có gì để deploy.")
        return 0
    if subprocess.run(["git", "merge-base", "--is-ancestor", old, new], cwd=ROOT).returncode != 0:
        return fail(f"Server có commit chưa push (HEAD {old[:7]} không nằm trong {new[:7]}) — không tự pull được.")
    subject = git("log", "-1", "--format=%s", new)
    changed = git("diff", "--name-only", old, new).splitlines()
    log(f"🚀 Deploy {old[:7]} → {new[:7]}: {subject} ({len(changed)} file)")

    if "requirements.txt" in changed:
        with tempfile.TemporaryDirectory() as tmp:
            requirements = Path(tmp) / "requirements.txt"
            requirements.write_text(git("show", f"{new}:requirements.txt"), encoding="utf-8")
            pip_install(requirements)

    if not args.skip_tests:
        log("🧪 Chạy unit test trên commit mới…")
        ok, output = run_tests(new)
        tail = "\n".join(output.splitlines()[-25:])
        log(tail)
        if not ok:
            return fail(f"Unit test lỗi ở {new[:7]} ({subject}) — server vẫn chạy bản cũ {old[:7]}.\n\n{tail[-1500:]}")

    if not wait_for_idle_worker(args.wait_minutes):
        return fail(
            f"Job tạo video vẫn chạy sau {args.wait_minutes:g} phút — chưa deploy {new[:7]}. "
            "Vào tab Actions bấm Re-run khi job xong."
        )
    git("merge", "--ff-only", new)
    log(f"✅ Đã cập nhật code lên {new[:7]}.")
    note = f"🚀 Deploy <code>{new[:7]}</code>: {_escape(subject)}"
    try:
        from core.antigravity_bridge import sync_bridge_from_env

        bridge_res = sync_bridge_from_env()
        log(bridge_res["message"])
        if bridge_res.get("saved"):
            note += f"\n🤖 Antigravity Bridge: đã cập nhật (<code>{_escape(bridge_res['ls_address'])}</code>)"
    except Exception as exc:  # noqa: BLE001
        log(f"(bỏ qua đồng bộ Antigravity Bridge khi deploy: {exc})")
    if args.no_restart:
        notify(f"{note}\n(chưa restart — chạy lại bot để dùng code mới)")
        return 0

    from core.config import get_setting
    from core.server_control import deploy_relaunch_command, list_processes, request_restart

    relaunch = deploy_relaunch_command(list_processes())
    log(f"🔄 Đang restart: {' '.join(relaunch[1:])}…")
    request_restart(get_setting("TELEGRAM_CHAT_ID") or "", relaunch=relaunch, note=note, inline=True)
    log("✅ Đã gửi lệnh khởi động lại server (bot sẽ nhắn Telegram khi chạy lại xong).")
    return 0


if __name__ == "__main__":
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(encoding="utf-8", errors="replace")
        except (AttributeError, ValueError):
            pass
    try:
        raise SystemExit(main())
    except Exception as exc:  # noqa: BLE001
        raise SystemExit(fail(f"Lỗi deploy: {exc}"))
