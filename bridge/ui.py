"""Windows of the tray app. Every Tk call happens on the thread that runs mainloop."""

from __future__ import annotations

import ctypes
import faulthandler
import queue
import sys
import time
import tkinter as tk
import webbrowser
from dataclasses import dataclass
from pathlib import Path
from tkinter import ttk
from typing import Any, Callable, Dict, Optional, Tuple

from .onboarding import (
    MINUTES_URL,
    CheckMinutesAgain,
    SetupController,
    SetupState,
    Step,
    SubmitCode,
    SubmitName,
    TryAgain,
)

POLL_MS = 30
UI_HANG_SECONDS = 30
UI_HANG_REARM_SECONDS = 5
GREEN = "#2ea043"
MUTED = "#5f6368"
ERROR = "#b3261e"
LINK = "#0b61a4"
FONT = "Segoe UI"
DOT = {
    "ready": GREEN,
    "transcribing": "#f59e0b",
    "failed": "#dc2626",
    "edit_failed": "#dc2626",
    "select_text": "#dc2626",
    "elsewhere": "#185ea8",
    "pairing": "#185ea8",
}


def screens_dir() -> Path:
    base = Path(getattr(sys, "_MEIPASS", Path(__file__).resolve().parent.parent))
    return base / "assets" / "screens"


def _enable_sharp_text() -> None:
    try:
        ctypes.windll.shcore.SetProcessDpiAwareness(1)
    except (AttributeError, OSError):
        pass


@dataclass(frozen=True)
class HomeView:
    """What the main window shows. The tray rebuilds it on every status change."""

    state: str
    title: str
    detail: str
    can_retry: bool = False
    can_recover: bool = False
    start_at_signin: Optional[bool] = None  # None hides the setting


@dataclass(frozen=True)
class HomeActions:
    set_up: Callable[[], None]
    retry: Callable[[], None]
    recover: Callable[[], None]
    set_start_at_signin: Callable[[bool], None]


class Ui:
    """Owns the hidden root window and runs work posted from other threads."""

    def __init__(self, icon: Any = None) -> None:
        _enable_sharp_text()
        self.root = tk.Tk()
        self.root.withdraw()
        if icon is not None:
            from PIL import ImageTk

            self._icon = ImageTk.PhotoImage(icon, master=self.root)
            self.root.iconphoto(True, self._icon)
        self.scale = self.root.winfo_fpixels("1i") / 96.0
        self._queue: "queue.SimpleQueue[Callable[[], None]]" = queue.SimpleQueue()
        self._images: Dict[str, tk.PhotoImage] = {}
        self._home: Optional[HomeWindow] = None
        self._setup: Optional[SetupWindow] = None
        self._hang_rearm_at = 0.0
        style = ttk.Style(self.root)
        style.configure("TButton", font=(FONT, 10), padding=(12, 4))
        style.configure("TCheckbutton", font=(FONT, 10))
        self.root.after(POLL_MS, self._poll)

    def px(self, value: float) -> int:
        return round(value * self.scale)

    def post(self, work: Callable[[], None]) -> None:
        self._queue.put(work)

    def _poll(self) -> None:
        self.root.after(POLL_MS, self._poll)
        self._watch_for_hang()
        while True:
            try:
                work = self._queue.get_nowait()
            except queue.Empty:
                return
            try:
                work()
            except Exception as exc:
                print(f"ui_error {type(exc).__name__}", flush=True)

    def _watch_for_hang(self) -> None:
        # Re-armed from the UI thread. If the thread stalls for UI_HANG_SECONDS,
        # faulthandler writes every thread's stack to stderr (the tray log).
        now = time.monotonic()
        if now < self._hang_rearm_at:
            return
        self._hang_rearm_at = now + UI_HANG_REARM_SECONDS
        try:
            faulthandler.dump_traceback_later(UI_HANG_SECONDS, file=sys.stderr)
        except Exception:
            pass

    def run(self) -> None:
        try:
            self.root.mainloop()
        finally:
            faulthandler.cancel_dump_traceback_later()

    def quit(self) -> None:
        self.post(self.root.quit)

    def screen_image(self, name: str) -> tk.PhotoImage:
        """A picture of the real Passport screen, rendered by checks/render_screens.py."""

        if name not in self._images:
            from PIL import Image, ImageTk

            image = Image.open(screens_dir() / f"{name}.png").convert("RGB")
            size = (self.px(168), self.px(224))
            self._images[name] = ImageTk.PhotoImage(
                image.resize(size, Image.LANCZOS), master=self.root
            )
        return self._images[name]

    def window(self, title: str, on_close: Callable[[], None]) -> Tuple[tk.Toplevel, ttk.Frame]:
        top = tk.Toplevel(self.root)
        top.withdraw()
        top.title(title)
        top.resizable(False, False)
        top.protocol("WM_DELETE_WINDOW", on_close)
        frame = ttk.Frame(top, padding=self.px(24))
        frame.pack(fill="both", expand=True)
        return top, frame

    def present(self, top: tk.Toplevel) -> None:
        top.update_idletasks()
        if top.state() == "withdrawn":
            x = (top.winfo_screenwidth() - top.winfo_reqwidth()) // 2
            y = (top.winfo_screenheight() - top.winfo_reqheight()) // 3
            top.geometry(f"+{x}+{y}")
        top.deiconify()
        top.lift()
        top.focus_force()

    def show_home(self, view: HomeView, actions: HomeActions) -> None:
        if self._setup is not None:
            self.present(self._setup.top)
            return
        if self._home is None:
            self._home = HomeWindow(self, actions, self._home_closed)
        self._home.update(view)
        self.present(self._home.top)

    def _home_closed(self) -> None:
        self._home = None

    def show_setup(
        self,
        on_paired: Callable[[], None],
        on_closed: Callable[[bool], None],
        make_controller: Callable[..., SetupController] = SetupController,
    ) -> None:
        if self._home is not None:
            self._home.close()
        if self._setup is None:

            def closed(paired: bool) -> None:
                self._setup = None
                on_closed(paired)

            self._setup = SetupWindow(self, on_paired, closed, make_controller)
        self.present(self._setup.top)

    def status_changed(self, view: HomeView) -> None:
        if self._home is not None:
            self._home.update(view)
        if self._setup is not None:
            self._setup.status_changed(view)


