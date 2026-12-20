from __future__ import annotations

import datetime
import os
import re
import threading
import time
import uuid
from dataclasses import dataclass
from typing import Any, Callable, List, Optional

from .orb import _primary_work_area
from .dsh_engine import DshTaskRunner, DshWarmHost, find_dsh_runtime
from .task_cua import show_window
from .task_panel import TaskPanel, TaskPanelView
from .task_session import TaskOutput, TaskUpdate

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
        post: Callable[[Callable[[], None]], None],
        load_consent: Callable[[], Any],
        save_consent: Callable[[bool], Any],
        on_event: Optional[Callable[[str, int], None]] = None,
        panel_factory: Optional[Callable[[Any, Any], Any]] = None,
        runner_factory: Optional[Callable[..., Any]] = None,
        find_runtime: Callable[[], Any] = find_dsh_runtime,
        origin: Optional[Callable[[], Any]] = None,
        opener: Callable[[TaskOutput], bool] = open_output,
        workbench_factory: Optional[Callable[[str], Any]] = None,
        now: Optional[Callable[[], Any]] = None,
        scope_id: str = "personal",
        observer: Optional[Callable[[dict], None]] = None,
        show_panel: bool = True,
    ) -> None:
        self.scope_id = scope_id
        self._root = root
        self._scale = scale
        self._post = post
        self._load_consent = load_consent
        self._save_consent = save_consent
        self._on_event = on_event
        self._observer = observer
        self._show_panel = bool(show_panel)
        self._panel_factory = panel_factory
        self._runner_factory = runner_factory or DshTaskRunner
        self._uses_default_runner = runner_factory is None
        self._warm_host: Optional[DshWarmHost] = (
            DshWarmHost() if self._uses_default_runner else None
        )
        self._find_runtime = find_runtime
        self._origin = origin
        self._opener = opener
        self._workbench_factory = workbench_factory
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
        self._session_id: Optional[str] = None
        self._run_id: Optional[str] = None
        self._pending_consent_goal: Optional[str] = None
        self._pending_consent_background = False
        self._pending_consent_followup = False
        self._pending_consent_context: Optional[str] = None

    def available(self) -> bool:
        return self._runtime() is not None

    def _runtime(self) -> Any:
        try:
            return self._find_runtime()
        except Exception:
            return None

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

    def reset_context(self) -> None:
        """Drop all follow-up history so the next task starts with a clean slate."""
        with self._lock:
            self._turns = []
            self._current_turn = None
            self._chain_stopped = True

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

    def _notify(self, payload: dict) -> None:
        callback = self._observer
        if not callable(callback):
            return
        try:
            callback(payload)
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
        self._panel_state = view.state
        if not self._show_panel:
            return
        panel = self._ensure_panel()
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

    def start(self, goal: Any, background: Any = False, *, context: Any = None) -> None:
        if not _has_text(goal):
            return
        flag = bool(background)
        text = str(goal)
        ctx = context if _has_text(context) else None
        self._post(lambda: self._start_on_thread(text, flag, False, ctx))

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
        self, goal: str, background: bool, followup: bool = False, context: Optional[str] = None
    ) -> None:
        if not self.available():
            return
        consent = self.consent()
        if consent is False:
            return
        if consent is None:
            if not self._show_panel:
                self._pending_consent_goal = goal
                self._pending_consent_background = background
                self._pending_consent_followup = bool(followup)
                self._pending_consent_context = context
                self._pending_goal = goal
                self._pending_background = background
                self._pending_followup = bool(followup)
                self._notify({"event": "consent", "goal": goal})
                return
            self._pending_goal = goal
            self._pending_background = background
            self._pending_followup = bool(followup)
            self._pending_consent_context = context
            self._show_view(
                TaskPanelView(
                    state="consent",
                    goal=goal,
                    title=CONSENT_TITLE,
                    background=background,
                )
            )
            return
        self._run_task(goal, background, bool(followup), context)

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

    def _remember_session(self, runner: Any, session_id: Any) -> None:
        if not _has_text(session_id):
            return
        with self._lock:
            if self._runner is runner:
                self._session_id = str(session_id)

    def _reset_session_for(self, runner: Any) -> None:
        with self._lock:
            if self._runner is runner:
                self._session_id = None

    def _reset_session(self) -> None:
        with self._lock:
            self._session_id = None

    def _run_task(
        self, goal: str, background: bool, followup: bool = False, context: Optional[str] = None
    ) -> None:
        runtime = self._runtime()
        if runtime is None:
            return
        if self._chain_stopped:
            self._turns = []
            self._current_turn = None
            self._session_id = None
        # Stopping a run that is only closing down must not cost a follow-up its session.
        resume_id = self._session_id
        if self._runner is not None:
            self._stop_runner()
        if context is not None:
            resume_id = None
        elif not followup or not self._recent_turns():
            resume_id = None
        self._session_id = resume_id
        if context is not None:
            run_goal = self._date_anchor(context)
        else:
            run_goal = self._composed_goal(self._date_anchor(goal))

        run_id = uuid.uuid4().hex
        self._run_id = run_id

        def on_update(update: TaskUpdate) -> None:
            self._post(lambda: self._apply_update(runner_ref, update, goal, background))

        runner_ref: Any = None
        workbench: Any = None
        if callable(self._workbench_factory):
            try:
                workbench = self._workbench_factory(goal)
            except Exception:
                workbench = None
        try:
            runner_kwargs = dict(
                background=background,
                workbench=workbench,
                runtime=runtime,
                resume_session_id=resume_id,
                on_update=on_update,
                on_session=lambda session_id: self._remember_session(
                    runner_ref, session_id
                ),
                on_session_reset=lambda: self._reset_session_for(runner_ref),
            )
            if self._uses_default_runner and self._warm_host is not None:
                runner_kwargs["host"] = self._warm_host
            runner = self._runner_factory(run_goal, **runner_kwargs)
            if runner is None:
                raise RuntimeError("no task runner")
        except Exception:
            self._reset_session()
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
            self._reset_session()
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
        self._notify({"event": "started", "goal": goal, "run_id": run_id})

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
                    self._session_id = None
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
        self._notify_update(state, title, detail, steps, self._output)

    def _notify_update(
        self,
        state: Any,
        title: Any,
        detail: Any,
        steps: Any,
        output: Optional[TaskOutput],
    ) -> None:
        step_list: List[Any] = []
        try:
            for step in steps or ():
                if not isinstance(step, (tuple, list)) or len(step) != 2:
                    continue
                label, done = step
                if not isinstance(label, str):
                    continue
                step_list.append((label, bool(done)))
        except Exception:
            step_list = []
        output_path: Optional[str] = None
        if isinstance(output, TaskOutput) and output.kind == "file":
            target = output.target
            if isinstance(target, str) and target.strip():
                output_path = target.strip()
        self._notify(
            {
                "event": "update",
                "run_id": self._run_id,
                "state": state,
                "title": title,
                "detail": detail,
                "steps": step_list,
                "output_path": output_path,
            }
        )

    def _current_runner(self) -> Any:
        with self._lock:
            return self._runner

    def _clear_current(self, runner: Any) -> None:
        with self._lock:
            if self._runner is runner:
                self._runner = None
                self._cleared_runner = runner

    def _stop_runner(self) -> None:
        runner = self._current_runner()
        self._reset_session()
        if runner is None:
            return
        try:
            runner.stop()
        except Exception:
            pass
        self._clear_current(runner)

    def stop(self) -> None:
        """An explicit stop: stop the run and drop the warm process."""
        self._stop_runner()
        self._close_warm_host()

    def approve(self, allow: bool) -> None:
        """Allow or stop a run waiting on a confirm card."""
        runner = self._current_runner()
        if allow:
            if runner is not None:
                try:
                    runner.approve(True)
                except Exception:
                    pass
            return
        self._chain_stopped = True
        if runner is not None:
            try:
                runner.approve(False)
            except Exception:
                pass
        self.stop()

    def resume(self) -> None:
        """Continue a run that is waiting for the user."""
        runner = self._current_runner()
        if runner is None:
            return
        try:
            runner.resume()
        except Exception:
            pass

    def grant_consent(self, allow: bool) -> None:
        """Answer a consent request that arrived through the observer."""
        goal = self._pending_consent_goal
        if goal is None:
            return
        background = self._pending_consent_background
        followup = self._pending_consent_followup
        context = self._pending_consent_context
        self._pending_consent_goal = None
        self._pending_consent_background = False
        self._pending_consent_followup = False
        self._pending_consent_context = None
        self._pending_goal = None
        self._pending_background = False
        self._pending_followup = False
        self._persist_consent(bool(allow))
        if allow:
            self._run_task(goal, background, followup, context)

    def _close_warm_host(self) -> None:
        host = self._warm_host
        if host is None:
            return
        try:
            host.close()
        except Exception:
            pass

    def close(self) -> None:
        """Controller teardown: stop any run and drop the warm process."""
        self._stop_runner()
        self._close_warm_host()

    def _on_allow(self) -> None:
        state = self._panel_state
        if state == "consent":
            goal = self._pending_goal
            background = self._pending_background
            followup = self._pending_followup
            context = self._pending_consent_context
            self._pending_goal = None
            self._pending_background = False
            self._pending_followup = False
            self._pending_consent_context = None
            self._persist_consent(True)
            if goal is not None:
                self._run_task(goal, background, followup, context)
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
        self._pending_consent_context = None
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
