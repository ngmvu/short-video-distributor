"""Import video từ file máy hoặc tải link (Douyin, Tencent Video v.qq.com, FB, YT...) qua yt-dlp."""
from __future__ import annotations

import os
import re
import shutil
import uuid
from pathlib import Path
from typing import Callable, Optional
from urllib.parse import parse_qs, urlparse

import yt_dlp


def normalize_video_url(url: str) -> str:
    """Chuẩn hóa link mobile (vd: m.v.qq.com/x/m/play?vid=...&cid=...) sang link desktop mà yt-dlp hỗ trợ."""
    raw = (url or "").strip()
    if not raw:
        return raw
    try:
        parsed = urlparse(raw)
        host = (parsed.netloc or "").lower()
        if host in ("m.v.qq.com", "v.qq.com") and ("/x/m/play" in parsed.path or "/play.html" in parsed.path or host == "m.v.qq.com"):
            qs = parse_qs(parsed.query)
            vid = (qs.get("vid") or [""])[0].strip()
            cid = (qs.get("cid") or [""])[0].strip()
            if cid and vid:
                return f"https://v.qq.com/x/cover/{cid}/{vid}.html"
            if vid:
                return f"https://v.qq.com/x/page/{vid}.html"
            if host == "m.v.qq.com" and parsed.path.startswith("/x/cover/"):
                return f"https://v.qq.com{parsed.path}"
    except Exception:
        pass
    return raw


class DownloadError(RuntimeError):
    """Lỗi rõ ràng khi tải video từ link."""


def _sanitize_name(name: str) -> str:
    stem = re.sub(r'[<>:"/\\|?*\x00-\x1f]+', "_", Path(name).stem).strip(" ._")[:80]
    return stem or f"video_{uuid.uuid4().hex[:8]}"


def save_uploaded_file(src_file, filename: str, input_dir: Path) -> Path:
    """Lưu file .mp4 người dùng upload vào storage/input/."""
    input_dir.mkdir(parents=True, exist_ok=True)
    safe = _sanitize_name(filename)
    ext = Path(filename).suffix.lower() or ".mp4"
    dst = input_dir / f"{safe}_{uuid.uuid4().hex[:6]}{ext}"
    with dst.open("wb") as out:
        shutil.copyfileobj(src_file, out)
    return dst


def _classify_ytdlp_error(raw: str, url: str) -> str:
    """Phân loại lỗi yt-dlp thành thông báo tiếng Việt dễ hiểu."""
    low = raw.lower()
    if any(k in low for k in ("drm", "vip", "pay", "members-only", "requires payment", "preview only")):
        return (
            "Video bị khóa VIP/DRM hoặc chỉ cho xem trước. "
            "Với v.qq.com cần tài khoản VIP + truyền cookie trình duyệt (Chrome/Edge) hoặc cookies.txt."
        )
    if any(k in low for k in ("geo", "not available in your country", "region", "area limit", "copyright")):
        return (
            "Video bị giới hạn khu vực địa lý (Geo-block) hoặc bản quyền. "
            "Hãy bật VPN phù hợp (vd: Trung Quốc/HK) rồi thử lại."
        )
    if any(k in low for k in ("cookie", "login", "sign in", "403", "forbidden", "captcha", "verify", "fresh cookies")):
        return (
            "Nguồn video yêu cầu đăng nhập / cookie phiên làm việc (thường gặp ở Douyin, v.qq.com). "
            "Hãy chọn 'Cookie từ Chrome/Edge' hoặc tải lên file cookies.txt."
        )
    if any(k in low for k in ("timed out", "connection", "network", "unable to download webpage", "dns")):
        return f"Lỗi kết nối mạng khi tải link ({url[:60]}...). Kiểm tra Internet/Proxy và thử lại."
    return f"Không tải được video từ link: {raw[:300]}"


def download_from_url(
    url: str,
    input_dir: Path,
    *,
    cookie_browser: str = "",
    cookies_file: Optional[Path] = None,
    log_cb: Optional[Callable[[str], None]] = None,
) -> tuple[Path, dict]:
    """Tải video qua yt-dlp với tùy chọn cookie từ Chrome/Edge hoặc cookies.txt."""
    url = normalize_video_url(url)
    if not url:
        raise DownloadError("Chưa nhập link video.")

    input_dir.mkdir(parents=True, exist_ok=True)
    job_tag = uuid.uuid4().hex[:8]
    out_tmpl = str(input_dir / f"link_{job_tag}_%(id).40s.%(ext)s")

    last_pct = {"val": ""}

    def _hook(d: dict) -> None:
        if log_cb and d.get("status") == "downloading":
            pct = str(d.get("_percent_str") or "").strip()
            spd = str(d.get("_speed_str") or "").strip()
            if pct and pct != last_pct["val"]:
                last_pct["val"] = pct
                log_cb(f"Đang tải video: {pct} ({spd})")

    ydl_opts: dict = {
        "outtmpl": out_tmpl,
        "format": "bestvideo[ext=mp4]+bestaudio[ext=m4a]/best[ext=mp4]/best",
        "merge_output_format": "mp4",
        "noplaylist": True,
        "quiet": True,
        "no_warnings": True,
        "retries": 3,
        "fragment_retries": 3,
        "socket_timeout": 30,
        "progress_hooks": [_hook],
    }

    if cookies_file and cookies_file.is_file():
        ydl_opts["cookiefile"] = str(cookies_file)
        if log_cb:
            log_cb(f"Sử dụng file cookie: {cookies_file.name}")
    elif cookie_browser in ("chrome", "edge", "firefox"):
        ydl_opts["cookiesfrombrowser"] = (cookie_browser,)
        if log_cb:
            log_cb(f"Lấy cookie phiên từ trình duyệt: {cookie_browser}")
    else:
        from core.studio.config import load_studio_config

        default_cookie = str(load_studio_config().get("default_cookies_file") or "").strip()
        if default_cookie and Path(default_cookie).is_file():
            ydl_opts["cookiefile"] = default_cookie

    try:
        with yt_dlp.YoutubeDL(ydl_opts) as ydl:
            info = ydl.extract_info(url, download=True)
            if not info:
                raise DownloadError("yt-dlp không trích xuất được thông tin video.")
            requested = info.get("requested_downloads") or []
            filepath = None
            if requested and requested[0].get("filepath"):
                filepath = Path(requested[0]["filepath"])
            else:
                filepath = Path(ydl.prepare_filename(info))
                if not filepath.is_file():
                    mp4_alt = filepath.with_suffix(".mp4")
                    if mp4_alt.is_file():
                        filepath = mp4_alt
            if not filepath or not filepath.is_file():
                matches = sorted(
                    input_dir.glob(f"link_{job_tag}_*"),
                    key=lambda p: p.stat().st_mtime,
                    reverse=True,
                )
                if matches:
                    filepath = matches[0]
            if not filepath or not filepath.is_file():
                raise DownloadError("Tải xong nhưng không tìm thấy file đầu ra trong storage/input/.")
            meta = {
                "title": info.get("title") or filepath.stem,
                "duration": float(info.get("duration") or 0.0),
                "extractor": info.get("extractor_key") or "unknown",
                "webpage_url": info.get("webpage_url") or url,
            }
            return filepath, meta
    except DownloadError:
        raise
    except Exception as exc:
        raise DownloadError(_classify_ytdlp_error(str(exc), url)) from exc
