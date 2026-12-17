"""Direct output mode: transcribe a completed WAV with Minutes and paste text.

The BLE callback path only snapshots completed Opus frames and hands them to a
single background worker, so BLE and DONE acknowledgements are never blocked.
Cancelled, incomplete, overflowed or focus-changed dictations are not pasted.
Failed dictations keep their WAV so a later retry can put the text on the
clipboard without replaying the microphone.
"""

from __future__ import annotations

import ctypes
import json
import os
import subprocess
import sys
import tempfile
import threading
import time
import wave
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any, Callable, Dict, Iterable, List, Optional, Protocol

from .audio import (
    AudioError,
    MAX_PCM_BYTES,
    SAMPLE_RATE,
    write_wav,
)
from .config import app_dir
from .protocol import STATUS_FAILED, TYPE_DONE, DictationStatus, status_packet
from .status import status_from_direct_event

MAX_OPUS_FRAMES = 6000
MAX_OPUS_BYTES = 720000
MAX_TEXT_CHARS = 200000
MAX_TRANSCRIBE_TIMEOUT = 300.0
MAX_WORKER_STDOUT_BYTES = 1_000_000
MAX_WORKER_STDERR_BYTES = 65_536
IO_CHUNK_BYTES = 4096
IO_JOIN_SECONDS = 3.0
CREATE_NO_WINDOW = 0x08000000
FAILED_DIR_NAME = "failed"
FAILED_WAV_KEEP = 5
MAX_FAILED_WAV_BYTES = MAX_PCM_BYTES + 4096
FAILED_COPY_CHUNK_BYTES = 65_536


class DirectError(RuntimeError):
    """Base error for direct mode."""


class FailedWavError(DirectError):
    """Saved failed-dictation WAV could not be stored."""


class OverlapError(DirectError):
    """A previous dictation is still being processed."""


class MinutesNotFoundError(DirectError):
    """Minutes executable could not be located."""


class TranscriptionError(DirectError):
    """Minutes transcription failed or produced invalid output."""


class PasteError(DirectError):
    """Text could not be pasted."""


def failed_wav_dir() -> Path:
    return Path(app_dir()) / FAILED_DIR_NAME


def _failed_wav_stamp(stamp_ns: int) -> str:
    seconds, nanoseconds = divmod(stamp_ns, 1_000_000_000)
    return time.strftime("%Y%m%dT%H%M%S", time.gmtime(seconds)) + f"{nanoseconds:09d}"


def list_failed_wavs(directory: Optional[Any] = None) -> List[Path]:
    """Saved WAV files, newest first (timestamp names sort chronologically)."""

    target = Path(directory) if directory is not None else failed_wav_dir()
    try:
        entries = list(target.iterdir())
    except OSError:
        return []
    wavs: List[Path] = []
    for entry in entries:
        try:
            if entry.is_file() and entry.suffix.lower() == ".wav":
                wavs.append(entry)
        except OSError:
            continue
    wavs.sort(key=lambda path: path.name, reverse=True)
    return wavs


def latest_failed_wav(directory: Optional[Any] = None) -> Optional[Path]:
    wavs = list_failed_wavs(directory)
    return wavs[0] if wavs else None


def _prune_failed_wavs(directory: Path, keep: int) -> None:
    for old in list_failed_wavs(directory)[keep:]:
        try:
            old.unlink()
        except OSError:
            pass


