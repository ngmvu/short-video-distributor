"""Transcribe the speech of TikTok / YouTube video links and send it to Telegram.

Usage:
    python -m core.link_transcriber https://vt.tiktok.com/ZSp4Stubm/ [more links] --send-telegram
"""
from __future__ import annotations

import argparse
import html
import logging
import os
import re
import threading
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

import requests

from core.config import ROOT_DIR, STORAGE_DIR, get_setting
from core.storage import read_json
from core.transcription import TRANSCRIPT_DIR, load_whisper_model, transcribe_media

# Child logger: "/log" on Telegram filters transcription lines by this name.
LOGGER = logging.getLogger("short_video_distributor.thoai_hot")

DOWNLOAD_DIR = STORAGE_DIR / "downloads" / "link_transcribe"
MAX_DOWNLOAD_BYTES = 1024 * 1024 * 1024
MAX_LINKS_PER_REQUEST = 10
TELEGRAM_TEXT_LIMIT = 3900
# TikTok exposes the post's linked "sound" (often background music) as format_id "audio";
# it is not the video's own soundtrack, so skip it and fall back to the video file.
# Facebook Reels only expose muxed "sd"/"hd" mp4s whose codecs yt-dlp leaves unknown (None), which
# the [acodec!=none] filters skip — so plain "best" comes last.
AUDIO_FORMAT = "bestaudio[format_id!=audio]/best[acodec!=none][vcodec!=none]/best[acodec!=none]/best"
PLATFORM_LABELS = {"youtube": "YouTube", "tiktok": "TikTok", "facebook": "Facebook"}
# Single Facebook videos/reels: /reel/123, /watch?v=, /<page>/videos/123, /share/r|v/<id>, fb.watch/<id>
_FACEBOOK_VIDEO_PATH = re.compile(r"/(?:reel|reels|videos|watch|share/[rv])(?:/|\?|$)|/video\.php")
_URL_PATTERN = re.compile(r"https?://[^\s<>\"']+")


class TranscribeError(RuntimeError):
    """A step failed with a message that can be shown to the user."""


@dataclass
class VideoInfo:
    platform: str
    url: str
    video_id: str = ""
    title: str = ""
    uploader: str = ""
    view_count: int = 0
    duration: float = 0.0


@dataclass
class TranscriptResult:
    video: VideoInfo
    transcript_path: Path | None = None
    language: str = ""
    segments: list[dict[str, Any]] = field(default_factory=list)
    error: str = ""


# --------------------------------------------------------------------------- links


def video_platform(url: str) -> str | None:
    """Return "tiktok"/"youtube"/"facebook" for a single-video link, otherwise None."""
    parts = urlsplit(url)
    host = (parts.hostname or "").lower()
    path = parts.path
    if host == "fb.watch" and path.strip("/"):
        return "facebook"
    if host in {"fb.com", "www.fb.com"} or host == "facebook.com" or host.endswith(".facebook.com"):
        return "facebook" if _FACEBOOK_VIDEO_PATH.search(path + ("?" if parts.query else "")) else None
    if host.endswith("tiktok.com"):
        if "/video/" in path or host.startswith(("vm.", "vt.")) or path.startswith("/t/"):
            return "tiktok"
        return None
    if host == "youtu.be" or (
        host.endswith("youtube.com") and path.startswith(("/watch", "/shorts/"))
    ):
        return "youtube"
    return None


def extract_video_links(text: str) -> tuple[list[str], list[str]]:
    """Split the URLs found in text into (supported video links, ignored links)."""
    links: list[str] = []
    ignored: list[str] = []
    for raw in _URL_PATTERN.findall(text):
        url = raw.rstrip(".,;)")
        if video_platform(url) is None:
            ignored.append(url)
        elif url not in links:
            links.append(url)
    return links, ignored


def is_only_links(text: str) -> bool:
    """True when the message consists only of URLs (used to auto-detect a pasted link)."""
    tokens = text.split()
    return bool(tokens) and all(_URL_PATTERN.fullmatch(token.rstrip(".,;)")) for token in tokens)


# --------------------------------------------------------------------------- download


def _yt_dlp() -> Any:
    try:
        import yt_dlp
    except ImportError as exc:
        raise TranscribeError(
            "yt-dlp chưa được cài. Chạy: python -m pip install -r requirements.txt"
        ) from exc
    return yt_dlp


