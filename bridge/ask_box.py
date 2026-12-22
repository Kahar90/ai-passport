"""The box people type a question in: it grows with the text, up to a few lines.

A big paste shows as a short marker, such as "[Pasted text, 412 lines]", and is
put back when the question is sent. Windows needs many seconds to lay out one
long line of text or emoji, and nobody can read it in a small box anyway.
"""

from __future__ import annotations

import re
import time
import tkinter as tk
from typing import Any, Callable, Dict, Optional, Sequence

MAX_LINES = 6
PASTE_CHARS = 3000
PASTE_LINES = 40
# Backspace in an empty box means something else, but not at the end of a run
# of Backspaces that emptied it.
EMPTY_SECONDS = 0.6
# What a question can't hold. Line breaks and tabs are fine.
_CONTROL = re.compile("[\x00-\x08\x0b-\x1f\x7f\ud800-\udfff]")


def clean_paste(text: str) -> str:
    return _CONTROL.sub("", text.replace("\r\n", "\n").replace("\r", "\n"))


def paste_marker(text: str, number: int = 1) -> str:
    lines = text.count("\n") + 1
    size = f"{lines:,} lines" if lines > 1 else f"{len(text):,} characters"
    return f"[Pasted text{f' {number}' if number > 1 else ''}, {size}]"


class AskBox(tk.Text):
    """``on_change`` runs after each edit, ``on_height`` when the number of lines changed."""

    def __init__(
        self,
        parent: tk.Misc,
        on_change: Callable[[], None],
        on_height: Callable[[], None],
        waiting_color: str,
        **style: Any,
    ) -> None:
        super().__init__(parent, height=1, wrap="word", undo=True, maxundo=200, **style)
        self._on_change = on_change
        self._on_height = on_height
        self._colors = (str(self.cget("foreground")), waiting_color)
        self._pastes: Dict[str, str] = {}
        self._width = 0
        # Earlier requests, the newest first, and what Backspace in an empty box does.
        self.recent: Callable[[], Sequence[str]] = tuple
        self.on_backspace: Callable[[], None] = lambda: None
        self._recalled: Optional[int] = None
        self._recalled_shown = ""
        self._draft = ""
        self._backspace_down = False
        self._emptied = 0.0
        self.bind("<Up>", lambda _event: self._recall(1))
        self.bind("<Down>", lambda _event: self._recall(-1))
        self.bind("<BackSpace>", self._backspace)
        self.bind("<KeyRelease-BackSpace>", self._backspace_up)
        self.bind("<<Modified>>", self._modified)
        self.bind("<<Paste>>", self._paste)
        self.bind("<Configure>", self._resized)
        self.bind("<Shift-Return>", self._new_line)
        self.bind("<Tab>", lambda _event: self._leave(self.tk_focusNext()))
        self.bind("<Shift-Tab>", lambda _event: self._leave(self.tk_focusPrev()))
        self.bind("<MouseWheel>", self._wheel)

    @property
    def shown(self) -> str:
        return self.get("1.0", "end-1c")

    @property
    def value(self) -> str:
        """The question, with every pasted text in its place."""
        text = self.shown
        if not self._pastes:
            return text
        marks = "|".join(re.escape(mark) for mark in self._pastes)
        return re.sub(marks, lambda match: self._pastes[match[0]], text)

    def clear(self) -> None:
        state = self.cget("state")
        self.configure(state="normal")
        self.delete("1.0", "end")
        self.edit_reset()
        self._pastes.clear()
        self._recalled = None
        self.configure(state=state)
        self._fit()

    def put(self, text: str) -> None:
        """Show ``text`` instead of what is there, with the cursor behind it."""
        self.delete("1.0", "end")
        self._pastes.clear()
        self.paste_text(text)

    def _recall(self, step: int) -> Optional[str]:
        """Up goes to an older request and Down back, as in a terminal."""
        if self.cget("state") != "normal":
            return None
        browsing = self._recalled is not None and self.shown == self._recalled_shown
        if step > 0:
            if self._rows("1.0", "insert"):
                return None  # there are lines above to go to
            wanted = self._recalled + 1 if browsing else 0
        elif not browsing or self._rows("insert", "end-1c"):
            return None
        else:
            wanted = self._recalled - 1
        recent = self.recent()
        if wanted >= len(recent):
            return "break" if browsing else None
        if not browsing:
            self._draft = self.value
        self.put(recent[wanted] if wanted >= 0 else self._draft)
        self._recalled = wanted if wanted >= 0 else None
        self._recalled_shown = self.shown
        return "break"

    def _rows(self, start: str, end: str) -> int:
        counted = self.count(start, end, "displaylines")
        return (counted[0] if isinstance(counted, tuple) else counted) or 0

    def _backspace(self, _event: Any = None) -> Optional[str]:
        held, self._backspace_down = self._backspace_down, True
        if self.shown:
            self._emptied = time.monotonic()
            return None
        if not held and time.monotonic() - self._emptied > EMPTY_SECONDS:
            self.on_backspace()
        return "break"

    def _backspace_up(self, _event: Any = None) -> None:
        self._backspace_down = False

    def set_waiting(self, waiting: bool) -> None:
        self.configure(
            state="disabled" if waiting else "normal", foreground=self._colors[bool(waiting)]
        )

    def paste_text(self, text: str) -> None:
        text = clean_paste(text)
        if not text or self.cget("state") != "normal":
            return
        if len(text) > PASTE_CHARS or text.count("\n") >= PASTE_LINES:
            number = 1
            while (mark := paste_marker(text, number)) in self._pastes:
                number += 1
            self._pastes[mark] = text
            text = mark
        self.edit_separator()
        if self.tag_ranges("sel"):
            self.delete("sel.first", "sel.last")
        self.insert("insert", text)
        self.edit_separator()
        self.see("insert")

    def _paste(self, _event: Any = None) -> str:
        try:
            self.paste_text(self.clipboard_get())
        except tk.TclError:
            pass  # empty, or a picture
        return "break"

    def _new_line(self, _event: Any = None) -> str:
        if self.cget("state") == "normal":
            self.insert("insert", "\n")
            self.see("insert")
        return "break"

    @staticmethod
    def _leave(target: Any) -> str:
        if target is not None:
            target.focus_set()
        return "break"

    def _wheel(self, event: Any) -> Optional[str]:
        if self.yview() == (0.0, 1.0):
            return None  # let the conversation scroll
        self.yview_scroll(-1 if event.delta > 0 else 1, "units")
        return "break"

    def _modified(self, _event: Any = None) -> None:
        if self.edit_modified():
            self.edit_modified(False)
            self._on_change()
            self._fit()

    def _resized(self, event: Any) -> None:
        if event.width != self._width:
            self._width = event.width
            self._fit()

    def _fit(self) -> None:
        """Take as many lines as the text needs once it is laid out."""
        if self.winfo_width() <= 1:
            return
        lines = self._rows("1.0", "end-1c") + 1
        height = max(1, min(MAX_LINES, lines))
        if height != int(self.cget("height")):
            self.configure(height=height)
            self._on_height()
        if lines <= MAX_LINES:
            self.yview_moveto(0.0)


__all__ = ["AskBox", "clean_paste", "paste_marker"]