def save_failed_wav(
    source: Any,
    *,
    directory: Optional[Any] = None,
    keep: int = FAILED_WAV_KEEP,
    now_ns: Optional[int] = None,
) -> Path:
    """Copy one failed WAV into the failed directory and keep the newest ``keep``."""

    if isinstance(keep, bool) or not isinstance(keep, int) or keep < 1:
        raise ValueError("keep must be a positive integer")
    src = Path(source)
    try:
        if not src.is_file():
            raise FailedWavError("failed WAV source not found")
    except OSError as exc:
        raise FailedWavError("failed WAV source not readable") from exc
    target_dir = Path(directory) if directory is not None else failed_wav_dir()
    stamp_ns = time.time_ns() if now_ns is None else now_ns
    if isinstance(stamp_ns, bool) or not isinstance(stamp_ns, int) or stamp_ns < 0:
        raise ValueError("now_ns must be a non-negative integer")
    try:
        target_dir.mkdir(parents=True, exist_ok=True)
        while True:
            dest = target_dir / (_failed_wav_stamp(stamp_ns) + ".wav")
            if not dest.exists():
                break
            stamp_ns += 1
        fd, temp_name = tempfile.mkstemp(
            prefix=".part_", suffix=".tmp", dir=str(target_dir)
        )
        os.close(fd)
        temp_dest = Path(temp_name)
    except OSError as exc:
        raise FailedWavError("failed WAV directory unavailable") from exc
    size = 0
    try:
        with open(src, "rb") as reader, open(temp_dest, "wb") as writer:
            while True:
                chunk = reader.read(FAILED_COPY_CHUNK_BYTES)
                if not chunk:
                    break
                size += len(chunk)
                if size > MAX_FAILED_WAV_BYTES:
                    raise FailedWavError("failed WAV too large")
                writer.write(chunk)
        os.replace(temp_dest, dest)
    except OSError as exc:
        try:
            temp_dest.unlink()
        except OSError:
            pass
        raise FailedWavError("failed WAV could not be saved") from exc
    except BaseException:
        try:
            temp_dest.unlink()
        except OSError:
            pass
        raise
    _prune_failed_wavs(target_dir, keep)
    return dest


def retry_latest_failed_wav(
    transcriber: Any,
    clipboard: Any,
    *,
    directory: Optional[Any] = None,
) -> bool:
    """Transcribe the newest saved WAV and copy its text; delete it on success.

    Returns False when there is no saved WAV. Transcription, text and clipboard
    failures propagate and leave the WAV in place so it can be retried again.
    """

    target = Path(directory) if directory is not None else failed_wav_dir()
    wav_path = latest_failed_wav(target)
    if wav_path is None:
        return False
    text = transcriber.transcribe(str(wav_path))
    if not isinstance(text, str) or len(text) > MAX_TEXT_CHARS:
        raise TranscriptionError("invalid retry text from saved WAV")
    if not text:
        raise TranscriptionError("empty retry text from saved WAV")
    clipboard.set_text(text)
    try:
        wav_path.unlink()
    except OSError:
        pass
    return True


class FocusTracker(Protocol):
    def current(self) -> int: ...


class Paster(Protocol):
    def paste(self, text: str) -> None: ...


class WindowsForegroundTracker:
    """Foreground window handle through user32 (0 when unavailable)."""

    def __init__(self) -> None:
        self._user32: Any = None

    def current(self) -> int:
        if sys.platform != "win32":
            return 0
        try:
            if self._user32 is None:
                self._user32 = ctypes.WinDLL("user32", use_last_error=True)
                self._user32.GetForegroundWindow.restype = ctypes.c_void_p
            handle = self._user32.GetForegroundWindow()
            return int(handle or 0)
        except Exception:
            return 0


CF_UNICODETEXT = 13
GMEM_MOVEABLE = 0x0002


def _clipboard_libs() -> tuple:
    if sys.platform != "win32":
        raise PasteError("clipboard requires Windows")
    user32 = ctypes.WinDLL("user32", use_last_error=True)
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel32.GlobalAlloc.argtypes = [ctypes.c_uint, ctypes.c_size_t]
    kernel32.GlobalAlloc.restype = ctypes.c_void_p
    kernel32.GlobalLock.argtypes = [ctypes.c_void_p]
    kernel32.GlobalLock.restype = ctypes.c_void_p
    kernel32.GlobalUnlock.argtypes = [ctypes.c_void_p]
    kernel32.GlobalUnlock.restype = ctypes.c_int
    kernel32.GlobalFree.argtypes = [ctypes.c_void_p]
    kernel32.GlobalFree.restype = ctypes.c_void_p
    user32.OpenClipboard.argtypes = [ctypes.c_void_p]
    user32.OpenClipboard.restype = ctypes.c_int
    user32.EmptyClipboard.restype = ctypes.c_int
    user32.CloseClipboard.restype = ctypes.c_int
    user32.SetClipboardData.argtypes = [ctypes.c_uint, ctypes.c_void_p]
    user32.SetClipboardData.restype = ctypes.c_void_p
    return user32, kernel32


