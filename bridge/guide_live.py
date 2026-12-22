"""Opt-in hands-free PC microphone turns for Ask guide.

An explicit four-state machine (off, listening, thinking, speaking) owns one
user-confirmed GuideListener session.  Listener callbacks run on a worker and
are marshalled onto Tk through the host scheduler; stale callbacks are ignored
by a session/turn token.  Only pipeline.transcribe_guide and
pipeline.submit_guide_voice are used, so hands-free stays read-only and never
submits a typed question, starts a task or touches the clipboard.
"""

from __future__ import annotations

import threading
import time
from typing import Any, Callable, Optional

from bridge import controls
from bridge.guide import classify_follow_up
from bridge.screen import belongs_to
from bridge.guide_listen import ERR_DEVICE, ERR_SILENCE

OFF = "off"
LISTENING = "listening"
THINKING = "thinking"
SPEAKING = "speaking"

HANDS_FREE_TEXT = "Hands-free\u2026"
LISTENING_TEXT = "Listening on PC\u2026"
THINKING_TEXT = "Thinking\u2026"
SPEAKING_TEXT = "Speaking\u2026"
STATUS_TEXT = {
    LISTENING: LISTENING_TEXT,
    THINKING: THINKING_TEXT,
    SPEAKING: SPEAKING_TEXT,
}

HANDOFF_HINT = "Hold \u25bc and say \u201cDo it for me\u201d instead."
MIC_ERROR_HINT = "Microphone unavailable. Hold \u25bc to ask."
HEAR_ERROR_HINT = "Couldn't hear that. Hold \u25bc to ask."
REJECTED_HINT = "Couldn't send that. Hold \u25bc to ask."
FOCUS_HINT = "Bring the guide window to the front to use Hands-free."
TIMEOUT_HINT = "Hands-free ended after 2 minutes."
UNAVAILABLE_HINT = "Hands-free is not available."

SESSION_MS = 120000
POLL_MS = 150


