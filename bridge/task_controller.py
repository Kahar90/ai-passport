from __future__ import annotations

import datetime
import os
import re
import threading
import time
from dataclasses import dataclass
from typing import Any, Callable, List, Optional

from .orb import _primary_work_area
from .task_cua import CuaClient, find_cua_driver, show_window
from .task_panel import TaskPanel, TaskPanelView
from .task_session import MinutesTaskStepper, TaskOutput, TaskRunner, TaskUpdate
from .claude_engine import ClaudeDocumentRunner, find_claude_exe, is_document_task
from .dsh_engine import (
    DshTaskRunner,
    find_dsh_runtime,
    has_safety_constraints,
)

CONTEXT_SECONDS = 60.0
MAX_RESULT_CONTEXT = 800
MAX_TARGET_CONTEXT = 200
MAX_TURN_HISTORY = 8
TITLE_STARTING = "Getting started"
TITLE_START_FAILED = "Couldn't start the computer controller"


FINAL_STATES = ("done", "partial", "failed", "stopped")
CONSENT_TITLE = "Let Passport use your computer?"

_RELATIVE_DATE_WORDS = ("tomorrow", "today", "yesterday", "besok", "hari ini")
_YEAR_RE = re.compile(r"\b\d{4}\b")


def _has_text(value: Any) -> bool:
    return isinstance(value, str) and bool(value.strip())


def _is_bare_result(result: Optional[str]) -> bool:
    """A bare 'Done' (or empty) tells a follow-up nothing worth repeating."""
    if not isinstance(result, str):
        return True
    stripped = result.strip()
    if not stripped:
        return True
    return stripped.lower() == "done"


def _output_target(output: Any) -> Optional[str]:
    """The file path or window label a finished task produced, for context."""
    if not isinstance(output, TaskOutput):
        return None
    if output.kind == "file":
        target = output.target
        if isinstance(target, str) and target.strip():
            return target.strip()[:MAX_TARGET_CONTEXT]
        return None
    label = output.label
    if isinstance(label, str) and label.strip():
        return label.strip()[:MAX_TARGET_CONTEXT]
    return None


@dataclass
class _TaskTurnRecord:
    """One task in a follow-up chain: what was asked, how it ended, what it made."""

    goal: str
    state: Optional[str] = None
    result: Optional[str] = None
    target: Optional[str] = None
    started: Optional[float] = None
    ended: Optional[float] = None


def _accepts_kwarg(target: Any, name: str) -> bool:
    try:
        import inspect

        params = inspect.signature(target).parameters
    except (TypeError, ValueError):
        return False
    if name in params:
        return True
    return any(
        param.kind is inspect.Parameter.VAR_KEYWORD
        for param in params.values()
    )


def open_output(output: TaskOutput) -> bool:
    """Open a file the task saved, or bring forward the window it wrote in."""
    try:
        if output.kind == "file":
            os.startfile(output.target)
            return True
        if output.kind == "window":
            return show_window(output.target)
    except OSError:
        pass
    return False


def _completed_steps(steps: Any) -> int:
    try:
        return sum(1 for step in steps if step[1])
    except Exception:
        return 0