def _label(parent: Any, text: str = "", size: int = 10, **options: Any) -> ttk.Label:
    weight = options.pop("weight", "normal")
    return ttk.Label(parent, text=text, font=(FONT, size, weight), justify="left", **options)


class HomeWindow:
    """Status, what the buttons do, and the one setting people look for."""

    def __init__(self, ui: Ui, actions: HomeActions, on_closed: Callable[[], None]) -> None:
        self._ui = ui
        self._on_closed = on_closed
        px = ui.px
        self.top, frame = ui.window("Passport", self.close)
        self.top.bind("<Escape>", lambda event: self.close())
        wrap = px(380)

        head = ttk.Frame(frame)
        head.grid(row=0, column=0, sticky="w")
        self._dot = tk.Canvas(head, width=px(14), height=px(14), highlightthickness=0,
                              background=ttk.Style().lookup("TFrame", "background"))
        self._dot.grid(row=0, column=0, padx=(0, px(8)))
        self._dot_item = self._dot.create_oval(1, 1, px(13), px(13), outline="", fill=MUTED)
        self.title = _label(head, size=15, weight="bold")
        self.title.grid(row=0, column=1)
        self.detail = _label(frame, wraplength=wrap, foreground=MUTED)
        self.detail.grid(row=1, column=0, sticky="w", pady=(px(6), 0))

        self._buttons = ttk.Frame(frame)
        self._buttons.grid(row=2, column=0, sticky="w")
        self.retry = ttk.Button(self._buttons, text="Try again", command=actions.retry)
        self.recover = ttk.Button(
            self._buttons, text="Recover last dictation", command=actions.recover
        )

        ttk.Separator(frame).grid(row=3, column=0, sticky="ew", pady=px(16))
        _label(frame, "Buttons on the Passport", 11, weight="bold").grid(
            row=4, column=0, sticky="w"
        )
        keys = ttk.Frame(frame)
        keys.grid(row=5, column=0, sticky="w", pady=(px(8), 0))
        for row, (key, meaning) in enumerate((
            ("\u25b2", "Talk. Hold it while you speak, or press once to start and once to send."),
            ("\u25bc", "Cancel. Nothing is typed."),
            ("OK", "Menu. Switch computer, pair another one, or choose hold or press for \u25b2."),
        )):
            _label(keys, key, 11, weight="bold", width=4).grid(
                row=row, column=0, sticky="nw", pady=px(3)
            )
            _label(keys, meaning, wraplength=wrap - px(44)).grid(
                row=row, column=1, sticky="w", pady=px(3)
            )

        ttk.Separator(frame).grid(row=6, column=0, sticky="ew", pady=px(16))
        foot = ttk.Frame(frame)
        foot.grid(row=7, column=0, sticky="ew")
        foot.columnconfigure(0, weight=1)
        self._signin = tk.BooleanVar(self.top)
        self._signin_box = ttk.Checkbutton(
            foot,
            text="Start when I sign in",
            variable=self._signin,
            command=lambda: actions.set_start_at_signin(self._signin.get()),
        )
        self._signin_box.grid(row=0, column=0, sticky="w")
        self.set_up = ttk.Button(foot, text="Set up Passport\u2026", command=actions.set_up)
        self.set_up.grid(row=0, column=1, sticky="e")

    def update(self, view: HomeView) -> None:
        pad = (self._ui.px(12), 0)
        self._dot.itemconfigure(self._dot_item, fill=DOT.get(view.state, "#8a8f98"))
        self.title.configure(text=view.title)
        self.detail.configure(text=view.detail)
        for column, (button, shown) in enumerate(
            ((self.retry, view.can_retry), (self.recover, view.can_recover))
        ):
            if shown:
                button.grid(row=0, column=column, padx=(0, self._ui.px(8)), pady=pad)
            else:
                button.grid_remove()
        if view.start_at_signin is None:
            self._signin_box.grid_remove()
        else:
            self._signin.set(view.start_at_signin)
            self._signin_box.grid()

    def close(self) -> None:
        self.top.destroy()
        self._on_closed()


