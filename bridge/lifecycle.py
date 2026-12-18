"""How each tray run ends, recorded so that a silent exit can be diagnosed.

Passport keeps run.json beside bridge.log: the running process, what
started it, and when it was last alive. A clean exit marks the record. When
the next run finds an unmarked record, it logs an ``unclean_exit`` line with
the evidence that separates a kill, a Windows restart and a crash. Every
15 minutes a ``health`` line records memory, handle and thread counts. Only
process names and numbers are written, never the user's words.
"""

from __future__ import annotations

import json
import os
import sys
import threading
import time
from dataclasses import asdict, dataclass, replace
from pathlib import Path
from typing import Callable, Iterable, List, Optional

HEARTBEAT_SECONDS = 30.0
HEALTH_EVERY_BEATS = 30
_WER_PREFIXES = ("appcrash_passport.exe", "apphang_passport.exe")


@dataclass(frozen=True)
class Run:
    pid: int
    started: float
    alive: float
    parents: str
    clean: bool = False


def state_path(log: Path) -> Path:
    return log.with_name("run.json")


def read_run(path: Path) -> Optional[Run]:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        return Run(
            pid=int(data["pid"]),
            started=float(data["started"]),
            alive=float(data["alive"]),
            parents=str(data.get("parents", "")),
            clean=bool(data.get("clean", False)),
        )
    except (OSError, ValueError, KeyError, TypeError):
        return None


def write_run(path: Path, run: Run) -> None:
    temp = path.with_name(path.name + ".tmp")
    temp.write_text(json.dumps(asdict(run)), encoding="utf-8")
    os.replace(temp, path)


def _clock(stamp: float) -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%S", time.localtime(stamp))


def unclean_exit_line(previous: Run, *, boot_time: Optional[float], crash_reports: int) -> str:
    """Describe a run that ended without marking itself clean.

    It stopped between ``last_alive`` and one heartbeat later. ``rebooted=1``
    means Windows started after that, so a shutdown or restart ended it.
    """

    rebooted = "?" if boot_time is None else int(boot_time > previous.alive)
    return (
        f"unclean_exit pid={previous.pid} parents={previous.parents or '?'}"
        f" started={_clock(previous.started)} last_alive={_clock(previous.alive)}"
        f" uptime_s={round(previous.alive - previous.started)}"
        f" rebooted={rebooted} crash_reports={crash_reports}"
    )


def count_crash_reports(folders: Iterable[Path], since: float) -> int:
    """Windows Error Reporting folders for Passport created after ``since``."""

    found = 0
    for folder in folders:
        try:
            entries = list(folder.iterdir())
        except OSError:
            continue
        for entry in entries:
            if not entry.name.lower().startswith(_WER_PREFIXES):
                continue
            try:
                if entry.stat().st_mtime >= since:
                    found += 1
            except OSError:
                continue
    return found


def wer_folders() -> List[Path]:
    roots = [os.environ.get("LOCALAPPDATA"), os.environ.get("PROGRAMDATA")]
    return [
        Path(root) / "Microsoft" / "Windows" / "WER" / kind
        for root in roots
        if root
        for kind in ("ReportArchive", "ReportQueue")
    ]


def boot_time() -> Optional[float]:
    if sys.platform != "win32":
        return None
    import ctypes

    tick = ctypes.WinDLL("kernel32").GetTickCount64
    tick.restype = ctypes.c_ulonglong
    return time.time() - tick() / 1000.0


def parent_chain(pid: int, depth: int = 3) -> str:
    """Names of the processes that started ``pid``, nearest first, e.g. ``Passport.exe<explorer.exe``."""

    table = _process_table()
    names: List[str] = []
    seen = {pid}
    current = table.get(pid, (0, ""))[0]
    while current and current not in seen and len(names) < depth:
        seen.add(current)
        parent, name = table.get(current, (0, "?"))
        names.append(name)
        if name == "?":
            break
        current = parent
    return "<".join(names)


def _process_table() -> dict:
    if sys.platform != "win32":
        return {}
    import ctypes
    from ctypes import wintypes

    class Entry(ctypes.Structure):
        _fields_ = [
            ("dwSize", wintypes.DWORD),
            ("cntUsage", wintypes.DWORD),
            ("th32ProcessID", wintypes.DWORD),
            ("th32DefaultHeapID", ctypes.c_size_t),
            ("th32ModuleID", wintypes.DWORD),
            ("cntThreads", wintypes.DWORD),
            ("th32ParentProcessID", wintypes.DWORD),
            ("pcPriClassBase", ctypes.c_long),
            ("dwFlags", wintypes.DWORD),
            ("szExeFile", wintypes.WCHAR * 260),
        ]

    kernel32 = ctypes.WinDLL("kernel32")
    kernel32.CreateToolhelp32Snapshot.restype = wintypes.HANDLE
    kernel32.CreateToolhelp32Snapshot.argtypes = [wintypes.DWORD, wintypes.DWORD]
    kernel32.Process32FirstW.argtypes = [wintypes.HANDLE, ctypes.POINTER(Entry)]
    kernel32.Process32NextW.argtypes = [wintypes.HANDLE, ctypes.POINTER(Entry)]
    kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
    snapshot = kernel32.CreateToolhelp32Snapshot(0x2, 0)
    if snapshot is None or snapshot == ctypes.c_void_p(-1).value:
        return {}
    table = {}
    try:
        entry = Entry()
        entry.dwSize = ctypes.sizeof(Entry)
        ok = kernel32.Process32FirstW(snapshot, ctypes.byref(entry))
        while ok:
            table[entry.th32ProcessID] = (entry.th32ParentProcessID, entry.szExeFile)
            ok = kernel32.Process32NextW(snapshot, ctypes.byref(entry))
    finally:
        kernel32.CloseHandle(snapshot)
    return table


