"""Remove the visible Gemini/Veo sparkle (✦) from a downloaded Flow video, without cropping.

The sparkle is a fixed, semi-transparent white overlay: watermarked = a·255 + (1 − a)·original,
with a per-pixel opacity map `a` (≈0.29 inside the star, anti-aliased edge, slight dark halo).
Knowing `a`, the original pixels are recovered exactly: original = (watermarked − a·255) / (1 − a)
("reverse alpha blending"). Video compression smears the star's outline a little, so a 2–3 px band
along the edge is then filled from the restored pixels around it.

The opacity maps in assets/watermarks/ were measured from ~5000 frames of real Flow downloads
(1080×1920 and 720×1280). Other sizes (e.g. 4K) reuse the nearest map scaled, and the exact
position is always found by template matching, so a few pixels of drift between sizes is fine.
Only the region around the logo goes through Python; ffmpeg overlays it back onto the video.
"""
from __future__ import annotations

import json
import logging
import os
import subprocess
from dataclasses import dataclass
from fractions import Fraction
from pathlib import Path

import numpy as np

from core.config import ASSETS_DIR, ROOT_DIR

LOGGER = logging.getLogger("short_video_distributor.watermark")
WATERMARKS_DIR = ASSETS_DIR / "watermarks"
LOGO_LEVEL = 255.0
# Calibrated profiles: (width, height) -> (mask file, top-left of the mask in the frame).
PROFILES: dict[tuple[int, int], tuple[str, tuple[int, int]]] = {
    (1080, 1920): ("gemini_sparkle_1080x1920.npy", (858, 1698)),
    (720, 1280): ("gemini_sparkle_720x1280.npy", (572, 1132)),
}
MIN_MATCH_SCORE = 0.4  # normalized cross-correlation of the mask with the mean frame
NOLOGO_SUFFIX = "-nologo"


class WatermarkError(RuntimeError):
    """The video could not be processed (bad file, ffmpeg failure, logo not found)."""


@dataclass
class RemovalResult:
    output: Path
    x: int
    y: int
    score: float
    frames: int
    width: int
    height: int


@dataclass
class _VideoInfo:
    width: int
    height: int
    fps: str


def _probe(path: Path) -> _VideoInfo:
    try:
        out = subprocess.run(
            ["ffprobe", "-v", "error", "-select_streams", "v:0", "-show_entries",
             "stream=width,height,r_frame_rate", "-of", "json", str(path)],
            capture_output=True, text=True, check=True, timeout=60,
        ).stdout
        stream = json.loads(out)["streams"][0]
        return _VideoInfo(int(stream["width"]), int(stream["height"]), str(stream["r_frame_rate"]))
    except (subprocess.SubprocessError, OSError, KeyError, IndexError, ValueError) as exc:
        raise WatermarkError(f"Không đọc được thông tin video: {path.name}") from exc


def _resize(mask: np.ndarray, size: int) -> np.ndarray:
    """Bilinear resize of a square map to size×size."""
    src = mask.shape[0]
    coords = (np.arange(size) + 0.5) * src / size - 0.5
    lo = np.clip(np.floor(coords).astype(int), 0, src - 1)
    hi = np.clip(lo + 1, 0, src - 1)
    t = np.clip(coords - lo, 0, 1)
    rows = mask[lo] * (1 - t)[:, None] + mask[hi] * t[:, None]
    return (rows[:, lo] * (1 - t)[None, :] + rows[:, hi] * t[None, :]).astype(np.float32)