def _clipboard_set_text(user32: Any, kernel32: Any, text: str) -> None:
    if len(text) > MAX_TEXT_CHARS:
        raise PasteError("text too large to paste")
    data = (text + "\0").encode("utf-16-le")
    handle = kernel32.GlobalAlloc(GMEM_MOVEABLE, len(data))
    if not handle:
        raise PasteError("clipboard allocation failed")
    try:
        pointer = kernel32.GlobalLock(handle)
        if not pointer:
            raise PasteError("clipboard lock failed")
        try:
            ctypes.memmove(pointer, data, len(data))
        finally:
            kernel32.GlobalUnlock(handle)
        if not user32.OpenClipboard(None):
            raise PasteError("clipboard open failed")
        try:
            if not user32.EmptyClipboard():
                raise PasteError("clipboard clear failed")
            if not user32.SetClipboardData(CF_UNICODETEXT, handle):
                raise PasteError("clipboard set failed")
            handle = None
        finally:
            user32.CloseClipboard()
    finally:
        if handle:
            kernel32.GlobalFree(handle)


class WindowsClipboard:
    """Write clipboard text through the Win32 API only; never sends keys."""

    def __init__(self) -> None:
        self._user32, self._kernel32 = _clipboard_libs()

    def set_text(self, text: str) -> None:
        if not isinstance(text, str) or not text:
            return
        try:
            _clipboard_set_text(self._user32, self._kernel32, text)
        except PasteError:
            raise
        except Exception as exc:
            raise PasteError("clipboard operation failed") from exc


class WindowsClipboardPaster:
    """Set clipboard text and paste with Ctrl+V only (never Enter)."""

    CF_UNICODETEXT = CF_UNICODETEXT
    GMEM_MOVEABLE = GMEM_MOVEABLE

    def __init__(self, key_sink: Any) -> None:
        self._user32, self._kernel32 = _clipboard_libs()
        from .keys import HoldKeyController, parse_key_spec

        self._spec = parse_key_spec("ctrl_left+v")
        self._key_sink = key_sink
        self._controller_cls = HoldKeyController

    def _set_text(self, text: str) -> None:
        _clipboard_set_text(self._user32, self._kernel32, text)

    def paste(self, text: str) -> None:
        if not isinstance(text, str) or not text:
            return
        if len(text) > MAX_TEXT_CHARS:
            raise PasteError("text too large to paste")
        try:
            self._set_text(text)
        except PasteError:
            raise
        except Exception as exc:
            raise PasteError("clipboard operation failed") from exc
        controller = self._controller_cls(self._spec, self._key_sink)
        controller.press()
        try:
            pass
        finally:
            controller.release()


def find_minutes_exe(
    explicit: Optional[str] = None,
    env: Optional[Dict[str, str]] = None,
) -> str:
    env_map = os.environ if env is None else env

    def valid(candidate: Any) -> Optional[str]:
        if not candidate:
            return None
        try:
            path = Path(str(candidate)).expanduser()
            if path.is_file() and path.suffix.lower() == ".exe":
                return str(path)
        except OSError:
            return None
        return None

    if explicit is not None:
        found = valid(explicit)
        if not found:
            raise MinutesNotFoundError("Minutes executable not found")
        return found

    found = valid(env_map.get("MINUTES_EXE"))
    if found:
        return found

    roots = []
    for key in ("LOCALAPPDATA", "PROGRAMFILES", "PROGRAMFILES(X86)", "ProgramFiles", "ProgramFiles(x86)"):
        value = env_map.get(key)
        if value and value not in roots:
            roots.append(value)
    candidates: List[Path] = []
    for root in roots:
        base = Path(root)
        candidates.extend(
            [
                base / "Programs" / "Minutes" / "Minutes.exe",
                base / "Minutes" / "Minutes.exe",
            ]
        )
    for candidate in candidates:
        found = valid(candidate)
        if found:
            return found
    raise MinutesNotFoundError("Minutes executable not found")


def _os_code(exc: OSError) -> int:
    code = getattr(exc, "winerror", None)
    if code is None:
        code = getattr(exc, "errno", 0)
    try:
        return int(code or 0)
    except (TypeError, ValueError):
        return 0


def _read_bounded(stream: Any, cap: int, buffer: bytearray, overflow: List[bool], index: int) -> None:
    try:
        while True:
            chunk = stream.read(IO_CHUNK_BYTES)
            if not chunk:
                break
            if isinstance(chunk, str):
                chunk = chunk.encode("utf-8", errors="replace")
            chunk = bytes(chunk)
            remaining = cap - len(buffer)
            if remaining > 0:
                buffer.extend(chunk[:remaining])
            if len(chunk) > remaining:
                overflow[index] = True
    except Exception:
        return


def _join_readers(threads: List[threading.Thread]) -> None:
    deadline = time.monotonic() + IO_JOIN_SECONDS
    for thread in threads:
        remaining = deadline - time.monotonic()
        if remaining <= 0.0:
            break
        thread.join(remaining)


