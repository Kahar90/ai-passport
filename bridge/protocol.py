"""Passport Minutes v2 packet codec.

Each characteristic value is a single packet with a little-endian ``<BHI>``
header: ``type u8``, ``session u16`` (nonzero), ``sequence u32``. Only AUDIO
(one 60 ms Opus packet, 1..120 bytes) and HELLO (a 1..20 byte UTF-8 display
name) carry a payload.
"""

from __future__ import annotations

import struct
from dataclasses import dataclass
from typing import Tuple, Union

TYPE_START = 1
TYPE_AUDIO = 2
TYPE_END = 3
TYPE_CANCEL = 4
TYPE_RESEND = 5
TYPE_DONE = 6
TYPE_HELLO = 7
TYPE_STATUS = 8
TYPE_EDIT_START = 9
TYPE_EDIT_ENABLE = 10

# Readable aliases matching the protocol names.
EDIT_START = TYPE_EDIT_START
EDIT_ENABLE = TYPE_EDIT_ENABLE

TYPES = frozenset(
    {
        TYPE_START,
        TYPE_AUDIO,
        TYPE_END,
        TYPE_CANCEL,
        TYPE_RESEND,
        TYPE_DONE,
        TYPE_HELLO,
        TYPE_STATUS,
        TYPE_EDIT_START,
        TYPE_EDIT_ENABLE,
    }
)

_HEADER = struct.Struct("<BHI")
HEADER_SIZE = _HEADER.size
MAX_AUDIO_BYTES = 120
MIN_AUDIO_BYTES = 1
MAX_HELLO_BYTES = 20
MIN_HELLO_BYTES = 1
MAX_SESSION = 0xFFFF
MAX_SEQUENCE = 0xFFFFFFFF

HELLO_SESSION = 1
HELLO_SEQUENCE = 2

STATUS_TRANSCRIBING = 1
STATUS_TYPED = 2
STATUS_SENT = 3
STATUS_FAILED = 4
STATUS_EDITING = 6
STATUS_UPDATED = 7
STATUS_SELECT_TEXT_FIRST = 8
STATUS_EDIT_FAILED = 9
STATUS_READY_TO_COPY = 10
STATUS_ANSWERED = 11
STATUS_TASK_WORKING = 12
STATUS_TASK_WAITING = 13
STATUS_TASK_ENDED = 14
TASK_DONE = 0
TASK_PARTIAL = 1
TASK_STOPPED = 2
TASK_FAILED = 3
TASK_ENDINGS = frozenset({TASK_DONE, TASK_PARTIAL, TASK_STOPPED, TASK_FAILED})
STATUS_CODES = frozenset(
    {
        STATUS_TRANSCRIBING,
        STATUS_TYPED,
        STATUS_SENT,
        STATUS_FAILED,
        STATUS_EDITING,
        STATUS_UPDATED,
        STATUS_SELECT_TEXT_FIRST,
        STATUS_EDIT_FAILED,
        STATUS_READY_TO_COPY,
        STATUS_ANSWERED,
        STATUS_TASK_WORKING,
        STATUS_TASK_WAITING,
        STATUS_TASK_ENDED,
    }
)
_ZERO_VALUE_STATUSES = frozenset(
    {
        STATUS_TRANSCRIBING,
        STATUS_SENT,
        STATUS_EDITING,
        STATUS_SELECT_TEXT_FIRST,
        STATUS_READY_TO_COPY,
        STATUS_TASK_WORKING,
        STATUS_TASK_WAITING,
    }
)
STATUS_SELECT_TEXT = STATUS_SELECT_TEXT_FIRST
MAX_STATUS_VALUE = 0xFFFFFF

FAILED_TIMEOUT = 1
FAILED_MINUTES_NOT_FOUND = 2
FAILED_FOCUS_CHANGED = 3
FAILED_NO_SPEECH = 4
FAILED_AUDIO_ERROR = 5
FAILED_PASTE_ERROR = 6
FAILED_OTHER = 7
FAILED_REASONS = frozenset(
    {
        FAILED_TIMEOUT,
        FAILED_MINUTES_NOT_FOUND,
        FAILED_FOCUS_CHANGED,
        FAILED_NO_SPEECH,
        FAILED_AUDIO_ERROR,
        FAILED_PASTE_ERROR,
        FAILED_OTHER,
    }
)