class TaskController:
    def __init__(
        self,
        root: Any,
        scale: Any,
        *,
        exe: Any,
        post: Callable[[Callable[[], None]], None],
        load_consent: Callable[[], Any],
        save_consent: Callable[[bool], Any],
        on_event: Optional[Callable[[str, int], None]] = None,
        panel_factory: Optional[Callable[[Any, Any], Any]] = None,
        runner_factory: Optional[Callable[..., Any]] = None,
        cua_path: Optional[str] = None,
        origin: Optional[Callable[[], Any]] = None,
        opener: Callable[[TaskOutput], bool] = open_output,
        workbench_factory: Optional[Callable[[str], Any]] = None,
        doc_engine: Optional[Callable[[], str]] = None,
        task_engine: Optional[Callable[[], str]] = None,
        claude_exe: Optional[Callable[[], Optional[str]]] = None,
        claude_runner_factory: Optional[Callable[..., Any]] = None,
        now: Optional[Callable[[], Any]] = None,
    ) -> None:
        self._root = root
        self._scale = scale
        self._exe = exe
        self._post = post
        self._load_consent = load_consent
        self._save_consent = save_consent
        self._on_event = on_event
        self._panel_factory = panel_factory
        self._runner_factory = runner_factory
        self._cua_path = (
            find_cua_driver() if cua_path is None else cua_path
        )
        self._origin = origin
        self._opener = opener
        self._workbench_factory = workbench_factory
        self._doc_engine = doc_engine
        self._task_engine = task_engine
        self._claude_exe = claude_exe
        self._claude_runner_factory = claude_runner_factory
        self._now = now if callable(now) else datetime.datetime.now
        self._output: Optional[TaskOutput] = None
        self._lock = threading.RLock()
        self._panel: Any = None
        self._panel_shown = False
        self._panel_state: Optional[str] = None
        self._runner: Any = None
        self._cleared_runner: Any = None
        self._terminal_runner: Any = None
        self._pending_goal: Optional[str] = None
        self._pending_background = False
        self._pending_followup = False
        self._last_goal: Optional[str] = None
        self._last_started: Optional[float] = None
        self._last_background = False
        self._last_result: Optional[str] = None
        self._last_ended: Optional[float] = None
        self._last_state: Optional[str] = None
        self._turns: List[_TaskTurnRecord] = []
        self._current_turn: Optional[_TaskTurnRecord] = None
        self._chain_stopped = False
        self._dsh_session_id: Optional[str] = None

    def available(self) -> bool:
        if _has_text(self._exe) and _has_text(self._cua_path):
            return True
        if callable(self._workbench_factory):
            if _has_text(self._exe):
                return True
            if (
                self._resolve_doc_engine() == "claude"
                and _has_text(self._resolve_claude_exe())
            ):
                return True
        return False

    def _resolve_doc_engine(self) -> str:
        loader = self._doc_engine
        if not callable(loader):
            return "deepseek"
        try:
            value = loader()
        except Exception:
            return "deepseek"
        return "claude" if value == "claude" else "deepseek"

    def _resolve_claude_exe(self) -> Optional[str]:
        finder = self._claude_exe
        if not callable(finder):
            return find_claude_exe()
        try:
            value = finder()
        except Exception:
            return None
        return value if _has_text(value) else None

    def consent(self) -> Optional[bool]:
        loader = self._load_consent
        if not callable(loader):
            return None
        try:
            value = loader()
        except Exception:
            return None
        if value is True:
            return True
        if value is False:
            return False
        return None

    def enabled(self) -> bool:
        if not self.available():
            return False
        return self.consent() is not False

    @property
    def active(self) -> bool:
        with self._lock:
            return self._runner is not None

    def takes_notes(self) -> bool:
        """▼ talks to the task while it runs, and to its finished card for a while after."""
        if self.active:
            return True
        ended = self._last_ended
        return (
            self._panel_shown
            and self._panel_state in FINAL_STATES
            and ended is not None
            and time.monotonic() - ended < CONTEXT_SECONDS
        )

    def put_away_result(self) -> None:
        """The user moved on to something new: a finished card stops taking ▼."""
        self._post(self._put_away_on_thread)

    def _put_away_on_thread(self) -> None:
        if self._panel_state in FINAL_STATES and self._current_runner() is None:
            self._hide_panel()

    def _persist_consent(self, value: bool) -> None:
        saver = self._save_consent
        if not callable(saver):
            return
        try:
            saver(bool(value))
        except Exception:
            pass

    def _emit(self, name: str, number: int) -> None:
        callback = self._on_event
        if not callable(callback):
            return
        try:
            callback(name, int(number))
        except Exception:
            pass

    def _work_area(self) -> Any:
        try:
            return _primary_work_area()
        except Exception:
            return (0, 0, 1920, 1080)

    def _ensure_panel(self) -> Any:
        if self._panel is not None:
            return self._panel
        factory = self._panel_factory
        try:
            if callable(factory):
                panel = factory(self._root, self._scale)
            elif self._root is not None:
                scale = self._scale if self._scale is not None else 1.0
                panel = TaskPanel(self._root, scale)
            else:
                panel = None
        except Exception:
            panel = None
        if panel is None:
            return None
        try:
            panel.on_allow = self._on_allow
            panel.on_deny = self._on_deny
            panel.on_stop = self._on_stop
            panel.on_close = self._on_close
            panel.on_continue = self._on_continue
            panel.on_open = self._on_open
        except Exception:
            pass
        self._panel = panel
        return panel

    def prepare(self) -> None:
        """Build the panel ahead of time, so the first task starts without a hitch."""
        panel = self._ensure_panel()
        try:
            panel.prepare()
        except Exception:
            pass

    def _wave(self) -> Any:
        """The wave that is listening now, which the card can grow out of."""
        try:
            return self._origin() if callable(self._origin) else None
        except Exception:
            return None

    def _show_view(self, view: TaskPanelView) -> None:
        panel = self._ensure_panel()
        self._panel_state = view.state
        if panel is None:
            return
        try:
            if not self._panel_shown:
                panel.show(view, self._work_area(), origin=self._wave())
                self._panel_shown = True
            else:
                panel.update(view)
        except Exception:
            pass

    def _hide_panel(self) -> None:
        self._panel_shown = False
        self._panel_state = None
        panel = self._panel
        if panel is None:
            return
        try:
            panel.hide()
        except Exception:
            pass

    def start(self, goal: Any, background: Any = False) -> None:
        if not _has_text(goal):
            return
        flag = bool(background)
        text = str(goal)
        self._post(lambda: self._start_on_thread(text, flag))

    def add_note(self, text: Any) -> None:
        """The user spoke while a task ran. The task takes it, or it starts a follow-up."""
        if not _has_text(text):
            return
        note = str(text)
        self._post(lambda: self._note_on_thread(note))

    def _note_on_thread(self, note: str) -> None:
        runner = self._current_runner()
        if runner is not None:
            try:
                taken = bool(runner.add_note(note))
            except Exception:
                taken = False
            if taken:
                self._emit("task_note", 0)
                return
        self._start_on_thread(note, self._last_background, True)

    def _start_on_thread(
        self, goal: str, background: bool, followup: bool = False
    ) -> None:
        if not self.available():
            return
        consent = self.consent()
        if consent is False:
            return
        if consent is None:
            self._pending_goal = goal
            self._pending_background = background
            self._pending_followup = bool(followup)
            self._show_view(
                TaskPanelView(
                    state="consent",
                    goal=goal,
                    title=CONSENT_TITLE,
                    background=background,
                )
            )
            return
        self._run_task(goal, background, bool(followup))

    def _recent_turns(self) -> List[_TaskTurnRecord]:
        """Prior turns still inside the follow-up window, oldest first."""
        if not self._turns:
            return []
        now = time.monotonic()
        recent: List[_TaskTurnRecord] = []
        for turn in self._turns:
            last = turn.ended if turn.ended is not None else turn.started
            if last is None:
                continue
            if now - last < CONTEXT_SECONDS:
                recent.append(turn)
        return recent

    def _composed_goal(self, goal: str) -> str:
        if self._chain_stopped:
            return goal
        recent = self._recent_turns()
        if not recent:
            return goal
        if len(recent) == 1:
            turn = recent[0]
            composed = f"{goal}\n\nEarlier request, for context: {turn.goal}"
            if not _is_bare_result(turn.result):
                composed += f"\nIt ended with: {turn.result[:MAX_RESULT_CONTEXT]}"
            if turn.target:
                composed += f"\nTarget output: {turn.target}"
            return composed
        root = recent[0]
        latest = recent[-1]
        composed = f"{goal}\n\nEarlier request, for context: {root.goal}"
        if latest is not root:
            composed += f"\nRecent request, for context: {latest.goal}"
        if not _is_bare_result(latest.result):
            composed += f"\nIt ended with: {latest.result[:MAX_RESULT_CONTEXT]}"
        if root.target and root.target != latest.target:
            composed += f"\nTarget output: {root.target}"
        if latest.target:
            composed += f"\nTarget output: {latest.target}"
        return composed

    def _record_turn_start(self, goal: str, started: Optional[float] = None) -> None:
        turn = _TaskTurnRecord(
            goal=goal,
            started=time.monotonic() if started is None else started,
        )
        self._turns.append(turn)
        self._current_turn = turn
        if len(self._turns) > MAX_TURN_HISTORY:
            del self._turns[:-MAX_TURN_HISTORY]

    def _finish_turn(
        self, state: str, result: Optional[str], target: Optional[str]
    ) -> None:
        turn = self._current_turn
        if turn is None:
            return
        turn.state = state
        turn.result = result
        turn.target = target
        turn.ended = time.monotonic()
        self._current_turn = None

    def _date_anchor(self, goal: str) -> str:
        """Append a short local calendar anchor when the goal uses relative dates."""
        if not isinstance(goal, str) or not goal.strip():
            return goal
        lowered = goal.lower()
        if not any(word in lowered for word in _RELATIVE_DATE_WORDS):
            return goal
        if _YEAR_RE.search(goal):
            return goal
        try:
            today = self._now()
        except Exception:
            return goal
        if not isinstance(today, datetime.datetime):
            try:
                today = datetime.datetime.fromisoformat(str(today))
            except (TypeError, ValueError):
                return goal
        today = today.date()
        tomorrow = today + datetime.timedelta(days=1)
        anchor = (
            f"Local date: {today.strftime('%A, %B %d, %Y')}; "
            f"tomorrow is {tomorrow.strftime('%A, %B %d, %Y')}."
        )
        return f"{goal}\n\n{anchor}"

    def _uses_document_workbench(self, goal: str, workbench: Any) -> bool:
        if workbench is None:
            return False
        if getattr(workbench, "active_doc", None) is not None:
            return True
        return is_document_task(
            goal,
            getattr(workbench, "active_doc", None),
            getattr(workbench, "selected_skills", None),
        )

    def _dsh_selected(self) -> bool:
        loader = self._task_engine
        if not callable(loader):
            return False
        try:
            return loader() == "dsh"
        except Exception:
            return False

    def _resolve_dsh_runtime(self) -> Any:
        try:
            return find_dsh_runtime()
        except Exception:
            return None

    def _remember_dsh_session(self, runner: Any, session_id: Any) -> None:
        if not _has_text(session_id):
            return
        with self._lock:
            if self._runner is runner:
                self._dsh_session_id = str(session_id)

    def _reset_dsh_session_for(self, runner: Any) -> None:
        with self._lock:
            if self._runner is runner:
                self._dsh_session_id = None

    def _reset_dsh_session(self) -> None:
        with self._lock:
            self._dsh_session_id = None

    def _run_task(
        self, goal: str, background: bool, followup: bool = False
    ) -> None:
        if not self.available():
            return
        if self._chain_stopped:
            self._turns = []
            self._current_turn = None
            self._dsh_session_id = None
        # Stopping a run that is only closing down must not cost a follow-up its session.
        dsh_session_id = self._dsh_session_id
        if self._runner is not None:
            self.stop()
        if not followup or not self._recent_turns():
            dsh_session_id = None
        self._dsh_session_id = dsh_session_id
        base_goal = self._date_anchor(goal)
        run_goal = self._composed_goal(base_goal)
        stepper = MinutesTaskStepper(self._exe)
        cua_path = self._cua_path

        def on_update(update: TaskUpdate) -> None:
            self._post(lambda: self._apply_update(runner_ref, update, goal, background))

        runner_ref: Any = None
        used_dsh = False
        workbench: Any = None
        if callable(self._workbench_factory):
            try:
                workbench = self._workbench_factory(goal)
            except Exception:
                workbench = None
        try:
            claude_path = self._resolve_claude_exe() if workbench is not None else None
            route_claude = (
                workbench is not None
                and self._resolve_doc_engine() == "claude"
                and _has_text(claude_path)
                and is_document_task(
                    goal,
                    getattr(workbench, "active_doc", None),
                    getattr(workbench, "selected_skills", None),
                )
            )
            dsh_runtime = None
            if route_claude:
                if self._claude_runner_factory is not None:
                    runner = self._claude_runner_factory(
                        run_goal,
                        background=background,
                        claude_exe=claude_path,
                        workbench=workbench,
                        on_update=on_update,
                    )
                else:
                    runner = ClaudeDocumentRunner(
                        run_goal,
                        background=background,
                        claude_exe=claude_path,
                        workbench=workbench,
                        on_update=on_update,
                    )
            elif self._runner_factory is not None:
                runner = self._runner_factory(
                    run_goal,
                    background=background,
                    stepper=stepper,
                    client_factory=lambda: CuaClient(cua_path),
                    on_update=on_update,
                )
            else:
                if (
                    not background
                    and self._dsh_selected()
                    and self._claude_runner_factory is None
                    and not has_safety_constraints(goal)
                    and not has_safety_constraints(base_goal)
                    and not self._uses_document_workbench(goal, workbench)
                ):
                    dsh_runtime = self._resolve_dsh_runtime()
                if dsh_runtime is not None:
                    resume_id = self._dsh_session_id if followup else None
                    if resume_id is None:
                        self._reset_dsh_session()
                    used_dsh = True
                    runner = DshTaskRunner(
                        run_goal if followup else base_goal,
                        background=background,
                        runtime=dsh_runtime,
                        resume_session_id=resume_id,
                        on_update=on_update,
                        on_session=lambda session_id: self._remember_dsh_session(
                            runner_ref, session_id
                        ),
                        on_session_reset=lambda: self._reset_dsh_session_for(
                            runner_ref
                        ),
                    )
                elif workbench is not None and _accepts_kwarg(
                    TaskRunner, "workbench"
                ):
                    runner = TaskRunner(
                        run_goal,
                        background=background,
                        stepper=stepper,
                        client_factory=lambda: CuaClient(cua_path),
                        on_update=on_update,
                        workbench=workbench,
                    )
                else:
                    runner = TaskRunner(
                        run_goal,
                        background=background,
                        stepper=stepper,
                        client_factory=lambda: CuaClient(cua_path),
                        on_update=on_update,
                    )
            if runner is None:
                raise RuntimeError("no task runner")
        except Exception:
            self._reset_dsh_session()
            self._emit("task_failed", 0)
            self._show_view(
                TaskPanelView(
                    state="failed",
                    goal=goal,
                    title=TITLE_START_FAILED,
                    background=background,
                )
            )
            return
        if not used_dsh:
            self._reset_dsh_session()
        runner_ref = runner
        with self._lock:
            self._runner = runner
        self._show_view(
            TaskPanelView(
                state="working",
                goal=goal,
                title=TITLE_STARTING,
                background=background,
            )
        )
        self._emit("task_started", 1 if background else 0)
        try:
            runner.start()
        except Exception:
            with self._lock:
                if self._runner is runner:
                    self._runner = None
            if used_dsh:
                self._reset_dsh_session_for(runner)
            self._emit("task_failed", 0)
            self._show_view(
                TaskPanelView(
                    state="failed",
                    goal=goal,
                    title=TITLE_START_FAILED,
                    background=background,
                )
            )
            return
        self._chain_stopped = False
        self._last_goal = goal
        self._last_started = time.monotonic()
        self._last_result = None
        self._last_ended = None
        self._last_state = None
        self._last_background = background
        self._record_turn_start(goal, self._last_started)

    def _apply_update(
        self,
        runner: Any,
        update: TaskUpdate,
        goal: str,
        background: bool,
    ) -> None:
        with self._lock:
            current = self._runner
            if current is not runner:
                if (
                    current is not None
                    or runner is None
                    or self._cleared_runner is not runner
                    or self._terminal_runner is runner
                ):
                    return
        state = getattr(update, "state", None)
        title = getattr(update, "title", "")
        steps = getattr(update, "steps", ())
        detail = getattr(update, "detail", "")
        count = _completed_steps(steps)
        previous, self._last_state = self._last_state, state
        if state == "working" and previous in ("waiting", "confirm"):
            self._emit("task_resumed", count)
        if state in FINAL_STATES and update.calls:
            self._emit("task_seconds", round(time.monotonic() - self._last_started))
            self._emit("task_calls", update.calls)
            self._emit("task_launches", update.launches)
        if state == "confirm":
            self._emit("task_confirm", count)
        elif state == "waiting":
            self._emit("task_waiting", count)
        elif state == "done":
            self._emit("task_done", count)
        elif state == "partial":
            self._emit("task_partial", count)
        elif state == "failed":
            self._emit("task_failed", count)
        elif state == "stopped":
            self._emit("task_stopped", count)
        if state in FINAL_STATES:
            with self._lock:
                if self._runner is runner:
                    self._runner = None
                    self._cleared_runner = runner
                self._terminal_runner = runner
                if state in ("failed", "stopped"):
                    self._dsh_session_id = None
            self._last_result = f"{title}\n{detail}".strip()
            self._last_ended = time.monotonic()
            output = getattr(update, "output", None)
            if state == "stopped" and self._chain_stopped:
                self._turns = []
                self._current_turn = None
                self._chain_stopped = False
            else:
                self._finish_turn(
                    state,
                    self._last_result,
                    _output_target(output),
                )
        output = getattr(update, "output", None)
        self._output = output if isinstance(output, TaskOutput) else None
        try:
            view = TaskPanelView(
                state=state,
                goal=goal,
                title=title,
                detail=detail,
                steps=steps,
                background=background,
                open_label=self._output.label if self._output else "",
            )
        except Exception:
            return
        self._show_view(view)

    def _current_runner(self) -> Any:
        with self._lock:
            return self._runner

    def _clear_current(self, runner: Any) -> None:
        with self._lock:
            if self._runner is runner:
                self._runner = None
                self._cleared_runner = runner

    def stop(self) -> None:
        runner = self._current_runner()
        self._reset_dsh_session()
        if runner is None:
            return
        try:
            runner.stop()
        except Exception:
            pass
        self._clear_current(runner)

    def _on_allow(self) -> None:
        state = self._panel_state
        if state == "consent":
            goal = self._pending_goal
            background = self._pending_background
            followup = self._pending_followup
            self._pending_goal = None
            self._pending_background = False
            self._pending_followup = False
            self._persist_consent(True)
            if goal is not None:
                self._run_task(goal, background, followup)
            return
        if state == "confirm":
            runner = self._current_runner()
            if runner is not None:
                try:
                    runner.approve(True)
                except Exception:
                    pass

    def _on_deny(self) -> None:
        if self._panel_state != "consent":
            return
        self._pending_goal = None
        self._pending_background = False
        self._pending_followup = False
        self._persist_consent(False)
        self._hide_panel()

    def _on_stop(self) -> None:
        state = self._panel_state
        runner = self._current_runner()
        if state == "confirm":
            self._chain_stopped = True
            if runner is not None:
                try:
                    runner.approve(False)
                except Exception:
                    pass
            self.stop()
            return
        if state in ("working", "waiting"):
            self._chain_stopped = True
            self.stop()

    def _on_continue(self) -> None:
        runner = self._current_runner()
        if self._panel_state == "waiting" and runner is not None:
            try:
                runner.resume()
            except Exception:
                pass

    def _on_open(self) -> None:
        output = self._output
        if output is None or self._panel_state not in ("done", "partial"):
            return
        try:
            opened = bool(self._opener(output))
        except Exception:
            opened = False
        self._emit("task_opened" if opened else "task_open_failed", 0 if output.kind == "file" else 1)
        if opened:
            self._hide_panel()

    def _on_close(self) -> None:
        self._hide_panel()