def _kill_process(process: Any) -> None:
    kill = getattr(process, "kill", None)
    if kill is not None:
        try:
            kill()
        except Exception:
            pass
    try:
        process.wait(timeout=1.0)
    except Exception:
        pass


class MinutesTranscriber:
    """Run ``Minutes.exe --transcribe-file TEMP.wav --json`` without a shell."""

    def __init__(
        self,
        exe: str,
        *,
        timeout: float = 30.0,
        popen: Optional[Callable[..., Any]] = None,
    ) -> None:
        if not isinstance(exe, str) or not exe.strip():
            raise MinutesNotFoundError("Minutes executable not configured")
        if isinstance(timeout, bool) or not isinstance(timeout, (int, float)):
            raise ValueError("timeout must be numeric")
        timeout = float(timeout)
        if not (0.0 < timeout <= MAX_TRANSCRIBE_TIMEOUT):
            raise ValueError("timeout out of range")
        self._exe = exe
        self._timeout = timeout
        self._popen = popen if popen is not None else subprocess.Popen

    def _timeout_for(self, wav_path: str) -> float:
        """Base budget plus one second per second of audio, so long dictation is not killed."""

        try:
            with wave.open(str(wav_path), "rb") as wav:
                audio_s = wav.getnframes() / float(wav.getframerate() or SAMPLE_RATE)
        except Exception:
            audio_s = 0.0
        return min(MAX_TRANSCRIBE_TIMEOUT, self._timeout + audio_s)

    def transcribe(self, wav_path: str) -> str:
        argv = [self._exe, "--transcribe-file", str(wav_path), "--json"]
        kwargs: Dict[str, Any] = {
            "stdin": subprocess.DEVNULL,
            "stdout": subprocess.PIPE,
            "stderr": subprocess.PIPE,
            "shell": False,
        }
        if os.name == "nt":
            kwargs["creationflags"] = CREATE_NO_WINDOW
        try:
            process = self._popen(argv, **kwargs)
        except OSError as exc:
            code = _os_code(exc)
            raise TranscriptionError(
                f"Minutes launch failed error={code}", code
            ) from exc
        except Exception as exc:
            raise TranscriptionError("Minutes launch failed") from exc
        stdout_buffer = bytearray()
        stderr_buffer = bytearray()
        overflow = [False, False]
        threads: List[threading.Thread] = []
        for index, (attr, cap, buffer) in enumerate(
            (
                ("stdout", MAX_WORKER_STDOUT_BYTES, stdout_buffer),
                ("stderr", MAX_WORKER_STDERR_BYTES, stderr_buffer),
            )
        ):
            stream = getattr(process, attr, None)
            if stream is None:
                continue
            thread = threading.Thread(
                target=_read_bounded,
                args=(stream, cap, buffer, overflow, index),
                daemon=True,
                name=f"bridge-minutes-{attr}",
            )
            thread.start()
            threads.append(thread)
        failure: Optional[TranscriptionError] = None
        returncode: Any = None
        try:
            returncode = process.wait(timeout=self._timeout_for(wav_path))
        except subprocess.TimeoutExpired:
            failure = TranscriptionError("Minutes transcription timed out", 124)
        except OSError as exc:
            code = _os_code(exc)
            failure = TranscriptionError(
                f"Minutes wait failed error={code}", code
            )
        except Exception:
            failure = TranscriptionError("Minutes wait failed")
        if failure is not None:
            _kill_process(process)
            _join_readers(threads)
            raise failure
        _join_readers(threads)
        if overflow[0]:
            raise TranscriptionError("Minutes output exceeded limit")
        if returncode is None:
            returncode = getattr(process, "returncode", None)
        if returncode != 0:
            if isinstance(returncode, int) and not isinstance(returncode, bool):
                code = int(returncode)
            else:
                code = -1
            raise TranscriptionError(f"Minutes exited with code {code}", code)
        stdout = bytes(stdout_buffer).decode("utf-8", errors="replace")
        if not stdout:
            raise TranscriptionError("Minutes produced no JSON output")
        try:
            payload = json.loads(stdout)
        except (ValueError, TypeError) as exc:
            raise TranscriptionError("Minutes produced invalid JSON") from exc
        if not isinstance(payload, dict) or "text" not in payload:
            raise TranscriptionError("Minutes JSON missing text field")
        text = payload["text"]
        if not isinstance(text, str):
            raise TranscriptionError("Minutes JSON text is not a string")
        if len(text) > MAX_TEXT_CHARS:
            raise TranscriptionError("Minutes text too large")
        return text