class DictationStatus:
    """One STATUS value sent to the device and shown in the tray.

    ``TRANSCRIBING`` and ``SENT`` are ready-made instances; ``TYPED(chars)``
    and ``FAILED(reason)`` build the valued variants.
    """

    __slots__ = ("code", "value")

    def __init__(self, code: int, value: int = 0) -> None:
        if isinstance(code, bool) or not isinstance(code, int) or code not in STATUS_CODES:
            raise ValueError("unknown status code")
        if isinstance(value, bool) or not isinstance(value, int):
            raise ValueError("status value must be an integer")
        if not (0 <= value <= MAX_STATUS_VALUE):
            raise ValueError("status value out of range")
        if code in _ZERO_VALUE_STATUSES and value != 0:
            raise ValueError("this status must have value 0")
        if code == STATUS_FAILED and value not in FAILED_REASONS:
            raise ValueError("unknown failure reason")
        if (
            code == STATUS_EDIT_FAILED
            and value != 0
            and value not in FAILED_REASONS
        ):
            raise ValueError("unknown edit failure reason")
        if code == STATUS_TASK_ENDED and value not in TASK_ENDINGS:
            raise ValueError("unknown task ending")
        object.__setattr__(self, "code", code)
        object.__setattr__(self, "value", value)

    def __setattr__(self, name: str, value: object) -> None:
        raise AttributeError("DictationStatus is immutable")

    @property
    def sequence(self) -> int:
        return (self.code << 24) | self.value

    def __eq__(self, other: object) -> bool:
        if not isinstance(other, DictationStatus):
            return NotImplemented
        return self.code == other.code and self.value == other.value

    def __hash__(self) -> int:
        return hash((self.code, self.value))

    def __repr__(self) -> str:
        return f"DictationStatus(code={self.code}, value={self.value})"


def _status_typed(chars: int) -> DictationStatus:
    if isinstance(chars, bool) or not isinstance(chars, int) or chars < 0:
        raise ValueError("typed characters must be a non-negative integer")
    return DictationStatus(STATUS_TYPED, chars)


def _status_failed(reason: int) -> DictationStatus:
    if isinstance(reason, bool) or not isinstance(reason, int) or reason not in FAILED_REASONS:
        raise ValueError("unknown failure reason")
    return DictationStatus(STATUS_FAILED, reason)


def _status_updated(chars: int) -> DictationStatus:
    if isinstance(chars, bool) or not isinstance(chars, int) or chars < 0:
        raise ValueError("updated characters must be a non-negative integer")
    return DictationStatus(STATUS_UPDATED, chars)


def _status_edit_failed(reason: int = 0) -> DictationStatus:
    if isinstance(reason, bool) or not isinstance(reason, int):
        raise ValueError("edit failure reason must be an integer")
    if reason != 0 and reason not in FAILED_REASONS:
        raise ValueError("unknown edit failure reason")
    return DictationStatus(STATUS_EDIT_FAILED, reason)


def _status_answered(chars: int) -> DictationStatus:
    if isinstance(chars, bool) or not isinstance(chars, int) or chars < 0:
        raise ValueError("answer characters must be a non-negative integer")
    return DictationStatus(STATUS_ANSWERED, chars)


