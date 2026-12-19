"""🎬 Tạo video bằng Gemini API (Interactions, model gemini-omni) — chạy TRƯỚC Google Flow.

core.flow_runner.generate_video_clips gọi generate_scene_clips trước khi mở trình duyệt:
  • mỗi cảnh = 1 lần gọi client.interactions.create(response_modalities=["video"]) với prompt của
    cảnh + ảnh mẫu cố định của nhân vật trong cảnh (core/assets/characters/<tên>/reference.jpg) +
    giọng nói của nhân vật (profile.json "voice", vd @khi = Fenrir);
  • thử lần lượt mọi key GEMINI_API_KEY, GEMINI_API_KEY1, GEMINI_API_KEY2, … (key hết quota được
    tạm bỏ qua, key sai bị bỏ hẳn);
  • cảnh nào hết key / lỗi thì dừng API, các cảnh còn thiếu để Google Flow làm như cũ.

Cấu hình (.env hoặc storage/runtime_prefs.json):
  VIDEO_ENGINE            api_first (mặc định) | flow (bỏ qua API, chỉ dùng Google Flow)
  OMNI_VIDEO_MODEL        models/gemini-omni-1.2-flash
  OMNI_VIDEO_DURATION     10s
  OMNI_VIDEO_RESOLUTION   720p  (360p | 720p | 1080p | 4k)
  OMNI_VIDEO_TIMEOUT_S    600   (chờ 1 cảnh tối đa bao lâu)
  OMNI_SPEECH_CONFIG      true  (gửi giọng nhân vật qua generation_config.speech_config)
  OMNI_KEY_COOLDOWN_MIN   60    (key hết quota bị bỏ qua bao nhiêu phút)
"""
from __future__ import annotations

import base64
import json
import logging
import os
import re
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable

from core.config import ROOT_DIR, get_runtime_pref

LOGGER = logging.getLogger("short_video_distributor.omni_video")

CHARACTERS_DIR = ROOT_DIR / "core" / "assets" / "characters"
DEFAULT_MODEL = "models/gemini-omni-1.2-flash"
API_VERSION = "v1beta"  # response_modalities only exists in v1beta
ENGINE_API_FIRST = "api_first"
ENGINE_FLOW = "flow"
API_RUN_PROFILE = "Gemini API"

_DEAD_MARKERS = ("PERMISSION_DENIED", "API_KEY_INVALID", "API key not valid", "API key expired")
_EXHAUSTED_MARKERS = ("RESOURCE_EXHAUSTED", "429", "quota", "rate limit", "Too Many Requests",
                      "exceeded", "billing")
_IMAGE_MIME = {".jpg": "image/jpeg", ".jpeg": "image/jpeg", ".png": "image/png", ".webp": "image/webp"}

_POLL_SECONDS = 10
_dead_keys: set[str] = set()
_exhausted_keys: dict[str, float] = {}  # key -> time.monotonic() until which it is skipped
_speech_config_rejected = False


class OmniVideoError(RuntimeError):
    """No key could make the clip (each key's error is in the message)."""

    def __init__(self, message: str, kind: str = "other") -> None:
        super().__init__(message)
        self.kind = kind  # "credit" (every key out of quota), "auth" (no usable key), "other"


# ---------------------------------------------------------------- settings

def _pref(name: str, default: str) -> str:
    return (get_runtime_pref(name, default) or default).strip()


def engine() -> str:
    value = _pref("VIDEO_ENGINE", ENGINE_API_FIRST).lower()
    return ENGINE_FLOW if value in {"flow", "flow_only", "off", "0", "false"} else ENGINE_API_FIRST


def model_name() -> str:
    return _pref("OMNI_VIDEO_MODEL", DEFAULT_MODEL)


def clip_duration() -> str:
    raw = _pref("OMNI_VIDEO_DURATION", "10s")
    return raw if raw.endswith("s") else f"{raw}s"


def response_format() -> dict[str, str]:
    """Vertical 9:16 clip, video bytes inline in the reply (google-genai >= 2 Interactions schema)."""
    fmt = {"type": "video", "duration": clip_duration(), "aspect_ratio": "9:16", "delivery": "inline"}
    resolution = _pref("OMNI_VIDEO_RESOLUTION", "720p")
    if resolution:
        fmt["resolution"] = resolution
    return fmt