def _mask_for(width: int, height: int) -> tuple[np.ndarray, int, int]:
    """Opacity map and its expected top-left corner for this frame size (portrait or landscape)."""
    if (width, height) in PROFILES:
        name, (x, y) = PROFILES[(width, height)]
        return np.load(WATERMARKS_DIR / name), x, y
    short_side = min(width, height)
    ref_w, ref_h = min(PROFILES, key=lambda size: abs(min(size) - short_side))
    name, (ref_x, ref_y) = PROFILES[(ref_w, ref_h)]
    ref = np.load(WATERMARKS_DIR / name)
    scale = short_side / min(ref_w, ref_h)
    size = max(8, int(round(ref.shape[0] * scale / 2)) * 2)
    # The Gemini sparkle stays anchored at a fixed distance from the bottom-right corner scaled by short_side
    right_margin = (ref_w - (ref_x + ref.shape[1])) * scale
    bottom_margin = (ref_h - (ref_y + ref.shape[0])) * scale
    x = int(round(width - right_margin - size))
    y = int(round(height - bottom_margin - size))
    return _resize(ref, size), max(0, x), max(0, y)


def _box_sum(values: np.ndarray, radius: int) -> np.ndarray:
    """Sum over a (2r+1)² window around each pixel (zero padding)."""
    pad = ((radius + 1, radius), (radius + 1, radius)) + ((0, 0),) * (values.ndim - 2)
    c = np.pad(values, pad).cumsum(0).cumsum(1)
    k = 2 * radius + 1
    return c[k:, k:] - c[:-k, k:] - c[k:, :-k] + c[:-k, :-k]


def _grow(mask: np.ndarray, steps: int, shrink: bool = False) -> np.ndarray:
    for _ in range(steps):
        p = np.pad(mask, 1, constant_values=shrink)
        neighbours = [p[1:-1, 1:-1], p[:-2, 1:-1], p[2:, 1:-1], p[1:-1, :-2], p[1:-1, 2:]]
        mask = np.logical_and.reduce(neighbours) if shrink else np.logical_or.reduce(neighbours)
    return mask


def _locate(mean_luma: np.ndarray, mask: np.ndarray) -> tuple[int, int, float]:
    """Best top-left offset of `mask` inside the search window, by normalized cross-correlation."""
    size = mask.shape[0]
    template = mask - mask.mean()
    template /= np.linalg.norm(template) or 1.0
    best = (0, 0, -1.0)
    for dy in range(mean_luma.shape[0] - size + 1):
        for dx in range(mean_luma.shape[1] - size + 1):
            patch = mean_luma[dy:dy + size, dx:dx + size]
            patch = patch - patch.mean()
            norm = np.linalg.norm(patch)
            if norm < 1e-6:
                continue
            score = float((patch * template).sum() / norm)
            if score > best[2]:
                best = (dx, dy, score)
    return best


