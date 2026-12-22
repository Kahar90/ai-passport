"""Windows UI Automation selection adapter for focused editable controls.

The adapter is deliberately small and fail-closed:

* ``capture()`` returns an immutable snapshot whose ``text`` is the exact
  selected text, or ``None`` when the focused control is not a supported,
  enabled, editable, non-password control with one non-empty text selection.
* ``replace(snapshot, text)`` re-reads the focused element and exact text range
  on the calling thread, requires them to match the snapshot, writes the
  replacement to the clipboard, rechecks immediately before sending Ctrl+V
  (never Enter), waits briefly for the paste, and restores the previous
  clipboard only if no other process changed it in the meantime. If the
  clipboard cannot be backed up completely, it refuses to paste so the user's
  clipboard is left intact and the last edit can still be copied manually.

UIA text ranges, not a text search in the control value, identify the selected
range. The snapshot stores plain data (element runtime id, process/window
identity, selected text, a deterministic range start offset, and bounded
surrounding context), so it can safely be taken on one worker thread and
replaced on another. COM is initialized per call on the calling thread; no COM
pointer is kept in a snapshot. The start offset is measured by moving a cloned
range endpoint by a bounded character count; saturation is rejected rather
than reading the document into memory.

No text, selection, or clipboard content is logged.
"""

from __future__ import annotations

import ctypes
import math
import sys
import time
import uuid
from dataclasses import dataclass
from typing import Any, List, Optional, Tuple

MAX_TEXT_CHARS = 200000
CONTEXT_CHARS = 256
_MAX_BOUNDS_BOXES = 32
# Bounded probe used to measure the selection start offset without ever
# reading the document text. A move that consumes the whole probe is
# ambiguous (the selection may be farther away), so it fails closed.
_MAX_START_OFFSET_CHARS = 1000000

_UIA_EDIT_CONTROL_TYPE = 50004
_UIA_DOCUMENT_CONTROL_TYPE = 50030
_SUPPORTED_CONTROL_TYPES = (_UIA_EDIT_CONTROL_TYPE, _UIA_DOCUMENT_CONTROL_TYPE)

_UIA_TEXT_PATTERN_ID = 10014
_UIA_VALUE_PATTERN_ID = 10002
_SUPPORTED_TEXT_SELECTION_SINGLE = 1
_UIA_IS_READ_ONLY_ATTRIBUTE_ID = 40015
_VT_BOOL = 11
_VARIANT_TRUE = -1
_READ_ONLY_ANCESTOR_LIMIT = 12

_NOT_QUALIFYING = object()
_REJECT = object()

_CF_UNICODETEXT = 13
_GMEM_MOVEABLE = 0x0002
_MAX_CLIPBOARD_BACKUP_BYTES = 16 * 1024 * 1024
_CLIPBOARD_OPEN_ATTEMPTS = 5
_CLIPBOARD_RETRY_DELAY = 0.01

_PASTE_WAIT_SECONDS = 0.5
_PASTE_POLL_INTERVAL = 0.02

# Non-HGLOBAL clipboard formats cannot be copied byte-for-byte as memory.
_NON_HGLOBAL_CLIPBOARD_FORMATS = {
    2,     # CF_BITMAP
    3,     # CF_METAFILEPICT
    9,     # CF_PALETTE
    14,    # CF_ENHMETAFILE
    0x80,  # CF_OWNERDISPLAY
    0x82,  # CF_DSPBITMAP
    0x83,  # CF_DSPMETAFILEPICT
    0x8E,  # CF_DSPENHMETAFILE
}

_S_OK = 0
_S_FALSE = 1
_RPC_E_CHANGED_MODE = 0x80010106

_CLSID_CUIAUTOMATION = "ff48dba4-60ef-4201-aa87-54103eef594e"
_CLSID_CUIAUTOMATION8 = "e22ad333-b25f-460c-83d0-0581107395c9"
_IID_IUIAUTOMATION = "30cbe57d-d9d0-452a-ab13-7ac5ac4825ee"
_IID_IUIAUTOMATION2 = "34723aff-0c9d-49d0-9896-7ab52df8cd8a"


class _UiaError(Exception):
    """Internal fail-closed error without user data in its message."""


class _Variant(ctypes.Structure):
    """Minimal VARIANT layout for boolean UIA text range attributes."""

    _fields_ = [
        ("vt", ctypes.c_ushort),
        ("wReserved1", ctypes.c_ushort),
        ("wReserved2", ctypes.c_ushort),
        ("wReserved3", ctypes.c_ushort),
        ("boolVal", ctypes.c_short),
        ("_pad", ctypes.c_byte * 14),
    ]


@dataclass(frozen=True, slots=True)
class SelectionSnapshot:
    """Opaque snapshot of one selected text range.

    Callers only use ``.text``; it is the exact selected text or ``None``.
    The remaining fields are private identity data used by ``replace``.
    """

    text: Optional[str] = None
    editable: Optional[bool] = None
    bounds: Tuple[Tuple[int, int, int, int], ...] = ()
    _valid: bool = False
    _runtime_id: Tuple[int, ...] = ()
    _process_id: int = 0
    _window_handle: int = 0
    _foreground_hwnd: int = 0
    _control_type: int = 0
    _prefix: str = ""
    _suffix: str = ""
    _start_offset: int = -1
    # True when UIA saw enough to rule out a copy fallback: a password field,
    # or a readable text control whose selection is empty.
    _final: bool = False

    def __repr__(self) -> str:
        state = "present" if self.text is not None else "none"
        return f"SelectionSnapshot(text={state})"


@dataclass(slots=True)
class _LiveSelection:
    foreground_hwnd: int = 0
    foreground_pid: int = 0
    runtime_id: Tuple[int, ...] = ()
    process_id: int = 0
    window_handle: int = 0
    control_type: int = 0
    is_password: bool = True
    is_enabled: bool = False
    is_keyboard_focusable: bool = False
    has_keyboard_focus: bool = False
    has_value_pattern: bool = False
    is_read_only: Optional[bool] = None
    has_text_pattern: bool = False
    supported_selection: int = 0
    range_count: int = 0
    text: Optional[str] = None
    prefix: Optional[str] = None
    suffix: Optional[str] = None
    start_offset: Optional[int] = None
    context_ok: bool = False
    read_only_selection: bool = False
    bounds: Tuple[Tuple[int, int, int, int], ...] = ()


