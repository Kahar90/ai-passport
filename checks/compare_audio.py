"""Compare synthetic dictation before and after VB-CABLE without touching the keyboard."""
from pathlib import Path
import json
import os
import re
import subprocess
import sys
import tempfile
import wave

import av
import numpy as np
import sounddevice as sd

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from bridge.audio import create_opus_decoder, write_wav


def speech(path):
    env = dict(os.environ, PASSPORT_FIXTURE=str(path))
    subprocess.run(["powershell.exe", "-NoProfile", "-Command", """
        $ErrorActionPreference='Stop'
        Add-Type -AssemblyName System.Speech
        $voice = New-Object System.Speech.Synthesis.SpeechSynthesizer
        $fmt = New-Object System.Speech.AudioFormat.SpeechAudioFormatInfo(16000,
            [System.Speech.AudioFormat.AudioBitsPerSample]::Sixteen,
            [System.Speech.AudioFormat.AudioChannel]::Mono)
        $voice.SetOutputToWaveFile($env:PASSPORT_FIXTURE,$fmt)
        $voice.Speak("Please move the meeting to Friday at ten. Leave the draft open for review.")
        $voice.Dispose()
    """], check=True, env=env)
    with wave.open(str(path)) as f:
        return np.frombuffer(f.readframes(f.getnframes()), dtype="<i2")


def through_opus(samples):
    enc = av.CodecContext.create("libopus", "w")
    enc.sample_rate = 16000
    enc.layout = "mono"
    enc.format = "s16"
    enc.bit_rate = 16000
    enc.options = {"frame_duration": "60", "vbr": "off", "application": "voip"}
    enc.open()
    decoder = create_opus_decoder()
    data = bytearray()
    padded = np.pad(samples, (0, -len(samples) % 960))
    for block in padded.reshape(-1, 960):
        frame = av.AudioFrame.from_ndarray(block.reshape(1, -1), format="s16", layout="mono")
        frame.sample_rate = 16000
        for packet in enc.encode(frame):
            assert packet.size == 120
            data.extend(decoder.decode(bytes(packet)))
    for packet in enc.encode(None):
        data.extend(decoder.decode(bytes(packet)))
    return np.frombuffer(data, dtype="<i2")


def endpoint(name):
    matches = [i for i, dev in enumerate(sd.query_devices())
               if dev["name"].startswith(name + " (VB-Audio")
               and sd.query_hostapis()[dev["hostapi"]]["name"] == "MME"]
    if len(matches) != 1:
        raise RuntimeError(f"Expected one MME {name} device, found {len(matches)}")
    return matches[0]


def compare(directory):
    path = directory / "sample.wav"
    x = through_opus(speech(path))
    padded = np.pad(x, (8000, 16000))
    pair = endpoint("CABLE Output"), endpoint("CABLE Input")
    recorded = sd.playrec(padded, samplerate=16000, channels=1, dtype="int16",
                          device=pair, blocking=True)
    if sd.get_status():
        raise RuntimeError(str(sd.get_status()))
    minutes = os.environ.get("MINUTES_EXE") or Path(os.environ["LOCALAPPDATA"]) / "Minutes/minutes.exe"
    expected = "please move the meeting to friday at ten leave the draft open for review"
    for name, audio in (("direct", padded), ("cable", recorded)):
        write_wav(str(path), audio.tobytes())
        result = subprocess.run([minutes, "--transcribe-file", path, "--json"],
                                capture_output=True, timeout=120, check=True)
        transcript = json.loads(result.stdout)["text"].lower()
        words = " ".join(re.findall("[a-z0-9]+", re.sub(r"\b10\b", "ten", transcript)))
        if words != expected:
            raise AssertionError(f"{name} transcript did not match the test sentence")
        print(name, "matched synthetic sentence")


if __name__ == "__main__":
    with tempfile.TemporaryDirectory() as tmp:
        compare(Path(tmp))
