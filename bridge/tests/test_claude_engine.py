import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))

import json
import subprocess
import threading
import time
import unittest

from bridge.claude_engine import (
    CLAUDE_MAX_TURNS,
    CLAUDE_TIMEOUT_SECONDS,
    DOC_ENGINES,
    TITLE_CLAUDE_DONE,
    TITLE_CLAUDE_FAILED,
    TITLE_CLAUDE_STOPPED,
    TITLE_CLAUDE_TIMEOUT,
    ClaudeDocumentRunner,
    build_claude_prompt,
    find_claude_exe,
    is_document_task,
    parse_stream_event,
)
from bridge.task_session import TaskOutput, TaskUpdate


class FakeStream:
    def __init__(self, lines):
        self._lines = list(lines)

    def __iter__(self):
        return iter(self._lines)


class FakeProcess:
    def __init__(self, lines=None, returncode=0, wait_exc=None):
        self.stdout = FakeStream(lines or [])
        self.stderr = FakeStream([])
        self.returncode = returncode
        self.wait_exc = wait_exc
        self.killed = False
        self.terminated = False
        self.waits = []

    def wait(self, timeout=None):
        self.waits.append(timeout)
        if self.wait_exc is not None:
            exc = self.wait_exc
            self.wait_exc = None
            raise exc
        return self.returncode

    def terminate(self):
        self.terminated = True

    def kill(self):
        self.killed = True
        self.returncode = -9


class FakePopen:
    def __init__(self, process=None, launch_exc=None):
        self.process = process
        self.launch_exc = launch_exc
        self.calls = []

    def __call__(self, argv, **kwargs):
        self.calls.append((argv, kwargs))
        if self.launch_exc is not None:
            raise self.launch_exc
        return self.process


class FakeWorkbench:
    def __init__(
        self,
        work_dir="C:/work/task",
        skills_dir="C:/work/skills",
        active_doc=None,
        consent=("Let Passport run scripts on Q3 sales.xlsx?", "It will run Python."),
        output_file=None,
    ):
        self.work_dir = work_dir
        self.skills_dir = skills_dir
        self.active_doc = active_doc
        self.excel_backup = None
        self.selected_skills = []
        self._consent = consent
        self._output_file = output_file
        self.consent_calls = 0
        self.grant_calls = 0

    def fence_env(self):
        return {
            "PYTHONPATH": "C:/work/fence",
            "PASSPORT_FENCE_FILES": "C:/work/task/Q3 sales.xlsx",
            "PASSPORT_FENCE_READ_FILES": "C:/work/task/Q3 sales.xlsx",
        }

    def consent_prompt(self):
        self.consent_calls += 1
        return self._consent

    def grant_script_consent(self):
        self.grant_calls += 1

    def best_output_file(self, reply):
        return self._output_file

    def context_message(self, goal):
        return "Context: the open document is Q3 sales.xlsx."


def assistant_tool(name, **inputs):
    return json.dumps(
        {
            "type": "assistant",
            "message": {
                "content": [
                    {"type": "tool_use", "name": name, "input": inputs}
                ]
            },
        }
    )


def result_line(text, is_error=False):
    return json.dumps({"type": "result", "is_error": is_error, "result": text})


class FindClaudeExeTests(unittest.TestCase):
    def test_preferred_existing_file(self):
        import tempfile

        with tempfile.NamedTemporaryFile(delete=False) as handle:
            path = handle.name
        try:
            self.assertEqual(find_claude_exe(path), path)
        finally:
            os.unlink(path)

    def test_missing_preferred_falls_through(self):
        from unittest import mock

        with mock.patch("bridge.claude_engine.shutil.which", return_value=None), \
                mock.patch("bridge.claude_engine.os.path.isfile", return_value=False), \
                mock.patch.dict(os.environ, {"APPDATA": "C:/no/appdata"}, clear=False):
            self.assertIsNone(find_claude_exe("C:/definitely/missing/claude.exe"))

    def test_which_found_when_preferred_missing(self):
        from unittest import mock

        with mock.patch(
            "bridge.claude_engine.shutil.which", return_value="C:/path/claude.exe"
        ):
            self.assertEqual(
                find_claude_exe("C:/definitely/missing/claude.exe"),
                "C:/path/claude.exe",
            )


class IsDocumentTaskTests(unittest.TestCase):
    def test_excel_goal(self):
        self.assertTrue(is_document_task("Clean up this sheet in Excel"))

    def test_pptx_goal(self):
        self.assertTrue(is_document_task("Build a slide deck from the numbers"))

    def test_drawio_goal(self):
        self.assertTrue(is_document_task("Make an architecture diagram in draw.io"))

    def test_explicit_skill(self):
        skills = [{"name": "excel-pivot", "explicit": True}]
        self.assertTrue(is_document_task("do the thing", selected_skills=skills))

    def test_active_doc_related_goal(self):
        self.assertTrue(
            is_document_task("restyle it", active_doc={"kind": "excel"})
        )

    def test_active_doc_pure_browser_goal(self):
        self.assertFalse(
            is_document_task(
                "open chrome and search weather",
                active_doc={"kind": "excel"},
            )
        )

    def test_unrelated_goal_no_doc(self):
        self.assertFalse(is_document_task("open chrome and search weather"))