@dataclass(frozen=True, slots=True)
class _ClipboardBackup:
    formats: Tuple[Tuple[int, bytes], ...] = ()
    complete: bool = False
    sequence: Optional[int] = None


def _valid_live(live: Optional[_LiveSelection]) -> bool:
    if live is None:
        return False
    if live.foreground_hwnd == 0 or live.foreground_pid == 0:
        return False
    if live.process_id != live.foreground_pid:
        return False
    if live.control_type not in _SUPPORTED_CONTROL_TYPES:
        return False
    if live.is_password:
        return False
    if not (live.is_enabled and live.is_keyboard_focusable and live.has_keyboard_focus):
        return False
    if not live.has_value_pattern or live.is_read_only is not False:
        return False
    if not live.has_text_pattern:
        return False
    if live.supported_selection != _SUPPORTED_TEXT_SELECTION_SINGLE:
        return False
    if live.range_count != 1:
        return False
    if not live.runtime_id:
        return False
    if not isinstance(live.text, str) or not live.text:
        return False
    if not isinstance(live.start_offset, int) or isinstance(live.start_offset, bool):
        return False
    if live.start_offset < 0 or live.start_offset >= _MAX_START_OFFSET_CHARS:
        return False
    if not live.context_ok or live.prefix is None or live.suffix is None:
        return False
    return True


def _matches_snapshot(live: Optional[_LiveSelection], snapshot: SelectionSnapshot) -> bool:
    if not _valid_live(live):
        return False
    assert live is not None
    return (
        live.runtime_id == snapshot._runtime_id
        and live.process_id == snapshot._process_id
        and live.window_handle == snapshot._window_handle
        and live.foreground_hwnd == snapshot._foreground_hwnd
        and live.control_type == snapshot._control_type
        and live.text == snapshot.text
        and live.prefix == snapshot._prefix
        and live.suffix == snapshot._suffix
        and live.start_offset == snapshot._start_offset
    )


def _uia_is_final(live: _LiveSelection) -> bool:
    if live.is_password:
        return True
    return (
        live.has_value_pattern
        and live.has_text_pattern
        and live.supported_selection == _SUPPORTED_TEXT_SELECTION_SINGLE
        and live.range_count == 1
        and not live.text
    )


def _snapshot_from_live(live: _LiveSelection) -> SelectionSnapshot:
    if live is not None and live.read_only_selection:
        if (
            live.is_password
            or not isinstance(live.text, str)
            or not live.text
            or len(live.text) > MAX_TEXT_CHARS
        ):
            return SelectionSnapshot(_final=True)
        return SelectionSnapshot(text=live.text, editable=False, _final=True)
    if not _valid_live(live):
        return SelectionSnapshot(_final=_uia_is_final(live))
    return SelectionSnapshot(
        text=live.text,
        editable=True,
        bounds=live.bounds if isinstance(live.bounds, tuple) else (),
        _valid=True,
        _runtime_id=live.runtime_id,
        _process_id=live.process_id,
        _window_handle=live.window_handle,
        _foreground_hwnd=live.foreground_hwnd,
        _control_type=live.control_type,
        _prefix=live.prefix or "",
        _suffix=live.suffix or "",
        _start_offset=live.start_offset if isinstance(live.start_offset, int) else -1,
    )


def _boxes_from_doubles(values: Any) -> Tuple[Tuple[int, int, int, int], ...]:
    try:
        data = [float(value) for value in values]
    except (TypeError, ValueError):
        return ()
    boxes: List[Tuple[int, int, int, int]] = []
    for index in range(0, len(data) - 3, 4):
        left, top, width, height = data[index:index + 4]
        if not all(math.isfinite(value) for value in (left, top, width, height)):
            continue
        if width <= 0 or height <= 0:
            continue
        box = (int(left), int(top), int(left + width), int(top + height))
        if box[2] <= box[0] or box[3] <= box[1]:
            continue
        boxes.append(box)
        if len(boxes) >= _MAX_BOUNDS_BOXES:
            break
    return tuple(boxes)


def _sleep(seconds: float) -> None:
    time.sleep(seconds)


def _monotonic() -> float:
    return time.monotonic()


# --------------------------------------------------------------------------
# Windows COM / UI Automation bindings (kept local to avoid new dependencies)
# --------------------------------------------------------------------------