POLISH_MIN_TIMEOUT = 8.0
POLISH_MAX_TIMEOUT = 30.0
POLISH_CHARS_PER_SECOND = 200.0
MAX_POLISH_STDOUT_BYTES = 1_000_000


def _is_supported_text(text: str) -> bool:
    """True for text Minutes can accept: no NUL and no lone surrogates."""

    if not isinstance(text, str) or "\x00" in text:
        return False
    try:
        text.encode("utf-8")
    except UnicodeEncodeError:
        return False
    return True


class MinutesPolisher:
    """Polish text with ``Minutes.exe --post-process --json`` and raw UTF-8 on stdin.

    Every failure (launch, timeout, non-zero exit, malformed or oversized output,
    blank result, unsupported text) returns the exact original text so a dictation
    is never lost to polishing.
    """

    def __init__(
        self,
        exe: str,
        *,
        popen: Optional[Callable[..., Any]] = None,
    ) -> None:
        if not isinstance(exe, str) or not exe.strip():
            raise MinutesNotFoundError("Minutes executable not configured")
        self._exe = exe
        self._popen = popen if popen is not None else subprocess.Popen

    @staticmethod
    def _timeout_for(text: str) -> float:
        """Minutes budget: 8 seconds plus one per 200 characters, capped at 30."""

        budget = POLISH_MIN_TIMEOUT + len(text) / POLISH_CHARS_PER_SECOND
        return max(POLISH_MIN_TIMEOUT, min(POLISH_MAX_TIMEOUT, budget))

    def polish(self, text: str) -> str:
        if not isinstance(text, str) or not text:
            return text
        if len(text) > MAX_TEXT_CHARS:
            return text
        if not _is_supported_text(text):
            return text
        argv = [self._exe, "--post-process", "--json"]
        kwargs: Dict[str, Any] = {
            "stdin": subprocess.PIPE,
            "stdout": subprocess.PIPE,
            "stderr": subprocess.DEVNULL,
            "shell": False,
        }
        if os.name == "nt":
            kwargs["creationflags"] = CREATE_NO_WINDOW
        try:
            process = self._popen(argv, **kwargs)
        except Exception:
            return text
        stdin = getattr(process, "stdin", None)
        stdout = getattr(process, "stdout", None)
        if stdin is None or stdout is None:
            self._cleanup(process, [])
            return text
        stdout_buffer = bytearray()
        overflow = [False]
        reader = threading.Thread(
            target=_read_bounded,
            args=(stdout, MAX_POLISH_STDOUT_BYTES, stdout_buffer, overflow, 0),
            daemon=True,
            name="bridge-polish-stdout",
        )
        try:
            reader.start()
        except Exception:
            self._cleanup(process, [])
            return text
        write_failed = [False]

        def write_stdin() -> None:
            try:
                stdin.write(text.encode("utf-8"))
                stdin.close()
            except Exception:
                write_failed[0] = True

        writer = threading.Thread(
            target=write_stdin, daemon=True, name="bridge-polish-stdin"
        )
        try:
            writer.start()
        except Exception:
            self._cleanup(process, [reader])
            return text
        timed_out = False
        returncode: Any = None
        try:
            returncode = process.wait(timeout=self._timeout_for(text))
        except subprocess.TimeoutExpired:
            timed_out = True
        except Exception:
            timed_out = True
        if timed_out:
            self._cleanup(process, [reader, writer])
            return text
        reader.join(IO_JOIN_SECONDS)
        writer.join(IO_JOIN_SECONDS)
        if write_failed[0] or overflow[0]:
            return text
        if returncode != 0:
            return text
        try:
            raw = bytes(stdout_buffer).decode("utf-8", errors="strict")
        except UnicodeDecodeError:
            return text
        if not raw:
            return text
        try:
            payload = json.loads(raw)
        except (ValueError, TypeError):
            return text
        if not isinstance(payload, dict):
            return text
        polished = payload.get("text")
        if not isinstance(polished, str):
            return text
        if not polished.strip():
            return text
        if len(polished) > MAX_TEXT_CHARS:
            return text
        if not _is_supported_text(polished):
            return text
        return polished

    @staticmethod
    def _cleanup(process: Any, threads: List[threading.Thread]) -> None:
        """Kill the child and reap readers; never raise, so paste is never blocked."""

        try:
            _kill_process(process)
        except Exception:
            pass
        try:
            _join_readers(threads)
        except Exception:
            pass