def _int_pref(name: str, default: int) -> int:
    try:
        return int(float(_pref(name, str(default))))
    except ValueError:
        return default


def _speech_config_enabled() -> bool:
    return _pref("OMNI_SPEECH_CONFIG", "true").lower() not in {"0", "false", "no", "off"}


@dataclass(frozen=True)
class ApiKeyEntry:
    env_name: str
    key: str
    label: str


def _key_label(env_name: str, key: str) -> str:
    """Human-readable account label for an API key without exposing the full secret."""
    base_env = env_name.split("#", 1)[0]
    custom = (os.getenv(f"{base_env}_EMAIL") or os.getenv(f"{base_env}_LABEL") or "").strip()
    tail = f"…{key[-4:]}" if len(key) >= 8 else ""
    if custom:
        return f"{custom} ({env_name})"
    return f"{env_name} ({tail})" if tail else env_name


def api_key_entries() -> list[ApiKeyEntry]:
    """GEMINI_API_KEY, then GEMINI_API_KEY1, GEMINI_API_KEY2, … with env_name & safe account label.
    Respects runtime pref OMNI_PRIMARY_KEY to move a chosen key to the front."""
    numbered: list[tuple[int, str, str]] = []
    for name, value in os.environ.items():
        match = re.fullmatch(r"GEMINI_API_KEY_?(\d+)", name)
        if match:
            numbered.append((int(match.group(1)), name, value))
    raw_items: list[tuple[str, str]] = [("GEMINI_API_KEY", os.getenv("GEMINI_API_KEY", ""))] + [
        (name, value) for _, name, value in sorted(numbered)
    ]
    entries: list[ApiKeyEntry] = []
    seen_keys: set[str] = set()
    for env_name, raw in raw_items:
        parts = [p.strip() for p in str(raw or "").replace(";", ",").split(",") if p.strip()]
        for idx, key in enumerate(parts, start=1):
            if key in seen_keys:
                continue
            seen_keys.add(key)
            name = f"{env_name}#{idx}" if len(parts) > 1 else env_name
            entries.append(ApiKeyEntry(env_name=name, key=key, label=_key_label(name, key)))
    primary = _pref("OMNI_PRIMARY_KEY", "")
    if primary:
        primary_upper = primary.upper()
        for idx, entry in enumerate(entries):
            if entry.env_name.upper() == primary_upper:
                if idx > 0:
                    entries.insert(0, entries.pop(idx))
                break
    return entries


def api_keys() -> list[str]:
    """GEMINI_API_KEY, then GEMINI_API_KEY1, GEMINI_API_KEY2, … (also GEMINI_API_KEY_1 and comma lists)."""
    return [entry.key for entry in api_key_entries()]


