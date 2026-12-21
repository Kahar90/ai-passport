import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))

import passport
from bridge import config
from bridge import scope as sc
from bridge.ask import AskConversation
from bridge.tests.test_launcher_skills import run_fake_tray, wait_until


class _ConfigSandbox:
    def __init__(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.path = Path(self.tmp.name) / "config.json"

    def __enter__(self):
        self._patch = patch.object(config, "config_path", lambda: self.path)
        self._patch.start()
        return self

    def __exit__(self, *exc):
        self._patch.stop()
        self.tmp.cleanup()

    def write(self, data):
        self.path.write_text(json.dumps(data), encoding="utf-8")

    def read(self):
        return json.loads(self.path.read_text(encoding="utf-8"))


class _FakePipeline:
    def __init__(self):
        self.conversation = None
        self.typed = []
        self.agent = []
        self.companion_calls = []
        self.start_typed_ok = True
        self.agent_ok = True

    def start_companion_conversation(self, window=0, *, allow_without_asker=False):
        self.companion_calls.append((window, allow_without_asker))
        self.conversation = AskConversation.companion(window)
        return True

    def submit_typed(self, text):
        self.typed.append(text)
        return self.start_typed_ok

    def submit_agent_typed(self, text, runner, *, on_cancel=None):
        self.agent.append((text, runner, on_cancel))
        if not self.agent_ok:
            return False
        result = runner(self.conversation, text)
        self.conversation = self.conversation.after(text, result, typed=True)
        return True

    def end_conversation(self):
        self.conversation = None


class _FakeEngine:
    def __init__(self, available=True, enabled=True, raises=None, ready=True):
        self._available = available
        self._enabled = enabled
        self._raises = raises
        self._ready = ready
        self.calls = []
        self.warm_calls = []
        self.reset_calls = []
        self.closed = False

    @property
    def enabled(self):
        return self._enabled

    def set_enabled(self, value):
        self._enabled = bool(value)

    def available(self):
        return self._available

    def ready(self, scope_id):
        return self._ready

    def warm(self, scope_id, persistent=True):
        self.warm_calls.append((scope_id, persistent))

    def reset_scope(self, scope_id):
        self.reset_calls.append(scope_id)

    def ask(self, scope_id, prompt, *, persistent=True, on_chunk=None):
        self.calls.append((scope_id, prompt, persistent))
        if self._raises is not None:
            raise self._raises
        return type("Reply", (), {"text": f"hermes:{prompt}"})()

    def cancel(self, scope_id):
        pass

    def close(self):
        self.closed = True


def _controller(**kwargs):
    return passport.AskPanelController(post=lambda work: work(), **kwargs)


class TriggerCompanionTests(unittest.TestCase):
    def test_opens_without_ble_or_selection(self):
        pipeline = _FakePipeline()
        controller = _controller(local_pipeline_factory=lambda: pipeline)
        snip_calls = []
        controller._snip_factory = lambda *a, **k: snip_calls.append(1)
        try:
            with patch.object(passport, "hermes_desktop_installed", return_value=False):
                controller.trigger_companion()
            self.assertEqual(len(pipeline.companion_calls), 1)
            self.assertEqual(pipeline.companion_calls[0][0], 0)
            self.assertFalse(pipeline.companion_calls[0][1])
            self.assertEqual(snip_calls, [])
            self.assertIsNotNone(controller._current_pipeline())
            self.assertIsNotNone(controller._view_state().conversation)
        finally:
            controller.close()


class HermesDefaultAndFallbackTests(unittest.TestCase):
    def test_load_hermes_enabled_defaults_true(self):
        with _ConfigSandbox():
            self.assertTrue(passport.load_hermes_enabled())
            self.assertEqual(passport.load_active_scope(), "personal")

    def test_load_hermes_enabled_malformed_defaults_true(self):
        with _ConfigSandbox() as sandbox:
            sandbox.path.write_text("{not json", encoding="utf-8")
            self.assertTrue(passport.load_hermes_enabled())
            self.assertEqual(passport.load_active_scope(), "personal")

    def test_load_hermes_enabled_explicit_false(self):
        with _ConfigSandbox() as sandbox:
            sandbox.path.write_text('{"hermes_enabled": false}', encoding="utf-8")
            self.assertFalse(passport.load_hermes_enabled())


class HermesWarmStartupTests(unittest.TestCase):
    def test_startup_warms_active_scope_when_enabled(self):
        engine = _FakeEngine(available=True, enabled=True, ready=False)

        def play(icon, ui):
            pass

        code, _pystray, _ui = run_fake_tray(
            passport.parse_tray_args(passport.cli, []),
            play,
            hermes_engine=engine,
            load_hermes_enabled=lambda: True,
        )
        self.assertEqual(code, 0)
        self.assertTrue(engine.warm_calls)

    def test_toggle_on_warms_active_scope(self):
        engine = _FakeEngine(available=True, enabled=False, ready=False)
        state = {"enabled": False}

        def play(icon, ui):
            item = icon.menu.find("Advanced").action.find("Use Hermes memory")
            item.action(icon, item)
            self.assertTrue(wait_until(lambda: bool(engine.warm_calls)))

        code, _pystray, _ui = run_fake_tray(
            passport.parse_tray_args(passport.cli, []),
            play,
            hermes_engine=engine,
            load_hermes_enabled=lambda: state["enabled"],
            save_hermes_enabled=lambda value: state.__setitem__("enabled", bool(value)),
        )
        self.assertEqual(code, 0)
        self.assertTrue(engine.warm_calls)


class _FakeTaskController:
    def __init__(self, scope_id):
        self.scope_id = scope_id
        self.started = []
        self.reset = 0

    def start(self, *args, **kwargs):
        self.started.append(args)

    def reset_context(self):
        self.reset += 1

    def stop(self):
        pass

    def enabled(self):
        return True

    def available(self):
        return True

    def active(self):
        return False

    def takes_notes(self):
        return False

    def prepare(self):
        pass

    def add_note(self, *a, **k):
        pass

    def put_away_result(self):
        pass


class ScopedRoutingTests(unittest.TestCase):
    def test_isolated_controllers_and_temporary_reset(self):
        with _ConfigSandbox() as sandbox:
            registry = sc.ScopeRegistry(path=sandbox.path.parent / "scopes.json")
            built = {}

            def build(scope_id):
                controller = _FakeTaskController(scope_id)
                built[scope_id] = controller
                return controller

            controller = _controller(scope_registry=registry)
            controller._build_scoped_task_controller = build
            try:
                controller.set_scope("personal")
                router = controller._ensure_task_controller()
                self.assertIsInstance(router, sc.ScopedTaskRouter)
                router.start("goal personal")
                self.assertEqual(built["personal"].started, [("goal personal",)])

                controller.set_scope("temporary")
                router.start("goal temp")
                self.assertEqual(built["temporary"].started, [("goal temp",)])

                controller.set_scope("personal")
                self.assertEqual(built["temporary"].reset, 1)
                self.assertIsNot(built["temporary"], built["personal"])
            finally:
                controller.close()

    def test_custom_factory_accepting_scope_id_is_wrapped_in_router(self):
        with _ConfigSandbox() as sandbox:
            registry = sc.ScopeRegistry(path=sandbox.path.parent / "scopes.json")
            seen = []

            def factory(scope_id):
                seen.append(scope_id)
                return _FakeTaskController(scope_id)

            controller = _controller(
                scope_registry=registry, task_controller_factory=factory
            )
            try:
                controller.set_scope("temporary")
                router = controller._ensure_task_controller()
                self.assertIsInstance(router, sc.ScopedTaskRouter)
                router.start("goal")
                self.assertEqual(seen, ["temporary"])
            finally:
                controller.close()

    def test_plain_factory_without_scope_id_used_directly(self):
        with _ConfigSandbox() as sandbox:
            registry = sc.ScopeRegistry(path=sandbox.path.parent / "scopes.json")
            built = []

            def factory():
                built.append(1)
                return _FakeTaskController("personal")

            controller = _controller(
                scope_registry=registry, task_controller_factory=factory
            )
            try:
                controller.set_scope("temporary")
                controller._ensure_task_controller()
                self.assertEqual(built, [1])
            finally:
                controller.close()


class SaveConfigKeepAskTests(unittest.TestCase):
    def test_preserves_hermes_enabled_and_active_scope(self):
        from bridge import ui as ui_module

        with _ConfigSandbox() as sandbox:
            sandbox.write(
                {
                    "name": "PC",
                    "mode": "direct",
                    "hermes_enabled": True,
                    "active_scope": "acme",
                }
            )
            cfg = config.Config(name="PC2", mode="cable")
            ui_module.save_config_keep_ask(cfg)
            data = sandbox.read()
            self.assertEqual(data["hermes_enabled"], True)
            self.assertEqual(data["active_scope"], "acme")


class RealHermesToggleAndFallbackTests(unittest.TestCase):
    def test_real_default_off_engine_can_be_enabled(self):
        from bridge import hermes_engine as he

        engine = he.HermesEngine(
            he.HermesConfig(enabled=False),
            process_factory=lambda *a, **k: None,
        )
        self.assertFalse(engine.available())
        engine.set_enabled(True)
        self.assertTrue(engine.available())
        engine.set_enabled(False)
        self.assertFalse(engine.available())


def _off_record_item(icon):
    return icon.menu.find("Advanced").action.find("Off the record (don't remember)")


class TrayOffTheRecordTests(unittest.TestCase):
    def test_toggle_off_record_on_and_off(self):
        with _ConfigSandbox() as sandbox:
            registry = sc.ScopeRegistry(path=sandbox.path.parent / "scopes.json")
            observed = {}

            def play(icon, ui):
                off_item = _off_record_item(icon)
                self.assertFalse(off_item.checked())
                off_item.action(icon, off_item)
                self.assertTrue(wait_until(lambda: registry.active().id == "temporary"))
                observed["on"] = sandbox.read()["active_scope"]
                off_item = _off_record_item(icon)
                self.assertTrue(off_item.checked())
                off_item.action(icon, off_item)
                self.assertTrue(wait_until(lambda: registry.active().id == "personal"))
                observed["off"] = sandbox.read()["active_scope"]

            code, _pystray, _ui = run_fake_tray(
                passport.parse_tray_args(passport.cli, []),
                play,
                scope_registry=registry,
            )
            self.assertEqual(code, 0)
            self.assertEqual(observed["on"], "temporary")
            self.assertEqual(observed["off"], "personal")

    def test_active_scope_label_only_when_off_record(self):
        with _ConfigSandbox() as sandbox:
            registry = sc.ScopeRegistry(path=sandbox.path.parent / "scopes.json")
            controller = _controller(scope_registry=registry)
            try:
                self.assertEqual(controller.active_scope_label(), "")
                controller.set_scope("temporary")
                self.assertEqual(controller.active_scope_label(), "Off the record")
                controller.set_scope("personal")
                self.assertEqual(controller.active_scope_label(), "")
            finally:
                controller.close()


if __name__ == "__main__":
    unittest.main()
