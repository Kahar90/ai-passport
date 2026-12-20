"""Tests for WorkspaceApp routing, context isolation, tasks, ask, and mic."""

from __future__ import annotations

import sqlite3
import tempfile
import time
import unittest
from pathlib import Path

from bridge.hermes_engine import HermesUnavailableError
from bridge.workspace_app import ERR_NO_STORE, MAX_CONTEXT_SENT, WorkspaceApp
from bridge.workspace_contract import ComposerRequest
from bridge.workspace_store import SqliteWorkspaceStore


class FakeWindow:
    def __init__(self) -> None:
        self.calls = []
        self.tasks = []
        self.streams = []
        self.status = []
        self.listening = []
        self.visible = False
        self.opened = []
        self.refreshed = []

    def show(self, thread_id=None):
        self.visible = True
        self.calls.append(("show", thread_id))

    def hide(self):
        self.visible = False
        self.calls.append(("hide",))

    def is_visible(self):
        return self.visible

    def open_thread(self, thread_id):
        self.opened.append(thread_id)

    def refresh_threads(self):
        pass

    def refresh_turns(self, thread_id, done=False):
        self.refreshed.append((thread_id, done))

    def set_task(self, task):
        self.tasks.append(task)

    def set_status(self, kind, message=""):
        self.status.append((kind, message))

    def append_stream(self, thread_id, text):
        self.streams.append((thread_id, text))

    def listen(self, level=None, words=None):
        self.listening.append((level, words))

    def stop_listening(self):
        self.listening.append(("stop",))


class FakeCompact:
    def __init__(self) -> None:
        self.shown = []

    def show_task(self, task):
        self.shown.append(("task", task))

    def show_listening(self, level, words):
        self.shown.append(("listen", level, words))

    def hide(self):
        self.shown.append(("hide",))


class FakeController:
    def __init__(self, observer=None, show_panel=False) -> None:
        self.observer = observer
        self.show_panel = show_panel
        self.started = []
        self.stopped = 0
        self.approved = []
        self.resumed = 0
        self.granted = []
        self.closed = 0
        self._finished = False

    def start(self, goal, background=False, *, context=None):
        self.started.append((goal, context))

    @property
    def active(self):
        return bool(self.started) and not self._finished

    def stop(self):
        self.stopped += 1

    def approve(self, allow):
        self.approved.append(allow)

    def resume(self):
        self.resumed += 1

    def grant_consent(self, allow):
        self.granted.append(allow)

    def close(self):
        self.closed += 1


class FakeHermes:
    def __init__(self, available=True, fail=False) -> None:
        self._available = available
        self._fail = fail
        self.asks = []
        self.reset = []

    def available(self):
        return self._available

    def ask(self, scope, prompt, *, persistent=True, on_chunk=None):
        self.asks.append((scope, prompt, persistent))
        if self._fail:
            raise HermesUnavailableError("down")
        if on_chunk:
            on_chunk("hello ")
            on_chunk("world")

        class _Reply:
            text = "hello world"

        return _Reply()

    def reset_scope(self, scope):
        self.reset.append(scope)


class FakeListener:
    def __init__(self) -> None:
        self.stopped = 0
        self._on_text = None

    def listen(self, on_text, on_error, on_level=None):
        self._on_text = on_text

    def stop(self):
        self.stopped += 1


def _make_app(root, *, hermes=None, hermes_enabled=None, ask_fallback=None,
              task_enabled=None, scope="personal", controller=None,
              listener_factory=None, foreground_hwnd=None):
    store = SqliteWorkspaceStore(Path(root))
    window = FakeWindow()
    compact = FakeCompact()
    controller = controller or FakeController()
    calls = {"n": 0}

    def factory(observer=None, show_panel=False):
        calls["n"] += 1
        controller.observer = observer
        controller.show_panel = show_panel
        return controller

    app = WorkspaceApp(
        None, 1.0,
        post=lambda fn: fn(),
        store_factory=lambda: store,
        previewer_factory=lambda: object(),
        task_controller_factory=factory,
        hermes_engine=hermes,
        hermes_enabled=hermes_enabled or (lambda: hermes is not None),
        ask_fallback=ask_fallback,
        listener_factory=listener_factory,
        task_enabled=task_enabled or (lambda: False),
        open_path=lambda p: None,
        scope_id=lambda: scope,
        on_event=None,
        foreground_hwnd=foreground_hwnd,
    )
    app._build()
    app._window = window
    app._compact = compact
    app._factory_calls = calls
    return app, store, window, controller


