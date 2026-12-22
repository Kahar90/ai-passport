"""Speaks a drawing's lines one after another, with Windows' own offline voice.

One hidden helper turns each line into sound ahead of time, so a line starts
the moment its part of the drawing is due. Text goes to the helper through its
standard input, never on a command line.
"""

from __future__ import annotations

import base64
import json
import os
import subprocess
import tempfile
import threading
import wave
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional

from .explain import seconds_to_say
from .guide_voice import CREATE_NO_WINDOW, _find_powershell, _powershell_command, clean_text

SOUND_SECONDS = 8.0  # the longest wait for one line's sound

_SCRIPT = r"""
$ErrorActionPreference = 'Stop'
Add-Type -AssemblyName System.Speech
$synth = New-Object System.Speech.Synthesis.SpeechSynthesizer
while ($null -ne ($line = [Console]::In.ReadLine())) {
    try {
        $job = [Text.Encoding]::UTF8.GetString([Convert]::FromBase64String($line)) | ConvertFrom-Json
        $synth.SetOutputToWaveFile([string]$job.path)
        $synth.Speak([string]$job.text)
        $synth.SetOutputToNull()
        [Console]::Out.WriteLine('1')
    } catch { [Console]::Out.WriteLine('0') }
    [Console]::Out.Flush()
}
"""


class _Synth:
    """The helper process. ``make`` turns one line into a sound file."""

    def __init__(self) -> None:
        self._process: Any = None

    def make(self, text: str, path: str) -> bool:
        if self._process is None or self._process.poll() is not None:
            shell = _find_powershell()
            if not shell:
                return False
            self._process = subprocess.Popen(
                _powershell_command(shell, _SCRIPT),
                stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                creationflags=CREATE_NO_WINDOW,
            )
        job = base64.b64encode(json.dumps({"text": text, "path": path}).encode("utf-8"))
        self._process.stdin.write(job + b"\n")
        self._process.stdin.flush()
        return self._process.stdout.readline().strip() == b"1"

    def close(self) -> None:
        process, self._process = self._process, None
        if process is not None:
            try:
                process.kill()
                process.stdin.close()
                process.stdout.close()
            except Exception:
                pass


def _play(path: Optional[str]) -> None:
    try:
        import winsound

        if path is None:
            winsound.PlaySound(None, 0)
        else:
            winsound.PlaySound(
                path, winsound.SND_FILENAME | winsound.SND_ASYNC | winsound.SND_NODEFAULT
            )
    except Exception:
        pass


def _seconds(path: str) -> float:
    try:
        with wave.open(path, "rb") as sound:
            return sound.getnframes() / float(sound.getframerate() or 1)
    except (OSError, wave.Error, EOFError):
        return 0.0


class LineVoice:
    """``prepare`` each line as soon as it is known, then ``say`` it when it is due.

    ``say`` calls ``started`` when its sound begins and ``ended`` when it has
    ended, from another thread. A line without sound still takes its time, so
    the drawing goes on. ``stop`` ends all of it: no callback comes after.
    """

    def __init__(self, synth: Any = None, play: Callable[[Optional[str]], None] = _play) -> None:
        self._synth = synth if synth is not None else _Synth()
        self._play = play
        self._change = threading.Condition()
        self._turn = 0
        self._closed = False
        self._jobs: List[tuple] = []
        self._sounds: Dict[int, Optional[str]] = {}
        self._due: List[tuple] = []
        self._folder: Optional[tempfile.TemporaryDirectory] = None
        self._threads: List[threading.Thread] = []

    def _start(self) -> None:
        if self._threads:
            return
        self._folder = tempfile.TemporaryDirectory(prefix="passport-voice-", ignore_cleanup_errors=True)
        for work, name in ((self._make, "line-voice-make"), (self._speak, "line-voice-speak")):
            thread = threading.Thread(target=work, name=name, daemon=True)
            self._threads.append(thread)
            thread.start()

    def prepare(self, number: int, text: str) -> None:
        with self._change:
            if self._closed:
                return
            self._start()
            self._jobs.append((self._turn, number, clean_text(text)))
            self._change.notify_all()

    def say(
        self, number: int, text: str, started: Callable[[], None], ended: Callable[[], None]
    ) -> None:
        with self._change:
            if self._closed:
                return
            self._start()
            self._due.append((self._turn, number, text, started, ended))
            self._change.notify_all()

    def stop(self) -> None:
        with self._change:
            self._turn += 1
            self._jobs.clear()
            self._due.clear()
            gone, self._sounds = list(self._sounds.values()), {}
            self._change.notify_all()
        self._play(None)
        for path in gone:
            if path:
                try:
                    os.unlink(path)
                except OSError:
                    pass

    def close(self) -> None:
        self.stop()
        with self._change:
            self._closed = True
            self._change.notify_all()
        self._synth.close()
        threads, self._threads = self._threads, []
        for thread in threads:
            if thread is not threading.current_thread():
                thread.join(2.0)
        if self._folder is not None:
            self._folder.cleanup()
            self._folder = None

    def _make(self) -> None:
        while True:
            with self._change:
                while not self._jobs and not self._closed:
                    self._change.wait()
                if self._closed:
                    return
                turn, number, text = self._jobs.pop(0)
                folder = self._folder.name if self._folder else tempfile.gettempdir()
            path: Optional[str] = str(Path(folder) / f"{turn}-{number}.wav")
            try:
                if not text or not self._synth.make(text, path) or _seconds(path) <= 0:
                    path = None
            except Exception:
                self._synth.close()
                path = None
            with self._change:
                if turn == self._turn:
                    self._sounds[number] = path
                    self._change.notify_all()

    def _speak(self) -> None:
        while True:
            with self._change:
                while not self._due and not self._closed:
                    self._change.wait()
                if self._closed:
                    return
                turn, number, text, started, ended = self._due.pop(0)
                self._change.wait_for(
                    lambda: self._closed or turn != self._turn or number in self._sounds,
                    SOUND_SECONDS,
                )
                if self._closed or turn != self._turn:
                    continue
                path = self._sounds.get(number)
            length = _seconds(path) if path else 0.0
            if length > 0:
                self._play(path)
            else:
                length = seconds_to_say(text)
            self._tell(turn, started)
            with self._change:
                self._change.wait_for(lambda: self._closed or turn != self._turn, length)
            self._tell(turn, ended)

    def _tell(self, turn: int, callback: Callable[[], None]) -> None:
        with self._change:
            if self._closed or turn != self._turn:
                return
        try:
            callback()
        except Exception:
            pass
