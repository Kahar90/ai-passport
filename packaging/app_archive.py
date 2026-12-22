"""Pack the app that the downloaded Passport.exe carries. bridge/download.py unpacks it."""

from __future__ import annotations

import sys
import zipfile
from pathlib import Path
from typing import Iterable, Tuple

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from bridge import download, install  # noqa: E402

# From Python 3.14 on. It unpacks several times as fast, and the download is smaller.
KIND = getattr(zipfile, "ZIP_ZSTANDARD", zipfile.ZIP_DEFLATED)
LEVEL = 12 if KIND != zipfile.ZIP_DEFLATED else 9
# Tcl's time zones, over 600 small files. Passport takes the time from Python.
UNUSED = ("_tcl_data/tzdata/",)


def pack(exe: Path, files: Iterable[Tuple[str, str]], folder: str, archive: Path) -> None:
    """``files`` are (name in the app's folder, where it is now)."""

    checks = {}
    archive.parent.mkdir(parents=True, exist_ok=True)
    with zipfile.ZipFile(archive, "w", KIND, compresslevel=LEVEL) as bundle:
        for name, source in sorted(files):
            name = name.replace("\\", "/")
            if name.startswith(UNUSED):
                continue
            data = Path(source).read_bytes()
            checks[name] = install.check_of(data)
            bundle.writestr(zipfile.ZipInfo(download.FOLDER + name), data, KIND, LEVEL)
        data = exe.read_bytes()
        bundle.writestr(zipfile.ZipInfo(install.EXE_NAME), data, KIND, LEVEL)
        listing = install.write_listing(folder, install.check_of(data), checks)
        bundle.writestr(zipfile.ZipInfo(install.LIST_NAME), listing, KIND, LEVEL)
    with zipfile.ZipFile(archive) as bundle:  # what users get has to open
        build = download.open_build(bundle)
        for name in (install.EXE_NAME, *build.files):
            build.read(name)