FIND_STEPS = (
    "1.  Press any button on the Passport to wake it.\n"
    "2.  Press OK to open the menu.\n"
    "3.  Press \u25bc until \u201cPair a computer\u201d is green, then press OK.\n\n"
    "If the Passport says Welcome, it is already waiting."
)


@dataclass(frozen=True)
class Page:
    heading: str
    body: str
    button: str = ""
    image: str = ""
    entry: str = ""  # "name" or "code"
    link: bool = False
    busy: str = ""
    try_it: bool = False


def page_for(state: SetupState) -> Page:
    """Everything the setup window shows for a state."""

    step = state.step
    if step is Step.NAME:
        return Page(
            "Set up Passport",
            "Talk to the Passport and your words are typed on this computer. Setup takes "
            "about a minute.\n\nThe Passport shows this name when you switch computers:",
            button="Continue",
            entry="name",
        )
    if step is Step.MINUTES:
        if state.minutes_missing:
            return Page(
                "Install Minutes first",
                "Minutes is the free app that turns your speech into text, on this computer. "
                "Install it, then come back here.",
                button="I installed it",
                link=True,
            )
        return Page("One moment", "", busy="Looking for Minutes\u2026")
    if step is Step.FIND:
        return Page(
            "Put the Passport in pairing mode",
            FIND_STEPS,
            image="menu-pair",
            busy="Looking for your Passport\u2026",
        )
    if step is Step.LINK:
        return Page("Found your Passport", "A code is about to appear on it.",
                    busy="Connecting\u2026")
    if step is Step.CODE:
        return Page(
            "Type the code from the Passport",
            "The Passport shows 6 digits. They last about 30 seconds.",
            button="Pair",
            entry="code",
        )
    if step is Step.FINISH:
        return Page("Almost there", "Keep the Passport close.", busy="Pairing\u2026")
    if step is Step.DONE:
        return Page(
            "You\u2019re all set. Try it",
            "Click in the box. Hold \u25b2 on the Passport, say something, and let go.",
            button="Finish",
            image="ready",
            try_it=True,
        )
    return Page("Pairing did not finish", state.error, button="Try again")