def _cookie_file(platform: str = "") -> Path | None:
    """FACEBOOK_COOKIES_FILE for Facebook links (falls back to YTDLP_COOKIES_FILE)."""
    keys = ["FACEBOOK_COOKIES_FILE", "YTDLP_COOKIES_FILE"] if platform == "facebook" else ["YTDLP_COOKIES_FILE"]
    for key in keys:
        value = os.getenv(key, "").strip()
        if not value:
            continue
        path = Path(value).expanduser()
        path = path if path.is_absolute() else ROOT_DIR / path
        if path.is_file():
            return path
        LOGGER.warning("%s không tồn tại: %s", key, path)
    return None


def _base_options(platform: str = "") -> dict[str, Any]:
    options: dict[str, Any] = {"quiet": True, "no_warnings": True, "noprogress": True}
    cookies = _cookie_file(platform)
    if cookies:
        options["cookiefile"] = str(cookies)
    return options


_FACEBOOK_LOGIN_HINTS = ("login", "log in", "logged-in", "registered users", "cannot parse data", "checkpoint")


def _download_error_text(exc: Exception, platform: str = "") -> str:
    text = str(exc).replace("ERROR: ", "")
    if "confirm you" in text and "not a bot" in text:
        return (
            "YouTube yêu cầu đăng nhập cho IP này. Xuất cookies YouTube của bạn ra file "
            "cookies.txt và đặt YTDLP_COOKIES_FILE trong .env (xem README)."
        )
    if platform == "facebook" and any(hint in text.lower() for hint in _FACEBOOK_LOGIN_HINTS):
        has_cookies = _cookie_file("facebook") is not None
        return (
            "Video này không công khai (Facebook chỉ cho người đã đăng nhập / bạn bè / thành viên nhóm xem). "
            "Hãy dùng link video công khai của Trang (Page), hoặc nếu bắt buộc thì đặt FACEBOOK_COOKIES_FILE trong .env."
            if not has_cookies else
            "Facebook từ chối dù đã có cookies: cookies có thể đã hết hạn / bị đăng xuất, "
            "hoặc video ở chế độ riêng tư. Xuất lại cookies mới."
        )
    return text.split(" Use --cookies")[0][:300]


def download_audio(url: str, download_dir: Path = DOWNLOAD_DIR) -> tuple[Path, dict[str, Any]]:
    """Download one video's soundtrack. Returns (file path, yt-dlp info)."""
    yt_dlp = _yt_dlp()
    download_dir.mkdir(parents=True, exist_ok=True)
    platform = video_platform(url) or ""
    options = {
        **_base_options(platform),
        "noplaylist": True,
        "format": AUDIO_FORMAT,
        "max_filesize": MAX_DOWNLOAD_BYTES,
        "outtmpl": str(download_dir / "%(extractor_key)s_%(id)s.%(ext)s"),
        "restrictfilenames": True,
        "overwrites": False,
    }
    try:
        with yt_dlp.YoutubeDL(options) as ydl:
            info = ydl.extract_info(url, download=True)
    except yt_dlp.utils.DownloadError as exc:
        raise TranscribeError(f"Không tải được video: {_download_error_text(exc, platform)}") from exc
    downloads = info.get("requested_downloads") or []
    path = Path(downloads[0]["filepath"]) if downloads else Path(ydl.prepare_filename(info))
    if not path.is_file():
        raise TranscribeError("Video vượt giới hạn dung lượng hoặc không có âm thanh.")
    LOGGER.info(
        "Đã tải %s: format=%s (audio %s), %.1f MB.",
        url,
        info.get("format_id"),
        info.get("acodec"),
        path.stat().st_size / 1024 / 1024,
    )
    return path, info


# H.264 + AAC in MP4 first (what Telegram / Facebook / TikTok / YouTube all accept), else the best
# stream pair merged into MP4, else any single file (remuxed to MP4 below).
_H264 = "[vcodec~='^(avc|h264)']"  # YouTube says avc1…, TikTok says h264 / h265
VIDEO_FORMAT = (
    f"bv*[ext=mp4]{_H264}+ba[ext=m4a]/b[ext=mp4]{_H264}/b{_H264}/"
    "bv*[ext=mp4]+ba[ext=m4a]/b[ext=mp4]/bv*+ba/b"
)


