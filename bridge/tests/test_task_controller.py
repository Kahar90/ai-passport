import time
import unittest
from unittest import mock

from bridge import task_controller as tc
from bridge.task_session import TaskOutput, TaskUpdate


class FakePanel:
    def __init__(self):
        self.calls = []
        self.shows = []
        self.updates = []
        self.hides = 0
        self.on_allow = None
        self.on_deny = None
        self.on_stop = None
        self.on_close = None
        self.on_continue = None
        self.on_open = None
        self.origins = []

    def show(self, view, work_area, origin=None):
        self.origins.append(origin)
        self.calls.append(("show", view))
        self.shows.append(view)

    def update(self, view):
        self.calls.append(("update", view))
        self.updates.append(view)

    def hide(self):
        self.calls.append(("hide",))
        self.hides += 1


class FakeRunner:
    def __init__(self, goal, **kwargs):
        self.goal = goal
        self.background = kwargs.get("background")
        self.on_update = kwargs.get("on_update")
        self.started = 0
        self.stop_calls = 0
        self.approvals = []
        self.actions = []

    def start(self):
        self.started += 1

    def stop(self):
        self.stop_calls += 1
        self.actions.append(("stop",))

    def approve(self, allowed):
        self.approvals.append(allowed)
        self.actions.append(("approve", allowed))

    accepts_notes = True

    def add_note(self, text):
        self.actions.append(("note", text))
        return self.accepts_notes

    def resume(self):
        self.actions.append(("resume",))


class ControllerHarness:
    def __init__(self, consent=None):
        self.consent = consent
        self.saved = []
        self.events = []
        self.panel = FakePanel()
        self.runners = []
        self.load_error = None
        self.save_error = None
        self.panel_inputs = []
        self.opened = []

    def load_consent(self):
        if self.load_error is not None:
            raise self.load_error
        return self.consent

    def save_consent(self, value):
        if self.save_error is not None:
            raise self.save_error
        self.consent = value
        self.saved.append(value)

    def panel_factory(self, root, scale):
        self.panel_inputs.append((root, scale))
        return self.panel

    def runner_factory(self, goal, **kwargs):
        runner = FakeRunner(goal, **kwargs)
        self.runners.append(runner)
        return runner

    def event(self, name, number):
        self.events.append((name, number))

    def build(self, root=None, scale=1.0, runtime="runtime", origin=None):
        return tc.TaskController(
            root,
            scale,
            post=lambda work: work(),
            load_consent=self.load_consent,
            save_consent=self.save_consent,
            on_event=self.event,
            panel_factory=self.panel_factory,
            runner_factory=self.runner_factory,
            find_runtime=lambda: runtime,
            origin=origin,
            opener=lambda output: self.opened.append(output) or True,
        )


class TaskControllerAvailabilityTests(unittest.TestCase):
    def test_available_and_enabled_require_the_runtime(self):
        harness = ControllerHarness(consent=True)
        self.assertTrue(harness.build().available())
        self.assertTrue(harness.build().enabled())
        self.assertFalse(harness.build(runtime=None).available())
        self.assertFalse(harness.build(runtime=None).enabled())

    def test_consent_rejects_non_boolean_and_load_errors(self):
        harness = ControllerHarness(consent="yes")
        controller = harness.build()
        self.assertIsNone(controller.consent())
        self.assertTrue(controller.enabled())
        harness.load_error = OSError("broken")
        self.assertIsNone(controller.consent())
        self.assertTrue(controller.enabled())

    def test_consent_false_disables_and_blocks_start(self):
        harness = ControllerHarness(consent=False)
        controller = harness.build()
        self.assertFalse(controller.enabled())
        controller.start("Open Notepad", False)
        self.assertEqual(harness.runners, [])
        self.assertEqual(harness.panel.calls, [])
        self.assertFalse(controller.active)


