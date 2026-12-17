"""Press the Passport's buttons over its USB cable and print the state it reports.

    python checks/drive_passport.py COM11 ok down down ok wait:5 down

Steps: up, down, ok (press and release), up+ / up- (press or release only), wait:SECONDS,
state (ask for the state now). Each state line the Passport prints is shown with the time.
Needs pyserial and the firmware's USB test console.
"""
import sys
import time

import serial

KEYS = {"up": "uU", "down": "dD", "ok": "oO", "up+": "u", "up-": "U", "state": "s"}


def main(port, steps):
    # Opening a port raises DTR and RTS by default, which resets an ESP32-C3 on its USB port.
    link = serial.Serial(None, 115200, timeout=0.05)
    link.port = port
    link.dtr = False
    link.rts = False
    link.open()
    start = time.monotonic()
    pending = b""

    def pump(seconds):
        nonlocal pending
        end = time.monotonic() + seconds
        while time.monotonic() < end:
            pending += link.read(512)
            *lines, pending = pending.split(b"\n")
            for line in lines:
                text = line.decode("utf-8", "replace").strip()
                if text.startswith("state "):
                    print(f"{time.monotonic() - start:6.1f}s {text[6:]}", flush=True)

    link.write(b"s")
    pump(0.5)
    for step in steps:
        if step.startswith("wait:"):
            pump(float(step[5:]))
            continue
        print(f"{time.monotonic() - start:6.1f}s > {step}", flush=True)
        for key in KEYS[step]:
            link.write(key.encode())
            pump(0.15)
        pump(0.6)


if __name__ == "__main__":
    main(sys.argv[1], sys.argv[2:])