def _wait_until(predicate, timeout=2.0):
    end = time.time() + timeout
    while time.time() < end:
        if predicate():
            return True
        time.sleep(0.01)
    return predicate()


class WorkspaceAppTests(unittest.TestCase):
    def setUp(self) -> None:
        self._dir = tempfile.TemporaryDirectory()
        self.root = self._dir.name
        self._stores = []

    def tearDown(self) -> None:
        for store in self._stores:
            try:
                store.close()
            except Exception:
                pass
        self._dir.cleanup()

    def _make(self, **kwargs):
        app, store, window, controller = _make_app(self.root, **kwargs)
        self._stores.append(store)
        return app, store, window, controller

    def _complete(self, controller):
        controller._finished = True
        controller.observer({
            "event": "update", "state": "done", "title": "Done",
            "detail": "", "steps": [], "output_path": None,
        })

    def _add_file(self, app, path, thread_id=None):
        from unittest import mock

        with mock.patch("tkinter.filedialog.askopenfilename", return_value=path):
            app._on_add_file(thread_id)

    def test_add_file_without_thread_starts_a_conversation_about_it(self):
        app, store, window, controller = self._make()
        doc = Path(self.root) / "Plan.docx"
        doc.write_bytes(b"not really a docx")
        self._add_file(app, str(doc))
        threads = store.recent_threads()
        self.assertEqual(len(threads), 1)
        self.assertFalse(threads[0].off_record)
        self.assertEqual([a.name for a in store.artifacts(threads[0].id)], ["Plan.docx"])
        self.assertEqual(window.opened, [threads[0].id])
        self.assertEqual(doc.read_bytes(), b"not really a docx")

    def test_first_send_opens_the_new_conversation(self):
        app, store, window, controller = self._make(ask_fallback=lambda q, c: "ok")
        app.on_submit(ComposerRequest(thread_id=None, text="what is two plus two?"))
        thread = store.recent_threads()[0]
        self.assertEqual(window.opened, [thread.id])
        app.on_submit(ComposerRequest(thread_id=thread.id, text="and three?"))
        self.assertEqual(window.opened, [thread.id])
        self.assertIn((thread.id, False), window.refreshed)
        self.assertTrue(_wait_until(lambda: (thread.id, True) in window.refreshed))

    def test_add_file_cancelled_creates_nothing(self):
        app, store, window, controller = self._make()
        self._add_file(app, "")
        self.assertEqual(store.recent_threads(), [])

    def test_add_file_in_temporary_scope_is_off_record(self):
        app, store, window, controller = self._make(scope="temporary")
        doc = Path(self.root) / "Notes.xlsx"
        doc.write_bytes(b"x")
        self._add_file(app, str(doc))
        self.assertTrue(app._thread_id)
        self.assertTrue(store.get_thread(app._thread_id).off_record)
        self.assertEqual(store.search("Notes"), [])

    def test_routing_plain_question_is_ask(self):
        app, store, window, controller = self._make(task_enabled=lambda: True)
        app.on_submit(ComposerRequest(thread_id=None, text="what is the capital of France?"))
        thread = store.recent_threads()[0]
        kinds = [t.kind for t in store.turns(thread.id)]
        self.assertIn("ask", kinds)
        self.assertEqual(controller.started, [])

    def test_routing_makes_file_is_task(self):
        app, store, window, controller = self._make(task_enabled=lambda: True)
        app.on_submit(ComposerRequest(thread_id=None, text="make a powerpoint deck about cats"))
        thread = store.recent_threads()[0]
        self.assertEqual(len(controller.started), 1)
        self.assertEqual(store.turns(thread.id)[0].kind, "task")

    def test_followup_after_two_minutes_keeps_first_turn(self):
        app, store, window, controller = self._make(task_enabled=lambda: True)
        app.on_submit(ComposerRequest(thread_id=None, text="make a deck about the Q3 numbers"))
        thread = store.recent_threads()[0]
        first = store.turns(thread.id)[0]
        self._complete(controller)
        app._thread_id = thread.id
        app.on_submit(ComposerRequest(thread_id=thread.id, text="now make a spreadsheet too"))
        self.assertEqual(len(controller.started), 2)
        _goal, context = controller.started[1]
        self.assertIn(first.text, context)

    def test_two_threads_do_not_share_context(self):
        app, store, window, controller = self._make(task_enabled=lambda: True)
        app.on_submit(ComposerRequest(thread_id=None, text="make a deck about apples"))
        t1 = store.recent_threads()[0]
        self._complete(controller)
        app._thread_id = None
        app.on_submit(ComposerRequest(thread_id=None, text="make a deck about oranges"))
        t2 = [t for t in store.recent_threads() if t.id != t1.id][0]
        self._complete(controller)
        app._thread_id = t2.id
        app.on_submit(ComposerRequest(thread_id=t2.id, text="add a summary slide"))
        _goal, context = controller.started[-1]
        self.assertNotIn("apples", context)
        self.assertIn("oranges", context)

    def test_off_record_ask_persistent_false_and_not_in_db(self):
        hermes = FakeHermes()
        app, store, window, controller = self._make(
            hermes=hermes, scope="temporary")
        app.on_submit(ComposerRequest(thread_id=None, text="what is two plus two?"))
        self.assertTrue(_wait_until(lambda: len(hermes.asks) == 1))
        _scope, _prompt, persistent = hermes.asks[0]
        self.assertFalse(persistent)
        db = Path(self.root) / "workspace.db"
        conn = sqlite3.connect(str(db))
        try:
            rows = conn.execute("SELECT COUNT(*) FROM threads").fetchone()[0]
        finally:
            conn.close()
        self.assertEqual(rows, 0)

    def test_task_output_becomes_version_two_original_unchanged(self):
        app, store, window, controller = self._make(task_enabled=lambda: True)
        src = Path(self.root) / "deck.pptx"
        src.write_bytes(b"original-bytes")
        thread = store.create_thread("Deck", "personal")
        artifact, _v = store.add_artifact(thread.id, str(src))
        app._thread_id = thread.id
        app._artifact_id = artifact.id
        app.on_submit(ComposerRequest(thread_id=thread.id, text="restyle slide 1"))
        out = Path(self.root) / "deck-edited.pptx"
        out.write_bytes(b"edited-bytes")
        controller.observer({
            "event": "update", "state": "done", "title": "Done",
            "detail": "", "steps": [], "output_path": str(out),
        })
        versions = store.versions(artifact.id)
        self.assertEqual(len(versions), 2)
        self.assertEqual(versions[1].number, 2)
        self.assertEqual(src.read_bytes(), b"original-bytes")

    def test_stop_approve_resume_reach_controller(self):
        app, store, window, controller = self._make(task_enabled=lambda: True)
        app.on_submit(ComposerRequest(thread_id=None, text="make a deck about birds"))
        app._on_stop()
        self.assertEqual(controller.stopped, 1)
        app2, store2, window2, controller2 = self._make(task_enabled=lambda: True)
        app2.on_submit(ComposerRequest(thread_id=None, text="make a deck about fish"))
        app2._on_approve("", True)
        self.assertEqual(controller2.approved, [True])
        app2._on_continue()
        self.assertEqual(controller2.resumed, 1)

    def test_controller_created_once_and_reused(self):
        app, store, window, controller = self._make(task_enabled=lambda: True)
        app.on_submit(ComposerRequest(thread_id=None, text="make a deck about lakes"))
        self._complete(controller)
        app._thread_id = None
        app.on_submit(ComposerRequest(thread_id=None, text="make a deck about rivers"))
        self.assertEqual(app._factory_calls["n"], 1)
        self.assertEqual(len(controller.started), 2)

    def test_stop_while_consent_pending_denies_consent(self):
        app, store, window, controller = self._make(task_enabled=lambda: True)
        app.on_submit(ComposerRequest(thread_id=None, text="make a deck about hills"))
        controller.observer({"event": "consent", "goal": "make a deck about hills"})
        app._on_stop()
        self.assertEqual(controller.granted, [False])
        self.assertEqual(controller.stopped, 0)

    def test_close_closes_controller(self):
        app, store, window, controller = self._make(task_enabled=lambda: True)
        app.on_submit(ComposerRequest(thread_id=None, text="make a deck about clouds"))
        app.close()
        self.assertEqual(controller.closed, 1)

    def test_stop_keeps_thread_for_async_stopped_update(self):
        app, store, window, controller = self._make(task_enabled=lambda: True)
        app.on_submit(ComposerRequest(thread_id=None, text="make a deck about ponds"))
        thread = store.recent_threads()[0]
        app._on_stop()
        self.assertEqual(controller.stopped, 1)
        controller.observer({
            "event": "update", "state": "stopped", "title": "Stopped",
            "detail": "", "steps": [], "output_path": None,
        })
        assistant = [t for t in store.turns(thread.id) if t.role == "assistant"]
        self.assertEqual(len(assistant), 1)
        self.assertIsNotNone(assistant[0].task_id)

    def test_consent_denied_task_does_not_lock_busy(self):
        class DeniedController(FakeController):
            def available(self):
                return True

            def consent(self):
                return False

        denied = DeniedController()
        app, store, window, controller = self._make(
            task_enabled=lambda: True, controller=denied)
        app.on_submit(ComposerRequest(thread_id=None, text="make a deck about snow"))
        self.assertEqual(denied.started, [])
        self.assertIsNone(app._task_thread_id)
        self.assertTrue(any(k == "error" for k, _m in window.status))

    def test_failed_fallback_does_not_persist_error_text(self):
        app, store, window, controller = self._make(ask_fallback=lambda q, c: None)
        app.on_submit(ComposerRequest(thread_id=None, text="what is the moon made of?"))
        thread = store.recent_threads()[0]
        self.assertTrue(_wait_until(
            lambda: any(k == "error" for k, _m in window.status)))
        assistant = [t for t in store.turns(thread.id) if t.role == "assistant"]
        for turn in assistant:
            self.assertNotIn("couldn't answer", turn.text.lower())

    def test_hermes_keeps_two_scopes(self):
        hermes = FakeHermes()
        app, store, window, controller = self._make(hermes=hermes)
        for text in ("what is one?", "what is two?", "what is three?"):
            app._thread_id = None
            app.on_submit(ComposerRequest(thread_id=None, text=text))
        self.assertTrue(_wait_until(lambda: len(hermes.asks) == 3))
        self.assertLessEqual(len(hermes.reset), 1)

    def test_reset_scope_resends_context_on_return(self):
        hermes = FakeHermes()
        app, store, window, controller = self._make(hermes=hermes)
        ids = []
        for text in ("what is one?", "what is two?", "what is three?"):
            app._thread_id = None
            app.on_submit(ComposerRequest(thread_id=None, text=text))
            ids.append(app._thread_id)
            self.assertTrue(_wait_until(lambda n=len(ids): len(hermes.asks) == n))
        self.assertEqual(hermes.reset, ["ws-" + ids[0]])
        app.on_submit(ComposerRequest(thread_id=ids[0], text="and plus one?"))
        self.assertTrue(_wait_until(lambda: len(hermes.asks) == 4))
        scope, prompt, _persistent = hermes.asks[-1]
        self.assertEqual(scope, "ws-" + ids[0])
        self.assertIn("what is one?", prompt)

    def test_wants_voice_requires_foreground_or_listening(self):
        state = {"fg": True}
        app, store, window, controller = self._make(
            foreground_hwnd=lambda: state["fg"])
        window.visible = True
        self.assertTrue(app.wants_voice())
        state["fg"] = False
        self.assertFalse(app.wants_voice())
        app._listening = True
        self.assertTrue(app.wants_voice())

    def test_wants_voice_false_when_other_window_has_focus(self):
        app, store, window, controller = self._make(
            foreground_hwnd=lambda: False)
        window.visible = True
        self.assertFalse(app.wants_voice())

    def test_device_voice_is_posted_to_the_ui_thread(self):
        app, store, window, controller = self._make()
        queued = []
        app._post = queued.append
        app.device_level(0.5)
        app.device_words("hello")
        app.voice_text("what is the capital of France?")
        self.assertEqual(window.listening, [])
        self.assertEqual(len(queued), 3)
        while queued:
            queued.pop(0)()
        self.assertEqual(window.listening, [(0.5, None), (None, "hello")])
        thread = store.recent_threads()[0]
        user_turns = [t.text for t in store.turns(thread.id) if t.role == "user"]
        self.assertEqual(user_turns, ["what is the capital of France?"])

    def test_store_open_failure_shows_error_state(self):
        def boom():
            raise OSError("locked")

        app = WorkspaceApp(
            None, 1.0,
            post=lambda fn: fn(),
            store_factory=boom,
            previewer_factory=lambda: object(),
            task_controller_factory=lambda **kwargs: FakeController(),
            open_path=lambda p: None,
        )
        window = FakeWindow()
        compact = FakeCompact()
        app._build()
        app._window = window
        app._compact = compact
        app.show()
        self.assertTrue(window.visible)
        self.assertEqual(window.status, [("error", ERR_NO_STORE)])
        app.on_submit(ComposerRequest(thread_id=None, text="hello there"))
        self.assertEqual(window.streams, [])
        app.close()
        self.assertFalse(window.visible)

    def test_context_sent_is_bounded(self):
        app, store, window, controller = self._make()
        self.assertTrue(app._remember_context_sent("t0"))
        self.assertFalse(app._remember_context_sent("t0"))
        for i in range(1, MAX_CONTEXT_SENT + 10):
            app._remember_context_sent("t" + str(i))
        self.assertLessEqual(len(app._context_sent), MAX_CONTEXT_SENT)
        self.assertIn("t" + str(MAX_CONTEXT_SENT), app._context_sent)
        self.assertNotIn("t0", app._context_sent)

    def test_task_that_does_not_start_fails_fast(self):
        class IdleController(FakeController):
            def available(self):
                return True

            def consent(self):
                return True

            @property
            def active(self):
                return False

        idle = IdleController()
        app, store, window, controller = self._make(
            task_enabled=lambda: True, controller=idle)
        app.on_submit(ComposerRequest(thread_id=None, text="make a deck about fog"))
        thread = store.recent_threads()[0]
        self.assertIsNone(app._task_thread_id)
        assistant = [t for t in store.turns(thread.id) if t.role == "assistant"]
        self.assertTrue(assistant)
        self.assertIn("Couldn't start the task", assistant[-1].text)

    def test_stop_clears_busy_after_timeout(self):
        class AfterRoot:
            def __init__(self):
                self.calls = []

            def after(self, ms, fn):
                self.calls.append((ms, fn))

        class RunningController(FakeController):
            def available(self):
                return True

            def consent(self):
                return True

            @property
            def active(self):
                return True

        root = AfterRoot()
        running = RunningController()
        app, store, window, controller = self._make(
            task_enabled=lambda: True, controller=running)
        app._root = root
        app.on_submit(ComposerRequest(thread_id=None, text="make a deck about rain"))
        thread = store.recent_threads()[0]
        app._on_stop()
        self.assertTrue(root.calls)
        _ms, fn = root.calls[-1]
        self.assertEqual(_ms, 5000)
        fn()
        self.assertIsNone(app._task_thread_id)
        stopped = [t for t in store.turns(thread.id)
                   if t.role == "assistant" and t.text == "Stopped"]
        self.assertTrue(stopped)

    def test_finished_task_clears_record_and_hides_compact(self):
        app, store, window, controller = self._make(task_enabled=lambda: True)
        app.on_submit(ComposerRequest(thread_id=None, text="make a deck about ice"))
        self._complete(controller)
        self.assertIsNone(app._task_record)
        app._update_compact()
        self.assertEqual(app._compact.shown[-1], ("hide",))

    def test_second_task_refused_with_status(self):
        app, store, window, controller = self._make(task_enabled=lambda: True)
        app.on_submit(ComposerRequest(thread_id=None, text="make a deck about sun"))
        t1 = store.recent_threads()[0]
        app._thread_id = None
        app.on_submit(ComposerRequest(thread_id=None, text="make a deck about moon"))
        t2 = [t for t in store.recent_threads() if t.id != t1.id][0]
        app._thread_id = t2.id
        app.on_submit(ComposerRequest(thread_id=t2.id, text="make a deck about stars"))
        self.assertEqual(len(controller.started), 1)
        self.assertTrue(any(k == "error" and "finishing a task" in m for k, m in window.status))
        self.assertFalse(any(
            t.text == "make a deck about stars" for t in store.turns(t2.id)))

    def test_hermes_unavailable_falls_back(self):
        hermes = FakeHermes(fail=True)
        answers = []

        def fallback(question, context):
            answers.append(question)
            return "fallback answer"

        app, store, window, controller = self._make(
            hermes=hermes, ask_fallback=fallback)
        app.on_submit(ComposerRequest(thread_id=None, text="what is the weather?"))
        self.assertTrue(_wait_until(lambda: bool(answers)))
        thread = store.recent_threads()[0]
        self.assertTrue(_wait_until(
            lambda: any(t.text == "fallback answer" for t in store.turns(thread.id))))

    def test_mic_text_submits_voice_turn_with_unit(self):
        listener = FakeListener()
        app, store, window, controller = self._make(
            listener_factory=lambda: listener, task_enabled=lambda: True)
        app.on_submit(ComposerRequest(thread_id=None, text="make a deck about trees"))
        thread = store.recent_threads()[0]
        self._complete(controller)
        app._thread_id = thread.id
        app._on_mic(thread.id, None, "slide:2")
        listener._on_text("add a chart")
        turns = store.turns(thread.id)
        voice = [t for t in turns if t.input == "voice"]
        self.assertTrue(voice)
        self.assertEqual(voice[-1].target_unit, "slide:2")


if __name__ == "__main__":
    unittest.main()
