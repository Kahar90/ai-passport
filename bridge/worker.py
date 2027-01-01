"""Runs the speech engine (``engine/``) and talks to it over its stdin and stdout.

Every request gets one response. Each is framed as::

    u32 LE json byte count, UTF-8 JSON, u32 LE PCM byte count, PCM float32 LE
"""

from __future__ import annotations

import json
import math
import os
import queue
import struct
import subprocess
import threading
import time
from typing import Any, Callable, Iterable, List, Optional

from .audio import MAX_PCM_BYTES, SAMPLE_RATE
from .direct import CREATE_NO_WINDOW, MAX_TEXT_CHARS

MAX_WORKER_JSON_BYTES = 4_000_000
MAX_WORKER_PCM_BYTES = MAX_PCM_BYTES * 2
MAX_VOCABULARY_WORDS = 1000
MAX_VOCABULARY_WORD_CHARS = 500

HELLO_TIMEOUT = 10.0
LOAD_TIMEOUT = 120.0
RUN_BASE_TIMEOUT = 20.0
RUN_MAX_TIMEOUT = 180.0
POLL_INTERVAL = 0.05
CLOSE_JOIN_SECONDS = 2.0


class WorkerError(RuntimeError):
    """The worker could not complete a request safely."""


class WorkerCancelled(WorkerError):
    """The worker request was cancelled by the caller."""


def encode_frame(payload: Any, pcm: bytes = b"") -> bytes:
    """Encode one protocol frame with little-endian length prefixes."""

    if not isinstance(payload, dict):
        raise ValueError("payload must be a dict")
    if not isinstance(pcm, (bytes, bytearray, memoryview)):
        raise ValueError("PCM must be bytes")
    pcm_bytes = bytes(pcm)
    if len(pcm_bytes) > MAX_WORKER_PCM_BYTES:
        raise ValueError("PCM frame too large")
    json_bytes = json.dumps(
        payload, ensure_ascii=False, separators=(",", ":")
    ).encode("utf-8", errors="strict")
    if len(json_bytes) > MAX_WORKER_JSON_BYTES:
        raise ValueError("JSON frame too large")
    return (
        struct.pack("<I", len(json_bytes))
        + json_bytes
        + struct.pack("<I", len(pcm_bytes))
        + pcm_bytes
    )


def s16le_to_f32le(pcm: bytes) -> bytes:
    """Convert 16-bit mono PCM to normalized float32 little-endian."""

    if not isinstance(pcm, (bytes, bytearray, memoryview)):
        raise ValueError("PCM must be bytes")
    data = bytes(pcm)
    if len(data) % 2:
        raise ValueError("PCM must be 16-bit aligned")
    if not data:
        return b""
    from .arrays import np

    samples = np.frombuffer(data, dtype="<i2").astype(np.float32)
    samples /= np.float32(32768.0)
    return samples.astype("<f4").tobytes()


def run_options(vocabulary: Iterable[str] = ()) -> dict:
    """Build the exact Run options object for one transcript segment."""

    words = list(vocabulary)
    if len(words) > MAX_VOCABULARY_WORDS:
        raise ValueError("vocabulary too large")
    for word in words:
        if not isinstance(word, str) or len(word) > MAX_VOCABULARY_WORD_CHARS:
            raise ValueError("invalid vocabulary entry")
    return {
        "task": "Transcribe",
        "timestamps": "Auto",
        "pnc": "Default",
        "itn": "Default",
        "diarize": "Default",
        "language": None,
        "target_language": None,
        "keep_special_tags": False,
        "spec_k_drafts": -1,
        "family": None,
        "vocabulary": words,
        "prompt": None,
        "prefix": None,
    }


def _kill_process(process: Any) -> None:
    kill = getattr(process, "kill", None)
    if callable(kill):
        try:
            kill()
        except Exception:
            pass
    wait = getattr(process, "wait", None)
    if callable(wait):
        try:
            wait(timeout=1.0)
        except Exception:
            pass


