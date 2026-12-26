"""Which SKILL.md the script writer uses, and importing a new one (Telegram /skill).

The repo ships skills/video-hai-two-shot-creator/SKILL.md. A skill imported from Telegram is saved to
storage/skill/SKILL.md (storage/ is not in git, so each server keeps its own and `git pull` never
conflicts) and wins over the repo copy until "↩️ Về bản trong repo". Every replaced version is
kept in storage/skill/history/.

The code also reads a few rules straight from the active skill, so a new version needs no code
change: the @khi voice used in the DIALOGUE block, the closing line every YouTube description
must end with, and the version number shown in Telegram.
"""
from __future__ import annotations

import re
import shutil
from datetime import datetime
from pathlib import Path

from core.config import SKILLS_DIR, STORAGE_DIR

REPO_SKILL = SKILLS_DIR / "video-hai-two-shot-creator" / "SKILL.md"
SKILL_DIR = STORAGE_DIR / "skill"
OVERRIDE_SKILL = SKILL_DIR / "SKILL.md"
HISTORY_DIR = SKILL_DIR / "history"
MIN_CHARS, MAX_CHARS = 300, 80_000
DEFAULT_KHI_VOICE = "high-pitched lively voice"

_VERSION_RE = re.compile(r"VIDEO-HÀI-KHỈ-NGƯỜI\s+(v\d+(?:\.\d+)*)", re.IGNORECASE)
# v16.6+: `[5s-9s]: Left monkey (@khi) speaks with a <voice>: Monkey: "..."`
_KHI_VOICE_RE = re.compile(r"Left monkey \(@khi\) speaks with an? ([^:`\n]{6,200}?):\s*Monkey\s*:", re.IGNORECASE)
# v16.9.2+: "...luôn kết thúc bằng câu: `Nghĩa từ câu chuyện. ...`"
_OUTRO_RE = re.compile(r"kết thúc bằng (?:đúng )?câu\s*:?\s*`([^`\n]{10,300})`", re.IGNORECASE)
# Markdown escapes left by copy-paste from chat apps / docs: \! \~ \[ \] \# \* \_ \. \-
_MD_ESCAPE_RE = re.compile(r"\\([!~\[\]#*_.\-()])")


def active_path() -> Path:
    if OVERRIDE_SKILL.is_file() and OVERRIDE_SKILL.stat().st_size > 0:
        return OVERRIDE_SKILL
    return REPO_SKILL


def is_imported() -> bool:
    return active_path() == OVERRIDE_SKILL


def load_skill() -> str:
    try:
        return active_path().read_text(encoding="utf-8").strip()
    except OSError:
        return ""


def clean_text(text: str) -> str:
    """Normalise pasted / uploaded skill text (newlines, BOM, markdown escapes)."""
    text = (text or "").replace("\r\n", "\n").replace("\r", "\n").lstrip("\ufeff")
    return _MD_ESCAPE_RE.sub(r"\1", text).strip()


def skill_version(text: str | None = None) -> str:
    match = _VERSION_RE.search(load_skill() if text is None else text)
    return match.group(1) if match else ""


def khi_voice_phrase(text: str | None = None) -> str:
    match = _KHI_VOICE_RE.search(load_skill() if text is None else text)
    return match.group(1).strip() if match else DEFAULT_KHI_VOICE


def youtube_outro(text: str | None = None) -> str:
    match = _OUTRO_RE.search(load_skill() if text is None else text)
    return match.group(1).strip() if match else ""


def check(text: str) -> tuple[list[str], list[str]]:
    """(errors that block the import, warnings to show)."""
    errors, warnings = [], []
    if len(text) < MIN_CHARS:
        errors.append(f"Quá ngắn ({len(text)} ký tự) — có vẻ chưa dán hết skill.")
    if len(text) > MAX_CHARS:
        errors.append(f"Quá dài ({len(text):,} ký tự, tối đa {MAX_CHARS:,}).")
    for tag in ("@khi", "@nguoi"):
        if tag not in text:
            errors.append(f"Không thấy nhân vật {tag} — đây có phải skill khỉ & người không?")
    if not skill_version(text):
        warnings.append("Không thấy số phiên bản (VIDEO-HÀI-KHỈ-NGƯỜI vX.Y).")
    if not _KHI_VOICE_RE.search(text):
        warnings.append(f"Không thấy mẫu giọng @khi trong DIALOGUE — dùng mặc định \"{DEFAULT_KHI_VOICE}\".")
    return errors, warnings


def _backup(path: Path, reason: str) -> Path | None:
    if not path.is_file():
        return None
    HISTORY_DIR.mkdir(parents=True, exist_ok=True)
    version = skill_version(path.read_text(encoding="utf-8", errors="replace")) or "unknown"
    target = HISTORY_DIR / f"SKILL-{datetime.now():%Y%m%d-%H%M%S}-{version}-{reason}.md"
    shutil.copy2(path, target)
    return target


def save_import(text: str) -> Path:
    """Make `text` the active skill (the previous imported one goes to history)."""
    text = clean_text(text)
    errors, _ = check(text)
    if errors:
        raise ValueError(" ".join(errors))
    SKILL_DIR.mkdir(parents=True, exist_ok=True)
    _backup(OVERRIDE_SKILL, "replaced")
    tmp = OVERRIDE_SKILL.with_suffix(".md.part")
    tmp.write_text(text + "\n", encoding="utf-8")
    tmp.replace(OVERRIDE_SKILL)
    return OVERRIDE_SKILL


def reset_to_repo() -> bool:
    """Drop the imported skill (kept in history); the repo SKILL.md is used again."""
    if not OVERRIDE_SKILL.is_file():
        return False
    _backup(OVERRIDE_SKILL, "reset")
    OVERRIDE_SKILL.unlink()
    return True


def summary(text: str | None = None) -> dict[str, object]:
    text = load_skill() if text is None else text
    return {
        "version": skill_version(text),
        "chars": len(text),
        "sections": len(re.findall(r"^#{2,3}\s", text, flags=re.MULTILINE)),
        "khi_voice": khi_voice_phrase(text),
        "outro": youtube_outro(text),
    }