DictationStatus.TRANSCRIBING = DictationStatus(STATUS_TRANSCRIBING, 0)  # type: ignore[attr-defined]
DictationStatus.SENT = DictationStatus(STATUS_SENT, 0)  # type: ignore[attr-defined]
DictationStatus.EDITING = DictationStatus(STATUS_EDITING, 0)  # type: ignore[attr-defined]
DictationStatus.SELECT_TEXT_FIRST = DictationStatus(  # type: ignore[attr-defined]
    STATUS_SELECT_TEXT_FIRST, 0
)
DictationStatus.READY_TO_COPY = DictationStatus(  # type: ignore[attr-defined]
    STATUS_READY_TO_COPY, 0
)
DictationStatus.TASK_WORKING = DictationStatus(STATUS_TASK_WORKING, 0)  # type: ignore[attr-defined]
DictationStatus.TASK_WAITING = DictationStatus(STATUS_TASK_WAITING, 0)  # type: ignore[attr-defined]
DictationStatus.TASK_ENDED = lambda ending: DictationStatus(STATUS_TASK_ENDED, ending)  # type: ignore[attr-defined]
DictationStatus.TYPED = _status_typed  # type: ignore[attr-defined]
DictationStatus.FAILED = _status_failed  # type: ignore[attr-defined]
DictationStatus.UPDATED = _status_updated  # type: ignore[attr-defined]
DictationStatus.EDIT_FAILED = _status_edit_failed  # type: ignore[attr-defined]
DictationStatus.ANSWERED = _status_answered  # type: ignore[attr-defined]


def status_sequence(code: int, value: int = 0) -> int:
    """Encode a STATUS ``code << 24 | value`` sequence."""

    return DictationStatus(code, value).sequence


def decode_status_sequence(sequence: int) -> Tuple[int, int]:
    """Split a STATUS sequence into ``(code, value)``."""

    if isinstance(sequence, bool) or not isinstance(sequence, int):
        raise ValueError("status sequence must be an integer")
    if not (0 <= sequence <= MAX_SEQUENCE):
        raise ValueError("status sequence out of range")
    return (sequence >> 24) & 0xFF, sequence & MAX_STATUS_VALUE


def hello_packet(name: str) -> "Packet":
    """Build the HELLO packet for a computer display name."""

    if not isinstance(name, str):
        raise ValueError("HELLO name must be text")
    payload = name.encode("utf-8")
    if not (MIN_HELLO_BYTES <= len(payload) <= MAX_HELLO_BYTES):
        raise ValueError("HELLO name must be 1..20 UTF-8 bytes")
    return Packet(TYPE_HELLO, HELLO_SESSION, HELLO_SEQUENCE, payload)


def edit_enable_packet() -> "Packet":
    """Build the EDIT_ENABLE packet sent once after HELLO in direct edit mode."""

    return Packet(TYPE_EDIT_ENABLE, HELLO_SESSION, 0)


def status_packet(session: int, status: Union[DictationStatus, int], value: int = 0) -> "Packet":
    """Build a STATUS packet, accepting either a status object or code/value."""

    if isinstance(status, DictationStatus):
        resolved = status
    else:
        resolved = DictationStatus(status, value)
    return Packet(TYPE_STATUS, session, resolved.sequence)


@dataclass(frozen=True)
class Packet:
    """A single decoded protocol packet."""

    type: int
    session: int
    sequence: int = 0
    payload: bytes = b""

    def __post_init__(self) -> None:
        if self.type not in TYPES:
            raise ValueError(f"unknown packet type {self.type!r}")
        if not isinstance(self.session, int) or not (1 <= self.session <= MAX_SESSION):
            raise ValueError("session must be a nonzero 16-bit integer")
        if not isinstance(self.sequence, int) or not (0 <= self.sequence <= MAX_SEQUENCE):
            raise ValueError("sequence must be a 32-bit unsigned integer")
        payload = self.payload or b""
        if self.type == TYPE_AUDIO:
            if not (MIN_AUDIO_BYTES <= len(payload) <= MAX_AUDIO_BYTES):
                raise ValueError("AUDIO payload must be 1..120 bytes")
        elif self.type == TYPE_HELLO:
            if not (MIN_HELLO_BYTES <= len(payload) <= MAX_HELLO_BYTES):
                raise ValueError("HELLO payload must be 1..20 bytes")
            try:
                payload.decode("utf-8")
            except UnicodeDecodeError as exc:
                raise ValueError("HELLO payload must be valid UTF-8") from exc
        elif payload:
            raise ValueError("only AUDIO and HELLO packets may carry a payload")
        object.__setattr__(self, "payload", payload)


