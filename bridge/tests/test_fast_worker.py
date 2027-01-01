import json
import os
import struct
import subprocess
import sys
import tempfile
import time
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))

from bridge.worker import (
    TranscriptWorker,
    WorkerCancelled,
    WorkerError,
    encode_frame,
    run_options,
    s16le_to_f32le,
)

WORKER_SCRIPT = r'''
import json, os, struct, sys, time

mode = sys.argv[1] if len(sys.argv) > 1 else "normal"
inp = sys.stdin.buffer
out = sys.stdout.buffer
hello_count = 0
load_count = 0
run_count = 0

def read_exact(n):
    data = bytearray()
    while len(data) < n:
        chunk = inp.read(n - len(data))
        if not chunk:
            raise EOFError
        data.extend(chunk)
    return bytes(data)

def read_frame():
    header = read_exact(4)
    jlen = struct.unpack("<I", header)[0]
    obj = json.loads(read_exact(jlen).decode("utf-8"))
    plen = struct.unpack("<I", read_exact(4))[0]
    pcm = read_exact(plen) if plen else b""
    return obj, pcm

def write_frame(obj, pcm=b""):
    raw = json.dumps(obj, separators=(",", ":")).encode("utf-8")
    out.write(struct.pack("<I", len(raw)) + raw + struct.pack("<I", len(pcm)) + pcm)
    out.flush()

def fail(message):
    write_frame({"Error": message})

while True:
    try:
        request, pcm = read_frame()
    except EOFError:
        break
    if "Hello" in request:
        hello_count += 1
        if mode == "error_hello":
            fail("no")
            continue
        if hello_count > 1:
            fail("duplicate hello")
            continue
        if request["Hello"] != {}:
            fail("bad hello")
            continue
        device_type = "Cpu" if mode == "cpu_only" else "Igpu"
        device = {"kind":"vulkan","name":"Vulkan0","description":"GPU","device_type":device_type}
        write_frame({"Hello": {"devices": [device]}})
    elif "Load" in request:
        payload = request["Load"]
        if set(payload.keys()) != {"path", "backend"}:
            fail("bad load")
            continue
        if payload["backend"] != "Auto":
            fail("bad load options")
            continue
        if not isinstance(payload["path"], str) or not os.path.isabs(payload["path"]):
            fail("bad load path")
            continue
        load_count += 1
        if load_count > 1:
            fail("duplicate load")
            continue
        if mode == "bad_arch":
            write_frame({"Loaded": {"arch": "other"}})
        elif mode == "not_gpu":
            write_frame(
                {"Loaded": {"arch": "qwen3_asr", "on_gpu": False, "backend": "Vulkan0"}}
            )
        else:
            write_frame(
                {"Loaded": {"arch": "qwen3_asr", "on_gpu": True, "backend": "Vulkan0"}}
            )
    elif "Run" in request:
        run_count += 1
        if mode == "hang_run":
            time.sleep(60)
            continue
        if mode == "exit_run":
            os._exit(3)
        payload = request["Run"]
        options = payload.get("options")
        expected_keys = {
            "task", "timestamps", "pnc", "itn", "diarize", "language",
            "target_language", "keep_special_tags", "spec_k_drafts",
            "family", "vocabulary", "prompt", "prefix",
        }
        if not isinstance(options, dict) or set(options.keys()) != expected_keys:
            fail("bad options keys")
            continue
        fixed = {
            "task": "Transcribe", "timestamps": "Auto", "pnc": "Default",
            "itn": "Default", "diarize": "Default", "language": None,
            "target_language": None, "keep_special_tags": False,
            "spec_k_drafts": -1, "family": None, "prompt": None,
            "prefix": None,
        }
        if any(options.get(k) != v for k, v in fixed.items()):
            fail("bad options values")
            continue
        vocab = options.get("vocabulary")
        if not isinstance(vocab, list):
            fail("bad vocabulary")
            continue
        first = struct.unpack_from("<f", pcm, 0)[0] if len(pcm) >= 4 else 0.0
        text = "%d|%s|%.3f" % (len(pcm), ",".join(vocab), first)
        write_frame({"Transcript": {"text": text}})
    else:
        fail("unknown")
'''


