"""Render the real handset screens on this PC: python checks/render_screens.py OUT_DIR

Compiles firmware/main/device.c with LVGL and a fake radio, presses the buttons, checks which
screen each press reaches and writes one PNG per screen plus sheet.png. It also refreshes the
screens the setup window shows, in assets/screens.
"""
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
import os
import shutil
import subprocess
import sys

from PIL import Image

root = Path(__file__).resolve().parents[1]
out = Path(sys.argv[1]).resolve()
work = root / "build" / "render"
include = work / "include"
lvgl = root / "firmware" / "managed_components" / "lvgl__lvgl"
zig = Path.home() / "esp-min/host/ziglang/zig.exe"
cc = [str(zig), "cc"] if zig.exists() else [os.getenv("CC", "cc")]

shutil.rmtree(include, ignore_errors=True)
for name in ("driver/gpio.h", "driver/usb_serial_jtag.h", "driver/usb_serial_jtag_vfs.h", "esp_err.h", "esp_log.h", "esp_sleep.h", "esp_system.h", "esp_timer.h",
             "freertos/FreeRTOS.h", "freertos/queue.h", "freertos/semphr.h", "freertos/task.h",
             "nvs.h", "nvs_flash.h", "opus.h", "bsp_audio.h", "bsp_battery.h", "bsp_button.h",
             "bsp_display.h", "bsp_i2c.h", "bsp_pins.h"):
    path = include / name
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text('#include "stubs.h"\n')
fonts = "".join(f"#define LV_FONT_MONTSERRAT_{n} 1\n" for n in (14, 16, 20, 28, 40, 48))
conf = ("#pragma once\n#define LV_COLOR_DEPTH 16\n#define LV_USE_STDLIB_MALLOC LV_STDLIB_CLIB\n"
        "#define LV_USE_DRAW_SW_ASM LV_DRAW_SW_ASM_NONE\n" + fonts)
(include / "lv_conf.h").write_text(conf)

flags = ["-std=gnu11", "-O1", "-DLV_CONF_INCLUDE_SIMPLE", "-fno-sanitize=undefined",
         "-I", str(include), "-I", str(root / "checks" / "render"), "-I", str(lvgl),
         "-I", str(root / "firmware" / "main")]
objects = work / "obj"
objects.mkdir(parents=True, exist_ok=True)


def compile_one(source):
    obj = objects / ("_".join(source.relative_to(lvgl).parts) + ".o")
    if not obj.exists():
        subprocess.run(cc + flags + ["-w", "-c", str(source), "-o", str(obj)], check=True)
    return obj


sources = sorted((lvgl / "src").rglob("*.c"))
with ThreadPoolExecutor(os.cpu_count()) as pool:
    built = list(pool.map(compile_one, sources))
response = work / "objects.rsp"
response.write_text("\n".join(f'"{o.as_posix()}"' for o in built))
driver_source = (root / "checks/render/render.c").read_text()
driver_include = '#include "../../firmware/main/device.c"'
assert driver_source.count(driver_include) == 1
driver_source = driver_source.replace(driver_include, '#include "device.c"', 1)
marker = "    step(HS_RESULT_SENT_MS + 20);\n    EXPECT(shown() == HS_SCREEN_READY);\n"
assert driver_source.count(marker) == 1
answered_block = (
    "    g_result = (radio_result_t){RADIO_RESULT_ANSWERED, 18, 15};\n"
    "    step(1000);\n"
    "    EXPECT(shown() == HS_SCREEN_ANSWERED);\n"
    '    EXPECT(strstr(lv_label_get_text(s_main[HS_SCREEN_ANSWERED].label), "Answer on screen") != NULL);\n'
    '    shot("27-answered");\n'
    "    step(HS_RESULT_SENT_MS + 20);\n"
    "    EXPECT(shown() == HS_SCREEN_READY);\n"
)
task_shots = (
    ("RADIO_RESULT_TASK_WORKING", "0", "HS_SCREEN_TASK_WORKING", "65000", "28-task-working"),
    ("RADIO_RESULT_TASK_WAITING", "0", "HS_SCREEN_TASK_WAITING", "1000", "29-task-waiting"),
    ("RADIO_RESULT_TASK_ENDED", "RADIO_TASK_DONE", "HS_SCREEN_TASK_DONE", "1000", "30-task-done"),
    ("RADIO_RESULT_TASK_ENDED", "RADIO_TASK_PARTIAL", "HS_SCREEN_TASK_DONE", "1000", "31-task-partial"),
    ("RADIO_RESULT_TASK_ENDED", "RADIO_TASK_STOPPED", "HS_SCREEN_TASK_STOPPED", "1000", "32-task-stopped"),
    ("RADIO_RESULT_TASK_ENDED", "RADIO_TASK_FAILED", "HS_SCREEN_TASK_FAILED", "1000", "33-task-failed"),
)
task_block = "".join(
    f"    g_result = (radio_result_t){{{kind}, {value}, {16 + i}}};\n"
    f"    step({wait});\n"
    f"    EXPECT(shown() == {screen});\n"
    f'    shot("{name}");\n'
    for i, (kind, value, screen, wait, name) in enumerate(task_shots)
) + (
    "    step(HS_RESULT_TASK_ENDED_MS + 20);\n"
    "    EXPECT(shown() == HS_SCREEN_READY);\n"
)
driver_source = driver_source.replace(marker, marker + answered_block + task_block, 1)
driver = work / "render_driver.c"
driver.write_text(driver_source)
exe = work / "render.exe"
subprocess.run(cc + flags + ["-Wall", "-Wno-unused-function", str(driver),
                             f"@{response}", "-o", str(exe)], check=True)

out.mkdir(parents=True, exist_ok=True)
for old in out.glob("*.png"):
    old.unlink()
subprocess.run([str(exe), str(out)], check=True)
shots = []
for ppm in sorted(out.glob("*.ppm")):
    image = Image.open(ppm).convert("RGB")
    image.save(ppm.with_suffix(".png"))
    ppm.unlink()
    shots.append(image)
columns = 5
rows = -(-len(shots) // columns)
sheet = Image.new("RGB", (columns * 256 + 16, rows * 336 + 16), (70, 70, 70))
for i, image in enumerate(shots):
    sheet.paste(image, (16 + i % columns * 256, 16 + i // columns * 336))
sheet.save(out / "sheet.png")
assets = root / "assets" / "screens"
assets.mkdir(parents=True, exist_ok=True)
for shot, name in (("01-ready-hold", "ready"), ("09-menu-pair", "menu-pair")):
    shutil.copyfile(out / f"{shot}.png", assets / f"{name}.png")
print(f"{len(shots)} screens in {out}")