def ensure_ios_compatible_mp4(path: Path) -> Path:
    """Ensure an MP4 uses H.264 (yuv420p) + AAC + faststart so iPhone Photos can save it from Telegram.

    Facebook Reels frequently serve VP9 or AV1 inside MP4, which Telegram can play in-app but iOS
    Photos refuses to save. Already-compatible files (h264/yuv420p + aac) are returned untouched.
    """
    import json
    import subprocess

    path = Path(path)
    if not path.is_file() or path.stat().st_size == 0:
        return path
    try:
        probe = subprocess.run(
            [
                "ffprobe", "-v", "error",
                "-show_entries", "stream=codec_type,codec_name,pix_fmt",
                "-of", "json", str(path),
            ],
            capture_output=True, text=True, timeout=30,
        )
        if probe.returncode != 0:
            return path
        streams = json.loads(probe.stdout or "{}").get("streams") or []
    except (OSError, subprocess.SubprocessError, ValueError):
        return path

    v_stream = next((s for s in streams if s.get("codec_type") == "video"), None)
    a_stream = next((s for s in streams if s.get("codec_type") == "audio"), None)
    if v_stream is None:
        return path

    v_codec = str(v_stream.get("codec_name") or "").lower()
    pix_fmt = str(v_stream.get("pix_fmt") or "").lower()
    a_codec = str(a_stream.get("codec_name") or "").lower() if a_stream else ""
    v_ok = v_codec == "h264" and pix_fmt == "yuv420p"
    a_ok = (a_stream is None) or (a_codec == "aac")
    if v_ok and a_ok:
        return path

    tmp = path.with_name(f"{path.stem}.ios.part.mp4")
    cmd = ["ffmpeg", "-v", "error", "-y", "-i", str(path), "-map", "0:v:0", "-map", "0:a?"]
    if v_ok:
        cmd += ["-c:v", "copy"]
    else:
        cmd += ["-c:v", "libx264", "-preset", "fast", "-crf", "18", "-pix_fmt", "yuv420p"]
    if a_ok:
        cmd += ["-c:a", "copy"]
    else:
        cmd += ["-c:a", "aac", "-b:a", "192k"]
    cmd += ["-movflags", "+faststart", str(tmp)]
    try:
        LOGGER.info(
            "Chuyển codec video %s (%s/%s, audio=%s) sang H.264/AAC để lưu được về iPhone…",
            path.name, v_codec or "?", pix_fmt or "?", a_codec or "none",
        )
        proc = subprocess.run(cmd, capture_output=True, timeout=600)
        if proc.returncode == 0 and tmp.is_file() and tmp.stat().st_size > 0:
            tmp.replace(path)
            LOGGER.info("Đã chuyển %s sang H.264/AAC thành công (%.1f MB).", path.name, path.stat().st_size / 1024 / 1024)
        else:
            LOGGER.warning("Chuyển H.264 cho %s thất bại: %s", path.name, proc.stderr.decode(errors="replace")[-250:])
    except (OSError, subprocess.SubprocessError) as exc:
        LOGGER.warning("Không chuyển được H.264 cho %s: %s", path.name, exc)
    finally:
        tmp.unlink(missing_ok=True)
    return path


def download_video(url: str, download_dir: Path) -> tuple[Path, dict[str, Any]]:
    """Download the whole video (picture + sound) of a Reel / TikTok / Shorts link as .mp4.
    Returns (file path, yt-dlp info)."""
    yt_dlp = _yt_dlp()
    download_dir.mkdir(parents=True, exist_ok=True)
    platform = video_platform(url) or ""
    options = {
        **_base_options(platform),
        "noplaylist": True,
        "format": VIDEO_FORMAT,
        "merge_output_format": "mp4",
        "postprocessors": [{"key": "FFmpegVideoRemuxer", "preferedformat": "mp4"}],
        "max_filesize": MAX_DOWNLOAD_BYTES,
        "outtmpl": str(download_dir / "link_%(extractor_key)s_%(id)s.%(ext)s"),
        "restrictfilenames": True,
        "overwrites": False,
    }
    try:
        with yt_dlp.YoutubeDL(options) as ydl:
            info = ydl.extract_info(url, download=True)
    except yt_dlp.utils.DownloadError as exc:
        raise TranscribeError(f"Không tải được video: {_download_error_text(exc, platform)}") from exc
    if not isinstance(info, dict):
        raise TranscribeError("Link này không có video để tải.")
    downloads = info.get("requested_downloads") or []
    path = Path(downloads[0]["filepath"]) if downloads and downloads[0].get("filepath") else None
    if path is None or not path.is_file():
        guess = Path(ydl.prepare_filename(info)).with_suffix(".mp4")
        path = guess if guess.is_file() else None
    if path is None or path.stat().st_size == 0:
        raise TranscribeError("Video vượt giới hạn dung lượng (1 GB) hoặc tải về bị rỗng.")
    path = ensure_ios_compatible_mp4(path)
    LOGGER.info(
        "Đã tải video %s: format=%s, %.1f MB → %s",
        url, info.get("format_id"), path.stat().st_size / 1024 / 1024, path.name,
    )
    return path, info


