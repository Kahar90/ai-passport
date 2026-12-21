"""Resolve where Passport should hand off a Hermes Desktop chat.

The desktop plugin (``integrations/hermes-desktop/plugin.js``) writes two small
metadata files into the app's plugin data vault:

* ``target.json`` -- the explicit pin the user set from the palette. It holds
  only ``{version, profile, pinned}`` where ``pinned`` is the durable (stored)
  session id of the chat to link to. It never changes on focus.
* ``focus.json`` -- the currently focused stored session id, refreshed with a
  heartbeat while a local default-agent chat is focused. It is written on its
  own so pinning and focus never race.

``resolve_target`` reads that metadata and decides the safe target. It never
reads chat content: only ids, the profile name and a timestamp. When no valid
focus or pin is available it returns ``PASSPORT_CHAT`` so the caller creates or
resumes Passport's own chat instead of sending a message to the wrong chat.
"""

from __future__ import annotations

import json
import os
import sys
import tempfile
import time
from pathlib import Path
from typing import Any, Dict, Optional

# The plugin data vault is ``<userData>/plugin-files/data/<pluginId>``. The
# Electron app's userData on Windows is ``%APPDATA%/Hermes`` and the vault's
# data dir is ``plugin-files/data``.
PLUGIN_ID = "passport-voice"
DATA_DIRNAME = "plugin-files"
DATA_SUBDIR = "data"
TARGET_FILE = "target.json"
FOCUS_FILE = "focus.json"
PLUGIN_FILENAME = "plugin.js"

# Only the local default agent is a supported route. Remote profiles and any
# other agent name are rejected so Passport never hands off across machines.
EXPECTED_PROFILE = "default"

# Sentinel returned when no focused chat or pin is available. The gateway turns
# it into Passport's own chat, created once and then resumed by stored id.
PASSPORT_CHAT = "passport-chat"

# A focus record older than this is stale: the plugin may have crashed or the
# window may have moved on without clearing it. Only used when Hermes Desktop is
# actually foreground and we must trust that the focused chat is the right one.
FOCUS_MAX_AGE_S = 15.0

# A heartbeat that is far in the future is treated as corrupt, not fresh.
FOCUS_MAX_SKEW_S = 60.0

# Session ids are opaque but bounded. Reject anything empty, oversized or with
# control characters so a corrupt file cannot smuggle junk through.
MAX_ID_LEN = 256


def _user_data_root() -> Path:
    appdata = os.environ.get("APPDATA")
    if appdata:
        return Path(appdata) / "Hermes"
    return Path.home() / "AppData" / "Roaming" / "Hermes"


def default_path() -> Path:
    """The ``target.json`` path under the plugin data vault."""

    return _user_data_root() / DATA_DIRNAME / DATA_SUBDIR / PLUGIN_ID / TARGET_FILE


def default_plugin_source() -> Path:
    """The bundled ``plugin.js`` inside the source tree or PyInstaller bundle."""

    root = Path(getattr(sys, "_MEIPASS", Path(__file__).resolve().parents[1]))
    return root / "integrations" / "hermes-desktop" / PLUGIN_FILENAME


def default_plugin_target() -> Path:
    """Where Hermes Desktop loads app-level disk plugins on this PC."""

    local = os.environ.get("LOCALAPPDATA")
    home = Path(local) / "hermes" if local else Path.home() / "AppData" / "Local" / "hermes"
    return home / "desktop-plugins" / PLUGIN_ID / PLUGIN_FILENAME


def ensure_plugin_installed(
    source: Optional[os.PathLike | str] = None,
    target: Optional[os.PathLike | str] = None,
) -> Path:
    """Copy Passport's Desktop plugin to Hermes when missing or outdated.

    Only the plugin file is written; an existing Hermes plugin folder is never
    removed. Returns the installed path. Raises ``OSError`` when the source is
    missing or the write fails.
    """

    src = Path(source) if source is not None else default_plugin_source()
    dst = Path(target) if target is not None else default_plugin_target()
    data = src.read_bytes()
    try:
        if dst.is_file() and dst.read_bytes() == data:
            return dst
    except OSError:
        pass
    dst.parent.mkdir(parents=True, exist_ok=True)
    fd, temp_name = tempfile.mkstemp(
        prefix=".plugin-", suffix=".tmp", dir=str(dst.parent)
    )
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(data)
        os.replace(temp_name, dst)
    except BaseException:
        try:
            os.unlink(temp_name)
        except OSError:
            pass
        raise
    return dst


