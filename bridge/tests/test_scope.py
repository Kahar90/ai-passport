import json
import tempfile
import unittest
from pathlib import Path

from bridge import scope as sc
from bridge import task_controller as tc
from bridge.task_session import TaskUpdate


class BuiltinScopeTests(unittest.TestCase):
    def test_builtin_ids(self):
        self.assertEqual(sc.BUILTIN_SCOPE_IDS, ("personal", "temporary"))

    def test_helpers(self):
        personal = sc.personal_scope()
        self.assertEqual(personal.id, "personal")
        self.assertEqual(personal.kind, "personal")
        self.assertEqual(personal.label, "Memory")
        self.assertTrue(personal.persistent)
        temp = sc.temporary_scope()
        self.assertEqual(temp.id, "temporary")
        self.assertEqual(temp.kind, "temporary")
        self.assertEqual(temp.label, "Off the record")
        self.assertFalse(temp.persistent)

    def test_project_and_general_scopes_are_gone(self):
        self.assertFalse(hasattr(sc, "project_scope"))
        self.assertFalse(hasattr(sc, "general_scope"))


class ScopeRegistryTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.path = Path(self.tmp.name) / "scopes.json"

    def tearDown(self):
        self.tmp.cleanup()

    def test_defaults_when_missing(self):
        registry = sc.ScopeRegistry(self.path)
        self.assertEqual(registry.active().id, "personal")
        ids = [scope.id for scope in registry.list_scopes()]
        self.assertEqual(ids, ["personal", "temporary"])

    def test_select_persists_active(self):
        registry = sc.ScopeRegistry(self.path)
        registry.select("temporary")
        reloaded = sc.ScopeRegistry(self.path)
        self.assertEqual(reloaded.active().id, "temporary")

    def test_select_unknown_raises(self):
        registry = sc.ScopeRegistry(self.path)
        with self.assertRaises(ValueError):
            registry.select("nope")

    def test_old_project_active_falls_back_to_personal(self):
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.path.write_text(
            json.dumps({"active_id": "acme", "projects": [{"id": "acme", "label": "Acme"}]}),
            encoding="utf-8",
        )
        registry = sc.ScopeRegistry(self.path)
        self.assertIsNone(registry.get("acme"))
        self.assertEqual(registry.active().id, "personal")

    def test_atomic_write_leaves_no_temp(self):
        registry = sc.ScopeRegistry(self.path)
        registry.select("temporary")
        leftovers = list(self.path.parent.glob("*.tmp"))
        self.assertEqual(leftovers, [])
        self.assertTrue(self.path.exists())

    def test_corrupt_file_falls_back(self):
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.path.write_text("{not json", encoding="utf-8")
        registry = sc.ScopeRegistry(self.path)
        self.assertEqual(registry.active().id, "personal")
        self.assertEqual([s.id for s in registry.list_scopes()],
                         ["personal", "temporary"])

    def test_non_dict_and_bad_entries_are_ignored(self):
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.path.write_text(json.dumps([1, 2, 3]), encoding="utf-8")
        registry = sc.ScopeRegistry(self.path)
        self.assertEqual(registry.active().id, "personal")

        self.path.write_text(
            json.dumps({"active_id": "ghost"}),
            encoding="utf-8",
        )
        registry = sc.ScopeRegistry(self.path)
        self.assertIsNone(registry.get("ghost"))
        self.assertEqual(registry.active().id, "personal")

    def test_profile_dir(self):
        registry = sc.ScopeRegistry(self.path)
        root = Path(self.tmp.name) / "profiles"
        self.assertIsNone(registry.profile_dir(sc.temporary_scope(), root=root))
        self.assertEqual(
            registry.profile_dir(sc.personal_scope(), root=root),
            root / "personal",
        )


class _CapturingRunner:
    def __init__(self, goal, **kwargs):
        self.goal = goal
        self.on_update = kwargs.get("on_update")
        self.stop_calls = 0

    def start(self):
        pass

    def stop(self):
        self.stop_calls += 1

    def approve(self, allowed):
        pass

    def add_note(self, text):
        return False

    def resume(self):
        pass


