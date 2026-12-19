"""Passport fence: a sys.audit hook that confines a task script.

This module is loaded automatically by Python in a fenced subprocess because
its directory is placed on ``PYTHONPATH`` (``sitecustomize`` is imported by the
``site`` module at interpreter start-up). It reads its allow-lists from the
environment and installs an audit hook that denies every filesystem, process
and network operation the task script should not perform.

The environment variables are:

``PASSPORT_FENCE_WRITE_ROOTS``
    Semicolon-separated directories the script may read and write.
``PASSPORT_FENCE_READ_ROOTS``
    Semicolon-separated directories the script may read only.
``PASSPORT_FENCE_FILES``
    Semicolon-separated exact files the script may read and write. This never
    grants access to a sibling file or to a listing of the parent folder.
``PASSPORT_FENCE_READ_FILES``
    Semicolon-separated exact files the script may read only. This never grants
    write access or a listing of the parent folder.
``FENCE_ROOTS``
    Legacy alias added to the write roots when set.
"""

import glob as _glob
import os
import sys


def _split_env(name):
    raw = os.environ.get(name, "")
    return [part for part in raw.split(";") if part]


def _norm(path):
    return os.path.normcase(os.path.realpath(path))


def _norm_optional(path):
    if not isinstance(path, (str, bytes, os.PathLike)):
        return None
    try:
        return _norm(os.fspath(path))
    except (TypeError, ValueError, OSError):
        return None


def _build_roots():
    write_roots = set()
    read_roots = set()
    fence_files = set()
    fence_read_files = set()

    for path in _split_env("PASSPORT_FENCE_WRITE_ROOTS"):
        write_roots.add(_norm(path))
    for path in _split_env("PASSPORT_FENCE_READ_ROOTS"):
        read_roots.add(_norm(path))
    for path in _split_env("PASSPORT_FENCE_FILES"):
        fence_files.add(_norm(path))
    for path in _split_env("PASSPORT_FENCE_READ_FILES"):
        fence_read_files.add(_norm(path))
    for path in _split_env("FENCE_ROOTS"):
        write_roots.add(_norm(path))

    # The interpreter's own directories must stay readable so imports work.
    for path in (sys.prefix, sys.base_prefix):
        if path:
            read_roots.add(_norm(path))

    # Temp directories are readable and writable so Python, Pillow and
    # openpyxl can create their scratch files.
    for name in ("TEMP", "TMP"):
        value = os.environ.get(name)
        if value:
            read_roots.add(_norm(value))
            write_roots.add(_norm(value))

    windir = os.environ.get("WINDIR")
    if windir:
        read_roots.add(_norm(windir))
    localappdata = os.environ.get("LOCALAPPDATA")
    if localappdata:
        fonts = os.path.join(localappdata, "Microsoft", "Windows", "Fonts")
        read_roots.add(_norm(fonts))

    return write_roots, read_roots, fence_files, fence_read_files


_WRITE_ROOTS, _READ_ROOTS, _FENCE_FILES, _FENCE_READ_FILES = _build_roots()


def _inside(path, roots):
    if path is None:
        return False
    for root in roots:
        if path == root:
            return True
        prefix = root if root.endswith(os.sep) else root + os.sep
        if path.startswith(prefix):
            return True
    return False


def _resolve(path):
    """Resolve a path the way the script would see it, relative to cwd."""
    if isinstance(path, int):
        return None
    if not isinstance(path, (str, bytes, os.PathLike)):
        return None
    try:
        raw = os.fspath(path)
    except TypeError:
        return None
    if isinstance(raw, bytes):
        try:
            raw = os.fsdecode(raw)
        except Exception:
            return None
    if not raw:
        return None
    if not os.path.isabs(raw):
        raw = os.path.join(os.getcwd(), raw)
    return _norm(raw)


def _is_write_mode(mode, flags):
    if isinstance(mode, str):
        if any(ch in mode for ch in ("w", "a", "x", "+")):
            return True
    if isinstance(flags, int):
        write_flags = (
            os.O_WRONLY
            | os.O_RDWR
            | os.O_CREAT
            | os.O_TRUNC
            | os.O_APPEND
        )
        if flags & write_flags:
            return True
    return False