class GuideLive:
    """One bounded opt-in PC microphone guide session."""

    def __init__(
        self,
        *,
        schedule: Callable[[Callable[[], None]], None],
        listener_factory: Callable[[Callable[[str], str]], Any],
        foreground: Callable[[], Any],
        is_speaking: Callable[[], Any],
        on_update: Callable[[Optional[str], Optional[str]], None],
        on_stop: Optional[Callable[[str], None]] = None,
        after: Optional[Callable[[int, Callable[[], None]], Any]] = None,
        cancel: Optional[Callable[[Any], None]] = None,
        clock: Callable[[], float] = time.monotonic,
        session_ms: int = SESSION_MS,
        poll_ms: int = POLL_MS,
    ) -> None:
        self._schedule = schedule
        self._after = after
        self._cancel = cancel
        self._listener_factory = listener_factory
        self._foreground = foreground
        self._is_speaking = is_speaking
        self._on_update = on_update
        self._on_stop = on_stop
        self._clock = clock
        self._session_ms = max(1, int(session_ms))
        self._poll_ms = max(1, int(poll_ms))
        self._lock = threading.Lock()
        self._state = OFF
        self._token = 0
        self._turn = 0
        self._listener: Any = None
        self._pipeline: Any = None
        self._conversation: Any = None
        self._target = 0
        self._expected: Optional[str] = None
        self._expecting = False
        self._cancelled: Optional[tuple] = None
        self._deadline = 0.0
        self._timer: Any = None

    @property
    def state(self) -> str:
        with self._lock:
            return self._state

    @property
    def active(self) -> bool:
        with self._lock:
            return self._state != OFF

    @property
    def expecting(self) -> bool:
        with self._lock:
            return self._expecting

    def _notify(self, state: str, hint: Optional[str] = None) -> None:
        try:
            self._on_update(None if state == OFF else state, controls.in_words(hint) if hint else hint)
        except Exception:
            pass

    def _is_foreground(self, target: Any) -> bool:
        if not isinstance(target, int) or isinstance(target, bool) or target <= 0:
            return False
        try:
            value = self._foreground()
        except Exception:
            return False
        return (
            isinstance(value, int)
            and not isinstance(value, bool)
            and belongs_to(value, target)
        )

    def _speaking_now(self) -> bool:
        try:
            return bool(self._is_speaking())
        except Exception:
            return False

    @staticmethod
    def _call_listener(listener: Any, names: tuple) -> None:
        if listener is None:
            return
        for name in names:
            method = getattr(listener, name, None)
            if callable(method):
                try:
                    method()
                except Exception:
                    pass

    def _release_mic(self, listener: Any, close: bool = False) -> None:
        self._call_listener(listener, ("stop", "close") if close else ("stop",))

    def _cancel_timer(self, handle: Any) -> None:
        cancel = self._cancel
        if handle is None or not callable(cancel):
            return
        try:
            cancel(handle)
        except Exception:
            pass

    def _start_timer(self) -> None:
        after = self._after
        if not callable(after):
            return
        with self._lock:
            if self._state == OFF or self._timer is not None:
                return
        try:
            handle = after(self._poll_ms, self._tick)
        except Exception:
            return
        with self._lock:
            if self._state == OFF:
                keep = False
            else:
                self._timer = handle
                keep = True
        if not keep:
            self._cancel_timer(handle)

    def _arm(self, token: int) -> bool:
        with self._lock:
            if token != self._token or self._state == OFF:
                return False
            listener = self._listener
            target = self._target
            self._turn += 1
            turn = self._turn
            self._state = LISTENING
        if listener is None:
            self._stop(token, "hardware", MIC_ERROR_HINT)
            return False
        if not self._is_foreground(target):
            self._stop(token, "focus", FOCUS_HINT)
            return False

        def on_text(text: str) -> None:
            self._schedule(lambda: self._on_text(token, turn, text))

        def on_error(reason: str) -> None:
            self._schedule(lambda: self._on_error(token, turn, reason))

        try:
            listener.listen(on_text, on_error)
        except Exception:
            self._on_error(token, turn, ERR_DEVICE)
            return False
        with self._lock:
            if (
                token != self._token
                or turn != self._turn
                or self._state != LISTENING
            ):
                return False
        self._start_timer()
        self._notify(LISTENING)
        return True

    def start(self, pipeline: Any, conversation: Any, target: Any) -> bool:
        if not isinstance(target, int) or isinstance(target, bool) or target <= 0:
            self._notify(OFF, FOCUS_HINT)
            return False
        transcribe = getattr(pipeline, "transcribe_guide", None)
        submit = getattr(pipeline, "submit_guide_voice", None)
        if not callable(transcribe) or not callable(submit):
            self._notify(OFF, UNAVAILABLE_HINT)
            return False
        if not self._is_foreground(target):
            self._notify(OFF, FOCUS_HINT)
            return False
        with self._lock:
            if self._state != OFF:
                return False
            self._token += 1
            token = self._token
            self._turn += 1
            self._pipeline = pipeline
            self._conversation = conversation
            self._target = target
            self._expected = None
            self._expecting = False
            self._cancelled = None
            self._deadline = self._clock() + self._session_ms / 1000.0
            self._state = LISTENING
        try:
            listener = self._listener_factory(transcribe)
        except Exception:
            self._stop(token, "hardware", MIC_ERROR_HINT)
            return False
        with self._lock:
            if self._token != token or self._state == OFF:
                stale = True
            else:
                self._listener = listener
                stale = False
        if stale:
            self._release_mic(listener, close=True)
            return False
        return self._arm(token)

    def _stop(self, token: int, reason: str, hint: Optional[str] = None) -> None:
        with self._lock:
            if token != self._token:
                return
        self.stop(reason, hint)

    def stop(self, reason: str = "stop", hint: Optional[str] = None) -> None:
        with self._lock:
            active = (
                self._state != OFF
                or self._listener is not None
                or self._timer is not None
            )
            if (
                self._state == THINKING
                and self._expecting
                and isinstance(self._expected, str)
                and reason not in ("unexpected", "non_guide", "rejected")
            ):
                self._cancelled = (self._expected, self._target)
            self._token += 1
            self._turn += 1
            self._state = OFF
            listener, self._listener = self._listener, None
            timer, self._timer = self._timer, None
            self._pipeline = None
            self._conversation = None
            self._expected = None
            self._expecting = False
            self._target = 0
        if active:
            self._notify_stop(reason)
        if timer is not None:
            self._cancel_timer(timer)
        if listener is not None:
            self._release_mic(listener, close=True)
        if active:
            self._notify(OFF, hint)

    def _notify_stop(self, reason: str) -> None:
        callback = self._on_stop
        if not callable(callback):
            return
        try:
            callback(reason)
        except Exception:
            pass

    def close(self) -> None:
        self.stop("close")

    def forget_muted(self) -> None:
        """Drop the muted question once its answer can no longer arrive."""
        with self._lock:
            self._cancelled = None

    def _tick(self) -> None:
        with self._lock:
            self._timer = None
            if self._state == OFF:
                return
            state = self._state
            token = self._token
            target = self._target
            deadline = self._deadline
        if self._clock() >= deadline:
            self._stop(token, "timeout", TIMEOUT_HINT)
            return
        if not self._is_foreground(target):
            self._stop(token, "focus", FOCUS_HINT)
            return
        if state == SPEAKING and not self._speaking_now():
            self._arm(token)
            return
        self._start_timer()

    def _on_text(self, token: int, turn: int, text: Any) -> None:
        with self._lock:
            if (
                token != self._token
                or turn != self._turn
                or self._state != LISTENING
            ):
                return
            listener = self._listener
            pipeline = self._pipeline
            conversation = self._conversation
            target = self._target
            self._turn += 1
        self._release_mic(listener)
        if not isinstance(text, str) or not text.strip():
            self._stop(token, "failure", HEAR_ERROR_HINT)
            return
        text = text.strip()
        if not self._is_foreground(target):
            self._stop(token, "focus", FOCUS_HINT)
            return
        kind = classify_follow_up(text)
        if kind == "handoff":
            self._stop(token, "handoff", HANDOFF_HINT)
            return
        if kind == "end":
            self._stop(token, "voice_stop")
            return
        submit = getattr(pipeline, "submit_guide_voice", None)
        with self._lock:
            if token != self._token or self._state != LISTENING:
                return
            self._expected = text
            self._expecting = True
            self._state = THINKING
        try:
            accepted = bool(submit(text, conversation)) if callable(submit) else False
        except Exception:
            accepted = False
        if not accepted:
            self._stop(token, "rejected", REJECTED_HINT)
            return
        with self._lock:
            if (
                token != self._token
                or not self._expecting
                or self._expected != text
            ):
                return
        self._notify(THINKING)

    def hear(self, text: str) -> bool:
        """Take a follow-up the user gave by hand while the session listens."""
        with self._lock:
            if self._state != LISTENING:
                return False
            token, turn = self._token, self._turn
        self._on_text(token, turn, text)
        return True

    def _on_error(self, token: int, turn: int, reason: str) -> None:
        with self._lock:
            if (
                token != self._token
                or turn != self._turn
                or self._state != LISTENING
            ):
                return
        if reason == ERR_SILENCE:
            self._stop(token, "silence")
        elif reason == ERR_DEVICE:
            self._stop(token, "hardware", MIC_ERROR_HINT)
        else:
            self._stop(token, "failure", HEAR_ERROR_HINT)

    def on_thinking(self, question: Any) -> bool:
        with self._lock:
            if self._state == OFF or not self._expecting:
                return False
            if isinstance(question, str) and question.strip() != self._expected:
                return False
            return True

    @staticmethod
    def _expected_answer(
        conversation: Any,
        result: Any,
        expected: str,
        target: int,
        *,
        require_guide: bool = True,
    ) -> bool:
        if conversation is None or not getattr(conversation, "is_companion", False):
            return False
        try:
            turns = getattr(conversation, "turns", ())
            if not turns:
                return False
            latest = turns[-1]
        except Exception:
            return False
        question = getattr(latest, "question", "")
        if not isinstance(question, str) or question.strip() != expected:
            return False
        if getattr(latest, "mode", "answer") != "answer":
            return False
        if require_guide and getattr(latest, "guide", None) is None:
            return False
        window = getattr(conversation, "window", 0)
        if (
            target
            and isinstance(window, int)
            and not isinstance(window, bool)
            and window
            and window != target
        ):
            return False
        mode = getattr(result, "mode", None)
        if mode is not None and mode != "answer":
            return False
        return True

    def consume_muted_answer(self, conversation: Any, result: Any = None) -> bool:
        with self._lock:
            cancelled = self._cancelled
            if cancelled is None or self._state != OFF:
                return False
        expected, target = cancelled
        if not self._expected_answer(
            conversation,
            result,
            expected,
            target,
            require_guide=False,
        ):
            return False
        with self._lock:
            if self._cancelled is not cancelled or self._state != OFF:
                return False
            self._cancelled = None
        return True

    def on_answer(self, conversation: Any, result: Any = None) -> bool:
        with self._lock:
            if self._state == OFF:
                return False
            expecting = self._expecting
            expected = self._expected or ""
            target = self._target
        if not expecting:
            self.stop("unexpected")
            return False
        if not self._expected_answer(conversation, result, expected, target):
            self.stop("non_guide")
            return False
        with self._lock:
            if (
                self._state == OFF
                or not self._expecting
                or self._expected != expected
            ):
                return False
            self._conversation = conversation
            self._expected = None
            self._expecting = False
            speaking = self._speaking_now()
            if speaking:
                self._state = SPEAKING
            token = self._token
        if speaking:
            self._start_timer()
            self._notify(SPEAKING)
            return True
        self._start_timer()
        return self._arm(token)


__all__ = [
    "FOCUS_HINT",
    "GuideLive",
    "HANDOFF_HINT",
    "HANDS_FREE_TEXT",
    "HEAR_ERROR_HINT",
    "LISTENING",
    "LISTENING_TEXT",
    "MIC_ERROR_HINT",
    "OFF",
    "POLL_MS",
    "REJECTED_HINT",
    "SESSION_MS",
    "SPEAKING",
    "SPEAKING_TEXT",
    "STATUS_TEXT",
    "THINKING",
    "THINKING_TEXT",
    "TIMEOUT_HINT",
    "UNAVAILABLE_HINT",
]
