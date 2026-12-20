"""Interruptible offline voice for Passport Ask guides using Windows SAPI.

The caller's thread only updates state, stops any previous helper and starts a
daemon worker.  The worker runs a hidden, bounded Windows PowerShell helper that
reads plain text from stdin and speaks it with System.Speech.  User text is
never placed on a command line and is passed to ``Speak`` (not ``SpeakSsml``),
so markup is spoken literally.  Replacing, stopping or closing kills the old
helper immediately; a generation check prevents a late helper from attaching or
clearing newer speech.
"""

from __future__ import annotations

import base64
import json
import os
import re
import shutil
import subprocess
import threading
from typing import Any, Callable, Optional

CREATE_NO_WINDOW = 0x08000000
MAX_SPEECH_CHARS = 4000
MAX_SPEECH_SECONDS = 300
RAW_SCAN_CHARS = MAX_SPEECH_CHARS * 4

_SAPI_PLAY_SCRIPT = r"""
$ErrorActionPreference = 'Stop'
Add-Type -AssemblyName System.Speech
$utf8 = New-Object System.Text.UTF8Encoding($false)
$stdin = [Console]::OpenStandardInput()
$reader = New-Object System.IO.StreamReader($stdin, $utf8)
$text = $reader.ReadToEnd()
$reader.Dispose()
if ([string]::IsNullOrWhiteSpace($text)) { exit 0 }
$synth = New-Object System.Speech.Synthesis.SpeechSynthesizer
try {
    $synth.SetOutputToDefaultAudioDevice()
    $synth.Speak($text)
}
finally {
    $synth.Dispose()
}
"""

_SAPI_WAV_SCRIPT = r"""
$ErrorActionPreference = 'Stop'
Add-Type -AssemblyName System.Speech
$utf8 = New-Object System.Text.UTF8Encoding($false)
$stdin = [Console]::OpenStandardInput()
$reader = New-Object System.IO.StreamReader($stdin, $utf8)
$payload = $reader.ReadToEnd() | ConvertFrom-Json
$reader.Dispose()
$text = [string]$payload.text
$path = [string]$payload.path
if ([string]::IsNullOrWhiteSpace($text) -or [string]::IsNullOrWhiteSpace($path)) { exit 2 }
$synth = New-Object System.Speech.Synthesis.SpeechSynthesizer
try {
    $synth.SetOutputToWaveFile($path)
    $synth.Speak($text)
}
finally {
    $synth.Dispose()
}
"""

_FENCE = re.compile(r"^(?:```+|~~~+)")
_INLINE_CODE = re.compile(r"(`+)([^`\n]+?)\1")
_IMAGE = re.compile(r"!\[([^\]]*)\]\([^)]*\)")
_LINK = re.compile(r"\[([^\]]+)\]\([^)]*\)")
_REFERENCE_LINK = re.compile(r"\[([^\]]+)\]\[[^\]]*\]")
_LINK_DEFINITION = re.compile(r"^\s*\[[^\]]+\]:\s*\S+")
_AUTOLINK = re.compile(r"<((?:https?://|mailto:)[^>\s]+)>")
_ESCAPE = re.compile(r"\\([\\`*_{}\[\]()#+\-.!|>~])")
_BULLET = re.compile(r"^\s*[-*+]\s+(.*)$")
_HEADING = re.compile(r"^\s{0,3}#{1,6}\s+(.*?)\s*#*\s*$")
_TASK_BOX = re.compile(r"^\[[ xX]\]\s+")


