"""Mapping from bridge status events to protocol DictationStatus values."""

from __future__ import annotations

from typing import Optional

from .protocol import (
    DictationStatus,
    FAILED_AUDIO_ERROR,
    FAILED_FOCUS_CHANGED,
    FAILED_MINUTES_NOT_FOUND,
    FAILED_NO_SPEECH,
    FAILED_OTHER,
    FAILED_PASTE_ERROR,
    FAILED_REASONS,
    FAILED_TIMEOUT,
    TASK_DONE,
    TASK_FAILED,
    TASK_PARTIAL,
    TASK_STOPPED,
)

TRANSCRIBING = DictationStatus.TRANSCRIBING
SENT = DictationStatus.SENT


def status_from_direct_event(event: str, number: int = 0) -> Optional[DictationStatus]:
    """Return the STATUS to send for one DirectPipeline status event.

    ``None`` means the event sends nothing to the device.
    """

    name = str(event)
    value = int(number)
    if name in ("transcribing", "polishing"):
        return DictationStatus.TRANSCRIBING
    if name in (
        "cancelled",
        "edit_cancelled",
        "fast_segments",
        "fast_fallback",
        "ms_transcribe",
        "ms_polish",
        "ms_paste",
        "ms_total",
        "ms_answer",
        "hermes_unavailable",
        "recording_lost",
        "hermes_waiting",
        "guide_started",
        "guide_done",
    ):
        return None
    if name == "pasted":
        return DictationStatus.TYPED(value)
    if name == "minutes_not_found":
        return DictationStatus.FAILED(FAILED_MINUTES_NOT_FOUND)
    if name == "transcribe_error" and value == 124:
        return DictationStatus.FAILED(FAILED_TIMEOUT)
    if name == "focus_changed":
        return DictationStatus.FAILED(FAILED_FOCUS_CHANGED)
    if name in ("empty_audio", "empty_text"):
        return DictationStatus.FAILED(FAILED_NO_SPEECH)
    if name in ("decode_error", "audio_error"):
        return DictationStatus.FAILED(FAILED_AUDIO_ERROR)
    if name == "paste_error":
        return DictationStatus.FAILED(FAILED_PASTE_ERROR)
    if name in ("editing", "edit_started"):
        return DictationStatus.EDITING
    if name in ("updated", "edit_updated"):
        return DictationStatus.UPDATED(value)
    if name in ("select_text", "select_text_first"):
        return DictationStatus.SELECT_TEXT_FIRST
    if name in ("edit_failed", "edit_error"):
        reason = value if value in FAILED_REASONS else 0
        return DictationStatus.EDIT_FAILED(reason)
    if name in ("ready_to_copy", "edit_ready_to_copy"):
        return DictationStatus.READY_TO_COPY
    if name == "answered":
        return DictationStatus.ANSWERED(value)
    if name == "task":
        return DictationStatus.TASK_WORKING
    if name in ("transcribe_error", "temp_error", "invalid_text", "internal_error", "overlap_skipped"):
        return DictationStatus.FAILED(FAILED_OTHER)
    # Progress and timing events, such as screen_ms and used_screen, are not results.
    return None


_TASK_STATUSES = {
    "task_started": DictationStatus.TASK_WORKING,
    "task_note": DictationStatus.TASK_WORKING,
    "task_resumed": DictationStatus.TASK_WORKING,
    "task_confirm": DictationStatus.TASK_WAITING,
    "task_waiting": DictationStatus.TASK_WAITING,
    "task_done": DictationStatus.TASK_ENDED(TASK_DONE),
    "task_partial": DictationStatus.TASK_ENDED(TASK_PARTIAL),
    "task_stopped": DictationStatus.TASK_ENDED(TASK_STOPPED),
    "task_failed": DictationStatus.TASK_ENDED(TASK_FAILED),
}


def status_from_task_event(event: str) -> Optional[DictationStatus]:
    """Return the STATUS to send for one TaskController event, or ``None``."""

    return _TASK_STATUSES.get(str(event))


__all__ = ["SENT", "TRANSCRIBING", "status_from_direct_event", "status_from_task_event"]