# --------------------------------------------------------------------------- pipeline

_model_cache: dict[str, Any] = {}
_model_lock = threading.Lock()


def get_whisper_model(model_size: str) -> Any:
    with _model_lock:
        if model_size not in _model_cache:
            LOGGER.info("Đang nạp model Whisper '%s'…", model_size)
            _model_cache[model_size] = load_whisper_model(model_size)
        return _model_cache[model_size]


def release_whisper_models() -> None:
    """Free cached Whisper models after a batch so idle bot processes don't hold ~500MB+ of RAM."""
    if (os.getenv("WHISPER_KEEP_LOADED") or "false").strip().lower() in {"1", "true", "yes", "on"}:
        return
    import gc

    with _model_lock:
        if _model_cache:
            _model_cache.clear()
            gc.collect()


def _apply_info(video: VideoInfo, info: dict[str, Any]) -> None:
    video.video_id = str(info.get("id") or video.video_id)
    video.title = str(info.get("title") or video.title).strip()
    video.uploader = str(info.get("uploader") or info.get("channel") or video.uploader).strip()
    video.view_count = int(info.get("view_count") or video.view_count or 0)
    video.duration = float(info.get("duration") or video.duration or 0)


def transcribe_link(
    url: str,
    model: Any,
    model_size: str,
    language: str | None,
    download_dir: Path = DOWNLOAD_DIR,
    output_dir: Path = TRANSCRIPT_DIR,
) -> TranscriptResult:
    video = VideoInfo(platform=video_platform(url) or "tiktok", url=url)
    result = TranscriptResult(video=video)
    try:
        media_path, info = download_audio(url, download_dir)
        _apply_info(video, info)
        try:
            active_model = model if model is not None else get_whisper_model(model_size)
            result.transcript_path = transcribe_media(
                active_model,
                media_path,
                url,
                model_size,
                language,
                output_dir,
                extra={
                    "platform": video.platform,
                    "video_id": video.video_id,
                    "title": video.title,
                    "uploader": video.uploader,
                    "view_count": video.view_count,
                },
            )
        finally:
            media_path.unlink(missing_ok=True)
        payload = read_json(result.transcript_path, {})
        result.language = str(payload.get("language") or "")
        result.segments = list(payload.get("segments") or [])
        LOGGER.info(
            "Whisper xong %s:%s: %d đoạn thoại, ngôn ngữ %s, dài %ss.",
            video.platform,
            video.video_id,
            len(result.segments),
            result.language,
            payload.get("duration_seconds"),
        )
    except TranscribeError as exc:
        result.error = str(exc)
        LOGGER.warning("Bỏ qua %s: %s", url, exc)
    except Exception as exc:  # noqa: BLE001 - report every per-video failure to the user
        LOGGER.exception("Bóc thoại thất bại cho %s", url)
        result.error = f"{type(exc).__name__}: {exc}"[:300]
    return result


def transcribe_links(
    links: list[str],
    model_size: str | None = None,
    language: str | None = "vi",
    model: Any | None = None,
    download_dir: Path = DOWNLOAD_DIR,
    output_dir: Path = TRANSCRIPT_DIR,
) -> list[TranscriptResult]:
    if not links:
        return []
    model_size = model_size or get_setting("WHISPER_MODEL", "base") or "base"
    results = []
    try:
        for index, url in enumerate(links, 1):
            LOGGER.info("Bóc thoại %d/%d: %s", index, len(links), url)
            results.append(
                transcribe_link(url, model, model_size, language, download_dir, output_dir)
            )
    finally:
        if model is None:
            release_whisper_models()
    return results