class FakeLauncher:
    def __init__(self, mode="normal", script=WORKER_SCRIPT):
        self.mode = mode
        self.script = script
        self.calls = []
        self.processes = []

    def __call__(self, argv, **kwargs):
        self.calls.append((list(argv), dict(kwargs)))
        process = subprocess.Popen(
            [sys.executable, "-u", "-c", self.script, self.mode], **kwargs
        )
        self.processes.append(process)
        return process


class FrameTests(unittest.TestCase):
    def test_encode_frame_is_little_endian_lengths_json_and_pcm(self):
        pcm = b"\x01\x02\x03\x04"
        frame = encode_frame({"Hello": {"list_devices": False}}, pcm)
        json_len = struct.unpack_from("<I", frame, 0)[0]
        json_bytes = frame[4 : 4 + json_len]
        pcm_offset = 4 + json_len
        pcm_len = struct.unpack_from("<I", frame, pcm_offset)[0]
        pcm_bytes = frame[pcm_offset + 4 :]
        self.assertEqual(json.loads(json_bytes.decode("utf-8")), {"Hello": {"list_devices": False}})
        self.assertEqual(pcm_len, 4)
        self.assertEqual(pcm_bytes, pcm)

    def test_s16_to_f32_matches_reference_for_boundaries_and_empty(self):
        self.assertEqual(s16le_to_f32le(b""), b"")
        values = [0, 1, -1, 32767, -32768, 16384, -16384, 12345]
        source = struct.pack("<" + "h" * len(values), *values)
        expected = struct.pack("<" + "f" * len(values), *(v / 32768.0 for v in values))
        self.assertEqual(s16le_to_f32le(source), expected)

    def test_s16_to_f32_rejects_odd_length(self):
        with self.assertRaises(ValueError):
            s16le_to_f32le(b"\x00\x01\x02")

    def test_run_options_rejects_bad_vocabulary(self):
        with self.assertRaises(ValueError):
            run_options(["ok", 3])
        with self.assertRaises(ValueError):
            run_options(["x"] * 1001)


