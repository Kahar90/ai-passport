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
    if name in ("cancelled", "edit_cancelled", "fast_segments", "fast_fallback"):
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
    return DictationStatus.FAILED(FAILED_OTHER)


__all__ = ["SENT", "TRANSCRIBING", "status_from_direct_event"]