# --------------------------------------------------------------------------- Telegram output


def _clock(seconds: float) -> str:
    seconds = int(seconds or 0)
    return f"{seconds // 60}:{seconds % 60:02d}"


def _compact_number(value: int) -> str:
    for size, suffix in ((1_000_000_000, "B"), (1_000_000, "M"), (1_000, "K")):
        if value >= size:
            return f"{value / size:.1f}".rstrip("0").rstrip(".") + suffix
    return str(value)


def format_result_messages(result: TranscriptResult, index: int = 1) -> list[str]:
    """HTML Telegram messages for one video, split to stay under the message size limit."""
    video = result.video
    label = PLATFORM_LABELS.get(video.platform, video.platform)
    title = html.escape((video.title or video.url)[:200])
    meta = []
    if video.view_count:
        meta.append(f"👁 {_compact_number(video.view_count)} lượt xem")
    if video.duration:
        meta.append(f"⏱ {_clock(video.duration)}")
    if video.uploader:
        meta.append(f"👤 {html.escape(video.uploader[:60])}")
    header = [f"🎵 <b>#{index} [{label}] {title}</b>"]
    if meta:
        header.append(" · ".join(meta))
    header.append(f'🔗 <a href="{html.escape(video.url, quote=True)}">Xem video</a>')

    if result.error:
        header.append(f"❌ {html.escape(result.error)}")
        return ["\n".join(header)]

    lines = [
        f"<code>[{_clock(segment.get('start', 0))}]</code> {html.escape(str(segment.get('text', '')))}"
        for segment in result.segments
        if str(segment.get("text", "")).strip()
    ]
    if not lines:
        header.append("🔇 <i>Không nghe thấy lời thoại (có thể chỉ có nhạc).</i>")
        return ["\n".join(header)]

    header.append("💬 <b>Lời thoại:</b>")
    messages: list[str] = []
    current = "\n".join(header)
    for line in lines:
        if len(current) + len(line) + 1 > TELEGRAM_TEXT_LIMIT:
            messages.append(current)
            current = f"💬 <i>(tiếp #{index})</i>"
        current += "\n" + line
    messages.append(current)
    return messages


def build_telegram_messages(results: list[TranscriptResult]) -> list[str]:
    messages: list[str] = []
    for index, result in enumerate(results, 1):
        messages.extend(format_result_messages(result, index))
    ok = sum(1 for result in results if not result.error)
    messages.append(f"✅ <b>Xong:</b> bóc thoại {ok}/{len(results)} video.")
    return messages


def send_messages_sync(messages: list[str]) -> None:
    token = get_setting("TELEGRAM_BOT_TOKEN")
    chat_id = get_setting("TELEGRAM_CHAT_ID")
    for text in messages:
        response = requests.post(
            f"https://api.telegram.org/bot{token}/sendMessage",
            data={
                "chat_id": chat_id,
                "text": text,
                "parse_mode": "HTML",
                "disable_web_page_preview": "true",
            },
            timeout=60,
        )
        response.raise_for_status()


# --------------------------------------------------------------------------- CLI


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(
        description="Bóc lời thoại từ link video TikTok/YouTube bằng Whisper, gửi lên Telegram."
    )
    parser.add_argument("links", nargs="+", help="Một hoặc nhiều link video TikTok/YouTube.")
    parser.add_argument("--model", default=None, help="Whisper model (mặc định WHISPER_MODEL hoặc small).")
    parser.add_argument("--language", default="vi", help="Mã ngôn ngữ, hoặc 'auto'.")
    parser.add_argument("--send-telegram", action="store_true", help="Gửi kết quả lên Telegram.")
    args = parser.parse_args(argv)
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(message)s")

    links, ignored = extract_video_links(" ".join(args.links))
    for url in ignored:
        LOGGER.warning("Bỏ qua link không phải video TikTok/YouTube: %s", url)
    if not links:
        parser.error("Không có link video TikTok/YouTube hợp lệ.")
    language = None if args.language.lower() == "auto" else args.language
    results = transcribe_links(links[:MAX_LINKS_PER_REQUEST], model_size=args.model, language=language)
    messages = build_telegram_messages(results)
    if args.send_telegram:
        send_messages_sync(messages)
    for message in messages:
        print(re.sub(r"<[^>]+>", "", html.unescape(message)), end="\n\n")


if __name__ == "__main__":
    main()
