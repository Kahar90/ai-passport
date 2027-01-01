"""Keeps a secret readable only for this Windows user on this computer."""

from __future__ import annotations

import base64
import ctypes
from ctypes import wintypes

UI_FORBIDDEN = 0x1


class _Blob(ctypes.Structure):
    _fields_ = [("size", wintypes.DWORD), ("data", ctypes.POINTER(ctypes.c_char))]


def _call(name: str, data: bytes) -> bytes:
    crypt32 = ctypes.WinDLL("crypt32", use_last_error=True)
    kernel32 = ctypes.WinDLL("kernel32")
    kernel32.LocalFree.argtypes = [ctypes.c_void_p]
    source = _Blob(len(data), ctypes.cast(ctypes.create_string_buffer(data, len(data) or 1),
                                          ctypes.POINTER(ctypes.c_char)))
    result = _Blob()
    if not getattr(crypt32, name)(
        ctypes.byref(source), None, None, None, None, UI_FORBIDDEN, ctypes.byref(result)
    ):
        raise OSError(ctypes.get_last_error(), name)
    try:
        return ctypes.string_at(result.data, result.size)
    finally:
        kernel32.LocalFree(ctypes.cast(result.data, ctypes.c_void_p))


def lock(text: str) -> str:
    return base64.b64encode(_call("CryptProtectData", text.encode("utf-8"))).decode("ascii")


def unlock(locked: object) -> str:
    """The secret, or "" when there is none or another user or computer locked it."""

    if not isinstance(locked, str) or not locked:
        return ""
    try:
        return _call("CryptUnprotectData", base64.b64decode(locked, validate=True)).decode("utf-8")
    except (OSError, ValueError):
        return ""
