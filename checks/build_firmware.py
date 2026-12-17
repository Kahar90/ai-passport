"""Build the ESP32-C3 firmware with the local ESP-IDF and fail on any error or warning in main/.

--allow-missing-radio accepts link errors that are only undefined radio_* symbols, for a lane
that builds against firmware/main/radio.h before the radio implementation lands.
"""
from pathlib import Path
import os
import re
import shutil
import subprocess
import sys

root = Path(__file__).resolve().parents[1]
fw = root / "firmware"
esp = Path.home() / "esp-min"
tools = esp / "tools" / "tools"
shared_components = Path.home() / ".t3/projects/ai-passport/firmware/managed_components"

if not (fw / "managed_components").exists() and shared_components.exists():
    shutil.copytree(shared_components, fw / "managed_components")

# idf.py reads sdkconfig.defaults only when sdkconfig is absent, so a stale generated
# sdkconfig silently keeps old values (it once kept one bond and no Calm fonts).
sdkconfig = fw / "sdkconfig"
if sdkconfig.exists() and sdkconfig.stat().st_mtime < (fw / "sdkconfig.defaults").stat().st_mtime:
    sdkconfig.unlink()

env = {k: v for k, v in os.environ.items() if k != "MSYSTEM"}
env["IDF_PATH"] = str(esp / "idf")
env["IDF_TOOLS_PATH"] = str(esp / "tools")
env["IDF_PYTHON_ENV_PATH"] = str(esp / "venv")
env["ESP_ROM_ELF_DIR"] = str(next((tools / "esp-rom-elfs").glob("*"))) + os.sep
gcc_bin = next((tools / "riscv32-esp-elf").glob("*/riscv32-esp-elf/bin"))
ninja_dir = next((tools / "ninja").glob("*"))
env["PATH"] = os.pathsep.join([str(gcc_bin), str(ninja_dir), str(esp / "venv" / "Scripts"), env["PATH"]])

result = subprocess.run(
    [str(esp / "venv" / "Scripts" / "python.exe"), str(esp / "idf" / "tools" / "idf.py"), "build"],
    cwd=fw, env=env, capture_output=True, text=True, encoding="utf-8", errors="replace",
)
log = result.stdout + result.stderr
main_issues = [line for line in log.splitlines()
               if re.search(r"[/\\]main[/\\][\w.]+:\d+:\d+: (warning|error):", line)]
for line in main_issues:
    print(line)

size = re.search(r"FoloToy-AI-Passport.bin binary size (0x[0-9a-f]+) bytes", log)
if result.returncode == 0 and size:
    print(f"firmware build ok, app {int(size.group(1), 16)} bytes")
    if main_issues:
        sys.exit(1)
    if "--flash" in sys.argv:
        port = sys.argv[sys.argv.index("--flash") + 1]
        flashed = subprocess.run(
            [str(esp / "venv" / "Scripts" / "python.exe"), str(esp / "idf" / "tools" / "idf.py"),
             "-p", port, "flash"],
            cwd=fw, env=env, capture_output=True, text=True, encoding="utf-8", errors="replace",
        )
        print("\n".join((flashed.stdout + flashed.stderr).splitlines()[-8:]))
        sys.exit(flashed.returncode)
    sys.exit(0)

undefined = set(re.findall(r"undefined reference to `([^']+)'", log))
if "--allow-missing-radio" in sys.argv and undefined and not main_issues \
        and all(name.startswith("radio_") for name in undefined):
    print(f"firmware compiled; link waits for radio: {', '.join(sorted(undefined))}")
    sys.exit(0)

print("\n".join(log.splitlines()[-40:]))
sys.exit(1)
