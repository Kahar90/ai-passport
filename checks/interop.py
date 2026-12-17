"""Exercise both directions with the real C transmitter and Python receiver."""
import os
from pathlib import Path
import subprocess
import sys
import tempfile

root = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(root))
from bridge.protocol import TYPE_DONE, TYPE_RESEND, encode_packet
from bridge.session import Receiver


class Probe:
    def __init__(self):
        self.keys = []
        self.audio = []
        self.requests = []

    def press(self):
        self.keys.append("down")

    def release(self):
        self.keys.append("up")

    def write(self, data):
        self.audio.append(data)

    def flush(self):
        self.keys.append("flush")

    def send(self, packet):
        self.requests.append(packet)


def check(exe):
    probe = Probe()
    receiver = Receiver(probe, probe)
    with subprocess.Popen([exe], stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True) as device:
        try:
            frames = [bytes.fromhex(device.stdout.readline()) for _ in range(13)]
            assert frames[0] == frames[1] == bytes.fromhex("01341200000000")
            for i, frame in enumerate(frames):
                if i not in (2, 6, 11):
                    receiver.feed(frame, i * 0.06)
            assert probe.keys == ["down"]
            repaired = set()
            for request in probe.requests:
                if request.type == TYPE_RESEND:
                    if request.sequence in repaired:
                        continue
                    repaired.add(request.sequence)
                else:
                    assert request.type == TYPE_DONE and request.sequence == 10
                device.stdin.write(encode_packet(request).hex() + "\n")
                device.stdin.flush()
                if request.type == TYPE_RESEND:
                    frame = bytes.fromhex(device.stdout.readline())
                    assert frame == frames[request.sequence + 2]
                    receiver.feed(frame, 0.82)
            assert device.wait(timeout=3) == 0
            receiver.feed(frames[-1], 0.9)
            assert repaired == {0, 4, 9}
            assert probe.audio == [bytes([i]) for i in range(10)]
            assert probe.keys == ["down", "flush", "up"]
            assert sum(p.type == TYPE_DONE for p in probe.requests) == 2
        finally:
            if device.poll() is None:
                device.kill()
    print("C to Python round trip passed. Repaired first, middle and last frames. Released once.")


if __name__ == "__main__":
    os.chdir(root)
    with tempfile.TemporaryDirectory() as tmp:
        zig = Path.home() / "esp-min/host/ziglang/zig.exe"
        cc = [str(zig), "cc"] if zig.exists() else [os.getenv("CC", "cc")]
        exe = Path(tmp) / "radio.exe"
        subprocess.run(cc + ["-std=c11", "-Ifirmware/main", "checks/interop.c",
                              "firmware/main/radio_core.c", "-o", str(exe)], check=True)
        check(exe)