class ParseStreamEventTests(unittest.TestCase):
    def test_read_tool(self):
        line = assistant_tool("Read", file_path="C:/skills/excel/SKILL.md")
        self.assertEqual(parse_stream_event(line), ("step", "Reading SKILL.md"))

    def test_bash_tool(self):
        self.assertEqual(
            parse_stream_event(assistant_tool("Bash", command="python x.py")),
            ("step", "Running script"),
        )

    def test_write_tool(self):
        self.assertEqual(
            parse_stream_event(assistant_tool("Write", file_path="C:/work/out.pptx")),
            ("step", "Writing out.pptx"),
        )

    def test_result_success(self):
        self.assertEqual(
            parse_stream_event(result_line("All done")), ("result", "All done")
        )

    def test_result_error(self):
        self.assertEqual(
            parse_stream_event(result_line("boom", is_error=True)),
            ("error", "boom"),
        )

    def test_invalid_json(self):
        self.assertIsNone(parse_stream_event("not json"))
        self.assertIsNone(parse_stream_event(""))
        self.assertIsNone(parse_stream_event("   "))


class BuildPromptTests(unittest.TestCase):
    def test_includes_goal_context_and_rules(self):
        prompt = build_claude_prompt("Clean the sheet", FakeWorkbench())
        self.assertIn("Clean the sheet", prompt)
        self.assertIn("Context:", prompt)
        self.assertIn("--add-dir", prompt)
        self.assertIn("plain-text summary", prompt)


class RunnerConsentTests(unittest.TestCase):
    def _make(self, process, workbench=None, **kwargs):
        updates = []
        fake = FakePopen(process)
        workbench = workbench or FakeWorkbench()
        runner = ClaudeDocumentRunner(
            "Clean Q3 sales.xlsx",
            claude_exe="C:/claude/claude.exe",
            workbench=workbench,
            on_update=updates.append,
            popen=fake,
            **kwargs,
        )
        return runner, fake, updates, workbench

    def _wait_for_state(self, updates, state, timeout=2.0):
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            if any(u.state == state for u in updates):
                return True
            time.sleep(0.01)
        return False

    def test_waits_in_confirm_then_spawns_after_approve(self):
        process = FakeProcess(lines=[result_line("done")])
        runner, fake, updates, workbench = self._make(process)
        runner.start()
        self.assertTrue(self._wait_for_state(updates, "confirm"))
        confirm = next(u for u in updates if u.state == "confirm")
        self.assertEqual(confirm.title, "Let Passport run scripts on Q3 sales.xlsx?")
        self.assertEqual(fake.calls, [])
        runner.approve(True)
        runner.join(timeout=5.0)
        self.assertEqual(len(fake.calls), 1)
        self.assertEqual(workbench.grant_calls, 1)
        self.assertTrue(any(u.state == "done" for u in updates))

    def test_never_spawns_on_decline(self):
        process = FakeProcess(lines=[result_line("done")])
        runner, fake, updates, workbench = self._make(process)
        runner.start()
        self.assertTrue(self._wait_for_state(updates, "confirm"))
        runner.approve(False)
        runner.join(timeout=5.0)
        self.assertEqual(fake.calls, [])
        self.assertEqual(workbench.grant_calls, 0)
        self.assertTrue(any(u.state == "stopped" for u in updates))
        self.assertFalse(any(u.state == "done" for u in updates))

    def test_never_spawns_on_stop(self):
        process = FakeProcess(lines=[result_line("done")])
        runner, fake, updates, workbench = self._make(process)
        runner.start()
        self.assertTrue(self._wait_for_state(updates, "confirm"))
        runner.stop()
        runner.join(timeout=5.0)
        self.assertEqual(fake.calls, [])
        self.assertEqual(workbench.grant_calls, 0)
        self.assertTrue(any(u.state == "stopped" for u in updates))


