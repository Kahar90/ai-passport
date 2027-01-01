"""The window for the speech model, the user's spellings and AI polishing."""

from __future__ import annotations

import threading
import tkinter as tk
from typing import Any, Callable, Optional

from . import kit as k, speech
from .kit import Button, Card, Switch

WIDTH = 400
TICK_MS = 300
GIGABYTE = 1e9
WORDS_TEXT = "Names and words that Passport should spell your way. One on each line."
POLISH_TEXT = (
    "An AI service fixes punctuation and slips of the tongue. It gets the text of each "
    "dictation and your words, and never your voice."
)
KEY_SAVED = "A key is saved. Type a new one to replace it."
KEY_MISSING = "Type the key of your account there. Passport locks it to your Windows account."
TESTING = "Testing\u2026"
WORKS = "It works."


def problem_text(problem: BaseException) -> str:
    """What the user can do about a service that did not polish."""

    status = getattr(problem, "status", None)
    if status in (401, 403):
        return "The service refused the key. Check that you copied all of it."
    if status == 402:
        return "The account has no credit left."
    if status == 404:
        return "The service doesn't know this address or model."
    if status == 429:
        return "The service has too many requests right now. Try again in a minute."
    if status is not None:
        return "The service didn't accept the request. Check the model name."
    if isinstance(problem, ValueError):
        return "The address must start with https://"
    return "No answer from this address. Check it and your internet connection."


class ModelList(tk.Frame):
    """The speech models, to download one or to choose between them."""

    def __init__(self, parent: tk.Misc, ui: Any, width: int) -> None:
        super().__init__(parent, bg=str(parent.cget("bg")), bd=0, highlightthickness=0)
        self._ui, kit, px = ui, ui.kit, ui.px
        self._job: Optional[str] = None
        self.columnconfigure(0, weight=1, minsize=width)
        self.rows = {}
        for at, model in enumerate(speech.MODELS):
            row = kit.frame(self)
            row.grid(row=at, column=0, sticky="ew", pady=(px(14) if at else 0, 0))
            row.columnconfigure(0, weight=1)
            kit.label(row, model.name, "heading", k.TEXT).grid(row=0, column=0, sticky="w")
            state = kit.label(row, model.about, "small", k.MUTED)
            state.grid(row=1, column=0, sticky="w", pady=(px(2), 0))
            button = Button(row, kit, "Download", lambda model=model: self._press(model))
            button.grid(row=0, column=1, rowspan=2, sticky="e")
            track = tk.Frame(row, bg=k.INPUT_BG, height=px(4), bd=0)
            track.grid(row=2, column=0, columnspan=2, sticky="ew", pady=(px(8), 0))
            bar = tk.Frame(track, bg=k.PRIMARY_BG, bd=0)
            bar.place(x=0, y=0, relheight=1, relwidth=0)
            self.rows[model.id] = (state, button, track, bar)
        self.error = kit.label(self, "", "small", k.ERROR, wraplength=width)
        self.error.grid(row=len(speech.MODELS), column=0, sticky="w", pady=(px(8), 0))
        self._show()

    def _press(self, model: speech.Model) -> None:
        running = speech.downloads.running
        if running and speech.downloads.model is model:
            speech.downloads.stop()
        elif speech.find(model) is not None:
            speech.choose(model)
        elif not running:
            speech.downloads.start(model)
        self._show()

    def _show(self) -> None:
        self._job = None
        downloads, chosen = speech.downloads, speech.chosen()
        running = downloads.running
        for model in speech.MODELS:
            state, button, track, bar = self.rows[model.id]
            loading = running and downloads.model is model
            there = not loading and speech.find(model) is not None
            if loading:
                text = f"{downloads.done / GIGABYTE:.2f} of {model.size / GIGABYTE:.2f} GB"
                bar.place_configure(relwidth=min(1.0, downloads.done / model.size))
                track.grid()
            else:
                text = "In use" if model is chosen else model.about
                track.grid_remove()
            state.configure(text=text, fg=k.OK if model is chosen and not loading else k.MUTED)
            button.set_text("Stop" if loading else "Use this one" if there else "Download")
            if loading or (not running and model is not chosen) or (there and model is not chosen):
                button.grid()
            else:
                button.grid_remove()
        self.error.configure(text=downloads.error)
        self.error.grid() if downloads.error else self.error.grid_remove()
        card = self.master.master
        if isinstance(card, Card):
            card.refit()
        if running:
            self._job = self.after(TICK_MS, self._show)

    def destroy(self) -> None:
        if self._job is not None:
            self.after_cancel(self._job)
            self._job = None
        super().destroy()


