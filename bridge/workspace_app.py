"""Wire the workspace pieces into the running Passport app.

``WorkspaceApp`` owns the lazily built window, store, previewer and the single
workspace ``TaskController``. It routes a composer submit to either an Ask
(Hermes or the local fallback) or a Task, keeps one task running at a time, and
feeds Signal mode from the mic or the Passport device.

Privacy: logs get event names and numbers only. Off-record threads never reach
the database. Nothing here prints text, titles or paths.
"""

from __future__ import annotations

import os
import threading
import time
from typing import Any, Callable, Dict, List, Optional

from .ask import makes_file, plain_voice_question
from .hermes_engine import HermesUnavailableError
from .workspace_context import build_followup_context
from .workspace_contract import (
    Artifact,
    ArtifactVersion,
    ComposerRequest,
    FINAL_TASK_STATES,
    TaskRecord,
    TaskStep,
    Thread,
    Turn,
    UnitRef,
    new_id,
)

TITLE_CHARS = 60
STREAM_FPS = 15
MAX_HERMES_SCOPES = 2
MAX_CONTEXT_SENT = 512
ERR_NO_MIC = "I didn't catch that. Try again."
ERR_NO_ANSWER = "Passport couldn't answer that. Try again."
ERR_NO_STORE = "Passport couldn't open its workspace storage. Try again later."
STATUS_BUSY = "Passport is finishing a task in {title}. Stop it or wait."
CONSENT_TITLE = "Let Passport use your computer?"
OFFICE_FILETYPES = [
    ("Documents", "*.pptx *.xlsx *.docx *.pdf *.txt *.md *.csv *.png *.jpg *.jpeg"),
    ("All files", "*.*"),
]


def _one_line(text: str) -> str:
    return " ".join((text or "").split())


def _title_for(text: str) -> str:
    line = _one_line(text)
    return line[:TITLE_CHARS] if line else "New thread"


def _ext(path: str) -> str:
    return os.path.splitext(path or "")[1].lower()


class _FailedStore:
    """A stand-in store used when the real one could not be opened.

    Reads come back empty so the window can still open, and writes fail so
    nothing is silently dropped.
    """

    def recent_threads(self, *args: Any, **kwargs: Any) -> List[Any]:
        return []

    def get_thread(self, *args: Any, **kwargs: Any) -> None:
        return None

    def turns(self, *args: Any, **kwargs: Any) -> List[Any]:
        return []

    def tasks(self, *args: Any, **kwargs: Any) -> List[Any]:
        return []

    def artifacts(self, *args: Any, **kwargs: Any) -> List[Any]:
        return []

    def versions(self, *args: Any, **kwargs: Any) -> List[Any]:
        return []

    def search(self, *args: Any, **kwargs: Any) -> List[Any]:
        return []

    def close(self) -> None:
        return None

    def _fail(self, *args: Any, **kwargs: Any) -> Any:
        raise OSError("workspace store unavailable")

    create_thread = _fail
    add_turn = _fail
    update_turn_text = _fail
    save_task = _fail
    add_artifact = _fail
    add_version = _fail
    delete_thread = _fail
    restore_thread = _fail
    purge_thread = _fail
    rename_thread = _fail