def _read_frames(src: Path, x: int, y: int, w: int, h: int) -> np.ndarray:
    try:
        raw = subprocess.run(
            ["ffmpeg", "-v", "error", "-i", str(src), "-vf", f"format=rgb24,crop={w}:{h}:{x}:{y}",
             "-f", "rawvideo", "-pix_fmt", "rgb24", "-"],
            capture_output=True, check=True,
        ).stdout
    except subprocess.CalledProcessError as exc:
        raise WatermarkError(f"ffmpeg không đọc được video: {exc.stderr.decode(errors='replace')[-300:]}") from exc
    frames = np.frombuffer(raw, np.uint8)
    if frames.size < w * h * 3:
        raise WatermarkError("Video không có khung hình nào.")
    return frames[: frames.size // (w * h * 3) * (w * h * 3)].reshape(-1, h, w, 3)


def default_output(src: Path) -> Path:
    return src.with_name(f"{src.stem}{NOLOGO_SUFFIX}{src.suffix or '.mp4'}")


@dataclass
class _Logo:
    info: _VideoInfo
    mask: np.ndarray  # opacity map, size×size
    x: int  # exact top-left of the mask in the frame
    y: int
    score: float
    window: np.ndarray  # frames × win × win × 3 around the logo
    win_x: int
    win_y: int


def _find_logo(src: Path, force: bool) -> _Logo:
    """Locate the sparkle by template matching near its usual spot (bottom-right)."""
    if not src.is_file():
        raise WatermarkError(f"Không tìm thấy file: {src}")
    info = _probe(src)
    mask, guess_x, guess_y = _mask_for(info.width, info.height)
    size = mask.shape[0]
    margin = max(6, info.width // 100)
    # Even window origin, so rounding the match down to even never leaves the window.
    win_x = max(0, min(guess_x - margin, info.width - size - 2 * margin)) & ~1
    win_y = max(0, min(guess_y - margin, info.height - size - 2 * margin)) & ~1
    win = size + 2 * margin
    if win > min(info.width, info.height):
        raise WatermarkError(f"Video quá nhỏ ({info.width}×{info.height}).")

    window = _read_frames(src, win_x, win_y, win, win)
    mean_luma = window.astype(np.float32).mean(axis=(0, 3))
    dx, dy, score = _locate(mean_luma, np.maximum(mask, 0))
    LOGGER.info("Logo Gemini: %s %dx%d, vị trí (%d,%d), độ khớp %.2f",
                src.name, info.width, info.height, win_x + dx, win_y + dy, score)
    if score < MIN_MATCH_SCORE and not force:
        raise WatermarkError(
            f"Không thấy logo ✦ ở góc dưới phải (độ khớp {score:.2f} < {MIN_MATCH_SCORE}). "
            "Có thể video không có logo."
        )
    return _Logo(info, mask, win_x + dx, win_y + dy, score, window, win_x, win_y)


def remove_gemini_watermark(src: str | Path, dst: str | Path | None = None, *, force: bool = False) -> RemovalResult:
    """Write a copy of `src` with the sparkle removed (same size, audio copied).

    Raises WatermarkError when the logo isn't found (score below MIN_MATCH_SCORE) unless `force`.
    """
    src = Path(src)
    dst = Path(dst) if dst else default_output(src)
    logo = _find_logo(src, force)
    info, mask, window, win_x, win_y, score = (
        logo.info, logo.mask, logo.window, logo.win_x, logo.win_y, logo.score
    )
    size = mask.shape[0]

    # x/y even so the RGB patch lines up with yuv420 chroma when overlaid back.
    x, y = logo.x & ~1, logo.y & ~1
    mask = np.roll(mask, (logo.y - y, logo.x - x), axis=(0, 1))
    rx, ry = x - win_x, y - win_y
    roi = window[:, ry:ry + size, rx:rx + size].astype(np.float32)

    alpha = mask[None, ..., None]
    restored = (roi - alpha * LOGO_LEVEL) / (1 - alpha)
    scale = info.width / 1080
    band_width = max(1, round(2 * scale))
    core = mask > 0.15
    band = _grow(core, band_width) & ~_grow(core, band_width, shrink=True)
    keep = (~band).astype(np.float32)
    radius = max(2, round(4 * scale))
    weight = np.maximum(_box_sum(keep, radius), 1e-3)[..., None]
    for i in range(restored.shape[0]):
        fill = _box_sum(restored[i] * keep[..., None], radius) / weight
        restored[i][band] = fill[band]
    patch = np.clip(restored, 0, 255).round().astype(np.uint8)

    crf = os.getenv("WATERMARK_CRF", "16")
    tmp = dst.with_name(dst.stem + ".part" + dst.suffix)
    fps = str(Fraction(info.fps)) if info.fps and info.fps != "0/0" else "24"
    cmd = [
        "ffmpeg", "-v", "error", "-y", "-i", str(src),
        "-f", "rawvideo", "-pix_fmt", "rgb24", "-s", f"{size}x{size}", "-r", fps, "-i", "-",
        "-filter_complex", f"[0:v][1:v]overlay={x}:{y}:eof_action=pass:format=auto[v]",
        "-map", "[v]", "-map", "0:a?", "-c:v", "libx264", "-crf", crf, "-preset", "medium",
        "-pix_fmt", "yuv420p", "-c:a", "copy", "-movflags", "+faststart", str(tmp),
    ]
    try:
        proc = subprocess.run(cmd, input=patch.tobytes(), capture_output=True)
        if proc.returncode != 0:
            raise WatermarkError(f"ffmpeg ghi video lỗi: {proc.stderr.decode(errors='replace')[-300:]}")
        tmp.replace(dst)
    finally:
        tmp.unlink(missing_ok=True)
    return RemovalResult(dst, x, y, score, int(patch.shape[0]), info.width, info.height)


# ---------------------------------------------------------------------------------------------
# Cover the sparkle with a sticker instead of removing it
# ---------------------------------------------------------------------------------------------

STICKER_SUFFIX = "-sticker"
DEFAULT_STICKER = ASSETS_DIR / "stickers" / "sticker_khi_chu.png"
STICKER_OPAQUE = 0.98  # sticker alpha that counts as fully covering a logo pixel


@dataclass
class StickerResult:
    output: Path
    x: int  # sticker top-left in the frame
    y: int
    sticker_width: int
    sticker_height: int
    logo_x: int
    logo_y: int
    score: float
    width: int
    height: int


def sticker_file() -> Path:
    """LOGO_STICKER_FILE (.env) or the bundled khỉ & chú sticker."""
    configured = os.getenv("LOGO_STICKER_FILE", "").strip()
    if configured:
        path = Path(configured).expanduser()
        path = path if path.is_absolute() else ROOT_DIR / path
        if path.is_file():
            return path
        LOGGER.warning("LOGO_STICKER_FILE không tồn tại: %s — dùng nhãn dán mặc định.", path)
    return DEFAULT_STICKER


def sticker_output(src: Path) -> Path:
    return src.with_name(f"{src.stem}{STICKER_SUFFIX}{src.suffix or '.mp4'}")


def _read_rgba(path: Path) -> np.ndarray:
    try:
        size = subprocess.run(
            ["ffprobe", "-v", "error", "-select_streams", "v:0", "-show_entries", "stream=width,height",
             "-of", "csv=p=0", str(path)], capture_output=True, text=True, check=True, timeout=60,
        ).stdout.strip().split(",")
        w, h = int(size[0]), int(size[1])
        raw = subprocess.run(
            ["ffmpeg", "-v", "error", "-i", str(path), "-frames:v", "1", "-f", "rawvideo", "-pix_fmt", "rgba", "-"],
            capture_output=True, check=True, timeout=60,
        ).stdout
        return np.frombuffer(raw, np.uint8)[: w * h * 4].reshape(h, w, 4)
    except (subprocess.SubprocessError, OSError, ValueError, IndexError) as exc:
        raise WatermarkError(f"Không đọc được ảnh nhãn dán: {path.name}") from exc


def _resize_2d(img: np.ndarray, height: int, width: int) -> np.ndarray:
    """Bilinear resize of a 2-D map."""
    def axis(src: int, dst: int) -> tuple[np.ndarray, np.ndarray, np.ndarray]:
        coords = (np.arange(dst) + 0.5) * src / dst - 0.5
        lo = np.clip(np.floor(coords).astype(int), 0, src - 1)
        return lo, np.clip(lo + 1, 0, src - 1), np.clip(coords - lo, 0, 1)

    ylo, yhi, ty = axis(img.shape[0], height)
    xlo, xhi, tx = axis(img.shape[1], width)
    rows = img[ylo] * (1 - ty)[:, None] + img[yhi] * ty[:, None]
    return rows[:, xlo] * (1 - tx)[None, :] + rows[:, xhi] * tx[None, :]


def _uncovered_counts(holes: np.ndarray, logo: np.ndarray) -> np.ndarray:
    """For every top-left offset (oy, ox) of `logo` inside `holes`: how many logo pixels land on a hole."""
    sh, sw = holes.shape
    lh, lw = logo.shape
    fh, fw = sh + lh, sw + lw
    corr = np.fft.irfft2(
        np.fft.rfft2(holes.astype(np.float32), (fh, fw)) * np.conj(np.fft.rfft2(logo.astype(np.float32), (fh, fw))),
        (fh, fw),
    )
    return np.rint(corr[: sh - lh + 1, : sw - lw + 1])


def fit_sticker(
    alpha: np.ndarray, logo: np.ndarray, logo_x: int, logo_y: int, frame_w: int, frame_h: int,
    scale: float = 1.0,
) -> tuple[int, int, int, int]:
    """Smallest sticker size (× `scale`) and its position that fully covers every logo pixel.

    alpha: sticker opacity 0..1 (h×w); logo: bool map of the logo pixels at (logo_x, logo_y).
    Returns (x, y, width, height) of the sticker in the frame, kept inside the frame.
    """
    lh, lw = logo.shape
    aspect = alpha.shape[1] / alpha.shape[0]
    min_height: int | None = None
    height = max(lh, lw) & ~1
    while height <= frame_h:
        width = int(round(height * aspect)) & ~1
        if width > frame_w:
            break
        if min_height is not None and height < min_height * scale:
            height += 2
            continue
        if width >= lw and height >= lh:
            opaque = _grow(_resize_2d(alpha, height, width) >= STICKER_OPAQUE, 1, shrink=True)  # 1 px safety
            bad = _uncovered_counts(~opaque, logo)
            oy, ox = np.mgrid[0: bad.shape[0], 0: bad.shape[1]]
            x, y = logo_x - ox, logo_y - oy
            ok = (bad == 0) & (x >= 0) & (y >= 0) & (x + width <= frame_w) & (y + height <= frame_h)
            if ok.any():
                if min_height is None and scale > 1.0:
                    min_height = height
                    continue
                # among the placements that work, keep the logo nearest the sticker's middle
                dist = (ox + lw / 2 - width / 2) ** 2 + (oy + lh / 2 - height / 2) ** 2
                dist[~ok] = np.inf
                iy, ix = np.unravel_index(int(np.argmin(dist)), dist.shape)
                return int(x[iy, ix]), int(y[iy, ix]), width, height
        height += 2
    raise WatermarkError("Nhãn dán không che kín được logo trong khung hình (thử nhãn dán khác).")


def cover_logo_with_sticker(
    src: str | Path, dst: str | Path | None = None, *, force: bool = False,
    sticker: str | Path | None = None, scale: float | None = None,
) -> StickerResult:
    """Write a copy of `src` with the sparkle hidden under a sticker sized to just cover it.

    LOGO_STICKER_SCALE (.env, default 1.0) makes the sticker bigger than the minimum.
    """
    src = Path(src)
    dst = Path(dst) if dst else sticker_output(src)
    sticker = Path(sticker) if sticker else sticker_file()
    if scale is None:
        try:
            scale = max(1.0, float(os.getenv("LOGO_STICKER_SCALE", "1") or 1))
        except ValueError:
            scale = 1.0
    logo = _find_logo(src, force)
    info = logo.info
    support = _grow(logo.mask > 0.05, 1)  # every pixel the sparkle (and its halo) touches
    rgba = _read_rgba(sticker)
    x, y, w, h = fit_sticker(
        rgba[..., 3].astype(np.float32) / 255.0, support, logo.x, logo.y, info.width, info.height, scale
    )
    LOGGER.info("Che logo bằng nhãn dán %s: %dx%d tại (%d,%d).", sticker.name, w, h, x, y)

    crf = os.getenv("WATERMARK_CRF", "16")
    tmp = dst.with_name(dst.stem + ".part" + dst.suffix)
    cmd = [
        "ffmpeg", "-v", "error", "-y", "-i", str(src), "-i", str(sticker),
        "-filter_complex",
        f"[1:v]scale={w}:{h}:flags=lanczos,format=rgba[s];[0:v][s]overlay={x}:{y}:format=auto[v]",
        "-map", "[v]", "-map", "0:a?", "-c:v", "libx264", "-crf", crf, "-preset", "medium",
        "-pix_fmt", "yuv420p", "-c:a", "copy", "-movflags", "+faststart", str(tmp),
    ]
    try:
        proc = subprocess.run(cmd, capture_output=True)
        if proc.returncode != 0:
            raise WatermarkError(f"ffmpeg ghi video lỗi: {proc.stderr.decode(errors='replace')[-300:]}")
        tmp.replace(dst)
    finally:
        tmp.unlink(missing_ok=True)
    return StickerResult(dst, x, y, w, h, logo.x, logo.y, logo.score, info.width, info.height)


# ---------------------------------------------------------------------------------------------
# Crop the bottom Veo watermark strip (preserving exact W×H aspect ratio)
# ---------------------------------------------------------------------------------------------

CROP_SUFFIX = "-noveo"
DEFAULT_VEO_CROP_PCT = 6.0  # cut 6% from the bottom (~115px on 1080×1920, ~76px on 720×1280)


def veo_crop_pct() -> float:
    raw = os.getenv("VEO_LOGO_CROP_PCT", "").strip()
    if not raw:
        return DEFAULT_VEO_CROP_PCT
    try:
        return max(0.0, min(20.0, float(raw)))
    except ValueError:
        return DEFAULT_VEO_CROP_PCT


def veo_crop_output(src: Path) -> Path:
    return src.with_name(f"{src.stem}{CROP_SUFFIX}{src.suffix or '.mp4'}")


def is_veo_cropped(path: str | Path) -> bool:
    return CROP_SUFFIX in Path(path).stem


def crop_veo_logo(
    src: str | Path,
    dst: str | Path | None = None,
    *,
    crop_pct: float | None = None,
    target_size: tuple[int, int] | None = None,
) -> Path:
    """Cut the bottom Veo watermark off `src` and scale back to exact original W×H (or `target_size`
    when given, e.g. (1080, 1920)) with no black bars and audio copied. Already-cropped files
    (`-noveo`) or crop_pct <= 0 are returned unchanged."""
    src = Path(src)
    pct = veo_crop_pct() if crop_pct is None else max(0.0, min(20.0, float(crop_pct)))
    if pct <= 0 or is_veo_cropped(src):
        return src
    if not src.is_file():
        raise WatermarkError(f"Không tìm thấy file: {src}")
    info = _probe(src)
    if target_size is not None:
        out_w = max(2, int(target_size[0]) & ~1)
        out_h = max(2, int(target_size[1]) & ~1)
    else:
        out_w, out_h = info.width, info.height
    crop_h = max(2, int(round(info.height * (1.0 - pct / 100.0))) & ~1)
    crop_w = max(2, min(info.width, int(round(crop_h * out_w / out_h)) & ~1))
    crop_x = max(0, ((info.width - crop_w) // 2) & ~1)
    dst = Path(dst) if dst else veo_crop_output(src)
    crf = os.getenv("WATERMARK_CRF", "16")
    tmp = dst.with_name(dst.stem + ".part" + dst.suffix)
    vf = f"crop={crop_w}:{crop_h}:{crop_x}:0,scale={out_w}:{out_h}:flags=lanczos"
    cmd = [
        "ffmpeg", "-v", "error", "-y", "-i", str(src),
        "-vf", vf,
        "-map", "0:v:0", "-map", "0:a?",
        "-c:v", "libx264", "-crf", crf, "-preset", "medium",
        "-pix_fmt", "yuv420p", "-c:a", "copy", "-movflags", "+faststart", str(tmp),
    ]
    try:
        proc = subprocess.run(cmd, capture_output=True)
        if proc.returncode != 0:
            raise WatermarkError(f"ffmpeg cắt logo Veo lỗi: {proc.stderr.decode(errors='replace')[-300:]}")
        tmp.replace(dst)
    finally:
        tmp.unlink(missing_ok=True)
    LOGGER.info(
        "Đã cắt %.1f%% đáy bỏ logo Veo (%dx%d → crop %dx%d → %dx%d): %s",
        pct, info.width, info.height, crop_w, crop_h, out_w, out_h, dst.name,
    )
    return dst


# ---------------------------------------------------------------------------------------------
# Cover the corner logo with the ▶ ĐÃ ĐĂNG KÝ 🔔 YouTube subscribe badge (transparent PNG)
# ---------------------------------------------------------------------------------------------

SUBSCRIBE_SUFFIX = "-sub"
DEFAULT_SUBSCRIBE_BADGE = ASSETS_DIR / "stickers" / "subscribe_badge.png"


def subscribe_badge_file() -> Path:
    configured = os.getenv("YOUTUBE_SUBSCRIBE_STICKER", "").strip().strip('"')
    if configured:
        path = Path(configured)
        path = path if path.is_absolute() else ROOT_DIR / path
        if not path.is_file():
            raise WatermarkError(f"Không tìm thấy ảnh nút ĐÃ ĐĂNG KÝ: {path}")
        return path
    if not DEFAULT_SUBSCRIBE_BADGE.is_file():
        raise WatermarkError(f"Thiếu ảnh nút ĐÃ ĐĂNG KÝ: {DEFAULT_SUBSCRIBE_BADGE}")
    return DEFAULT_SUBSCRIBE_BADGE


def subscribe_output(src: Path) -> Path:
    return src.with_name(f"{src.stem}{SUBSCRIBE_SUFFIX}{src.suffix or '.mp4'}")


def cover_logo_with_subscribe(
    src: str | Path,
    dst: str | Path | None = None,
    *,
    force: bool = True,
    badge: str | Path | None = None,
    scale: float | None = None,
) -> StickerResult:
    """Cover the bottom-right Veo/Gemini logo with the transparent '▶ ĐÃ ĐĂNG KÝ 🔔' badge,
    preserving the exact input resolution (e.g. 1080×1920)."""
    src = Path(src)
    if not src.is_file():
        raise WatermarkError(f"Không tìm thấy file: {src}")
    dst = Path(dst) if dst else subscribe_output(src)
    badge_path = Path(badge) if badge else subscribe_badge_file()
    if scale is None:
        try:
            scale = max(0.5, float(os.getenv("YOUTUBE_SUBSCRIBE_SCALE", "1") or 1))
        except ValueError:
            scale = 1.0

    info = _probe(src)
    rgba = _read_rgba(badge_path)
    aspect = rgba.shape[1] / max(1, rgba.shape[0])

    # Default clean YouTube Shorts (9:16) / Landscape (16:9) badge size covering bottom-right logo area
    is_landscape = info.width > info.height
    base_pct = 0.22 if is_landscape else 0.34
    w = max(80, min(info.width - 16, int(round(info.width * base_pct * scale)) & ~1))
    h = max(24, int(round(w / aspect)) & ~1)
    # Anchor near bottom-right corner (higher up on landscape where Gemini/Veo sparkle sits)
    margin_x = max(12, int(round(info.width * (0.025 if is_landscape else 0.02))))
    margin_y = max(12, int(round(info.height * (0.09 if is_landscape else 0.018))))
    x = max(0, info.width - w - margin_x)
    y = max(0, info.height - h - margin_y)
    logo_x, logo_y, score = x, y, 1.0

    # If a Gemini sparkle is detectable, place the solid grey pill (left 78% of badge) directly over it
    try:
        found = _find_logo(src, force=False)
        logo_x, logo_y, score = found.x, found.y, found.score
        support = _grow(found.mask > 0.05, 1)
        ys, xs = np.where(support)
        if len(ys) and len(xs):
            sx1, sx2 = logo_x + int(xs.min()), logo_x + int(xs.max()) + 1
            sy1, sy2 = logo_y + int(ys.min()), logo_y + int(ys.max()) + 1
        else:
            sx1, sy1 = logo_x, logo_y
            sx2, sy2 = logo_x + found.mask.shape[1], logo_y + found.mask.shape[0]
        sw, sh = sx2 - sx1, sy2 - sy1
        if h < sh + 12:
            h = (sh + 14) & ~1
            w = min(info.width - 8, int(round(h * aspect)) & ~1)
        # Center the sparkle inside the solid grey pill (x..x+0.78*w, y..y+h), avoiding the gap before the bell
        pill_w = int(round(w * 0.78))
        scx, scy = (sx1 + sx2) / 2.0, (sy1 + sy2) / 2.0
        x = int(round(scx - pill_w * 0.60))
        y = int(round(scy - h / 2.0))
        # Ensure sparkle bounding box stays strictly inside the pill
        if x > sx1 - 6:
            x = sx1 - 6
        if x + pill_w < sx2 + 6:
            x = sx2 + 6 - pill_w
        if y > sy1 - 4:
            y = sy1 - 4
        if y + h < sy2 + 4:
            y = sy2 + 4 - h
        x = max(0, min(info.width - w, int(x)))
        y = max(0, min(info.height - h, int(y)))
    except WatermarkError:
        if not force:
            raise

    LOGGER.info("Che logo bằng nút ĐÃ ĐĂNG KÝ %s: %dx%d tại (%d,%d).", badge_path.name, w, h, x, y)
    crf = os.getenv("WATERMARK_CRF", "16")
    tmp = dst.with_name(dst.stem + ".part" + dst.suffix)
    cmd = [
        "ffmpeg", "-v", "error", "-y", "-i", str(src), "-i", str(badge_path),
        "-filter_complex",
        f"[1:v]scale={w}:{h}:flags=lanczos,format=rgba[s];[0:v][s]overlay={x}:{y}:format=auto[v]",
        "-map", "[v]", "-map", "0:a?", "-c:v", "libx264", "-crf", crf, "-preset", "medium",
        "-pix_fmt", "yuv420p", "-c:a", "copy", "-movflags", "+faststart", str(tmp),
    ]
    try:
        proc = subprocess.run(cmd, capture_output=True)
        if proc.returncode != 0:
            raise WatermarkError(f"ffmpeg ghi video lỗi: {proc.stderr.decode(errors='replace')[-300:]}")
        tmp.replace(dst)
    finally:
        tmp.unlink(missing_ok=True)
    return StickerResult(dst, x, y, w, h, logo_x, logo_y, score, info.width, info.height)


# ---------------------------------------------------------------- mandatory before publishing

class LogoNotRemovedError(WatermarkError):
    """Neither removing nor covering the sparkle worked — the video must not be published."""


def is_logo_free(path: str | Path) -> bool:
    """A file this module produced (…-nologo / …-sticker / …-sub / …-noveo, also with an outro appended after)."""
    stem = Path(path).stem
    return NOLOGO_SUFFIX in stem or STICKER_SUFFIX in stem or SUBSCRIBE_SUFFIX in stem or CROP_SUFFIX in stem


def ensure_logo_free(src: str | Path, prefer: str = "remove") -> Path:
    """The video to publish, guaranteed without a visible Gemini sparkle ✦.

    Already-clean files are returned as is. Otherwise: the preferred way ("remove" = erase,
    "sticker" = cover with monkey sticker, "subscribe" = cover with ▶ ĐÃ ĐĂNG KÝ 🔔 badge),
    then fallbacks.
    prefer="remove_only" (🧒 kids videos): erase only — never the monkey & man sticker.
    Raises LogoNotRemovedError when nothing worked.
    """
    src = Path(src)
    if is_logo_free(src):
        return src
    if prefer == "subscribe":
        return cover_logo_with_subscribe(src, force=True).output
    if prefer == "remove_only":
        steps = [("remove", False)]
    else:
        steps = [("sticker", False), ("remove", False)] if prefer == "sticker" else [("remove", False), ("sticker", False)]
        steps.append(("sticker", True))
    errors: list[str] = []
    for mode, force in steps:
        try:
            if mode == "remove":
                return remove_gemini_watermark(src).output
            return cover_logo_with_sticker(src, force=force).output
        except WatermarkError as exc:
            label = "xóa" if mode == "remove" else ("che (ép vị trí mặc định)" if force else "che")
            errors.append(f"{label}: {exc}")
            LOGGER.warning("Logo ✦ %s thất bại cho %s: %s", label, src.name, exc)
    raise LogoNotRemovedError(
        "Không xóa / che được logo ✦ nên CHƯA ĐĂNG (" + "; ".join(errors)[:600] + ")."
    )