class TaskControllerConsentTests(unittest.TestCase):
    def test_first_use_allow_persists_and_runs(self):
        harness = ControllerHarness(consent=None)
        controller = harness.build()
        controller.start("Open Notepad and write a list", False)
        self.assertEqual(len(harness.panel.shows), 1)
        consent_view = harness.panel.shows[0]
        self.assertEqual(consent_view.state, "consent")
        self.assertEqual(consent_view.goal, "Open Notepad and write a list")
        self.assertEqual(consent_view.title, "Let Passport use your computer?")
        self.assertEqual(harness.runners, [])
        self.assertFalse(controller.active)
        harness.panel.on_allow()
        self.assertEqual(harness.saved, [True])
        self.assertEqual(len(harness.runners), 1)
        runner = harness.runners[0]
        self.assertEqual(runner.started, 1)
        self.assertEqual(runner.goal, "Open Notepad and write a list")
        last = harness.panel.calls[-1][1]
        self.assertEqual(last.state, "working")
        self.assertEqual(last.title, "Getting started")
        self.assertEqual(last.goal, "Open Notepad and write a list")
        self.assertEqual(harness.panel_inputs, [(None, 1.0)])
        self.assertTrue(controller.active)

    def test_first_use_not_now_persists_and_hides(self):
        harness = ControllerHarness(consent=None)
        controller = harness.build()
        controller.start("Open Notepad", False)
        harness.panel.on_deny()
        self.assertEqual(harness.saved, [False])
        self.assertEqual(harness.panel.hides, 1)
        self.assertEqual(harness.runners, [])
        self.assertFalse(controller.enabled())
        controller.start("Open Notepad again", False)
        self.assertEqual(harness.runners, [])
        self.assertEqual(len(harness.panel.shows), 1)

    def test_consent_remembered_runs_without_prompt(self):
        harness = ControllerHarness(consent=True)
        controller = harness.build()
        controller.start("Open Notepad", False)
        self.assertEqual(harness.saved, [])
        self.assertEqual(len(harness.runners), 1)
        self.assertEqual(harness.runners[0].started, 1)
        self.assertEqual(harness.panel.shows[0].state, "working")
        self.assertTrue(controller.active)

    def test_consent_save_error_still_runs_on_allow(self):
        harness = ControllerHarness(consent=None)
        harness.save_error = OSError("read only")
        controller = harness.build()
        controller.start("Open Notepad", False)
        harness.panel.on_allow()
        self.assertEqual(harness.saved, [])
        self.assertEqual(len(harness.runners), 1)


