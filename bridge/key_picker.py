"""The window where the user presses the keys that shall start a dictation."""

from __future__ import annotations

import tkinter as tk
from typing import Any, Callable, FrozenSet, Optional

from . import chord, kit as k
from .kit import Button, Card

WIDTH = 396
# The Copilot key can open its own window while it is pressed here. The news about the key and
# about that window come in any order, so wait this long before the other window gets the keys.
AWAY_MS = 150
ASK = "Press the key you want to hold while you talk. Several keys together work too."
LISTENING = "Listening. The Fn key can't be used. Esc closes this window."
AWAY = "Click this window, then press the key."
SAVED = "Saved. Hold it and talk, then let go. Press it twice quickly to talk hands-free."


class KeyPicker:
    """While it listens, no other app gets a key, so the Windows key opens nothing."""

    def __init__(
        self,
        ui: Any,
        current: str,
        record: Callable[[Optional[Callable[[FrozenSet[int], bool], None]]], None],
        choose: Callable[[str], None],
        on_closed: Callable[[], None],
    ) -> None:
        self._ui, self._record, self._choose, self._on_closed = ui, record, choose, on_closed
        self._listening = False
        self._pressing = False  # some keys are down, so the user is not done choosing
        self._done = False
        kit, px = ui.kit, ui.px
        width = px(WIDTH)
        self.top, frame = ui.window("Dictation key", self.close)
        kit.label(frame, "Choose your dictation key", "title", k.TEXT).grid(
            row=0, column=0, sticky="w")
        kit.label(frame, ASK, "body", k.MUTED, wraplength=width).grid(
            row=1, column=0, sticky="w", pady=(px(4), 0))
        card = Card(frame, kit, width, (px(18), px(22)))
        card.grid(row=2, column=0, sticky="w", pady=(px(20), 0))
        card.body.columnconfigure(0, weight=1)
        self.shown = kit.label(card.body, chord.name_of(current) or "None", "title", k.MUTED)
        self.shown.grid(row=0, column=0)
        card.refit()
        # Two lines high from the start, so that the window keeps its size.
        self.note = kit.label(frame, "\n", "small", k.MUTED, wraplength=width, height=2, anchor="nw")
        self.note.grid(row=3, column=0, sticky="w", pady=(px(12), 0))
        foot = kit.frame(frame)
        foot.grid(row=4, column=0, sticky="e", pady=(px(16), 0))
        self.again = Button(foot, kit, "Choose another", self._listen)
        self.finish = Button(foot, kit, "Cancel", self.close)
        self.finish.grid(row=0, column=1)
        self.top.bind("<Escape>", lambda _event: self.close())
        self.top.bind("<FocusIn>", lambda _event: self.top.after_idle(self._follow_focus))
        self.top.bind("<FocusOut>", lambda _event: ui.root.after(AWAY_MS, self._follow_focus))
        self._listen()

    def _follow_focus(self) -> None:
        """Another app is in front: the keys are its own again, after a press that began here."""
        if self._done or self._pressing or not self.top.winfo_exists():
            return
        focus = self.top.focus_displayof()
        here = focus is not None and focus.winfo_toplevel() is self.top
        if here and not self._listening:
            self._listen()
        elif not here and self._listening:
            self._stop()
            self.note.configure(text=AWAY, fg=k.MUTED)

    def _listen(self) -> None:
        self._listening, self._pressing, self._done = True, False, False
        self.again.grid_remove()
        self.finish.set_text("Cancel")
        self.note.configure(text=LISTENING, fg=k.MUTED)
        self._record(lambda keys, up: self._ui.post(lambda: self._heard(keys, up)))

    def _stop(self) -> None:
        if self._listening:
            self._listening = False
            self._record(None)

    def _heard(self, keys: FrozenSet[int], up: bool) -> None:
        if not self._listening:
            return
        self._pressing = not up
        if not keys or keys == {chord.ESCAPE}:  # no key for a long time, or Esc
            if up:
                self.close()
            return
        spec = chord.spec_of(keys)
        problem = chord.problem(spec)
        self.shown.configure(text=chord.name_of(spec), fg=k.TEXT)
        if not up:
            self.note.configure(text=LISTENING, fg=k.MUTED)
        elif problem:
            self.note.configure(text=problem, fg=k.ERROR)
            self.top.after_idle(self._follow_focus)
        else:
            self._stop()
            self._done = True
            self._choose(spec)
            self.note.configure(text=SAVED, fg=k.OK)
            self.finish.set_text("Done")
            self.again.grid(row=0, column=0, padx=(0, self._ui.px(8)))

    def close(self) -> None:
        self._stop()
        self.top.destroy()
        self._on_closed()


__all__ = ["KeyPicker"]
