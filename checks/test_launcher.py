"""Deterministic launcher tests using fakes and only the standard library."""

from __future__ import annotations

import asyncio
import copy
import io
import json
import os
import sys
import tempfile
import threading
import time
import unittest
from contextlib import contextmanager, redirect_stderr, redirect_stdout
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import passport
from bridge import cli, protocol

_ORIGINAL_CONFIG_LOAD = passport.config.load


def _isolated_config_load(path=None):
    if path is not None:
        return _ORIGINAL_CONFIG_LOAD(path)
    return None


def setUpModule():
    passport.config.load = _isolated_config_load
    app_data = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
    unittest.addModuleCleanup(app_data.cleanup)
    unittest.enterModuleContext(patch.dict(os.environ, {"LOCALAPPDATA": app_data.name}))


def tearDownModule():
    passport.config.load = _ORIGINAL_CONFIG_LOAD


@contextmanager
def edit_support(
    *, supported=True, selection=True, find_exe="C:/Minutes/Minutes.exe",
    find_error=False,
):
    from bridge import direct

    calls = {"find": [], "support": []}

    def fake_find(explicit=None, env=None):
        calls["find"].append(explicit)
        if find_error:
            raise RuntimeError("Minutes missing")
        return find_exe

    def fake_support(exe, flag=None, **kwargs):
        calls["support"].append(exe)
        return supported

    adapter = object() if selection else None
    with patch.object(direct, "find_minutes_exe", side_effect=fake_find), \
            patch.object(direct, "minutes_supports", side_effect=fake_support), \
            patch.object(cli, "_load_selection_adapter", lambda: adapter):
        yield calls


def wait_until(predicate, timeout=3.0):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(0.005)
    return bool(predicate())


class RecordedCall:
    def __init__(self, args):
        self.args = copy.copy(args)
        self.stop_event = None
        self.entered = threading.Event()
        self.stopped = threading.Event()


class FakeBridge:
    def __init__(self, *, failures_remaining=0):
        self.calls = []
        self.lock = threading.Lock()
        self.active = 0
        self.max_active = 0
        self.failures_remaining = failures_remaining
        self.on_event = None
        self.on_dictation_status = None
        self.on_dictation_event = None
        self.on_edit_recovery = None
        self.on_conversation = None
        self.last_args = None

    async def _run_bridge(
        self,
        args,
        *,
        stop_event=None,
        on_event=None,
        on_dictation_status=None,
        on_dictation_event=None,
        on_edit_recovery=None,
        on_conversation=None,
    ):
        self.on_event = on_event
        self.on_dictation_status = on_dictation_status
        self.on_dictation_event = on_dictation_event
        self.on_edit_recovery = on_edit_recovery
        self.on_conversation = on_conversation
        self.last_args = args
        call = RecordedCall(args)
        call.stop_event = stop_event
        with self.lock:
            self.calls.append(call)
            self.active += 1
            if self.active > self.max_active:
                self.max_active = self.active
        call.entered.set()
        try:
            with self.lock:
                if self.failures_remaining > 0:
                    self.failures_remaining -= 1
                    fail = True
                else:
                    fail = False
            if fail:
                raise RuntimeError("no device")
            if on_event is not None:
                on_event("connected", 64)
            await stop_event.wait()
            if on_event is not None:
                on_event("disconnected", 0)
            return 0
        finally:
            with self.lock:
                self.active -= 1
            call.stopped.set()

    def wait_call(self, index=0):
        if not wait_until(lambda: len(self.calls) > index):
            raise AssertionError("bridge session did not start")
        call = self.calls[index]
        if not call.entered.wait(3.0):
            raise AssertionError("bridge session did not enter")
        return call


class FakeProgress:
    def __init__(self):
        self._snapshot = self._idle()
        self.reset_count = 0
        self.use_calls = []

    @staticmethod
    def _idle():
        return SimpleNamespace(
            phase="idle",
            job_id=0,
            transcription_s=0.0,
            polishing_s=0.0,
            total_s=0.0,
            outcome="",
            can_skip=False,
        )

    def snapshot(self):
        return self._snapshot

    def set_snapshot(self, **fields):
        self._snapshot = SimpleNamespace(**fields)
        return self._snapshot

    def use_original(self, job_id):
        self.use_calls.append(job_id)
        return job_id == self._snapshot.job_id and self._snapshot.can_skip

    def reset(self):
        self.reset_count += 1
        self._snapshot = self._idle()


class FakeProgressFactory:
    def __init__(self):
        self.instances = []

    def __call__(self):
        progress = FakeProgress()
        self.instances.append(progress)
        return progress


class ProgressBridge(FakeBridge):
    def __init__(self, **kwargs):
        super().__init__(**kwargs)
        self.progress_args = []

    async def _run_bridge(
        self,
        args,
        *,
        stop_event=None,
        on_event=None,
        on_dictation_status=None,
        on_dictation_event=None,
        on_edit_recovery=None,
        progress=None,
        on_conversation=None,
    ):
        self.progress_args.append(progress)
        return await super()._run_bridge(
            args,
            stop_event=stop_event,
            on_event=on_event,
            on_dictation_status=on_dictation_status,
            on_dictation_event=on_dictation_event,
            on_edit_recovery=on_edit_recovery,
            on_conversation=on_conversation,
        )


class MainRecorder:
    def __init__(self, result=0):
        self.calls = []
        self.result = result

    def main(self, argv=None):
        self.calls.append(list(argv) if argv is not None else None)
        return self.result


class FakeSoundDevice:
    def __init__(self, devices=None):
        self.devices = devices
        if self.devices is None:
            self.devices = [
                {
                    "index": 0,
                    "name": "CABLE Input (VB-Audio Virtual Cable)",
                    "max_output_channels": 2,
                    "hostapi": 1,
                },
                {
                    "index": 1,
                    "name": "CABLE Input (VB-Audio Virtual Cable)",
                    "max_output_channels": 2,
                    "hostapi": 0,
                },
                {
                    "index": 2,
                    "name": "Speakers",
                    "max_output_channels": 2,
                    "hostapi": 0,
                },
            ]
        self.hostapis = [
            {"name": "MME"},
            {"name": "Windows DirectSound"},
        ]

    def query_hostapis(self):
        return list(self.hostapis)

    def query_devices(self):
        return [dict(item) for item in self.devices]


class FakeDraw:
    def __init__(self, image):
        self.image = image

    def ellipse(self, box, fill=None):
        self.image.ellipse_fill = fill

    def rounded_rectangle(self, *args, **kwargs):
        return None

    def arc(self, *args, **kwargs):
        return None

    def line(self, *args, **kwargs):
        return None


class FakeImage:
    def __init__(self, mode, size, fill):
        self.mode = mode
        self.size = size
        self.background = fill
        self.ellipse_fill = None

    @classmethod
    def new(cls, mode, size, fill):
        return cls(mode, size, fill)


class FakeImageDraw:
    @staticmethod
    def Draw(image):
        return FakeDraw(image)


FAKE_PIL = (FakeImage, FakeImageDraw)


class FakeUi:
    """Runs posted work at once; run() plays the test in place of the Tk main loop."""

    def __init__(self, play):
        self.play = play
        self.icon = None
        self.homes = []
        self.setups = []
        self.views = []
        self.quit_count = 0
        self.progress_source = None

    def post(self, work):
        work()

    def run(self):
        self.play(self.icon)

    def quit(self):
        self.quit_count += 1

    def show_home(self, view, actions):
        self.homes.append((view, actions))

    def show_setup(self, on_paired, on_closed):
        self.setups.append((on_paired, on_closed))

    def status_changed(self, view):
        self.views.append(view)

    def set_dictation_progress_source(self, source):
        self.progress_source = source


class FakeSignIn:
    def __init__(self, available=False):
        self._available = available
        self.on = False

    def available(self):
        return self._available

    def enabled(self):
        return self.on

    def set(self, enabled):
        self.on = enabled


class FakeLastWindow:
    def __init__(self):
        self.started = False
        self.stopped = False

    def start(self):
        self.started = True

    def stop(self):
        self.stopped = True

    def bring_back(self, timeout=1.0):
        return True


def run_fake_tray(args, play, **kwargs):
    """Run passport.run_tray with fakes; play(icon, ui) runs while the tray is up."""

    pystray = FakePystray()
    ui = FakeUi(None)
    ui.play = lambda _icon: play(pystray.icons[-1], ui)
    kwargs.setdefault("sign_in", FakeSignIn())
    kwargs.setdefault("save_mode", lambda mode: None)
    kwargs.setdefault("save_polish", lambda enabled: None)
    kwargs.setdefault("save_edit", lambda enabled: None)
    kwargs.setdefault("save_ask", lambda enabled: None)
    kwargs.setdefault("load_ask", lambda: True)
    kwargs.setdefault("save_ask_web", lambda enabled: None)
    kwargs.setdefault("load_ask_web", lambda: True)
    kwargs.setdefault("save_computer_use", lambda enabled: None)
    kwargs.setdefault("load_computer_use", lambda: None)
    kwargs.setdefault("last_window", FakeLastWindow())
    code = passport.run_tray(
        args, pystray_module=pystray, pil_module=FAKE_PIL, ui=ui, **kwargs
    )
    return code, pystray, ui


class FakeMenuItem:
    def __init__(self, text, action=None, **kwargs):
        self.text = text
        self.action = action
        self.kwargs = kwargs

    def label(self):
        return self.text(None) if callable(self.text) else self.text

    def enabled(self):
        value = self.kwargs.get("enabled", True)
        return bool(value(None)) if callable(value) else bool(value)

    def checked(self):
        value = self.kwargs.get("checked", False)
        return bool(value(None)) if callable(value) else bool(value)

    def visible(self):
        value = self.kwargs.get("visible", True)
        return bool(value(None)) if callable(value) else bool(value)


class FakeMenu:
    def __init__(self, *items):
        self.items = list(items)

    def find(self, label):
        for item in self.items:
            if item.label() == label:
                return item
        raise AssertionError(f"menu item not found: {label}")


class FakeIcon:
    def __init__(self, module, name, image, title, menu):
        self.module = module
        self.name = name
        self.icon = image
        self.title = title
        self.menu = menu
        self.notifications = []
        self.update_count = 0
        self.stopped = False

    def notify(self, message, title=None):
        self.notifications.append((message, title))

    def update_menu(self):
        self.update_count += 1

    def run_detached(self):
        self.detached = True

    def stop(self):
        self.stopped = True


class FakePystray:
    def __init__(self):
        self.icons = []

    def MenuItem(self, text, action=None, **kwargs):
        return FakeMenuItem(text, action, **kwargs)

    def Menu(self, *items):
        return FakeMenu(*items)

    def Icon(self, name, image, title, menu):
        icon = FakeIcon(self, name, image, title, menu)
        icon.detached = False
        self.icons.append(icon)
        return icon


class ConfigDefaultsTests(unittest.TestCase):
    def test_tray_uses_fast_dictation_by_default_with_explicit_opt_out(self):
        with patch.object(passport.config, "load", return_value=None):
            args = passport.parse_tray_args(cli, [])
            self.assertEqual(args.mode, "direct")
            self.assertTrue(args.fast_ac)
            self.assertFalse(passport.parse_tray_args(cli, ["--no-fast-ac"]).fast_ac)
            self.assertTrue(passport.parse_tray_args(cli, ["--fast-ac"]).fast_ac)

    def test_config_name_and_mode_are_tray_defaults(self):
        cfg = passport.config.Config("Office", "cable")
        with patch.object(passport.config, "load", return_value=cfg):
            args = passport.parse_tray_args(cli, [])
        self.assertEqual(args.name, "Office")
        self.assertEqual(args.mode, "cable")
        self.assertEqual(args.device, "Passport Minutes")

    def test_explicit_options_override_config_defaults(self):
        cfg = passport.config.Config("Office", "cable")
        with patch.object(passport.config, "load", return_value=cfg):
            args = passport.parse_tray_args(
                cli, ["--mode", "direct", "--name", "Home"]
            )
        self.assertEqual(args.name, "Home")
        self.assertEqual(args.mode, "direct")

    def test_missing_config_uses_builtin_defaults(self):
        with patch.object(passport.config, "load", return_value=None):
            args = passport.parse_tray_args(cli, [])
        self.assertEqual(args.mode, "direct")
        self.assertEqual(args.name, passport.config.default_name())

    def test_unreadable_config_falls_back(self):
        with patch.object(
            passport.config, "load", side_effect=OSError("unavailable")
        ):
            args = passport.parse_tray_args(cli, ["--mod", "cable"])
        self.assertEqual(args.mode, "cable")
        self.assertEqual(args.name, passport.config.default_name())

    def test_invalid_loaded_mode_falls_back(self):
        class Bad:
            mode = "bluetooth"
            name = "Office"

        with patch.object(passport.config, "load", return_value=Bad()):
            args = passport.parse_tray_args(cli, [])
        self.assertEqual(args.mode, "direct")
        self.assertEqual(args.name, "Office")
        self.assertFalse(args.polish)

    def test_config_polish_defaults_off_and_saved_true_is_a_default(self):
        off = passport.config.Config("Office", "direct")
        with patch.object(passport.config, "load", return_value=off):
            args = passport.parse_tray_args(cli, [])
        self.assertFalse(args.polish)

        on = passport.config.Config("Office", "direct", True)
        with patch.object(passport.config, "load", return_value=on):
            args = passport.parse_tray_args(cli, [])
        self.assertTrue(args.polish)


