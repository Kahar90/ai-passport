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
        self.companion_calls = []
        self.start_typed_ok = True

    def start_companion_conversation(self, window=0, *, allow_without_asker=False):
        self.companion_calls.append((window, allow_without_asker))
        self.conversation = AskConversation.companion(window)
        return True

    def submit_typed(self, text):
        self.typed.append(text)
        return self.start_typed_ok

    def end_conversation(self):
        self.conversation = None


def setUpModule():
    # Never reach this machine's Hermes; Hermes tests patch it back.
    unittest.enterModuleContext(
        patch.object(passport, "hermes_desktop_installed", return_value=False)
    )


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


class ActiveScopeLabelTests(unittest.TestCase):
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
