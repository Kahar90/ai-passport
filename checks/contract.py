"""Run the same lane checks in a clone or the merged tree."""
from pathlib import Path
import os
import shutil
import subprocess
import sys
import tempfile

root = Path(__file__).resolve().parents[1]
os.chdir(root)
for task in sys.argv[1:] or ["radio", "handset", "bridge"]:
    if task == "bridge":
        subprocess.run([sys.executable, "-m", "bridge", "--help"], check=True)
        subprocess.run([sys.executable, "-m", "unittest", "discover", "-s", "bridge/tests"], check=True)
        continue
    assert task in {"radio", "handset"}
    src = Path("firmware/main")
    assert (src / ("radio.c" if task == "radio" else "device.c")).is_file(), f"Missing {task} implementation"
    test = Path(f"checks/{task}_test.c")
    assert test.is_file(), f"Missing {test}"
    zig = Path.home() / "esp-min/host/ziglang/zig.exe"
    cc = [str(zig), "cc"] if zig.exists() else [os.getenv("CC", "cc")]
    with tempfile.TemporaryDirectory() as tmp:
        exe = Path(tmp) / "check.exe"
        subprocess.run(cc + ["-std=c11", "-Wall", "-Wextra", "-Werror", "-I", str(src),
                              str(test), "-o", str(exe)], check=True)
        subprocess.run([str(exe)], check=True)
