"""Managed skills directory: import, list, read, and resolve Office skills."""

from __future__ import annotations

import os
import re
import shutil
import stat
import subprocess
import time
import uuid
import zipfile
from dataclasses import dataclass
from pathlib import Path
from typing import Mapping, Optional, Sequence, Tuple, Union

from . import config

SKILL_APPS = ("powerpoint", "excel", "drawio")
APP_LABELS = {"powerpoint": "PowerPoint", "excel": "Excel", "drawio": "draw.io"}
DEFAULT_APP_SKILLS = {"powerpoint": "huawei-customer-deck", "excel": "", "drawio": ""}
MAX_ARCHIVE_FILES = 2000
MAX_ARCHIVE_BYTES = 100 * 1024 * 1024
MAX_SKILL_FILE_CHARS = 30000

_SLUG_RE = re.compile(r"[A-Za-z0-9._-]+")

_APP_KEYWORDS = (
    ("drawio", (".drawio", "draw.io", "drawio", "architecture diagram")),
    ("excel", (".xlsx", ".xlsm", ".xls", "excel", "spreadsheet", "workbook", "pivot")),
    ("powerpoint", (".pptx", ".pptm", ".ppt", "powerpoint", "slide", "deck")),
)


class SkillImportError(ValueError):
    pass


@dataclass(frozen=True)
class SkillInfo:
    name: str
    description: str
    path: Path


@dataclass(frozen=True)
class SkillSelection:
    explicit: Tuple[SkillInfo, ...]
    default: Optional[SkillInfo]
    available: Tuple[SkillInfo, ...]

    @property
    def primary(self) -> Optional[SkillInfo]:
        if self.explicit:
            return self.explicit[0]
        return self.default


def skills_dir(base: Optional[Path] = None) -> Path:
    return (base or config.app_dir()) / "skills"


def _unquote(value: str) -> str:
    value = value.strip()
    if len(value) >= 2 and value[0] == value[-1] and value[0] in ("'", '"'):
        return value[1:-1]
    return value


def parse_frontmatter(text: str) -> Tuple[Optional[str], str]:
    """Parse leading YAML frontmatter for name and description."""

    if not isinstance(text, str):
        return None, ""
    lines = text.splitlines()
    if not lines or lines[0].strip() != "---":
        return None, ""
    name: Optional[str] = None
    description = ""
    for line in lines[1:]:
        if line.strip() == "---":
            return name, description
        stripped = line.strip()
        if not stripped or stripped.startswith("#") or ":" not in stripped:
            continue
        key, _, raw = stripped.partition(":")
        key = key.strip().lower()
        if key == "name" and name is None:
            name = _unquote(raw)
        elif key == "description":
            description = _unquote(raw)
    return None, ""


def sanitize_skill_name(raw: str) -> str:
    text = str(raw or "").strip().lower()
    if not text or text in (".", ".."):
        raise SkillImportError("invalid skill name")
    if not _SLUG_RE.fullmatch(text):
        raise SkillImportError(f"invalid skill name: {raw!r}")
    return text


def _read_frontmatter(path: Path) -> Tuple[Optional[str], str]:
    try:
        text = path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return None, ""
    return parse_frontmatter(text)


def list_skills(root: Optional[Path] = None) -> Tuple[SkillInfo, ...]:
    base = root or skills_dir()
    try:
        entries = list(base.iterdir())
    except OSError:
        return ()
    real_base = os.path.realpath(base)
    found = []
    for entry in entries:
        try:
            if entry.is_symlink():
                real = os.path.realpath(entry)
                if real != real_base and not real.startswith(real_base + os.sep):
                    continue
            if not entry.is_dir():
                continue
        except OSError:
            continue
        skill_md = entry / "SKILL.md"
        if not skill_md.is_file():
            continue
        _, description = _read_frontmatter(skill_md)
        found.append(SkillInfo(name=entry.name, description=description, path=entry))
    found.sort(key=lambda info: info.name.lower())
    return tuple(found)


def _zip_total_bytes(infos: Sequence[zipfile.ZipInfo]) -> int:
    return sum(info.file_size for info in infos)


def _safe_member(name: str) -> bool:
    normalized = name.replace("\\", "/")
    if normalized.startswith("/"):
        return False
    if re.match(r"^[A-Za-z]:", normalized):
        return False
    if ":" in normalized:
        return False
    parts = normalized.split("/")
    if ".." in parts:
        return False
    return True


