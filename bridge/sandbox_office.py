"""Office programs that a task started inside the DeepSeek Harness sandbox.

The sandbox can't write to the folders Office keeps its work files in, so Word and Excel
can stop there with an error window. Nobody can answer it for the task, which then waits
until its time is up, and the window stays on the user's screen. This module closes such
a program as soon as it shows a dialog, and closes the rest when the task ends.

The user's own Office never matches. Only a program with the sandbox's restricted,
low-integrity token that started after the task did is closed. Office's own Protected View
runs with a normal token, or in an AppContainer on some builds, and neither matches.
"""

from __future__ import annotations

import os
import threading
import time
from contextlib import contextmanager
from typing import Any, Iterator, Set

CHECK_SECONDS = 1.0
_PROGRAMS = ("winword.exe", "excel.exe", "powerpnt.exe")
_WINDOWS = ("OpusApp", "XLMAIN", "PPTFrameClass")
_DIALOGS = ("#32770", "NUIDialog", "bosa_sdm")


def _is_dialog(window_class: str) -> bool:
    return window_class.startswith(_DIALOGS)


@contextmanager
def watched() -> Iterator[None]:
    """Close stuck Office programs of the sandbox while the block runs, and all after it."""
    if os.name != "nt":
        yield
        return
    started, done = time.time(), threading.Event()

    def watch() -> None:
        while not done.wait(CHECK_SECONDS):
            close_office(started, stuck_only=True)

    threading.Thread(target=watch, name="sandbox-office", daemon=True).start()
    try:
        yield
    finally:
        done.set()
        close_office(started, stuck_only=False)


def close_office(started: float, *, stuck_only: bool) -> int:
    """Close the sandbox's Office programs that started after ``started``."""
    closed = 0
    try:
        for pid in _pids(stuck_only):
            closed += _close(pid, started)
    except Exception:
        pass
    return closed


def _api() -> Any:
    import ctypes
    from ctypes import wintypes as w

    user = ctypes.WinDLL("user32")
    kernel = ctypes.WinDLL("kernel32")
    security = ctypes.WinDLL("advapi32")
    user.GetClassNameW.argtypes = [w.HWND, w.LPWSTR, ctypes.c_int]
    user.IsWindowVisible.argtypes = [w.HWND]
    user.GetWindowThreadProcessId.argtypes = [w.HWND, ctypes.POINTER(w.DWORD)]
    kernel.OpenProcess.argtypes = [w.DWORD, w.BOOL, w.DWORD]
    kernel.OpenProcess.restype = w.HANDLE
    kernel.CloseHandle.argtypes = [w.HANDLE]
    kernel.TerminateProcess.argtypes = [w.HANDLE, w.UINT]
    kernel.QueryFullProcessImageNameW.argtypes = [
        w.HANDLE, w.DWORD, w.LPWSTR, ctypes.POINTER(w.DWORD),
    ]
    kernel.GetProcessTimes.argtypes = [w.HANDLE] + [ctypes.POINTER(w.FILETIME)] * 4
    security.OpenProcessToken.argtypes = [w.HANDLE, w.DWORD, ctypes.POINTER(w.HANDLE)]
    security.IsTokenRestricted.argtypes = [w.HANDLE]
    security.GetTokenInformation.argtypes = [
        w.HANDLE, ctypes.c_int, ctypes.c_void_p, w.DWORD, ctypes.POINTER(w.DWORD),
    ]
    security.GetSidSubAuthorityCount.argtypes = [ctypes.c_void_p]
    security.GetSidSubAuthorityCount.restype = ctypes.POINTER(ctypes.c_ubyte)
    security.GetSidSubAuthority.argtypes = [ctypes.c_void_p, w.DWORD]
    security.GetSidSubAuthority.restype = ctypes.POINTER(w.DWORD)
    return ctypes, w, user, kernel, security


def _pids(stuck_only: bool) -> Set[int]:
    ctypes, w, user, _kernel, _security = _api()
    found: Set[int] = set()

    def look(handle: int, _param: int) -> bool:
        name = ctypes.create_unicode_buffer(80)
        user.GetClassNameW(handle, name, 80)
        if _is_dialog(name.value):
            wanted = bool(user.IsWindowVisible(handle))
        else:
            wanted = not stuck_only and name.value in _WINDOWS
        if wanted:
            pid = w.DWORD()
            user.GetWindowThreadProcessId(handle, ctypes.byref(pid))
            found.add(pid.value)
        return True

    callback = ctypes.WINFUNCTYPE(w.BOOL, w.HWND, w.LPARAM)(look)
    user.EnumWindows(callback, 0)
    return found


def _close(pid: int, started: float) -> bool:
    ctypes, w, _user, kernel, _security = _api()
    query, terminate = 0x1000, 0x0001
    process = kernel.OpenProcess(query | terminate, False, pid)
    if not process:
        return False
    try:
        path, size = ctypes.create_unicode_buffer(1024), w.DWORD(1024)
        kernel.QueryFullProcessImageNameW(process, 0, path, ctypes.byref(size))
        if os.path.basename(path.value).lower() not in _PROGRAMS:
            return False
        times = [w.FILETIME() for _ in range(4)]
        kernel.GetProcessTimes(process, *(ctypes.byref(each) for each in times))
        ticks = (times[0].dwHighDateTime << 32) + times[0].dwLowDateTime
        if ticks / 1e7 - 11644473600 < started or not _is_sandboxed(process):
            return False
        return bool(kernel.TerminateProcess(process, 1))
    finally:
        kernel.CloseHandle(process)


def _is_sandboxed(process: Any) -> bool:
    ctypes, w, _user, kernel, security = _api()
    token_query, integrity_level, app_container, low = 0x0008, 25, 29, 0x1000
    token = w.HANDLE()
    if not security.OpenProcessToken(process, token_query, ctypes.byref(token)):
        return False
    try:
        inside = w.DWORD()
        if not security.IsTokenRestricted(token) or not security.GetTokenInformation(
            token, app_container, ctypes.byref(inside), 4, ctypes.byref(w.DWORD())
        ) or inside.value:
            return False
        size = w.DWORD()
        security.GetTokenInformation(token, integrity_level, None, 0, ctypes.byref(size))
        label = ctypes.create_string_buffer(size.value)
        if not security.GetTokenInformation(
            token, integrity_level, label, size, ctypes.byref(size)
        ):
            return False
        sid = ctypes.cast(label, ctypes.POINTER(ctypes.c_void_p))[0]
        last = security.GetSidSubAuthorityCount(sid)[0] - 1
        return security.GetSidSubAuthority(sid, last)[0] <= low
    finally:
        kernel.CloseHandle(token)