def clean_text(text: str) -> str:
    """Turn a short caption or normal Markdown answer into speakable text."""

    if not isinstance(text, str):
        raise TypeError("text must be a string")
    raw = text[:RAW_SCAN_CHARS]
    raw = raw.replace("\r\n", "\n").replace("\r", "\n")
    raw = re.sub(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]", " ", raw)

    lines = []
    in_fence = False
    for line in raw.split("\n"):
        stripped = line.strip()
        if _FENCE.match(stripped):
            in_fence = not in_fence
            continue
        if in_fence:
            lines.append(line.rstrip())
            continue
        compact = "".join(stripped.split())
        if (
            len(compact) >= 3
            and len(set(compact)) == 1
            and compact[0] in "-*_"
        ):
            continue
        if (
            "|" in stripped
            and "-" in stripped
            and set(stripped) <= set("|:- ")
        ):
            continue
        if _LINK_DEFINITION.match(stripped):
            continue

        line = line.lstrip()
        while line.startswith(">"):
            line = line[1:]
            if line.startswith(" "):
                line = line[1:]
            line = line.lstrip()

        heading = _HEADING.match(line)
        if heading:
            content = heading.group(1).strip()
            if not content:
                continue
            line = content
        else:
            bullet = _BULLET.match(line)
            if bullet:
                line = _TASK_BOX.sub("", bullet.group(1))

        if "|" in line:
            line = line.replace("|", " ")
        lines.append(line)

    joined = "\n".join(lines)
    joined = _IMAGE.sub(lambda m: m.group(1) or "image", joined)
    joined = _LINK.sub(lambda m: m.group(1), joined)
    joined = _REFERENCE_LINK.sub(lambda m: m.group(1), joined)
    joined = _AUTOLINK.sub(lambda m: m.group(1), joined)
    joined = _INLINE_CODE.sub(lambda m: m.group(2), joined)
    joined = re.sub(r"\*\*\*(?=\S)(.+?)(?<=\S)\*\*\*", r"\1", joined, flags=re.S)
    joined = re.sub(r"___(?=\S)(.+?)(?<=\S)___", r"\1", joined, flags=re.S)
    joined = re.sub(r"\*\*(?=\S)(.+?)(?<=\S)\*\*", r"\1", joined, flags=re.S)
    joined = re.sub(r"__(?=\S)(.+?)(?<=\S)__", r"\1", joined, flags=re.S)
    joined = re.sub(
        r"(?<![A-Za-z0-9_*])\*(?=\S)([^*\n]+?)(?<=\S)\*(?![A-Za-z0-9_*])",
        r"\1",
        joined,
    )
    joined = re.sub(
        r"(?<![A-Za-z0-9_])_(?=\S)([^_\n]+?)(?<=\S)_(?![A-Za-z0-9_])",
        r"\1",
        joined,
    )
    joined = re.sub(r"~~(?=\S)(.+?)(?<=\S)~~", r"\1", joined, flags=re.S)
    joined = _ESCAPE.sub(r"\1", joined)

    cleaned_lines = []
    for line in joined.split("\n"):
        line = re.sub(r"[ \t]+", " ", line).strip()
        if line:
            cleaned_lines.append(line)
    cleaned = "\n".join(cleaned_lines).strip()

    if len(cleaned) > MAX_SPEECH_CHARS:
        limit = MAX_SPEECH_CHARS - 1
        cut = cleaned[:limit]
        space = cut.rfind(" ")
        if space > limit // 2:
            cut = cut[:space]
        cleaned = cut.rstrip() + "\u2026"
    return cleaned


def _powershell_command(executable: str, script: str) -> list:
    encoded = base64.b64encode(script.encode("utf-16le")).decode("ascii")
    return [
        executable,
        "-NoLogo",
        "-NoProfile",
        "-NonInteractive",
        "-WindowStyle",
        "Hidden",
        "-EncodedCommand",
        encoded,
    ]


def _find_powershell(
    which: Optional[Callable[[str], Optional[str]]] = None,
) -> Optional[str]:
    if which is not None:
        return which("powershell.exe") or which("powershell")
    if os.name != "nt":
        return None
    root = os.environ.get("SystemRoot") or r"C:\Windows"
    candidate = os.path.join(
        root, "System32", "WindowsPowerShell", "v1.0", "powershell.exe"
    )
    try:
        if os.path.isfile(candidate):
            return candidate
    except OSError:
        pass
    return shutil.which("powershell.exe") or shutil.which("powershell")


def _terminate_process(process: Any) -> None:
    if process is None:
        return
    for name in ("kill", "terminate"):
        method = getattr(process, name, None)
        if callable(method):
            try:
                method()
                return
            except Exception:
                continue


