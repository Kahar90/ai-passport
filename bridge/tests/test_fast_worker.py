import contextlib
import io
import json
import os
import struct
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))

from bridge.worker import (
    MODEL_ALLOWLIST,
    TranscriptWorker,
    WorkerCancelled,
    WorkerError,
    encode_frame,
    load_worker_settings,
    run_options,
    s16le_to_f32le,
    settings_path,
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
        if request["Hello"] != {"list_devices": True}:
            fail("bad hello")
            continue
        key = ["vulkan","id","first"] if mode == "stable_id" else ["vulkan","name","Vulkan0"]
        devices = [{"kind":"vulkan","name":"Vulkan0","device_type":"Igpu","key":json.dumps(key)}]
        write_frame({"Hello": {"devices": [] if mode == "cpu_only" else devices}})
    elif "Load" in request:
        payload = request["Load"]
        if set(payload.keys()) != {"path", "backend", "device"}:
            fail("bad load")
            continue
        if payload["backend"] != "Auto" or payload["device"] != "Auto":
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
        elif mode == "bad_backend":
            write_frame(
                {"Loaded": {"arch": "qwen3_asr", "on_gpu": True, "backend": "CPU"}}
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

    def test_s16_to_f32_conversion(self):
        source = struct.pack("<hhh", 16384, -16384, 0)
        converted = s16le_to_f32le(source)
        self.assertEqual(len(converted), 12)
        self.assertEqual(struct.unpack("<fff", converted), (0.5, -0.5, 0.0))

    def test_s16_to_f32_matches_reference_for_boundaries_and_empty(self):
        self.assertEqual(s16le_to_f32le(b""), b"")
        values = [0, 1, -1, 32767, -32768, 16384, -16384, 12345]
        source = struct.pack("<" + "h" * len(values), *values)
        expected = struct.pack("<" + "f" * len(values), *(v / 32768.0 for v in values))
        self.assertEqual(s16le_to_f32le(source), expected)

    def test_s16_to_f32_rejects_odd_length(self):
        with self.assertRaises(ValueError):
            s16le_to_f32le(b"\x00\x01\x02")

    def test_run_options_exact_shape_and_vocabulary(self):
        options = run_options(["KPro", "Kahar"])
        self.assertEqual(
            options,
            {
                "task": "Transcribe",
                "timestamps": "Auto",
                "pnc": "Default",
                "itn": "Default",
                "diarize": "Default",
                "language": None,
                "target_language": None,
                "keep_special_tags": False,
                "spec_k_drafts": -1,
                "family": None,
                "vocabulary": ["KPro", "Kahar"],
                "prompt": None,
                "prefix": None,
            },
        )
        with self.assertRaises(ValueError):
            run_options(["ok", 3])
        with self.assertRaises(ValueError):
            run_options(["x"] * 1001)


class WorkerProtocolTests(unittest.TestCase):
    def make_worker(self, launcher, **kwargs):
        worker = TranscriptWorker("C:/Apps/Minutes.exe", popen=launcher, **kwargs)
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
        self.assertEqual(argv, ["C:/Apps/Minutes.exe", "--transcribe-worker"])
        self.assertIs(kwargs["shell"], False)
        self.assertIs(kwargs["stdin"], subprocess.PIPE)
        self.assertIs(kwargs["stdout"], subprocess.PIPE)
        self.assertIs(kwargs["stderr"], subprocess.DEVNULL)
        if os.name == "nt":
            self.assertEqual(kwargs["creationflags"], 0x08000000)
        self.assertEqual(worker.loaded_path, model)
        self.assertIsNone(launcher.processes[0].poll())

    def test_auto_requires_vulkan_and_explicit_gpu_must_match_even_when_warm(self):
        model = os.path.abspath("model.gguf")
        cpu = self.make_worker(FakeLauncher("cpu_only"))
        with self.assertRaisesRegex(WorkerError, "Vulkan0 unavailable"):
            cpu.ensure_loaded(model)
        gpu = self.make_worker(FakeLauncher("stable_id"))
        gpu.ensure_loaded(model, gpu_device='["vulkan","id","first"]')
        with self.assertRaisesRegex(WorkerError, "does not match"):
            gpu.ensure_loaded(model, gpu_device='["vulkan","id","other"]')

    def test_load_requires_absolute_path(self):
        launcher = FakeLauncher("normal")
        worker = self.make_worker(launcher)
        with self.assertRaises(WorkerError):
            worker.ensure_loaded("relative/model.gguf")
        self.assertEqual(launcher.calls, [])

    def test_bad_arch_and_error_response_fail(self):
        for mode in ("bad_arch", "not_gpu", "bad_backend", "error_hello"):
            with self.subTest(mode=mode):
                launcher = FakeLauncher(mode)
                worker = self.make_worker(launcher)
                with self.assertRaises(WorkerError):
                    worker.ensure_loaded(os.path.abspath("model.gguf"))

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

    def test_worker_validates_arguments(self):
        with self.assertRaises(ValueError):
            TranscriptWorker("")
        with self.assertRaises(ValueError):
            TranscriptWorker("x.exe", hello_timeout=0)
        with self.assertRaises(ValueError):
            TranscriptWorker("x.exe", run_max_timeout=-1)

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


class SettingsTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.home = Path(self.tmp.name) / "home"
        self.hub = self.home / ".cache" / "huggingface" / "hub"
        self.settings = Path(self.tmp.name) / "settings_store.json"

    def add_model(self, model_id):
        repo_dir, filename = MODEL_ALLOWLIST[model_id]
        snapshot = self.hub / repo_dir / "snapshots" / "abc123"
        snapshot.mkdir(parents=True, exist_ok=True)
        path = snapshot / filename
        path.write_bytes(b"model")
        return path

    def write_settings(self, settings):
        self.settings.write_text(
            json.dumps({"settings": settings}), encoding="utf-8"
        )

    def test_accepts_both_allowlisted_models_and_reads_only_needed_fields(self):
        for model_id in MODEL_ALLOWLIST:
            with self.subTest(model_id=model_id):
                path = self.add_model(model_id)
                self.write_settings(
                    {
                        "selected_model": model_id,
                        "custom_words": ["KPro", "Ali"],
                        "transcribe_accelerator": "gpu",
                        "selected_language": "auto",
                        "translate_to_english": False,
                        "transcribe_gpu_device": '["vulkan","name","Vulkan0"]',
                        "api_key": "SECRET-VALUE",
                        "other": {"private": "SECRET"},
                    }
                )
                captured = io.StringIO()
                with contextlib.redirect_stdout(captured), contextlib.redirect_stderr(captured):
                    loaded = load_worker_settings(self.settings, home=self.home)
                self.assertIsNotNone(loaded)
                self.assertEqual(loaded.model_path, os.path.abspath(str(path)))
                self.assertEqual(loaded.vocabulary, ("KPro", "Ali"))
                self.assertNotIn("SECRET", repr(loaded))
                self.assertEqual(captured.getvalue(), "")

    def test_fresh_auto_settings_and_explicit_vulkan_id(self):
        model_id = next(iter(MODEL_ALLOWLIST))
        self.add_model(model_id)
        for accelerator, device in [("auto", None), ("gpu", '["vulkan","id","first"]')]:
            self.write_settings(dict(
                selected_model=model_id, selected_language="auto", translate_to_english=False,
                transcribe_accelerator=accelerator, transcribe_gpu_device=device,
            ))
            loaded = load_worker_settings(self.settings, home=self.home)
            self.assertEqual(loaded.gpu_device, device)

    def test_accepts_absolute_snapshot_path_selection(self):
        model_id = next(iter(MODEL_ALLOWLIST))
        path = self.add_model(model_id)
        self.write_settings(
            {
                "selected_model": str(path),
                "transcribe_accelerator": "gpu",
                "selected_language": "auto",
                "translate_to_english": False,
                "transcribe_gpu_device": '["vulkan","name","Vulkan0"]',
            }
        )
        loaded = load_worker_settings(self.settings, home=self.home)
        self.assertIsNotNone(loaded)
        self.assertEqual(loaded.model_path, os.path.abspath(str(path)))

    def test_rejects_unlisted_models_and_paths_outside_cache(self):
        self.add_model(next(iter(MODEL_ALLOWLIST)))
        cases = [
            {"selected_model": "handy-computer/Qwen3-ASR-1.7B-gguf/Qwen3-ASR-1.7B-Q8_0.gguf"},
            {"selected_model": "handy-computer/Qwen3-ASR-0.6B-gguf/Qwen3-ASR-1.7B-Q5_K_M.gguf"},
            {"selected_model": str(Path(self.tmp.name) / "Qwen3-ASR-1.7B-Q5_K_M.gguf")},
            {"selected_model": "other/model.gguf"},
            {"selected_model": 5},
            {},
        ]
        for settings in cases:
            with self.subTest(settings=settings):
                self.write_settings(settings)
                self.assertIsNone(load_worker_settings(self.settings, home=self.home))

    def test_missing_snapshot_and_incompatible_language_gpu_vocab_rejected(self):
        model_id = next(iter(MODEL_ALLOWLIST))
        self.write_settings({"selected_model": model_id})
        self.assertIsNone(load_worker_settings(self.settings, home=self.home))
        self.add_model(model_id)
        compatible = {
            "selected_model": model_id,
            "transcribe_accelerator": "gpu",
            "selected_language": "auto",
            "translate_to_english": False,
            "transcribe_gpu_device": '["vulkan","name","Vulkan0"]',
            "custom_words": ["KPro"],
        }
        incompatible = [
            dict(compatible, transcribe_accelerator="cpu"),
            {k: v for k, v in compatible.items() if k != "transcribe_accelerator"},
            dict(compatible, selected_language="en"),
            dict(compatible, selected_language=3),
            {k: v for k, v in compatible.items() if k != "selected_language"},
            dict(compatible, translate_to_english=True),
            {k: v for k, v in compatible.items() if k != "translate_to_english"},
            dict(compatible, transcribe_gpu_device='["vulkan","name","Vulkan1"]'),
            dict(compatible, transcribe_gpu_device='["vulkan","name"]'),
            dict(compatible, transcribe_gpu_device="not json"),
            dict(compatible, transcribe_gpu_device=["vulkan", "name", "Vulkan0"]),
            {k: v for k, v in compatible.items() if k != "transcribe_gpu_device"},
            {
                "selected_model": model_id,
                "use_gpu": True,
                "gpu_enabled": True,
                "selected_language": "auto",
            },
            dict(
                compatible,
                custom_words="KPro",
            ),
            dict(compatible, custom_words=["KPro", 4]),
        ]
        for settings in incompatible:
            with self.subTest(settings=settings):
                self.write_settings(settings)
                self.assertIsNone(load_worker_settings(self.settings, home=self.home))

    def test_malformed_and_missing_settings_rejected(self):
        self.assertIsNone(load_worker_settings(self.settings, home=self.home))
        for text in ("{not json", "[]", json.dumps({"settings": []}), json.dumps({"other": {}})):
            self.settings.write_text(text, encoding="utf-8")
            self.assertIsNone(load_worker_settings(self.settings, home=self.home))

    def test_settings_path_uses_appdata(self):
        path = settings_path({"APPDATA": "C:/Users/Example/AppData/Roaming"})
        self.assertEqual(
            str(path),
            str(Path("C:/Users/Example/AppData/Roaming") / "com.local.minutes" / "settings_store.json"),
        )


if __name__ == "__main__":
    unittest.main()