class DirectPipeline:
    """Single-worker decode/transcribe/paste pipeline with overlap protection."""

    def __init__(
        self,
        decoder: Any,
        transcriber: Any,
        paster: Paster,
        focus: FocusTracker,
        *,
        on_status: Optional[Callable[[str, int], None]] = None,
        on_dictation_status: Optional[Callable[[DictationStatus], None]] = None,
        temp_dir: Optional[str] = None,
        failed_dir: Optional[Any] = None,
        max_frames: int = MAX_OPUS_FRAMES,
        polisher: Optional[Any] = None,
        polish_enabled: Optional[Callable[[], bool]] = None,
    ) -> None:
        if max_frames < 1:
            raise ValueError("max_frames must be >= 1")
        if failed_dir is not None and (
            not isinstance(failed_dir, (str, Path)) or not str(failed_dir).strip()
        ):
            raise ValueError("failed_dir must be a non-empty path")
        self._decoder = decoder
        self._transcriber = transcriber
        self._paster = paster
        self._polisher = polisher
        self._polish_enabled = polish_enabled
        self._focus = focus
        self._on_status = on_status
        self._on_dictation_status = on_dictation_status
        self._temp_dir = temp_dir
        self._failed_dir = Path(failed_dir) if failed_dir is not None else None
        self._max_frames = max_frames
        self._lock = threading.Lock()
        self._busy = False
        self._closed = False
        self._executor: Optional[ThreadPoolExecutor] = None
        self._idle = threading.Event()
        self._idle.set()

    @property
    def busy(self) -> bool:
        with self._lock:
            return self._busy

    def _status(self, event: str, number: int = 0) -> Optional[DictationStatus]:
        if self._on_status is not None:
            try:
                self._on_status(event, int(number))
            except Exception:
                pass
        try:
            status = status_from_direct_event(event, int(number))
        except Exception:
            status = None
        if status is not None and self._on_dictation_status is not None:
            try:
                self._on_dictation_status(status)
            except Exception:
                pass
        return status

    def _should_polish(self) -> bool:
        if self._polisher is None or self._polish_enabled is None:
            return False
        try:
            return bool(self._polish_enabled())
        except Exception:
            return False

    def _keep_failed_wav(self, wav_path: Optional[str]) -> None:
        if self._failed_dir is None or wav_path is None:
            return
        try:
            save_failed_wav(wav_path, directory=self._failed_dir)
        except Exception:
            pass

    def submit(
        self,
        frames: Iterable[bytes],
        token: int,
        expected_hwnd: int,
        validator: Optional[Callable[[int], bool]] = None,
    ) -> bool:
        try:
            snapshot = tuple(bytes(frame) for frame in frames)
        except (TypeError, ValueError):
            return False
        if not snapshot:
            return False
        if len(snapshot) > self._max_frames:
            return False
        if any(not (1 <= len(frame) <= 120) for frame in snapshot):
            return False
        with self._lock:
            if self._closed or self._busy:
                self._status("overlap_skipped", 0)
                return False
            if self._executor is None:
                self._executor = ThreadPoolExecutor(
                    max_workers=1, thread_name_prefix="bridge-direct"
                )
            self._busy = True
            self._idle.clear()
            try:
                self._executor.submit(
                    self._run_job, snapshot, token, expected_hwnd, validator
                )
            except Exception:
                self._busy = False
                self._idle.set()
                return False
        return True

    def _run_job(
        self,
        frames: tuple,
        token: int,
        expected_hwnd: int,
        validator: Optional[Callable[[int], bool]],
    ) -> None:
        temp_path: Optional[str] = None

        def emit(event: str, number: int = 0) -> None:
            try:
                mapped = status_from_direct_event(event, number)
            except Exception:
                mapped = None
            if (
                mapped is not None
                and mapped.code == STATUS_FAILED
                and temp_path is not None
            ):
                self._keep_failed_wav(temp_path)
            self._status(event, number)

        def create_temp_wav(data: bytes) -> bool:
            nonlocal temp_path
            path: Optional[str] = None
            fd: Optional[int] = None
            try:
                fd, path = tempfile.mkstemp(
                    prefix="passport_", suffix=".wav", dir=self._temp_dir
                )
                os.close(fd)
                fd = None
                write_wav(path, data)
                temp_path = path
                return True
            except Exception:
                if fd is not None:
                    try:
                        os.close(fd)
                    except OSError:
                        pass
                if path is not None:
                    try:
                        os.unlink(path)
                    except OSError:
                        pass
                return False

        try:
            if validator is not None and not validator(token):
                emit("cancelled", 0)
                return
            focus_ok = expected_hwnd != 0 and self._focus.current() == expected_hwnd
            pcm = bytearray()
            decode_failed = False
            try:
                self._decoder.reset()
                for frame in frames:
                    chunk = self._decoder.decode(frame)
                    if len(pcm) + len(chunk) > MAX_PCM_BYTES:
                        raise AudioError("decoded audio too large")
                    pcm.extend(chunk)
            except AudioError:
                decode_failed = True
            if not focus_ok or decode_failed or not pcm:
                create_temp_wav(bytes(pcm))
                if not focus_ok:
                    emit("focus_changed", 0)
                elif decode_failed:
                    emit("decode_error", 0)
                else:
                    emit("empty_audio", 0)
                return
            if not create_temp_wav(bytes(pcm)):
                emit("temp_error", 0)
                return
            if validator is not None and not validator(token):
                emit("cancelled", 0)
                return
            if expected_hwnd == 0 or self._focus.current() != expected_hwnd:
                emit("focus_changed", 0)
                return
            emit("transcribing", 0)
            try:
                text = self._transcriber.transcribe(temp_path)
            except MinutesNotFoundError:
                emit("minutes_not_found", 0)
                return
            except TranscriptionError as exc:
                emit("transcribe_error", _numeric_code(exc))
                return
            except Exception:
                emit("transcribe_error", 0)
                return
            if not isinstance(text, str) or len(text) > MAX_TEXT_CHARS:
                emit("invalid_text", 0)
                return
            if not text:
                emit("empty_text", 0)
                return
            if validator is not None and not validator(token):
                emit("cancelled", 0)
                return
            if expected_hwnd == 0 or self._focus.current() != expected_hwnd:
                emit("focus_changed", 0)
                return
            if self._should_polish():
                emit("polishing", 0)
                if validator is not None and not validator(token):
                    emit("cancelled", 0)
                    return
                if expected_hwnd == 0 or self._focus.current() != expected_hwnd:
                    emit("focus_changed", 0)
                    return
                try:
                    polished = self._polisher.polish(text)
                except Exception:
                    polished = text
                if (
                    isinstance(polished, str)
                    and polished
                    and len(polished) <= MAX_TEXT_CHARS
                    and _is_supported_text(polished)
                ):
                    text = polished
                if validator is not None and not validator(token):
                    emit("cancelled", 0)
                    return
                if expected_hwnd == 0 or self._focus.current() != expected_hwnd:
                    emit("focus_changed", 0)
                    return
            try:
                self._paster.paste(text)
            except Exception:
                emit("paste_error", 0)
                return
            emit("pasted", len(text))
        except Exception:
            emit("internal_error", 0)
        finally:
            if temp_path is not None:
                try:
                    os.unlink(temp_path)
                except OSError:
                    pass
            with self._lock:
                self._busy = False
                self._idle.set()

    def wait_idle(self, timeout: Optional[float] = None) -> bool:
        return self._idle.wait(timeout)

    def close(self, wait: bool = True) -> None:
        with self._lock:
            self._closed = True
            executor = self._executor
        if executor is not None:
            executor.shutdown(wait=wait)