class WorkerProtocolTests(unittest.TestCase):
    def make_worker(self, launcher, **kwargs):
        worker = TranscriptWorker("C:/Apps/engine.exe", popen=launcher, **kwargs)
        self.addCleanup(worker.close)
        return worker

    def test_hello_load_run_reuse_and_exact_argv(self):
        launcher = FakeLauncher("normal")
        worker = self.make_worker(launcher)
        model = os.path.abspath(os.path.join(tempfile.gettempdir(), "model 1.7b.gguf"))
        worker.ensure_loaded(model)
        # Calling ensure_loaded again must reuse the loaded process/session.
        worker.ensure_loaded(model)
        f32 = s16le_to_f32le(struct.pack("<hh", 16384, -16384))
        first = worker.transcribe(f32, vocabulary=["Alpha", "Beta"], audio_seconds=0.1)
        second = worker.transcribe(f32, vocabulary=["Alpha"], audio_seconds=0.1)
        self.assertEqual(first, "8|Alpha,Beta|0.500")
        self.assertEqual(second, "8|Alpha|0.500")
        self.assertEqual(len(launcher.calls), 1)
        argv, kwargs = launcher.calls[0]
        self.assertEqual(argv, ["C:/Apps/engine.exe"])
        self.assertIs(kwargs["shell"], False)
        self.assertIs(kwargs["stdin"], subprocess.PIPE)
        self.assertIs(kwargs["stdout"], subprocess.PIPE)
        self.assertIs(kwargs["stderr"], subprocess.DEVNULL)
        if os.name == "nt":
            self.assertEqual(kwargs["creationflags"], 0x08000000)
        self.assertEqual(worker.loaded_path, model)
        self.assertIsNone(launcher.processes[0].poll())

    def test_need_gpu_refuses_a_computer_without_one_even_when_warm(self):
        model = os.path.abspath("model.gguf")
        cpu = self.make_worker(FakeLauncher("cpu_only"))
        cpu.ensure_loaded(model)
        with self.assertRaisesRegex(WorkerError, "no graphics card"):
            cpu.ensure_loaded(model, need_gpu=True)

    def test_load_requires_absolute_path(self):
        launcher = FakeLauncher("normal")
        worker = self.make_worker(launcher)
        with self.assertRaises(WorkerError):
            worker.ensure_loaded("relative/model.gguf")
        self.assertEqual(launcher.calls, [])

    def test_bad_arch_and_error_response_fail(self):
        for mode in ("bad_arch", "not_gpu", "error_hello"):
            with self.subTest(mode=mode):
                launcher = FakeLauncher(mode)
                worker = self.make_worker(launcher)
                with self.assertRaises(WorkerError):
                    worker.ensure_loaded(os.path.abspath("model.gguf"), need_gpu=True)

    def test_hung_run_times_out_and_kills_process(self):
        launcher = FakeLauncher("hang_run")
        worker = self.make_worker(
            launcher,
            hello_timeout=1.0,
            load_timeout=1.0,
            run_base_timeout=0.1,
            run_max_timeout=0.5,
        )
        worker.ensure_loaded(os.path.abspath("model.gguf"))
        started = time.monotonic()
        with self.assertRaises(WorkerError):
            worker.transcribe(b"\x00\x00\x80\x3f", vocabulary=[], timeout=0.15)
        elapsed = time.monotonic() - started
        self.assertLess(elapsed, 3.0)
        self.assertIsNotNone(launcher.processes[0].poll())

    def test_process_exit_during_request_is_error(self):
        launcher = FakeLauncher("exit_run")
        worker = self.make_worker(launcher, run_base_timeout=1.0)
        worker.ensure_loaded(os.path.abspath("model.gguf"))
        with self.assertRaises(WorkerError):
            worker.transcribe(b"\x00\x00\x80\x3f", vocabulary=[])

    def test_oversized_response_header_is_rejected_without_reading_it(self):
        script = r'''
import struct, sys, time
data = sys.stdin.buffer.read(4)
sys.stdout.buffer.write(struct.pack("<I", 100_000_000))
sys.stdout.buffer.flush()
time.sleep(10)
'''
        launcher = FakeLauncher("normal", script=script)
        worker = self.make_worker(launcher, hello_timeout=1.0)
        started = time.monotonic()
        with self.assertRaises(WorkerError):
            worker.start()
        self.assertLess(time.monotonic() - started, 3.0)
        self.assertIsNotNone(launcher.processes[0].poll())

    def test_cancel_event_stops_inflight_run(self):
        launcher = FakeLauncher("hang_run")
        worker = self.make_worker(
            launcher,
            hello_timeout=1.0,
            load_timeout=1.0,
            run_base_timeout=10.0,
            run_max_timeout=10.0,
            poll_interval=0.02,
        )
        worker.ensure_loaded(os.path.abspath("model.gguf"))
        import threading

        event = threading.Event()
        result = {}

        def run():
            try:
                worker.transcribe(
                    b"\x00\x00\x80\x3f",
                    vocabulary=[],
                    timeout=10.0,
                    cancel_event=event,
                )
            except Exception as exc:  # noqa: BLE001
                result["error"] = exc

        thread = threading.Thread(target=run)
        thread.start()
        time.sleep(0.15)
        event.set()
        thread.join(3.0)
        self.assertFalse(thread.is_alive())
        self.assertIsInstance(result.get("error"), WorkerCancelled)
        self.assertIsNotNone(launcher.processes[0].poll())


if __name__ == "__main__":
    unittest.main()
