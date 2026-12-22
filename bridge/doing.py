"""What Hermes is doing right now, in words for the Ask panel.

A question that needs research can take minutes. "Working on it" for all of
them looks stuck, so the panel names the step: "Searching the web: night
train Sofia Istanbul". The words come from the tool call's own arguments and
go to the panel only, never into the log.
"""

from __future__ import annotations

import ntpath
from typing import Any, Dict
from urllib.parse import urlsplit

_LONGEST = 120

_PLAIN = {
    "session_search": "Looking through earlier chats\u2026",
    "memory": "Checking what it remembers\u2026",
    "skill_view": "Looking up how to do this\u2026",
    "skills_list": "Looking up how to do this\u2026",
    "terminal": "Running a command\u2026",
    "read_terminal": "Running a command\u2026",
    "process_manage": "Running a command\u2026",
    "execute_code": "Working it out with a small program\u2026",
    "browser_exec": "Looking at a web page\u2026",
    "vision_analyze": "Looking at the picture\u2026",
    "video_analyze": "Looking at the video\u2026",
    "image_generate": "Making a picture\u2026",
    "delegate_task": "Working on several parts at once\u2026",
    "computer_use": "Using your computer\u2026",
    "todo_list": "Planning the steps\u2026",
}


def _first(value: Any) -> str:
    if isinstance(value, (list, tuple)):
        value = value[0] if value else ""
    if isinstance(value, dict):
        value = value.get("url") or value.get("path") or ""
    return " ".join(value.split()) if isinstance(value, str) else ""


def _site(url: str) -> str:
    try:
        host = urlsplit(url if "//" in url else "//" + url).hostname or ""
    except ValueError:
        return ""
    return host[4:] if host.startswith("www.") else host


def doing(name: Any, args: Any) -> str:
    """The step a tool call is, or "" when there is nothing better to say than
    that Hermes is working."""

    if not isinstance(name, str):
        return ""
    given: Dict[str, Any] = args if isinstance(args, dict) else {}
    if name == "web_search":
        query = _first(given.get("query"))
        return f"Searching the web: {query}"[:_LONGEST] if query else "Searching the web\u2026"
    if name in ("web_extract", "browser_navigate"):
        site = _site(_first(given.get("urls") or given.get("url")))
        return f"Reading {site}"[:_LONGEST] if site else "Reading a web page\u2026"
    if name in ("read_file", "write_file", "patch", "edit_file"):
        file = ntpath.basename(_first(given.get("path") or given.get("file_path")).rstrip("\\/"))
        verb = "Reading" if name == "read_file" else "Writing"
        return f"{verb} {file}"[:_LONGEST] if file else f"{verb} a file\u2026"
    if name == "search_files":
        return "Looking for files\u2026"
    if name.startswith("browser_"):
        return _PLAIN["browser_exec"]
    return _PLAIN.get(name, "")


def for_how_long(seconds: float) -> str:
    """How long a question has been worked on, once that is worth saying."""

    minutes = int(seconds // 60)
    return f"{minutes} min" if minutes > 0 else ""