def _deny(message):
    raise PermissionError("Passport fence: " + message)


def _can_read(path):
    return (
        _inside(path, _WRITE_ROOTS)
        or _inside(path, _READ_ROOTS)
        or path in _FENCE_FILES
        or path in _FENCE_READ_FILES
    )


def _can_write(path):
    return _inside(path, _WRITE_ROOTS) or path in _FENCE_FILES


def _check_open(args):
    if not args:
        return
    path = _resolve(args[0])
    if path is None:
        return
    mode = args[1] if len(args) > 1 else "r"
    flags = args[2] if len(args) > 2 else 0
    if _is_write_mode(mode, flags):
        if not _can_write(path):
            _deny("write to %s is not allowed" % path)
    else:
        if not _can_read(path):
            _deny("read of %s is not allowed" % path)


def _check_listing(args):
    if not args:
        return
    path = _resolve(args[0])
    if path is None:
        return
    if not (_inside(path, _WRITE_ROOTS) or _inside(path, _READ_ROOTS)):
        _deny("listing %s is not allowed" % path)


def _check_glob(args):
    if not args:
        return
    pattern = args[0]
    if not isinstance(pattern, (str, bytes, os.PathLike)):
        return
    try:
        raw = os.fspath(pattern)
    except TypeError:
        return
    if isinstance(raw, bytes):
        try:
            raw = os.fsdecode(raw)
        except Exception:
            return
    if not raw:
        return
    if not os.path.isabs(raw):
        raw = os.path.join(os.getcwd(), raw)
    directory = os.path.dirname(raw) or os.getcwd()
    resolved = _norm(directory)
    if not (_inside(resolved, _WRITE_ROOTS) or _inside(resolved, _READ_ROOTS)):
        _deny("glob in %s is not allowed" % resolved)


def _check_remove(args):
    if not args:
        return
    path = _resolve(args[0])
    if path is None:
        return
    if not (_inside(path, _WRITE_ROOTS) or path in _FENCE_FILES):
        _deny("removing %s is not allowed" % path)


def _check_mkdir(args):
    if not args:
        return
    path = _resolve(args[0])
    if path is None:
        return
    if not _inside(path, _WRITE_ROOTS):
        _deny("creating %s is not allowed" % path)


def _check_transfer(args):
    if len(args) < 2:
        return
    src = _resolve(args[0])
    dst = _resolve(args[1])
    if src is not None and not _can_read(src):
        _deny("reading %s is not allowed" % src)
    if dst is not None and not _can_write(dst):
        _deny("writing %s is not allowed" % dst)


def _always_deny(what):
    def _check(args):
        _deny("%s is not allowed in a task script" % what)

    return _check


_OPEN_EVENTS = ("open",)
_LISTING_EVENTS = ("os.listdir", "os.scandir")
_GLOB_EVENTS = ("glob.glob",)
_REMOVE_EVENTS = ("os.remove", "os.unlink", "os.rmdir")
_MKDIR_EVENTS = ("os.mkdir", "os.makedirs")
_TRANSFER_EVENTS = ("os.rename", "os.replace", "shutil.copyfile", "shutil.copytree")
_FORBIDDEN_EVENTS = {
    "subprocess.Popen": "subprocess.Popen",
    "os.system": "os.system",
    "os.startfile": "os.startfile",
    "os.spawn": "os.spawn",
    "os.posix_spawn": "os.spawn",
    "os.exec": "os.exec",
    "socket.connect": "socket.connect",
}


def _hook(event, args):
    if event in _OPEN_EVENTS:
        _check_open(args)
    elif event in _LISTING_EVENTS:
        _check_listing(args)
    elif event in _GLOB_EVENTS:
        _check_glob(args)
    elif event in _REMOVE_EVENTS:
        _check_remove(args)
    elif event in _MKDIR_EVENTS:
        _check_mkdir(args)
    elif event in _TRANSFER_EVENTS:
        _check_transfer(args)
    elif event in _FORBIDDEN_EVENTS:
        _deny("%s is not allowed in a task script" % _FORBIDDEN_EVENTS[event])


sys.addaudithook(_hook)