if sys.platform == "win32":
    from ctypes import wintypes

    class _GUID(ctypes.Structure):
        _fields_ = [
            ("Data1", wintypes.DWORD),
            ("Data2", wintypes.WORD),
            ("Data3", wintypes.WORD),
            ("Data4", ctypes.c_ubyte * 8),
        ]

    _OLE32 = ctypes.WinDLL("ole32", use_last_error=True)
    _OLEAUT32 = ctypes.WinDLL("oleaut32", use_last_error=True)
    _USER32 = ctypes.WinDLL("user32", use_last_error=True)
    _KERNEL32 = ctypes.WinDLL("kernel32", use_last_error=True)

    _OLE32.CoInitializeEx.argtypes = [ctypes.c_void_p, wintypes.DWORD]
    _OLE32.CoInitializeEx.restype = ctypes.c_long
    _OLE32.CoUninitialize.argtypes = []
    _OLE32.CoUninitialize.restype = None
    _OLE32.CoCreateInstance.argtypes = [
        ctypes.POINTER(_GUID),
        ctypes.c_void_p,
        wintypes.DWORD,
        ctypes.POINTER(_GUID),
        ctypes.POINTER(ctypes.c_void_p),
    ]
    _OLE32.CoCreateInstance.restype = ctypes.c_long

    _OLEAUT32.SysFreeString.argtypes = [ctypes.c_void_p]
    _OLEAUT32.SysFreeString.restype = None
    _OLEAUT32.SafeArrayDestroy.argtypes = [ctypes.c_void_p]
    _OLEAUT32.SafeArrayDestroy.restype = ctypes.c_long
    _OLEAUT32.SafeArrayGetLBound.argtypes = [
        ctypes.c_void_p,
        wintypes.UINT,
        ctypes.POINTER(ctypes.c_long),
    ]
    _OLEAUT32.SafeArrayGetLBound.restype = ctypes.c_long
    _OLEAUT32.SafeArrayGetUBound.argtypes = [
        ctypes.c_void_p,
        wintypes.UINT,
        ctypes.POINTER(ctypes.c_long),
    ]
    _OLEAUT32.SafeArrayGetUBound.restype = ctypes.c_long
    _OLEAUT32.SafeArrayGetElement.argtypes = [
        ctypes.c_void_p,
        ctypes.POINTER(ctypes.c_long),
        ctypes.POINTER(ctypes.c_long),
    ]
    _OLEAUT32.SafeArrayGetElement.restype = ctypes.c_long
    _OLEAUT32.SafeArrayAccessData.argtypes = [
        ctypes.c_void_p,
        ctypes.POINTER(ctypes.c_void_p),
    ]
    _OLEAUT32.SafeArrayAccessData.restype = ctypes.c_long
    _OLEAUT32.SafeArrayUnaccessData.argtypes = [ctypes.c_void_p]
    _OLEAUT32.SafeArrayUnaccessData.restype = ctypes.c_long

    _USER32.GetForegroundWindow.argtypes = []
    _USER32.GetForegroundWindow.restype = ctypes.c_void_p
    _USER32.GetWindowThreadProcessId.argtypes = [
        ctypes.c_void_p,
        ctypes.POINTER(wintypes.DWORD),
    ]
    _USER32.GetWindowThreadProcessId.restype = wintypes.DWORD
    _USER32.GetClipboardSequenceNumber.argtypes = []
    _USER32.GetClipboardSequenceNumber.restype = wintypes.DWORD
    _USER32.OpenClipboard.argtypes = [ctypes.c_void_p]
    _USER32.OpenClipboard.restype = ctypes.c_int
    _USER32.CloseClipboard.argtypes = []
    _USER32.CloseClipboard.restype = ctypes.c_int
    _USER32.EmptyClipboard.argtypes = []
    _USER32.EmptyClipboard.restype = ctypes.c_int
    _USER32.EnumClipboardFormats.argtypes = [wintypes.UINT]
    _USER32.EnumClipboardFormats.restype = wintypes.UINT
    _USER32.GetClipboardData.argtypes = [wintypes.UINT]
    _USER32.GetClipboardData.restype = ctypes.c_void_p
    _USER32.SetClipboardData.argtypes = [wintypes.UINT, ctypes.c_void_p]
    _USER32.SetClipboardData.restype = ctypes.c_void_p

    _KERNEL32.GlobalAlloc.argtypes = [wintypes.UINT, ctypes.c_size_t]
    _KERNEL32.GlobalAlloc.restype = ctypes.c_void_p
    _KERNEL32.GlobalLock.argtypes = [ctypes.c_void_p]
    _KERNEL32.GlobalLock.restype = ctypes.c_void_p
    _KERNEL32.GlobalUnlock.argtypes = [ctypes.c_void_p]
    _KERNEL32.GlobalUnlock.restype = ctypes.c_int
    _KERNEL32.GlobalFree.argtypes = [ctypes.c_void_p]
    _KERNEL32.GlobalFree.restype = ctypes.c_void_p
    _KERNEL32.GlobalSize.argtypes = [ctypes.c_void_p]
    _KERNEL32.GlobalSize.restype = ctypes.c_size_t


def _guid(value: str) -> Any:
    raw = uuid.UUID(value).bytes_le
    return _GUID.from_buffer_copy(raw)


def _com_call(ptr: int, index: int, restype: Any, argtypes: List[Any], *args: Any) -> Any:
    if not ptr:
        raise _UiaError("null COM pointer")
    vtable = ctypes.cast(ptr, ctypes.POINTER(ctypes.c_void_p)).contents.value
    if not vtable:
        raise _UiaError("null COM vtable")
    address = ctypes.cast(vtable, ctypes.POINTER(ctypes.c_void_p))[index]
    if not address:
        raise _UiaError("null COM method")
    prototype = ctypes.WINFUNCTYPE(restype, ctypes.c_void_p, *argtypes)
    return prototype(address)(ptr, *args)


def _com_release(ptr: Optional[int]) -> None:
    if not ptr:
        return
    try:
        _com_call(int(ptr), 2, wintypes.ULONG, [])
    except Exception:
        pass


def _check_hr(hr: Any) -> None:
    if int(hr) < 0:
        raise _UiaError("COM call failed")


def _com_bstr_call(ptr: int, index: int, argtypes: List[Any], *args: Any) -> str:
    out = ctypes.c_void_p()
    hr = _com_call(ptr, index, ctypes.c_long, argtypes + [ctypes.POINTER(ctypes.c_void_p)], *args, ctypes.byref(out))
    _check_hr(hr)
    if not out.value:
        return ""
    try:
        return ctypes.wstring_at(out.value)
    finally:
        _OLEAUT32.SysFreeString(out)