class TaskControllerRunTests(unittest.TestCase):
    def test_the_listening_wave_reaches_only_the_first_card(self):
        harness = ControllerHarness(consent=True)
        wave = object()
        controller = harness.build(origin=lambda: wave)
        controller.start("Open Notepad", False)
        harness.runners[0].on_update(TaskUpdate("working", "Typing", ()))
        self.assertEqual(harness.panel.origins, [wave])

    def test_a_broken_wave_still_shows_the_card(self):
        harness = ControllerHarness(consent=True)
        controller = harness.build(origin=lambda: 1 / 0)
        controller.start("Open Notepad", False)
        self.assertEqual(harness.panel.origins, [None])

    def test_prepare_never_raises(self):
        harness = ControllerHarness(consent=True)
        harness.build().prepare()
        harness.panel_factory = lambda root, scale: 1 / 0
        harness.build().prepare()

    def test_updates_map_to_panel_and_spoken_goal(self):
        harness = ControllerHarness(consent=True)
        controller = harness.build()
        controller.start("open Notepad", True)
        runner = harness.runners[0]
        steps = (("Opening Notepad", True), ("Typing", False))
        runner.on_update(TaskUpdate("working", "Opening Notepad", steps))
        view = harness.panel.calls[-1][1]
        self.assertEqual(view.state, "working")
        self.assertEqual(view.goal, "open Notepad")
        self.assertEqual(view.title, "Opening Notepad")
        self.assertEqual(view.steps, steps)
        self.assertTrue(view.background)
        runner.on_update(
            TaskUpdate(
                "confirm",
                "Click “Send”?",
                steps,
                "This action may send something. Confirm first.",
            )
        )
        view = harness.panel.calls[-1][1]
        self.assertEqual(view.state, "confirm")
        self.assertEqual(view.title, "Click “Send”?")
        self.assertEqual(view.detail, "This action may send something. Confirm first.")
        self.assertEqual(view.goal, "open Notepad")

    def test_stop_in_working_state_stops_runner(self):
        harness = ControllerHarness(consent=True)
        controller = harness.build()
        controller.start("Open Notepad", False)
        runner = harness.runners[0]
        runner.on_update(TaskUpdate("working", "Opening Notepad", ()))
        harness.panel.on_stop()
        self.assertEqual(runner.stop_calls, 1)
        self.assertFalse(controller.active)
        controller.stop()
        self.assertEqual(runner.stop_calls, 1)

    def test_confirm_allow_and_stop_actions(self):
        harness = ControllerHarness(consent=True)
        controller = harness.build()
        controller.start("Send an email", False)
        runner = harness.runners[0]
        runner.on_update(TaskUpdate("confirm", "Click “Send”?", ()))
        harness.panel.on_allow()
        self.assertEqual(runner.approvals, [True])
        self.assertEqual(runner.stop_calls, 0)
        harness.panel.on_stop()
        self.assertEqual(runner.approvals, [True, False])
        self.assertEqual(runner.stop_calls, 1)
        self.assertEqual(runner.actions, [("approve", True), ("approve", False), ("stop",)])
        self.assertFalse(controller.active)

    def test_confirm_stop_approves_deny_before_stopping(self):
        harness = ControllerHarness(consent=True)
        controller = harness.build()
        controller.start("Send an email", False)
        runner = harness.runners[0]
        runner.on_update(TaskUpdate("confirm", "Click “Send”?", ()))
        harness.panel.on_stop()
        self.assertEqual(runner.actions, [("approve", False), ("stop",)])
        self.assertFalse(controller.active)

    def test_restart_while_active_stops_and_adds_context(self):
        harness = ControllerHarness(consent=True)
        controller = harness.build()
        controller.start("open Notepad", False)
        first = harness.runners[0]
        controller.start("write a shopping list", False)
        self.assertEqual(first.stop_calls, 1)
        self.assertEqual(len(harness.runners), 2)
        second = harness.runners[1]
        self.assertEqual(
            second.goal,
            "write a shopping list\n\nEarlier request, for context: open Notepad",
        )
        self.assertEqual(harness.panel.calls[-1][1].goal, "write a shopping list")
        self.assertTrue(controller.active)

    def test_restart_after_two_minutes_has_no_context(self):
        harness = ControllerHarness(consent=True)
        controller = harness.build()
        with mock.patch.object(
            tc.time, "monotonic", side_effect=[1000.0, 1121.0, 1121.0]
        ):
            controller.start("open Notepad", False)
            controller.start("write a shopping list", False)
        second = harness.runners[1]
        self.assertEqual(second.goal, "write a shopping list")

    def test_failed_start_does_not_seed_context(self):
        class FailingStartRunner(FakeRunner):
            def start(self):
                raise RuntimeError("cannot start")

        for kind in ("create", "start"):
            with self.subTest(kind=kind):
                harness = ControllerHarness(consent=True)
                attempts = []

                def factory(goal, **kwargs):
                    attempts.append(goal)
                    if len(attempts) == 1:
                        if kind == "create":
                            raise RuntimeError("boom")
                        return FailingStartRunner(goal, **kwargs)
                    return FakeRunner(goal, **kwargs)

                controller = tc.TaskController(
                    None,
                    1.0,
                    post=lambda work: work(),
                    load_consent=harness.load_consent,
                    save_consent=harness.save_consent,
                    on_event=harness.event,
                    panel_factory=harness.panel_factory,
                    runner_factory=factory,
                    find_runtime=lambda: "runtime",
                )
                controller.start("open Notepad", False)
                controller.start("write a shopping list", False)
                self.assertEqual(attempts[1], "write a shopping list")
                self.assertIn(("task_failed", 0), harness.events)

    def test_events_carry_only_names_and_counts(self):
        harness = ControllerHarness(consent=True)
        controller = harness.build()
        controller.start("Secret goal text", True)
        runner = harness.runners[0]
        runner.on_update(
            TaskUpdate(
                "confirm",
                "Secret title text",
                (("Secret step", True), ("Other", False)),
                "Secret detail text",
            )
        )
        runner.on_update(
            TaskUpdate(
                "done",
                "Secret done text",
                (("Secret step", True), ("Other", True)),
                "Secret done detail",
            )
        )
        controller.start("Another secret", False)
        second = harness.runners[1]
        second.on_update(
            TaskUpdate(
                "stopped",
                "Secret stopped text",
                (("One", True), ("Pending", False)),
            )
        )
        self.assertEqual(
            harness.events,
            [
                ("task_started", 1),
                ("task_confirm", 1),
                ("task_done", 2),
                ("task_started", 0),
                ("task_stopped", 1),
            ],
        )
        for entry in harness.events:
            self.assertEqual(len(entry), 2)
            self.assertIsInstance(entry[0], str)
            self.assertIsInstance(entry[1], int)
            self.assertNotIn("Secret", entry[0])
            self.assertNotIn("Secret", str(entry[1]))

    def test_the_log_gets_how_much_a_task_did(self):
        harness = ControllerHarness(consent=True)
        harness.build().start("Open Notepad", False)
        harness.runners[0].on_update(
            TaskUpdate("done", "Secret", (("One", True),), "Secret", calls=12, launches=2)
        )
        self.assertEqual(
            harness.events[1:],
            [("task_seconds", 0), ("task_calls", 12), ("task_launches", 2), ("task_done", 1)],
        )

    def test_failed_update_emits_task_failed_and_clears_active(self):
        harness = ControllerHarness(consent=True)
        controller = harness.build()
        controller.start("Open Notepad", False)
        runner = harness.runners[0]
        runner.on_update(TaskUpdate("failed", "Couldn't control the computer", (("One", True),)))
        self.assertEqual(harness.events[-1], ("task_failed", 1))
        self.assertFalse(controller.active)
        self.assertEqual(harness.panel.calls[-1][1].state, "failed")

    def test_close_hides_and_next_task_shows_again(self):
        harness = ControllerHarness(consent=True)
        controller = harness.build()
        controller.start("Open Notepad", False)
        harness.panel.on_close()
        self.assertEqual(harness.panel.hides, 1)
        controller.start("Write a list", False)
        self.assertEqual(len(harness.panel.shows), 2)
        self.assertEqual(harness.runners[0].stop_calls, 1)

    def test_invalid_goal_is_ignored(self):
        harness = ControllerHarness(consent=True)
        controller = harness.build()
        controller.start("", False)
        controller.start("   ", False)
        controller.start(None, False)
        self.assertEqual(harness.runners, [])
        self.assertEqual(harness.panel.calls, [])

    def test_runner_factory_failure_shows_failed(self):
        harness = ControllerHarness(consent=True)
        controller = tc.TaskController(
            None,
            1.0,
            post=lambda work: work(),
            load_consent=harness.load_consent,
            save_consent=harness.save_consent,
            on_event=harness.event,
            panel_factory=harness.panel_factory,
            runner_factory=mock.Mock(side_effect=RuntimeError("boom")),
            find_runtime=lambda: "runtime",
        )
        controller.start("Open Notepad", False)
        self.assertEqual(harness.events, [("task_failed", 0)])
        self.assertEqual(harness.panel.calls[-1][1].state, "failed")
        self.assertFalse(controller.active)

    def test_default_runner_is_deepseek_harness(self):
        harness = ControllerHarness(consent=True)
        controller = tc.TaskController(
            None,
            1.0,
            post=lambda work: work(),
            load_consent=harness.load_consent,
            save_consent=harness.save_consent,
        )
        self.assertIs(controller._runner_factory, tc.DshTaskRunner)


