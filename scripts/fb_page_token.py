"""Get a long-lived Facebook Page token and save it to .env (FB_PAGE_ID / FB_PAGE_ACCESS_TOKEN / FB_PAGE_NAME).

Tokens copied from Graph API Explorer die after 1–2 hours. A Page token taken from a long-lived USER
token does not expire (until you change your password or remove the app), so the 📄 Page posts keep working.

The bot itself only needs FB_PAGE_ID + FB_PAGE_ACCESS_TOKEN. App ID / Secret are OPTIONAL and only used here,
once, to stretch a short token into a long one — they are never saved. Without them, first press "Extend Access
Token" for the user token in the Access Token Debugger (developers.facebook.com/tools/debug/accesstoken), then paste.

1. Graph API Explorer: pick that app, "Người dùng hoặc Trang" = YOUR USER (not the Page), permissions
   pages_show_list, pages_read_engagement, pages_manage_posts, business_management → Generate Access Token → copy.
2. Run:  .venv\\Scripts\\python scripts\\fb_page_token.py
   (paste the token when asked; press Enter to skip App ID / Secret if the token is already extended).

The token is never printed.
"""
from __future__ import annotations

import argparse
import getpass
import os
import re
import sys
from datetime import datetime
from pathlib import Path

import requests

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
GRAPH = "https://graph.facebook.com/v27.0"


def _env_file() -> Path:
    return ROOT / ".env"


def _read_env() -> dict[str, str]:
    from dotenv import dotenv_values

    return {k: v or "" for k, v in dotenv_values(_env_file()).items()} if _env_file().is_file() else {}


def save_env(values: dict[str, str]) -> None:
    """Replace KEY=... lines in .env (append the missing ones); other lines stay untouched."""
    path = _env_file()
    text = path.read_text(encoding="utf-8") if path.is_file() else ""
    newline = "\r\n" if "\r\n" in text else "\n"
    for key, value in values.items():
        line = f"{key}={value}"
        pattern = re.compile(rf"^{re.escape(key)}=.*$", re.MULTILINE)
        if pattern.search(text):
            text = pattern.sub(lambda _m: line, text, count=1)
        else:
            text = text.rstrip("\r\n") + newline + line + newline
    path.write_text(text, encoding="utf-8", newline="")


def _call(url: str, **params: str) -> tuple[dict, dict]:
    """GET → (data, error); error is {} on success."""
    resp = requests.get(url, params=params, timeout=30)
    try:
        data = resp.json()
    except ValueError:
        data = {}
    if resp.status_code != 200 or "error" in data:
        return data, data.get("error") or {"code": resp.status_code, "message": resp.text[:200]}
    return data, {}


def _get(url: str, **params: str) -> dict:
    data, err = _call(url, **params)
    if err:
        raise SystemExit(f"❌ Graph API lỗi ({err.get('code')}): {err.get('message', data)}")
    return data


def token_info(token: str, app_id: str = "", app_secret: str = "") -> dict:
    """debug_token data (type USER/PAGE, expires_at, scopes, profile_id); {} if Facebook won't say."""
    checker = f"{app_id}|{app_secret}" if app_id and app_secret else token
    data, err = _call(f"{GRAPH}/debug_token", input_token=token, access_token=checker)
    return {} if err else (data.get("data") or {})


def _when(expires: int) -> str:
    return "không hết hạn" if not expires else f"hết hạn {datetime.fromtimestamp(expires):%d/%m/%Y %H:%M}"


REQUIRED_SCOPES = ("pages_manage_posts", "pages_read_engagement")


def _save_page(page_id: str, token: str, name: str, info: dict) -> None:
    save_env({"FB_PAGE_ID": page_id, "FB_PAGE_ACCESS_TOKEN": token, "FB_PAGE_NAME": name})
    expires = int(info.get("expires_at") or 0)
    print(f"✅ Đã lưu token Trang '{name}' ({page_id}) vào .env — {_when(expires)}.")
    missing = [s for s in REQUIRED_SCOPES if info.get("scopes") and s not in info["scopes"]]
    if missing:
        print(f"⚠️ Token thiếu quyền {', '.join(missing)} — tick thêm trong Graph API Explorer rồi lấy lại.")
    if expires:
        print(
            "⚠️ Token này sẽ hết hạn. Muốn token không hết hạn: Graph API Explorer → ô 'Người dùng hoặc Trang' chọn "
            "TÀI KHOẢN CÁ NHÂN → Generate → ⓘ → Open in Access Token Tool → Extend Access Token → dán token dài đó vào đây."
        )
    print("Khởi động lại bot để dùng token mới, rồi bấm 🔌 Kiểm tra API FB/YT trong 🗓 Lịch đăng.")


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--page-id", help="Page ID (mặc định FB_PAGE_ID trong .env)")
    args = parser.parse_args()
    env = _read_env()
    token = getpass.getpass("Token từ Graph API Explorer (ẩn): ").strip()
    if not token:
        raise SystemExit("❌ Thiếu token.")
    page_id = args.page_id or env.get("FB_PAGE_ID") or ""

    me = _get(f"{GRAPH}/me", fields="id,name", access_token=token)
    accounts, err = _call(f"{GRAPH}/me/accounts", fields="id,name,access_token", access_token=token)
    if err:
        if err.get("code") != 100:  # 100 = "nonexisting field (accounts)": this is a Page token, not a user token
            raise SystemExit(f"❌ Graph API lỗi ({err.get('code')}): {err.get('message')}")
        if page_id and me.get("id") != page_id:
            raise SystemExit(f"❌ Đây là token của Trang '{me.get('name')}' ({me.get('id')}), không phải Trang {page_id}.")
        print(f"ℹ️ Đây là token của Trang '{me.get('name')}' — lưu thẳng.")
        _save_page(me["id"], token, me.get("name") or "", token_info(token))
        return

    app_id = env.get("FB_APP_ID") or os.getenv("FB_APP_ID") or input("App ID (Enter để bỏ qua): ").strip()
    app_secret = env.get("FB_APP_SECRET") or os.getenv("FB_APP_SECRET") or (
        getpass.getpass("App Secret (ẩn, Enter để bỏ qua): ").strip() if app_id else ""
    )
    if app_id and app_secret:
        token = _get(
            f"{GRAPH}/oauth/access_token", grant_type="fb_exchange_token", client_id=app_id,
            client_secret=app_secret, fb_exchange_token=token,
        )["access_token"]
        accounts = _get(f"{GRAPH}/me/accounts", fields="id,name,access_token", access_token=token)
    pages = accounts.get("data") or []
    if not pages:
        raise SystemExit(
            f"❌ Token của '{me.get('name')}' không thấy Trang nào — khi Generate, ở bước chọn Trang hãy tick "
            "Khỉ Mốc TV, và tick quyền pages_show_list."
        )
    page = next((p for p in pages if p.get("id") == page_id), None)
    if page is None:
        listed = "\n".join(f"  {i}. {p.get('name')} ({p.get('id')})" for i, p in enumerate(pages, 1))
        print(f"Các Trang bạn quản lý:\n{listed}")
        page = pages[int(input("Chọn số thứ tự Trang: ").strip()) - 1]
    _save_page(page["id"], page["access_token"], page.get("name") or "",
               token_info(page["access_token"], app_id, app_secret))


if __name__ == "__main__":
    main()
