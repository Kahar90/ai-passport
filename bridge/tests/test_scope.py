import json
import tempfile
import unittest
from pathlib import Path

from bridge import scope as sc
from bridge import task_controller as tc
from bridge.task_session import TaskUpdate


class NormalizeScopeIdTests(unittest.TestCase):
    def test_lowercases_and_collapses_runs(self):
        self.assertEqual(sc.normalize_scope_id("Acme Corp"), "acme-corp")
        self.assertEqual(sc.normalize_scope_id("  Foo__Bar  "), "foo-bar")
        self.assertEqual(sc.normalize_scope_id("a---b"), "a-b")

    def test_strips_leading_and_trailing_separators(self):
        self.assertEqual(sc.normalize_scope_id("--hello--"), "hello")
        self.assertEqual(sc.normalize_scope_id("!!!hi!!!"), "hi")

    def test_caps_length_at_forty(self):
        long_raw = "a" * 100
        result = sc.normalize_scope_id(long_raw)
        self.assertEqual(result, "a" * 40)
        self.assertEqual(len(result), 40)

    def test_truncation_strips_trailing_dash(self):
        raw = "a" * 39 + "-" + "b" * 10
        result = sc.normalize_scope_id(raw)
        self.assertEqual(len(result), 39)
        self.assertFalse(result.endswith("-"))

    def test_empty_and_non_string_raise(self):
        for bad in ("", "   ", "!!!", "---", None, 123):
            with self.assertRaises(ValueError):
                sc.normalize_scope_id(bad)


class BuiltinScopeTests(unittest.TestCase):
    def test_builtin_ids(self):
        self.assertEqual(sc.BUILTIN_SCOPE_IDS, ("personal", "general", "temporary"))

    def test_helpers(self):
        self.assertEqual(sc.personal_scope().id, "personal")
        self.assertEqual(sc.personal_scope().kind, "personal")
        self.assertTrue(sc.personal_scope().persistent)
        self.assertEqual(sc.general_scope().id, "general")
        self.assertEqual(sc.general_scope().kind, "general")
        temp = sc.temporary_scope()
        self.assertEqual(temp.id, "temporary")
        self.assertEqual(temp.kind, "temporary")
        self.assertFalse(temp.persistent)

    def test_project_scope(self):
        scope = sc.project_scope("Acme Corp")
        self.assertEqual(scope.id, "acme-corp")
        self.assertEqual(scope.label, "Acme Corp")
        self.assertEqual(scope.kind, "project")
        self.assertTrue(scope.persistent)
        explicit = sc.project_scope("Acme Corp", scope_id="custom-id")
        self.assertEqual(explicit.id, "custom-id")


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
        self.assertEqual(ids, ["personal", "general", "temporary"])

    def test_add_project_persists_and_reloads(self):
        registry = sc.ScopeRegistry(self.path)
        scope = registry.add_project("Acme Corp")
        self.assertEqual(scope.id, "acme-corp")
        reloaded = sc.ScopeRegistry(self.path)
        self.assertIsNotNone(reloaded.get("acme-corp"))
        self.assertEqual(reloaded.get("acme-corp").label, "Acme Corp")

    def test_select_persists_active(self):
        registry = sc.ScopeRegistry(self.path)
        registry.add_project("Acme")
        registry.select("acme")
        reloaded = sc.ScopeRegistry(self.path)
        self.assertEqual(reloaded.active().id, "acme")

    def test_select_unknown_raises(self):
        registry = sc.ScopeRegistry(self.path)
        with self.assertRaises(ValueError):
            registry.select("nope")

    def test_add_project_rejects_reserved_id(self):
        registry = sc.ScopeRegistry(self.path)
        with self.assertRaises(ValueError):
            registry.add_project("Personal")
        with self.assertRaises(ValueError):
            registry.add_project("Temporary")

    def test_remove_project(self):
        registry = sc.ScopeRegistry(self.path)
        registry.add_project("Acme")
        registry.select("acme")
        self.assertTrue(registry.remove_project("acme"))
        self.assertIsNone(registry.get("acme"))
        self.assertEqual(registry.active().id, "personal")
        self.assertFalse(registry.remove_project("acme"))

    def test_atomic_write_leaves_no_temp(self):
        registry = sc.ScopeRegistry(self.path)
        registry.add_project("Acme")
        leftovers = list(self.path.parent.glob("*.tmp"))
        self.assertEqual(leftovers, [])
        self.assertTrue(self.path.exists())

    def test_corrupt_file_falls_back(self):
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.path.write_text("{not json", encoding="utf-8")
        registry = sc.ScopeRegistry(self.path)
        self.assertEqual(registry.active().id, "personal")
        self.assertEqual([s.id for s in registry.list_scopes()],
                         ["personal", "general", "temporary"])

    def test_non_dict_and_bad_entries_are_ignored(self):
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.path.write_text(json.dumps([1, 2, 3]), encoding="utf-8")
        registry = sc.ScopeRegistry(self.path)
        self.assertEqual(registry.active().id, "personal")

        self.path.write_text(
            json.dumps({
                "active_id": "ghost",
                "projects": [
                    {"id": "ok", "label": "Ok"},
                    {"id": "personal", "label": "Reserved"},
                    {"id": 5, "label": "Bad"},
                    "not a dict",
                    {"id": "", "label": "Empty"},
                ],
            }),
            encoding="utf-8",
        )
        registry = sc.ScopeRegistry(self.path)
        self.assertIsNotNone(registry.get("ok"))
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
        self.assertEqual(
            registry.profile_dir(sc.project_scope("Acme"), root=root),
            root / "acme",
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

        active["id"] = "general"
        router.switch_scope("general")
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