class _UiaSession:
    """One UIA client instance, COM-initialized on the calling thread."""

    def __init__(self) -> None:
        self._com_active = False
        self._automation: Optional[int] = None

    def __enter__(self) -> "_UiaSession":
        try:
            self._enter_com()
            self._create_automation()
            return self
        except BaseException:
            self.close()
            raise

    def __exit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
        self.close()

    def _enter_com(self) -> None:
        if sys.platform != "win32":
            raise _UiaError("Windows required")
        hr = int(_OLE32.CoInitializeEx(None, 0x0))  # COINIT_MULTITHREADED
        if hr < 0 and (int(hr) & 0xFFFFFFFF) == _RPC_E_CHANGED_MODE:
            hr = int(_OLE32.CoInitializeEx(None, 0x2))  # COINIT_APARTMENTTHREADED
        if hr < 0:
            raise _UiaError("COM initialization failed")
        self._com_active = True

    def _create_automation(self) -> None:
        ptr = ctypes.c_void_p()
        iid = _guid(_IID_IUIAUTOMATION)
        hr = -1
        for clsid_text in (_CLSID_CUIAUTOMATION8, _CLSID_CUIAUTOMATION):
            clsid = _guid(clsid_text)
            ptr = ctypes.c_void_p()
            hr = int(
                _OLE32.CoCreateInstance(
                    ctypes.byref(clsid),
                    None,
                    1,  # CLSCTX_INPROC_SERVER
                    ctypes.byref(iid),
                    ctypes.byref(ptr),
                )
            )
            if hr >= 0 and ptr.value:
                break
        if hr < 0 or not ptr.value:
            raise _UiaError("UIA creation failed")
        automation = int(ptr.value)
        self._automation = automation
        self._configure_timeouts(automation)

    def _configure_timeouts(self, automation: int) -> None:
        try:
            iid2 = _guid(_IID_IUIAUTOMATION2)
            out = ctypes.c_void_p()
            hr = _com_call(
                automation,
                0,
                ctypes.c_long,
                [ctypes.POINTER(_GUID), ctypes.POINTER(ctypes.c_void_p)],
                ctypes.byref(iid2),
                ctypes.byref(out),
            )
            if int(hr) < 0 or not out.value:
                return
            auto2 = int(out.value)
            try:
                # IUIAutomation2 appends these after IUIAutomation's 58 slots.
                _com_call(auto2, 61, ctypes.c_long, [wintypes.DWORD], 2000)  # put_ConnectionTimeout
                _com_call(auto2, 63, ctypes.c_long, [wintypes.DWORD], 2000)  # put_TransactionTimeout
            finally:
                _com_release(auto2)
        except Exception:
            pass

    def close(self) -> None:
        automation = self._automation
        self._automation = None
        if automation:
            _com_release(automation)
        if self._com_active:
            self._com_active = False
            try:
                _OLE32.CoUninitialize()
            except Exception:
                pass

    def _get_focused_element(self) -> Optional[int]:
        if not self._automation:
            return None
        out = ctypes.c_void_p()
        hr = _com_call(
            self._automation,
            8,  # GetFocusedElement
            ctypes.c_long,
            [ctypes.POINTER(ctypes.c_void_p)],
            ctypes.byref(out),
        )
        if int(hr) < 0 or not out.value:
            return None
        return int(out.value)

    @staticmethod
    def _element_int(element: int, index: int) -> int:
        out = ctypes.c_int()
        hr = _com_call(
            element,
            index,
            ctypes.c_long,
            [ctypes.POINTER(ctypes.c_int)],
            ctypes.byref(out),
        )
        _check_hr(hr)
        return int(out.value)

    @staticmethod
    def _element_hwnd(element: int) -> int:
        out = ctypes.c_void_p()
        hr = _com_call(
            element,
            36,  # get_CurrentNativeWindowHandle
            ctypes.c_long,
            [ctypes.POINTER(ctypes.c_void_p)],
            ctypes.byref(out),
        )
        _check_hr(hr)
        return int(out.value or 0)

    @staticmethod
    def _runtime_id(element: int) -> Tuple[int, ...]:
        out = ctypes.c_void_p()
        hr = _com_call(
            element,
            4,  # GetRuntimeId
            ctypes.c_long,
            [ctypes.POINTER(ctypes.c_void_p)],
            ctypes.byref(out),
        )
        _check_hr(hr)
        if not out.value:
            return ()
        safe_array = int(out.value)
        try:
            lower = ctypes.c_long()
            upper = ctypes.c_long()
            _check_hr(_OLEAUT32.SafeArrayGetLBound(safe_array, 1, ctypes.byref(lower)))
            _check_hr(_OLEAUT32.SafeArrayGetUBound(safe_array, 1, ctypes.byref(upper)))
            values: List[int] = []
            for index in range(int(lower.value), int(upper.value) + 1):
                item_index = ctypes.c_long(index)
                item = ctypes.c_long()
                _check_hr(
                    _OLEAUT32.SafeArrayGetElement(
                        safe_array, ctypes.byref(item_index), ctypes.byref(item)
                    )
                )
                values.append(int(item.value))
            return tuple(values)
        finally:
            try:
                _OLEAUT32.SafeArrayDestroy(safe_array)
            except Exception:
                pass

    @staticmethod
    def _get_pattern(element: int, pattern_id: int) -> Optional[int]:
        out = ctypes.c_void_p()
        try:
            hr = _com_call(
                element,
                16,  # GetCurrentPattern
                ctypes.c_long,
                [ctypes.c_int, ctypes.POINTER(ctypes.c_void_p)],
                ctypes.c_int(pattern_id),
                ctypes.byref(out),
            )
        except Exception:
            return None
        if int(hr) < 0 or not out.value:
            return None
        return int(out.value)

    @staticmethod
    def _value_is_read_only(pattern: int) -> bool:
        out = ctypes.c_int()
        hr = _com_call(
            pattern,
            5,  # get_CurrentIsReadOnly
            ctypes.c_long,
            [ctypes.POINTER(ctypes.c_int)],
            ctypes.byref(out),
        )
        _check_hr(hr)
        return bool(out.value)

    @staticmethod
    def _text_supported_selection(pattern: int) -> int:
        out = ctypes.c_int()
        hr = _com_call(
            pattern,
            8,  # get_SupportedTextSelection
            ctypes.c_long,
            [ctypes.POINTER(ctypes.c_int)],
            ctypes.byref(out),
        )
        _check_hr(hr)
        return int(out.value)

    @staticmethod
    def _text_selection(pattern: int) -> Tuple[int, List[int]]:
        array_out = ctypes.c_void_p()
        hr = _com_call(
            pattern,
            5,  # GetSelection
            ctypes.c_long,
            [ctypes.POINTER(ctypes.c_void_p)],
            ctypes.byref(array_out),
        )
        _check_hr(hr)
        if not array_out.value:
            return 0, []
        array = int(array_out.value)
        ranges: List[int] = []
        try:
            length = ctypes.c_int()
            hr = _com_call(
                array,
                3,  # get_Length
                ctypes.c_long,
                [ctypes.POINTER(ctypes.c_int)],
                ctypes.byref(length),
            )
            _check_hr(hr)
            count = max(0, int(length.value))
            for index in range(min(count, 8)):
                range_out = ctypes.c_void_p()
                hr = _com_call(
                    array,
                    4,  # GetElement
                    ctypes.c_long,
                    [ctypes.c_int, ctypes.POINTER(ctypes.c_void_p)],
                    ctypes.c_int(index),
                    ctypes.byref(range_out),
                )
                _check_hr(hr)
                if range_out.value:
                    ranges.append(int(range_out.value))
            if count > 8:
                for extra in ranges:
                    _com_release(extra)
                return count, []
            return count, ranges
        except Exception:
            for extra in ranges:
                _com_release(extra)
            raise
        finally:
            _com_release(array)

    @staticmethod
    def _range_text(text_range: int, max_length: int = -1) -> str:
        return _com_bstr_call(
            text_range,
            12,  # GetText
            [ctypes.c_int],
            ctypes.c_int(max_length),
        )

    @staticmethod
    def _range_context(text_range: int, before: bool) -> str:
        clone_out = ctypes.c_void_p()
        hr = _com_call(
            text_range,
            3,  # Clone
            ctypes.c_long,
            [ctypes.POINTER(ctypes.c_void_p)],
            ctypes.byref(clone_out),
        )
        _check_hr(hr)
        if not clone_out.value:
            raise _UiaError("range clone failed")
        clone = int(clone_out.value)
        try:
            if before:
                # Collapse the clone to the selection start.
                _check_hr(
                    _com_call(
                        clone,
                        15,  # MoveEndpointByRange
                        ctypes.c_long,
                        [ctypes.c_int, ctypes.c_void_p, ctypes.c_int],
                        ctypes.c_int(1),  # End
                        text_range,
                        ctypes.c_int(0),  # Start
                    )
                )
                _check_hr(
                    _com_call(
                        clone,
                        14,  # MoveEndpointByUnit
                        ctypes.c_long,
                        [ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.POINTER(ctypes.c_int)],
                        ctypes.c_int(0),  # Start
                        ctypes.c_int(0),  # TextUnit_Character
                        ctypes.c_int(-CONTEXT_CHARS),
                        ctypes.byref(ctypes.c_int()),
                    )
                )
            else:
                # Collapse the clone to the selection end.
                _check_hr(
                    _com_call(
                        clone,
                        15,  # MoveEndpointByRange
                        ctypes.c_long,
                        [ctypes.c_int, ctypes.c_void_p, ctypes.c_int],
                        ctypes.c_int(0),  # Start
                        text_range,
                        ctypes.c_int(1),  # End
                    )
                )
                _check_hr(
                    _com_call(
                        clone,
                        14,  # MoveEndpointByUnit
                        ctypes.c_long,
                        [ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.POINTER(ctypes.c_int)],
                        ctypes.c_int(1),  # End
                        ctypes.c_int(0),  # TextUnit_Character
                        ctypes.c_int(CONTEXT_CHARS),
                        ctypes.byref(ctypes.c_int()),
                    )
                )
            return _UiaSession._range_text(clone, -1)
        finally:
            _com_release(clone)

    @staticmethod
    def _range_start_offset(text_range: int) -> int:
        clone_out = ctypes.c_void_p()
        hr = _com_call(
            text_range,
            3,  # Clone
            ctypes.c_long,
            [ctypes.POINTER(ctypes.c_void_p)],
            ctypes.byref(clone_out),
        )
        _check_hr(hr)
        if not clone_out.value:
            raise _UiaError("range clone failed")
        clone = int(clone_out.value)
        try:
            # Collapse the clone to the selection start.
            _check_hr(
                _com_call(
                    clone,
                    15,  # MoveEndpointByRange
                    ctypes.c_long,
                    [ctypes.c_int, ctypes.c_void_p, ctypes.c_int],
                    ctypes.c_int(1),  # End
                    text_range,
                    ctypes.c_int(0),  # Start
                )
            )
            moved = ctypes.c_int()
            _check_hr(
                _com_call(
                    clone,
                    14,  # MoveEndpointByUnit
                    ctypes.c_long,
                    [ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.POINTER(ctypes.c_int)],
                    ctypes.c_int(0),  # Start
                    ctypes.c_int(0),  # TextUnit_Character
                    ctypes.c_int(-_MAX_START_OFFSET_CHARS),
                    ctypes.byref(moved),
                )
            )
            moved_count = int(moved.value)
            # A saturated probe means the start offset is not known within
            # the bounded range; reject rather than guess or read all text.
            if moved_count == -_MAX_START_OFFSET_CHARS:
                raise _UiaError("range start offset probe saturated")
            if moved_count > 0 or moved_count < -_MAX_START_OFFSET_CHARS:
                raise _UiaError("range start offset probe out of range")
            return -moved_count
        finally:
            _com_release(clone)

    @staticmethod
    def _range_is_read_only(text_range: int) -> bool:
        variant = _Variant()
        hr = _com_call(
            text_range,
            9,  # GetAttributeValue
            ctypes.c_long,
            [ctypes.c_int, ctypes.POINTER(_Variant)],
            ctypes.c_int(_UIA_IS_READ_ONLY_ATTRIBUTE_ID),
            ctypes.byref(variant),
        )
        _check_hr(hr)
        return int(variant.vt) == _VT_BOOL and int(variant.boolVal) == _VARIANT_TRUE

    @staticmethod
    def _range_bounds(text_range: int) -> Tuple[Tuple[int, int, int, int], ...]:
        try:
            array_out = ctypes.c_void_p()
            hr = _com_call(
                text_range,
                10,  # GetBoundingRectangles
                ctypes.c_long,
                [ctypes.POINTER(ctypes.c_void_p)],
                ctypes.byref(array_out),
            )
            if not array_out.value:
                _check_hr(hr)
                return ()
            safe_array = int(array_out.value)
            try:
                _check_hr(hr)
                lower = ctypes.c_long()
                upper = ctypes.c_long()
                _check_hr(_OLEAUT32.SafeArrayGetLBound(safe_array, 1, ctypes.byref(lower)))
                _check_hr(_OLEAUT32.SafeArrayGetUBound(safe_array, 1, ctypes.byref(upper)))
                count = int(upper.value) - int(lower.value) + 1
                if count <= 0:
                    return ()
                data_out = ctypes.c_void_p()
                _check_hr(
                    _OLEAUT32.SafeArrayAccessData(safe_array, ctypes.byref(data_out))
                )
                try:
                    if not data_out.value:
                        return ()
                    values = ctypes.cast(data_out, ctypes.POINTER(ctypes.c_double))
                    limit = min(count, _MAX_BOUNDS_BOXES * 4)
                    raw = [values[index] for index in range(limit)]
                finally:
                    try:
                        _OLEAUT32.SafeArrayUnaccessData(safe_array)
                    except Exception:
                        pass
                return _boxes_from_doubles(raw)
            finally:
                try:
                    _OLEAUT32.SafeArrayDestroy(safe_array)
                except Exception:
                    pass
        except Exception:
            return ()

    def _get_tree_walker(self) -> Optional[int]:
        if not self._automation:
            return None
        out = ctypes.c_void_p()
        hr = _com_call(
            self._automation,
            14,  # get_ControlViewWalker
            ctypes.c_long,
            [ctypes.POINTER(ctypes.c_void_p)],
            ctypes.byref(out),
        )
        if int(hr) < 0 or not out.value:
            return None
        return int(out.value)

    @staticmethod
    def _parent_element(walker: int, element: int) -> Optional[int]:
        out = ctypes.c_void_p()
        hr = _com_call(
            walker,
            3,  # GetParentElement
            ctypes.c_long,
            [ctypes.c_void_p, ctypes.POINTER(ctypes.c_void_p)],
            element,
            ctypes.byref(out),
        )
        if int(hr) < 0 or not out.value:
            return None
        return int(out.value)

    def _read_only_candidate(self, element: int) -> Any:
        pattern: Optional[int] = None
        try:
            pattern = self._get_pattern(element, _UIA_TEXT_PATTERN_ID)
            if not pattern:
                return _NOT_QUALIFYING
            count, ranges = self._text_selection(pattern)
            if count != 1 or len(ranges) != 1:
                for extra in ranges:
                    _com_release(extra)
                return _NOT_QUALIFYING
            text_range = ranges[0]
            try:
                if self._element_int(element, 35):  # get_CurrentIsPassword
                    return _REJECT
                text = self._range_text(text_range, MAX_TEXT_CHARS + 1)
                if not text:
                    return _NOT_QUALIFYING
                if not self._range_is_read_only(text_range):
                    return _REJECT
                if len(text) > MAX_TEXT_CHARS:
                    return _REJECT
                return text
            finally:
                _com_release(text_range)
        except Exception:
            return _REJECT
        finally:
            if pattern:
                _com_release(pattern)

    def _read_only_selection_text(self, element: int, foreground: int) -> Optional[str]:
        current = element
        owned = False
        walker: Optional[int] = None
        try:
            for depth in range(_READ_ONLY_ANCESTOR_LIMIT + 1):
                result = self._read_only_candidate(current)
                if result is _NOT_QUALIFYING:
                    pass
                elif result is _REJECT:
                    return None
                else:
                    return str(result)
                try:
                    hwnd = self._element_hwnd(current)
                except Exception:
                    return None
                if depth >= _READ_ONLY_ANCESTOR_LIMIT or hwnd == foreground:
                    return None
                if walker is None:
                    try:
                        walker = self._get_tree_walker()
                    except Exception:
                        return None
                    if not walker:
                        return None
                try:
                    parent = self._parent_element(walker, current)
                except Exception:
                    return None
                if not parent:
                    return None
                if owned:
                    _com_release(current)
                current = parent
                owned = True
            return None
        finally:
            if owned:
                _com_release(current)
            if walker:
                _com_release(walker)

    def _read_only_or(
        self, live: _LiveSelection, element: int, foreground: int
    ) -> _LiveSelection:
        try:
            text = self._read_only_selection_text(element, foreground)
        except Exception:
            text = None
        if not isinstance(text, str) or not text or len(text) > MAX_TEXT_CHARS:
            return live
        live.read_only_selection = True
        live.text = text
        live.prefix = ""
        live.suffix = ""
        live.start_offset = 0
        live.context_ok = False
        live.has_text_pattern = True
        live.range_count = 1
        live.supported_selection = _SUPPORTED_TEXT_SELECTION_SINGLE
        return live

    def read_focused(self) -> Optional[_LiveSelection]:
        foreground = int(_USER32.GetForegroundWindow() or 0)
        if not foreground:
            return None
        foreground_pid = _foreground_process_id(foreground)
        element = self._get_focused_element()
        if not element:
            return None
        try:
            live = _LiveSelection(
                foreground_hwnd=foreground,
                foreground_pid=foreground_pid,
                runtime_id=self._runtime_id(element),
                process_id=self._element_int(element, 20),  # get_CurrentProcessId
                control_type=self._element_int(element, 21),  # get_CurrentControlType
                is_password=bool(self._element_int(element, 35)),  # get_CurrentIsPassword
                window_handle=self._element_hwnd(element),
                has_keyboard_focus=bool(self._element_int(element, 26)),
                is_keyboard_focusable=bool(self._element_int(element, 27)),
                is_enabled=bool(self._element_int(element, 28)),
            )
            if live.is_password:
                return live
            if (
                live.control_type not in _SUPPORTED_CONTROL_TYPES
                or not live.is_enabled
                or not live.is_keyboard_focusable
                or not live.has_keyboard_focus
                or live.process_id != live.foreground_pid
            ):
                return self._read_only_or(live, element, foreground)

            value_pattern = self._get_pattern(element, _UIA_VALUE_PATTERN_ID)
            if value_pattern:
                try:
                    live.has_value_pattern = True
                    live.is_read_only = self._value_is_read_only(value_pattern)
                finally:
                    _com_release(value_pattern)
            if not live.has_value_pattern or live.is_read_only is not False:
                return self._read_only_or(live, element, foreground)

            text_pattern = self._get_pattern(element, _UIA_TEXT_PATTERN_ID)
            if not text_pattern:
                return live
            try:
                live.has_text_pattern = True
                live.supported_selection = self._text_supported_selection(text_pattern)
                if live.supported_selection != _SUPPORTED_TEXT_SELECTION_SINGLE:
                    return live
                count, ranges = self._text_selection(text_pattern)
                live.range_count = count
                if count != 1 or len(ranges) != 1:
                    for extra in ranges:
                        _com_release(extra)
                    return live
                text_range = ranges[0]
                try:
                    text = self._range_text(text_range, -1)
                    live.text = text
                    if not text:
                        return live
                    try:
                        live.bounds = self._range_bounds(text_range)
                    except Exception:
                        live.bounds = ()
                    live.prefix = self._range_context(text_range, before=True)
                    live.suffix = self._range_context(text_range, before=False)
                    live.start_offset = self._range_start_offset(text_range)
                    live.context_ok = True
                finally:
                    _com_release(text_range)
            finally:
                _com_release(text_pattern)
            return live
        finally:
            _com_release(element)