class RunnerHappyPathTests(unittest.TestCase):
    def test_streams_steps_and_emits_done_with_output(self):
        lines = [
            assistant_tool("Read", file_path="C:/skills/pptx/SKILL.md") + "\n",
            assistant_tool("Bash", command="python build.py") + "\n",
            assistant_tool("Write", file_path="C:/work/task/out.pptx") + "\n",
            result_line("Made the deck. C:/work/task/out.pptx") + "\n",
        ]
        process = FakeProcess(lines=lines)
        fake = FakePopen(process)
        updates = []
        workbench = FakeWorkbench(output_file="C:/work/task/out.pptx")
        runner = ClaudeDocumentRunner(
            "Build a deck",
            claude_exe="C:/claude/claude.exe",
            workbench=workbench,
            on_update=updates.append,
            popen=fake,
        )
        runner.start()
        self._wait_for_state(updates, "confirm")
        runner.approve(True)
        runner.join(timeout=5.0)

        working_titles = [u.title for u in updates if u.state == "working"]
        self.assertIn("Reading SKILL.md", working_titles)
        self.assertIn("Running script", working_titles)
        self.assertIn("Writing out.pptx", working_titles)

        done = next(u for u in updates if u.state == "done")
        self.assertEqual(done.output.kind, "file")
        self.assertEqual(done.output.target, "C:/work/task/out.pptx")
        self.assertTrue(done.output.label.startswith("Open "))

        argv, kwargs = fake.calls[0]
        self.assertIn("--add-dir", argv)
        add_dir_index = argv.index("--add-dir")
        self.assertEqual(argv[add_dir_index + 1], "C:/work/skills")
        self.assertEqual(argv[argv.index("--max-turns") + 1], str(CLAUDE_MAX_TURNS))

        env = kwargs["env"]
        self.assertEqual(env["PYTHONPATH"], "C:/work/fence")
        self.assertEqual(env["PASSPORT_FENCE_FILES"], "C:/work/task/Q3 sales.xlsx")
        self.assertIn("PASSPORT_FENCE_READ_FILES", env)
        self.assertEqual(kwargs["cwd"], "C:/work/task")

    def _wait_for_state(self, updates, state, timeout=2.0):
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            if any(u.state == state for u in updates):
                return True
            time.sleep(0.01)
        return False


class RunnerFailureTests(unittest.TestCase):
    def _run(self, process, **kwargs):
        fake = FakePopen(process)
        updates = []
        runner = ClaudeDocumentRunner(
            "Build a deck",
            claude_exe="C:/claude/claude.exe",
            workbench=FakeWorkbench(output_file="C:/work/task/out.pptx"),
            on_update=updates.append,
            popen=fake,
            **kwargs,
        )
        runner.start()
        self._wait_for_state(updates, "confirm")
        runner.approve(True)
        runner.join(timeout=5.0)
        return runner, fake, updates

    def _wait_for_state(self, updates, state, timeout=2.0):
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            if any(u.state == state for u in updates):
                return True
            time.sleep(0.01)
        return False

    def test_nonzero_exit_fails(self):
        process = FakeProcess(lines=[result_line("partial")], returncode=1)
        runner, fake, updates = self._run(process)
        self.assertTrue(any(u.state == "failed" for u in updates))
        failed = next(u for u in updates if u.state == "failed")
        self.assertEqual(failed.title, TITLE_CLAUDE_FAILED)

    def test_error_result_fails(self):
        process = FakeProcess(lines=[result_line("bad", is_error=True)])
        runner, fake, updates = self._run(process)
        self.assertTrue(any(u.state == "failed" for u in updates))

    def test_timeout_fails(self):
        class SlowStream:
            def __iter__(self):
                time.sleep(0.3)
                return iter([])

        process = FakeProcess(lines=[])
        process.stdout = SlowStream()
        process.wait_exc = subprocess.TimeoutExpired("claude", 0.05)
        runner, fake, updates = self._run(process, timeout=0.05)
        self.assertTrue(any(u.state == "failed" for u in updates))
        failed = next(u for u in updates if u.state == "failed")
        self.assertEqual(failed.title, TITLE_CLAUDE_TIMEOUT)
        self.assertTrue(process.killed or process.terminated)

    def test_stop_mid_run_kills_process(self):
        started = threading.Event()

        class BlockingStream:
            def __iter__(self):
                started.set()
                while True:
                    time.sleep(0.02)
                    yield assistant_tool("Bash", command="python x.py") + "\n"

        process = FakeProcess(lines=[])
        process.stdout = BlockingStream()
        fake = FakePopen(process)
        updates = []
        runner = ClaudeDocumentRunner(
            "Build a deck",
            claude_exe="C:/claude/claude.exe",
            workbench=FakeWorkbench(),
            on_update=updates.append,
            popen=fake,
        )
        runner.start()
        self._wait_for_state(updates, "confirm")
        runner.approve(True)
        self.assertTrue(started.wait(timeout=2.0))
        runner.stop()
        runner.join(timeout=5.0)
        self.assertTrue(process.killed or process.terminated)
        self.assertTrue(any(u.state == "stopped" for u in updates))

    def _wait_for_state(self, updates, state, timeout=2.0):
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            if any(u.state == state for u in updates):
                return True
            time.sleep(0.01)
        return False


class RunnerInterfaceTests(unittest.TestCase):
    def test_add_note_returns_false_and_resume_is_noop(self):
        runner = ClaudeDocumentRunner(
            "goal",
            claude_exe="C:/claude/claude.exe",
            workbench=FakeWorkbench(),
            on_update=lambda u: None,
            popen=FakePopen(FakeProcess()),
        )
        self.assertFalse(runner.add_note("more"))
        self.assertIsNone(runner.resume())


if __name__ == "__main__":
    unittest.main()