def _is_macosx(name: str) -> bool:
    return name.replace("\\", "/").split("/")[0] == "__MACOSX"


def _replace_with_retry(src: Path, dst: Path, retries: int = 5) -> None:
    """Retry directory rename briefly on Windows transient PermissionError (AV/indexer)."""
    for attempt in range(retries):
        try:
            os.replace(src, dst)
            return
        except PermissionError:
            if attempt + 1 >= retries:
                raise
            time.sleep(0.05 * (2 ** attempt))


def _new_folder(root: Path, prefix: str) -> Path:
    """A folder with the permissions of ``root``. ``mkdtemp`` would lock tasks out of it."""
    folder = root / (prefix + uuid.uuid4().hex)
    folder.mkdir()
    return folder


def share_with_tasks(root: Path) -> None:
    """Give each skill the permissions of the skills folder.

    Skills imported by earlier versions are closed to the sandbox that tasks run in, so
    their scripts and icon libraries can't be used. This runs until it has worked once.
    """
    done = root / ".shared"
    if os.name != "nt" or not root.is_dir() or done.exists():
        return
    try:
        fixed = subprocess.run(
            ["icacls", str(root / "*"), "/reset", "/T", "/L", "/C", "/Q"],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            creationflags=0x08000000,  # CREATE_NO_WINDOW
            timeout=60,
        )
        if fixed.returncode == 0:
            done.touch()
    except (OSError, subprocess.SubprocessError):
        pass


def import_skill_archive(
    archive_path: Union[str, Path], root: Optional[Path] = None
) -> SkillInfo:
    path = Path(archive_path)
    if not path.is_file():
        raise SkillImportError(f"archive not found: {path}")
    if path.suffix.lower() not in (".zip", ".skill"):
        raise SkillImportError(f"unsupported archive type: {path.suffix}")
    if not zipfile.is_zipfile(path):
        raise SkillImportError(f"not a zip archive: {path}")

    target_root = root or skills_dir()
    target_root.mkdir(parents=True, exist_ok=True)

    try:
        archive = zipfile.ZipFile(path)
    except (zipfile.BadZipFile, OSError) as exc:
        raise SkillImportError(f"cannot open archive: {exc}") from exc

    with archive:
        infos = [info for info in archive.infolist() if not _is_macosx(info.filename)]
        if len(infos) > MAX_ARCHIVE_FILES:
            raise SkillImportError("archive has too many files")
        if _zip_total_bytes(infos) > MAX_ARCHIVE_BYTES:
            raise SkillImportError("archive is too large")
        for info in infos:
            if not _safe_member(info.filename):
                raise SkillImportError(f"unsafe path in archive: {info.filename}")
            if stat.S_ISLNK(info.external_attr >> 16):
                raise SkillImportError(f"symlink entry in archive: {info.filename}")

        names = [info.filename.replace("\\", "/") for info in infos]
        if "SKILL.md" in names:
            prefix = ""
        else:
            top_level = set()
            for name in names:
                parts = [p for p in name.split("/") if p]
                if parts:
                    top_level.add(parts[0])
            if len(top_level) != 1:
                raise SkillImportError("SKILL.md not found in archive")
            wrapper = next(iter(top_level))
            if f"{wrapper}/SKILL.md" not in names:
                raise SkillImportError("SKILL.md not found in archive")
            prefix = wrapper + "/"

        frontmatter_name: Optional[str] = None
        for info in infos:
            member = info.filename.replace("\\", "/")
            if member == prefix + "SKILL.md":
                try:
                    text = archive.read(info).decode("utf-8", "replace")
                except (OSError, zipfile.BadZipFile) as exc:
                    raise SkillImportError(f"cannot read SKILL.md: {exc}") from exc
                frontmatter_name, _ = parse_frontmatter(text)
                break

        if frontmatter_name:
            slug = sanitize_skill_name(frontmatter_name)
        elif prefix:
            slug = sanitize_skill_name(prefix.rstrip("/"))
        else:
            slug = sanitize_skill_name(path.stem)

        temp_dir = _new_folder(target_root, "skill-import-")
        try:
            for info in infos:
                member = info.filename.replace("\\", "/")
                if prefix:
                    if not member.startswith(prefix):
                        continue
                    rel = member[len(prefix):]
                else:
                    rel = member
                if not rel or rel.endswith("/"):
                    continue
                dest = temp_dir / rel
                dest.parent.mkdir(parents=True, exist_ok=True)
                with archive.open(info) as src, open(dest, "wb") as out:
                    shutil.copyfileobj(src, out)

            target = target_root / slug
            old_dir: Optional[Path] = None
            if target.exists() or target.is_symlink():
                old_dir = _new_folder(target_root, "skill-old-")
                _replace_with_retry(target, old_dir / "previous")
            try:
                _replace_with_retry(temp_dir, target)
            except OSError:
                if old_dir is not None:
                    try:
                        _replace_with_retry(old_dir / "previous", target)
                    except OSError:
                        pass
                raise
            if old_dir is not None:
                shutil.rmtree(old_dir, ignore_errors=True)
        except (OSError, zipfile.BadZipFile) as exc:
            shutil.rmtree(temp_dir, ignore_errors=True)
            raise SkillImportError(f"cannot extract archive: {exc}") from exc
        except BaseException:
            shutil.rmtree(temp_dir, ignore_errors=True)
            raise

    _, description = _read_frontmatter(target / "SKILL.md")
    return SkillInfo(name=slug, description=description, path=target)