class DictationWindow:
    """What the user changes here is saved when they leave the window."""

    def __init__(
        self,
        ui: Any,
        polish: bool,
        set_polish: Callable[[bool], None],
        on_closed: Callable[[], None],
        check: Callable[[speech.Polishing], Optional[BaseException]],
    ) -> None:
        self._ui, self._set_polish, self._on_closed, self._check = ui, set_polish, on_closed, check
        kit, px = ui.kit, ui.px
        width, pad = px(WIDTH), (px(18), px(16))
        self.top, frame = ui.window("Dictation settings", self.close)

        left, right = kit.frame(frame), kit.frame(frame)
        left.grid(row=0, column=0, sticky="nw")
        right.grid(row=0, column=1, sticky="nw", padx=(px(16), 0))

        def card(column: tk.Frame, title: str) -> Card:
            box = Card(column, kit, width, pad)
            box.pack(pady=(px(16) if len(column.winfo_children()) > 1 else 0, 0))
            box.body.columnconfigure(0, weight=1)
            kit.label(box.body, title, "title", k.TEXT).grid(row=0, column=0, sticky="w")
            return box

        box = card(left, "Speech model")
        self.models = ModelList(box.body, ui, box.inner_width)
        self.models.grid(row=1, column=0, sticky="ew", pady=(px(12), 0))

        words = card(left, "Your words")
        kit.label(words.body, WORDS_TEXT, "small", k.MUTED, wraplength=words.inner_width).grid(
            row=1, column=0, sticky="w", pady=(px(4), px(10)))
        list_well, self.words = kit.field(
            words.body,
            lambda parent: tk.Text(parent, height=8, width=10, wrap="none", undo=True,
                                   font=kit.fonts["input"], padx=0, pady=0),
            (px(12), px(10)), stretch=True)
        list_well.grid(row=2, column=0, sticky="ew")
        self._had = speech.words()
        self.words.insert("1.0", "\n".join(self._had))

        box = card(right, "Polish with AI")
        body, inner = box.body, box.inner_width
        kit.label(body, POLISH_TEXT, "small", k.MUTED, wraplength=inner).grid(
            row=1, column=0, sticky="w", pady=(px(4), px(14)))
        self.polish = tk.BooleanVar(self.top, polish)
        Switch(body, kit, "Polish my dictation", self.polish, self._switched).grid(
            row=2, column=0, sticky="w")
        saved = speech.polishing()
        self._key = saved.key
        self.fields = {}
        for at, (name, label, text, mask) in enumerate((
            ("address", "Address of the service", saved.address, ""),
            ("model", "Model", saved.model, ""),
            ("key", "Key", "", "\u2022"),
        )):
            kit.label(body, label, "body", k.BODY).grid(
                row=3 + 2 * at, column=0, sticky="w", pady=(px(14), px(6)))
            well, entry = kit.field(
                body, lambda parent, mask=mask: tk.Entry(parent, font=kit.fonts["input"], show=mask),
                (px(12), px(9)), stretch=True)
            well.grid(row=4 + 2 * at, column=0, sticky="ew")
            entry.insert(0, text)
            self.fields[name] = entry
        # Two lines high from the start, so that the window keeps its size.
        self.note = kit.label(body, KEY_SAVED if self._key else KEY_MISSING, "small", k.MUTED,
                              wraplength=inner, height=2, anchor="nw")
        self.note.grid(row=9, column=0, sticky="w", pady=(px(8), 0))
        Button(body, kit, "Test", self._test).grid(row=10, column=0, sticky="w", pady=(px(8), 0))

        Button(frame, kit, "Done", self.close, "primary").grid(
            row=1, column=0, columnspan=2, sticky="e", pady=(px(20), 0))
        self.top.update_idletasks()  # the cards know their heights now, and the columns end level
        self.words.configure(pady=max(0, right.winfo_reqheight() - left.winfo_reqheight()) / 2)
        list_well.refit()
        words.refit()
        self.top.bind("<Escape>", lambda _event: self.close())
        if polish and not self._key:
            self.fields["key"].focus_set()

    def _typed(self) -> speech.Polishing:
        values = {name: entry.get().strip() for name, entry in self.fields.items()}
        standard = speech.Polishing()
        return speech.Polishing(values["address"] or standard.address,
                                values["model"] or standard.model, values["key"] or self._key)

    def _switched(self) -> None:
        self._save()
        self._set_polish(bool(self.polish.get()))
        if self.polish.get() and not self._key:
            self.fields["key"].focus_set()

    def _save(self) -> None:
        typed = speech.clean_words(self.words.get("1.0", "end").split("\n"))
        now = speech.words()
        if typed != self._had:
            # "Remember spelling" may have added a word while this window was open.
            self._had = typed + [word for word in now if word not in self._had]
            speech.save_words(self._had)
        service = self._typed()
        if service != speech.polishing():
            speech.save_polishing(service)
            self._key = service.key

    def _test(self) -> None:
        self._save()
        service = self._typed()
        if not service.key:
            self.note.configure(text=KEY_MISSING, fg=k.ERROR)
            self.fields["key"].focus_set()
            return
        self.note.configure(text=TESTING, fg=k.MUTED)

        def work() -> None:
            problem = self._check(service)
            self._ui.post(lambda: self._tested(problem))

        threading.Thread(target=work, name="passport-polish-test", daemon=True).start()

    def _tested(self, problem: Optional[BaseException]) -> None:
        if self.top.winfo_exists():
            self.note.configure(text=problem_text(problem) if problem else WORKS,
                                fg=k.ERROR if problem else k.OK)

    def close(self) -> None:
        try:
            self._save()
        except OSError as exc:
            print(f"config_error {type(exc).__name__}", flush=True)
        self.top.destroy()
        self._on_closed()


__all__ = ["DictationWindow", "ModelList", "problem_text"]
