"""A pluggable Claude Code headless document engine.

Routes document tasks (Excel, PowerPoint, draw.io diagrams) to the Claude Code
CLI running headless with stream-json progress, per-task script consent and a
fenced environment, so Python scripts Claude launches can only touch the task
working folder and the named target document.
"""

import json
import os
import queue
import re
import shutil
import subprocess
import threading
import time
from typing import Any, Callable, Optional, Tuple

from bridge.task_session import (
    TaskOutput,
    TaskUpdate,
    _label,
    _split_result,
)

CLAUDE_MAX_TURNS = 30
CLAUDE_TIMEOUT_SECONDS = 300.0
DOC_ENGINES = ("deepseek", "claude")
TITLE_CLAUDE_FAILED = "Claude Code couldn't finish"
TITLE_CLAUDE_TIMEOUT = "Took too long"
TITLE_CLAUDE_STOPPED = "Nothing else will run."
TITLE_CLAUDE_DONE = "Done"

# Goals that clearly ask for document or diagram work.
_DOC_KEYWORDS = (
    ".xlsx",
    ".xlsm",
    ".pptx",
    ".drawio",
    "excel",
    "spreadsheet",
    "workbook",
    "pivot",
    "powerpoint",
    "slide",
    "slides",
    "deck",
    "presentation",
    "draw.io",
    "drawio",
    "architecture diagram",
    "topology diagram",
    "restyle",
    "clean up this sheet",
    "clean this workbook",
)

# Apps that are unrelated to document work; a goal naming one of these is not
# a document task even when an Office document is open.
_UNRELATED_APPS = (
    "chrome",
    "edge",
    "firefox",
    "notepad",
    "teams",
    "slack",
    "outlook",
)


def find_claude_exe(preferred: Optional[str] = None) -> Optional[str]:
    """Locate the Claude Code CLI: the preferred path, PATH, then the usual installs."""
    if preferred and os.path.isfile(preferred):
        return preferred
    found = shutil.which("claude")
    if found:
        return found
    home = os.environ.get("USERPROFILE") or os.path.expanduser("~")
    local_bin = os.path.join(home, ".local", "bin", "claude.exe")
    if os.path.isfile(local_bin):
        return local_bin
    appdata = os.environ.get("APPDATA")
    if appdata:
        npm = os.path.join(appdata, "npm", "claude.cmd")
        if os.path.isfile(npm):
            return npm
    return None


def _has_explicit_skill(selected_skills: Any) -> bool:
    if not selected_skills:
        return False
    explicit = getattr(selected_skills, "explicit", None)
    if explicit is not None:
        return bool(explicit)
    try:
        for skill in selected_skills:
            if isinstance(skill, dict):
                if skill.get("explicit"):
                    return True
            elif getattr(skill, "explicit", False):
                return True
    except TypeError:
        return False
    return False


def _mentions_doc_work(goal: str) -> bool:
    text = goal.lower()
    return any(keyword in text for keyword in _DOC_KEYWORDS)


_UNRELATED_APP_PATTERN = re.compile(
    r"\b(?:" + "|".join(re.escape(app) for app in _UNRELATED_APPS) + r")\b",
    re.IGNORECASE,
)


def _mentions_unrelated_app(goal: str) -> bool:
    """True when the goal names an unrelated app as a whole word.

    Word boundaries keep "edge" from matching "ledger"/"knowledge" and "slack"
    from matching "slacker".
    """
    return _UNRELATED_APP_PATTERN.search(goal) is not None


def _active_doc_kind(active_doc: Any) -> Optional[str]:
    if active_doc is None:
        return None
    kind = active_doc
    if isinstance(active_doc, dict):
        kind = active_doc.get("app") or active_doc.get("kind") or active_doc.get("type")
    elif not isinstance(active_doc, str):
        kind = (
            getattr(active_doc, "app", None)
            or getattr(active_doc, "kind", None)
            or getattr(active_doc, "type", None)
        )
    if not isinstance(kind, str):
        return None
    kind = kind.lower()
    if kind in ("excel", "powerpoint"):
        return kind
    return None