class GuideVoice:
    """Speak one caption or answer at a time with cancellable local SAPI voice."""

    def __init__(
        self,
        *,
        executable: Optional[str] = None,
        popen: Any = None,
        which: Optional[Callable[[str], Optional[str]]] = None,
    ) -> None:
        self._executable = executable
        self._popen = popen
        self._which = which
        self._lock = threading.RLock()
        self._generation = 0
        self._process: Any = None
        self._thread: Optional[threading.Thread] = None
        self._speaking = False
        self._closed = False

    def _resolve_executable(self) -> Optional[str]:
        if self._executable:
            return self._executable
        return _find_powershell(self._which)

    def _cancel_locked(self) -> Any:
        self._generation += 1
        process = self._process
        self._process = None
        self._thread = None
        self._speaking = False
        _terminate_process(process)
        return process

    def speak(self, text: str) -> None:
        """Replace any current speech with ``text`` without blocking the caller."""

        if not isinstance(text, str):
            raise TypeError("text must be a string")
        cleaned = clean_text(text)

        with self._lock:
            if self._closed:
                return
            self._cancel_locked()
            generation = self._generation
            if not cleaned:
                return
            try:
                executable = self._resolve_executable()
            except Exception:
                return
            if not executable:
                return
            self._speaking = True
            thread = threading.Thread(
                target=self._run,
                args=(generation, executable, cleaned),
                name="guide-voice",
                daemon=True,
            )
            self._thread = thread
            try:
                thread.start()
            except Exception:
                self._thread = None
                self._speaking = False

    def _run(self, generation: int, executable: str, text: str) -> None:
        process = None
        try:
            with self._lock:
                if self._closed or generation != self._generation:
                    return
            popen = self._popen if self._popen is not None else subprocess.Popen
            process = popen(
                _powershell_command(executable, _SAPI_PLAY_SCRIPT),
                stdin=subprocess.PIPE,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                creationflags=CREATE_NO_WINDOW,
            )
            if process is None:
                return
            with self._lock:
                stale = self._closed or generation != self._generation
                if not stale:
                    self._process = process
            if stale:
                _terminate_process(process)
                return
            try:
                stream = process.stdin
                if stream is not None:
                    try:
                        stream.write(text.encode("utf-8", "replace"))
                    finally:
                        try:
                            stream.close()
                        except Exception:
                            pass
            except Exception:
                pass
            try:
                process.wait(timeout=MAX_SPEECH_SECONDS)
            except subprocess.TimeoutExpired:
                _terminate_process(process)
            except Exception:
                pass
        except Exception:
            pass
        finally:
            with self._lock:
                if generation == self._generation:
                    self._process = None
                    self._thread = None
                    self._speaking = False

    def stop(self) -> None:
        """Stop current speech immediately. Safe to call repeatedly."""

        with self._lock:
            self._cancel_locked()

    def close(self) -> None:
        """Stop speech and refuse further speech. Safe to call repeatedly."""

        with self._lock:
            self._closed = True
            self._cancel_locked()

    def is_speaking(self) -> bool:
        with self._lock:
            return self._speaking


def synthesize_wav(text: str, path: str) -> bool:
    """Self-test helper: synthesize synthetic text to WAV without playback."""

    if not isinstance(text, str) or not isinstance(path, str) or not path:
        return False
    cleaned = clean_text(text)
    if not cleaned:
        return False
    try:
        executable = _find_powershell()
    except Exception:
        return False
    if not executable:
        return False
    existed = os.path.exists(path)
    payload = json.dumps({"text": cleaned, "path": path}).encode("utf-8")
    try:
        completed = subprocess.run(
            _powershell_command(executable, _SAPI_WAV_SCRIPT),
            input=payload,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            timeout=30,
            creationflags=CREATE_NO_WINDOW,
            check=False,
        )
    except Exception:
        if not existed:
            try:
                os.remove(path)
            except OSError:
                pass
        return False
    ok = (
        completed.returncode == 0
        and os.path.isfile(path)
        and os.path.getsize(path) > 44
    )
    if not ok and not existed:
        try:
            os.remove(path)
        except OSError:
            pass
    return ok


__all__ = [
    "CREATE_NO_WINDOW",
    "GuideVoice",
    "MAX_SPEECH_CHARS",
    "MAX_SPEECH_SECONDS",
    "clean_text",
    "synthesize_wav",
]