def _close_streams(process: Any) -> None:
    for name in ("stdin", "stdout", "stderr"):
        stream = getattr(process, name, None)
        if stream is None:
            continue
        close = getattr(stream, "close", None)
        if callable(close):
            try:
                close()
            except Exception:
                pass


class TranscriptWorker:
    """One speech engine that runs, and the model that it holds."""

    def __init__(
        self,
        exe: str,
        *,
        popen: Optional[Callable[..., Any]] = None,
        hello_timeout: Optional[float] = None,
        load_timeout: Optional[float] = None,
        run_base_timeout: Optional[float] = None,
        run_max_timeout: Optional[float] = None,
        max_json_bytes: Optional[int] = None,
        max_pcm_bytes: Optional[int] = None,
        poll_interval: Optional[float] = None,
    ) -> None:
        if not isinstance(exe, str) or not exe.strip():
            raise ValueError("exe must be a non-empty string")
        if hello_timeout is None:
            hello_timeout = HELLO_TIMEOUT
        if load_timeout is None:
            load_timeout = LOAD_TIMEOUT
        if run_base_timeout is None:
            run_base_timeout = RUN_BASE_TIMEOUT
        if run_max_timeout is None:
            run_max_timeout = RUN_MAX_TIMEOUT
        if max_json_bytes is None:
            max_json_bytes = MAX_WORKER_JSON_BYTES
        if max_pcm_bytes is None:
            max_pcm_bytes = MAX_WORKER_PCM_BYTES
        if poll_interval is None:
            poll_interval = POLL_INTERVAL
        for name, value in (
            ("hello_timeout", hello_timeout),
            ("load_timeout", load_timeout),
            ("run_base_timeout", run_base_timeout),
            ("run_max_timeout", run_max_timeout),
            ("poll_interval", poll_interval),
        ):
            if isinstance(value, bool) or not isinstance(value, (int, float)):
                raise ValueError(f"{name} must be numeric")
            number = float(value)
            if not math.isfinite(number) or number <= 0.0:
                raise ValueError(f"{name} must be positive")
        for name, value in (
            ("max_json_bytes", max_json_bytes),
            ("max_pcm_bytes", max_pcm_bytes),
        ):
            if isinstance(value, bool) or not isinstance(value, int) or value < 1:
                raise ValueError(f"{name} must be a positive integer")
        self._exe = exe
        self._popen = popen if popen is not None else subprocess.Popen
        self._hello_timeout = float(hello_timeout)
        self._load_timeout = float(load_timeout)
        self._run_base_timeout = float(run_base_timeout)
        self._run_max_timeout = float(run_max_timeout)
        self._max_json_bytes = int(max_json_bytes)
        self._max_pcm_bytes = int(max_pcm_bytes)
        self._poll_interval = float(poll_interval)
        self._process: Any = None
        self._reader: Optional[threading.Thread] = None
        self._responses: Optional[queue.Queue] = None
        self._closed = False
        self._hello_done = False
        self._has_gpu = False
        self._loaded_path: Optional[str] = None
        self._interrupt = threading.Event()

    @property
    def loaded_path(self) -> Optional[str]:
        return self._loaded_path

    @property
    def closed(self) -> bool:
        return self._closed

    def alive(self) -> bool:
        process = self._process
        if process is None or self._closed:
            return False
        poll = getattr(process, "poll", None)
        if callable(poll):
            try:
                return poll() is None
            except Exception:
                return False
        return True

    def _launch(self) -> None:
        if self._closed:
            raise WorkerError("worker is closed")
        argv = [self._exe]
        kwargs: dict = {
            "stdin": subprocess.PIPE,
            "stdout": subprocess.PIPE,
            "stderr": subprocess.DEVNULL,
            "shell": False,
        }
        if os.name == "nt":
            kwargs["creationflags"] = CREATE_NO_WINDOW
        try:
            process = self._popen(argv, **kwargs)
        except Exception as exc:
            raise WorkerError("worker launch failed") from exc
        stdin = getattr(process, "stdin", None)
        stdout = getattr(process, "stdout", None)
        if stdin is None or stdout is None:
            _kill_process(process)
            _close_streams(process)
            raise WorkerError("worker streams unavailable")
        responses: queue.Queue = queue.Queue()
        reader = threading.Thread(
            target=self._reader_loop,
            args=(process, responses),
            daemon=True,
            name="bridge-worker-reader",
        )
        self._process = process
        self._responses = responses
        self._reader = reader
        self._hello_done = False
        self._loaded_path = None
        self._interrupt.clear()
        try:
            reader.start()
        except Exception as exc:
            self._process = None
            self._responses = None
            self._reader = None
            _kill_process(process)
            _close_streams(process)
            raise WorkerError("worker reader failed") from exc

    def _read_exact(self, stream: Any, count: int) -> Optional[bytes]:
        data = bytearray()
        while len(data) < count:
            try:
                chunk = stream.read(count - len(data))
            except Exception:
                return None
            if not chunk:
                return None
            if isinstance(chunk, str):
                chunk = chunk.encode("utf-8", errors="replace")
            data.extend(chunk)
        return bytes(data)

    def _reader_loop(self, process: Any, responses: queue.Queue) -> None:
        try:
            stream = getattr(process, "stdout", None)
            if stream is None:
                raise WorkerError("worker stdout unavailable")
            while True:
                header = self._read_exact(stream, 4)
                if header is None:
                    break
                json_len = struct.unpack("<I", header)[0]
                if json_len == 0 or json_len > self._max_json_bytes:
                    raise WorkerError("worker JSON frame invalid")
                json_bytes = self._read_exact(stream, json_len)
                if json_bytes is None:
                    raise WorkerError("worker JSON frame truncated")
                try:
                    payload = json.loads(json_bytes.decode("utf-8", errors="strict"))
                except (UnicodeDecodeError, ValueError, TypeError) as exc:
                    raise WorkerError("worker JSON frame invalid") from exc
                if not isinstance(payload, dict):
                    raise WorkerError("worker JSON frame invalid")
                pcm_header = self._read_exact(stream, 4)
                if pcm_header is None:
                    raise WorkerError("worker PCM header truncated")
                pcm_len = struct.unpack("<I", pcm_header)[0]
                if pcm_len > self._max_pcm_bytes:
                    raise WorkerError("worker PCM frame too large")
                if pcm_len:
                    pcm_bytes = self._read_exact(stream, pcm_len)
                    if pcm_bytes is None:
                        raise WorkerError("worker PCM frame truncated")
                responses.put(("frame", payload))
        except WorkerError as exc:
            responses.put(("error", exc))
        except Exception:
            responses.put(("error", WorkerError("worker read failed")))
        finally:
            responses.put(("closed", None))

    def _kill_current(self) -> None:
        process = self._process
        if process is not None:
            _kill_process(process)

    def _check_controls(
        self,
        deadline: float,
        cancel_event: Optional[threading.Event],
        timeout_message: str,
    ) -> None:
        if self._interrupt.is_set():
            self._kill_current()
            raise WorkerCancelled("worker interrupted")
        if cancel_event is not None and cancel_event.is_set():
            self._kill_current()
            raise WorkerCancelled("worker cancelled")
        if time.monotonic() >= deadline:
            self._kill_current()
            raise WorkerError(timeout_message)

    def _request(
        self,
        payload: dict,
        pcm: bytes,
        *,
        timeout: float,
        cancel_event: Optional[threading.Event],
    ) -> dict:
        if self._closed:
            raise WorkerError("worker is closed")
        process = self._process
        responses = self._responses
        if process is None or responses is None or not self.alive():
            raise WorkerError("worker is not running")
        stdin = getattr(process, "stdin", None)
        if stdin is None:
            raise WorkerError("worker stdin unavailable")
        try:
            frame = encode_frame(payload, pcm)
        except ValueError as exc:
            raise WorkerError("worker frame too large") from exc
        write_done = threading.Event()
        write_error: List[BaseException] = []

        def writer() -> None:
            try:
                stdin.write(frame)
                flush = getattr(stdin, "flush", None)
                if callable(flush):
                    flush()
            except BaseException as exc:
                write_error.append(exc)
            finally:
                write_done.set()

        writer_thread = threading.Thread(
            target=writer, daemon=True, name="bridge-worker-writer"
        )
        try:
            writer_thread.start()
        except Exception as exc:
            self._kill_current()
            raise WorkerError("worker write failed") from exc
        deadline = time.monotonic() + timeout
        while not write_done.is_set():
            self._check_controls(
                deadline, cancel_event, "worker write timed out"
            )
            remaining = max(0.0, deadline - time.monotonic())
            write_done.wait(min(self._poll_interval, remaining) or 0.001)
        if write_error:
            self._kill_current()
            raise WorkerError("worker write failed")

        while True:
            self._check_controls(deadline, cancel_event, "worker timed out")
            remaining = deadline - time.monotonic()
            wait = min(self._poll_interval, max(remaining, 0.001))
            try:
                kind, value = responses.get(timeout=wait)
            except queue.Empty:
                continue
            if kind == "frame":
                if not isinstance(value, dict):
                    self._kill_current()
                    raise WorkerError("worker frame invalid")
                return value
            if kind == "error":
                self._kill_current()
                if isinstance(value, WorkerError):
                    raise value
                raise WorkerError("worker protocol error")
            self._kill_current()
            raise WorkerError("worker closed connection")

    @staticmethod
    def _check_error(response: dict) -> None:
        if "Error" in response:
            raise WorkerError("worker reported an error")

    def _ensure_started(
        self,
        cancel_event: Optional[threading.Event],
    ) -> None:
        if self._process is None or not self.alive():
            if self._process is not None:
                self._close_process(graceful=False)
            self._launch()
        if not self._hello_done:
            response = self._request(
                {"Hello": {}},
                b"",
                timeout=self._hello_timeout,
                cancel_event=cancel_event,
            )
            self._check_error(response)
            hello = response.get("Hello")
            devices = hello.get("devices") if isinstance(hello, dict) else None
            if not isinstance(devices, list):
                raise WorkerError("worker device list unavailable")
            self._has_gpu = any(
                isinstance(device, dict) and device.get("device_type") in ("Gpu", "Igpu")
                for device in devices
            )
            self._hello_done = True

    def start(self) -> None:
        self._ensure_started(None)

    def ensure_loaded(
        self,
        model_path: str,
        *,
        backend: str = "Auto",
        need_gpu: bool = False,
        cancel_event: Optional[threading.Event] = None,
    ) -> None:
        if not isinstance(model_path, str) or not model_path:
            raise WorkerError("model path must be a non-empty string")
        if not os.path.isabs(model_path):
            raise WorkerError("model path must be absolute")
        absolute = os.path.abspath(model_path)
        self._ensure_started(cancel_event)
        if need_gpu and not self._has_gpu:
            raise WorkerError("no graphics card")  # said before gigabytes are read
        if self._loaded_path == absolute:
            return
        response = self._request(
            {"Load": {"path": absolute, "backend": backend}},
            b"",
            timeout=self._load_timeout,
            cancel_event=cancel_event,
        )
        self._check_error(response)
        loaded = response.get("Loaded")
        if (
            not isinstance(loaded, dict)
            or loaded.get("arch") != "qwen3_asr"
            or (need_gpu and loaded.get("on_gpu") is not True)
        ):
            raise WorkerError("worker did not load the model")
        self._loaded_path = absolute

    def run_timeout_for(self, audio_seconds: float) -> float:
        try:
            seconds = float(audio_seconds)
        except (TypeError, ValueError):
            seconds = 0.0
        if not math.isfinite(seconds) or seconds < 0.0:
            seconds = 0.0
        budget = self._run_base_timeout + seconds
        return max(0.001, min(self._run_max_timeout, budget))

    def transcribe(
        self,
        pcm_f32_le: bytes,
        *,
        vocabulary: Iterable[str] = (),
        audio_seconds: Optional[float] = None,
        timeout: Optional[float] = None,
        cancel_event: Optional[threading.Event] = None,
    ) -> str:
        if not isinstance(pcm_f32_le, (bytes, bytearray, memoryview)):
            raise ValueError("PCM must be bytes")
        pcm = bytes(pcm_f32_le)
        if len(pcm) % 4:
            raise ValueError("PCM must be float32 aligned")
        if len(pcm) > self._max_pcm_bytes:
            raise ValueError("PCM too large")
        if self._loaded_path is None:
            raise WorkerError("worker is not loaded")
        if audio_seconds is None:
            audio_seconds = len(pcm) / (4.0 * SAMPLE_RATE)
        if isinstance(audio_seconds, bool) or not isinstance(
            audio_seconds, (int, float)
        ):
            raise ValueError("audio_seconds must be numeric")
        if timeout is None:
            budget = self.run_timeout_for(float(audio_seconds))
        else:
            if isinstance(timeout, bool) or not isinstance(timeout, (int, float)):
                raise ValueError("timeout must be numeric")
            if not math.isfinite(float(timeout)) or float(timeout) <= 0.0:
                raise ValueError("timeout must be positive")
            budget = min(float(timeout), self._run_max_timeout)
        try:
            options = run_options(vocabulary)
        except ValueError as exc:
            raise WorkerError("invalid vocabulary") from exc
        response = self._request(
            {"Run": {"options": options}},
            pcm,
            timeout=budget,
            cancel_event=cancel_event,
        )
        self._check_error(response)
        transcript = response.get("Transcript")
        if not isinstance(transcript, dict) or "text" not in transcript:
            raise WorkerError("worker transcript missing text")
        text = transcript.get("text")
        if not isinstance(text, str):
            raise WorkerError("worker transcript is not text")
        if len(text) > MAX_TEXT_CHARS:
            raise WorkerError("worker transcript too large")
        if "\x00" in text:
            raise WorkerError("worker transcript invalid")
        try:
            text.encode("utf-8")
        except UnicodeEncodeError as exc:
            raise WorkerError("worker transcript invalid") from exc
        return text

    def _close_process(self, *, graceful: bool = True) -> None:
        process = self._process
        reader = self._reader
        self._process = None
        self._responses = None
        self._reader = None
        self._hello_done = False
        self._loaded_path = None
        if process is None:
            return
        if graceful:
            stdin = getattr(process, "stdin", None)
            if stdin is not None:
                close = getattr(stdin, "close", None)
                if callable(close):
                    try:
                        close()
                    except Exception:
                        pass
            wait = getattr(process, "wait", None)
            exited = False
            if callable(wait):
                try:
                    wait(timeout=0.5)
                    exited = True
                except Exception:
                    exited = False
            if not exited:
                _kill_process(process)
        else:
            _kill_process(process)
        _close_streams(process)
        if reader is not None and reader is not threading.current_thread():
            reader.join(timeout=CLOSE_JOIN_SECONDS)

    def interrupt(self) -> None:
        """Abort any in-flight IO promptly; used by shutdown from another thread."""

        self._interrupt.set()
        self._kill_current()

    def close(self) -> None:
        if self._closed:
            self._process = None
            return
        self._closed = True
        self._interrupt.set()
        self._close_process(graceful=True)


__all__ = [
    "HELLO_TIMEOUT",
    "LOAD_TIMEOUT",
    "MAX_WORKER_JSON_BYTES",
    "MAX_WORKER_PCM_BYTES",
    "POLL_INTERVAL",
    "RUN_BASE_TIMEOUT",
    "RUN_MAX_TIMEOUT",
    "TranscriptWorker",
    "WorkerCancelled",
    "WorkerError",
    "encode_frame",
    "run_options",
    "s16le_to_f32le",
]
