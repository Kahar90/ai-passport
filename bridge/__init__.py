"""AI Passport Bluetooth push-to-talk bridge for Minutes.

Dependency-free package: the protocol codec and the receiver session state
machine use only the Python standard library so they can be imported and
exercised without hardware or third-party packages.
"""

from .protocol import (
    Packet,
    decode_packet,
    encode_packet,
    TYPE_START,
    TYPE_AUDIO,
    TYPE_END,
    TYPE_CANCEL,
    TYPE_RESEND,
    TYPE_DONE,
    TYPE_HELLO,
    TYPE_STATUS,
    DictationStatus,
    hello_packet,
    status_packet,
)
from .session import Receiver, State

__all__ = [
    "Packet",
    "decode_packet",
    "encode_packet",
    "TYPE_START",
    "TYPE_AUDIO",
    "TYPE_END",
    "TYPE_CANCEL",
    "TYPE_RESEND",
    "TYPE_DONE",
    "TYPE_HELLO",
    "TYPE_STATUS",
    "DictationStatus",
    "hello_packet",
    "status_packet",
    "Receiver",
    "State",
]

__version__ = "0.15.1"