def _foreground_process_id(hwnd: int) -> int:
    if not hwnd:
        return 0
    pid = wintypes.DWORD(0)
    _USER32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
    return int(pid.value)


def _uia_session() -> Any:
    if sys.platform != "win32":
        raise _UiaError("Windows required")
    return _UiaSession()


# --------------------------------------------------------------------------
# Clipboard backup, replacement and restoration
# --------------------------------------------------------------------------

class _Clipboard:
    """Small Win32 clipboard helper that preserves HGLOBAL formats if possible."""

    def __init__(self) -> None:
        if sys.platform != "win32":
            raise _UiaError("Windows required")
        self._pending_sequence: Optional[int] = None
        self._pending_backup: Optional[_ClipboardBackup] = None

    @staticmethod
    def sequence() -> int:
        return int(_USER32.GetClipboardSequenceNumber())

    @staticmethod
    def _open() -> bool:
        for attempt in range(_CLIPBOARD_OPEN_ATTEMPTS):
            if _USER32.OpenClipboard(None):
                return True
            if attempt + 1 < _CLIPBOARD_OPEN_ATTEMPTS:
                _sleep(_CLIPBOARD_RETRY_DELAY)
        return False

    @staticmethod
    def _close() -> None:
        try:
            _USER32.CloseClipboard()
        except Exception:
            pass

    def snapshot(self) -> Optional[_ClipboardBackup]:
        self._pending_sequence = None
        self._pending_backup = None
        if not self._open():
            return None
        try:
            sequence = self.sequence()
            formats: List[Tuple[int, bytes]] = []
            complete = True
            total = 0
            fmt = 0
            while True:
                fmt = int(_USER32.EnumClipboardFormats(fmt))
                if not fmt:
                    break
                if fmt in _NON_HGLOBAL_CLIPBOARD_FORMATS or 0x300 <= fmt <= 0x3FF:
                    complete = False
                    continue
                handle = _USER32.GetClipboardData(fmt)
                if not handle:
                    complete = False
                    continue
                size = int(_KERNEL32.GlobalSize(handle))
                if size <= 0 or total + size > _MAX_CLIPBOARD_BACKUP_BYTES:
                    complete = False
                    continue
                pointer = _KERNEL32.GlobalLock(handle)
                if not pointer:
                    complete = False
                    continue
                try:
                    data = ctypes.string_at(pointer, size)
                finally:
                    _KERNEL32.GlobalUnlock(handle)
                formats.append((fmt, data))
                total += size
            backup = _ClipboardBackup(
                formats=tuple(formats), complete=complete, sequence=sequence
            )
            if backup.complete:
                self._pending_sequence = sequence
                self._pending_backup = backup
            return backup
        finally:
            self._close()

    def set_text(
        self,
        text: str,
        *,
        backup: Optional[_ClipboardBackup] = None,
        expected_sequence: Optional[int] = None,
    ) -> Optional[int]:
        if expected_sequence is None:
            expected_sequence = self._pending_sequence
        if backup is None:
            backup = self._pending_backup
        self._pending_sequence = None
        self._pending_backup = None
        if not isinstance(text, str) or not text or "\x00" in text:
            return None
        data = (text + "\x00").encode("utf-16-le")
        handle = _KERNEL32.GlobalAlloc(_GMEM_MOVEABLE, len(data))
        if not handle:
            return None
        try:
            pointer = _KERNEL32.GlobalLock(handle)
            if not pointer:
                return None
            try:
                ctypes.memmove(pointer, data, len(data))
            finally:
                _KERNEL32.GlobalUnlock(handle)
            if not self._open():
                return None
            written = False
            try:
                # The sequence check happens while the clipboard is locked, so
                # another process cannot replace the backed-up data between
                # this check and EmptyClipboard.
                if (
                    expected_sequence is not None
                    and self.sequence() != expected_sequence
                ):
                    return None
                if not _USER32.EmptyClipboard():
                    return None
                try:
                    set_ok = bool(_USER32.SetClipboardData(_CF_UNICODETEXT, handle))
                except Exception:
                    set_ok = False
                if not set_ok:
                    # EmptyClipboard already discarded the user's data. Put the
                    # backup back before releasing the clipboard lock.
                    if backup is not None and backup.complete:
                        try:
                            self._restore_formats_locked(backup)
                        except Exception:
                            pass
                    return None
                handle = None  # ownership moved to the clipboard
                written = True
            finally:
                self._close()
            return self._own_sequence(data) if written else None
        finally:
            if handle:
                _KERNEL32.GlobalFree(handle)

    def _own_sequence(self, data: bytes) -> Optional[int]:
        """Return the current sequence only while the clipboard still holds ``data``.

        Windows advances the sequence again on CloseClipboard, so a value read
        under the write lock is stale. Reading after close and confirming the
        content under a fresh lock never adopts another process's write.
        """
        sequence = self.sequence()
        if not self._open():
            return None
        try:
            if self.sequence() != sequence:
                return None
            current = _USER32.GetClipboardData(_CF_UNICODETEXT)
            if not current or int(_KERNEL32.GlobalSize(current)) < len(data):
                return None
            pointer = _KERNEL32.GlobalLock(current)
            if not pointer:
                return None
            try:
                held = ctypes.string_at(pointer, len(data))
            finally:
                _KERNEL32.GlobalUnlock(current)
            return sequence if held == data else None
        finally:
            self._close()

    def restore(self, backup: Optional[_ClipboardBackup], expected_sequence: int) -> bool:
        if backup is None or not backup.complete:
            return False
        if self.sequence() != expected_sequence:
            return False
        if not self._open():
            return False
        try:
            if self.sequence() != expected_sequence:
                return False
            if not _USER32.EmptyClipboard():
                return False
            return self._restore_formats_locked(backup)
        finally:
            self._close()

    @staticmethod
    def _restore_formats_locked(backup: _ClipboardBackup) -> bool:
        ok = True
        for fmt, data in backup.formats:
            handle = _KERNEL32.GlobalAlloc(_GMEM_MOVEABLE, len(data))
            if not handle:
                ok = False
                continue
            try:
                pointer = _KERNEL32.GlobalLock(handle)
                if not pointer:
                    ok = False
                    continue
                try:
                    ctypes.memmove(pointer, data, len(data))
                finally:
                    _KERNEL32.GlobalUnlock(handle)
                try:
                    set_ok = bool(_USER32.SetClipboardData(fmt, handle))
                except Exception:
                    set_ok = False
                if not set_ok:
                    ok = False
                    continue
                handle = None
            finally:
                if handle:
                    _KERNEL32.GlobalFree(handle)
        return ok