class TaskControllerConversationTests(unittest.TestCase):
    def test_a_note_goes_to_the_running_task(self):
        harness = ControllerHarness(consent=True)
        controller = harness.build()
        controller.start("compare OpenAI and Claude", False)
        controller.add_note("compare with Mistral instead")
        self.assertEqual(len(harness.runners), 1)
        self.assertEqual(harness.runners[0].actions, [("note", "compare with Mistral instead")])
        self.assertIn(("task_note", 0), harness.events)

    def test_a_note_after_the_task_ended_starts_a_follow_up(self):
        harness = ControllerHarness(consent=True)
        controller = harness.build()
        controller.start("compare OpenAI and Claude", False)
        first = harness.runners[0]
        first.accepts_notes = False
        controller.add_note("now Mistral too")
        self.assertEqual(len(harness.runners), 2)
        self.assertEqual(
            harness.runners[1].goal,
            "now Mistral too\n\nEarlier request, for context: compare OpenAI and Claude",
        )

    def test_a_finished_card_takes_notes_with_its_result_as_context(self):
        harness = ControllerHarness(consent=True)
        controller = harness.build()
        controller.start("look up the weather in Jakarta", False)
        harness.runners[0].on_update(TaskUpdate("done", "Jakarta is 31 °C and sunny.", ()))
        self.assertFalse(controller.active)
        self.assertTrue(controller.takes_notes())
        controller.add_note("now do the same for Surabaya")
        self.assertEqual(
            harness.runners[1].goal,
            "now do the same for Surabaya\n\nEarlier request, for context: look up the weather "
            "in Jakarta\nIt ended with: Jakarta is 31 °C and sunny.",
        )

    def test_moving_on_puts_a_finished_card_away(self):
        harness = ControllerHarness(consent=True)
        controller = harness.build()
        controller.start("look up the weather in Tokyo", False)
        harness.runners[0].on_update(TaskUpdate("done", "Sunny.", ()))
        self.assertTrue(controller.takes_notes())
        controller.put_away_result()
        self.assertFalse(controller.takes_notes())

    def test_moving_on_leaves_a_running_task_alone(self):
        harness = ControllerHarness(consent=True)
        controller = harness.build()
        controller.start("look up the weather in Tokyo", False)
        controller.put_away_result()
        self.assertTrue(controller.takes_notes())

    def test_a_closed_or_old_card_takes_no_notes(self):
        harness = ControllerHarness(consent=True)
        controller = harness.build()
        controller.start("look up the weather in Jakarta", False)
        harness.runners[0].on_update(TaskUpdate("done", "Sunny.", ()))
        with mock.patch.object(tc.time, "monotonic", return_value=time.monotonic() + 121):
            self.assertFalse(controller.takes_notes())
        harness.panel.on_close()
        self.assertFalse(controller.takes_notes())

    def test_a_note_with_no_task_starts_one(self):
        harness = ControllerHarness(consent=True)
        controller = harness.build()
        controller.add_note("open Notepad")
        self.assertEqual([runner.goal for runner in harness.runners], ["open Notepad"])

    def test_waiting_shows_the_question_and_continue_resumes(self):
        harness = ControllerHarness(consent=True)
        controller = harness.build()
        controller.start("open chatgpt.com", True)
        runner = harness.runners[0]
        runner.on_update(TaskUpdate("waiting", "Accept the ICPM notice, then continue.", ()))
        shown = harness.panel.calls[-1][1]
        self.assertEqual((shown.state, shown.title), ("waiting", "Accept the ICPM notice, then continue."))
        self.assertIn(("task_waiting", 0), harness.events)
        harness.panel.on_continue()
        self.assertEqual(runner.actions, [("resume",)])
        self.assertTrue(controller.active)
        runner.on_update(TaskUpdate("working", "Opening chatgpt.com", ()))
        runner.on_update(TaskUpdate("working", "Typing the question", ()))
        self.assertEqual(harness.events.count(("task_resumed", 0)), 1)

    def test_stop_while_waiting_stops(self):
        harness = ControllerHarness(consent=True)
        controller = harness.build()
        controller.start("open chatgpt.com", False)
        runner = harness.runners[0]
        runner.on_update(TaskUpdate("waiting", "Sign in, then continue.", ()))
        harness.panel.on_stop()
        self.assertEqual(runner.stop_calls, 1)
        self.assertFalse(controller.active)