def encode_packet(packet: Packet) -> bytes:
    """Encode a :class:`Packet` to bytes for the characteristic value."""

    header = _HEADER.pack(packet.type, packet.session, packet.sequence)
    return header + bytes(packet.payload)


def decode_packet(data: bytes) -> Packet:
    """Decode bytes into a :class:`Packet`, rejecting malformed input.

    Raises :class:`ValueError` on anything that does not match the wire
    format so callers can treat corrupted or truncated frames as bad input
    rather than trusting them.
    """

    if data is None:
        raise ValueError("no packet data")
    data = bytes(data)
    if len(data) < HEADER_SIZE:
        raise ValueError("packet shorter than header")
    ptype, session, sequence = _HEADER.unpack_from(data, 0)
    if session == 0:
        raise ValueError("session must be nonzero")
    if ptype not in TYPES:
        raise ValueError(f"unknown packet type {ptype}")
    payload = data[HEADER_SIZE:]
    if ptype == TYPE_AUDIO:
        if not (MIN_AUDIO_BYTES <= len(payload) <= MAX_AUDIO_BYTES):
            raise ValueError("AUDIO payload must be 1..120 bytes")
    elif ptype == TYPE_HELLO:
        if not (MIN_HELLO_BYTES <= len(payload) <= MAX_HELLO_BYTES):
            raise ValueError("HELLO payload must be 1..20 bytes")
        try:
            payload.decode("utf-8")
        except UnicodeDecodeError as exc:
            raise ValueError("HELLO payload must be valid UTF-8") from exc
    elif payload:
        raise ValueError("only AUDIO and HELLO packets may carry a payload")
    return Packet(type=ptype, session=session, sequence=sequence, payload=payload)


__all__ = [
    "Packet",
    "DictationStatus",
    "encode_packet",
    "decode_packet",
    "hello_packet",
    "edit_enable_packet",
    "status_packet",
    "status_sequence",
    "decode_status_sequence",
    "HEADER_SIZE",
    "MAX_AUDIO_BYTES",
    "MIN_AUDIO_BYTES",
    "MAX_HELLO_BYTES",
    "MIN_HELLO_BYTES",
    "MAX_SESSION",
    "MAX_SEQUENCE",
    "HELLO_SESSION",
    "HELLO_SEQUENCE",
    "TYPE_START",
    "TYPE_AUDIO",
    "TYPE_END",
    "TYPE_CANCEL",
    "TYPE_RESEND",
    "TYPE_DONE",
    "TYPE_HELLO",
    "TYPE_STATUS",
    "TYPE_EDIT_START",
    "TYPE_EDIT_ENABLE",
    "EDIT_START",
    "EDIT_ENABLE",
    "TYPES",
    "STATUS_TRANSCRIBING",
    "STATUS_TYPED",
    "STATUS_SENT",
    "STATUS_FAILED",
    "STATUS_EDITING",
    "STATUS_UPDATED",
    "STATUS_TASK_WORKING",
    "STATUS_TASK_WAITING",
    "STATUS_TASK_ENDED",
    "TASK_DONE",
    "TASK_PARTIAL",
    "TASK_STOPPED",
    "TASK_FAILED",
    "TASK_ENDINGS",
    "STATUS_SELECT_TEXT_FIRST",
    "STATUS_SELECT_TEXT",
    "STATUS_EDIT_FAILED",
    "STATUS_READY_TO_COPY",
    "STATUS_ANSWERED",
    "STATUS_CODES",
    "MAX_STATUS_VALUE",
    "FAILED_TIMEOUT",
    "FAILED_MINUTES_NOT_FOUND",
    "FAILED_FOCUS_CHANGED",
    "FAILED_NO_SPEECH",
    "FAILED_AUDIO_ERROR",
    "FAILED_PASTE_ERROR",
    "FAILED_OTHER",
    "FAILED_REASONS",
]