def _numeric_code(exc: BaseException) -> int:
    try:
        code = int(getattr(exc, "args", (0,))[-1]) if getattr(exc, "args", None) else 0
        return code if 0 <= code <= 0xFFFFFFFF else 0
    except Exception:
        return 1


class DirectSink:
    """Collect completed session Opus frames; only flush() submits work."""

    def __init__(
        self,
        pipeline: DirectPipeline,
        *,
        max_frames: int = MAX_OPUS_FRAMES,
        max_bytes: int = MAX_OPUS_BYTES,
    ) -> None:
        if max_frames < 1 or max_bytes < 1:
            raise ValueError("buffer bounds must be positive")
        self._pipeline = pipeline
        self._max_frames = max_frames
        self._max_bytes = max_bytes
        self._capturing = False
        self._frames: List[bytes] = []
        self._bytes = 0
        self._overflow = False
        self._token = 0
        self._hwnd = 0
        self._validator: Optional[Callable[[int], bool]] = None

    @property
    def buffered_frames(self) -> int:
        return len(self._frames)

    def begin(
        self,
        token: int,
        expected_hwnd: int,
        validator: Optional[Callable[[int], bool]] = None,
    ) -> None:
        self._capturing = True
        self._frames = []
        self._bytes = 0
        self._overflow = False
        self._token = int(token)
        self._hwnd = int(expected_hwnd)
        self._validator = validator

    def write(self, payload: bytes) -> None:
        if not self._capturing or self._overflow:
            return
        data = bytes(payload)
        if (
            len(self._frames) >= self._max_frames
            or self._bytes + len(data) > self._max_bytes
        ):
            self._overflow = True
            self._frames = []
            self._bytes = 0
            return
        self._frames.append(data)
        self._bytes += len(data)

    def flush(self) -> None:
        if not self._capturing:
            return
        frames = tuple(self._frames)
        token = self._token
        hwnd = self._hwnd
        validator = self._validator
        overflow = self._overflow
        self._capturing = False
        self._frames = []
        self._bytes = 0
        self._overflow = False
        self._token = 0
        self._hwnd = 0
        self._validator = None
        if overflow or not frames:
            return
        self._pipeline.submit(frames, token, hwnd, validator)

    def abort(self) -> None:
        self._capturing = False
        self._frames = []
        self._bytes = 0
        self._overflow = False
        self._token = 0
        self._hwnd = 0
        self._validator = None