class TaskControllerOutputTests(unittest.TestCase):
    def test_the_finished_card_offers_what_the_task_made_and_opens_it(self):
        harness = ControllerHarness(consent=True)
        controller = harness.build()
        controller.start("write a report in Word", False)
        output = TaskOutput("file", "C:\\Users\\me\\report.docx", "Open report.docx")
        harness.runners[0].on_update(TaskUpdate("done", "Report saved.", (), "", 9, 1, output))
        shown = harness.panel.calls[-1][1]
        self.assertEqual(shown.open_label, "Open report.docx")
        harness.panel.on_open()
        self.assertEqual(harness.opened, [output])
        self.assertEqual(harness.panel.calls[-1], ("hide",))
        self.assertIn(("task_opened", 0), harness.events)

    def test_a_card_without_output_has_no_open_button(self):
        harness = ControllerHarness(consent=True)
        controller = harness.build()
        controller.start("open Notepad", False)
        harness.runners[0].on_update(TaskUpdate("done", "Done.", ()))
        self.assertEqual(harness.panel.calls[-1][1].open_label, "")
        harness.panel.on_open()
        self.assertEqual(harness.opened, [])


class TaskControllerContinuityTests(unittest.TestCase):
    def _controller(self, harness, now=None):
        kwargs = {}
        if now is not None:
            kwargs["now"] = now
        return tc.TaskController(
            None,
            1.0,
            post=lambda work: work(),
            load_consent=harness.load_consent,
            save_consent=harness.save_consent,
            on_event=harness.event,
            panel_factory=harness.panel_factory,
            runner_factory=harness.runner_factory,
            find_runtime=lambda: "runtime",
            **kwargs,
        )

    def test_single_prior_turn_without_result_is_exact(self):
        harness = ControllerHarness(consent=True)
        controller = self._controller(harness)
        controller.start("open Notepad", False)
        controller.start("write a shopping list", False)
        self.assertEqual(
            harness.runners[1].goal,
            "write a shopping list\n\nEarlier request, for context: open Notepad",
        )

    def test_single_prior_turn_with_result_is_exact(self):
        harness = ControllerHarness(consent=True)
        controller = self._controller(harness)
        controller.start("look up the weather in Jakarta", False)
        harness.runners[0].on_update(
            TaskUpdate("done", "Jakarta is 31 °C and sunny.", ())
        )
        controller.add_note("now do the same for Surabaya")
        self.assertEqual(
            harness.runners[1].goal,
            "now do the same for Surabaya\n\nEarlier request, for context: look up the "
            "weather in Jakarta\nIt ended with: Jakarta is 31 °C and sunny.",
        )

    def test_bare_done_result_is_skipped(self):
        harness = ControllerHarness(consent=True)
        controller = self._controller(harness)
        controller.start("open Notepad", False)
        harness.runners[0].on_update(TaskUpdate("done", "Done", ()))
        controller.add_note("now type a list")
        self.assertEqual(
            harness.runners[1].goal,
            "now type a list\n\nEarlier request, for context: open Notepad",
        )

    def test_two_prior_turns_keep_root_goal_and_recent_goal(self):
        harness = ControllerHarness(consent=True)
        controller = self._controller(harness)
        controller.start("Find two used HEAD Speed Pro rackets under 2 million.", False)
        harness.runners[0].on_update(
            TaskUpdate("partial", "Couldn't confirm the task finished", ())
        )
        controller.add_note("Okay. Put your findings in Notepad.")
        harness.runners[1].on_update(TaskUpdate("done", "Done", ()))
        controller.add_note("Put it in Notepad. You didn't do it.")
        goal = harness.runners[2].goal
        self.assertIn("HEAD Speed Pro", goal)
        self.assertIn("Okay. Put your findings in Notepad.", goal)
        self.assertNotIn("It ended with: Done", goal)

    def test_target_output_identity_is_carried_into_followup(self):
        harness = ControllerHarness(consent=True)
        controller = self._controller(harness)
        controller.start("Put tennis and dinner in a new Notepad tab.", False)
        harness.runners[0].on_update(
            TaskUpdate(
                "done",
                "Put both events in Notepad.",
                (),
                output=TaskOutput("file", r"C:\Users\Demo\Documents\schedule.txt", "Open file"),
            )
        )
        controller.add_note("Move dinner 45 minutes earlier in the same note.")
        self.assertIn(r"C:\Users\Demo\Documents\schedule.txt", harness.runners[1].goal)
        self.assertIn("Target output:", harness.runners[1].goal)

    def test_root_turn_target_is_kept_across_two_followups(self):
        harness = ControllerHarness(consent=True)
        controller = self._controller(harness)
        controller.start("Put tennis and dinner in a new Notepad tab.", False)
        harness.runners[0].on_update(
            TaskUpdate(
                "done",
                "Put both events in Notepad.",
                (),
                output=TaskOutput("file", r"C:\Users\Demo\Documents\schedule.txt", "Open file"),
            )
        )
        controller.add_note("Move dinner 45 minutes earlier in the same note.")
        harness.runners[1].on_update(TaskUpdate("done", "Done", ()))
        controller.add_note("Also add lunch to the same note.")
        self.assertIn(r"C:\Users\Demo\Documents\schedule.txt", harness.runners[2].goal)

    def test_explicit_stop_isolates_next_task(self):
        harness = ControllerHarness(consent=True)
        controller = self._controller(harness)
        controller.start("Write a detailed ten-item packing list.", False)
        harness.panel.on_stop()
        controller.start("Open Calculator.", False)
        self.assertEqual(harness.runners[1].goal, "Open Calculator.")

    def test_restart_while_active_still_adds_context(self):
        harness = ControllerHarness(consent=True)
        controller = self._controller(harness)
        controller.start("open Notepad", False)
        controller.start("write a shopping list", False)
        self.assertEqual(
            harness.runners[1].goal,
            "write a shopping list\n\nEarlier request, for context: open Notepad",
        )

    def test_relative_date_goal_gets_local_anchor(self):
        import datetime

        harness = ControllerHarness(consent=True)
        controller = self._controller(
            harness, now=lambda: datetime.datetime(2026, 12, 19, 17, 8, 34)
        )
        controller.start("Find me one game for tomorrow, 8 p.m. to 10 p.m.", False)
        goal = harness.runners[0].goal
        self.assertIn("2026", goal)
        self.assertIn("December 20, 2026", goal)
        self.assertIn("Sunday", goal)

    def test_goal_with_year_is_not_anchored(self):
        import datetime

        harness = ControllerHarness(consent=True)
        controller = self._controller(
            harness, now=lambda: datetime.datetime(2026, 12, 19, 17, 8, 34)
        )
        controller.start("Book a court tomorrow 2027", False)
        self.assertEqual(harness.runners[0].goal, "Book a court tomorrow 2027")

    def test_goal_without_relative_date_is_not_anchored(self):
        import datetime

        harness = ControllerHarness(consent=True)
        controller = self._controller(
            harness, now=lambda: datetime.datetime(2026, 12, 19, 17, 8, 34)
        )
        controller.start("Open Calculator.", False)
        self.assertEqual(harness.runners[0].goal, "Open Calculator.")

    def test_broken_now_clock_does_not_anchor_or_raise(self):
        harness = ControllerHarness(consent=True)
        controller = self._controller(harness, now=lambda: 1 / 0)
        controller.start("Find me a game tomorrow.", False)
        self.assertEqual(harness.runners[0].goal, "Find me a game tomorrow.")

    def test_prior_context_year_does_not_suppress_anchor(self):
        import datetime

        harness = ControllerHarness(consent=True)
        controller = self._controller(
            harness, now=lambda: datetime.datetime(2026, 12, 19, 17, 8, 34)
        )
        controller.start("Find a venue for 1500 rupees.", False)
        harness.runners[0].on_update(TaskUpdate("done", "Found one.", ()))
        controller.add_note("Book it for tomorrow.")
        goal = harness.runners[1].goal
        self.assertIn("December 20, 2026", goal)
        self.assertIn("Sunday", goal)

    def test_prior_context_today_does_not_anchor_plain_goal(self):
        import datetime

        harness = ControllerHarness(consent=True)
        controller = self._controller(
            harness, now=lambda: datetime.datetime(2026, 12, 19, 17, 8, 34)
        )
        controller.start("Check the schedule for today.", False)
        harness.runners[0].on_update(TaskUpdate("done", "Checked.", ()))
        controller.add_note("Open Calculator.")
        goal = harness.runners[1].goal
        self.assertNotIn("Local date:", goal)

    def test_failed_start_does_not_seed_turn_history(self):
        harness = ControllerHarness(consent=True)
        attempts = []

        def factory(goal, **kwargs):
            attempts.append(goal)
            if len(attempts) == 1:
                raise RuntimeError("boom")
            return FakeRunner(goal, **kwargs)

        controller = tc.TaskController(
            None,
            1.0,
            post=lambda work: work(),
            load_consent=harness.load_consent,
            save_consent=harness.save_consent,
            on_event=harness.event,
            panel_factory=harness.panel_factory,
            runner_factory=factory,
            find_runtime=lambda: "runtime",
        )
        controller.start("open Notepad", False)
        controller.start("write a shopping list", False)
        self.assertEqual(attempts[1], "write a shopping list")

    def test_turn_history_is_bounded(self):
        harness = ControllerHarness(consent=True)
        controller = self._controller(harness)
        for index in range(tc.MAX_TURN_HISTORY + 5):
            controller.start(f"task number {index}", False)
        self.assertLessEqual(len(controller._turns), tc.MAX_TURN_HISTORY)