class ConfigPolishTests(unittest.TestCase):
    def test_polish_defaults_off_and_round_trips_true_and_false(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "config.json"
            self.assertIsNone(passport.config.load(path))
            passport.config.save(passport.config.Config("Office", "direct"), path)
            loaded = passport.config.load(path)
            self.assertFalse(loaded.polish)
            self.assertFalse(json.loads(path.read_text(encoding="utf-8"))["polish"])

            passport.config.save(
                passport.config.Config("Office", "cable", True), path
            )
            loaded = passport.config.load(path)
            self.assertTrue(loaded.polish)
            self.assertEqual(loaded.mode, "cable")
            self.assertTrue(json.loads(path.read_text(encoding="utf-8"))["polish"])

            passport.config.save(
                passport.config.Config("Office", "cable", False), path
            )
            loaded = passport.config.load(path)
            self.assertFalse(loaded.polish)
            self.assertFalse(json.loads(path.read_text(encoding="utf-8"))["polish"])

    def test_save_mode_preserves_polish(self):
        saved_config = passport.config.Config("Office", "direct", True)
        with patch.object(
            passport.config, "load", return_value=saved_config
        ), patch.object(passport.config, "save") as save:
            passport.save_mode("cable")
        save.assert_called_once_with(
            passport.config.Config("Office", "cable", True)
        )

    def test_onboarding_name_update_preserves_polish(self):
        from bridge.onboarding import SetupController, SubmitName

        saved = []
        controller = SetupController(
            post=lambda work: None,
            on_change=lambda state: None,
            on_paired=lambda: None,
            find_minutes=lambda: "minutes.exe",
            load_config=lambda: passport.config.Config("Old", "cable", True),
            save_config=saved.append,
            default_name=lambda: "Laptop",
            spawn=lambda work: None,
        )
        self.addCleanup(controller.close)
        controller.dispatch(SubmitName("Desk PC"))
        self.assertEqual(
            saved, [passport.config.Config("Desk PC", "cable", True)]
        )

    def test_invalid_saved_polish_value_is_off(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "config.json"
            path.write_text(
                json.dumps({"name": "Office", "mode": "direct", "polish": "yes"}),
                encoding="utf-8",
            )
            loaded = passport.config.load(path)
            self.assertIsNotNone(loaded)
            self.assertFalse(loaded.polish)


class ArgumentForwardingTests(unittest.TestCase):
    def test_no_args_defaults_to_tray_direct_with_device(self):
        tray, routed = passport.route_args([])
        self.assertTrue(tray)
        self.assertEqual(routed, [])
        args = passport.parse_tray_args(cli, routed)
        self.assertEqual(args.mode, "direct")
        self.assertEqual(args.device, "Passport Minutes")
        self.assertEqual(args.key, "f8")

    def test_abbreviated_device_option_is_not_overridden(self):
        tray, routed = passport.route_args(
            ["--tray", "--dev", "AA:BB:CC:DD:EE:FF"]
        )
        self.assertTrue(tray)
        args = passport.parse_tray_args(cli, routed)
        self.assertEqual(args.device, "AA:BB:CC:DD:EE:FF")
        self.assertEqual(args.mode, "direct")

    def test_abbreviated_mode_option_is_not_overridden(self):
        tray, routed = passport.route_args(["--tray", "--mod", "cable"])
        self.assertTrue(tray)
        args = passport.parse_tray_args(cli, routed)
        self.assertEqual(args.mode, "cable")
        self.assertEqual(args.device, "Passport Minutes")

    def test_tray_flag_accepts_normal_options(self):
        tray, routed = passport.route_args(
            ["--tray", "--mode", "cable", "--device", "Other", "--gain", "2.5"]
        )
        self.assertTrue(tray)
        args = passport.parse_tray_args(cli, routed)
        self.assertEqual(args.mode, "cable")
        self.assertEqual(args.device, "Other")
        self.assertAlmostEqual(args.gain, 2.5)
        self.assertEqual(args.key, "f8")

    def test_tray_equals_syntax_suppresses_defaults(self):
        args = passport.parse_tray_args(cli, ["--mode=direct", "--device=Line"])
        self.assertEqual(args.mode, "direct")
        self.assertEqual(args.device, "Line")

    def test_non_tray_args_delegate_unchanged(self):
        recorder = MainRecorder(7)
        raw = ["--list", "--mode", "cable", "--device", "X"]
        code = passport.main(raw, bridge_cli=recorder)
        self.assertEqual(code, 7)
        self.assertEqual(recorder.calls, [raw])

    def test_self_test_runs_console_not_tray(self):
        recorder = MainRecorder(3)
        code = passport.main(["--self-test"], bridge_cli=recorder)
        self.assertEqual(code, 3)
        self.assertEqual(recorder.calls, [["--self-test"]])

    def test_tray_self_test_console(self):
        tray, routed = passport.route_args(["--tray", "--self-test"])
        self.assertFalse(tray)
        self.assertEqual(routed, ["--self-test"])

    def test_missing_value_returns_parser_error_code(self):
        stderr = io.StringIO()
        with redirect_stderr(stderr):
            code = passport.main(["--tray", "--device"])
        self.assertEqual(code, 2)


class LauncherTests(unittest.TestCase):
    def make_launcher(self, fake, **kwargs):
        launcher = passport.TrayLauncher(fake, stop_timeout=3.0, **kwargs)
        self.addCleanup(launcher.stop)
        return launcher

    def test_stop_sets_stop_event_and_joins_session(self):
        fake = FakeBridge()
        launcher = self.make_launcher(fake)
        args = passport.parse_tray_args(cli, [])
        self.assertTrue(launcher.start(args))
        call = fake.wait_call(0)
        self.assertFalse(call.args is None)
        self.assertFalse(call.stop_event.is_set())
        self.assertTrue(wait_until(lambda: launcher.status == "Ready"))
        self.assertFalse(launcher.needs_retry)
        self.assertTrue(launcher.stop())
        self.assertTrue(call.stopped.wait(3.0))
        self.assertTrue(call.stop_event.is_set())
        self.assertEqual(fake.active, 0)
        self.assertEqual(launcher.status, "Stopped")
        self.assertTrue(launcher.stop())

    def test_searching_shows_waiting_without_retry(self):
        fake = FakeBridge()

        async def searching(args, *, stop_event=None, on_event=None):
            on_event("searching", 1)
            await stop_event.wait()
            return 0

        fake._run_bridge = searching
        launcher = self.make_launcher(fake)
        self.assertTrue(launcher.start(passport.parse_tray_args(cli, [])))
        self.assertTrue(wait_until(lambda: launcher.status == "Waiting for Passport"))
        self.assertFalse(launcher.needs_retry)
        self.assertTrue(launcher.stop())

    def test_stop_cancels_task_blocked_before_runner(self):
        entered = threading.Event()

        async def slow_scan(args, *, stop_event=None, on_event=None):
            entered.set()
            await asyncio.sleep(30)
            return 0

        class ScanBridge:
            _run_bridge = staticmethod(slow_scan)

        launcher = self.make_launcher(ScanBridge())
        args = passport.parse_tray_args(cli, [])
        self.assertTrue(launcher.start(args))
        self.assertTrue(entered.wait(3.0))
        started = time.monotonic()
        self.assertTrue(launcher.stop())
        self.assertLess(time.monotonic() - started, 2.0)
        self.assertFalse(launcher.active)

    def test_mode_switch_stops_first_and_selects_mme_cable(self):
        fake = FakeBridge()
        sd = FakeSoundDevice()
        calls_to_sd = []

        def factory():
            calls_to_sd.append(1)
            return sd

        launcher = self.make_launcher(fake, sounddevice_factory=factory)
        args = passport.parse_tray_args(cli, [])
        self.assertTrue(launcher.start(args))
        first = fake.wait_call(0)
        self.assertEqual(first.args.mode, "direct")
        self.assertEqual(first.args.device, "Passport Minutes")
        self.assertTrue(launcher.toggle_mode())
        second = fake.wait_call(1)
        self.assertTrue(first.stopped.wait(3.0))
        self.assertTrue(first.stop_event.is_set())
        self.assertEqual(second.args.mode, "cable")
        self.assertEqual(second.args.device, "Passport Minutes")
        self.assertEqual(second.args.audio_device, "1")
        self.assertEqual(second.args.key, "f8")
        self.assertEqual(len(calls_to_sd), 1)
        self.assertEqual(launcher.mode, "cable")
        self.assertEqual(fake.max_active, 1)
        self.assertTrue(launcher.toggle_mode())
        third = fake.wait_call(2)
        self.assertTrue(second.stopped.wait(3.0))
        self.assertTrue(second.stop_event.is_set())
        self.assertEqual(third.args.mode, "direct")
        self.assertEqual(fake.max_active, 1)

    def test_explicit_audio_device_is_respected(self):
        fake = FakeBridge()
        calls_to_sd = []

        def factory():
            calls_to_sd.append(1)
            return FakeSoundDevice()

        launcher = self.make_launcher(fake, sounddevice_factory=factory)
        args = passport.parse_tray_args(
            cli, ["--mode", "direct", "--audio-device", "5"]
        )
        self.assertTrue(launcher.start(args))
        fake.wait_call(0)
        self.assertTrue(launcher.switch_mode("cable"))
        second = fake.wait_call(1)
        self.assertEqual(second.args.audio_device, "5")
        self.assertEqual(calls_to_sd, [])

    def test_cable_selection_failure_reports_retry(self):
        fake = FakeBridge()
        launcher = self.make_launcher(
            fake, sounddevice_factory=lambda: FakeSoundDevice(devices=[])
        )
        args = passport.parse_tray_args(cli, [])
        self.assertTrue(launcher.start(args))
        first = fake.wait_call(0)
        self.assertFalse(launcher.switch_mode("cable"))
        self.assertTrue(first.stopped.wait(3.0))
        self.assertEqual(fake.max_active, 1)
        self.assertEqual(len(fake.calls), 1)
        self.assertTrue(launcher.needs_retry)
        self.assertEqual(launcher.status, "VB-Cable is not installed")

    def test_retry_after_session_failure(self):
        fake = FakeBridge(failures_remaining=1)
        launcher = self.make_launcher(fake)
        args = passport.parse_tray_args(cli, [])
        self.assertTrue(launcher.start(args))
        first = fake.wait_call(0)
        self.assertTrue(wait_until(lambda: launcher.needs_retry))
        self.assertEqual(launcher.status, "Stopped")
        self.assertIn("Try again", launcher.detail)
        self.assertTrue(first.stopped.wait(3.0))
        self.assertFalse(launcher.active)
        self.assertTrue(launcher.retry())
        second = fake.wait_call(1)
        self.assertEqual(second.args.mode, "direct")
        self.assertEqual(fake.max_active, 1)
        self.assertTrue(wait_until(lambda: launcher.status == "Ready"))

    def test_invalid_mode_rejected(self):
        fake = FakeBridge()
        launcher = self.make_launcher(fake)
        args = passport.parse_tray_args(cli, [])
        launcher.start(args)
        fake.wait_call(0)
        with self.assertRaises(ValueError):
            launcher.switch_mode("bluetooth")
        self.assertEqual(len(fake.calls), 1)

    def test_set_polish_updates_live_shared_args_without_restart_or_disk(self):
        fake = FakeBridge()
        launcher = self.make_launcher(fake)
        args = passport.parse_tray_args(cli, [])
        self.assertTrue(launcher.start(args))
        fake.wait_call(0)
        self.assertTrue(wait_until(lambda: launcher.status == "Ready"))
        self.assertFalse(fake.last_args.polish)
        self.assertFalse(cli._polish_enabled(fake.last_args))
        with patch("bridge.config.load", side_effect=AssertionError("disk read")):
            self.assertTrue(launcher.set_polish(True))
            self.assertTrue(launcher.polish)
            self.assertTrue(fake.last_args.polish)
            self.assertTrue(cli._polish_enabled(fake.last_args))
            self.assertTrue(launcher.set_polish(False))
            self.assertFalse(launcher.polish)
            self.assertFalse(fake.last_args.polish)
            self.assertFalse(cli._polish_enabled(fake.last_args))
        self.assertEqual(len(fake.calls), 1)
        self.assertTrue(launcher.active)


class TrayStatusTests(unittest.TestCase):
    def make_launcher(self, fake, **kwargs):
        launcher = passport.TrayLauncher(fake, stop_timeout=3.0, **kwargs)
        self.addCleanup(launcher.stop)
        return launcher

    def start_ready(self, fake, **kwargs):
        notifications = []
        launcher = self.make_launcher(
            fake,
            on_notify=lambda message, title: notifications.append((message, title)),
            **kwargs,
        )
        self.assertTrue(launcher.start(passport.parse_tray_args(cli, [])))
        fake.wait_call(0)
        self.assertTrue(wait_until(lambda: launcher.status == "Ready"))
        self.assertIsNotNone(fake.on_dictation_status)
        return launcher, notifications

    def test_status_words_colours_and_transitions(self):
        fake = FakeBridge()
        launcher, notifications = self.start_ready(fake)
        self.assertEqual(launcher.state, "ready")
        self.assertEqual(launcher.icon_colour, passport.ICON_COLOURS["ready"])
        self.assertEqual(launcher.icon_color, launcher.icon_colour)
        status_cb = fake.on_dictation_status
        status_cb(protocol.DictationStatus.TRANSCRIBING)
        self.assertEqual(launcher.status, "Transcribing\u2026")
        self.assertEqual(launcher.state, "transcribing")
        self.assertEqual(launcher.icon_colour, passport.ICON_COLOURS["transcribing"])
        status_cb(protocol.DictationStatus.TYPED(1196))
        self.assertEqual(launcher.status, "Typed 1,196 characters")
        self.assertEqual(launcher.state, "ready")
        self.assertEqual(launcher.icon_colour, passport.ICON_COLOURS["ready"])
        self.assertEqual(notifications, [])

    def test_failure_red_persists_until_next_dictation_and_notifies(self):
        fake = FakeBridge()
        launcher, notifications = self.start_ready(fake)
        status_cb = fake.on_dictation_status
        status_cb(protocol.DictationStatus.FAILED(protocol.FAILED_TIMEOUT))
        self.assertEqual(launcher.status, "Failed: Minutes took too long")
        self.assertEqual(launcher.state, "failed")
        self.assertEqual(launcher.icon_colour, passport.ICON_COLOURS["failed"])
        self.assertEqual(len(notifications), 1)
        message, title = notifications[0]
        self.assertIn("Minutes took too long", message)
        self.assertIn("audio was kept", message)
        self.assertEqual(title, "Passport")
        fake.on_event("connected", 64)
        self.assertEqual(launcher.status, "Failed: Minutes took too long")
        self.assertEqual(launcher.icon_colour, passport.ICON_COLOURS["failed"])
        status_cb(protocol.DictationStatus.TRANSCRIBING)
        self.assertEqual(launcher.status, "Transcribing\u2026")
        self.assertEqual(launcher.icon_colour, passport.ICON_COLOURS["transcribing"])
        status_cb(protocol.DictationStatus.TYPED(1))
        self.assertEqual(launcher.status, "Typed 1 characters")
        self.assertEqual(launcher.icon_colour, passport.ICON_COLOURS["ready"])
        status_cb(protocol.DictationStatus.FAILED(protocol.FAILED_NO_SPEECH))
        self.assertEqual(launcher.status, "Failed: No speech")
        self.assertEqual(len(notifications), 2)
        status_cb(protocol.DictationStatus.TRANSCRIBING)
        self.assertEqual(launcher.status, "Transcribing\u2026")
        self.assertEqual(launcher.icon_colour, passport.ICON_COLOURS["transcribing"])

    def test_elsewhere_not_paired_and_searching_states(self):
        fake = FakeBridge()
        launcher, _notifications = self.start_ready(fake)
        fake.on_event("elsewhere", 1)
        self.assertEqual(launcher.status, "In use on another computer")
        self.assertEqual(launcher.state, "elsewhere")
        self.assertIn("choose this computer", launcher.detail)
        self.assertEqual(launcher.icon_colour, passport.ICON_COLOURS["elsewhere"])
        fake.on_event("not_paired", 1)
        self.assertEqual(launcher.status, "Not set up with this computer")
        self.assertEqual(launcher.state, "not_paired")
        self.assertIn("Set up Passport", launcher.detail)
        fake.on_event("pairing", 1)
        self.assertEqual(launcher.status, "Passport is pairing")
        self.assertIn("cancel", launcher.detail)
        fake.on_event("connect_error", 1)
        self.assertEqual(launcher.status, "Waiting for Passport")
        self.assertFalse(launcher.needs_retry)
        self.assertEqual(launcher.icon_colour, passport.ICON_COLOURS["not_paired"])
        fake.on_event("searching", 1)
        self.assertEqual(launcher.status, "Waiting for Passport")
        self.assertEqual(launcher.state, "disconnected")
        self.assertEqual(launcher.icon_colour, passport.ICON_COLOURS["disconnected"])
        self.assertTrue(launcher.stop())
        self.assertEqual(launcher.status, "Stopped")
        self.assertEqual(launcher.icon_colour, passport.ICON_COLOURS["disconnected"])

    def test_failure_reason_wording_covers_all_codes(self):
        expected = {
            protocol.FAILED_TIMEOUT: "Minutes took too long",
            protocol.FAILED_MINUTES_NOT_FOUND: "Minutes not found",
            protocol.FAILED_FOCUS_CHANGED: "Window changed",
            protocol.FAILED_NO_SPEECH: "No speech",
            protocol.FAILED_AUDIO_ERROR: "Audio error",
            protocol.FAILED_PASTE_ERROR: "Paste error",
            protocol.FAILED_OTHER: "Something went wrong",
        }
        for code, text in expected.items():
            self.assertEqual(passport.failure_reason_text(code), text)
        self.assertEqual(
            passport.failure_reason_text(99), "Something went wrong"
        )
        self.assertEqual(
            passport.failure_reason_text("bad"), "Something went wrong"
        )

    def test_sent_clears_failure_and_malformed_status_is_ignored(self):
        fake = FakeBridge()
        launcher, _notifications = self.start_ready(fake)
        launcher.handle_dictation_status(None)
        launcher.handle_dictation_status(object())
        self.assertEqual(launcher.status, "Ready")
        fake.on_dictation_status(protocol.DictationStatus.FAILED(protocol.FAILED_TIMEOUT))
        self.assertEqual(launcher.icon_colour, passport.ICON_COLOURS["failed"])
        fake.on_dictation_status(protocol.DictationStatus.SENT)
        self.assertEqual(launcher.status, "Sent")
        self.assertEqual(launcher.state, "ready")
        self.assertEqual(launcher.icon_colour, passport.ICON_COLOURS["ready"])

    def test_stale_generation_status_is_ignored(self):
        fake = FakeBridge()
        launcher = self.make_launcher(fake)
        launcher.start(passport.parse_tray_args(cli, []))
        fake.wait_call(0)
        stale = fake.on_dictation_status
        self.assertTrue(wait_until(lambda: launcher.status == "Ready"))
        self.assertTrue(launcher.retry())
        fake.wait_call(1)
        self.assertTrue(wait_until(lambda: launcher.status == "Ready"))
        stale(protocol.DictationStatus.FAILED(protocol.FAILED_TIMEOUT))
        self.assertEqual(launcher.status, "Ready")

    def test_polishing_shows_and_duplicate_transcribing_does_not_overwrite(self):
        fake = FakeBridge()
        launcher, _notifications = self.start_ready(fake)
        status_cb = fake.on_dictation_status
        event_cb = fake.on_dictation_event
        self.assertIsNotNone(event_cb)
        status_cb(protocol.DictationStatus.TRANSCRIBING)
        self.assertEqual(launcher.status, "Transcribing\u2026")
        event_cb("polishing", 0)
        self.assertEqual(launcher.status, "Polishing\u2026")
        self.assertEqual(launcher.state, "transcribing")
        status_cb(protocol.DictationStatus.TRANSCRIBING)
        self.assertEqual(launcher.status, "Polishing\u2026")
        event_cb("pasted", 5)
        status_cb(protocol.DictationStatus.TYPED(5))
        self.assertEqual(launcher.status, "Typed 5 characters")
        event_cb("transcribing", 0)
        status_cb(protocol.DictationStatus.TRANSCRIBING)
        self.assertEqual(launcher.status, "Transcribing\u2026")


class TrayIconTests(unittest.TestCase):
    def test_icon_image_uses_state_colour_and_rejects_bad_colours(self):
        ready = passport.create_icon_image(FAKE_PIL, "ready")
        self.assertEqual(ready.ellipse_fill, passport.ICON_COLOURS["ready"])
        failed = passport.create_icon_image(FAKE_PIL, "failed")
        self.assertEqual(failed.ellipse_fill, passport.ICON_COLOURS["failed"])
        default = passport.create_icon_image(FAKE_PIL)
        self.assertEqual(default.ellipse_fill, passport.DEFAULT_ICON_COLOUR)
        custom = passport.create_icon_image(FAKE_PIL, (1, 2, 3, 4))
        self.assertEqual(custom.ellipse_fill, (1, 2, 3, 4))
        with self.assertRaises(ValueError):
            passport.create_icon_image(FAKE_PIL, "purple")
        with self.assertRaises(ValueError):
            passport.create_icon_image(FAKE_PIL, (1, 2, 3))
        with self.assertRaises(ValueError):
            passport.create_icon_image(FAKE_PIL, (1, 2, 3, 999))


class RetryLastDictationTests(unittest.TestCase):
    def make_launcher(self, **kwargs):
        fake = FakeBridge()
        launcher = passport.TrayLauncher(fake, stop_timeout=3.0, **kwargs)
        self.addCleanup(launcher.stop)
        self.assertTrue(launcher.start(passport.parse_tray_args(cli, [])))
        fake.wait_call(0)
        self.assertTrue(wait_until(lambda: launcher.status == "Ready"))
        return fake, launcher

    def test_retry_runs_off_thread_and_notifies(self):
        saved = {"exists": True}
        started = threading.Event()
        release = threading.Event()
        threads = []
        notifications = []

        def runner():
            threads.append(threading.get_ident())
            started.set()
            release.wait(3.0)
            saved["exists"] = False
            return True

        _fake, launcher = self.make_launcher(
            failed_wav_exists=lambda: saved["exists"],
            retry_runner=runner,
            on_notify=lambda message, title: notifications.append((message, title)),
        )
        self.assertTrue(launcher.can_retry_last)
        main_thread = threading.get_ident()
        self.assertTrue(launcher.retry_last_dictation())
        self.assertTrue(started.wait(3.0))
        self.assertNotEqual(threads[0], main_thread)
        self.assertFalse(launcher.retry_last_dictation())
        self.assertEqual(notifications, [])
        release.set()
        self.assertTrue(wait_until(lambda: notifications))
        self.assertEqual(
            notifications[-1], ("Text copied, paste with Ctrl+V", "Passport")
        )
        self.assertFalse(launcher.can_retry_last)

    def test_retry_disabled_without_saved_wav(self):
        called = []
        _fake, launcher = self.make_launcher(
            failed_wav_exists=lambda: False,
            retry_runner=lambda: called.append(1) or True,
        )
        self.assertFalse(launcher.can_retry_last)
        self.assertFalse(launcher.retry_last_dictation())
        time.sleep(0.05)
        self.assertEqual(called, [])

    def test_retry_failure_keeps_wav_and_skips_success_notification(self):
        notifications = []

        def runner():
            raise RuntimeError("Minutes missing")

        _fake, launcher = self.make_launcher(
            failed_wav_exists=lambda: True,
            retry_runner=runner,
            on_notify=lambda message, title: notifications.append((message, title)),
        )
        self.assertTrue(launcher.retry_last_dictation())
        self.assertTrue(wait_until(lambda: not launcher._retry_in_progress))
        self.assertEqual(notifications, [])
        self.assertTrue(launcher.can_retry_last)

    def test_default_retry_uses_minutes_and_clipboard(self):
        from pathlib import Path

        calls = {}
        notifications = []
        done = threading.Event()

        class FakeTranscriber:
            def __init__(self, exe, timeout=None):
                calls["transcriber"] = (exe, timeout)

        class FakeClipboard:
            pass

        def fake_retry(transcriber, clipboard):
            calls["retry"] = (transcriber, clipboard)
            return True

        with patch(
            "bridge.direct.latest_failed_wav", return_value=Path("saved.wav")
        ), patch("bridge.direct.find_minutes_exe", return_value="minutes.exe"), patch(
            "bridge.direct.MinutesTranscriber", FakeTranscriber
        ), patch("bridge.direct.WindowsClipboard", FakeClipboard), patch(
            "bridge.direct.retry_latest_failed_wav", side_effect=fake_retry
        ):
            fake = FakeBridge()
            launcher = passport.TrayLauncher(
                fake,
                stop_timeout=3.0,
                on_notify=lambda message, title: (
                    notifications.append((message, title)),
                    done.set(),
                ),
            )
            self.addCleanup(launcher.stop)
            self.assertTrue(launcher.start(passport.parse_tray_args(cli, [])))
            fake.wait_call(0)
            self.assertTrue(wait_until(lambda: launcher.status == "Ready"))
            self.assertTrue(launcher.can_retry_last)
            self.assertTrue(launcher.retry_last_dictation())
            self.assertTrue(done.wait(3.0))
        self.assertIn("transcriber", calls)
        self.assertEqual(calls["transcriber"][0], "minutes.exe")
        self.assertIsInstance(calls["retry"][0], FakeTranscriber)
        self.assertIsInstance(calls["retry"][1], FakeClipboard)
        self.assertEqual(
            notifications[-1], ("Text copied, paste with Ctrl+V", "Passport")
        )

    def test_default_retry_uses_live_polish_setting(self):
        from pathlib import Path

        calls = {}
        done = threading.Event()

        class FakeTranscriber:
            def __init__(self, exe, timeout=None):
                calls["transcriber"] = (exe, timeout)

            def transcribe(self, path):
                return "bonjour Kubernetes"

        class FakePolisher:
            def __init__(self, exe):
                calls["polisher"] = exe

            def polish(self, text):
                return "Bonjour, Kubernetes."

        def fake_retry(transcriber, clipboard):
            calls["text"] = transcriber.transcribe("saved.wav")
            return True

        with patch(
            "bridge.direct.latest_failed_wav", return_value=Path("saved.wav")
        ), patch("bridge.direct.find_minutes_exe", return_value="minutes.exe"), patch(
            "bridge.direct.MinutesTranscriber", FakeTranscriber
        ), patch("bridge.direct.MinutesPolisher", FakePolisher), patch(
            "bridge.direct.WindowsClipboard", lambda: object()
        ), patch(
            "bridge.direct.retry_latest_failed_wav", side_effect=fake_retry
        ):
            fake = FakeBridge()
            launcher = passport.TrayLauncher(
                fake,
                stop_timeout=3.0,
                on_notify=lambda message, title: done.set(),
            )
            self.addCleanup(launcher.stop)
            self.assertTrue(
                launcher.start(passport.parse_tray_args(cli, ["--polish"]))
            )
            fake.wait_call(0)
            self.assertTrue(wait_until(lambda: launcher.status == "Ready"))
            self.assertTrue(launcher.retry_last_dictation())
            self.assertTrue(done.wait(3.0))
        self.assertEqual(calls["polisher"], "minutes.exe")
        self.assertEqual(calls["text"], "Bonjour, Kubernetes.")

    def test_default_retry_respects_live_polish_toggle_off(self):
        from pathlib import Path

        calls = {}
        done = threading.Event()

        class FakeTranscriber:
            def __init__(self, exe, timeout=None):
                calls["transcriber"] = (exe, timeout)

            def transcribe(self, path):
                return "hello"

        def fake_retry(transcriber, clipboard):
            calls["wrapped"] = isinstance(transcriber, passport._PolishingTranscriber)
            return True

        with patch(
            "bridge.direct.latest_failed_wav", return_value=Path("saved.wav")
        ), patch("bridge.direct.find_minutes_exe", return_value="minutes.exe"), patch(
            "bridge.direct.MinutesTranscriber", FakeTranscriber
        ), patch(
            "bridge.direct.MinutesPolisher", lambda exe: object()
        ), patch(
            "bridge.direct.WindowsClipboard", lambda: object()
        ), patch(
            "bridge.direct.retry_latest_failed_wav", side_effect=fake_retry
        ):
            fake = FakeBridge()
            launcher = passport.TrayLauncher(
                fake,
                stop_timeout=3.0,
                on_notify=lambda message, title: done.set(),
            )
            self.addCleanup(launcher.stop)
            self.assertTrue(
                launcher.start(passport.parse_tray_args(cli, ["--polish"]))
            )
            fake.wait_call(0)
            self.assertTrue(wait_until(lambda: launcher.status == "Ready"))
            self.assertTrue(launcher.set_polish(False))
            self.assertTrue(launcher.retry_last_dictation())
            self.assertTrue(done.wait(3.0))
        self.assertFalse(calls["wrapped"])


class ProgressWiringTests(unittest.TestCase):
    def test_launcher_creates_fresh_progress_per_session_and_passes_it(self):
        bridge = ProgressBridge()
        factory = FakeProgressFactory()
        launcher = passport.TrayLauncher(
            bridge, stop_timeout=3.0, progress_factory=factory
        )
        self.addCleanup(launcher.stop)
        args = passport.parse_tray_args(cli, [])
        self.assertTrue(launcher.start(args))
        bridge.wait_call(0)
        self.assertEqual(len(factory.instances), 1)
        first = factory.instances[0]
        self.assertIs(launcher.dictation_progress, first)
        self.assertIs(bridge.progress_args[0], first)

        self.assertTrue(launcher.start(args))
        bridge.wait_call(1)
        self.assertEqual(len(factory.instances), 2)
        second = factory.instances[1]
        self.assertIsNot(first, second)
        self.assertIs(launcher.dictation_progress, second)
        self.assertIs(bridge.progress_args[1], second)
        self.assertGreaterEqual(first.reset_count, 1)

        self.assertTrue(launcher.stop())
        self.assertGreaterEqual(second.reset_count, 1)

    def test_progress_resets_when_session_ends_unexpectedly(self):
        bridge = ProgressBridge(failures_remaining=1)
        factory = FakeProgressFactory()
        launcher = passport.TrayLauncher(
            bridge, stop_timeout=3.0, progress_factory=factory
        )
        self.addCleanup(launcher.stop)
        self.assertTrue(launcher.start(passport.parse_tray_args(cli, [])))
        bridge.wait_call(0)
        progress = factory.instances[0]
        self.assertTrue(wait_until(lambda: progress.reset_count >= 1))
        self.assertTrue(wait_until(lambda: launcher.state == "stopped"))

    def test_unsupported_bridge_does_not_receive_progress_keyword(self):
        bridge = FakeBridge()
        factory = FakeProgressFactory()
        launcher = passport.TrayLauncher(
            bridge, stop_timeout=3.0, progress_factory=factory
        )
        self.addCleanup(launcher.stop)
        self.assertTrue(launcher.start(passport.parse_tray_args(cli, [])))
        bridge.wait_call(0)
        self.assertEqual(len(factory.instances), 1)
        self.assertIs(launcher.dictation_progress, factory.instances[0])
        self.assertTrue(launcher.active)

    def test_run_tray_wires_progress_source_and_home_breakdown(self):
        bridge = ProgressBridge()
        factory = FakeProgressFactory()
        launcher = passport.TrayLauncher(
            bridge, stop_timeout=3.0, progress_factory=factory
        )
        self.addCleanup(launcher.stop)
        observed = {}

        def play(icon, ui):
            self.assertTrue(
                wait_until(
                    lambda: launcher.status == "Ready"
                    and ui.progress_source is not None
                    and launcher.dictation_progress is not None
                )
            )
            progress = launcher.dictation_progress
            observed["source"] = ui.progress_source() is progress
            progress.set_snapshot(
                phase="typed",
                job_id=4,
                transcription_s=3.0,
                polishing_s=5.0,
                total_s=8.0,
                outcome="timeout",
                can_skip=False,
            )
            bridge.on_dictation_status(protocol.DictationStatus.TYPED(42))
            self.assertTrue(
                wait_until(
                    lambda: ui.views
                    and ui.views[-1].breakdown is not None
                    and ui.views[-1].breakdown.outcome == "timeout"
                )
            )
            observed["breakdown"] = ui.views[-1].breakdown

        code, _pystray, _ui = run_fake_tray(
            passport.parse_tray_args(cli, []),
            play,
            bridge_cli=bridge,
            launcher=launcher,
        )
        self.assertEqual(code, 0)
        self.assertTrue(observed["source"])
        breakdown = observed["breakdown"]
        self.assertEqual(breakdown.heading, "Last dictation")
        self.assertEqual(breakdown.total, "8s total")
        self.assertEqual(breakdown.outcome_label, "Timed out")


class RunTrayTests(unittest.TestCase):
    def test_run_tray_syncs_tooltip_menu_icon_window_and_recover(self):
        fake = FakeBridge()
        saved = {"exists": False}
        retry_started = threading.Event()
        retry_release = threading.Event()
        retry_threads = []

        def runner():
            retry_threads.append(threading.get_ident())
            retry_started.set()
            retry_release.wait(3.0)
            saved["exists"] = False
            return True

        launcher = passport.TrayLauncher(
            fake,
            stop_timeout=3.0,
            failed_wav_exists=lambda: saved["exists"],
            retry_runner=runner,
        )
        self.addCleanup(launcher.stop)
        args = passport.parse_tray_args(cli, [])
        observed = {}

        def play(icon, ui):
            self.assertTrue(icon.detached)
            self.assertTrue(
                wait_until(
                    lambda: fake.on_dictation_status is not None
                    and launcher.status == "Ready"
                )
            )
            observed["title_ready"] = icon.title
            observed["menu_ready"] = icon.menu.items[0].label()
            observed["image_ready"] = icon.icon.ellipse_fill
            observed["window_ready"] = ui.views[-1]
            recover = icon.menu.find("Recover last dictation")
            observed["visible_without_wav"] = recover.visible()
            saved["exists"] = True
            observed["visible_with_wav"] = recover.visible()

            status_cb = fake.on_dictation_status
            status_cb(protocol.DictationStatus.TRANSCRIBING)
            observed["title_transcribing"] = icon.title
            observed["image_transcribing"] = icon.icon.ellipse_fill
            status_cb(protocol.DictationStatus.TYPED(1196))
            observed["title_typed"] = icon.title
            status_cb(protocol.DictationStatus.FAILED(protocol.FAILED_TIMEOUT))
            observed["title_failed"] = icon.title
            observed["menu_failed"] = icon.menu.items[0].label()
            observed["image_failed"] = icon.icon.ellipse_fill
            observed["window_failed"] = ui.views[-1]
            observed["failed_notifications"] = list(icon.notifications)

            recover.action(icon, recover)
            self.assertTrue(retry_started.wait(3.0))
            observed["retry_off_thread"] = retry_threads[0] != threading.get_ident()
            retry_release.set()
            self.assertTrue(
                wait_until(
                    lambda: any(
                        message == "Text copied, paste with Ctrl+V"
                        for message, _title in icon.notifications
                    )
                )
            )
            observed["visible_after_retry"] = recover.visible()

        code, pystray, _ui = run_fake_tray(
            args, play, bridge_cli=fake, launcher=launcher
        )
        self.assertEqual(code, 0)
        self.assertEqual(len(pystray.icons), 1)
        self.assertTrue(pystray.icons[0].stopped)
        self.assertEqual(observed["title_ready"], "Ready")
        self.assertEqual(observed["menu_ready"], "Ready")
        self.assertEqual(observed["image_ready"], passport.ICON_COLOURS["ready"])
        self.assertEqual(observed["window_ready"].title, "Ready")
        self.assertIn("Hold", observed["window_ready"].detail)
        self.assertFalse(observed["visible_without_wav"])
        self.assertTrue(observed["visible_with_wav"])
        self.assertEqual(observed["title_transcribing"], "Transcribing\u2026")
        self.assertEqual(
            observed["image_transcribing"], passport.ICON_COLOURS["transcribing"]
        )
        self.assertEqual(observed["title_typed"], "Typed 1,196 characters")
        self.assertEqual(observed["title_failed"], "Failed: Minutes took too long")
        self.assertEqual(observed["menu_failed"], "Failed: Minutes took too long")
        self.assertEqual(observed["image_failed"], passport.ICON_COLOURS["failed"])
        self.assertTrue(observed["window_failed"].can_recover)
        message, title = observed["failed_notifications"][0]
        self.assertIn("Minutes took too long", message)
        self.assertIn("audio was kept", message)
        self.assertEqual(title, "Passport")
        self.assertTrue(observed["retry_off_thread"])
        self.assertFalse(observed["visible_after_retry"])

    def test_left_click_opens_the_window_and_quit_ends_the_app(self):
        fake = FakeBridge()
        launcher = passport.TrayLauncher(fake, stop_timeout=3.0)
        self.addCleanup(launcher.stop)
        observed = {}

        def play(icon, ui):
            self.assertTrue(wait_until(lambda: launcher.status == "Ready"))
            open_item = icon.menu.find("Open Passport")
            observed["default"] = open_item.kwargs.get("default")
            open_item.action(icon, open_item)
            observed["home"] = ui.homes[-1][0]
            quit_item = icon.menu.find("Quit")
            quit_item.action(icon, quit_item)
            observed["quit"] = ui.quit_count

        code, _pystray, _ui = run_fake_tray(
            passport.parse_tray_args(cli, []), play, bridge_cli=fake, launcher=launcher
        )
        self.assertEqual(code, 0)
        self.assertTrue(observed["default"])
        self.assertEqual(observed["home"].title, "Ready")
        self.assertIsNone(observed["home"].start_at_signin)
        self.assertEqual(observed["quit"], 1)
        self.assertEqual(fake.active, 0)

    def test_second_start_shows_the_window(self):
        fake = FakeBridge()
        launcher = passport.TrayLauncher(fake, stop_timeout=3.0)
        self.addCleanup(launcher.stop)

        class Instance:
            def on_show_request(self, callback):
                self.show = callback

        instance = Instance()

        def play(icon, ui):
            instance.show()

        _code, _pystray, ui = run_fake_tray(
            passport.parse_tray_args(cli, []),
            play,
            bridge_cli=fake,
            launcher=launcher,
            instance=instance,
        )
        self.assertEqual(len(ui.homes), 1)

    def test_tray_tooltip_matches_menu_for_elsewhere_and_not_paired(self):
        fake = FakeBridge()
        launcher = passport.TrayLauncher(fake, stop_timeout=3.0)
        self.addCleanup(launcher.stop)
        observed = {}

        def play(icon, ui):
            self.assertTrue(
                wait_until(lambda: fake.on_event is not None and launcher.status == "Ready")
            )
            fake.on_event("elsewhere", 1)
            observed["elsewhere"] = (icon.title, icon.menu.items[0].label())
            observed["elsewhere_image"] = icon.icon.ellipse_fill
            fake.on_event("not_paired", 1)
            observed["not_paired"] = (icon.title, icon.menu.items[0].label())

        run_fake_tray(
            passport.parse_tray_args(cli, []), play, bridge_cli=fake, launcher=launcher
        )
        self.assertEqual(observed["elsewhere"], ("In use on another computer",) * 2)
        self.assertEqual(observed["elsewhere_image"], passport.ICON_COLOURS["elsewhere"])
        self.assertEqual(observed["not_paired"], ("Not set up with this computer",) * 2)

    def test_advanced_switches_mode_and_saves_it(self):
        fake = FakeBridge()
        launcher = passport.TrayLauncher(
            fake, stop_timeout=3.0, sounddevice_factory=FakeSoundDevice
        )
        self.addCleanup(launcher.stop)
        saved = []
        observed = {}

        def play(icon, ui):
            self.assertTrue(wait_until(lambda: launcher.status == "Ready"))
            advanced = icon.menu.find("Advanced").action
            observed["direct_checked"] = advanced.find("Type directly").kwargs["checked"](None)
            cable = advanced.find("Send audio to VB-Cable")
            cable.action(icon, cable)
            self.assertTrue(wait_until(lambda: launcher.mode == "cable"))
            observed["cable_checked"] = cable.kwargs["checked"](None)

        run_fake_tray(
            passport.parse_tray_args(cli, []),
            play,
            bridge_cli=fake,
            launcher=launcher,
            save_mode=saved.append,
        )
        self.assertTrue(observed["direct_checked"])
        self.assertTrue(observed["cable_checked"])
        self.assertEqual(saved, ["cable"])
        self.assertEqual(fake.calls[-1].args.mode, "cable")


class TrayPolishTests(unittest.TestCase):
    def test_polish_item_is_checkable_below_open_and_toggles_live(self):
        fake = FakeBridge()
        launcher = passport.TrayLauncher(fake, stop_timeout=3.0)
        self.addCleanup(launcher.stop)
        saved = []
        observed = {}

        def play(icon, ui):
            self.assertTrue(
                wait_until(
                    lambda: launcher.status == "Ready"
                    and fake.on_dictation_event is not None
                )
            )
            labels = [item.label() for item in icon.menu.items]
            observed["below_open"] = labels.index(
                "Polish dictation with AI"
            ) > labels.index("Open Passport")
            polish = icon.menu.find("Polish dictation with AI")
            observed["visible_direct"] = polish.visible()
            observed["checked_initial"] = polish.checked()
            before = len(fake.calls)
            polish.action(icon, polish)
            observed["checked_on"] = polish.checked()
            observed["live_on"] = fake.last_args.polish
            observed["saved_on"] = list(saved)
            observed["no_restart"] = (
                len(fake.calls) == before and launcher.active
            )
            polish.action(icon, polish)
            observed["checked_off"] = polish.checked()
            observed["live_off"] = fake.last_args.polish
            observed["saved_off"] = list(saved)

        code, _pystray, _ui = run_fake_tray(
            passport.parse_tray_args(cli, []),
            play,
            bridge_cli=fake,
            launcher=launcher,
            save_polish=saved.append,
        )
        self.assertEqual(code, 0)
        self.assertTrue(observed["below_open"])
        self.assertTrue(observed["visible_direct"])
        self.assertFalse(observed["checked_initial"])
        self.assertTrue(observed["checked_on"])
        self.assertTrue(observed["live_on"])
        self.assertEqual(observed["saved_on"], [True])
        self.assertTrue(observed["no_restart"])
        self.assertFalse(observed["checked_off"])
        self.assertFalse(observed["live_off"])
        self.assertEqual(observed["saved_off"], [True, False])

    def test_polish_save_failure_does_not_activate_and_notifies(self):
        fake = FakeBridge()
        launcher = passport.TrayLauncher(fake, stop_timeout=3.0)
        self.addCleanup(launcher.stop)
        observed = {}

        def fail_save(enabled):
            raise OSError("read only")

        def play(icon, ui):
            self.assertTrue(wait_until(lambda: launcher.status == "Ready"))
            polish = icon.menu.find("Polish dictation with AI")
            before = len(fake.calls)
            polish.action(icon, polish)
            observed["checked"] = polish.checked()
            observed["live"] = fake.last_args.polish
            observed["active"] = launcher.active
            observed["no_restart"] = len(fake.calls) == before
            observed["notifications"] = list(icon.notifications)

        code, _pystray, _ui = run_fake_tray(
            passport.parse_tray_args(cli, []),
            play,
            bridge_cli=fake,
            launcher=launcher,
            save_polish=fail_save,
        )
        self.assertEqual(code, 0)
        self.assertFalse(observed["checked"])
        self.assertFalse(observed["live"])
        self.assertTrue(observed["active"])
        self.assertTrue(observed["no_restart"])
        self.assertEqual(len(observed["notifications"]), 1)
        message, title = observed["notifications"][0]
        self.assertIn("Could not save", message)
        self.assertEqual(title, "Passport")

    def test_polish_save_failure_on_off_disables_session_and_says_restart_restores(self):
        fake = FakeBridge()
        launcher = passport.TrayLauncher(fake, stop_timeout=3.0)
        self.addCleanup(launcher.stop)
        observed = {}

        def fail_save(enabled):
            raise OSError("read only")

        def play(icon, ui):
            self.assertTrue(wait_until(lambda: launcher.status == "Ready"))
            self.assertTrue(launcher.polish)
            polish = icon.menu.find("Polish dictation with AI")
            before = len(fake.calls)
            polish.action(icon, polish)
            observed["checked"] = polish.checked()
            observed["live"] = fake.last_args.polish
            observed["active"] = launcher.active
            observed["no_restart"] = len(fake.calls) == before
            observed["notifications"] = list(icon.notifications)

        code, _pystray, _ui = run_fake_tray(
            passport.parse_tray_args(cli, ["--polish"]),
            play,
            bridge_cli=fake,
            launcher=launcher,
            save_polish=fail_save,
        )
        self.assertEqual(code, 0)
        self.assertFalse(observed["checked"])
        self.assertFalse(observed["live"])
        self.assertTrue(observed["active"])
        self.assertTrue(observed["no_restart"])
        self.assertEqual(len(observed["notifications"]), 1)
        message, title = observed["notifications"][0]
        self.assertIn("off for this session", message)
        self.assertIn("Restart restores", message)
        self.assertEqual(title, "Passport")

    def test_polish_item_is_hidden_outside_direct_mode(self):
        fake = FakeBridge()
        launcher = passport.TrayLauncher(fake, stop_timeout=3.0)
        self.addCleanup(launcher.stop)
        observed = {}

        def play(icon, ui):
            self.assertTrue(wait_until(lambda: launcher.status == "Ready"))
            observed["visible"] = icon.menu.find(
                "Polish dictation with AI"
            ).visible()

        run_fake_tray(
            passport.parse_tray_args(
                cli, ["--mode", "cable", "--audio-device", "1"]
            ),
            play,
            bridge_cli=fake,
            launcher=launcher,
        )
        self.assertFalse(observed["visible"])


class SetupTests(unittest.TestCase):
    def test_first_run_opens_setup_before_the_bridge_starts(self):
        fake = FakeBridge()
        launcher = passport.TrayLauncher(fake, stop_timeout=3.0)
        self.addCleanup(launcher.stop)
        observed = {}

        def play(icon, ui):
            observed["setups"] = len(ui.setups)
            observed["bridge_calls"] = len(fake.calls)

        run_fake_tray(
            passport.parse_tray_args(cli, []),
            play,
            bridge_cli=fake,
            launcher=launcher,
            first_run=True,
        )
        self.assertEqual(observed, {"setups": 1, "bridge_calls": 0})

    def test_main_passes_first_run_to_the_tray(self):
        seen = {}
        logs = tempfile.TemporaryDirectory()
        self.addCleanup(logs.cleanup)
        patches = {
            "needs_setup": lambda: True,
            "run_tray": lambda args, **kwargs: seen.update(kwargs) or 0,
            "_TimestampedLog": lambda path: sys.stderr,
            "log_path": lambda: Path(logs.name) / "bridge.log",
        }
        for name, value in patches.items():
            original = getattr(passport, name)
            setattr(passport, name, value)
            self.addCleanup(setattr, passport, name, original)
        claim = passport.single_instance.claim
        passport.single_instance.claim = lambda: None
        self.addCleanup(setattr, passport.single_instance, "claim", claim)
        stdout, stderr = sys.stdout, sys.stderr
        self.addCleanup(setattr, sys, "stdout", stdout)
        self.addCleanup(setattr, sys, "stderr", stderr)
        self.assertEqual(passport.main([], bridge_cli=cli), 0)
        self.assertTrue(seen["first_run"])
        run = passport.lifecycle.read_run(Path(logs.name) / "run.json")
        self.assertTrue(run.clean)

    def test_second_start_asks_the_first_to_show_and_exits(self):
        class Taken:
            first = False
            asked = 0

            def ask_first_to_show(self):
                self.asked += 1

        taken = Taken()
        claim = passport.single_instance.claim
        passport.single_instance.claim = lambda: taken
        self.addCleanup(setattr, passport.single_instance, "claim", claim)
        run_tray = passport.run_tray
        passport.run_tray = lambda *a, **k: self.fail("a second tray started")
        self.addCleanup(setattr, passport, "run_tray", run_tray)
        self.assertEqual(passport.main([], bridge_cli=cli), 0)
        self.assertEqual(taken.asked, 1)

    def test_first_setup_closed_without_a_passport_installs_once_named(self):
        # The companion works without the hardware, so it installs like a paired app.
        for named in (True, False):
            with self.subTest(named=named):
                fake = FakeBridge()
                launcher = passport.TrayLauncher(fake, stop_timeout=3.0)
                self.addCleanup(launcher.stop)
                sign_in = FakeSignIn(available=True)
                original = passport.needs_setup
                passport.needs_setup = lambda: not named
                self.addCleanup(setattr, passport, "needs_setup", original)
                observed = {}

                def play(icon, ui):
                    on_paired, on_closed = ui.setups[-1]
                    on_closed(False)
                    observed["started"] = wait_until(lambda: fake.active == 1)
                    observed["installed"] = wait_until(lambda: sign_in.on, timeout=1.0)

                run_fake_tray(
                    passport.parse_tray_args(cli, []),
                    play,
                    bridge_cli=fake,
                    launcher=launcher,
                    first_run=True,
                    sign_in=sign_in,
                )
                self.assertTrue(observed["started"])
                self.assertEqual(observed["installed"], named)

    def test_set_up_stops_bridge_then_reconnects_with_the_new_name(self):
        fake = FakeBridge()
        launcher = passport.TrayLauncher(fake, stop_timeout=3.0)
        self.addCleanup(launcher.stop)
        args = passport.parse_tray_args(cli, [])
        renamed = passport.parse_tray_args(cli, ["--name", "Desk PC"])
        sign_in = FakeSignIn(available=True)
        observed = {}

        def play(icon, ui):
            self.assertTrue(wait_until(lambda: len(fake.calls) == 1 and fake.active == 1))
            item = icon.menu.find("Set up Passport\u2026")
            item.action(icon, item)
            self.assertTrue(wait_until(lambda: fake.active == 0))
            item.action(icon, item)
            observed["windows"] = len(ui.setups)
            on_paired, on_closed = ui.setups[-1]
            on_paired()
            self.assertTrue(wait_until(lambda: len(fake.calls) == 2 and fake.active == 1))
            self.assertTrue(wait_until(lambda: sign_in.on))
            on_closed(True)
            observed["calls_after_close"] = len(fake.calls)

        run_fake_tray(
            args,
            play,
            reload_args=lambda: renamed,
            bridge_cli=fake,
            launcher=launcher,
            sign_in=sign_in,
        )
        self.assertEqual(observed["windows"], 2)
        self.assertEqual(observed["calls_after_close"], 2)
        self.assertEqual(fake.calls[1].args.name, "Desk PC")

    def test_task_files_go_where_the_harness_sandbox_allows_writing(self):
        from bridge import dsh_engine, office_com

        with tempfile.TemporaryDirectory() as tmp, \
                patch.dict(os.environ, {"LOCALAPPDATA": tmp}), \
                patch.object(office_com, "discover_active_document", return_value=None):
            workbench = passport.build_task_workbench("tidy a list", skills_root=Path(tmp))
            self.assertTrue(Path(workbench.work_dir).is_dir())
            self.assertIn(dsh_engine.dsh_workspace(), Path(workbench.work_dir).resolve().parents)

    def test_dictation_settings_opens_the_engine_window(self):
        fake = FakeBridge()
        launcher = passport.TrayLauncher(fake, stop_timeout=3.0)
        self.addCleanup(launcher.stop)
        opened = []

        def play(icon, ui):
            item = icon.menu.find("Dictation settings\u2026")
            item.action(icon, item)
            self.assertTrue(wait_until(lambda: opened))

        with patch("bridge.direct.find_minutes_exe", return_value="C:/E/minutes.exe"), \
                patch.object(passport.engine, "open_settings", opened.append):
            run_fake_tray(
                passport.parse_tray_args(cli, []), play, bridge_cli=fake, launcher=launcher
            )
        self.assertEqual(opened, ["C:/E/minutes.exe"])

    def test_closing_setup_without_pairing_reconnects(self):
        fake = FakeBridge()
        launcher = passport.TrayLauncher(fake, stop_timeout=3.0)
        self.addCleanup(launcher.stop)

        def play(icon, ui):
            self.assertTrue(wait_until(lambda: fake.active == 1))
            item = icon.menu.find("Set up Passport\u2026")
            item.action(icon, item)
            self.assertTrue(wait_until(lambda: fake.active == 0))
            ui.setups[-1][1](False)
            self.assertTrue(wait_until(lambda: len(fake.calls) == 2 and fake.active == 1))

        run_fake_tray(
            passport.parse_tray_args(cli, []), play, bridge_cli=fake, launcher=launcher
        )


class VoiceEditConfigTests(unittest.TestCase):
    def test_edit_defaults_false_round_trips_and_survives_other_settings(self):
        path = Path(tempfile.gettempdir()) / f"passport_edit_{time.time_ns()}.json"
        self.addCleanup(lambda: path.exists() and path.unlink())
        self.assertIsNone(passport.config.load(path))
        passport.config.save(passport.config.Config("Office", "direct"), path)
        loaded = passport.config.load(path)
        self.assertFalse(loaded.edit)
        self.assertFalse(json.loads(path.read_text(encoding="utf-8"))["edit"])

        passport.config.save(
            passport.config.Config("Office", "cable", True, True), path
        )
        loaded = passport.config.load(path)
        self.assertTrue(loaded.edit)
        self.assertTrue(loaded.polish)

        path.write_text(
            json.dumps({"name": "Office", "mode": "direct", "edit": "yes"}),
            encoding="utf-8",
        )
        self.assertFalse(passport.config.load(path).edit)

        saved_config = passport.config.Config("Office", "direct", True, True)
        with patch.object(passport.config, "load", return_value=saved_config), \
                patch.object(passport.config, "save") as save:
            passport.save_mode("cable")
        save.assert_called_once_with(
            passport.config.Config("Office", "cable", True, True)
        )
        with patch.object(passport.config, "load", return_value=saved_config), \
                patch.object(passport.config, "save") as save:
            passport.save_polish(False)
        save.assert_called_once_with(
            passport.config.Config("Office", "direct", False, True)
        )
        with patch.object(passport.config, "load", return_value=saved_config), \
                patch.object(passport.config, "save") as save:
            passport.save_edit(False)
        save.assert_called_once_with(
            passport.config.Config("Office", "direct", True, False)
        )

    def test_saved_edit_is_a_tray_default(self):
        saved = passport.config.Config("Office", "direct", False, True)
        with patch.object(passport.config, "load", return_value=saved):
            args = passport.parse_tray_args(cli, [])
        self.assertTrue(args.edit)
        self.assertFalse(args.polish)

    def test_save_config_keep_ask_preserves_ask_key(self):
        from bridge.ui import save_config_keep_ask

        with tempfile.TemporaryDirectory() as tmp:
            target = Path(tmp) / "config.json"
            target.write_text(
                json.dumps(
                    {
                        "name": "Old",
                        "mode": "direct",
                        "polish": False,
                        "edit": False,
                        "ask": False,
                        "ask_web": False,
                    }
                ),
                encoding="utf-8",
            )
            with patch.object(passport.config, "config_path", return_value=target):
                save_config_keep_ask(
                    passport.config.Config("Desk PC", "direct", False, False)
                )
            data = json.loads(target.read_text(encoding="utf-8"))
            self.assertEqual(data["name"], "Desk PC")
            self.assertEqual(data["mode"], "direct")
            self.assertIs(data["ask"], False)
            self.assertIs(data["ask_web"], False)
            self.assertEqual([p.name for p in Path(tmp).iterdir()], ["config.json"])

    def test_save_ask_web_persists_and_is_preserved_by_other_saves(self):
        with tempfile.TemporaryDirectory() as tmp:
            target = Path(tmp) / "config.json"
            with patch.object(passport.config, "config_path", return_value=target):
                self.assertTrue(passport.load_ask_web())
                passport.save_ask_web(False)
                self.assertFalse(passport.load_ask_web())
                data = json.loads(target.read_text(encoding="utf-8"))
                self.assertIs(data["ask_web"], False)
                self.assertEqual(data["mode"], "direct")
                passport.save_ask(True)
                passport.save_mode("cable")
                data = json.loads(target.read_text(encoding="utf-8"))
                self.assertEqual(data["mode"], "cable")
                self.assertIs(data["ask_web"], False)
                self.assertIs(data["ask"], True)
                passport.save_polish(True)
                data = json.loads(target.read_text(encoding="utf-8"))
                self.assertIs(data["ask_web"], False)
                self.assertIs(data["ask"], True)
                passport.save_edit(True)
                data = json.loads(target.read_text(encoding="utf-8"))
                self.assertIs(data["ask_web"], False)
                self.assertIs(data["ask"], True)
                passport.save_ask_web(True)
                self.assertTrue(passport.load_ask_web())
                target.write_text("{broken", encoding="utf-8")
                self.assertTrue(passport.load_ask_web())
                target.write_text("[]", encoding="utf-8")
                self.assertTrue(passport.load_ask_web())

    def test_save_config_keep_ask_without_ask_key(self):
        from bridge.ui import save_config_keep_ask

        with tempfile.TemporaryDirectory() as tmp:
            target = Path(tmp) / "config.json"
            target.write_text(
                json.dumps({"name": "Old", "mode": "direct", "polish": True}),
                encoding="utf-8",
            )
            with patch.object(passport.config, "config_path", return_value=target):
                save_config_keep_ask(
                    passport.config.Config("Desk PC", "direct", True, False)
                )
            data = json.loads(target.read_text(encoding="utf-8"))
            self.assertEqual(data["name"], "Desk PC")
            self.assertTrue(data["polish"])
            self.assertNotIn("ask", data)

    def test_onboarding_name_update_preserves_edit(self):
        from bridge.onboarding import SetupController, SubmitName

        saved = []
        controller = SetupController(
            post=lambda work: None,
            on_change=lambda state: None,
            on_paired=lambda: None,
            find_minutes=lambda: "minutes.exe",
            load_config=lambda: passport.config.Config("Old", "direct", True, True),
            save_config=saved.append,
            default_name=lambda: "Laptop",
            spawn=lambda work: None,
        )
        self.addCleanup(controller.close)
        controller.dispatch(SubmitName("Desk PC"))
        self.assertEqual(
            saved,
            [passport.config.Config("Desk PC", "direct", True, True)],
        )


class RememberSpellingTrayTests(unittest.TestCase):
    def run_item(self, outcome, term):
        from bridge import direct, vocabulary

        fake = FakeBridge()
        launcher = passport.TrayLauncher(fake, stop_timeout=3.0)
        self.addCleanup(launcher.stop)
        tracker = FakeLastWindow()
        seen = {}

        def play(icon, ui):
            labels = [item.label() for item in icon.menu.items]
            seen["after_edit"] = labels.index("Remember spelling") == (
                labels.index("Edit selected text by voice") + 1
            )
            item = icon.menu.find("Remember spelling")
            seen["visible"] = item.visible()
            item.action(icon, item)
            seen["notified"] = wait_until(lambda: icon.notifications)
            seen["notifications"] = list(icon.notifications)

        def fake_remember(tracker_arg, selection, exe, **kwargs):
            seen["tracker"] = tracker_arg
            seen["exe"] = exe
            return outcome, term

        with patch.object(direct, "find_minutes_exe", return_value="C:/M/minutes.exe"), \
                patch.object(vocabulary, "remember_spelling", fake_remember), \
                patch("bridge.copy_selection.AnySelection", lambda: object()):
            code, _pystray, _ui = run_fake_tray(
                passport.parse_tray_args(cli, []),
                play,
                bridge_cli=fake,
                launcher=launcher,
                last_window=tracker,
            )
        self.assertEqual(code, 0)
        self.assertTrue(tracker.started)
        self.assertTrue(tracker.stopped)
        self.assertIs(seen["tracker"], tracker)
        self.assertEqual(seen["exe"], "C:/M/minutes.exe")
        self.assertTrue(seen["after_edit"])
        self.assertTrue(seen["visible"])
        return seen["notifications"]

    def test_item_notifies_the_saved_message(self):
        notes = self.run_item(passport.vocabulary.Outcome.SAVED, "KPro")
        self.assertEqual(
            notes,
            [('Remembered "KPro". Dictation and AI polishing will use this spelling.', "Passport")],
        )

    def test_item_notifies_when_nothing_is_selected(self):
        notes = self.run_item(passport.vocabulary.Outcome.NO_SELECTION, None)
        self.assertIn("Select a word or name", notes[0][0])


class VoiceEditTrayTests(unittest.TestCase):
    def test_edit_opt_in_item_is_checkable_explains_privacy_and_toggles_live(self):
        fake = FakeBridge()
        launcher = passport.TrayLauncher(fake, stop_timeout=3.0)
        self.addCleanup(launcher.stop)
        saved = []
        observed = {}

        def play(icon, ui):
            self.assertTrue(
                wait_until(lambda: launcher.status == "Ready")
            )
            labels = [item.label() for item in icon.menu.items]
            observed["below_open"] = labels.index(
                "Edit selected text by voice"
            ) > labels.index("Open Passport")
            edit = icon.menu.find("Edit selected text by voice")
            observed["visible_direct"] = edit.visible()
            observed["checked_initial"] = edit.checked()
            before = len(fake.calls)
            edit.action(icon, edit)
            observed["checked_on"] = edit.checked()
            observed["live_on"] = fake.last_args.edit
            observed["saved_on"] = list(saved)
            observed["no_restart"] = (
                len(fake.calls) == before and launcher.active
            )
            observed["notifications"] = list(icon.notifications)
            edit.action(icon, edit)
            observed["checked_off"] = edit.checked()
            observed["live_off"] = fake.last_args.edit
            observed["saved_off"] = list(saved)

        with edit_support() as calls:
            code, _pystray, _ui = run_fake_tray(
                passport.parse_tray_args(cli, []),
                play,
                bridge_cli=fake,
                launcher=launcher,
                save_edit=saved.append,
            )
        self.assertEqual(code, 0)
        self.assertEqual(calls["find"], [None])
        self.assertEqual(calls["support"], ["C:/Minutes/Minutes.exe"])
        self.assertTrue(observed["below_open"])
        self.assertTrue(observed["visible_direct"])
        self.assertFalse(observed["checked_initial"])
        self.assertTrue(observed["checked_on"])
        self.assertTrue(observed["live_on"])
        self.assertEqual(observed["saved_on"], [True])
        self.assertTrue(observed["no_restart"])
        message, title = observed["notifications"][0]
        self.assertIn("selected text", message)
        self.assertIn("instruction", message)
        self.assertIn("DeepSeek", message)
        self.assertIn("Custom Words", message)
        self.assertEqual(title, "Passport")
        self.assertFalse(observed["checked_off"])
        self.assertFalse(observed["live_off"])
        self.assertEqual(observed["saved_off"], [True, False])

    def test_edit_save_failure_stays_off_and_item_hidden_in_cable(self):
        fake = FakeBridge()
        launcher = passport.TrayLauncher(fake, stop_timeout=3.0)
        self.addCleanup(launcher.stop)
        observed = {}

        def fail_save(enabled):
            raise OSError("read only")

        def play(icon, ui):
            self.assertTrue(wait_until(lambda: launcher.status == "Ready"))
            observed["visible_cable"] = icon.menu.find(
                "Edit selected text by voice"
            ).visible()

        run_fake_tray(
            passport.parse_tray_args(cli, ["--mode", "cable", "--audio-device", "1"]),
            play,
            bridge_cli=fake,
            launcher=launcher,
        )
        self.assertFalse(observed["visible_cable"])

        fake = FakeBridge()
        launcher = passport.TrayLauncher(fake, stop_timeout=3.0)
        self.addCleanup(launcher.stop)
        observed = {}

        def play_direct(icon, ui):
            self.assertTrue(wait_until(lambda: launcher.status == "Ready"))
            edit = icon.menu.find("Edit selected text by voice")
            edit.action(icon, edit)
            observed["checked"] = edit.checked()
            observed["live"] = fake.last_args.edit
            observed["notifications"] = list(icon.notifications)

        with edit_support():
            run_fake_tray(
                passport.parse_tray_args(cli, []),
                play_direct,
                bridge_cli=fake,
                launcher=launcher,
                save_edit=fail_save,
            )
        self.assertFalse(observed["checked"])
        self.assertFalse(observed["live"])
        self.assertIn("Could not save", observed["notifications"][0][0])

    def test_edit_opt_in_preflights_same_minutes_exe_and_unsupported_engine(self):
        fake = FakeBridge()
        launcher = passport.TrayLauncher(fake, stop_timeout=3.0)
        self.addCleanup(launcher.stop)
        saved = []
        observed = {}

        def play(icon, ui):
            self.assertTrue(wait_until(lambda: launcher.status == "Ready"))
            edit = icon.menu.find("Edit selected text by voice")
            before = len(fake.calls)
            edit.action(icon, edit)
            observed["checked"] = edit.checked()
            observed["live"] = fake.last_args.edit
            observed["active"] = launcher.active
            observed["no_restart"] = len(fake.calls) == before
            observed["notifications"] = list(icon.notifications)

        args = passport.parse_tray_args(
            cli, ["--minutes-exe", "D:/Custom/Minutes.exe"]
        )
        with edit_support(
            supported=False, find_exe="D:/Custom/Minutes.exe"
        ) as calls:
            code, _pystray, _ui = run_fake_tray(
                args,
                play,
                bridge_cli=fake,
                launcher=launcher,
                save_edit=saved.append,
            )
        self.assertEqual(code, 0)
        self.assertFalse(observed["checked"])
        self.assertFalse(observed["live"])
        self.assertTrue(observed["active"])
        self.assertTrue(observed["no_restart"])
        self.assertEqual(saved, [])
        self.assertEqual(calls["find"], ["D:/Custom/Minutes.exe"])
        self.assertEqual(calls["support"], ["D:/Custom/Minutes.exe"])
        self.assertEqual(len(observed["notifications"]), 1)
        message, title = observed["notifications"][0]
        self.assertIn("Minutes", message)
        self.assertIn("not supported", message)
        self.assertIn("stays off", message)
        self.assertEqual(title, "Passport")

    def test_edit_opt_in_requires_selection_adapter(self):
        fake = FakeBridge()
        launcher = passport.TrayLauncher(fake, stop_timeout=3.0)
        self.addCleanup(launcher.stop)
        saved = []
        observed = {}

        def play(icon, ui):
            self.assertTrue(wait_until(lambda: launcher.status == "Ready"))
            edit = icon.menu.find("Edit selected text by voice")
            edit.action(icon, edit)
            observed["checked"] = edit.checked()
            observed["live"] = fake.last_args.edit
            observed["notifications"] = list(icon.notifications)

        with edit_support(selection=False):
            code, _pystray, _ui = run_fake_tray(
                passport.parse_tray_args(cli, []),
                play,
                bridge_cli=fake,
                launcher=launcher,
                save_edit=saved.append,
            )
        self.assertEqual(code, 0)
        self.assertFalse(observed["checked"])
        self.assertFalse(observed["live"])
        self.assertEqual(saved, [])
        message, title = observed["notifications"][0]
        self.assertIn("selection", message)
        self.assertIn("stays off", message)
        self.assertEqual(title, "Passport")

    def test_edit_opt_in_missing_minutes_fails_visibly(self):
        fake = FakeBridge()
        launcher = passport.TrayLauncher(fake, stop_timeout=3.0)
        self.addCleanup(launcher.stop)
        saved = []
        observed = {}

        def play(icon, ui):
            self.assertTrue(wait_until(lambda: launcher.status == "Ready"))
            edit = icon.menu.find("Edit selected text by voice")
            edit.action(icon, edit)
            observed["checked"] = edit.checked()
            observed["live"] = fake.last_args.edit
            observed["notifications"] = list(icon.notifications)

        with edit_support(find_error=True):
            code, _pystray, _ui = run_fake_tray(
                passport.parse_tray_args(cli, []),
                play,
                bridge_cli=fake,
                launcher=launcher,
                save_edit=saved.append,
            )
        self.assertEqual(code, 0)
        self.assertFalse(observed["checked"])
        self.assertFalse(observed["live"])
        self.assertEqual(saved, [])
        message, title = observed["notifications"][0]
        self.assertIn("Minutes", message)
        self.assertIn("stays off", message)
        self.assertEqual(title, "Passport")

    def test_saved_edit_on_starts_off_for_unsupported_engine(self):
        saved_config = passport.config.Config("Office", "direct", False, True)
        fake = FakeBridge()
        launcher = passport.TrayLauncher(fake, stop_timeout=3.0)
        self.addCleanup(launcher.stop)
        saved = []
        observed = {}

        with patch.object(
            passport.config, "load", return_value=saved_config
        ), edit_support(supported=False):
            args = passport.parse_tray_args(cli, [])
            self.assertTrue(args.edit)

            def play(icon, ui):
                self.assertTrue(wait_until(lambda: launcher.status == "Ready"))
                edit = icon.menu.find("Edit selected text by voice")
                observed["checked"] = edit.checked()
                observed["live"] = fake.last_args.edit
                observed["notifications"] = list(icon.notifications)

            code, _pystray, _ui = run_fake_tray(
                args,
                play,
                bridge_cli=fake,
                launcher=launcher,
                save_edit=saved.append,
            )
        self.assertEqual(code, 0)
        self.assertFalse(observed["checked"])
        self.assertFalse(observed["live"])
        self.assertFalse(launcher.edit)
        self.assertEqual(saved, [False])
        message, title = observed["notifications"][0]
        self.assertIn("Minutes", message)
        self.assertIn("stays off", message)
        self.assertEqual(title, "Passport")

    def test_saved_edit_on_starts_off_without_selection_adapter(self):
        saved_config = passport.config.Config("Office", "direct", False, True)
        fake = FakeBridge()
        launcher = passport.TrayLauncher(fake, stop_timeout=3.0)
        self.addCleanup(launcher.stop)
        saved = []
        observed = {}

        with patch.object(
            passport.config, "load", return_value=saved_config
        ), edit_support(selection=False):
            args = passport.parse_tray_args(cli, [])
            self.assertTrue(args.edit)

            def play(icon, ui):
                self.assertTrue(wait_until(lambda: launcher.status == "Ready"))
                edit = icon.menu.find("Edit selected text by voice")
                observed["checked"] = edit.checked()
                observed["live"] = fake.last_args.edit
                observed["notifications"] = list(icon.notifications)

            code, _pystray, _ui = run_fake_tray(
                args,
                play,
                bridge_cli=fake,
                launcher=launcher,
                save_edit=saved.append,
            )
        self.assertEqual(code, 0)
        self.assertFalse(observed["checked"])
        self.assertFalse(observed["live"])
        self.assertEqual(saved, [False])
        message, title = observed["notifications"][0]
        self.assertIn("selection", message)
        self.assertIn("stays off", message)
        self.assertEqual(title, "Passport")

    def test_saved_edit_on_stays_enabled_for_supported_engine(self):
        saved_config = passport.config.Config("Office", "direct", False, True)
        fake = FakeBridge()
        launcher = passport.TrayLauncher(fake, stop_timeout=3.0)
        self.addCleanup(launcher.stop)
        saved = []
        observed = {}

        with patch.object(
            passport.config, "load", return_value=saved_config
        ), edit_support(supported=True):
            args = passport.parse_tray_args(cli, [])
            self.assertTrue(args.edit)

            def play(icon, ui):
                self.assertTrue(wait_until(lambda: launcher.status == "Ready"))
                edit = icon.menu.find("Edit selected text by voice")
                observed["checked"] = edit.checked()
                observed["live"] = fake.last_args.edit
                observed["notifications"] = list(icon.notifications)

            code, _pystray, _ui = run_fake_tray(
                args,
                play,
                bridge_cli=fake,
                launcher=launcher,
                save_edit=saved.append,
            )
        self.assertEqual(code, 0)
        self.assertTrue(observed["checked"])
        self.assertTrue(observed["live"])
        self.assertTrue(launcher.edit)
        self.assertEqual(saved, [])
        self.assertEqual(observed["notifications"], [])

    def test_edit_status_words_colours_and_no_audio_kept_notice(self):
        fake = FakeBridge()
        notifications = []
        launcher = passport.TrayLauncher(
            fake,
            stop_timeout=3.0,
            on_notify=lambda message, title: notifications.append((message, title)),
        )
        self.addCleanup(launcher.stop)
        self.assertTrue(launcher.start(passport.parse_tray_args(cli, [])))
        fake.wait_call(0)
        self.assertTrue(wait_until(lambda: launcher.status == "Ready"))
        status_cb = fake.on_dictation_status
        status_cb(protocol.DictationStatus.EDITING)
        self.assertEqual(launcher.status, "Editing\u2026")
        self.assertEqual(launcher.icon_colour, passport.ICON_COLOURS["transcribing"])
        status_cb(protocol.DictationStatus.UPDATED(7))
        self.assertEqual(launcher.status, "Updated")
        self.assertEqual(launcher.state, "ready")
        status_cb(protocol.DictationStatus.SELECT_TEXT_FIRST)
        self.assertEqual(launcher.status, "Select text first")
        self.assertEqual(launcher.icon_colour, passport.ICON_COLOURS["edit_failed"])
        self.assertNotIn("audio was kept", notifications[-1][0])
        status_cb(protocol.DictationStatus.EDIT_FAILED(0))
        self.assertEqual(launcher.status, "Edit failed")
        self.assertEqual(launcher.icon_colour, passport.ICON_COLOURS["edit_failed"])
        self.assertNotIn("audio was kept", notifications[-1][0])
        status_cb(protocol.DictationStatus.READY_TO_COPY)
        self.assertEqual(launcher.status, "Ready to copy")
        self.assertEqual(launcher.state, "ready")
        self.assertTrue(all("audio was kept" not in msg for msg, _ in notifications))

    def test_copy_last_edit_and_copy_original_use_memory_only(self):
        fake = FakeBridge()
        copied = []

        class Clipboard:
            def set_text(self, text):
                copied.append(text)

        launcher = passport.TrayLauncher(
            fake,
            stop_timeout=3.0,
            clipboard_factory=Clipboard,
        )
        self.addCleanup(launcher.stop)
        observed = {}

        def play(icon, ui):
            self.assertTrue(
                wait_until(
                    lambda: fake.on_edit_recovery is not None
                    and launcher.status == "Ready"
                )
            )
            observed["hidden_before"] = (
                icon.menu.find("Copy last edit").visible(),
                icon.menu.find("Copy original").visible(),
            )
            fake.on_edit_recovery("private original", "private result")
            self.assertTrue(
                wait_until(
                    lambda: icon.menu.find("Copy last edit").visible()
                    and icon.menu.find("Copy original").visible()
                )
            )
            last = icon.menu.find("Copy last edit")
            original = icon.menu.find("Copy original")
            last.action(icon, last)
            original.action(icon, original)
            observed["notifications"] = [m for m, _ in icon.notifications]

        code, _pystray, _ui = run_fake_tray(
            passport.parse_tray_args(cli, []),
            play,
            bridge_cli=fake,
            launcher=launcher,
        )
        self.assertEqual(code, 0)
        self.assertEqual(observed["hidden_before"], (False, False))
        self.assertEqual(copied, ["private result", "private original"])
        self.assertEqual(
            observed["notifications"],
            [
                "Last edit copied, paste with Ctrl+V",
                "Original text copied, paste with Ctrl+V",
            ],
        )
        self.assertEqual(launcher._last_edit_original, "private original")
        self.assertEqual(launcher._last_edit_result, "private result")


class FakeSelectionSource:
    def __init__(self, snapshot=None):
        self.snapshot = snapshot

    def capture(self):
        return self.snapshot


class FakeClipboard:
    def __init__(self):
        self.copied = []

    def set_text(self, text):
        self.copied.append(text)


class FakeAskPanel:
    def __init__(self, on_action):
        self.on_action = on_action
        self.shows = []
        self.view = None
        self.closed = False

    def show(self, view, activate=False):
        self.view = view
        self.shows.append((view, activate))

    def close(self):
        self.closed = True


class FakeAskPipeline:
    def __init__(self):
        self.conversation = None
        self.started = []
        self.images = []
        self.submitted = []
        self.replace_calls = 0
        self.end_calls = 0
        self.accept = True
        self.apply_result = True
        self.web_callback = None

    def start_conversation(self, snapshot):
        if not self.accept:
            return False
        from bridge.ask import AskConversation

        self.started.append(snapshot)
        self.conversation = AskConversation.start(snapshot)
        return True

    def start_image_conversation(self, image):
        if not self.accept:
            return False
        from bridge.ask import AskConversation

        self.images.append(image)
        self.conversation = AskConversation.from_image(image)
        return True

    def submit_typed(self, question):
        self.submitted.append(question)
        return self.accept

    def apply_answer(self):
        self.replace_calls += 1
        return self.apply_result

    def end_conversation(self):
        self.end_calls += 1
        self.conversation = None


class FakeHotkey:
    def __init__(self, trigger=None, failed=False):
        self.trigger_callback = trigger
        self.failed = failed
        self.registered = False
        self.starts = 0
        self.stops = 0

    def start(self):
        self.starts += 1
        if not self.failed:
            self.registered = True

    def stop(self):
        self.stops += 1
        self.registered = False

    def trigger(self):
        if self.trigger_callback is not None:
            self.trigger_callback()


class FakeRoot:
    def __init__(self):
        self.jobs = []

    def after(self, delay, work):
        self.jobs.append((delay, work))
        return len(self.jobs)

    def drain(self):
        while self.jobs:
            _delay, work = self.jobs.pop(0)
            work()


class FakeSnip:
    def __init__(self, root=None, scale=None):
        self.root = root
        self.scale = scale
        self.on_done = None
        self.captured = False

    def capture(self, on_done):
        self.captured = True
        self.on_done = on_done

    def finish(self, image):
        if self.on_done is not None:
            self.on_done(image)

    def cancel(self):
        if self.on_done is not None:
            self.on_done(None)


def ask_controller(
    selection=None,
    clipboard=None,
    root=None,
    post=None,
    snip_factory=None,
    web_enabled=None,
    task_controller_factory=None,
    visuals_factory=None,
    escape_factory=None,
):
    state = {"panels": []}

    def factory(on_action):
        panel = FakeAskPanel(on_action)
        state["panels"].append(panel)
        return panel

    controller = passport.AskPanelController(
        root,
        1.0,
        panel_factory=factory,
        load_selection=lambda: selection,
        clipboard_factory=(lambda: clipboard) if clipboard is not None else None,
        post=post,
        snip_factory=snip_factory,
        web_enabled=web_enabled,
        task_controller_factory=task_controller_factory,
        visuals_factory=visuals_factory,
        escape_factory=escape_factory,
    )
    return controller, state


class AskTrayTests(unittest.TestCase):
    def test_escape_closes_the_answer_while_it_shows(self):
        escapes = []

        def escape_factory(trigger):
            escapes.append(FakeHotkey(trigger))
            return escapes[-1]

        snapshot = SimpleNamespace(text="hello world", editable=True)
        controller, state = ask_controller(
            FakeSelectionSource(snapshot), post=lambda work: work(), escape_factory=escape_factory
        )
        controller.attach_pipeline(FakeAskPipeline())
        controller.trigger()
        self.assertEqual([(e.starts, e.stops) for e in escapes], [(1, 0)])
        escapes[0].trigger()
        panel = state["panels"][0]
        self.assertEqual(panel.shows[-1][0].mode, "closed")
        self.assertEqual([(e.starts, e.stops) for e in escapes], [(1, 1)])
        controller.trigger()
        self.assertEqual([(e.starts, e.stops) for e in escapes], [(1, 1), (1, 0)])

    def test_hotkey_to_panel_opens_with_selection_and_focus(self):
        from bridge.ask import AskConversation

        fake = FakeBridge()
        launcher = passport.TrayLauncher(fake, stop_timeout=3.0)
        self.addCleanup(launcher.stop)
        snapshot = SimpleNamespace(text="hello world", editable=True)
        selection = FakeSelectionSource(snapshot)
        controller, state = ask_controller(selection)
        hotkey = FakeHotkey(controller.trigger)
        pipeline = FakeAskPipeline()
        observed = {}

        def play(icon, ui):
            self.assertTrue(wait_until(lambda: launcher.status == "Ready"))
            observed["wired"] = fake.on_conversation is controller
            controller.attach_pipeline(pipeline)
            hotkey.trigger()
            panel = state["panels"][0]
            view, activate = panel.shows[-1]
            observed["mode"] = view.mode
            observed["conversation"] = view.conversation
            observed["activate"] = activate
            observed["started"] = list(pipeline.started)

        code, _pystray, _ui = run_fake_tray(
            passport.parse_tray_args(cli, []),
            play,
            bridge_cli=fake,
            launcher=launcher,
            ask_controller=controller,
            hotkey=hotkey,
        )
        self.assertEqual(code, 0)
        self.assertTrue(observed["wired"])
        self.assertEqual(pipeline.started, [snapshot])
        self.assertIsInstance(observed["conversation"], AskConversation)
        self.assertEqual(observed["conversation"].text, "hello world")
        self.assertEqual(observed["mode"], "compact")
        self.assertTrue(observed["activate"])
        self.assertEqual(hotkey.starts, 1)
        self.assertEqual(hotkey.stops, 1)
        self.assertTrue(state["panels"][0].closed)

    def test_hotkey_without_selection_starts_snip_done_opens_image(self):
        from bridge.ask import AskConversation, AskImage

        selection = FakeSelectionSource(None)
        snips = []

        def factory(root, scale):
            snip = FakeSnip(root, scale)
            snips.append(snip)
            return snip

        controller, state = ask_controller(selection, snip_factory=factory)
        pipeline = FakeAskPipeline()
        controller.attach_pipeline(pipeline)
        hotkey = FakeHotkey(controller.trigger)

        hotkey.trigger()
        self.assertEqual(len(snips), 1)
        self.assertTrue(snips[0].captured)
        self.assertEqual(state["panels"], [])
        self.assertEqual(pipeline.started, [])
        snips[0].cancel()
        self.assertEqual(state["panels"], [])
        self.assertEqual(pipeline.images, [])
        self.assertEqual(pipeline.started, [])

        selection.snapshot = SimpleNamespace(text="   ", editable=True)
        hotkey.trigger()
        self.assertEqual(len(snips), 2)
        image = AskImage("image/png", b"\x89PNG\r\n\x1a\n" + b"0" * 8)
        snips[1].finish(image)
        self.assertEqual(pipeline.images, [image])
        panel = state["panels"][0]
        view, activate = panel.shows[-1]
        self.assertEqual(view.mode, "compact")
        self.assertTrue(activate)
        self.assertIsInstance(view.conversation, AskConversation)
        self.assertIs(view.conversation.image, image)
        self.assertEqual(view.placeholder, "Ask about this area\u2026")
        self.assertFalse(view.can_replace)
        self.assertEqual(view.conversation.editable, False)
        self.assertEqual(pipeline.started, [])

    def test_snip_done_without_pipeline_shows_starting_notice(self):
        from bridge.ask import AskImage
        from bridge.ask_panel import STARTING_TEXT

        selection = FakeSelectionSource(None)
        snips = []
        controller, state = ask_controller(
            selection,
            snip_factory=lambda root, scale: snips.append(FakeSnip(root, scale))
            or snips[-1],
        )
        controller.trigger()
        self.assertEqual(len(snips), 1)
        image = AskImage("image/png", b"\x89PNG\r\n\x1a\n" + b"0" * 8)
        snips[0].finish(image)
        panel = state["panels"][0]
        view, activate = panel.shows[-1]
        self.assertEqual(view.notice, STARTING_TEXT)
        self.assertFalse(activate)

    def test_snip_after_the_session_closed_shows_starting_notice(self):
        # A closed session must not leave Ask silently dead.
        from bridge.ask import AskImage
        from bridge.ask_panel import STARTING_TEXT
        from bridge.direct import DirectPipeline

        snips = []
        controller, state = ask_controller(
            FakeSelectionSource(None),
            snip_factory=lambda root, scale: snips.append(FakeSnip(root, scale))
            or snips[-1],
        )
        old = DirectPipeline(
            object(), object(), object(), object(),
            asker=object(), on_conversation=controller,
        )
        current = DirectPipeline(
            object(), object(), object(), object(),
            asker=object(), on_conversation=controller,
        )
        old.close()
        self.assertIs(controller._current_pipeline(), current)
        current.close()
        controller.trigger()
        snips[0].finish(AskImage("image/png", b"\x89PNG\r\n\x1a\n" + b"0" * 8))
        view, activate = state["panels"][0].shows[-1]
        self.assertEqual(view.notice, STARTING_TEXT)
        self.assertFalse(activate)

    def test_snip_start_failure_and_repeated_hotkey_do_nothing(self):
        attempts = []

        def factory(root, scale):
            attempts.append((root, scale))
            raise RuntimeError("no display")

        selection = FakeSelectionSource(None)
        controller, state = ask_controller(selection, snip_factory=factory)
        controller.attach_pipeline(FakeAskPipeline())
        controller.trigger()
        self.assertEqual(len(attempts), 1)
        self.assertEqual(state["panels"], [])

        snips = []
        controller, state = ask_controller(
            selection,
            snip_factory=lambda root, scale: snips.append(FakeSnip(root, scale))
            or snips[-1],
        )
        controller.attach_pipeline(FakeAskPipeline())
        controller.trigger()
        controller.trigger()
        self.assertEqual(len(snips), 1)
        self.assertEqual(state["panels"], [])

    def test_controller_web_enabled_callback(self):
        controller, _state = ask_controller()
        self.assertTrue(controller.web_enabled())
        flag = {"on": False}
        controller, _state = ask_controller(web_enabled=lambda: flag["on"])
        self.assertFalse(controller.web_enabled())
        flag["on"] = True
        self.assertTrue(controller.web_enabled())

        def boom():
            raise RuntimeError("bad")

        controller, _state = ask_controller(web_enabled=boom)
        self.assertFalse(controller.web_enabled())

    def test_ask_web_item_checked_by_default_and_saves(self):
        fake = FakeBridge()
        launcher = passport.TrayLauncher(fake, stop_timeout=3.0)
        self.addCleanup(launcher.stop)
        saved = []
        observed = {}

        def play(icon, ui):
            self.assertTrue(wait_until(lambda: launcher.status == "Ready"))
            web = icon.menu.find("Advanced").action.find("Ask can search the web")
            observed["visible"] = web.visible()
            observed["checked_initial"] = web.checked()
            web.action(icon, web)
            observed["checked_off"] = web.checked()
            observed["saved_off"] = list(saved)
            observed["live_off"] = launcher.ask_web
            web.action(icon, web)
            observed["checked_on"] = web.checked()
            observed["saved_on"] = list(saved)
            observed["live_on"] = launcher.ask_web

        code, _pystray, _ui = run_fake_tray(
            passport.parse_tray_args(cli, []),
            play,
            bridge_cli=fake,
            launcher=launcher,
            save_ask_web=saved.append,
        )
        self.assertEqual(code, 0)
        self.assertTrue(observed["visible"])
        self.assertTrue(observed["checked_initial"])
        self.assertFalse(observed["checked_off"])
        self.assertEqual(observed["saved_off"], [False])
        self.assertFalse(observed["live_off"])
        self.assertTrue(observed["checked_on"])
        self.assertEqual(observed["saved_on"], [False, True])
        self.assertTrue(observed["live_on"])

    def test_ask_web_loads_saved_value_and_save_failure_stays_off(self):
        fake = FakeBridge()
        launcher = passport.TrayLauncher(fake, stop_timeout=3.0)
        self.addCleanup(launcher.stop)
        observed = {}

        def fail_save(enabled):
            raise OSError("read only")

        def play(icon, ui):
            self.assertTrue(wait_until(lambda: launcher.status == "Ready"))
            web = icon.menu.find("Advanced").action.find("Ask can search the web")
            observed["checked"] = web.checked()
            web.action(icon, web)
            observed["checked_after"] = web.checked()
            observed["live_after"] = launcher.ask_web
            observed["notifications"] = list(icon.notifications)

        code, _pystray, _ui = run_fake_tray(
            passport.parse_tray_args(cli, []),
            play,
            bridge_cli=fake,
            launcher=launcher,
            load_ask_web=lambda: False,
            save_ask_web=fail_save,
        )
        self.assertEqual(code, 0)
        self.assertFalse(observed["checked"])
        self.assertFalse(observed["checked_after"])
        self.assertFalse(observed["live_after"])
        self.assertIn("Could not save", observed["notifications"][0][0])

    def test_ask_web_hidden_in_cable_mode(self):
        fake = FakeBridge()
        launcher = passport.TrayLauncher(fake, stop_timeout=3.0)
        self.addCleanup(launcher.stop)
        observed = {}

        def play(icon, ui):
            self.assertTrue(wait_until(lambda: launcher.status == "Ready"))
            observed["visible"] = icon.menu.find("Advanced").action.find(
                "Ask can search the web"
            ).visible()

        run_fake_tray(
            passport.parse_tray_args(cli, ["--mode", "cable", "--audio-device", "1"]),
            play,
            bridge_cli=fake,
            launcher=launcher,
        )
        self.assertFalse(observed["visible"])

    def test_voice_answer_opens_closed_panel_but_edit_does_not(self):
        from bridge.ask import AskConversation, AskResult

        snapshot = SimpleNamespace(text="hello", editable=True)
        conversation = AskConversation.start(snapshot)
        answered = conversation.after("what?", AskResult("answer", "this"))

        controller, state = ask_controller()
        controller.attach_pipeline(FakeAskPipeline())
        controller._current_pipeline().conversation = answered
        controller.on_conversation(answered, AskResult("answer", "this"))
        panel = state["panels"][0]
        view, activate = panel.shows[-1]
        self.assertEqual(view.mode, "compact")
        self.assertIs(view.conversation, answered)
        self.assertFalse(activate)
        self.assertEqual(len(panel.shows), 1)

        edited = conversation.after("fix", AskResult("replace", "fixed"))
        edited_controller, edited_state = ask_controller()
        edited_controller.attach_pipeline(FakeAskPipeline())
        edited_controller._current_pipeline().conversation = edited
        edited_controller.on_conversation(edited, AskResult("replace", "fixed"))
        self.assertEqual(edited_state["panels"], [])
        self.assertEqual(edited_controller._view_state().mode, "closed")

        notice_controller, notice_state = ask_controller()
        notice_controller.attach_pipeline(FakeAskPipeline())
        notice_controller._apply(("notice", None), False)
        notice_controller._current_pipeline().conversation = answered
        notice_controller.on_conversation(answered, AskResult("answer", "this"))
        notice_panel = notice_state["panels"][0]
        view = notice_panel.view
        self.assertIs(view.conversation, answered)
        self.assertIsNone(view.notice)

    def test_controller_is_callable_as_conversation_callback(self):
        from bridge.ask import AskConversation, AskResult

        snapshot = SimpleNamespace(text="hello", editable=True)
        conversation = AskConversation.start(snapshot)
        result = AskResult("answer", "this")
        answered = conversation.after("what?", result)
        controller, state = ask_controller()
        self.assertTrue(callable(controller))
        controller.attach_pipeline(FakeAskPipeline())
        controller._current_pipeline().conversation = answered
        controller(answered, result)
        panel = state["panels"][0]
        self.assertEqual(panel.view.mode, "compact")
        self.assertIs(panel.view.conversation, answered)
        self.assertEqual(panel.view.latest_turn.answer, "this")
        self.assertFalse(panel.shows[-1][1])

        edited = conversation.after("fix", AskResult("replace", "fixed"))
        edited_controller, edited_state = ask_controller()
        edited_controller.attach_pipeline(FakeAskPipeline())
        edited_controller(edited, AskResult("replace", "fixed"))
        self.assertEqual(edited_state["panels"], [])

    def test_callbacks_are_fed_through_root_after(self):
        from bridge.ask import AskConversation, AskResult

        root = FakeRoot()
        selection = FakeSelectionSource(SimpleNamespace(text="hello", editable=True))
        controller, state = ask_controller(selection, root=root)
        pipeline = FakeAskPipeline()
        controller.attach_pipeline(pipeline)
        controller.trigger()
        self.assertEqual(state["panels"], [])
        root.drain()
        panel = state["panels"][0]
        self.assertEqual(panel.view.mode, "compact")
        conversation = panel.view.conversation
        updated = conversation.after("why?", AskResult("answer", "because"))
        controller.on_ask_state("thinking", "why?")
        controller._current_pipeline().conversation = updated
        controller.on_conversation(updated, AskResult("answer", "because"))
        self.assertEqual(len(root.jobs), 2)
        root.drain()
        self.assertEqual(panel.view.latest_turn.answer, "because")
        self.assertFalse(panel.view.busy)

    def test_starting_notice_without_pipeline(self):
        from bridge.ask_panel import STARTING_TEXT

        selection = FakeSelectionSource(SimpleNamespace(text="hello", editable=True))
        controller, state = ask_controller(selection)
        controller.trigger()
        panel = state["panels"][0]
        view, activate = panel.shows[-1]
        self.assertEqual(view.notice, STARTING_TEXT)
        self.assertFalse(activate)
        self.assertFalse(view.busy)

    def test_callbacks_are_posted_through_ui_post(self):
        from bridge.ask import AskResult

        posted = []
        selection = FakeSelectionSource(SimpleNamespace(text="hello", editable=True))
        controller, state = ask_controller(selection, post=posted.append)
        pipeline = FakeAskPipeline()
        controller.attach_pipeline(pipeline)
        controller.trigger()
        self.assertEqual(state["panels"], [])
        self.assertEqual(len(posted), 1)
        posted.pop(0)()
        panel = state["panels"][0]
        conversation = panel.view.conversation
        updated = conversation.after("why?", AskResult("answer", "because"))
        controller.on_ask_state("thinking", "why?")
        controller._current_pipeline().conversation = updated
        controller.on_conversation(updated, AskResult("answer", "because"))
        self.assertEqual(len(posted), 2)
        self.assertIsNone(panel.view.latest_turn)
        self.assertFalse(panel.view.busy)
        posted.pop(0)()
        self.assertEqual(panel.view.pending, "why?")
        self.assertTrue(panel.view.busy)
        posted.pop(0)()
        self.assertEqual(panel.view.latest_turn.answer, "because")
        self.assertFalse(panel.view.busy)

        def broken(work):
            raise RuntimeError("closed")

        root = FakeRoot()
        fallback, fallback_state = ask_controller(selection, root=root, post=broken)
        fallback.attach_pipeline(FakeAskPipeline())
        fallback.trigger()
        self.assertEqual(fallback_state["panels"], [])
        root.drain()
        self.assertEqual(fallback_state["panels"][0].view.mode, "compact")

    def test_late_callbacks_after_close_are_dropped(self):
        from bridge.ask import AskResult

        root = FakeRoot()
        snapshot = SimpleNamespace(text="hello", editable=True)
        controller, state = ask_controller(FakeSelectionSource(snapshot), root=root)
        pipeline = FakeAskPipeline()
        controller.attach_pipeline(pipeline)
        controller.trigger()
        root.drain()
        panel = state["panels"][0]
        conversation = panel.view.conversation
        updated = conversation.after("why?", AskResult("answer", "because"))
        controller.on_ask_state("thinking", "why?")
        controller._current_pipeline().conversation = updated
        controller.on_conversation(updated, AskResult("answer", "because"))
        self.assertEqual(len(root.jobs), 2)
        controller._on_action("close", None)
        self.assertEqual(pipeline.end_calls, 1)
        closed_view = panel.view
        self.assertEqual(closed_view.mode, "closed")
        shows = len(panel.shows)
        root.drain()
        self.assertIs(panel.view, closed_view)
        self.assertEqual(panel.view.mode, "closed")
        self.assertEqual(len(panel.shows), shows)
        self.assertIsNone(controller._last_question)

    def test_panel_notice_names_the_registered_shortcut(self):
        import passport
        from bridge.ask_panel import NOTICE_TEXT

        self.assertIn(passport.HOTKEY_LABEL, NOTICE_TEXT)

    def test_answer_for_ended_conversation_never_reopens_panel(self):
        from bridge.ask import AskConversation, AskResult

        snapshot = SimpleNamespace(text="hello", editable=False)
        answered = AskConversation.start(snapshot).after(
            "what?", AskResult("answer", "this")
        )
        root = FakeRoot()
        controller, state = ask_controller(root=root)
        pipeline = FakeAskPipeline()
        controller.attach_pipeline(pipeline)
        pipeline.conversation = answered
        controller._on_action("close", None)
        controller.on_conversation(answered, AskResult("answer", "this"))
        root.drain()
        self.assertEqual(controller._view_state().mode, "closed")
        self.assertTrue(all(panel.view.mode == "closed" for panel in state["panels"]))

    def test_replace_failure_without_clipboard_does_not_claim_copy(self):
        from bridge.ask import AskResult
        from bridge.ask_panel import REPLACE_NOT_COPIED_TEXT

        class BrokenClipboard:
            def set_text(self, text):
                raise OSError("clipboard busy")

        snapshot = SimpleNamespace(text="hello", editable=True)
        controller, state = ask_controller(
            FakeSelectionSource(snapshot), clipboard=BrokenClipboard()
        )
        pipeline = FakeAskPipeline()
        controller.attach_pipeline(pipeline)
        controller.trigger()
        controller._on_action("typed_submit", "explain")
        answered = pipeline.conversation.after("explain", AskResult("answer", "because"))
        pipeline.conversation = answered
        controller.on_conversation(answered, AskResult("answer", "because"))
        pipeline.apply_result = False
        controller._on_action("replace", None)
        panel = state["panels"][0]
        self.assertTrue(wait_until(lambda: panel.view.error == REPLACE_NOT_COPIED_TEXT))
        submitted = list(pipeline.submitted)
        controller._on_action("retry", None)
        self.assertEqual(pipeline.submitted, submitted)

    def test_replace_is_single_flight_and_failure_copies_answer(self):
        from bridge.ask import AskResult
        from bridge.ask_panel import REPLACE_ERROR_TEXT

        clipboard = FakeClipboard()
        snapshot = SimpleNamespace(text="hello", editable=True)
        selection = FakeSelectionSource(snapshot)
        controller, state = ask_controller(selection, clipboard=clipboard)
        pipeline = FakeAskPipeline()
        controller.attach_pipeline(pipeline)
        controller.trigger()
        panel = state["panels"][0]
        controller._on_action("typed_submit", "explain")
        conversation = pipeline.conversation
        answered = conversation.after("explain", AskResult("answer", "because"))
        controller._current_pipeline().conversation = answered
        controller.on_conversation(answered, AskResult("answer", "because"))

        entered = threading.Event()
        release = threading.Event()
        pipeline.apply_result = False

        def blocking_apply():
            entered.set()
            release.wait(5.0)
            pipeline.replace_calls += 1
            return pipeline.apply_result

        pipeline.apply_answer = blocking_apply
        controller._on_action("replace", None)
        self.assertTrue(entered.wait(5.0))
        self.assertTrue(panel.view.busy)
        self.assertTrue(panel.view.replacing)
        controller._on_action("replace", None)
        release.set()
        self.assertTrue(wait_until(lambda: panel.view.error == REPLACE_ERROR_TEXT))
        self.assertTrue(wait_until(lambda: not controller._replacing))
        self.assertEqual(pipeline.replace_calls, 1)
        self.assertEqual(clipboard.copied, ["because"])
        self.assertFalse(panel.view.busy)
        self.assertFalse(panel.view.replacing)
        self.assertTrue(panel.view.can_replace)
        submitted = list(pipeline.submitted)
        controller._on_action("retry", None)
        self.assertEqual(pipeline.submitted, submitted)
        self.assertEqual(panel.view.error, REPLACE_ERROR_TEXT)

    def test_replace_success_clears_replacing_after_answer(self):
        from bridge.ask import AskResult

        snapshot = SimpleNamespace(text="hello", editable=True)
        selection = FakeSelectionSource(snapshot)
        controller, state = ask_controller(selection)
        pipeline = FakeAskPipeline()
        controller.attach_pipeline(pipeline)
        controller.trigger()
        panel = state["panels"][0]
        controller._on_action("typed_submit", "explain")
        conversation = pipeline.conversation
        answered = conversation.after("explain", AskResult("answer", "because"))
        controller._current_pipeline().conversation = answered
        controller.on_conversation(answered, AskResult("answer", "because"))
        controller._on_action("replace", None)
        self.assertTrue(wait_until(lambda: pipeline.replace_calls == 1))
        self.assertTrue(panel.view.replacing)
        replaced = answered.after("explain", AskResult("replace", "because"))
        controller._current_pipeline().conversation = replaced
        controller.on_conversation(replaced, AskResult("replace", "because"))
        self.assertFalse(panel.view.busy)
        self.assertFalse(panel.view.replacing)
        self.assertEqual(panel.view.latest_turn.mode, "replace")
        self.assertEqual(
            panel.view.latest_turn.answer,
            "Replaced the selection with: because",
        )

    def test_panel_actions_submit_copy_replace_retry_and_close(self):
        from bridge.ask import AskConversation, AskResult

        clipboard = FakeClipboard()
        snapshot = SimpleNamespace(text="hello", editable=True)
        selection = FakeSelectionSource(snapshot)
        controller, state = ask_controller(selection, clipboard=clipboard)
        pipeline = FakeAskPipeline()
        controller.attach_pipeline(pipeline)
        controller.trigger()
        panel = state["panels"][0]
        controller._on_action("typed_submit", "  explain  ")
        self.assertEqual(pipeline.submitted, ["explain"])
        self.assertEqual(panel.view.pending, "explain")
        self.assertTrue(panel.view.busy)
        controller.on_ask_state("thinking", " explain ")
        self.assertEqual(panel.view.pending, "explain")
        conversation = pipeline.conversation
        answered = conversation.after("explain", AskResult("answer", "because"))
        controller._current_pipeline().conversation = answered
        controller.on_conversation(answered, AskResult("answer", "because"))
        self.assertEqual(panel.view.latest_turn.answer, "because")
        self.assertFalse(panel.view.busy)

        controller._on_action("copy", "because")
        self.assertEqual(clipboard.copied, ["because"])
        self.assertTrue(panel.view.copied)
        controller._on_action("copy_reset", None)
        self.assertFalse(panel.view.copied)

        controller._on_action("replace", None)
        self.assertTrue(wait_until(lambda: pipeline.replace_calls == 1))
        self.assertEqual(controller._last_question, "explain")
        replaced = answered.after("explain", AskResult("replace", "because"))
        controller._current_pipeline().conversation = replaced
        controller.on_conversation(replaced, AskResult("replace", "because"))
        self.assertFalse(panel.view.busy)
        self.assertFalse(panel.view.replacing)

        pipeline.accept = False
        controller._on_action("typed_submit", "again")
        self.assertEqual(panel.view.error, "Couldn't get an answer. Try again.")
        self.assertFalse(panel.view.busy)
        pipeline.accept = True
        controller._on_action("retry", None)
        self.assertEqual(pipeline.submitted, ["explain", "again", "again"])
        self.assertEqual(panel.view.pending, "again")

        controller._on_action("close", None)
        self.assertEqual(pipeline.end_calls, 1)
        self.assertEqual(panel.view.mode, "closed")
        self.assertIsNone(controller._last_question)

    def test_ask_item_under_advanced_is_checked_and_toggles_hotkey(self):
        fake = FakeBridge()
        launcher = passport.TrayLauncher(fake, stop_timeout=3.0)
        self.addCleanup(launcher.stop)
        hotkey = FakeHotkey()
        saved = []
        observed = {}

        def play(icon, ui):
            self.assertTrue(wait_until(lambda: launcher.status == "Ready"))
            advanced = icon.menu.find("Advanced")
            ask = advanced.action.find("Ask with Ctrl+Alt+/")
            observed["initial"] = (ask.label(), ask.visible(), ask.enabled(), ask.checked())
            observed["starts_initial"] = hotkey.starts
            ask.action(icon, ask)
            observed["off"] = (ask.checked(), launcher.ask, hotkey.stops, list(saved))
            ask.action(icon, ask)
            observed["on"] = (ask.checked(), launcher.ask, hotkey.starts, list(saved))

        code, _pystray, _ui = run_fake_tray(
            passport.parse_tray_args(cli, []),
            play,
            bridge_cli=fake,
            launcher=launcher,
            hotkey=hotkey,
            save_ask=saved.append,
        )
        self.assertEqual(code, 0)
        self.assertEqual(
            observed["initial"], ("Ask with Ctrl+Alt+/", True, True, True)
        )
        self.assertEqual(observed["starts_initial"], 1)
        self.assertEqual(observed["off"], (False, False, 1, [False]))
        self.assertEqual(observed["on"], (True, True, 2, [False, True]))

    def test_saved_off_ask_starts_with_hotkey_unregistered(self):
        fake = FakeBridge()
        launcher = passport.TrayLauncher(fake, stop_timeout=3.0)
        self.addCleanup(launcher.stop)
        hotkey = FakeHotkey()
        observed = {}

        def play(icon, ui):
            self.assertTrue(wait_until(lambda: launcher.status == "Ready"))
            ask = icon.menu.find("Advanced").action.find("Ask with Ctrl+Alt+/")
            observed["checked"] = ask.checked()
            observed["starts"] = hotkey.starts
            observed["stops"] = hotkey.stops

        code, _pystray, _ui = run_fake_tray(
            passport.parse_tray_args(cli, []),
            play,
            bridge_cli=fake,
            launcher=launcher,
            hotkey=hotkey,
            load_ask=lambda: False,
        )
        self.assertEqual(code, 0)
        self.assertFalse(observed["checked"])
        self.assertEqual(observed["starts"], 0)
        self.assertEqual(observed["stops"], 0)
        self.assertFalse(launcher.ask)

    def test_ask_item_shortcut_in_use_is_disabled_and_hidden_in_cable(self):
        fake = FakeBridge()
        launcher = passport.TrayLauncher(fake, stop_timeout=3.0)
        self.addCleanup(launcher.stop)
        observed = {}

        def play(icon, ui):
            self.assertTrue(wait_until(lambda: launcher.status == "Ready"))
            ask = icon.menu.find("Advanced").action.find(
                "Ask with Ctrl+Alt+/ (shortcut in use)"
            )
            observed["label"] = ask.label()
            observed["enabled"] = ask.enabled()
            observed["checked"] = ask.checked()

        run_fake_tray(
            passport.parse_tray_args(cli, []),
            play,
            bridge_cli=fake,
            launcher=launcher,
            hotkey=FakeHotkey(failed=True),
        )
        self.assertEqual(observed["label"], "Ask with Ctrl+Alt+/ (shortcut in use)")
        self.assertFalse(observed["enabled"])
        self.assertTrue(observed["checked"])

        fake = FakeBridge()
        launcher = passport.TrayLauncher(fake, stop_timeout=3.0)
        self.addCleanup(launcher.stop)
        observed = {}

        def play_cable(icon, ui):
            self.assertTrue(wait_until(lambda: launcher.status == "Ready"))
            ask = icon.menu.find("Advanced").action.find("Ask with Ctrl+Alt+/")
            observed["visible"] = ask.visible()

        run_fake_tray(
            passport.parse_tray_args(cli, ["--mode", "cable", "--audio-device", "1"]),
            play_cable,
            bridge_cli=fake,
            launcher=launcher,
        )
        self.assertFalse(observed["visible"])

    def test_enabling_failed_registration_notifies_and_saves(self):
        fake = FakeBridge()
        launcher = passport.TrayLauncher(fake, stop_timeout=3.0)
        self.addCleanup(launcher.stop)
        hotkey = FakeHotkey()
        saved = []
        observed = {}

        def play(icon, ui):
            self.assertTrue(wait_until(lambda: launcher.status == "Ready"))
            ask = icon.menu.find("Advanced").action.find("Ask with Ctrl+Alt+/")
            ask.action(icon, ask)
            hotkey.failed = True
            ask.action(icon, ask)
            observed["label"] = ask.label()
            observed["enabled"] = ask.enabled()
            observed["checked"] = ask.checked()
            observed["notifications"] = [m for m, _ in icon.notifications]

        run_fake_tray(
            passport.parse_tray_args(cli, []),
            play,
            bridge_cli=fake,
            launcher=launcher,
            hotkey=hotkey,
            save_ask=saved.append,
        )
        self.assertEqual(saved, [False, True])
        self.assertTrue(launcher.ask)
        self.assertEqual(hotkey.starts, 2)
        self.assertEqual(observed["label"], "Ask with Ctrl+Alt+/ (shortcut in use)")
        self.assertFalse(observed["enabled"])
        self.assertTrue(observed["checked"])
        self.assertEqual(
            observed["notifications"], ["Ctrl+Alt+/ is in use by another program."]
        )

    def test_ask_save_failure_keeps_previous_setting(self):
        def fail_save(enabled):
            if enabled:
                raise OSError("read only")

        fake = FakeBridge()
        launcher = passport.TrayLauncher(fake, stop_timeout=3.0)
        self.addCleanup(launcher.stop)
        hotkey = FakeHotkey()
        observed = {}

        def play(icon, ui):
            self.assertTrue(wait_until(lambda: launcher.status == "Ready"))
            ask = icon.menu.find("Advanced").action.find("Ask with Ctrl+Alt+/")
            ask.action(icon, ask)
            observed["off"] = (ask.checked(), launcher.ask, hotkey.stops)
            ask.action(icon, ask)
            observed["failed_on"] = (ask.checked(), launcher.ask, hotkey.starts)
            observed["notifications"] = [m for m, _ in icon.notifications]

        run_fake_tray(
            passport.parse_tray_args(cli, []),
            play,
            bridge_cli=fake,
            launcher=launcher,
            hotkey=hotkey,
            save_ask=fail_save,
        )
        self.assertEqual(observed["off"], (False, False, 1))
        self.assertEqual(observed["failed_on"], (False, False, 1))
        self.assertEqual(
            observed["notifications"],
            ["Could not save the Ask shortcut setting. Ask stays off."],
        )

        fake = FakeBridge()
        launcher = passport.TrayLauncher(fake, stop_timeout=3.0)
        self.addCleanup(launcher.stop)
        hotkey = FakeHotkey()
        observed = {}

        def fail_disable(enabled):
            raise OSError("read only")

        def play_disable(icon, ui):
            self.assertTrue(wait_until(lambda: launcher.status == "Ready"))
            ask = icon.menu.find("Advanced").action.find("Ask with Ctrl+Alt+/")
            ask.action(icon, ask)
            observed["checked"] = ask.checked()
            observed["notifications"] = [m for m, _ in icon.notifications]

        run_fake_tray(
            passport.parse_tray_args(cli, []),
            play_disable,
            bridge_cli=fake,
            launcher=launcher,
            hotkey=hotkey,
            save_ask=fail_disable,
        )
        self.assertFalse(observed["checked"])
        self.assertFalse(launcher.ask)
        self.assertEqual(
            observed["notifications"],
            ["Ask is off for this session. Restart restores the saved setting."],
        )


class CompanionVisualsWiringTests(unittest.TestCase):
    def _controller(self):
        events = []
        state = {"visuals": None, "closed": 0, "prepared": False}

        class FakeVisuals:
            def handle(self, name, data):
                events.append((name, data))

            def prepare(self):
                state["prepared"] = True

            def panel_closed(self):
                state["closed"] += 1

            def close(self):
                pass

        def factory(root, scale):
            state["visuals"] = FakeVisuals()
            return state["visuals"]

        controller = passport.AskPanelController(
            object(),
            1.0,
            panel_factory=lambda on_action: FakeAskPanel(on_action),
            post=lambda work: work(),
            visuals_factory=factory,
        )
        return controller, events, state

    def test_on_companion_event_reaches_visuals(self):
        controller, events, state = self._controller()
        controller.on_companion_event("press", {"window": 1, "bounds": None})
        self.assertEqual(events, [("press", {"window": 1, "bounds": None})])
        self.assertIsNotNone(state["visuals"])
        self.assertTrue(state.get("prepared"))

    def test_closing_panel_clears_visuals(self):
        controller, events, state = self._controller()
        from bridge.ask_panel import PanelView

        controller.on_companion_event("press", {"window": 1, "bounds": None})
        controller._show(PanelView(), False)
        self.assertGreaterEqual(state["closed"], 1)

    def test_attach_pipeline_prepares_visuals(self):
        controller, events, state = self._controller()
        controller.attach_pipeline(object())
        self.assertIsNotNone(state["visuals"])
        self.assertTrue(state["prepared"])
        self.assertEqual(events, [])


class FakeTaskController:
    def __init__(self):
        self.started = []
        self.stops = 0
        self.enabled_value = True
        self.active_value = False

    def enabled(self):
        return self.enabled_value

    @property
    def active(self):
        return self.active_value

    def start(self, goal, background=False):
        self.started.append((goal, background))

    def stop(self):
        self.stops += 1
        self.active_value = False


class ComputerUseConfigTests(unittest.TestCase):
    def test_computer_use_round_trips_and_starts_absent(self):
        with tempfile.TemporaryDirectory() as tmp:
            target = Path(tmp) / "config.json"
            with patch.object(passport.config, "config_path", return_value=target):
                self.assertIsNone(passport.load_computer_use())
                passport.save_computer_use(True)
                self.assertIs(passport.load_computer_use(), True)
                data = json.loads(target.read_text(encoding="utf-8"))
                self.assertIs(data["task_access"], True)
                self.assertEqual(data["mode"], "direct")
                self.assertIs(data["polish"], False)
                self.assertIs(data["edit"], False)
                passport.save_computer_use(False)
                self.assertIs(passport.load_computer_use(), False)
                self.assertEqual([p.name for p in Path(tmp).iterdir()], ["config.json"])

    def test_computer_use_is_preserved_by_other_saves(self):
        with tempfile.TemporaryDirectory() as tmp:
            target = Path(tmp) / "config.json"
            with patch.object(passport.config, "config_path", return_value=target):
                passport.save_computer_use(False)
                passport.save_mode("cable")
                data = json.loads(target.read_text(encoding="utf-8"))
                self.assertEqual(data["mode"], "cable")
                self.assertIs(data["task_access"], False)
                passport.save_polish(True)
                data = json.loads(target.read_text(encoding="utf-8"))
                self.assertIs(data["task_access"], False)
                passport.save_edit(True)
                data = json.loads(target.read_text(encoding="utf-8"))
                self.assertIs(data["task_access"], False)
                passport.save_ask(True)
                passport.save_ask_web(True)
                data = json.loads(target.read_text(encoding="utf-8"))
                self.assertIs(data["task_access"], False)
                self.assertIs(data["ask"], True)
                passport.save_computer_use(True)
                self.assertIs(passport.load_computer_use(), True)
                data = json.loads(target.read_text(encoding="utf-8"))
                self.assertIs(data["ask_web"], True)
                self.assertIs(data["task_access"], True)

    def test_computer_use_ignores_missing_or_invalid_values(self):
        with tempfile.TemporaryDirectory() as tmp:
            target = Path(tmp) / "config.json"
            with patch.object(passport.config, "config_path", return_value=target):
                for text in (
                    "{broken",
                    "[]",
                    "{}",
                    '{"task_access": "yes"}',
                    '{"task_access": 1}',
                    '{"task_access": null}',
                ):
                    target.write_text(text, encoding="utf-8")
                    self.assertIsNone(passport.load_computer_use(), text)

    def test_a_yes_from_before_tasks_could_change_files_is_asked_for_again(self):
        with tempfile.TemporaryDirectory() as tmp:
            target = Path(tmp) / "config.json"
            with patch.object(passport.config, "config_path", return_value=target):
                target.write_text('{"computer_use": true}', encoding="utf-8")
                self.assertIsNone(passport.load_computer_use())
                passport.save_computer_use(True)
                self.assertIs(passport.load_computer_use(), True)
                target.write_text('{"computer_use": false}', encoding="utf-8")
                self.assertIs(passport.load_computer_use(), False)


class ComputerUseControllerTests(unittest.TestCase):
    def test_on_task_reaches_task_controller(self):
        fake = FakeTaskController()
        controller, _state = ask_controller(
            task_controller_factory=lambda: fake
        )
        self.assertTrue(controller.task_enabled())
        controller.on_task("open notepad", True)
        controller.on_task("write a list")
        self.assertEqual(
            fake.started, [("open notepad", True), ("write a list", False)]
        )

    def test_task_events_reach_the_passport_screen(self):
        from bridge.protocol import TASK_DONE, DictationStatus

        controller, _state = ask_controller()
        sent = []
        with patch("sys.stdout", new=io.StringIO()):
            controller.task_event("task_started", 0)
            controller.attach_device_status(sent.append)
            controller.task_event("task_waiting", 1)
            controller.task_event("task_seconds", 30)
            controller.task_event("task_done", 2)
            controller.attach_device_status(None)
            controller.task_event("task_failed", 0)
        self.assertEqual(
            sent, [DictationStatus.TASK_WAITING, DictationStatus.TASK_ENDED(TASK_DONE)]
        )

    def test_task_controller_built_lazily_once_and_stopped_on_close(self):
        built = []

        def factory():
            fake = FakeTaskController()
            built.append(fake)
            return fake

        controller, _state = ask_controller(task_controller_factory=factory)
        self.assertFalse(controller.task_active())
        controller.stop_task()
        self.assertEqual(built, [])
        self.assertTrue(controller.task_enabled())
        self.assertTrue(controller.task_enabled())
        controller.on_task("open notepad")
        self.assertEqual(len(built), 1)
        fake = built[0]
        fake.active_value = True
        self.assertTrue(controller.task_active())
        controller.close()
        self.assertEqual(fake.stops, 1)
        self.assertFalse(controller.task_active())

    def test_task_enabled_false_when_consent_false(self):
        fake = FakeTaskController()
        fake.enabled_value = False
        controller, _state = ask_controller(
            task_controller_factory=lambda: fake
        )
        self.assertFalse(controller.task_enabled())
        controller.on_task("open notepad")
        self.assertEqual(fake.started, [("open notepad", False)])

    def test_broken_or_missing_task_controller_degrades_quietly(self):
        def raising():
            raise RuntimeError("no pipeline")

        controller, _state = ask_controller(task_controller_factory=raising)
        self.assertFalse(controller.task_enabled())
        self.assertFalse(controller.task_active())
        controller.on_task("open notepad")
        controller.stop_task()

        controller, _state = ask_controller(task_controller_factory=lambda: None)
        self.assertFalse(controller.task_enabled())
        controller.on_task("open notepad")
        controller.close()

        class Broken:
            def enabled(self):
                raise RuntimeError("boom")

            @property
            def active(self):
                raise RuntimeError("boom")

            def start(self, goal, background=False):
                raise RuntimeError("boom")

            def stop(self):
                raise RuntimeError("boom")

        controller, _state = ask_controller(task_controller_factory=Broken)
        self.assertFalse(controller.task_enabled())
        self.assertFalse(controller.task_active())
        controller.on_task("open notepad")
        controller.stop_task()

    def test_on_ask_state_task_closes_panel_like_close_action(self):
        selection = FakeSelectionSource(SimpleNamespace(text="hello", editable=True))
        visuals_state = {"closed": 0}

        class FakeVisuals:
            def prepare(self):
                pass

            def handle(self, name, data):
                pass

            def panel_closed(self):
                visuals_state["closed"] += 1

            def close(self):
                pass

        controller, state = ask_controller(
            selection,
            root=object(),
            post=lambda work: work(),
            visuals_factory=lambda root, scale: FakeVisuals(),
        )
        pipeline = FakeAskPipeline()
        controller.attach_pipeline(pipeline)
        controller.trigger()
        panel = state["panels"][0]
        self.assertEqual(panel.view.mode, "compact")
        controller.on_ask_state("thinking", "why?")
        self.assertEqual(controller._last_question, "why?")
        controller.on_ask_state("task")
        self.assertEqual(panel.view.mode, "closed")
        self.assertEqual(panel.shows[-1][0].mode, "closed")
        self.assertFalse(panel.shows[-1][1])
        self.assertEqual(pipeline.end_calls, 1)
        self.assertIsNone(controller._last_question)
        self.assertGreaterEqual(visuals_state["closed"], 1)

    def test_on_ask_state_task_without_open_panel_does_not_open_one(self):
        controller, state = ask_controller()
        controller.on_ask_state("task")
        self.assertEqual(state["panels"], [])
        self.assertEqual(controller._view_state().mode, "closed")


class ComputerUseTrayTests(unittest.TestCase):
    def _launcher(self):
        fake = FakeBridge()
        launcher = passport.TrayLauncher(fake, stop_timeout=3.0)
        self.addCleanup(launcher.stop)
        return fake, launcher

    def test_computer_use_item_visible_checked_and_saves(self):
        fake, launcher = self._launcher()
        saved = []
        observed = {}

        def play(icon, ui):
            self.assertTrue(wait_until(lambda: launcher.status == "Ready"))
            item = icon.menu.find("Advanced").action.find(
                "Let Passport use my computer"
            )
            observed["visible"] = item.visible()
            observed["checked_initial"] = item.checked()
            item.action(icon, item)
            observed["checked_on"] = item.checked()
            observed["saved_on"] = list(saved)
            item.action(icon, item)
            observed["checked_off"] = item.checked()
            observed["saved_off"] = list(saved)

        with patch(
            "bridge.dsh_engine.find_dsh_runtime",
            return_value="runtime",
        ):
            code, _pystray, _ui = run_fake_tray(
                passport.parse_tray_args(cli, []),
                play,
                bridge_cli=fake,
                launcher=launcher,
                save_computer_use=saved.append,
            )
        self.assertEqual(code, 0)
        self.assertTrue(observed["visible"])
        self.assertFalse(observed["checked_initial"])
        self.assertTrue(observed["checked_on"])
        self.assertEqual(observed["saved_on"], [True])
        self.assertFalse(observed["checked_off"])
        self.assertEqual(observed["saved_off"], [True, False])

    def test_allowed_apps_can_be_forgotten_from_the_tray(self):
        fake, launcher = self._launcher()
        seen = []

        def play(icon, ui):
            self.assertTrue(wait_until(lambda: launcher.status == "Ready"))
            item = icon.menu.find("Advanced").action.find("Forget allowed apps")
            self.assertTrue(item.visible())
            item.action(icon, item)

        with patch("bridge.dsh_engine.find_dsh_runtime", return_value="runtime"), patch(
            "bridge.dsh_profile.forget_permissions", side_effect=lambda: seen.append(True)
        ):
            run_fake_tray(
                passport.parse_tray_args(cli, []), play, bridge_cli=fake, launcher=launcher
            )
        self.assertEqual(seen, [True])

    def test_computer_use_item_hidden_without_runtime_or_in_cable_mode(self):
        observed = {}

        fake, launcher = self._launcher()

        def play(icon, ui):
            self.assertTrue(wait_until(lambda: launcher.status == "Ready"))
            observed["visible_no_runtime"] = icon.menu.find("Advanced").action.find(
                "Let Passport use my computer"
            ).visible()

        with patch("bridge.dsh_engine.find_dsh_runtime", return_value=None):
            run_fake_tray(
                passport.parse_tray_args(cli, []),
                play,
                bridge_cli=fake,
                launcher=launcher,
            )

        fake, launcher = self._launcher()

        def play_cable(icon, ui):
            self.assertTrue(wait_until(lambda: launcher.status == "Ready"))
            observed["visible_cable"] = icon.menu.find("Advanced").action.find(
                "Let Passport use my computer"
            ).visible()

        with patch(
            "bridge.dsh_engine.find_dsh_runtime",
            return_value="runtime",
        ):
            run_fake_tray(
                passport.parse_tray_args(
                    cli, ["--mode", "cable", "--audio-device", "1"]
                ),
                play_cable,
                bridge_cli=fake,
                launcher=launcher,
            )
        self.assertFalse(observed["visible_no_runtime"])
        self.assertFalse(observed["visible_cable"])

    def test_computer_use_loads_saved_checked_state(self):
        fake, launcher = self._launcher()
        observed = {}

        def play(icon, ui):
            self.assertTrue(wait_until(lambda: launcher.status == "Ready"))
            item = icon.menu.find("Advanced").action.find(
                "Let Passport use my computer"
            )
            observed["checked"] = item.checked()

        with patch(
            "bridge.dsh_engine.find_dsh_runtime",
            return_value="runtime",
        ):
            run_fake_tray(
                passport.parse_tray_args(cli, []),
                play,
                bridge_cli=fake,
                launcher=launcher,
                load_computer_use=lambda: True,
            )
        self.assertTrue(observed["checked"])

    def test_computer_use_save_failure_on_enable_stays_off(self):
        fake, launcher = self._launcher()
        observed = {}

        def fail_save(enabled):
            raise OSError("read only")

        def play(icon, ui):
            self.assertTrue(wait_until(lambda: launcher.status == "Ready"))
            item = icon.menu.find("Advanced").action.find(
                "Let Passport use my computer"
            )
            self.assertTrue(item.visible())
            self.assertFalse(item.checked())
            item.action(icon, item)
            observed["checked_after"] = item.checked()
            observed["notifications"] = [m for m, _t in icon.notifications]

        with patch(
            "bridge.dsh_engine.find_dsh_runtime",
            return_value="runtime",
        ):
            run_fake_tray(
                passport.parse_tray_args(cli, []),
                play,
                bridge_cli=fake,
                launcher=launcher,
                save_computer_use=fail_save,
            )
        self.assertFalse(observed["checked_after"])
        self.assertEqual(
            observed["notifications"],
            ["Could not save the computer use setting. Computer use stays off."],
        )

    def test_computer_use_save_failure_on_disable_turns_off_for_session(self):
        fake, launcher = self._launcher()
        observed = {}

        def fail_save(enabled):
            raise OSError("read only")

        def play(icon, ui):
            self.assertTrue(wait_until(lambda: launcher.status == "Ready"))
            item = icon.menu.find("Advanced").action.find(
                "Let Passport use my computer"
            )
            self.assertTrue(item.checked())
            item.action(icon, item)
            observed["checked_after"] = item.checked()
            observed["notifications"] = [m for m, _t in icon.notifications]

        with patch(
            "bridge.dsh_engine.find_dsh_runtime",
            return_value="runtime",
        ):
            run_fake_tray(
                passport.parse_tray_args(cli, []),
                play,
                bridge_cli=fake,
                launcher=launcher,
                load_computer_use=lambda: True,
                save_computer_use=fail_save,
            )
        self.assertFalse(observed["checked_after"])
        self.assertEqual(
            observed["notifications"],
            [
                "Computer use is off for this session. "
                "Restart restores the saved setting."
            ],
        )

    def test_tray_task_reaches_controller_and_logs_events(self):
        from bridge import task_controller as task_controller_module

        fake, launcher = self._launcher()
        runners = []
        observed = {}
        output = io.StringIO()

        class FakeRunner:
            def __init__(
                self,
                goal,
                *,
                background=False,
                on_update=None,
                **kwargs,
            ):
                self.goal = goal
                self.background = background
                self.started = False
                self.stopped = False
                runners.append(self)

            def start(self):
                self.started = True

            def stop(self):
                self.stopped = True

        def play(icon, ui):
            self.assertTrue(wait_until(lambda: launcher.status == "Ready"))
            controller = fake.on_conversation
            observed["enabled"] = controller.task_enabled()
            observed["active_before"] = controller.task_active()
            with redirect_stdout(output):
                controller.on_task("open notepad", False)
            observed["active_during"] = controller.task_active()
            observed["first"] = (runners[0].goal, runners[0].background)
            with redirect_stdout(output):
                controller.on_task("write a list", True)
            observed["first_stopped"] = runners[0].stopped
            observed["second"] = (runners[1].goal, runners[1].background)
            controller.stop_task()
            observed["second_stopped"] = runners[1].stopped
            observed["active_after"] = controller.task_active()

        with patch(
            "bridge.dsh_engine.find_dsh_runtime",
            return_value="runtime",
        ), patch(
            "bridge.direct.find_minutes_exe",
            return_value="C:/Minutes/minutes.exe",
        ), patch.object(task_controller_module, "DshTaskRunner", FakeRunner):
            code, _pystray, _ui = run_fake_tray(
                passport.parse_tray_args(cli, []),
                play,
                bridge_cli=fake,
                launcher=launcher,
                load_computer_use=lambda: True,
            )
        self.assertEqual(code, 0)
        self.assertTrue(observed["enabled"])
        self.assertFalse(observed["active_before"])
        self.assertTrue(observed["active_during"])
        self.assertEqual(observed["first"], ("open notepad", False))
        self.assertTrue(observed["first_stopped"])
        self.assertTrue(observed["second"][0].startswith("write a list"))
        self.assertIs(observed["second"][1], True)
        self.assertTrue(observed["second_stopped"])
        self.assertFalse(observed["active_after"])
        lines = output.getvalue().splitlines()
        self.assertIn("event task_started 0", lines)
        self.assertIn("event task_started 1", lines)

    def test_turning_off_computer_use_stops_running_task(self):
        from bridge import task_controller as task_controller_module

        fake, launcher = self._launcher()
        saved = []
        runners = []
        observed = {}

        class FakeRunner:
            def __init__(self, goal, **kwargs):
                self.goal = goal
                self.stopped = False
                runners.append(self)

            def start(self):
                pass

            def stop(self):
                self.stopped = True

        def play(icon, ui):
            self.assertTrue(wait_until(lambda: launcher.status == "Ready"))
            controller = fake.on_conversation
            item = icon.menu.find("Advanced").action.find(
                "Let Passport use my computer"
            )
            with redirect_stdout(io.StringIO()):
                controller.on_task("open notepad", False)
            observed["active_before"] = controller.task_active()
            observed["stopped_before"] = runners[0].stopped
            item.action(icon, item)
            observed["checked_after"] = item.checked()
            observed["stopped_after"] = runners[0].stopped
            observed["active_after"] = controller.task_active()

        with patch(
            "bridge.dsh_engine.find_dsh_runtime",
            return_value="runtime",
        ), patch(
            "bridge.direct.find_minutes_exe",
            return_value="C:/Minutes/minutes.exe",
        ), patch.object(task_controller_module, "DshTaskRunner", FakeRunner):
            code, _pystray, _ui = run_fake_tray(
                passport.parse_tray_args(cli, []),
                play,
                bridge_cli=fake,
                launcher=launcher,
                load_computer_use=lambda: True,
                save_computer_use=saved.append,
            )
        self.assertEqual(code, 0)
        self.assertTrue(observed["active_before"])
        self.assertFalse(observed["stopped_before"])
        self.assertFalse(observed["checked_after"])
        self.assertTrue(observed["stopped_after"])
        self.assertFalse(observed["active_after"])
        self.assertEqual(saved, [False])

    def test_turning_off_computer_use_stops_task_even_if_save_fails(self):
        from bridge import task_controller as task_controller_module

        fake, launcher = self._launcher()
        runners = []
        observed = {}

        class FakeRunner:
            def __init__(self, goal, **kwargs):
                self.goal = goal
                self.stopped = False
                runners.append(self)

            def start(self):
                pass

            def stop(self):
                self.stopped = True

        def fail_save(enabled):
            raise OSError("read only")

        def play(icon, ui):
            self.assertTrue(wait_until(lambda: launcher.status == "Ready"))
            controller = fake.on_conversation
            item = icon.menu.find("Advanced").action.find(
                "Let Passport use my computer"
            )
            with redirect_stdout(io.StringIO()):
                controller.on_task("open notepad", False)
            item.action(icon, item)
            observed["checked_after"] = item.checked()
            observed["stopped_after"] = runners[0].stopped
            observed["active_after"] = controller.task_active()

        with patch(
            "bridge.dsh_engine.find_dsh_runtime",
            return_value="runtime",
        ), patch(
            "bridge.direct.find_minutes_exe",
            return_value="C:/Minutes/minutes.exe",
        ), patch.object(task_controller_module, "DshTaskRunner", FakeRunner):
            run_fake_tray(
                passport.parse_tray_args(cli, []),
                play,
                bridge_cli=fake,
                launcher=launcher,
                load_computer_use=lambda: True,
                save_computer_use=fail_save,
            )
        self.assertFalse(observed["checked_after"])
        self.assertTrue(observed["stopped_after"])
        self.assertFalse(observed["active_after"])

    def test_tray_task_disabled_when_consent_false(self):
        from bridge import task_controller as task_controller_module

        fake, launcher = self._launcher()
        runners = []
        observed = {}

        class FakeRunner:
            def __init__(self, goal, **kwargs):
                runners.append(goal)

            def start(self):
                pass

            def stop(self):
                pass

        def play(icon, ui):
            self.assertTrue(wait_until(lambda: launcher.status == "Ready"))
            controller = fake.on_conversation
            observed["enabled"] = controller.task_enabled()
            controller.on_task("open notepad", False)
            observed["runners"] = list(runners)
            observed["active"] = controller.task_active()

        with patch(
            "bridge.dsh_engine.find_dsh_runtime",
            return_value="runtime",
        ), patch(
            "bridge.direct.find_minutes_exe",
            return_value="C:/Minutes/minutes.exe",
        ), patch.object(task_controller_module, "DshTaskRunner", FakeRunner):
            run_fake_tray(
                passport.parse_tray_args(cli, []),
                play,
                bridge_cli=fake,
                launcher=launcher,
                load_computer_use=lambda: False,
            )
        self.assertFalse(observed["enabled"])
        self.assertEqual(observed["runners"], [])
        self.assertFalse(observed["active"])

    def test_tray_first_task_asks_permission_and_remembers_allow(self):
        from bridge import task_controller as task_controller_module

        fake, launcher = self._launcher()
        saved = []
        runners = []
        observed = {}

        class FakeRunner:
            def __init__(self, goal, **kwargs):
                self.goal = goal
                runners.append(self)

            def start(self):
                pass

            def stop(self):
                pass

        def play(icon, ui):
            self.assertTrue(wait_until(lambda: launcher.status == "Ready"))
            controller = fake.on_conversation
            item = icon.menu.find("Advanced").action.find(
                "Let Passport use my computer"
            )
            observed["checked_initial"] = item.checked()
            with redirect_stdout(io.StringIO()):
                controller.on_task("open notepad", False)
            task_controller = controller._task_controller
            if hasattr(task_controller, "_active_controller"):
                task_controller = task_controller._active_controller()
            observed["state"] = task_controller._panel_state
            observed["runners_before"] = [r.goal for r in runners]
            task_controller._on_allow()
            observed["saved"] = list(saved)
            observed["checked_after"] = item.checked()
            observed["runners_after"] = [r.goal for r in runners]
            observed["active"] = controller.task_active()
            controller.stop_task()

        with patch(
            "bridge.dsh_engine.find_dsh_runtime",
            return_value="runtime",
        ), patch(
            "bridge.direct.find_minutes_exe",
            return_value="C:/Minutes/minutes.exe",
        ), patch.object(task_controller_module, "DshTaskRunner", FakeRunner):
            run_fake_tray(
                passport.parse_tray_args(cli, []),
                play,
                bridge_cli=fake,
                launcher=launcher,
                load_computer_use=lambda: None,
                save_computer_use=saved.append,
            )
        self.assertFalse(observed["checked_initial"])
        self.assertEqual(observed["state"], "consent")
        self.assertEqual(observed["runners_before"], [])
        self.assertEqual(observed["saved"], [True])
        self.assertTrue(observed["checked_after"])
        self.assertEqual(observed["runners_after"], ["open notepad"])
        self.assertTrue(observed["active"])


class WorkspaceWiringTests(unittest.TestCase):
    def _launcher(self):
        fake = FakeBridge()
        launcher = passport.TrayLauncher(fake, stop_timeout=3.0)
        self.addCleanup(launcher.stop)
        return fake, launcher

    def test_open_workspace_item_sits_under_open_passport(self):
        fake, launcher = self._launcher()
        observed = {}

        def play(icon, ui):
            self.assertTrue(wait_until(lambda: launcher.status == "Ready"))
            labels = [item.label() for item in icon.menu.items]
            observed["labels"] = labels
            observed["open_default"] = icon.menu.find("Open Passport").kwargs.get("default")

        run_fake_tray(
            passport.parse_tray_args(cli, []), play, bridge_cli=fake, launcher=launcher
        )
        labels = observed["labels"]
        self.assertIn("Open workspace", labels)
        self.assertEqual(
            labels.index("Open workspace"), labels.index("Open Passport") + 1
        )
        self.assertTrue(observed["open_default"])

    def test_workspace_hotkey_toggles_the_workspace(self):
        fake, launcher = self._launcher()
        toggled = []
        hotkey = FakeHotkey(lambda: toggled.append(1))
        observed = {}

        def play(icon, ui):
            self.assertTrue(wait_until(lambda: launcher.status == "Ready"))
            observed["starts"] = hotkey.starts
            hotkey.trigger()

        run_fake_tray(
            passport.parse_tray_args(cli, []),
            play,
            bridge_cli=fake,
            launcher=launcher,
            workspace_hotkey=hotkey,
        )
        self.assertEqual(observed["starts"], 1)
        self.assertEqual(toggled, [1])
        self.assertEqual(hotkey.stops, 1)

    def test_workspace_hotkey_skips_silently_when_registration_fails(self):
        fake, launcher = self._launcher()
        hotkey = FakeHotkey(failed=True)
        observed = {}

        def play(icon, ui):
            self.assertTrue(wait_until(lambda: launcher.status == "Ready"))
            observed["starts"] = hotkey.starts

        code, _pystray, _ui = run_fake_tray(
            passport.parse_tray_args(cli, []),
            play,
            bridge_cli=fake,
            launcher=launcher,
            workspace_hotkey=hotkey,
        )
        self.assertEqual(code, 0)
        self.assertEqual(observed["starts"], 1)

    def test_voice_routes_to_workspace_when_it_wants_voice(self):
        controller, _state = ask_controller()
        notes = []

        class App:
            def wants_voice(self):
                return True

            def voice_text(self, text):
                notes.append(text)

        controller.attach_workspace(App())
        self.assertTrue(controller.task_takes_notes())
        controller.on_task_note("add a slide")
        self.assertEqual(notes, ["add a slide"])

    def test_voice_does_not_reach_workspace_when_it_does_not_want_voice(self):
        controller, _state = ask_controller()
        notes = []

        class App:
            def wants_voice(self):
                return False

            def voice_text(self, text):
                notes.append(text)

        controller.attach_workspace(App())
        self.assertFalse(controller.task_takes_notes())
        controller.on_task_note("add a slide")
        self.assertEqual(notes, [])

    def test_companion_level_and_live_transcript_forward_to_workspace(self):
        controller, _state = ask_controller()
        levels = []
        words = []

        class App:
            def wants_voice(self):
                return True

            def voice_text(self, text):
                pass

            def device_level(self, level):
                levels.append(level)

            def device_words(self, text):
                words.append(text)

        controller.attach_workspace(App())
        controller.on_companion_event("level", 0.5)
        controller.on_companion_event("transcript", {"live": True, "text": "hello"})
        controller.on_companion_event("transcript", {"live": False, "text": "done"})
        self.assertEqual(levels, [0.5])
        self.assertEqual(words, ["hello"])


class LazyImportTests(unittest.TestCase):
    def test_importing_passport_does_not_eagerly_import_heavy_modules(self):
        import subprocess

        script = (
            "import sys, passport\n"
            "print('numpy' in sys.modules)\n"
            "print('bridge.direct' in sys.modules)\n"
        )
        result = subprocess.run(
            [sys.executable, "-c", script],
            cwd=str(ROOT),
            capture_output=True,
            text=True,
            timeout=120,
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        lines = [line.strip() for line in result.stdout.splitlines() if line.strip()]
        self.assertEqual(lines[-2:], ["False", "False"], result.stdout)


if __name__ == "__main__":
    unittest.main()