def read_skill_file(
    skill_name: str,
    rel_path: str = "SKILL.md",
    *,
    root: Optional[Path] = None,
    max_chars: int = MAX_SKILL_FILE_CHARS,
) -> str:
    if (
        not isinstance(skill_name, str)
        or not _SLUG_RE.fullmatch(skill_name)
        or skill_name in (".", "..")
    ):
        raise PermissionError("invalid skill name")
    skill_dir = (root or skills_dir()) / skill_name
    rel = rel_path or "SKILL.md"
    target = skill_dir / rel
    real_skill = os.path.realpath(skill_dir)
    real_target = os.path.realpath(target)
    if real_target != real_skill and not real_target.startswith(real_skill + os.sep):
        raise PermissionError("path escapes skill directory")
    if not os.path.isfile(real_target):
        raise FileNotFoundError(str(target))
    with open(real_target, "r", encoding="utf-8", errors="replace") as handle:
        text = handle.read()
    if max_chars is not None and max_chars >= 0 and len(text) > max_chars:
        return text[:max_chars] + f"\n\n[truncated at {max_chars} characters]"
    return text


def _app_from_goal(goal: str) -> Optional[str]:
    lowered = goal.lower()
    for app, keywords in _APP_KEYWORDS:
        for keyword in keywords:
            if keyword in lowered:
                return app
    return None


def infer_target_app(goal: str, active_app: Optional[str] = None) -> Optional[str]:
    goal_app = _app_from_goal(goal or "")
    if active_app in SKILL_APPS:
        if goal_app is not None and goal_app != active_app:
            return goal_app
        return active_app
    return goal_app


def _name_pattern(name: str) -> "re.Pattern[str]":
    tokens = [t for t in re.split(r"[-_\s]+", name) if t]
    if not tokens:
        return re.compile(r"$^")
    body = r"[-_\s]+".join(re.escape(tok) for tok in tokens)
    return re.compile(r"(?<![A-Za-z0-9])" + body + r"(?![A-Za-z0-9])", re.IGNORECASE)


def resolve_skills(
    goal: str,
    app: Optional[str],
    installed: Sequence[SkillInfo],
    defaults: Optional[Mapping[str, str]] = None,
) -> SkillSelection:
    text = goal or ""
    explicit = [info for info in installed if _name_pattern(info.name).search(text)]
    target_app = infer_target_app(text, app)

    if defaults is not None and target_app in defaults:
        configured = defaults[target_app]
    else:
        configured = DEFAULT_APP_SKILLS.get(target_app, "") if target_app else ""

    default_info: Optional[SkillInfo] = None
    if configured:
        wanted = configured.strip().lower()
        for info in installed:
            if info.name.lower() == wanted:
                default_info = info
                break

    return SkillSelection(
        explicit=tuple(explicit),
        default=default_info,
        available=tuple(installed),
    )


__all__ = [
    "APP_LABELS",
    "DEFAULT_APP_SKILLS",
    "MAX_ARCHIVE_BYTES",
    "MAX_ARCHIVE_FILES",
    "MAX_SKILL_FILE_CHARS",
    "SKILL_APPS",
    "SkillImportError",
    "SkillInfo",
    "SkillSelection",
    "import_skill_archive",
    "infer_target_app",
    "list_skills",
    "parse_frontmatter",
    "read_skill_file",
    "resolve_skills",
    "sanitize_skill_name",
    "skills_dir",
]
