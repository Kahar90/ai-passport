"""AI Passport Bluetooth push-to-talk bridge for Minutes.

Dependency-free package: the protocol codec and the receiver session state
machine use only the Python standard library so they can be imported and
exercised without hardware or third-party packages.
"""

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

__version__ = "0.20.0"


def __getattr__(name: str) -> object:
    """Load a name on its first use: the keys wait for this package at every start."""
    if name not in __all__:
        raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
    from importlib import import_module

    return getattr(import_module(f"{__name__}.{'session' if name in ('Receiver', 'State') else 'protocol'}"), name)