# --------------------------------------------------------------------------
# Keyboard input: Ctrl+C and Ctrl+V only, never Enter
# --------------------------------------------------------------------------

def _send_ctrl(letter: str) -> None:
    if sys.platform != "win32":
        raise _UiaError("Windows required")
    if letter not in ("c", "v"):
        raise _UiaError("only copy and paste are sent")
    from .keys import HoldKeyController, WindowsKeySink, parse_key_spec, wait_for_modifiers

    if not wait_for_modifiers():
        raise _UiaError("a modifier key is held down")
    controller = HoldKeyController(parse_key_spec(f"ctrl_left+{letter}"), WindowsKeySink())
    controller.press()
    controller.release()


def _send_ctrl_v() -> None:
    _send_ctrl("v")


# --------------------------------------------------------------------------
# Public adapter
# --------------------------------------------------------------------------

class WindowsSelection:
    """Capture and replace the focused Windows text selection through UIA."""

    def capture(self) -> SelectionSnapshot:
        if sys.platform != "win32":
            return SelectionSnapshot()
        try:
            with _uia_session() as session:
                live = session.read_focused()
            return _snapshot_from_live(live) if live is not None else SelectionSnapshot()
        except Exception:
            return SelectionSnapshot()

    def replace(self, snapshot: Any, text: str) -> bool:
        try:
            return self._replace(snapshot, text)
        except Exception:
            return False

    def _replace(self, snapshot: Any, text: Any) -> bool:
        if getattr(snapshot, "editable", None) is False:
            return False
        if sys.platform != "win32":
            return False
        if not isinstance(snapshot, SelectionSnapshot) or not snapshot._valid:
            return False
        if not isinstance(snapshot.text, str) or not snapshot.text:
            return False
        if not isinstance(text, str) or not text or len(text) > MAX_TEXT_CHARS:
            return False
        if "\x00" in text:
            return False

        with _uia_session() as session:
            live = session.read_focused()
            if not _matches_snapshot(live, snapshot):
                return False

            clipboard = _Clipboard()
            backup = clipboard.snapshot()
            if backup is None or not backup.complete:
                # Unsupported or unreadable clipboard formats cannot be
                # restored safely; leave the clipboard untouched and let the
                # user Copy the last edit manually.
                return False
            expected_sequence = clipboard.set_text(text)
            if expected_sequence is None:
                return False

            # Recheck immediately before Ctrl+V. The final check happens after
            # the clipboard write, so no Python work remains between it and
            # the injected keystroke except releasing the UIA call itself.
            try:
                live = session.read_focused()
            except Exception:
                _restore_clipboard(clipboard, backup, expected_sequence)
                return False
            if not _matches_snapshot(live, snapshot):
                _restore_clipboard(clipboard, backup, expected_sequence)
                return False
            try:
                sequence_matches = clipboard.sequence() == expected_sequence
            except Exception:
                _restore_clipboard(clipboard, backup, expected_sequence)
                return False
            if not sequence_matches:
                # Another process changed the clipboard after our write; do
                # not paste its content or overwrite that newer data.
                return False

            try:
                _send_ctrl_v()
            except Exception:
                _restore_clipboard(clipboard, backup, expected_sequence)
                return False

            if not _wait_for_paste(session, snapshot):
                # Do not restore early or claim success when the range change
                # was not observed. The replacement text stays on the
                # clipboard so it is ready to copy manually.
                return False
            _restore_clipboard(clipboard, backup, expected_sequence)
            return True