def key_statuses() -> list[dict[str, Any]]:
    """Current status of every configured Gemini API key (for Telegram /flow display)."""
    now = time.monotonic()
    for key, until in list(_exhausted_keys.items()):
        if until <= now:
            _exhausted_keys.pop(key, None)
    rows: list[dict[str, Any]] = []
    for entry in api_key_entries():
        if entry.key in _dead_keys:
            status, cooldown_min = "dead", 0
        elif entry.key in _exhausted_keys:
            status = "cooldown"
            cooldown_min = max(1, int((_exhausted_keys[entry.key] - now + 59) // 60))
        else:
            status, cooldown_min = "ok", 0
        rows.append({
            "env_name": entry.env_name,
            "label": entry.label,
            "status": status,
            "cooldown_min": cooldown_min,
        })
    return rows


def reset_key_states() -> None:
    """Clear in-memory dead/cooldown flags so all configured API keys can be retried."""
    _dead_keys.clear()
    _exhausted_keys.clear()


def _usable_keys() -> list[str]:
    now = time.monotonic()
    for key, until in list(_exhausted_keys.items()):
        if until <= now:
            _exhausted_keys.pop(key, None)
    return [k for k in api_keys() if k not in _dead_keys and k not in _exhausted_keys]


def is_enabled() -> bool:
    return engine() == ENGINE_API_FIRST and bool(api_keys())


# ---------------------------------------------------------------- characters

@dataclass(frozen=True)
class Character:
    tag: str
    name: str
    image: Path
    description: str
    look: str = ""
    voice: str = ""
    language: str = "vi-VN"


def load_characters(directory: Path | None = None) -> dict[str, Character]:
    """{"@khi": Character, "@nguoi": Character} from core/assets/characters/<folder>/profile.json."""
    directory = directory or CHARACTERS_DIR
    found: dict[str, Character] = {}
    if not directory.is_dir():
        return found
    for folder in sorted(p for p in directory.iterdir() if p.is_dir()):
        profile_file = folder / "profile.json"
        try:
            profile = json.loads(profile_file.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        image = folder / str(profile.get("image") or "reference.jpg")
        if not image.is_file():
            LOGGER.warning("Nhân vật %s thiếu ảnh mẫu %s — bỏ qua.", folder.name, image.name)
            continue
        tag = str(profile.get("tag") or f"@{folder.name}").strip()
        found[tag.lower()] = Character(
            tag=tag,
            name=str(profile.get("name") or folder.name),
            image=image,
            description=str(profile.get("description") or "").strip(),
            look=str(profile.get("look") or "").strip(),
            voice=str(profile.get("voice") or "").strip(),
            language=str(profile.get("language") or "vi-VN").strip(),
        )
    return found


def characters_for(tags: list[str], prompt: str = "",
                   available: dict[str, Character] | None = None) -> list[Character]:
    """Characters of a scene: its @tags (and any @tag written in the prompt); all of them when none match."""
    available = available if available is not None else load_characters()
    wanted = [t.lower() for t in tags] + [t.lower() for t in re.findall(r"@[\w.]+", prompt or "")]
    picked = [available[t] for t in dict.fromkeys(wanted) if t in available]
    return picked or list(available.values())


def build_prompt(scene_prompt: str, characters: list[Character]) -> str:
    """Scene prompt + a block tying each attached reference image to its @tag, look and voice."""
    lines = [
        "Generate ONE vertical 9:16 photorealistic video clip, natural smartphone-camera look, "
        "with synchronized Vietnamese speech audio.",
    ]
    if characters:
        lines.append(
            "CHARACTERS — the attached reference images are the ONLY characters; keep the exact same face, "
            "fur/skin, body and outfit as in their image in every frame, never invent other people or animals:"
        )
        for number, character in enumerate(characters, start=1):
            parts = [f"Image {number} = {character.tag} ({character.name})."]
            if character.look:
                parts.append(f"Outfit: {character.look}.")
            if character.voice:
                parts.append(f"Voice: {character.voice}, speaking Vietnamese.")
            if character.description:
                parts.append(character.description)
            lines.append("- " + " ".join(parts))
    lines.append("")
    lines.append("SCENE:")
    lines.append(scene_prompt.strip())
    return "\n".join(lines)


def build_input(scene_prompt: str, characters: list[Character]) -> list[dict[str, Any]]:
    content: list[dict[str, Any]] = [{"type": "text", "text": build_prompt(scene_prompt, characters)}]
    for character in characters:
        content.append({
            "type": "image",
            "data": base64.b64encode(character.image.read_bytes()).decode("ascii"),
            "mime_type": _IMAGE_MIME.get(character.image.suffix.lower(), "image/jpeg"),
        })
    return content


def speech_config(characters: list[Character]) -> list[dict[str, str]]:
    return [
        {"speaker": c.tag, "voice": c.voice, "language": c.language}
        for c in characters if c.voice
    ]


# ---------------------------------------------------------------- one clip

def _to_data(obj: Any) -> Any:
    if hasattr(obj, "model_dump"):
        try:
            return obj.model_dump()
        except Exception:  # noqa: BLE001
            pass
    if isinstance(obj, dict):
        return obj
    return getattr(obj, "__dict__", obj)


def video_parts(interaction: Any) -> list[dict[str, Any]]:
    """Every {"type": "video", "data"/"uri"} block in the reply (old "outputs" or new "steps" shape)."""
    found: list[dict[str, Any]] = []

    def walk(node: Any) -> None:
        if isinstance(node, dict):
            if node.get("type") == "video" and (node.get("data") or node.get("uri")):
                found.append(node)
                return
            for value in node.values():
                walk(value)
        elif isinstance(node, (list, tuple)):
            for value in node:
                walk(value)

    walk(_to_data(interaction))
    return found


def text_parts(interaction: Any) -> list[str]:
    texts: list[str] = []

    def walk(node: Any) -> None:
        if isinstance(node, dict):
            if node.get("type") == "text" and isinstance(node.get("text"), str):
                texts.append(node["text"])
            for key, value in node.items():
                if key != "input":
                    walk(value)
        elif isinstance(node, (list, tuple)):
            for value in node:
                walk(value)

    walk(_to_data(interaction))
    return texts


def _save_video(part: dict[str, Any], destination: Path, api_key: str) -> Path:
    destination.parent.mkdir(parents=True, exist_ok=True)
    data = part.get("data")
    if data:
        destination.write_bytes(base64.b64decode(data))
    else:
        import httpx

        with httpx.stream("GET", str(part["uri"]), headers={"x-goog-api-key": api_key},
                          follow_redirects=True, timeout=300) as response:
            response.raise_for_status()
            with destination.open("wb") as handle:
                for chunk in response.iter_bytes():
                    handle.write(chunk)
    if not destination.is_file() or destination.stat().st_size < 1024:
        destination.unlink(missing_ok=True)
        raise RuntimeError("API trả về video rỗng.")
    return destination


def _make_client(api_key: str, timeout_s: int) -> Any:
    from google import genai

    # attempts=1: no SDK-side retry — on a 429 the SDK would otherwise sleep for the server's
    # Retry-After (hours on an exhausted video quota) instead of letting us move to the next key.
    return genai.Client(api_key=api_key, http_options={
        "timeout": min(timeout_s, 120) * 1000, "retry_options": {"attempts": 1},
    })


_PENDING = {"in_progress", "queued", "requires_action", "requires_continuation", "created"}


def _status(interaction: Any) -> str:
    return str(getattr(interaction, "status", None) or (_to_data(interaction) or {}).get("status") or "")


def _render(client: Any, contents: list[dict[str, Any]], voices: list[dict[str, str]],
            timeout_s: int) -> Any:
    generation_config: dict[str, Any] = {"max_output_tokens": 65536}
    if voices:
        generation_config["speech_config"] = voices
    interaction = client.interactions.create(
        api_version=API_VERSION,
        model=model_name(),
        input=contents,
        generation_config=generation_config,
        response_modalities=["video"],
        response_format=response_format(),
        background=True,  # returns at once; the clip is polled below so no request hangs for minutes
    )
    deadline = time.monotonic() + timeout_s
    while _status(interaction) in _PENDING and not video_parts(interaction):
        if time.monotonic() > deadline:
            raise TimeoutError(f"Quá {timeout_s}s API chưa trả video.")
        time.sleep(_POLL_SECONDS)
        interaction = client.interactions.get(getattr(interaction, "id"), api_version=API_VERSION)
    return interaction


def _classify(exc: Exception) -> str:
    message = str(exc)
    code = getattr(exc, "status_code", None)
    if code in {401, 403} or any(m in message for m in _DEAD_MARKERS):
        return "dead"
    if code == 429 or any(m.lower() in message.lower() for m in _EXHAUSTED_MARKERS):
        return "exhausted"
    if code == 400:  # the request itself is wrong (schema, prompt blocked…): every key would say the same
        return "request"
    return "other"


def _retry_after(exc: Exception) -> int:
    """Seconds the server asked us to wait (Retry-After of a 429), 0 when unknown."""
    headers = getattr(getattr(exc, "response", None), "headers", None) or {}
    try:
        return int(float(headers.get("retry-after") or headers.get("Retry-After") or 0))
    except (TypeError, ValueError, AttributeError):
        return 0


def _speech_rejected(exc: Exception) -> bool:
    message = str(exc).lower()
    return getattr(exc, "status_code", None) == 400 and any(
        word in message for word in ("speech", "voice", "speaker")
    )


def generate_clip(scene_prompt: str, tags: list[str], destination: Path,
                  client_factory: Callable[[str, int], Any] | None = None) -> tuple[Path, int]:
    """Blocking: render one clip into `destination`, trying every usable key in turn.
    Returns (path, key number). Raises OmniVideoError when every key failed."""
    global _speech_config_rejected

    entries = api_key_entries()
    all_keys = [e.key for e in entries]
    entry_by_key = {e.key: e for e in entries}
    keys = _usable_keys()
    if not keys:
        kind = "credit" if all_keys and len(_dead_keys) < len(all_keys) else "auth"
        raise OmniVideoError("Không còn GEMINI_API_KEY nào dùng được (hết quota / sai key).", kind)
    characters = characters_for(tags, scene_prompt)
    contents = build_input(scene_prompt, characters)
    timeout_s = _int_pref("OMNI_VIDEO_TIMEOUT_S", 600)
    cooldown_s = _int_pref("OMNI_KEY_COOLDOWN_MIN", 60) * 60
    factory = client_factory or _make_client
    errors: list[str] = []
    kinds: list[str] = []
    for key in keys:
        number = all_keys.index(key) + 1
        entry = entry_by_key.get(key)
        key_tag = entry.label if entry else f"key #{number}"
        voices = speech_config(characters) if _speech_config_enabled() and not _speech_config_rejected else []
        try:
            client = factory(key, timeout_s)
            try:
                interaction = _render(client, contents, voices, timeout_s)
            except Exception as exc:  # noqa: BLE001
                if not (voices and _speech_rejected(exc)):
                    raise
                LOGGER.warning("Model không nhận speech_config (%s) — gửi giọng nói trong prompt thôi.", exc)
                _speech_config_rejected = True
                interaction = _render(client, contents, [], timeout_s)
            parts = video_parts(interaction)
            if not parts:
                note = " ".join(text_parts(interaction))[:200]
                raise RuntimeError(f"API không trả video (status={_status(interaction) or '?'}) {note}".strip())
            _save_video(parts[0], destination, key)
            LOGGER.info("🎬 Gemini API %s (key #%d) tạo xong %s.", key_tag, number, destination.name)
            return destination, number
        except Exception as exc:  # noqa: BLE001 — try the next key
            kind = _classify(exc)
            kinds.append(kind)
            if kind == "dead":
                _dead_keys.add(key)
            elif kind == "exhausted":
                _exhausted_keys[key] = time.monotonic() + max(cooldown_s, _retry_after(exc))
            first_line = (str(exc).strip().splitlines() or [type(exc).__name__])[0][:160]
            errors.append(f"key #{number} ({key_tag}): {first_line}")
            LOGGER.warning("Gemini API %s (key #%d) tạo video lỗi (%s): %s", key_tag, number, kind, first_line)
            if kind == "request":
                break
    kind = "credit" if kinds and all(k in {"exhausted", "dead"} for k in kinds) and "exhausted" in kinds else (
        "auth" if kinds and all(k == "dead" for k in kinds) else "other")
    raise OmniVideoError("; ".join(errors) or "API lỗi.", kind)


# ---------------------------------------------------------------- every scene of an idea

def generate_scene_clips(
    jobs: list[tuple[int, str, list[str]]],
    base_name: str,
    downloads_dir: Path,
    client_factory: Callable[[str, int], Any] | None = None,
) -> tuple[dict[int, Path], dict[str, Any]]:
    """Blocking: jobs = [(scene number, prompt, @tags)] in order. Stops at the first scene the API
    can't make (Google Flow does the rest). Returns ({scene: clip}, account-run report)."""
    done: dict[int, Path] = {}
    entries = api_key_entries()
    key_scenes: dict[str, list[int]] = {}
    run: dict[str, Any] = {
        "profile": API_RUN_PROFILE,
        "email": f"{API_RUN_PROFILE} ({model_name()})",
        "requested": [n for n, _, _ in jobs],
        "done": [],
        "key_scenes": key_scenes,
        "kind": "",
        "error": "",
    }
    for number, prompt, tags in jobs:
        if not prompt.strip():
            run.update(kind="other", error=f"Cảnh {number} không có prompt — để Google Flow làm.")
            break
        destination = downloads_dir / f"{base_name}-scene{number}.mp4"
        try:
            _, key_number = generate_clip(prompt, tags, destination, client_factory)
        except OmniVideoError as exc:
            run.update(kind=exc.kind, error=f"Cảnh {number}: {exc}"[:300])
            break
        except Exception as exc:  # noqa: BLE001
            LOGGER.exception("Tạo cảnh %d bằng Gemini API lỗi.", number)
            run.update(kind="other", error=f"Cảnh {number}: {exc}"[:300])
            break
        done[number] = destination
        run["done"].append(number)
        key_label = entries[key_number - 1].label if 1 <= key_number <= len(entries) else f"key #{key_number}"
        key_scenes.setdefault(key_label, []).append(number)
    return done, run