class ScopedTaskRouterLeakTests(unittest.TestCase):
    def _build_router(self):
        self.runners = []
        active = {"id": "customer-a"}

        def runner_factory(goal, **kwargs):
            runner = _CapturingRunner(goal, **kwargs)
            self.runners.append(runner)
            return runner

        def controller_factory(scope_id):
            return tc.TaskController(
                None,
                1.0,
                post=lambda work: work(),
                load_consent=lambda: True,
                save_consent=lambda value: None,
                runner_factory=runner_factory,
                find_runtime=lambda: "runtime",
                scope_id=scope_id,
            )

        router = sc.ScopedTaskRouter(controller_factory, lambda: active["id"])
        return router, active

    def test_customer_b_goal_has_no_trace_of_customer_a(self):
        router, active = self._build_router()

        router.start("Draft the Acme invoice", False)
        runner_a = self.runners[-1]
        runner_a.on_update(
            TaskUpdate(
                "done",
                "Saved",
                (),
                output=tc.TaskOutput(
                    kind="file",
                    target="C:/work/acme-invoice.docx",
                    label="Saved acme-invoice.docx",
                ),
            )
        )
        router.put_away_result()

        active["id"] = "customer-b"
        router.switch_scope("customer-b")
        router.start("Write a welcome note", False)
        runner_b = self.runners[-1]

        self.assertNotIn("Acme", runner_b.goal)
        self.assertNotIn("acme-invoice", runner_b.goal)
        self.assertNotIn("Draft the Acme invoice", runner_b.goal)
        self.assertEqual(runner_b.goal, "Write a welcome note")

    def test_switching_back_preserves_customer_a_context(self):
        router, active = self._build_router()

        router.start("Draft the Acme invoice", False)
        runner_a = self.runners[-1]
        runner_a.on_update(TaskUpdate("done", "Saved", ()))

        active["id"] = "customer-b"
        router.switch_scope("customer-b")
        router.start("Write a welcome note", False)

        active["id"] = "customer-a"
        router.switch_scope("customer-a")
        router.start("Now add the totals", False)
        followup = self.runners[-1]

        self.assertIn("Draft the Acme invoice", followup.goal)
        self.assertIn("Now add the totals", followup.goal)


class ScopedTaskRouterTemporaryTests(unittest.TestCase):
    def test_leaving_temporary_resets_context(self):
        controllers = {}

        def controller_factory(scope_id):
            controller = tc.TaskController(
                None,
                1.0,
                post=lambda work: work(),
                load_consent=lambda: True,
                save_consent=lambda value: None,
                runner_factory=lambda goal, **kw: _CapturingRunner(goal, **kw),
                find_runtime=lambda: "runtime",
                scope_id=scope_id,
            )
            controllers[scope_id] = controller
            return controller

        active = {"id": "temporary"}
        router = sc.ScopedTaskRouter(controller_factory, lambda: active["id"])

        router.start("Scratch task", False)
        temp_controller = controllers["temporary"]
        self.assertTrue(temp_controller._turns)

        active["id"] = "personal"
        router.switch_scope("personal")

        self.assertEqual(temp_controller._turns, [])
        self.assertIsNone(temp_controller._current_turn)
        self.assertTrue(temp_controller._chain_stopped)

    def test_switch_away_from_non_temporary_keeps_context(self):
        controllers = {}

        def controller_factory(scope_id):
            controller = tc.TaskController(
                None,
                1.0,
                post=lambda work: work(),
                load_consent=lambda: True,
                save_consent=lambda value: None,
                runner_factory=lambda goal, **kw: _CapturingRunner(goal, **kw),
                find_runtime=lambda: "runtime",
                scope_id=scope_id,
            )
            controllers[scope_id] = controller
            return controller

        active = {"id": "personal"}
        router = sc.ScopedTaskRouter(controller_factory, lambda: active["id"])
        router.start("Keep me", False)
        personal = controllers["personal"]
        self.assertTrue(personal._turns)

        active["id"] = "temporary"
        router.switch_scope("temporary")
        self.assertTrue(personal._turns)

    def test_active_property_reflects_controller(self):
        controllers = {}

        def controller_factory(scope_id):
            controller = tc.TaskController(
                None,
                1.0,
                post=lambda work: work(),
                load_consent=lambda: True,
                save_consent=lambda value: None,
                runner_factory=lambda goal, **kw: _CapturingRunner(goal, **kw),
                find_runtime=lambda: "runtime",
                scope_id=scope_id,
            )
            controllers[scope_id] = controller
            return controller

        active = {"id": "personal"}
        router = sc.ScopedTaskRouter(controller_factory, lambda: active["id"])
        self.assertFalse(router.active)
        router.start("Run it", False)
        self.assertTrue(router.active)


if __name__ == "__main__":
    unittest.main()
