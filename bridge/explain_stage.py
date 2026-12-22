"""Plays one drawing on the screen, in step with its spoken lines.

The page in ``drawing/page`` runs the program and draws. This class tells it
what to do and when, speaks each line when the page asks for it, and keeps the
finished drawing up for the next question. Call it on the Tk thread. Only
``wait_for_lines`` may be called from another one.
"""

from __future__ import annotations

import io
import threading
import time
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Tuple

from .explain import FOLDER, Canvas, Rect

IDLE_MS = 120_000  # a browser nobody draws with is closed after this long
READY_MS = 12_000
MAX_FAILURES = 2
PICTURE_MS = 150  # for the page to draw itself without its buttons


def _make_page(on_message: Callable[[Dict[str, Any]], None], on_failure: Callable[[str], None]) -> Any:
    from .config import app_dir
    from .webview import WebPage

    return WebPage(
        FOLDER / "page",
        app_dir() / "drawing",
        on_message,
        on_failure,
        loader=FOLDER / "WebView2Loader.dll",
        workers=("stage-worker.js",),
    )


def _make_voice() -> Any:
    from .line_voice import LineVoice

    return LineVoice()


def save_picture(taken: Tuple[Any, Dict[str, Any]]) -> Optional[Path]:
    """Save the drawing as a PNG in the user's Passport folder. Not for the Tk thread."""
    from PIL import Image

    from .office_com import results_dir

    try:
        picture, box = taken
        image = Image.open(io.BytesIO(picture.result(10)))
        scale = image.width / max(1.0, float(box["pageWidth"]))
        edges = (box["x"], box["y"], box["x"] + box["w"], box["y"] + box["h"])
        left, top, right, bottom = (int(edge * scale) for edge in edges)
        image = image.crop(
            (max(0, left), max(0, top), min(image.width, right), min(image.height, bottom))
        )
        folder = results_dir()
        folder.mkdir(parents=True, exist_ok=True)
        path = folder / f"Drawing {time.strftime('%Y-%m-%d %H.%M.%S')}.png"
        image.save(path)
        return path
    except Exception:
        return None


def _nothing(*_values: Any) -> None:
    return None