class DirectControl:
    """Session control for direct mode: no held key, focus gating on paste."""

    def __init__(
        self,
        sink: DirectSink,
        focus: FocusTracker,
        outbound: Any,
        *,
        pipeline: Optional[DirectPipeline] = None,
    ) -> None:
        self._sink = sink
        self._focus = focus
        self._outbound = outbound
        self._pipeline = pipeline
        self._epoch = 0
        self._closed = False
        self._session_lock = threading.Lock()
        self._session: Optional[int] = None
        self.presses = 0
        self.releases = 0
        self.aborts = 0

    def is_valid(self, token: int) -> bool:
        return not self._closed and token == self._epoch

    def press(self) -> None:
        if self._closed:
            raise DirectError("direct control is closed")
        if self._pipeline is not None and self._pipeline.busy:
            raise OverlapError("previous dictation is still processing")
        self._epoch += 1
        hwnd = self._focus.current()
        if not isinstance(hwnd, int):
            hwnd = 0
        self._sink.begin(self._epoch, hwnd, self.is_valid)
        self.presses += 1

    def release(self) -> None:
        self.releases += 1

    def abort(self) -> None:
        self._epoch += 1
        with self._session_lock:
            self._session = None
        self._sink.abort()
        self.aborts += 1

    def link_lost(self) -> None:
        self._epoch += 1
        with self._session_lock:
            self._session = None
        self._sink.abort()

    def force_release(self) -> None:
        self.link_lost()

    def shutdown(self) -> None:
        self._closed = True
        self.link_lost()

    def send(self, packet: Any) -> None:
        if getattr(packet, "type", None) == TYPE_DONE:
            with self._session_lock:
                self._session = packet.session
        self._outbound.send(packet)

    def send_status(self, status: DictationStatus) -> None:
        with self._session_lock:
            session = self._session
        if session is None:
            return
        self._outbound.send(status_packet(session, status))


__all__ = [
    "DirectControl",
    "DirectError",
    "DirectPipeline",
    "FAILED_DIR_NAME",
    "FAILED_WAV_KEEP",
    "FailedWavError",
    "MAX_POLISH_STDOUT_BYTES",
    "MAX_WORKER_STDOUT_BYTES",
    "DirectSink",
    "MAX_FAILED_WAV_BYTES",
    "MAX_OPUS_BYTES",
    "MAX_OPUS_FRAMES",
    "MAX_TEXT_CHARS",
    "MinutesNotFoundError",
    "MinutesPolisher",
    "MinutesTranscriber",
    "OverlapError",
    "POLISH_CHARS_PER_SECOND",
    "POLISH_MAX_TIMEOUT",
    "POLISH_MIN_TIMEOUT",
    "PasteError",
    "TranscriptionError",
    "WindowsClipboard",
    "WindowsClipboardPaster",
    "WindowsForegroundTracker",
    "failed_wav_dir",
    "find_minutes_exe",
    "latest_failed_wav",
    "list_failed_wavs",
    "retry_latest_failed_wav",
    "save_failed_wav",
]
