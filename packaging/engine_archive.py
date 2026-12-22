"""Pack the Minutes program files that Passport.exe carries into one archive.

Usage: python packaging/engine_archive.py <Minutes folder> <engine.zip>
"""

from __future__ import annotations

import getpass
import hashlib
import sys
import zipfile
from fnmatch import fnmatch
from pathlib import Path
from typing import List

REQUIRED = ("minutes.exe", "transcribe.dll", "ggml.dll", "ggml-base.dll", "LICENSE.txt")
PATTERNS = REQUIRED + ("ggml-*.dll", "msvcp140*.dll", "vcruntime140*.dll", "resources/*")
VERSION_NAME = "engine.version"
# From Python 3.14 on. It unpacks more than four times as fast as LZMA and is 2 MB bigger.
KIND = getattr(zipfile, "ZIP_ZSTANDARD", zipfile.ZIP_LZMA)
LEVEL = 19 if KIND != zipfile.ZIP_LZMA else None


def engine_files(folder: Path) -> List[str]:
    names = sorted(
        path.relative_to(folder).as_posix() for path in folder.rglob("*") if path.is_file()
    )
    chosen = [name for name in names if any(fnmatch(name, pattern) for pattern in PATTERNS)]
    found = {name.lower() for name in chosen}
    missing = [name for name in REQUIRED if name.lower() not in found]
    if missing:
        raise SystemExit("Not a Minutes folder, missing: %s" % ", ".join(missing))
    return chosen


def pack(folder: Path, archive: Path, user: str) -> str:
    digest = hashlib.sha256()
    needle = ("\\users\\%s\\" % user).lower().encode()
    archive.parent.mkdir(parents=True, exist_ok=True)
    with zipfile.ZipFile(archive, "w", KIND, compresslevel=LEVEL) as bundle:
        for name in engine_files(folder):
            data = (folder / name).read_bytes()
            if needle in data.lower().replace(b"/", b"\\"):
                raise SystemExit("%s contains a path from this computer's user folder" % name)
            digest.update(name.encode() + b"\0" + hashlib.sha256(data).digest())
            bundle.writestr(zipfile.ZipInfo(name), data, KIND, LEVEL)
        version = digest.hexdigest()
        bundle.writestr(VERSION_NAME, version)
    return version


if __name__ == "__main__":
    source, target = Path(sys.argv[1]), Path(sys.argv[2])
    print("engine", pack(source, target, getpass.getuser())[:12], target.stat().st_size, "bytes")