def is_document_task(
    goal: str,
    active_doc: Any = None,
    selected_skills: Any = None,
) -> bool:
    """Decide whether a task should route to the Claude Code document engine."""
    if not isinstance(goal, str):
        goal = "" if goal is None else str(goal)
    if _has_explicit_skill(selected_skills):
        return True
    if _mentions_doc_work(goal):
        return True
    if _active_doc_kind(active_doc) is not None:
        if not _mentions_unrelated_app(goal):
            return True
    return False


def build_claude_prompt(goal: str, workbench: Any) -> str:
    """The user's goal plus the workbench context and Claude-specific rules."""
    try:
        context = workbench.context_message(goal)
    except Exception:
        context = ""
    rule_lines = [
        "Rules for this task:",
        "- Work strictly inside the task working folder, the named target "
        "document (if any), and the skills folder passed with --add-dir. Never "
        "search Documents, Desktop, or Downloads for templates or other files.",
    ]
    if getattr(workbench, "excel_backup", None) is not None:
        rule_lines.append(
            "- For Excel: a backup was already saved; keep the original sheets "
            "unchanged and add new cleaned, pivot, or chart sheets."
        )
    else:
        rule_lines.append(
            "- For Excel: keep the original sheets unchanged and add new "
            "cleaned, pivot, or chart sheets."
        )
    rule_lines.extend(
        [
            "- For PowerPoint: write a new styled .pptx in the working folder; never "
            "overwrite the user's open deck.",
            "- Visually inspect the rendered output once, fix real defects, verify "
            "once, then stop instead of over-polishing.",
            "- Reply with a concise plain-text summary (no markdown tables) and "
            "include the full path to the output file.",
        ]
    )
    rules = "\n".join(rule_lines)
    parts = [goal.strip()]
    if context:
        parts.append(str(context).strip())
    parts.append(rules)
    return "\n\n".join(part for part in parts if part)


def _tool_label(block: dict) -> str:
    name = block.get("name")
    if not isinstance(name, str):
        name = ""
    inputs = block.get("input")
    if not isinstance(inputs, dict):
        inputs = {}
    if name == "Read":
        target = inputs.get("file_path") or inputs.get("path")
        if isinstance(target, str) and target:
            base = os.path.basename(target)
            if base:
                return f"Reading {base}"
        return "Reading"
    if name == "Bash":
        return "Running script"
    if name in ("Write", "Edit", "MultiEdit", "NotebookEdit"):
        target = inputs.get("file_path") or inputs.get("path")
        if isinstance(target, str) and target:
            base = os.path.basename(target)
            if base:
                return f"Writing {base}"
        return "Writing"
    return "Working"


def parse_stream_event(line: str) -> Optional[Tuple[str, Any]]:
    """Parse one NDJSON line from `claude --output-format stream-json --verbose`."""
    if not isinstance(line, str):
        return None
    stripped = line.strip()
    if not stripped:
        return None
    try:
        obj = json.loads(stripped)
    except (ValueError, TypeError):
        return None
    if not isinstance(obj, dict):
        return None
    kind = obj.get("type")
    if kind == "assistant":
        message = obj.get("message")
        if not isinstance(message, dict):
            return None
        content = message.get("content")
        if not isinstance(content, list):
            return None
        for block in content:
            if isinstance(block, dict) and block.get("type") == "tool_use":
                return ("step", _tool_label(block))
        return None
    if kind == "result":
        if obj.get("is_error"):
            message = obj.get("result")
            if not isinstance(message, str) or not message:
                message = obj.get("error")
            if not isinstance(message, str) or not message:
                message = "Claude Code reported an error"
            return ("error", message)
        result = obj.get("result")
        if not isinstance(result, str):
            result = "" if result is None else str(result)
        return ("result", result)
    return None


def _win_flags() -> dict:
    if os.name == "nt":
        return {"creationflags": 0x08000000}
    return {}


