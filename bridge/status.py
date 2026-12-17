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
    FAILED_TIMEOUT,
)

TRANSCRIBING = DictationStatus.TRANSCRIBING
SENT = DictationStatus.SENT


def status_from_direct_event(event: str, number: int = 0) -> Optional[DictationStatus]:
    """Return the STATUS to send for one DirectPipeline status event.

    ``None`` means the event sends nothing to the device (cancellation).
    """

    name = str(event)
    value = int(number)
    if name in ("transcribing", "polishing"):
        return DictationStatus.TRANSCRIBING
    if name == "cancelled":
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
    return DictationStatus.FAILED(FAILED_OTHER)


__all__ = ["SENT", "TRANSCRIBING", "status_from_direct_event"]
