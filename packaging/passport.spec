# -*- mode: python ; coding: utf-8 -*-
import re
import time
from pathlib import Path

from PyInstaller.utils.hooks import collect_submodules

ROOT = Path(SPECPATH).resolve().parent

BASE_HIDDEN_IMPORTS = [
    "av",
    "av.audio",
    "av.audio.codeccontext",
    "av.audio.fifo",
    "av.audio.frame",
    "av.audio.resampler",
    "av.audio.stream",
    "av.codec",
    "av.codec.codec",
    "av.codec.context",
    "av.container",
    "av.format",
    "av.frame",
    "av.packet",
    "bleak",
    "bleak.backends.winrt",
    "bleak.backends.winrt.advertisement",
    "bleak.backends.winrt.client",
    "bleak.backends.winrt.scanner",
    "winrt",
    "winrt.windows.devices.bluetooth",
    "winrt.windows.devices.bluetooth.advertisement",
    "winrt.windows.devices.bluetooth.genericattributeprofile",
    "winrt.windows.devices.enumeration",
    "winrt.windows.foundation",
    "winrt.windows.foundation.collections",
    "winrt.windows.storage.streams",
    "sounddevice",
    "pystray",
    "pystray._win32",
    "PIL",
    "PIL.Image",
    "PIL.ImageDraw",
    "PIL.ImageEnhance",
    "PIL.ImageGrab",
    "PIL.ImageTk",
    "bridge.ask_panel",
    "bridge.snip",
    "bridge.scope",
    "bridge.hermes_command",
]


def _submodules(package):
    try:
        return collect_submodules(package)
    except Exception:
        return []


hiddenimports = sorted(
    set(
        BASE_HIDDEN_IMPORTS
        + [m for m in _submodules("bridge") if not m.startswith("bridge.tests")]
        + _submodules("av")
        + _submodules("bleak")
        + _submodules("winrt")
        + _submodules("sounddevice")
        + _submodules("pystray")
    )
)

# build.ps1 packs the speech engine here. Without it, Passport uses an installed Minutes.
ENGINE = ROOT / "build" / "engine.zip"

a = Analysis(
    [str(ROOT / "passport.py")],
    pathex=[str(ROOT)],
    binaries=[],
    datas=[
        (str(ROOT / "assets" / "screens"), "assets/screens"),
        (str(ROOT / "bridge" / "drawing"), "bridge/drawing"),
        (
            str(ROOT / "integrations" / "hermes-desktop" / "plugin.js"),
            "integrations/hermes-desktop",
        ),
    ]
    + ([(str(ENGINE), ".")] if ENGINE.is_file() else []),
    hiddenimports=hiddenimports,
    hookspath=[],
    hooksconfig={},
    runtime_hooks=[],
    excludes=[],
    noarchive=False,
)
# These hooks of PyInstaller run before Passport and take 50 ms. They serve multiprocessing,
# pkgutil and reading source code, which Passport doesn't use.
SLOW_HOOKS = ("pyi_rth_multiprocessing", "pyi_rth_pkgutil", "pyi_rth_inspect")
a.scripts = [script for script in a.scripts if script[0] not in SLOW_HOOKS]
pyz = PYZ(a.pure)

# The download carries a second, small exe. It is the one that setup installs: it runs from
# the folder beside it, which bridge/install.py fills once, so that it unpacks nothing.
version = re.search(r'__version__ = "(.+?)"', (ROOT / "bridge" / "__init__.py").read_text("utf-8"))[1]
build = f"app-{version}-{int(time.time()):x}"
options = dict(
    debug=False,
    bootloader_ignore_signals=False,
    strip=False,
    upx=False,
    console=False,
    disable_windowed_traceback=False,
    argv_emulation=False,
    target_arch=None,
    codesign_identity=None,
    entitlements_file=None,
)
installed = EXE(
    pyz, a.scripts, [],
    name="PassportInstalled",
    exclude_binaries=True,
    contents_directory=build,
    **options,
)
exe = EXE(
    pyz,
    a.scripts,
    a.binaries,
    a.datas + [(f"installed/{build}/Passport.exe", installed.name, "DATA")],
    [],
    name="Passport",
    runtime_tmpdir=None,
    **options,
)