class ClaudeDocumentRunner:
    """Runs one headless Claude Code document task with consent and fencing."""

    def __init__(
        self,
        goal: str,
        *,
        background: bool = False,
        claude_exe: str,
        workbench: Any,
        on_update: Callable[[TaskUpdate], None],
        max_turns: int = CLAUDE_MAX_TURNS,
        timeout: float = CLAUDE_TIMEOUT_SECONDS,
        popen: Any = subprocess.Popen,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._goal = goal
        self._background = bool(background)
        self._claude_exe = claude_exe
        self._workbench = workbench
        self._on_update = on_update
        self._max_turns = int(max_turns)
        self._timeout = float(timeout)
        self._popen = popen
        self._clock = clock
        self._lock = threading.RLock()
        self._stopped = False
        self._started = False
        self._final_emitted = False
        self._thread: Optional[threading.Thread] = None
        self._process: Any = None
        self._completed: list = []
        self._calls = 0
        self._confirm_event: Optional[threading.Event] = None
        self._confirm_decision: Optional[bool] = None

    def _invoke_callback(self, update: TaskUpdate) -> None:
        try:
            self._on_update(update)
        except Exception:
            pass

    def _done_steps_locked(self) -> Tuple[Tuple[str, bool], ...]:
        return tuple((label, True) for label in self._completed)

    def _active_steps_locked(self) -> Tuple[Tuple[str, bool], ...]:
        return tuple((label, True) for label in self._completed)

    def _stop_requested(self) -> bool:
        with self._lock:
            return self._stopped or self._final_emitted

    def start(self) -> None:
        with self._lock:
            if self._started or self._stopped:
                return
            self._started = True
            thread = threading.Thread(
                target=self._run,
                name="claude-document-runner",
                daemon=True,
            )
            try:
                thread.start()
            except Exception:
                self._started = False
                raise
            self._thread = thread

    def join(self, timeout: Optional[float] = None) -> None:
        with self._lock:
            thread = self._thread
        if thread is not None and thread is not threading.current_thread():
            thread.join(timeout)

    def approve(self, allowed: bool) -> None:
        with self._lock:
            event = self._confirm_event
            if self._stopped or event is None or event.is_set():
                return
            self._confirm_decision = bool(allowed)
            event.set()

    def add_note(self, text: str) -> bool:
        """Claude headless is a single run: a later note starts a follow-up task.

        Returning False tells TaskController to start a fresh follow-up run
        instead of injecting the note mid-flight. This holds whether the run is
        still going or already finished.
        """
        return False

    def resume(self) -> None:
        """No-op: a headless single run has nothing to resume."""
        return None

    def stop(self) -> None:
        with self._lock:
            if self._stopped:
                return
            self._stopped = True
            if self._confirm_event is not None:
                self._confirm_event.set()
            process = self._process
            should_emit = not self._final_emitted
            steps: Tuple[Tuple[str, bool], ...] = ()
            if should_emit:
                self._final_emitted = True
                steps = self._active_steps_locked()
        if process is not None:
            self._kill_process(process)
        if should_emit:
            self._emit_stopped(steps)

    def _emit_stopped(self, steps: Tuple[Tuple[str, bool], ...]) -> None:
        self._invoke_callback(
            TaskUpdate("stopped", TITLE_CLAUDE_STOPPED, steps)
        )

    @staticmethod
    def _kill_process(process: Any) -> None:
        try:
            process.terminate()
        except Exception:
            pass
        try:
            process.kill()
        except Exception:
            pass

    def _wait_for_consent(self) -> Optional[bool]:
        """Ask for per-task script consent. None when stopped, else the decision."""
        try:
            title, detail = self._workbench.consent_prompt()
        except Exception:
            title, detail = ("Let Passport run scripts?", "")
        event = threading.Event()
        with self._lock:
            if self._stopped or self._final_emitted:
                return None
            self._confirm_event = event
            self._confirm_decision = None
            steps = self._active_steps_locked()
            self._invoke_callback(
                TaskUpdate("confirm", title, steps, detail)
            )
        event.wait()
        with self._lock:
            self._confirm_event = None
            decision = self._confirm_decision
            self._confirm_decision = None
            stopped = self._stopped or self._final_emitted
        if stopped:
            return None
        return bool(decision)

    def _add_dirs(self) -> list:
        """Directories Claude may read with --add-dir.

        Only the skills folder. The named target document is reached through the
        fenced environment (PASSPORT_FENCE_FILES / PASSPORT_FENCE_READ_FILES) and
        the prompt, so its parent directory is never handed to --add-dir.
        """
        dirs = []
        skills_dir = getattr(self._workbench, "skills_dir", None)
        if skills_dir:
            dirs.append(str(skills_dir))
        return dirs

    def _build_command(self) -> list:
        prompt = build_claude_prompt(self._goal, self._workbench)
        cmd = [
            self._claude_exe,
            "-p",
            prompt,
            "--output-format",
            "stream-json",
            "--verbose",
            "--no-session-persistence",
            "--permission-mode",
            "bypassPermissions",
        ]
        for add_dir in self._add_dirs():
            cmd.extend(["--add-dir", add_dir])
        cmd.extend(["--max-turns", str(self._max_turns)])
        return cmd

    def _build_env(self) -> dict:
        env = dict(os.environ)
        try:
            fence = self._workbench.fence_env()
        except Exception:
            fence = {}
        if isinstance(fence, dict):
            env.update(fence)
        return env

    def _spawn(self, cmd: list, env: dict) -> Any:
        """Start the Claude Code process in the task folder with the fenced env."""
        return self._popen(
            cmd,
            cwd=str(self._workbench.work_dir),
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            env=env,
            text=True,
            encoding="utf-8",
            errors="replace",
            **_win_flags(),
        )

    def _start_reader(
        self, stdout: Any, line_queue: "queue.Queue"
    ) -> Optional[threading.Thread]:
        """Read stdout lines into a queue so the deadline can be enforced even
        when the child is silent. A final None sentinel marks end of stream."""
        if stdout is None:
            return None

        def pump():
            try:
                for line in stdout:
                    line_queue.put(line)
            except Exception:
                pass
            finally:
                line_queue.put(None)

        thread = threading.Thread(
            target=pump, name="claude-stdout-reader", daemon=True
        )
        thread.start()
        return thread

    @staticmethod
    def _start_drain(stderr: Any) -> Optional[threading.Thread]:
        """Drain stderr so a chatty child cannot fill the pipe and deadlock."""
        if stderr is None:
            return None

        def drain():
            try:
                for _ in stderr:
                    pass
            except Exception:
                pass

        thread = threading.Thread(
            target=drain, name="claude-stderr-drain", daemon=True
        )
        thread.start()
        return thread

    def _emit_step(self, label: str) -> None:
        with self._lock:
            if self._stopped or self._final_emitted:
                return
            self._calls += 1
            if not self._completed or self._completed[-1] != label:
                self._completed.append(label)
            steps = self._done_steps_locked()
        self._invoke_callback(TaskUpdate("working", label, steps))

    def _resolve_output(
        self, result_text: str
    ) -> Tuple[Optional[TaskOutput], Optional[str], Optional[str]]:
        """Find and publish the produced file the task should offer to open, if any."""
        source_path: Optional[str] = None
        path: Optional[str] = None
        publish = getattr(self._workbench, "publish_output", None)
        try:
            if callable(publish):
                published = publish(result_text)
                if isinstance(published, tuple) and len(published) == 2:
                    source_path, path = published
            else:
                path = self._workbench.best_output_file(result_text)
                source_path = path
        except Exception:
            source_path, path = None, None
        if not isinstance(path, str) or not path:
            return None, None, None
        name = os.path.basename(path) or path
        return TaskOutput("file", path, _label("Open", name, "file")), source_path, path

    def _finish_done(self, result_text: str) -> None:
        title, detail = _split_result(result_text)
        output, source_path, published_path = self._resolve_output(result_text)
        if isinstance(published_path, str) and published_path:
            if isinstance(source_path, str) and source_path and source_path != published_path:
                title = title.replace(source_path, published_path)
                detail = detail.replace(source_path, published_path)
            if published_path.lower() not in f"{title}\n{detail}".lower():
                saved_line = f"Saved to {published_path}"
                detail = f"{detail}\n{saved_line}".strip() if detail else saved_line
        with self._lock:
            if self._stopped or self._final_emitted:
                return
            self._final_emitted = True
            steps = self._done_steps_locked()
            calls = self._calls
        self._invoke_callback(
            TaskUpdate(
                "done",
                title or TITLE_CLAUDE_DONE,
                steps,
                detail,
                calls,
                0,
                output,
            )
        )

    def _complete(
        self,
        result_text: Optional[str],
        error_text: Optional[str],
        returncode: Optional[int],
    ) -> None:
        """Resolve the finished run into a done or failed update."""
        if error_text is not None:
            self._finish_failed(error_text[:200])
            return
        if returncode not in (0, None):
            self._finish_failed()
            return
        if result_text is None:
            self._finish_failed()
            return
        self._finish_done(result_text)

    def _finish_failed(self, detail: str = "") -> None:
        with self._lock:
            if self._stopped or self._final_emitted:
                return
            self._final_emitted = True
            steps = self._done_steps_locked()
        self._invoke_callback(
            TaskUpdate("failed", TITLE_CLAUDE_FAILED, steps, detail)
        )

    def _finish_timeout(self) -> None:
        with self._lock:
            if self._stopped or self._final_emitted:
                return
            self._final_emitted = True
            steps = self._done_steps_locked()
        self._invoke_callback(
            TaskUpdate("failed", TITLE_CLAUDE_TIMEOUT, steps)
        )

    def _emit_starting(self) -> None:
        """Show the task as starting before the Claude Code process is spawned."""
        with self._lock:
            if self._stopped or self._final_emitted:
                return
        self._invoke_callback(
            TaskUpdate(
                "working",
                "Starting Claude Code",
                (("Starting Claude Code", False),),
            )
        )

    def _run(self) -> None:
        process = None
        try:
            decision = self._wait_for_consent()
            if decision is None:
                return
            if decision is False:
                with self._lock:
                    if self._stopped or self._final_emitted:
                        return
                    self._final_emitted = True
                    steps = self._done_steps_locked()
                self._emit_stopped(steps)
                return
            try:
                self._workbench.grant_script_consent()
            except Exception:
                pass
            if self._stop_requested():
                return
            self._emit_starting()
            cmd = self._build_command()
            env = self._build_env()
            try:
                process = self._spawn(cmd, env)
            except Exception as exc:
                self._finish_failed(str(exc)[:200])
                return
            with self._lock:
                if self._stopped:
                    self._kill_process(process)
                    return
                self._process = process
            result_text: Optional[str] = None
            error_text: Optional[str] = None
            deadline = self._clock() + self._timeout
            timed_out = False
            stdout = getattr(process, "stdout", None)
            stderr = getattr(process, "stderr", None)
            line_queue: "queue.Queue" = queue.Queue()
            reader = self._start_reader(stdout, line_queue)
            drainer = self._start_drain(stderr)
            try:
                while True:
                    if self._stop_requested():
                        self._kill_process(process)
                        return
                    remaining = deadline - self._clock()
                    if remaining <= 0:
                        timed_out = True
                        break
                    try:
                        line = line_queue.get(timeout=min(remaining, 0.2))
                    except queue.Empty:
                        if reader is not None and not reader.is_alive() and line_queue.empty():
                            break
                        continue
                    if line is None:
                        break
                    event = parse_stream_event(line)
                    if event is None:
                        continue
                    kind, value = event
                    if kind == "step":
                        self._emit_step(value)
                    elif kind == "result":
                        result_text = value
                    elif kind == "error":
                        error_text = value
            finally:
                if reader is not None:
                    reader.join(timeout=1.0)
                if drainer is not None:
                    drainer.join(timeout=1.0)
            if self._stop_requested():
                self._kill_process(process)
                return
            try:
                returncode = process.wait(timeout=max(0.0, deadline - self._clock()))
            except subprocess.TimeoutExpired:
                timed_out = True
                returncode = None
            except Exception:
                returncode = None
            if timed_out:
                self._kill_process(process)
                self._finish_timeout()
                return
            self._complete(result_text, error_text, returncode)
        except Exception as exc:
            if not self._stop_requested():
                self._finish_failed(str(exc)[:200])
        finally:
            with self._lock:
                owned = process is not None and self._process is process
                if owned:
                    self._process = None
            if owned:
                try:
                    process.wait(timeout=0)
                except Exception:
                    pass