def health_line() -> str:
    rss_mb = handles = "?"
    if sys.platform == "win32":
        import ctypes
        from ctypes import wintypes

        class Counters(ctypes.Structure):
            _fields_ = [
                ("cb", wintypes.DWORD),
                ("PageFaultCount", wintypes.DWORD),
                ("PeakWorkingSetSize", ctypes.c_size_t),
                ("WorkingSetSize", ctypes.c_size_t),
                ("QuotaPeakPagedPoolUsage", ctypes.c_size_t),
                ("QuotaPagedPoolUsage", ctypes.c_size_t),
                ("QuotaPeakNonPagedPoolUsage", ctypes.c_size_t),
                ("QuotaNonPagedPoolUsage", ctypes.c_size_t),
                ("PagefileUsage", ctypes.c_size_t),
                ("PeakPagefileUsage", ctypes.c_size_t),
            ]

        kernel32 = ctypes.WinDLL("kernel32")
        psapi = ctypes.WinDLL("psapi")
        kernel32.GetCurrentProcess.restype = wintypes.HANDLE
        kernel32.GetProcessHandleCount.argtypes = [wintypes.HANDLE, ctypes.POINTER(wintypes.DWORD)]
        psapi.GetProcessMemoryInfo.argtypes = [wintypes.HANDLE, ctypes.POINTER(Counters), wintypes.DWORD]
        process = kernel32.GetCurrentProcess()
        counters = Counters()
        counters.cb = ctypes.sizeof(Counters)
        if psapi.GetProcessMemoryInfo(process, ctypes.byref(counters), counters.cb):
            rss_mb = round(counters.WorkingSetSize / 1_048_576)
        count = wintypes.DWORD()
        if kernel32.GetProcessHandleCount(process, ctypes.byref(count)):
            handles = count.value
    return f"health rss_mb={rss_mb} handles={handles} threads={threading.active_count()}"


class Lifecycle:
    """Owns run.json for one tray run: begin, heartbeat, then finish."""

    def __init__(
        self,
        path: Path,
        *,
        pid: Optional[int] = None,
        clock: Callable[[], float] = time.time,
        log: Callable[[str], None] = lambda line: print(line, flush=True),
        boot: Callable[[], Optional[float]] = boot_time,
        parents: Callable[[int], str] = parent_chain,
        crash_folders: Callable[[], List[Path]] = wer_folders,
        health: Callable[[], str] = health_line,
    ) -> None:
        self._path = path
        self._pid = os.getpid() if pid is None else pid
        self._clock = clock
        self._log = log
        self._boot = boot
        self._parents = parents
        self._crash_folders = crash_folders
        self._health = health
        self._run: Optional[Run] = None
        self._stop = threading.Event()
        self._thread: Optional[threading.Thread] = None

    @property
    def run(self) -> Optional[Run]:
        return self._run

    def begin(self) -> None:
        previous = read_run(self._path)
        now = self._clock()
        self._run = Run(self._pid, now, now, self._parents(self._pid))
        self._log(f"run_start parents={self._run.parents or '?'}")
        if previous is not None and not previous.clean and previous.pid != self._pid:
            reports = count_crash_reports(self._crash_folders(), previous.started)
            self._log(unclean_exit_line(previous, boot_time=self._boot(), crash_reports=reports))
        write_run(self._path, self._run)

    def beat(self) -> None:
        if self._run is None:
            return
        self._run = replace(self._run, alive=self._clock())
        write_run(self._path, self._run)

    def start_heartbeat(self, interval: float = HEARTBEAT_SECONDS) -> None:
        def loop() -> None:
            beats = 0
            while not self._stop.wait(interval):
                try:
                    self.beat()
                    beats += 1
                    if beats % HEALTH_EVERY_BEATS == 0:
                        self._log(self._health())
                except Exception as exc:
                    self._log(f"lifecycle_error {type(exc).__name__}")

        self._thread = threading.Thread(target=loop, name="lifecycle", daemon=True)
        self._thread.start()

    def finish(self) -> None:
        self._stop.set()
        if self._thread is not None:
            self._thread.join(timeout=2)
        if self._run is None:
            return
        self._run = replace(self._run, alive=self._clock(), clean=True)
        write_run(self._path, self._run)