def _restore_clipboard(
    clipboard: Any, backup: Optional[_ClipboardBackup], expected_sequence: int
) -> bool:
    try:
        return bool(clipboard.restore(backup, expected_sequence))
    except Exception:
        return False


def _same_focused_target(
    live: Optional[_LiveSelection], snapshot: SelectionSnapshot
) -> bool:
    """Return True only for the same focused editable element/process/window."""
    if live is None:
        return False
    if live.foreground_hwnd == 0 or live.foreground_hwnd != snapshot._foreground_hwnd:
        return False
    if live.foreground_pid == 0 or live.foreground_pid != snapshot._process_id:
        return False
    if live.process_id != snapshot._process_id:
        return False
    if not live.runtime_id or live.runtime_id != snapshot._runtime_id:
        return False
    if live.window_handle != snapshot._window_handle:
        return False
    if live.control_type != snapshot._control_type:
        return False
    if live.is_password or not live.is_enabled:
        return False
    if not live.is_keyboard_focusable or not live.has_keyboard_focus:
        return False
    if not live.has_value_pattern or live.is_read_only is not False:
        return False
    if not live.has_text_pattern:
        return False
    if live.supported_selection != _SUPPORTED_TEXT_SELECTION_SINGLE:
        return False
    if live.range_count != 1:
        return False
    return True