class DrawingStage:
    """The drawing on the screen, if there is one."""

    def __init__(
        self,
        post: Callable[[Callable[[], None]], None],
        after: Callable[[int, Callable[[], None]], Any],
        after_cancel: Callable[[Any], None],
        *,
        voice_enabled: Callable[[], bool] = lambda: False,
        still: Callable[[], bool] = lambda: False,
        on_event: Callable[[str, int], None] = _nothing,
        on_part: Callable[[str], None] = _nothing,
        on_save: Callable[[Any], None] = _nothing,
        on_close: Callable[[], None] = _nothing,
        page_factory: Callable[..., Any] = _make_page,
        voice_factory: Callable[[], Any] = _make_voice,
    ) -> None:
        self._post = post
        self._after = after
        self._after_cancel = after_cancel
        self._voice_enabled = voice_enabled
        self._still = still
        self._on_event = on_event
        self._on_part = on_part
        self._on_save = on_save
        self._on_close = on_close
        self._page_factory = page_factory
        self._voice_factory = voice_factory
        self._page: Any = None
        self._page_number = 0
        self._ready = False
        self._waiting: List[Dict[str, Any]] = []
        self._voice: Any = None
        self._speaks = False
        self._failures = 0
        self._timers: Dict[str, Any] = {}
        self._closed = False
        self._errors = 0
        self._canvas: Optional[Canvas] = None
        self._programs: List[str] = []
        self._finished = False
        self._lines: List[str] = []
        self._told = threading.Event()
        self._drew = False
        self._whole = False

    # ------------------------------------------------------------- what is up

    @property
    def available(self) -> bool:
        return not self._closed and self._failures < MAX_FAILURES

    @property
    def showing(self) -> bool:
        return self._canvas is not None

    @property
    def program(self) -> str:
        """The program of the drawing that is up."""
        return "\n".join(self._programs) if self.showing else ""

    @property
    def finished(self) -> bool:
        """The drawing is complete and waits for the next question."""
        return self.showing and self._finished

    @property
    def half(self) -> bool:
        """The rest of the program has not come, and may never."""
        return self.showing and not self._whole

    def wait_for_lines(self, seconds: float) -> Optional[List[str]]:
        """Every line the newest program says. None when it can't be drawn."""
        self._told.wait(seconds)
        return list(self._lines) if self._drew else None

    # --------------------------------------------------------------- drawing

    def prepare(self) -> None:
        """Start the browser, so the first stroke doesn't wait for it."""
        if self._page is not None or not self.available:
            return
        self._cancel("idle")
        self._page_number += 1
        number = self._page_number
        self._ready = False

        def here(work: Callable[..., None]) -> Callable[..., None]:
            """Run ``work`` on the Tk thread, while this page is still the one in use."""

            def later(*values: Any) -> None:
                self._post(lambda: work(*values) if number == self._page_number else None)

            return later

        try:
            page = self._page_factory(here(self._receive), here(self._failed))
            self._page = page
            page.start()
        except Exception:
            self._failed("start")
            return
        self._timer("ready", READY_MS, lambda: self._failed("slow"))

    def begin(self, canvas: Canvas, keep: bool = False) -> None:
        """Make room for a program: a new drawing, or more of the one that is up."""
        self.prepare()
        if self._page is None:
            self._give_up()
            return
        self._cancel("idle")
        self._quiet()
        self._lines = []
        self._told.clear()
        self._drew = True
        self._whole = False
        self._errors = 0
        self._finished = False
        self._speaks = bool(self._voice_enabled())
        keep = keep and self.showing
        if keep:
            self._send({"type": "continueStream", **self._manner()})
            self._programs.append("")
        else:
            self._programs = [""]
            self._canvas = canvas
            self._send({"type": "beginStream", "w": canvas.width, "h": canvas.height, **self._manner()})
        self._page.show(self._canvas.rect, self._canvas.scale)
        self._on_event("drawing", 1 if keep else 0)

    def feed(self, program: str, done: bool) -> None:
        """The whole program so far."""
        if not self.showing or not self._programs:
            return
        self._programs[-1] = program
        self._whole = bool(done)
        self._send({"type": "feed", "code": program, "done": bool(done)})

    def replay(self) -> None:
        if not self.finished or self._page is None:
            return
        self._quiet()
        self._lines = []
        self._finished = False
        self._speaks = bool(self._voice_enabled())
        canvas = self._canvas
        self._send(
            {
                "type": "beginStream", "w": canvas.width, "h": canvas.height,
                "keepPlace": True, **self._manner(),
            }
        )
        self._send({"type": "feed", "code": "\n".join(self._programs), "done": True})

    def hush(self) -> None:
        """Stop talking. What is not drawn yet appears at once, and the drawing stays."""
        self._quiet()
        if self.showing and not self._finished:
            self._send({"type": "finishNow"})

    def clear(self) -> None:
        """Take the drawing away."""
        self._quiet()
        self._told.set()
        if not self.showing:
            return
        self._canvas = None
        self._programs = []
        self._finished = False
        self._waiting.clear()
        if self._page is not None:
            if self._ready:
                self._page.post({"type": "clear"})
            self._page.hide()
            self._timer("idle", IDLE_MS, self._drop_page)

    def close(self) -> None:
        self._closed = True
        self.clear()
        self._drop_page()
        voice, self._voice = self._voice, None
        if voice is not None:
            voice.close()

    # -------------------------------------------------------------- the page

    def _manner(self) -> Dict[str, Any]:
        return {"pace": "speech" if self._speaks else "estimate", "reduceMotion": bool(self._still())}

    def _send(self, message: Dict[str, Any]) -> None:
        if self._page is None:
            return
        if self._ready:
            self._page.post(message)
        elif message["type"] == "feed" and self._waiting and self._waiting[-1]["type"] == "feed":
            self._waiting[-1] = message  # the newest has all of it
        else:
            self._waiting.append(message)

    def _receive(self, message: Dict[str, Any]) -> None:
        kind = message.get("type")
        number, text = message.get("k"), message.get("text")
        if kind == "ready":
            self._ready = True
            self._cancel("ready")
            waiting, self._waiting = self._waiting, []
            for each in waiting:
                self._page.post(each)
            return
        if not self.showing:
            return
        if kind == "line" and isinstance(number, int) and isinstance(text, str):
            self._lines.append(" ".join(text.split()))
            if self._speaks:
                self._have_voice().prepare(number, text)
        elif kind == "lineDue" and isinstance(number, int) and isinstance(text, str):
            if self._speaks:  # without the voice the page times the lines itself
                self._line_due(number, text)
        elif kind == "programRan":
            self._told.set()
        elif kind == "finished":
            self._finished = True
            self._on_event("drawing_done", len(self._lines))
            self._send({"type": "remembered"})
        elif kind == "figures":
            self._page.take_mouse(
                (box.get("x", 0), box.get("y", 0), box.get("w", 0), box.get("h", 0))
                for box in message.get("rects") or ()
                if isinstance(box, dict)
            )
        elif kind == "figurePart" and isinstance(text, str) and text.strip():
            self._on_part(text.strip())
        elif kind == "replay":
            self.replay()
        elif kind == "close":
            self._on_close()
        elif kind == "save":
            # The buttons and the words go, and paper comes behind the drawing.
            self._send({"type": "recording", "on": True})
            self._send({"type": "measure"})
        elif kind == "bounds":
            self._take_picture(message)
        elif kind == "say" and isinstance(text, str) and self._speaks:
            # A quiz question or its answer. It cuts the one before.
            voice = self._have_voice()
            voice.stop()
            voice.prepare(-1, text)
            voice.say(-1, text, _nothing, _nothing)
        elif kind == "error":
            self._errors += 1
            self._on_event("drawing_error", self._errors)
        elif kind in ("photoWanted", "pieceWanted"):
            # Passport's page gets nothing from the network, so the page draws without it.
            self._send({"type": "photo" if kind == "photoWanted" else "piece",
                        "id": message.get("id"), "failed": True})

    def _take_picture(self, box: Dict[str, Any]) -> None:
        page = self._page

        def take() -> None:
            if page is not self._page or not self.showing:
                return
            picture = page.picture()

            def taken(_future: Any) -> None:
                self._post(lambda: self._send({"type": "recording", "on": False}))

            picture.add_done_callback(taken)
            self._on_save((picture, box))

        self._after(PICTURE_MS, take)

    def saved(self, path: Optional[Path]) -> None:
        text = "Couldn't save the picture"
        if path is not None:
            above = path.parent.parent
            where = "your user folder" if above == Path.home() else above.name
            text = f"Saved in {where}, {path.parent.name}"
        self._send(
            {
                "type": "saving",
                "state": "failed" if path is None else "done",
                "text": text,
            }
        )

    def _line_due(self, number: int, text: str) -> None:
        page = self._page_number

        def tell(kind: str) -> Callable[[], None]:
            def now() -> None:
                if page == self._page_number and self._speaks:
                    self._send({"type": kind, "k": number})

            return lambda: self._post(now)

        self._have_voice().say(number, text, tell("lineStarted"), tell("lineEnded"))

    def _have_voice(self) -> Any:
        if self._voice is None:
            self._voice = self._voice_factory()
        return self._voice

    def _quiet(self) -> None:
        self._speaks = False
        if self._voice is not None:
            self._voice.stop()

    # ----------------------------------------------------------- when it fails

    def _failed(self, _reason: str) -> None:
        if self._page is None and not self.showing:
            return
        self._failures += 1
        self._on_event("drawing_failed", self._failures)
        self._drop_page()
        self._give_up()

    def _give_up(self) -> None:
        self._quiet()
        self._drew = False
        self._canvas = None
        self._programs = []
        self._told.set()

    def _drop_page(self) -> None:
        self._cancel("idle")
        self._cancel("ready")
        page, self._page = self._page, None
        self._page_number += 1
        self._ready = False
        self._waiting = []
        if page is not None:
            # Its thread may need a moment to end the browser. Don't wait for it here.
            threading.Thread(target=page.close, name="web-page-close", daemon=True).start()

    def _timer(self, name: str, milliseconds: int, work: Callable[[], None]) -> None:
        self._cancel(name)

        def run() -> None:
            self._timers.pop(name, None)
            work()

        self._timers[name] = self._after(milliseconds, run)

    def _cancel(self, name: str) -> None:
        timer = self._timers.pop(name, None)
        if timer is not None:
            try:
                self._after_cancel(timer)
            except Exception:
                pass


__all__ = ["DrawingStage"]