class TaskControllerWarmHostTests(unittest.TestCase):
    def test_default_runner_owns_a_warm_host(self):
        controller = tc.TaskController(
            None,
            1.0,
            post=lambda work: work(),
            load_consent=lambda: True,
            save_consent=lambda value: None,
        )
        self.assertIsInstance(controller._warm_host, tc.DshWarmHost)
        self.assertTrue(controller._uses_default_runner)

    def test_custom_runner_factory_gets_no_warm_host(self):
        harness = ControllerHarness(consent=True)
        controller = harness.build()
        self.assertIsNone(controller._warm_host)
        self.assertFalse(controller._uses_default_runner)
        controller.start("Open Notepad", False)
        self.assertEqual(len(harness.runners), 1)
        self.assertNotIn("host", harness.runners[0].__dict__.get("kwargs", {}))

    def test_default_runner_receives_the_warm_host(self):
        captured = {}

        def factory(goal, **kwargs):
            captured.update(kwargs)
            return FakeRunner(goal, **kwargs)

        controller = tc.TaskController(
            None,
            1.0,
            post=lambda work: work(),
            load_consent=lambda: True,
            save_consent=lambda value: None,
            panel_factory=lambda root, scale: None,
            runner_factory=factory,
            find_runtime=lambda: "runtime",
        )
        controller._uses_default_runner = True
        controller._warm_host = tc.DshWarmHost()
        controller.start("Open Notepad", False)
        self.assertIs(captured.get("host"), controller._warm_host)

    def test_explicit_stop_closes_the_warm_host(self):
        controller = tc.TaskController(
            None,
            1.0,
            post=lambda work: work(),
            load_consent=lambda: True,
            save_consent=lambda value: None,
            panel_factory=lambda root, scale: None,
            runner_factory=FakeRunner,
            find_runtime=lambda: "runtime",
        )
        host = mock.Mock()
        controller._warm_host = host
        controller.start("Open Notepad", False)
        controller.stop()
        host.close.assert_called_once()

    def test_teardown_closes_the_warm_host(self):
        controller = tc.TaskController(
            None,
            1.0,
            post=lambda work: work(),
            load_consent=lambda: True,
            save_consent=lambda value: None,
            panel_factory=lambda root, scale: None,
            runner_factory=FakeRunner,
            find_runtime=lambda: "runtime",
        )
        host = mock.Mock()
        controller._warm_host = host
        controller.close()
        host.close.assert_called_once()

    def test_internal_restart_does_not_close_the_warm_host(self):
        controller = tc.TaskController(
            None,
            1.0,
            post=lambda work: work(),
            load_consent=lambda: True,
            save_consent=lambda value: None,
            panel_factory=lambda root, scale: None,
            runner_factory=FakeRunner,
            find_runtime=lambda: "runtime",
        )
        host = mock.Mock()
        controller._warm_host = host
        controller.start("Open Notepad", False)
        controller.start("Open Calculator", False)
        host.close.assert_not_called()