class WorkspaceApp:
    """Owns the workspace window and routes submits to Ask or Task."""

    def __init__(
        self,
        root: Any,
        scale: Any,
        *,
        post: Callable[[Callable[[], None]], None],
        store_factory: Callable[[], Any],
        previewer_factory: Callable[[], Any],
        task_controller_factory: Callable[..., Any],
        hermes_engine: Any = None,
        hermes_enabled: Callable[[], bool] = lambda: False,
        ask_fallback: Optional[Callable[[str, str], Optional[str]]] = None,
        listener_factory: Optional[Callable[[], Any]] = None,
        task_enabled: Callable[[], bool] = lambda: False,
        open_path: Callable[[str], Any] = os.startfile,
        scope_id: Callable[[], str] = lambda: "personal",
        on_event: Optional[Callable[[str, int], None]] = None,
        foreground_hwnd: Optional[Callable[[], bool]] = None,
    ) -> None:
        self._root = root
        self._scale = scale
        self._post = post
        self._store_factory = store_factory
        self._previewer_factory = previewer_factory
        self._task_controller_factory = task_controller_factory
        self._hermes_engine = hermes_engine
        self._hermes_enabled = hermes_enabled
        self._ask_fallback = ask_fallback
        self._listener_factory = listener_factory
        self._task_enabled = task_enabled
        self._open_path = open_path
        self._scope_id = scope_id
        self._on_event = on_event
        self._foreground_hwnd = foreground_hwnd
        self._hwnd: Optional[int] = None

        self._built = False
        self._store: Any = None
        self._store_error = False
        self._previewer: Any = None
        self._window: Any = None
        self._compact: Any = None
        self._listener: Any = None

        self._thread_id: Optional[str] = None
        self._artifact_id: Optional[str] = None
        self._target_unit: Optional[UnitRef] = None

        self._controller: Any = None
        self._task_thread_id: Optional[str] = None
        self._task_record: Optional[TaskRecord] = None
        self._consent_pending = False
        self._run_events = 0

        self._listening = False
        self._mic_active = False

        self._hermes_scopes: Dict[str, float] = {}
        self._context_sent: set = set()
        self._stream_buf: Dict[str, str] = {}
        self._stream_job: Optional[str] = None
        self._last_stream = 0.0
        self._lock = threading.Lock()

    # -- lifecycle -------------------------------------------------------
    def _build(self) -> None:
        if self._built:
            return
        self._built = True
        from .workspace_window import (
            CompactStatus,
            WorkspaceActions,
            WorkspaceWindow,
        )

        try:
            self._store = self._store_factory()
            self._store_error = False
        except Exception:
            self._store = _FailedStore()
            self._store_error = True
        self._previewer = self._previewer_factory()
        actions = WorkspaceActions(
            on_submit=self.on_submit,
            on_new_thread=self._on_new_thread,
            on_select_thread=self._on_select_thread,
            on_search=self._on_search,
            on_delete_thread=self._on_delete_thread,
            on_restore_thread=self._on_restore_thread,
            on_purge_thread=self._on_purge_thread,
            on_add_file=self._on_add_file,
            on_open_file=self._on_open_file,
            on_show_in_folder=self._on_show_in_folder,
            on_stop=self._on_stop,
            on_approve=self._on_approve,
            on_continue=self._on_continue,
            on_mic=self._on_mic,
            on_stop_listening=self._on_stop_listening,
            on_retry=self._on_retry,
            on_close=self.hide,
        )
        self._window = WorkspaceWindow(
            self._root, store=self._store, previewer=self._previewer,
            actions=actions, scale=self._scale,
        )
        self._compact = CompactStatus(
            self._root, self._scale, self._open_from_compact, self._stop_from_compact,
        )

    def _emit(self, name: str, number: int = 0) -> None:
        callback = self._on_event
        if not callable(callback):
            return
        try:
            callback(name, int(number))
        except Exception:
            pass

    def show(self, thread_id: Optional[str] = None) -> None:
        self._build()
        self._emit("workspace_open", 0)
        if thread_id is not None:
            self._thread_id = thread_id
        self._window.show(thread_id or self._thread_id)
        if self._store_error:
            self._set_status("error", ERR_NO_STORE)
        self._cache_hwnd()
        self._compact.hide()

    def hide(self) -> None:
        if not self._built:
            return
        self._window.hide()
        self._update_compact()

    def toggle(self) -> None:
        self._build()
        if self.visible():
            self.hide()
        else:
            self.show()

    def visible(self) -> bool:
        if not self._built:
            return False
        try:
            return bool(self._window.is_visible())
        except Exception:
            return False

    def wants_voice(self) -> bool:
        if not self._built:
            return False
        if self._listening:
            return True
        try:
            if not self._window.is_visible():
                return False
        except Exception:
            return False
        return self._window_foreground()

    def _window_foreground(self) -> bool:
        checker = self._foreground_hwnd
        if callable(checker):
            try:
                return bool(checker())
            except Exception:
                return False
        return self._default_foreground()

    def _default_foreground(self) -> bool:
        hwnd = self._hwnd
        if hwnd is None:
            return False
        try:
            import ctypes

            user32 = ctypes.windll.user32
            foreground = user32.GetForegroundWindow()
            if not foreground:
                return False
            root_fg = user32.GetAncestor(int(foreground), 2)
            return int(root_fg) == int(hwnd)
        except Exception:
            return False

    def _cache_hwnd(self) -> None:
        top = getattr(self._window, "_top", None)
        if top is None:
            return
        try:
            import ctypes

            user32 = ctypes.windll.user32
            self._hwnd = int(user32.GetAncestor(int(top.winfo_id()), 2))
        except Exception:
            pass

    def close(self) -> None:
        if not self._built:
            return
        self._stop_listener()
        controller = self._controller
        if controller is not None:
            try:
                controller.close()
            except Exception:
                pass
        try:
            self._window.hide()
        except Exception:
            pass
        try:
            self._compact.hide()
        except Exception:
            pass
        store = self._store
        if store is not None:
            try:
                store.close()
            except Exception:
                pass

    # -- thread helpers --------------------------------------------------
    def _current_thread(self) -> Optional[Thread]:
        if self._thread_id is None:
            return None
        try:
            return self._store.get_thread(self._thread_id)
        except Exception:
            return None

    def _ensure_thread(self, req: ComposerRequest) -> Optional[Thread]:
        thread_id = req.thread_id or self._thread_id
        if thread_id is not None:
            try:
                thread = self._store.get_thread(thread_id)
            except Exception:
                thread = None
            if thread is not None:
                self._thread_id = thread.id
                return thread
        off = self._scope_id() == "temporary"
        try:
            thread = self._store.create_thread(
                _title_for(req.text), self._scope_id(), off_record=off,
            )
        except Exception:
            return None
        self._thread_id = thread.id
        return thread

    def _safe_open(self, thread_id: str) -> None:
        try:
            self._window.open_thread(thread_id)
        except Exception:
            pass

    def _safe_refresh(self, thread_id: str, done: bool = False) -> None:
        refresh = getattr(self._window, "refresh_turns", None)
        if callable(refresh):
            try:
                refresh(thread_id, done=done)
            except Exception:
                pass

    def _safe_scope(self) -> str:
        try:
            value = self._scope_id()
        except Exception:
            return "personal"
        return value if isinstance(value, str) and value else "personal"

    def _on_new_thread(self) -> None:
        self._thread_id = None
        self._artifact_id = None
        self._target_unit = None
        try:
            self._window.refresh_threads()
        except Exception:
            pass

    def _on_select_thread(self, thread_id: str) -> None:
        self._thread_id = thread_id
        try:
            self._window.open_thread(thread_id)
        except Exception:
            pass

    def _on_search(self, query: str) -> Any:
        try:
            return list(self._store.search(query))
        except Exception:
            return []

    # -- submit ----------------------------------------------------------
    def on_submit(self, req: ComposerRequest) -> None:
        self._build()
        text = (req.text or "").strip()
        if not text:
            return
        shown = req.thread_id or self._thread_id
        thread = self._ensure_thread(req)
        if thread is None:
            return
        opened = thread.id != shown
        artifact_id = req.artifact_id or self._artifact_id
        target_unit = req.target_unit or self._target_unit
        kind = self._route(thread, text, artifact_id, req.kind)
        if kind == "task" and self._task_thread_id is not None:
            other = self._store.get_thread(self._task_thread_id)
            title = other.title if other is not None else "another thread"
            self._set_status("error", STATUS_BUSY.format(title=title))
            return
        self._store.add_turn(
            thread.id, "user", kind, text,
            input=req.input if req.input in ("keyboard", "voice") else "keyboard",
            target_unit=target_unit.key if target_unit is not None else None,
            artifact_id=artifact_id,
        )
        if opened:
            # A new conversation: show it, with the question, in the sidebar.
            self._post(lambda: self._safe_open(thread.id))
        else:
            self._post(lambda: self._safe_refresh(thread.id))
        if kind == "task":
            self._start_task(thread, text, artifact_id, target_unit)
        else:
            self._start_ask(thread, text, artifact_id, target_unit)

    def _route(self, thread: Thread, text: str, artifact_id: Optional[str], kind: str) -> str:
        if kind in ("ask", "task"):
            return kind
        has_artifact = bool(artifact_id) or bool(self._store.artifacts(thread.id))
        if has_artifact:
            return "task"
        if makes_file(text):
            return "task"
        if not plain_voice_question(text) and self._task_enabled():
            return "task"
        return "ask"

    # -- task ------------------------------------------------------------
    def _set_status(self, kind: str, message: str = "") -> None:
        try:
            self._window.set_status(kind, message)
        except Exception:
            pass

    def _ensure_controller(self) -> Any:
        if self._controller is not None:
            return self._controller
        try:
            controller = self._task_controller_factory(
                observer=self._on_any_task_event, show_panel=False,
            )
        except Exception:
            return None
        self._controller = controller
        return controller

    def _on_any_task_event(self, payload: Any) -> None:
        thread_id = self._task_thread_id
        if thread_id is None:
            return
        self._on_task_event(thread_id, payload)

    def _start_task(self, thread: Thread, text: str, artifact_id: Optional[str],
                    target_unit: Optional[UnitRef]) -> None:
        if self._task_thread_id is not None:
            other = self._store.get_thread(self._task_thread_id)
            title = other.title if other is not None else "another thread"
            self._set_status("error", STATUS_BUSY.format(title=title))
            return
        controller = self._ensure_controller()
        if controller is None:
            self._set_status("error", "Could not start the task.")
            return
        if not self._controller_ready(controller):
            self._set_status("error", "Could not start the task.")
            return
        self._emit("workspace_task", 1)
        try:
            context = build_followup_context(
                self._store, thread.id, text,
                artifact_id=artifact_id, target_unit=target_unit,
            )
        except Exception:
            context = text
        self._task_thread_id = thread.id
        self._consent_pending = False
        self._run_events = 0
        record = TaskRecord(
            id=new_id(), thread_id=thread.id, goal=text, state="starting",
            title="Getting started", started_at=time.time(),
        )
        self._task_record = record
        self._store.save_task(record)
        self._window.set_task(record)
        self._post(self._update_compact)
        try:
            controller.start(text, context=context)
        except Exception:
            self._finish_task(thread.id, "failed", "Could not start the task.", None)
            return
        self._post(lambda: self._check_task_started(thread.id))

    def _check_task_started(self, thread_id: str) -> None:
        if self._task_thread_id != thread_id:
            return
        if self._consent_pending or self._run_events > 0:
            return
        active = getattr(self._controller, "active", None)
        try:
            running = bool(active) if active is not None else False
        except Exception:
            running = False
        if not running:
            self._finish_task(thread_id, "failed", "Couldn't start the task", None)

    def _controller_ready(self, controller: Any) -> bool:
        available = getattr(controller, "available", None)
        if callable(available):
            try:
                if not bool(available()):
                    return False
            except Exception:
                return False
        consent = getattr(controller, "consent", None)
        if callable(consent):
            try:
                if consent() is False:
                    return False
            except Exception:
                pass
        return True

    def _on_task_event(self, thread_id: str, payload: Any) -> None:
        if not isinstance(payload, dict):
            return
        self._run_events += 1
        event = payload.get("event")
        if event == "consent":
            self._consent_pending = True
            prior = self._task_record
            record = TaskRecord(
                id=prior.id if prior is not None else new_id(),
                thread_id=thread_id,
                goal=str(payload.get("goal", "")) or (prior.goal if prior else ""),
                state="confirm", title=CONSENT_TITLE, started_at=time.time(),
                needs_approval=True,
            )
            self._task_record = record
            self._store.save_task(record)
            self._post(lambda: self._window.set_task(record))
            self._post(self._update_compact)
            return
        if event != "update":
            return
        state = payload.get("state") or "working"
        title = payload.get("title") or ""
        detail = payload.get("detail") or ""
        output_path = payload.get("output_path")
        steps = tuple(
            TaskStep(label=label, done=done)
            for label, done in (payload.get("steps") or ())
            if isinstance(label, str)
        )
        record = TaskRecord(
            id=self._task_record.id if self._task_record else new_id(),
            thread_id=thread_id, goal=self._task_record.goal if self._task_record else "",
            state=state, title=title or state, started_at=time.time(),
            detail=detail, steps=steps,
        )
        self._task_record = record
        self._store.save_task(record)
        self._post(lambda: self._window.set_task(record))
        self._post(self._update_compact)
        if state in ("done", "partial", "failed", "stopped"):
            self._finish_task(thread_id, state, title or detail, output_path)

    def _finish_task(self, thread_id: str, state: str, title: str,
                     output_path: Optional[str]) -> None:
        detail = self._task_record.detail if self._task_record else ""
        summary = title or state
        if detail and detail != summary:
            summary = (summary + ": " + detail) if summary else detail
        try:
            self._store.add_turn(
                thread_id, "assistant", "task", summary,
                task_id=self._task_record.id if self._task_record else None,
            )
        except Exception:
            pass
        if output_path:
            self._record_output(thread_id, output_path)
        self._task_thread_id = None
        self._consent_pending = False
        self._task_record = None
        self._post(self._refresh_preview)
        self._post(self._update_compact)

    def _record_output(self, thread_id: str, output_path: str) -> None:
        try:
            if not os.path.isfile(output_path):
                return
        except OSError:
            return
        artifacts = list(self._store.artifacts(thread_id))
        selected = None
        for artifact in artifacts:
            if artifact.id == self._artifact_id:
                selected = artifact
                break
        try:
            if selected is not None and _ext(selected.source_path) == _ext(output_path):
                self._store.add_version(
                    selected.id, output_path, origin="task",
                    task_id=self._task_record.id if self._task_record else None,
                )
                self._artifact_id = selected.id
            else:
                artifact, _version = self._store.add_artifact(
                    thread_id, output_path, origin="task",
                    task_id=self._task_record.id if self._task_record else None,
                )
                self._artifact_id = artifact.id
        except Exception:
            pass

    def _refresh_preview(self) -> None:
        thread_id = self._thread_id
        if thread_id is None:
            return
        try:
            self._window.open_thread(thread_id)
        except Exception:
            pass

    # -- task buttons ----------------------------------------------------
    def _on_stop(self, thread_id: Optional[str] = None) -> None:
        controller = self._controller
        if controller is None:
            return
        if self._consent_pending:
            try:
                controller.grant_consent(False)
            except Exception:
                pass
            self._consent_pending = False
            target = self._task_thread_id
            if target is not None:
                self._finish_task(target, "stopped", "Stopped", None)
            return
        try:
            controller.stop()
        except Exception:
            pass
        self._consent_pending = False
        target = self._task_thread_id
        if target is not None:
            self._schedule_stop_clear(target)

    def _schedule_stop_clear(self, thread_id: str) -> None:
        after = getattr(self._root, "after", None)
        if not callable(after):
            return
        try:
            after(5000, lambda: self._clear_busy_if_running(thread_id))
        except Exception:
            pass

    def _clear_busy_if_running(self, thread_id: str) -> None:
        if self._task_thread_id != thread_id:
            return
        self._finish_task(thread_id, "stopped", "Stopped", None)

    def _on_approve(self, thread_id: str = "", allow: bool = True) -> None:
        controller = self._controller
        if controller is None:
            return
        if self._consent_pending:
            try:
                controller.grant_consent(bool(allow))
            except Exception:
                pass
            self._consent_pending = False
            return
        try:
            controller.approve(bool(allow))
        except Exception:
            pass

    def _on_continue(self, thread_id: Optional[str] = None) -> None:
        controller = self._controller
        if controller is None:
            return
        try:
            controller.resume()
        except Exception:
            pass

    # -- ask -------------------------------------------------------------
    def _start_ask(self, thread: Thread, text: str, artifact_id: Optional[str],
                   target_unit: Optional[UnitRef]) -> None:
        self._emit("workspace_ask", 0)
        try:
            context = build_followup_context(
                self._store, thread.id, text,
                artifact_id=artifact_id, target_unit=target_unit,
            )
        except Exception:
            context = text
        assistant = self._store.add_turn(thread.id, "assistant", "ask", "")
        self._post(lambda: self._window.append_stream(thread.id, ""))
        if self._hermes_on():
            self._ask_hermes(thread, text, context, assistant.id)
        else:
            self._ask_local(thread, text, context, assistant.id)

    def _hermes_on(self) -> bool:
        engine = self._hermes_engine
        if engine is None:
            return False
        try:
            if not self._hermes_enabled():
                return False
            return bool(engine.available())
        except Exception:
            return False

    def _hermes_scope(self, thread: Thread) -> str:
        return "ws-" + thread.id

    def _trim_hermes_scopes(self, keep: str) -> None:
        engine = self._hermes_engine
        if engine is None:
            return
        with self._lock:
            scopes = sorted(self._hermes_scopes.items(), key=lambda kv: kv[1])
        while len(scopes) > MAX_HERMES_SCOPES:
            scope, _ts = scopes.pop(0)
            if scope == keep:
                scopes.append((scope, time.time()))
                continue
            try:
                engine.reset_scope(scope)
            except Exception:
                pass
            with self._lock:
                self._hermes_scopes.pop(scope, None)
            # The reset session forgot this thread: send its context again
            # the next time it is asked.
            if scope.startswith("ws-"):
                self._context_sent.discard(scope[3:])

    def _remember_context_sent(self, thread_id: str) -> bool:
        """Record that a thread already got its context; True the first time.

        The set is bounded: once it is full it is cleared, so an old thread
        only risks sending its context once more.
        """
        if thread_id in self._context_sent:
            return False
        if len(self._context_sent) >= MAX_CONTEXT_SENT:
            self._context_sent.clear()
        self._context_sent.add(thread_id)
        return True

    def _ask_hermes(self, thread: Thread, text: str, context: str,
                    turn_id: str) -> None:
        scope = self._hermes_scope(thread)
        persistent = not thread.off_record
        with self._lock:
            self._hermes_scopes[scope] = time.time()
        self._trim_hermes_scopes(scope)
        prompt = text
        if self._remember_context_sent(thread.id):
            prompt = context
        engine = self._hermes_engine

        def work() -> None:
            try:
                reply = engine.ask(
                    scope, prompt, persistent=persistent,
                    on_chunk=lambda chunk: self._on_chunk(thread.id, chunk),
                )
                final = getattr(reply, "text", "") or ""
                self._finish_ask(thread.id, turn_id, final)
            except HermesUnavailableError:
                self._ask_local(thread, text, context, turn_id)
            except Exception:
                self._ask_local(thread, text, context, turn_id)

        threading.Thread(target=work, name="workspace-ask", daemon=True).start()

    def _on_chunk(self, thread_id: str, chunk: str) -> None:
        with self._lock:
            self._stream_buf[thread_id] = self._stream_buf.get(thread_id, "") + (chunk or "")
        now = time.time()
        if now - self._last_stream >= 1.0 / STREAM_FPS:
            self._last_stream = now
            self._flush_stream(thread_id)

    def _flush_stream(self, thread_id: str) -> None:
        with self._lock:
            text = self._stream_buf.get(thread_id, "")
        self._post(lambda: self._window.append_stream(thread_id, text))

    def _ask_local(self, thread: Thread, text: str, context: str, turn_id: str) -> None:
        fallback = self._ask_fallback

        def work() -> None:
            answer = None
            if callable(fallback):
                try:
                    answer = fallback(text, context)
                except Exception:
                    answer = None
            if isinstance(answer, str) and answer.strip():
                self._finish_ask(thread.id, turn_id, answer.strip())
            else:
                self._fail_ask(thread.id, turn_id)

        threading.Thread(target=work, name="workspace-ask-local", daemon=True).start()

    def _fail_ask(self, thread_id: str, turn_id: str) -> None:
        try:
            self._store.update_turn_text(turn_id, "")
        except Exception:
            pass
        with self._lock:
            self._stream_buf.pop(thread_id, None)
        self._post(lambda: self._window.append_stream(thread_id, ""))
        self._post(lambda: self._safe_refresh(thread_id, done=True))
        self._post(lambda: self._set_status("error", ERR_NO_ANSWER))

    def _finish_ask(self, thread_id: str, turn_id: str, text: str) -> None:
        try:
            self._store.update_turn_text(turn_id, text)
        except Exception:
            pass
        with self._lock:
            self._stream_buf.pop(thread_id, None)
        self._post(lambda: self._window.append_stream(thread_id, text))
        self._post(lambda: self._safe_refresh(thread_id, done=True))

    def _on_retry(self) -> None:
        thread = self._current_thread()
        if thread is None:
            return
        try:
            turns = [t for t in self._store.turns(thread.id) if t.role == "user"]
        except Exception:
            turns = []
        if not turns:
            return
        last = turns[-1]
        self.on_submit(ComposerRequest(
            thread_id=thread.id, text=last.text, input=last.input,
            artifact_id=last.artifact_id,
        ))

    # -- delete / files --------------------------------------------------
    def _on_delete_thread(self, thread_id: str) -> None:
        try:
            self._store.delete_thread(thread_id)
        except Exception:
            pass
        if self._thread_id == thread_id:
            self._thread_id = None
        try:
            self._window.refresh_threads()
        except Exception:
            pass

    def _on_restore_thread(self, thread_id: str) -> None:
        try:
            self._store.restore_thread(thread_id)
        except Exception:
            pass
        try:
            self._window.refresh_threads()
        except Exception:
            pass

    def _on_purge_thread(self, thread_id: str) -> None:
        try:
            self._store.purge_thread(thread_id)
        except Exception:
            pass
        if self._thread_id == thread_id:
            self._thread_id = None
        try:
            self._window.refresh_threads()
        except Exception:
            pass

    def _on_add_file(self, thread_id: Optional[str] = None) -> None:
        target = thread_id or self._thread_id
        try:
            from tkinter import filedialog

            path = filedialog.askopenfilename(
                title="Add a file", filetypes=OFFICE_FILETYPES,
                parent=getattr(self._window, "_top", None),
            )
        except Exception:
            path = ""
        if not path:
            return
        if target is None:
            # Adding a file to a fresh workspace starts a conversation about it.
            name = os.path.basename(path)
            try:
                thread = self._store.create_thread(
                    _title_for(name), self._safe_scope(),
                    off_record=self._safe_scope() == "temporary",
                )
            except Exception:
                self._window.set_status("error", "Could not add that file.")
                return
            target = thread.id
            self._thread_id = target
            try:
                self._window.refresh_threads()
            except Exception:
                pass
        try:
            artifact, _version = self._store.add_artifact(target, path, origin="original")
        except Exception:
            self._window.set_status("error", "Could not add that file.")
            return
        self._artifact_id = artifact.id
        try:
            self._window.open_thread(target)
        except Exception:
            pass

    def _on_open_file(self, path: str) -> None:
        if not path:
            return
        try:
            self._open_path(path)
        except Exception:
            pass

    def _on_show_in_folder(self, path: str) -> None:
        if not path:
            return
        try:
            import subprocess

            subprocess.Popen(["explorer", "/select,", path])
        except Exception:
            pass

    # -- mic / signal ----------------------------------------------------
    def _on_mic(self, thread_id: Optional[str] = None,
                artifact_id: Optional[str] = None,
                target_unit: Optional[str] = None) -> None:
        if thread_id is not None:
            self._thread_id = thread_id
        if artifact_id is not None:
            self._artifact_id = artifact_id
        if target_unit is not None:
            self._target_unit = self._unit_from_key(target_unit)
        if self._listener_factory is None:
            self._window.set_status("error", ERR_NO_MIC)
            return
        self._stop_listener()
        try:
            listener = self._listener_factory()
        except Exception:
            self._window.set_status("error", ERR_NO_MIC)
            return
        self._listener = listener
        self._listening = True
        self._mic_active = True
        try:
            self._window.listen()
        except Exception:
            pass
        self._post(self._update_compact)
        try:
            listener.listen(self._on_mic_text, self._on_mic_error, self._on_mic_level)
        except Exception:
            self._on_mic_error(ERR_NO_MIC)

    def _unit_from_key(self, key: Optional[str]) -> Optional[UnitRef]:
        if not key or ":" not in key:
            return None
        kind, _, index = key.partition(":")
        try:
            return UnitRef(kind=kind, index=int(index))
        except (ValueError, TypeError):
            return None

    def _on_mic_level(self, level: float) -> None:
        self._post(lambda: self._safe_listen(level=float(level)))

    def _on_mic_text(self, text: str) -> None:
        self._listening = False
        self._mic_active = False
        self._post(lambda: self._window.stop_listening())
        self._post(self._update_compact)
        if not isinstance(text, str) or not text.strip():
            return
        self._post(lambda: self.on_submit(ComposerRequest(
            thread_id=self._thread_id, text=text.strip(), input="voice",
            artifact_id=self._artifact_id, target_unit=self._target_unit,
        )))

    def _on_mic_error(self, reason: str) -> None:
        self._listening = False
        self._mic_active = False
        self._post(lambda: self._window.stop_listening())
        self._post(lambda: self._window.set_status("error", ERR_NO_MIC))
        self._post(self._update_compact)

    def _on_stop_listening(self) -> None:
        self._stop_listener()
        self._listening = False
        self._mic_active = False
        try:
            self._window.stop_listening()
        except Exception:
            pass
        self._update_compact()

    def _stop_listener(self) -> None:
        listener = self._listener
        self._listener = None
        if listener is not None:
            try:
                listener.stop()
            except Exception:
                pass

    def _safe_listen(self, level: Optional[float] = None, words: Optional[str] = None) -> None:
        try:
            self._window.listen(level=level, words=words)
        except Exception:
            pass

    # -- device voice ----------------------------------------------------
    def voice_text(self, text: str) -> None:
        if not isinstance(text, str) or not text.strip():
            return
        stripped = text.strip()
        self._post(lambda: self._voice_text_on_ui(stripped))

    def _voice_text_on_ui(self, text: str) -> None:
        self._build()
        self.on_submit(ComposerRequest(
            thread_id=self._thread_id, text=text, input="voice",
            artifact_id=self._artifact_id, target_unit=self._target_unit,
        ))

    def device_level(self, level: float) -> None:
        if not self._built:
            return
        self._post(lambda: self._safe_listen(level=float(level)))

    def device_words(self, text: str) -> None:
        if not self._built:
            return
        self._post(lambda: self._safe_listen(words=text or ""))

    # -- compact ---------------------------------------------------------
    def _open_from_compact(self) -> None:
        self.show()

    def _stop_from_compact(self) -> None:
        if self._listening:
            self._on_stop_listening()
        elif self._controller is not None:
            self._on_stop()

    def _update_compact(self) -> None:
        if not self._built:
            return
        hidden = not self.visible()
        record = self._task_record
        if record is not None and record.state in FINAL_TASK_STATES:
            record = None
        if self._controller is not None and record is not None and hidden:
            try:
                self._compact.show_task(record)
            except Exception:
                pass
        elif self._listening and hidden:
            try:
                self._compact.show_listening(0.0, "")
            except Exception:
                pass
        else:
            try:
                self._compact.hide()
            except Exception:
                pass


__all__ = ["WorkspaceApp", "TITLE_CHARS", "STATUS_BUSY", "CONSENT_TITLE"]