def _range_changed(live: _LiveSelection, snapshot: SelectionSnapshot) -> bool:
    """Compare the observed range with the snapshot range; caret is valid."""
    if not isinstance(live.text, str):
        return False
    if live.text != snapshot.text:
        return True
    if not live.text:
        return False
    if not live.context_ok or live.prefix is None or live.suffix is None:
        return False
    if not isinstance(live.start_offset, int) or isinstance(live.start_offset, bool):
        return False
    if live.start_offset != snapshot._start_offset:
        return True
    if live.prefix != snapshot._prefix or live.suffix != snapshot._suffix:
        return True
    return False


def _wait_for_paste(session: Any, snapshot: SelectionSnapshot) -> bool:
    """Wait briefly for the target to consume the clipboard paste.

    Returns True only when a read observes the same focused element with a
    changed selection range (a collapsed caret is valid). Focus/window loss,
    unchanged ranges, timeouts, and read errors return False.
    """
    deadline = _monotonic() + _PASTE_WAIT_SECONDS
    while True:
        try:
            live = session.read_focused()
            read_ok = True
        except Exception:
            live = None
            read_ok = False
        if (
            read_ok
            and live is not None
            and _same_focused_target(live, snapshot)
            and _range_changed(live, snapshot)
        ):
            return True
        if _monotonic() >= deadline:
            return False
        _sleep(_PASTE_POLL_INTERVAL)


__all__ = ["SelectionSnapshot", "WindowsSelection"]