class SetupWindow:
    def __init__(
        self,
        ui: Ui,
        on_paired: Callable[[], None],
        on_closed: Callable[[bool], None],
        make_controller: Callable[..., SetupController],
    ) -> None:
        self._ui = ui
        self._on_closed = on_closed
        px = ui.px
        self.top, frame = ui.window("Set up Passport", self.close)
        frame.configure(width=px(600), height=px(340))
        frame.grid_propagate(False)
        frame.columnconfigure(1, weight=1)
        frame.rowconfigure(0, weight=1)

        self._image = ttk.Label(frame)
        side = ttk.Frame(frame)
        side.grid(row=0, column=1, sticky="nsew")
        side.columnconfigure(0, weight=1)
        self.heading = _label(side, size=15, weight="bold")
        self.heading.grid(row=0, column=0, sticky="w")
        self.body = _label(side, wraplength=px(540))
        self.body.grid(row=1, column=0, sticky="w", pady=(px(10), 0))
        self._link = _label(side, MINUTES_URL, foreground=LINK, cursor="hand2")
        self._link.bind("<Button-1>", lambda event: webbrowser.open(MINUTES_URL))
        self.entry = ttk.Entry(side, font=(FONT, 11))
        self.box = tk.Text(side, height=4, width=10, wrap="word", font=(FONT, 11),
                           relief="solid", borderwidth=1, padx=px(8), pady=px(6))
        self.error = _label(side, foreground=ERROR, wraplength=px(540))
        self.status = _label(side, foreground=MUTED, wraplength=px(340))

        foot = ttk.Frame(frame)
        foot.grid(row=1, column=0, columnspan=2, sticky="ew", pady=(px(16), 0))
        foot.columnconfigure(1, weight=1)
        self._bar = ttk.Progressbar(foot, mode="indeterminate", length=px(90))
        self._busy = _label(foot, foreground=MUTED)
        self.button = ttk.Button(foot, command=self._submit, default="active")
        self.top.bind("<Return>", self._on_return)

        self._step: Optional[Step] = None
        self._view: Optional[HomeView] = None
        self._controller = make_controller(
            post=ui.post, on_change=self._render, on_paired=on_paired
        )
        self._render(self._controller.state)

    def _render(self, state: SetupState) -> None:
        page = page_for(state)
        px = self._ui.px
        self.heading.configure(text=page.heading)
        self.body.configure(text=page.body, wraplength=px(330 if page.image else 540))
        if page.image:
            self._image.configure(image=self._ui.screen_image(page.image))
            self._image.grid(row=0, column=0, sticky="nw", padx=(0, px(24)))
        else:
            self._image.grid_remove()
        self._show(self._link, page.link, 2, sticky="w")
        self._show(self.entry, bool(page.entry), 3, sticky="w")
        self._show(self.box, page.try_it, 4, sticky="ew")
        failed = state.step is Step.FAILED
        self.error.configure(text="" if failed else state.error)
        self._show(self.error, bool(state.error) and not failed, 5, sticky="w")
        self._show(self.status, page.try_it, 6, sticky="w")
        if page.busy:
            self._busy.configure(text=page.busy)
            self._bar.grid(row=0, column=0)
            self._busy.grid(row=0, column=1, sticky="w", padx=(px(10), 0))
            self._bar.start(12)
        else:
            self._bar.stop()
            self._bar.grid_remove()
            self._busy.grid_remove()
        if page.button:
            self.button.configure(text=page.button)
            self.button.grid(row=0, column=2, sticky="e")
        else:
            self.button.grid_remove()
        if state.step is not self._step:
            self._step = state.step
            self._enter(page, state)

    def _enter(self, page: Page, state: SetupState) -> None:
        self.entry.delete(0, "end")
        if page.entry == "name":
            self.entry.configure(width=26, font=(FONT, 11), justify="left")
            self.entry.insert(0, state.name)
            self.entry.select_range(0, "end")
            self.entry.focus_set()
        elif page.entry == "code":
            self.entry.configure(width=8, font=(FONT, 24), justify="center")
            # The user's hands are on the Passport, so bring the box to them.
            self._ui.present(self.top)
            self.entry.focus_set()
        elif page.try_it:
            self.box.focus_set()
            self._show_status()

    def _show(self, widget: Any, shown: bool, row: int, sticky: str) -> None:
        if shown:
            widget.grid(row=row, column=0, sticky=sticky, pady=(self._ui.px(12), 0))
        else:
            widget.grid_remove()

    def status_changed(self, view: HomeView) -> None:
        self._view = view
        self._show_status()

    def _show_status(self) -> None:
        ready = self._view is not None and self._view.state in ("ready", "transcribing", "failed")
        self.status.configure(
            text=self._view.title if ready else "Connecting to the Passport\u2026",
            foreground=GREEN if ready and self._view.state == "ready" else MUTED,
        )

    def _on_return(self, event: Any) -> Optional[str]:
        if event.widget is self.box:
            return None
        self._submit()
        return "break"

    def _submit(self) -> None:
        step = self._controller.state.step
        if step is Step.NAME:
            self._controller.dispatch(SubmitName(self.entry.get()))
        elif step is Step.MINUTES:
            self._controller.dispatch(CheckMinutesAgain())
        elif step is Step.CODE:
            self._controller.dispatch(SubmitCode(self.entry.get().replace(" ", "")))
        elif step is Step.DONE:
            self.close()
        elif step is Step.FAILED:
            self._controller.dispatch(TryAgain())

    def close(self) -> None:
        paired = self._controller.state.step is Step.DONE
        self._controller.close()
        self.top.destroy()
        self._on_closed(paired)