class TaskControllerObserverTests(unittest.TestCase):
    def _build(self, harness, **kwargs):
        return tc.TaskController(
            None,
            1.0,
            post=lambda work: work(),
            load_consent=harness.load_consent,
            save_consent=harness.save_consent,
            on_event=harness.event,
            panel_factory=harness.panel_factory,
            runner_factory=harness.runner_factory,
            find_runtime=lambda: "runtime",
            **kwargs,
        )

    def test_started_event_carries_goal_and_run_id(self):
        harness = ControllerHarness(consent=True)
        seen = []
        controller = self._build(harness, observer=seen.append)
        controller.start("Open Notepad", False)
        started = [e for e in seen if e.get("event") == "started"]
        self.assertEqual(len(started), 1)
        self.assertEqual(started[0]["goal"], "Open Notepad")
        self.assertIsInstance(started[0]["run_id"], str)
        int(started[0]["run_id"], 16)

    def test_update_event_fields(self):
        harness = ControllerHarness(consent=True)
        seen = []
        controller = self._build(harness, observer=seen.append)
        controller.start("Open Notepad", False)
        runner = harness.runners[0]
        run_id = [e for e in seen if e.get("event") == "started"][0]["run_id"]
        runner.on_update(
            TaskUpdate("working", "Typing", (("Open", True), ("Type", False)))
        )
        updates = [e for e in seen if e.get("event") == "update"]
        self.assertEqual(len(updates), 1)
        upd = updates[0]
        self.assertEqual(upd["run_id"], run_id)
        self.assertEqual(upd["state"], "working")
        self.assertEqual(upd["title"], "Typing")
        self.assertEqual(upd["steps"], [("Open", True), ("Type", False)])
        self.assertIsNone(upd["output_path"])

    def test_update_event_output_path_for_file(self):
        harness = ControllerHarness(consent=True)
        seen = []
        controller = self._build(harness, observer=seen.append)
        controller.start("Write a report", False)
        output = TaskOutput("file", r"C:\Users\me\report.docx", "Open report.docx")
        harness.runners[0].on_update(TaskUpdate("done", "Saved", (), "", 0, 0, output))
        updates = [e for e in seen if e.get("event") == "update"]
        self.assertEqual(updates[-1]["output_path"], r"C:\Users\me\report.docx")

    def test_observer_errors_do_not_break_run(self):
        harness = ControllerHarness(consent=True)

        def boom(payload):
            raise RuntimeError("observer broke")

        controller = self._build(harness, observer=boom)
        controller.start("Open Notepad", False)
        self.assertEqual(len(harness.runners), 1)
        self.assertTrue(controller.active)

    def test_context_override_skips_composition(self):
        harness = ControllerHarness(consent=True)
        controller = self._build(harness)
        controller.start("open Notepad", False)
        controller.start("write a list", False, context="custom context text")
        self.assertEqual(harness.runners[1].goal, "custom context text")

    def test_context_override_is_not_a_resume(self):
        harness = ControllerHarness(consent=True)
        captured = {}

        def factory(goal, **kwargs):
            captured.update(kwargs)
            return FakeRunner(goal, **kwargs)

        controller = tc.TaskController(
            None,
            1.0,
            post=lambda work: work(),
            load_consent=harness.load_consent,
            save_consent=harness.save_consent,
            on_event=harness.event,
            panel_factory=harness.panel_factory,
            runner_factory=factory,
            find_runtime=lambda: "runtime",
        )
        controller.start("open Notepad", False)
        controller.start("write a list", False, context="ctx")
        self.assertIsNone(captured.get("resume_session_id"))

    def test_approve_and_resume_public_methods(self):
        harness = ControllerHarness(consent=True)
        controller = self._build(harness)
        controller.start("Send an email", False)
        runner = harness.runners[0]
        runner.on_update(TaskUpdate("confirm", "Click Send?", ()))
        controller.approve(True)
        self.assertEqual(runner.approvals, [True])
        runner.on_update(TaskUpdate("waiting", "Sign in", ()))
        controller.resume()
        self.assertIn(("resume",), runner.actions)
        runner.on_update(TaskUpdate("confirm", "Click Send?", ()))
        controller.approve(False)
        self.assertEqual(runner.approvals, [True, False])
        self.assertFalse(controller.active)

    def test_show_panel_false_consent_flow_allow(self):
        harness = ControllerHarness(consent=None)
        seen = []
        controller = self._build(harness, observer=seen.append, show_panel=False)
        controller.start("Open Notepad", False)
        self.assertEqual(harness.panel.calls, [])
        self.assertEqual(harness.runners, [])
        consent = [e for e in seen if e.get("event") == "consent"]
        self.assertEqual(len(consent), 1)
        self.assertEqual(consent[0]["goal"], "Open Notepad")
        controller.grant_consent(True)
        self.assertEqual(harness.saved, [True])
        self.assertEqual(len(harness.runners), 1)
        self.assertTrue(controller.active)

    def test_show_panel_false_consent_keeps_context(self):
        harness = ControllerHarness(consent=None)
        controller = self._build(harness, show_panel=False)
        controller.start("write a list", False, context="custom context text")
        controller.grant_consent(True)
        self.assertEqual(len(harness.runners), 1)
        self.assertEqual(harness.runners[0].goal, "custom context text")

    def test_show_panel_false_consent_flow_deny(self):
        harness = ControllerHarness(consent=None)
        seen = []
        controller = self._build(harness, observer=seen.append, show_panel=False)
        controller.start("Open Notepad", False)
        controller.grant_consent(False)
        self.assertEqual(harness.saved, [False])
        self.assertEqual(harness.runners, [])
        self.assertFalse(controller.enabled())

    def test_show_panel_false_never_shows_panel(self):
        harness = ControllerHarness(consent=True)
        controller = self._build(harness, show_panel=False)
        controller.start("Open Notepad", False)
        harness.runners[0].on_update(TaskUpdate("working", "Typing", ()))
        self.assertEqual(harness.panel.calls, [])

    def test_stray_grant_consent_does_not_persist(self):
        harness = ControllerHarness(consent=None)
        controller = self._build(harness, show_panel=False)
        controller.grant_consent(True)
        controller.grant_consent(False)
        self.assertEqual(harness.saved, [])
        self.assertEqual(harness.runners, [])


if __name__ == "__main__":
    unittest.main()