def _focus_path_for(target_path: Path) -> Path:
    return target_path.parent / FOCUS_FILE


def _valid_id(value: Any) -> bool:
    if not isinstance(value, str):
        return False
    if not value or len(value) > MAX_ID_LEN:
        return False
    return all(ch.isprintable() for ch in value)


def _read_json(path: Path) -> Optional[Dict[str, Any]]:
    """Read a small JSON object, returning ``None`` on any failure."""

    try:
        raw = path.read_text(encoding="utf-8")
    except (OSError, ValueError):
        return None
    try:
        data = json.loads(raw)
    except (ValueError, TypeError):
        return None
    if not isinstance(data, dict):
        return None
    return data


def _read_pin(target_path: Path) -> Optional[str]:
    data = _read_json(target_path)
    if data is None:
        return None
    if data.get("version") != 1:
        return None
    if data.get("profile") != EXPECTED_PROFILE:
        return None
    pinned = data.get("pinned")
    if not _valid_id(pinned):
        return None
    return pinned


def _focus_is_fresh(focus: Dict[str, Any], now: float) -> bool:
    heartbeat = focus.get("heartbeat")
    if isinstance(heartbeat, bool) or not isinstance(heartbeat, (int, float)):
        return False
    age = now - float(heartbeat)
    if age < -FOCUS_MAX_SKEW_S:
        return False
    return age <= FOCUS_MAX_AGE_S


def _read_fresh_focus(focus_path: Path, now: float) -> Optional[str]:
    data = _read_json(focus_path)
    if data is None:
        return None
    if data.get("version") != 1:
        return None
    if data.get("profile") != EXPECTED_PROFILE:
        return None
    if not _focus_is_fresh(data, now):
        return None
    focused = data.get("focused")
    if not _valid_id(focused):
        return None
    return focused


def _detect_foreground() -> bool:
    """Whether a local Hermes Desktop window is the foreground process.

    Detected by process image name only -- never window titles -- so no chat
    content is inspected. On non-Windows or on any error this returns ``False``
    (fail closed: treat as not foreground, so the pin is used).
    """

    if os.name != "nt":
        return False
    try:
        import ctypes
        from ctypes import wintypes

        user32 = ctypes.windll.user32
        kernel32 = ctypes.windll.kernel32

        hwnd = user32.GetForegroundWindow()
        if not hwnd:
            return False
        pid = wintypes.DWORD()
        user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
        if not pid.value:
            return False

        PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
        handle = kernel32.OpenProcess(
            PROCESS_QUERY_LIMITED_INFORMATION, False, pid.value
        )
        if not handle:
            return False
        try:
            buf = ctypes.create_unicode_buffer(1024)
            size = wintypes.DWORD(len(buf))
            if not kernel32.QueryFullProcessImageNameW(
                handle, 0, buf, ctypes.byref(size)
            ):
                return False
            image = os.path.basename(buf.value).lower()
        finally:
            kernel32.CloseHandle(handle)

        return image in ("hermes.exe", "hermes desktop.exe")
    except Exception:
        return False


def resolve_target(
    path: Optional[os.PathLike | str] = None,
    foreground: Optional[bool] = None,
) -> str:
    """Return the session id Passport may hand off to. Never ``None``.

    ``path`` points at ``target.json``; it defaults to the plugin data vault.
    ``foreground`` says whether a local Hermes Desktop window is in front. When
    ``None`` it is detected from the process image name.

    Rules, in order:

    * Hermes Desktop is foreground with a fresh, eligible ``focus.json`` for the
      same local default profile -> return the focused chat id.
    * Otherwise a valid pin from ``target.json`` -> return the pin.
    * Otherwise -> return ``PASSPORT_CHAT`` so the caller uses Passport's own
      chat. An invalid, stale or other-profile pin or focus record is ignored.
    """

    target_path = Path(path) if path is not None else default_path()

    if foreground is None:
        foreground = _detect_foreground()
    if foreground:
        focus_path = _focus_path_for(target_path)
        focused = _read_fresh_focus(focus_path, time.time())
        if focused is not None:
            return focused

    pinned = _read_pin(target_path)
    if pinned is not None:
        return pinned

    return PASSPORT_CHAT
