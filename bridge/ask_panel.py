"""Ask Passport answer panel: pure state model, geometry, and Tk window."""

from __future__ import annotations

import ctypes
import io
import math
import os
import re
import sys
import threading
import time
import tkinter as tk
import tkinter.font as tkfont
import unicodedata
import webbrowser
from dataclasses import dataclass, replace
from typing import Any, Callable, Dict, List, Optional, Tuple
from urllib.parse import urlsplit

from .ask import (
    AnswerBlock,
    AskConversation,
    AskImage,
    AskResult,
    AskSource,
    AskTurn,
    answer_blocks,
    answer_spans,
    plain_answer,
)
from . import controls
from .ask_box import AskBox
from .guide import classify_follow_up, guide_state
from .overlay import (
    SUPERSAMPLE,
    _GWL_EXSTYLE,
    _IS_WINDOWS,
    _SW_SHOWNOACTIVATE,
    _WS_EX_NOACTIVATE,
    _WS_EX_TOOLWINDOW,
    _WS_EX_TOPMOST,
    _mix_color,
    _rgb,
    _user32,
    _work_area,
    enable_dpi_awareness,
)
from .doing import for_how_long
from .veil import Veil

_GCL_STYLE, _CS_VREDRAW, _CS_HREDRAW = -26, 1, 2
PANEL_MARGIN = 12
WDA_EXCLUDEFROMCAPTURE = 0x00000011
ERROR_TEXT = "Couldn't get an answer. Try again."
ACTIVITY_TEXT = {
    "working": "Working on it\u2026",
    "starting": "Hermes is starting. This can take half a minute\u2026",
    "drawing": "Drawing it on your screen\u2026",
    "waiting": "Hermes needs your OK. Open Hermes Desktop to answer.",
}
REPLACE_ERROR_TEXT = "Couldn't replace the selection. Answer copied."
REPLACE_NOT_COPIED_TEXT = "Couldn't replace the selection."
STOPPED_TEXT = "This answer was stopped."
INSERT_ERROR_TEXT = "Couldn't type it there. Answer copied."
INSERT_NOT_COPIED_TEXT = "Couldn't type it there."
REPLACE_ERRORS = frozenset(
    (REPLACE_ERROR_TEXT, REPLACE_NOT_COPIED_TEXT, INSERT_ERROR_TEXT, INSERT_NOT_COPIED_TEXT)
)


def may_retry(error: Optional[str]) -> bool:
    """Try again sends the last question once more, which doesn't help after these."""
    return error is not None and error not in REPLACE_ERRORS and not error.startswith("Passport heard no words")


MODES = frozenset(("closed", "compact", "expanded"))
NOTICE_TEXT = "Select some text first, then press Ctrl+Alt+/."
STARTING_TEXT = "Passport is still starting."
NEXT_STEP_TEXT = "Next step"
CHECK_STEP_TEXT = "Check step"
PRESSED_TEXT = "I clicked it"
HANDS_FREE_TEXT = "Hands-free\u2026"
HANDS_FREE_STOP_TEXT = "Stop"

ICON_FAMILIES = ("Segoe Fluent Icons", "Segoe MDL2 Assets")
ICON_GLYPHS = {
    "expand": "\ue740",
    "collapse": "\ue73f",
    "close": "\ue8bb",
    "typed": "\ue765",
    "area": "\ue7a8",
}
SYMBOL_GLYPHS = {
    "expand": "\u2922",
    "collapse": "\u2921",
    "close": "\u00d7",
    "typed": "\u2328",
    "area": "\u2702",
}

CARD_BG = "#142036"
CARD_BORDER = "#2a3a55"
DIVIDER = "#37445c"
TITLE_TEXT = "#ffffff"
SOURCE_TEXT = "#b9c9df"
QUESTION_TEXT = "#b9dfff"
ANSWER_TEXT = "#edf2fa"
MUTED_TEXT = "#b5c6dd"
QUOTE_TEXT = "#8fa3c0"
BADGE_BG = "#e11d48"
BADGE_TEXT = "#ffffff"
SCOPE_BG = "#22344f"
SCOPE_TEXT = "#9fb4d1"
PRIMARY_BG = "#e0edff"
PRIMARY_TEXT = "#142036"
SECONDARY_BG = "#293b57"
SECONDARY_TEXT = "#e2ecff"
ICON_TEXT = "#becbde"
ICON_HOVER = "#ffffff"
INPUT_BG = "#20314b"
INPUT_BORDER = "#425677"
INPUT_FOCUS = "#638cfb"
INPUT_TEXT = "#ffffff"
INPUT_PLACEHOLDER = "#8191ab"
SELECT_BG = "#31538a"
WAVE = "#88ebca"
HINT_DOT = "#6be3b6"
ERROR = "#ffc688"
SCREEN_CHIP_BORDER = "#94d9ff"
BLOCK_BG = "#0d1728"
BLOCK_LINE = "#24354f"
BLOCK_HEAD = "#b9dfff"

COMPACT_WIDTH = 440
EXPANDED_WIDTH = 420
NOTICE_WIDTH = 320
COMPACT_ANSWER_MAX = 320
OPEN_FADE_MS = 200
HEIGHT_ANIM_MS = 260
MORPH_ANIM_MS = 280
CLOSE_FADE_MS = 120
COPIED_MS = 1200
# Lines per notch of the mouse wheel, as in most Windows apps.
WHEEL_LINES = 3
# Below the 32767 pixels Windows can draw, with room for questions and dividers.
MAX_TALK_PX = 28000
NOTICE_MS = 2500
ANSWER_FADE_MS = 240
SLIDE_PX = 8
QUOTE_CHARS = 90
ANIM_FPS = 60
WAVE_FPS = 30
WAVE_BARS = 5
SEND_RETRY_MS = 200
EARLIER_TALKS = 3
CLICK_POLL_MS = 30
LONG_LINE = 600  # letters
CODE_LINES = 500
CODE_CHARS = 20000
TABLE_CELLS = 400
TABLE_CHARS = 10000
CELL_CHARS = 1000
DROP_TIP = "Ask about nothing in particular \u00b7 Backspace"
AREA_TIP = "Add a part of the screen \u00b7 Ctrl+Shift+S"
WAITING_TEXT = "Enter sends your next question after this answer"
QUEUED_TEXT = "Sends after this answer \u00b7 Esc to close"


@dataclass(frozen=True)
class PanelView:
    mode: str = "closed"
    conversation: Optional[AskConversation] = None
    pending: Optional[str] = None
    pending_typed: bool = False
    # The other text or screen area that the pending question is about.
    about: Optional[AskConversation] = None
    earlier: Tuple[AskConversation, ...] = ()  # talks about other texts, oldest first
    busy: bool = False
    error: Optional[str] = None
    copied: bool = False
    listening: bool = False
    notice: Optional[str] = None
    replacing: bool = False
    hands_free: Optional[str] = None
    hands_free_hint: Optional[str] = None
    scope_label: Optional[str] = None
    partial: str = ""
    activity: Optional[str] = None  # "working" with a tool, or "waiting" for the user
    step: str = ""  # what it is working on: "Searching the web: ..."
    context: str = ""  # what a typed question will use: "Excel \u00b7 B4:F28"
    kept: bool = False  # the talk changed what it is about, so the typed words stay

    def __post_init__(self) -> None:
        if self.mode not in MODES:
            raise ValueError("panel mode must be closed, compact or expanded")

    @property
    def latest_turn(self) -> Optional[AskTurn]:
        if self.conversation is None or not self.conversation.turns:
            return None
        return self.conversation.turns[-1]

    @property
    def can_replace(self) -> bool:
        turn = self.latest_turn
        return bool(
            self.conversation is not None
            and self.conversation.editable
            and turn is not None
            and turn.mode == "answer"
        )

    @property
    def can_use(self) -> str:
        """What Ctrl+Enter does with the answer: "replace", "insert", "copy" or nothing."""
        turn, conversation = self.latest_turn, self.conversation
        if turn is None or turn.mode != "answer" or self.busy or turn.guide is not None:
            return ""
        if self.can_replace and conversation.text:
            return "replace"
        # Pasted into Excel, an answer about cells would land on those cells.
        return "insert" if conversation.window and not conversation.original_text else "copy"

    @property
    def placeholder(self) -> str:
        if self.conversation is None or not self.conversation.turns:
            if (
                self.conversation is not None
                and getattr(self.conversation, "image", None) is not None
            ):
                return "Ask about this area\u2026"
            if self.conversation is not None and not self.conversation.text:
                return "Ask anything\u2026"
            return "Ask about the selection\u2026"
        return "Ask a follow-up\u2026"


def source_sites(
    sources: Any, limit: int = 3
) -> List[Tuple[str, str]]:
    try:
        count = int(limit)
    except (TypeError, ValueError):
        return []
    if count <= 0:
        return []
    sites: List[Tuple[str, str]] = []
    try:
        items = list(sources or ())
    except TypeError:
        return []
    for source in items:
        url = getattr(source, "url", None)
        if not isinstance(url, str) or not url:
            continue
        try:
            host = urlsplit(url).hostname or ""
        except ValueError:
            host = ""
        if host.lower().startswith("www."):
            host = host[4:]
        label = host or getattr(source, "title", None) or url
        if not isinstance(label, str) or not label:
            label = url
        sites.append((label, url))
        if len(sites) >= count:
            break
    return sites


def sources_text(sites: List[Tuple[str, str]]) -> str:
    names = [name for name, _url in sites if isinstance(name, str) and name]
    if not names:
        return ""
    return "Sources: " + " \u00b7 ".join(names)


def thumbnail_size(
    size: Any, max_width: int, max_height: int = 96
) -> Optional[Tuple[int, int]]:
    try:
        width, height = int(size[0]), int(size[1])
        max_w, max_h = int(max_width), int(max_height)
    except (TypeError, ValueError, IndexError, KeyError):
        return None
    if width <= 0 or height <= 0 or max_w <= 0 or max_h <= 0:
        return None
    scale = min(max_w / float(width), max_h / float(height), 1.0)
    return max(1, int(round(width * scale))), max(1, int(round(height * scale)))


def _unpack(event: Any) -> Tuple[Optional[str], Any]:
    if isinstance(event, str):
        return event, None
    if (
        isinstance(event, (tuple, list))
        and len(event) == 2
        and isinstance(event[0], str)
    ):
        return event[0], event[1]
    return None, None


def _other_text(new: Optional[AskConversation], old: Optional[AskConversation]) -> bool:
    """True when the two talks are about a different selection or screen area."""
    return new is not None and old is not None and (
        new.original_text != old.original_text or new.image is not old.image
    )


def reduce(view: PanelView, event: Any) -> PanelView:
    kind, payload = _unpack(event)
    if kind == "open":
        conversation = payload if isinstance(payload, AskConversation) else None
        return PanelView(
            mode="compact", conversation=conversation, scope_label=view.scope_label
        )
    if kind == "notice":
        message = payload.strip() if isinstance(payload, str) else ""
        return PanelView(
            mode="compact",
            notice=message or NOTICE_TEXT,
            scope_label=view.scope_label,
        )
    if kind == "close":
        return PanelView()
    if kind == "scope":
        label = payload.strip() if isinstance(payload, str) else ""
        return replace(view, scope_label=label or None)
    if view.mode == "closed":
        return view
    if kind == "hands_free":
        if isinstance(payload, (tuple, list)) and len(payload) == 2:
            status, hint = payload
        else:
            status, hint = payload, None
        return replace(
            view,
            hands_free=status if isinstance(status, str) and status else None,
            hands_free_hint=hint if isinstance(hint, str) and hint else None,
        )
    if kind == "typed_submit":
        if view.busy or not isinstance(payload, str):
            return view
        question = payload.strip()
        if not question:
            return view
        return replace(
            view,
            pending=question,
            pending_typed=True,
            about=view.about if view.error and view.pending == question else None,
            partial="",
            activity=None,
            busy=True,
            replacing=False,
            listening=False,
            error=None,
            copied=False,
            hands_free=None,
            hands_free_hint=None,
        )
    if kind == "voice_started":
        if view.conversation is None:
            return view
        return replace(
            view,
            pending=None,
            busy=True,
            replacing=False,
            listening=True,
            error=None,
            copied=False,
            hands_free=None,
            hands_free_hint=None,
        )
    if kind == "stream":
        if view.busy and view.pending and isinstance(payload, str):
            if payload.rstrip() == view.partial.rstrip():
                return view  # an empty line between two steps is no news
            return replace(view, partial=payload, activity=None)
        return view
    if kind == "activity":
        activity, step = payload if isinstance(payload, tuple) else (payload, "")
        if not view.busy or (view.activity == activity and step in ("", view.step)):
            return view  # between two steps the last one stays up
        return replace(view, activity=activity, step=step)
    if kind == "thinking":
        if not isinstance(payload, str):
            return view
        question = payload.strip()
        if not question:
            return view
        return replace(
            view,
            pending=question,
            pending_typed=view.busy and view.pending_typed and view.pending == question,
            about=view.about if view.busy and view.pending == question else None,
            partial="",
            activity=None,
            busy=True,
            replacing=False,
            listening=False,
            error=None,
            copied=False,
            hands_free_hint=None,
        )
    if kind == "replace_started":
        if view.busy or not view.can_replace:
            return view
        return replace(
            view,
            busy=True,
            replacing=True,
            listening=False,
            error=None,
            copied=False,
            hands_free=None,
            hands_free_hint=None,
        )
    if kind == "about":
        other = isinstance(payload, AskConversation) and _other_text(payload, view.conversation)
        return replace(view, about=payload if other else None)
    if kind == "answered":
        conversation = (
            payload if isinstance(payload, AskConversation) else view.conversation
        )
        earlier, old = view.earlier, view.conversation
        if old is not None and old.turns and _other_text(conversation, old):
            earlier = (*earlier, old)[-EARLIER_TALKS:]
        return replace(
            view,
            conversation=conversation,
            context=view.context if not _other_text(conversation, old) else "",
            kept=False,
            earlier=earlier,
            about=None,
            pending=None,
            partial="",
            activity=None,
            busy=False,
            replacing=False,
            listening=False,
            error=None,
            copied=False,
            hands_free_hint=None,
        )
    if kind == "context":
        return replace(view, context=payload if isinstance(payload, str) else "")
    if kind == "changed":
        if not isinstance(payload, AskConversation):
            return view
        return replace(view, conversation=payload, kept=True)
    if kind == "insert_failed":
        return replace(
            view, error=INSERT_NOT_COPIED_TEXT if payload is False else INSERT_ERROR_TEXT, copied=False
        )
    if kind == "replace_failed":
        return replace(
            view,
            busy=False,
            replacing=False,
            listening=False,
            error=REPLACE_NOT_COPIED_TEXT if payload is False else REPLACE_ERROR_TEXT,
            copied=False,
            hands_free_hint=None,
        )
    if kind == "failed":
        message = payload.strip() if isinstance(payload, str) else ""
        return replace(
            view,
            activity=None,
            busy=False,
            replacing=False,
            listening=False,
            error=message or ERROR_TEXT,
            copied=False,
            hands_free=None,
            hands_free_hint=None,
        )
    if kind == "expand":
        if view.conversation is None:
            return view
        return replace(view, mode="expanded")
    if kind == "compact":
        if view.mode == "expanded":
            return replace(view, mode="compact")
        return view
    if kind == "copy_done":
        flag = payload if isinstance(payload, bool) else True
        if flag and view.latest_turn is None:
            return view
        return replace(view, copied=flag)
    return view


_AMOUNT = re.compile(r"^[^A-Za-z0-9]{0,3}(?:USD|IDR|EUR|SGD|Rp)?\s?-?[\d.,]+\s?(?:%|[A-Za-z]{1,4})?$")


def right_to_left(text: str) -> str:
    """Tell Windows that this line starts at the right, whatever its first and last words are."""

    return f"\u202b{text}\u202c"


def shown_question(question: str, whole: bool = False) -> str:
    """The start of a long question, so a pasted page never pushes the answer off the screen."""

    lines, letters = (12, 1200) if whole else (4, 280)
    kept = "\n".join(question.split("\n")[:lines])
    if len(kept) > letters:
        kept = kept[:letters].rsplit(None, 1)[0]
    return question if len(kept) >= len(question.rstrip()) else kept.rstrip() + "\u2026"


def has_right_to_left(text: str) -> bool:
    return any("\u0590" <= letter <= "\u08ff" or "\ufb1d" <= letter <= "\ufefc" for letter in text)


def reads_right_to_left(text: str) -> bool:
    """Whether the first letter belongs to a right-to-left script."""

    for letter in text:
        kind = unicodedata.bidirectional(letter)
        if kind in ("R", "AL"):
            return True
        if kind == "L":
            return False
    return False


def answer_lines(text: str) -> List[Tuple[Tuple[str, bool], ...]]:
    """The words of an answer line by line, each as (text, bold) runs."""

    lines: List[List[Tuple[str, bool]]] = [[]]
    for run, bold in answer_spans(text):
        for number, piece in enumerate(run.split("\n")):
            if number:
                lines.append([])
            lines[-1].append((piece, bold))
    return [tuple(line) for line in lines]


def wrap_words(text: str, measure: Callable[[str], int], room: int) -> List[str]:
    """Break a line where a text box would. A word longer than a row keeps its own row."""

    rows: List[str] = []
    row = ""
    for word in text.split(" "):
        longer = f"{row} {word}" if row else word
        if row.strip() and measure(longer) > room:
            rows.append(row)
            longer = word
        row = longer
    rows.append(row)
    return rows


def shown_block(block: AnswerBlock) -> Tuple[AnswerBlock, str]:
    """The part of a long block to draw, and what to say about the rest.

    Windows draws nothing of a window over 32767 pixels, and thousands of table
    cells take seconds. Copy still has the whole block.
    """

    if block.kind == "table":
        rows, letters = [], 0
        most = max(10, TABLE_CELLS // len(block.rows[0]))
        for row in block.rows[: most + 1]:
            rows.append(tuple(cell if len(cell) <= CELL_CHARS else cell[:CELL_CHARS] + "\u2026" for cell in row))
            letters += sum(map(len, rows[-1]))
            if letters > TABLE_CHARS and len(rows) > 1:
                break
        more = len(block.rows) - len(rows)
        return replace(block, rows=tuple(rows)), (
            f"{more:,} more row{'s' * (more > 1)}. Copy has them all." if more else ""
        )
    lines = block.text.split("\n")
    kept = "\n".join(lines[:CODE_LINES])
    more = max(0, len(lines) - CODE_LINES)
    if len(kept) > CODE_CHARS:
        return replace(block, text=kept[:CODE_CHARS] + "\u2026"), "This goes on. Copy has it all."
    return replace(block, text=kept), (
        f"{more:,} more line{'s' * (more > 1)}. Copy has them all." if more else ""
    )


def wrap_points(text: str, measure: Callable[[str], int], room: int) -> List[int]:
    """Where the rows after the first one start, with too long words cut to fit."""

    points: List[int] = []
    start = 0
    for word in re.finditer(r"\S+\s*|\s+", text):
        if word.start() > start and measure(text[start:word.end()].rstrip()) > room:
            start = word.start()
            points.append(start)
        while measure(text[start:min(word.end(), start + 1000)].rstrip()) > room:
            least, most = 1, min(word.end() - start, 1000)
            while least < most:
                middle = (least + most + 1) // 2
                if measure(text[start : start + middle]) > room:
                    most = middle - 1
                else:
                    least = middle
            if start + least >= word.end():
                break
            start += least
            points.append(start)
    return points


def table_widths(
    cells: List[List[int]], room: int, least: int, words: Optional[List[int]] = None
) -> Optional[List[int]]:
    """Give short columns what they need and share the rest between the long ones.

    ``words`` holds the longest word of each column. Without room for those,
    words and amounts would break in the middle, so there is no answer.
    """

    wanted = [max(column) + 1 for column in zip(*cells)]
    longest = [min(word + 1, room * 2 // 5) for word in words or [0] * len(wanted)]
    least = min(least, max(1, room // max(1, len(wanted))))
    widths = [min(want, max(least, word)) for want, word in zip(wanted, longest)]
    room -= sum(widths)
    if room < 0 and words is not None:
        return None
    waiting = sorted(range(len(wanted)), key=lambda column: wanted[column] - widths[column])
    while waiting and room > 0:
        share = room // len(waiting)
        column = waiting.pop(0)
        more = min(wanted[column] - widths[column], share)
        widths[column] += more
        room -= more
    widths[wanted.index(max(wanted))] += max(0, room)
    return widths


def _clamp(value: int, low: int, high: int) -> int:
    if high < low:
        return low
    return min(max(value, low), high)


def place_compact(
    pointer: Tuple[int, int],
    size: Tuple[int, int],
    work_area: Tuple[int, int, int, int],
    margin: int,
) -> Tuple[int, int, int, int]:
    width = max(0, int(size[0]))
    height = max(0, int(size[1]))
    left, top, right, bottom = (int(value) for value in work_area)
    pointer_x, pointer_y = int(pointer[0]), int(pointer[1])
    gap = max(0, int(margin))
    x = pointer_x + gap
    y = pointer_y + gap
    if y + height > bottom - gap:
        y = pointer_y - gap - height
    x_low = left + gap
    x_high = right - gap - width
    if x_high < x_low:
        x = left
    else:
        x = _clamp(x, x_low, x_high)
    y_low = top + gap
    y_high = bottom - gap - height
    if y_high < y_low:
        y = top
    else:
        y = _clamp(y, y_low, y_high)
    return x, y, width, height


def place_anchored(
    rect: Tuple[int, int, int, int],
    size: Tuple[int, int],
    work_area: Tuple[int, int, int, int],
    margin: int,
    bottom_anchored: bool,
) -> Tuple[int, int, int, int]:
    """Resize an open panel in place: keep x and the edge nearest the pointer.

    Following the pointer on every update made the panel jump when the user
    clicked into it to type a follow-up.
    """
    x, y, _old_width, old_height = (int(value) for value in rect)
    width = max(0, int(size[0]))
    height = max(0, int(size[1]))
    left, top, right, bottom = (int(value) for value in work_area)
    gap = max(0, int(margin))
    if bottom_anchored:
        y = y + old_height - height
    x = _clamp(x, left + gap, right - gap - width)
    y = _clamp(y, top + gap, bottom - gap - height)
    return x, y, width, height


def place_expanded(
    size: Tuple[int, int],
    work_area: Tuple[int, int, int, int],
    margin: int = PANEL_MARGIN,
) -> Tuple[int, int, int, int]:
    requested_width = max(0, int(size[0]))
    left, top, right, bottom = (int(value) for value in work_area)
    gap = max(0, int(margin))
    available_width = max(0, (right - left) - 2 * gap)
    width = min(requested_width, available_width) if available_width else 0
    height = max(0, (bottom - top) - 2 * gap)
    x = right - gap - width
    if x < left + gap:
        x = left + gap
    y = top + gap
    return x, y, width, height


def _valid_rect(value: Any) -> Optional[Tuple[int, int, int, int]]:
    if not isinstance(value, (tuple, list)) or len(value) != 4:
        return None
    parts: List[int] = []
    for item in value:
        if isinstance(item, bool) or not isinstance(item, (int, float)):
            return None
        parts.append(int(round(item)))
    left, top, right, bottom = parts
    if right <= left or bottom <= top:
        return None
    return left, top, right, bottom


def _overlap_area(
    first: Tuple[int, int, int, int],
    second: Tuple[int, int, int, int],
) -> int:
    width = max(0, min(first[2], second[2]) - max(first[0], second[0]))
    height = max(0, min(first[3], second[3]) - max(first[1], second[1]))
    return width * height


def place_guide(
    size: Tuple[int, int],
    work_area: Tuple[int, int, int, int],
    margin: int,
    target: Optional[Tuple[int, int, int, int]] = None,
    caption: Optional[Tuple[int, int, int, int]] = None,
) -> Tuple[int, int, int, int]:
    """Anchor a guide panel bottom-right and flip it only when it hides a cue."""
    width = max(0, int(size[0]))
    height = max(0, int(size[1]))
    left, top, right, bottom = (int(value) for value in work_area)
    gap = max(0, int(margin))
    x_right = right - gap - width
    if x_right < left + gap:
        x_right = left + gap
    y_bottom = bottom - gap - height
    if y_bottom < top + gap:
        y_bottom = top + gap
    default = (x_right, y_bottom, width, height)
    obstacles = [
        rect for rect in (_valid_rect(target), _valid_rect(caption)) if rect is not None
    ]

    def edges(rect: Tuple[int, int, int, int]) -> Tuple[int, int, int, int]:
        x, y, rect_width, rect_height = rect
        return x, y, x + rect_width, y + rect_height

    if not obstacles or not any(
        _overlap_area(edges(default), rect) > 0 for rect in obstacles
    ):
        return default
    x_left = left + gap
    y_top = top + gap
    candidates = (
        (x_left, y_bottom, x_left + width, y_bottom + height),
        (x_left, y_top, x_left + width, y_top + height),
        (x_right, y_top, x_right + width, y_top + height),
    )
    best: Optional[Tuple[int, int, int, int]] = None
    best_score: Optional[Tuple[int, int]] = None
    for index, candidate in enumerate(candidates):
        overlap = sum(_overlap_area(candidate, rect) for rect in obstacles)
        if overlap == 0:
            return candidate[0], candidate[1], width, height
        score = (overlap, index)
        if best_score is None or score < best_score:
            best = (candidate[0], candidate[1], width, height)
            best_score = score
    return best or default


def ease_settle(progress: float) -> float:
    """Starts from rest and lands softly, as a critically damped spring does."""
    clamped = min(1.0, max(0.0, float(progress)))
    return (1.0 - (1.0 + 8.0 * clamped) * math.exp(-8.0 * clamped)) / (1.0 - 9.0 * math.exp(-8.0))


def next_frame_delay_ms(
    start: float, now: float, duration_ms: float, fps: int = ANIM_FPS
) -> int:
    elapsed_ms = max(0.0, (now - start) * 1000.0)
    frame_ms = 1000.0 / max(1, int(fps))
    frame = int(math.floor(elapsed_ms / frame_ms + 0.5))
    end = start + max(0.0, float(duration_ms)) / 1000.0
    deadline = min(end, start + (frame + 1) * frame_ms / 1000.0)
    return max(1, int(math.ceil((deadline - now) * 1000.0)))


def wave_delay_ms(start: float, now: float, fps: int = WAVE_FPS) -> int:
    elapsed = max(0.0, now - start)
    frame = int(math.floor(elapsed * max(1, int(fps)) + 0.5))
    deadline = start + (frame + 1) / max(1, int(fps))
    return max(1, int(math.ceil((deadline - now) * 1000.0)))


def wave_heights(
    elapsed: float,
    bars: int = WAVE_BARS,
    rate: float = 1.6,
    phase: float = 0.0,
    low: float = 0.22,
    high: float = 1.0,
) -> Tuple[float, ...]:
    heights = []
    count = max(1, int(bars))
    for index in range(count):
        angle = 2.0 * math.pi * rate * elapsed + phase - index * 0.85
        value = 0.5 + 0.5 * math.sin(angle)
        heights.append(low + (high - low) * value)
    return tuple(heights)


def selection_quote(
    text: str,
    limit: int = QUOTE_CHARS,
    measure: Optional[Callable[[str], int]] = None,
    width: Optional[int] = None,
) -> str:
    collapsed = " ".join(str(text or "").split())
    if limit > 0 and len(collapsed) > limit:
        quote = collapsed[:limit].rstrip() + "\u2026"
    else:
        quote = collapsed
    if measure is None or width is None or width <= 0:
        return quote
    if measure(quote) <= width:
        return quote
    ellipsis = "\u2026"
    if measure(ellipsis) > width:
        return ""
    low, high = 0, len(quote) - 1
    while low < high:
        middle = (low + high + 1) // 2
        if measure(quote[:middle].rstrip() + ellipsis) <= width:
            low = middle
        else:
            high = middle - 1
    return quote[:low].rstrip() + ellipsis


def _animations_enabled() -> bool:
    if not _IS_WINDOWS:
        return True
    try:
        enabled = ctypes.c_int(1)
        if _user32.SystemParametersInfoW(0x1042, 0, ctypes.byref(enabled), 0):
            return bool(enabled.value)
    except Exception:
        pass
    return True


def _empty(frame: tk.Misc) -> None:
    """Destroy a frame's children; Tk keeps the old size unless asked to shrink."""
    for child in list(frame.winfo_children()):
        child.destroy()
    try:
        frame.configure(width=1, height=1)
    except tk.TclError:
        pass


def _mouse_buttons_down() -> bool:
    try:
        return any(_user32.GetAsyncKeyState(vk) & 0x8000 for vk in (0x01, 0x02, 0x04))
    except Exception:
        return False


def _cursor_pos() -> Optional[Tuple[int, int]]:
    class _Point(ctypes.Structure):
        _fields_ = [("x", ctypes.c_long), ("y", ctypes.c_long)]

    point = _Point()
    try:
        if not _user32.GetCursorPos(ctypes.byref(point)):
            return None
    except Exception:
        return None
    return point.x, point.y


def _fine_timer(on: bool) -> None:
    """Tk timers follow the 15.6 ms system tick; 1 ms lets animation frames hit 60 fps."""
    if not _IS_WINDOWS:
        return
    try:
        winmm = ctypes.windll.winmm
        (winmm.timeBeginPeriod if on else winmm.timeEndPeriod)(1)
    except Exception:
        pass


if _IS_WINDOWS:
    try:
        _user32.SetForegroundWindow.argtypes = [ctypes.c_void_p]
    except Exception:
        pass


_WM_SETREDRAW = 0x000B
_redraw_user32: Any = None
if _IS_WINDOWS:
    try:
        _redraw_user32 = ctypes.WinDLL("user32")
        _redraw_user32.SendMessageW.argtypes = [
            ctypes.c_void_p,
            ctypes.c_uint,
            ctypes.c_size_t,
            ctypes.c_ssize_t,
        ]
        _redraw_user32.SendMessageW.restype = ctypes.c_ssize_t
    except Exception:
        _redraw_user32 = None


def _set_redraw(hwnd: Optional[int], on: bool) -> None:
    """Hold painting while Tk rebuilds the panel (WM_SETREDRAW)."""
    if _redraw_user32 is None or not hwnd:
        return
    try:
        _redraw_user32.SendMessageW(hwnd, _WM_SETREDRAW, 1 if on else 0, 0)
    except Exception:
        pass


def _dwm_flush() -> None:
    """Wait for the next desktop composition so a repaint gets a whole frame."""
    if not _IS_WINDOWS:
        return
    try:
        ctypes.windll.dwmapi.DwmFlush()
    except Exception:
        pass


def _repaint_now(top: tk.Misc) -> None:
    """Redraw every widget that shows, at once.

    Tk answers WM_PAINT by queueing Expose events and drawing later, so after a
    frozen rebuild the window would show old pixels mixed with new ones for a
    frame or two. Exposing each widget and running the idle redraws paints the
    new layout in one pass. Windows asks for the rest when it scrolls into view.
    """
    call = top.tk.call
    try:
        top.update_idletasks()  # settle geometry first so nothing moves after paint
    except tk.TclError:
        return
    # A window that still grows shows more soon, so the edges of the outer one don't count.
    stack = [(str(top), 0, 0, 1 << 15, 1 << 15)]
    while stack:
        path, left, upper, right, lower = stack.pop()
        try:
            size, x, y = str(call("winfo", "geometry", path)).split("+", 2)
            width, height = map(int, size.split("x"))
            if path != str(top):
                x, y = int(x), int(y)
                left, upper, right, lower = left - x, upper - y, right - x, lower - y
            left, upper, right, lower = max(0, left), max(0, upper), min(width, right), min(height, lower)
            if right <= left or lower <= upper or not call("winfo", "ismapped", path):
                continue
            call(
                "event", "generate", path, "<Expose>",
                "-x", left, "-y", upper, "-width", right - left, "-height", lower - upper,
            )
            inside = top.tk.splitlist(call("winfo", "children", path))
        except (tk.TclError, ValueError):
            continue
        stack.extend((child, left, upper, right, lower) for child in inside)
    try:
        top.update_idletasks()
    except tk.TclError:
        pass


def _new_thread(previous: PanelView, view: PanelView) -> bool:
    """True when the panel now shows a different selection or screen area."""
    if view.conversation is not None and previous.conversation is None:
        return True
    return _other_text(view.conversation, previous.conversation)


def _keep_pixels(top: tk.Toplevel) -> None:
    """Stop Windows from repainting a whole Tk window for every pixel it grows.

    Tk registers its window classes with CS_HREDRAW and CS_VREDRAW, which cost over
    20 ms a frame. Tk's widgets already redraw themselves when their own size changes."""
    if not _IS_WINDOWS:
        return
    client = int(top.winfo_id())
    for handle in (client, int(_user32.GetParent(client) or 0)):
        if handle:
            hwnd = ctypes.c_void_p(handle)
            style = _user32.GetClassLongW(hwnd, _GCL_STYLE)
            _user32.SetClassLongW(hwnd, _GCL_STYLE, style & ~(_CS_VREDRAW | _CS_HREDRAW))


class _Editor(tk.BaseWidget):
    """A second, hidden view of a read-only text box, to change its words.

    Making the box itself writable for a moment lays all of it out again.
    """

    def __init__(self, box: tk.Text) -> None:
        self.box = box
        tk.BaseWidget._setup(self, box.master, {})
        self.tk.call(box._w, "peer", "create", self._w, "-state", "normal")

    def insert(self, index: str, words: str, *tags: Any) -> None:
        self.tk.call((self._w, "insert", index, words) + tags)

    def window_create(self, index: str, **options: Any) -> None:
        self.box.window_create(index, **options)

    def delete(self, start: str, end: str) -> None:
        self.tk.call(self._w, "delete", start, end)


class _Answer:
    """An answer in its text box. New words change only the lines that differ."""

    def __init__(self, box: tk.Text, holder: tk.Frame, row: tk.Frame, width: int) -> None:
        self.box, self.holder, self.row, self.width = box, holder, row, width
        self.pieces: List[Any] = []  # the lines, tables and code it is made of
        self.lines: List[int] = []  # how many lines of the box each piece takes
        self.windows: List[Any] = []  # and its table or code
        self.rows: List[int] = []  # the rows on the screen, of the pieces measured so far
        self.rows_width = 0
        self.room = 0  # the height of the box itself; more than shows while words come in
        self.growing = False
        self.editor: Optional[_Editor] = None

    def change(
        self,
        pieces: List[Any],
        put: Callable[[Any, Any], Tuple[int, Any]],
        grow: Callable[[Any, Any], bool] = lambda _window, _piece: False,
    ) -> bool:
        """Show these pieces. ``put`` adds one at the end and says how many lines it took.
        ``grow`` turns the table or code of a piece into that of the next, if it can."""
        same = 0
        for old, new in zip(self.pieces, pieces):
            if old is not new and old != new:
                break
            same += 1
        if same == len(self.pieces) == len(pieces):
            return False
        if same < len(self.pieces) and same < len(pieces) and self.windows[same] is not None:
            if grow(self.windows[same], pieces[same]):
                self.pieces[same] = pieces[same]
                same += 1
                if same == len(self.pieces) == len(pieces):
                    return True
        target: Any = self.box
        cut = same < len(self.pieces)
        if self.pieces:
            target = self.editor = self.editor or _Editor(self.box)
            for window in self.windows[same:]:
                if window is not None:
                    window.destroy()
            if cut:
                start = f"{1 + sum(self.lines[:same])}.0"
                # The line break before it stays for the next piece, if there is one.
                target.delete(start + " - 1c" if same == len(pieces) and same else start, "end-1c")
        for kept in (self.pieces, self.lines, self.windows, self.rows):
            del kept[same:]
        for number, piece in enumerate(pieces[same:], same):
            if number and (number > same or not cut):
                target.insert("end", "\n")
            lines, window = put(target, piece)
            self.pieces.append(piece)
            self.lines.append(lines)
            self.windows.append(window)
        return True

    def count_rows(self) -> int:
        """The rows of the answer on the screen. Only new pieces are counted again."""
        width = self.box.winfo_width()
        if width != self.rows_width:
            self.rows, self.rows_width = [], width
        line = 1 + sum(self.lines[:len(self.rows)])
        for number in range(len(self.rows), len(self.pieces)):
            after = line + self.lines[number]
            last = number == len(self.pieces) - 1
            counted = self.box.count(f"{line}.0", "end-1c" if last else f"{after}.0 - 1c", "displaylines")
            counted = counted[0] if isinstance(counted, tuple) else counted
            self.rows.append((counted or 0) + 1)
            line = after
        return max(1, sum(self.rows))


class _PanelGuard:
    """Keep the panel passive until the input is clicked or the hotkey opens it."""

    def __init__(self) -> None:
        self._handles: List[int] = []
        self._wrapper: Optional[int] = None

    @property
    def wrapper(self) -> Optional[int]:
        return self._wrapper

    def attach(self, top: tk.Toplevel) -> None:
        if not _IS_WINDOWS:
            return
        try:
            client = int(top.winfo_id())
            parent = int(_user32.GetParent(client) or 0)
        except Exception:
            return
        self._handles = [hwnd for hwnd in (parent, client) if hwnd]
        self._wrapper = parent or client or None
        if self._wrapper:
            try:
                _user32.SetWindowDisplayAffinity(self._wrapper, WDA_EXCLUDEFROMCAPTURE)
            except Exception:
                pass
        for hwnd in self._handles:
            try:
                exstyle = int(_user32.GetWindowLongPtrW(hwnd, _GWL_EXSTYLE) or 0)
                _user32.SetWindowLongPtrW(
                    hwnd,
                    _GWL_EXSTYLE,
                    exstyle | _WS_EX_NOACTIVATE | _WS_EX_TOOLWINDOW | _WS_EX_TOPMOST,
                )
            except Exception:
                continue

    def set_activate(self, allowed: bool) -> None:
        if not _IS_WINDOWS:
            return
        for hwnd in self._handles:
            try:
                exstyle = int(_user32.GetWindowLongPtrW(hwnd, _GWL_EXSTYLE) or 0)
                if allowed:
                    exstyle &= ~_WS_EX_NOACTIVATE
                else:
                    exstyle |= _WS_EX_NOACTIVATE
                _user32.SetWindowLongPtrW(hwnd, _GWL_EXSTYLE, exstyle)
            except Exception:
                continue

    def _hwnd(self, top: tk.Toplevel) -> int:
        if self._wrapper:
            return self._wrapper
        try:
            return int(_user32.GetParent(top.winfo_id()) or top.winfo_id())
        except Exception:
            return 0

    def show_no_activate(self, top: tk.Toplevel) -> None:
        if not _IS_WINDOWS:
            try:
                top.deiconify()
            except Exception:
                pass
            return
        hwnd = self._hwnd(top)
        if not hwnd:
            return
        try:
            self.set_activate(False)
            _user32.ShowWindow(hwnd, _SW_SHOWNOACTIVATE)
            _user32.SetWindowPos(
                hwnd, -1, 0, 0, 0, 0, 0x0002 | 0x0001 | 0x0010 | 0x0040
            )
        except Exception:
            pass

    def activate(self, top: tk.Toplevel) -> None:
        if not _IS_WINDOWS:
            try:
                top.deiconify()
                top.focus_force()
            except Exception:
                pass
            return
        hwnd = self._hwnd(top)
        if not hwnd:
            return
        try:
            self.set_activate(True)
            _user32.ShowWindow(hwnd, 5)
            _user32.SetForegroundWindow(hwnd)
        except Exception:
            pass

    def reassert_topmost(self) -> None:
        if not _IS_WINDOWS:
            return
        hwnd = self._wrapper
        if not hwnd:
            return
        try:
            _user32.SetWindowPos(hwnd, -1, 0, 0, 0, 0, 0x0002 | 0x0001 | 0x0010)
        except Exception:
            pass

    def restore(self) -> None:
        if not _IS_WINDOWS:
            return
        for hwnd in self._handles:
            try:
                exstyle = int(_user32.GetWindowLongPtrW(hwnd, _GWL_EXSTYLE) or 0)
                _user32.SetWindowLongPtrW(
                    hwnd,
                    _GWL_EXSTYLE,
                    exstyle & ~(_WS_EX_NOACTIVATE | _WS_EX_TOOLWINDOW),
                )
            except Exception:
                continue
        self._handles = []
        self._wrapper = None

    def handles(self) -> Tuple[int, ...]:
        return tuple(self._handles)


class AskPanel:
    """Tk panel driven only by PanelView; actions leave through on_action."""

    _anim_id: Optional[str] = None
    _fade_id: Optional[str] = None
    _wave_id: Optional[str] = None
    _fine = False  # the 1 ms timer of Windows
    _glyphs: Dict[str, str] = SYMBOL_GLYPHS

    def __init__(
        self,
        root: tk.Misc,
        on_action: Callable[[str, Any], None],
        scale: Optional[float] = None,
    ) -> None:
        self._root = root
        self._on_action = on_action
        if scale is None:
            scale = float(root.winfo_fpixels("1i")) / 96.0
        self._scale = max(0.75, float(scale))
        self._view = PanelView()
        self._top: Optional[tk.Toplevel] = None
        self._body: Optional[tk.Frame] = None
        self._content: Optional[tk.Frame] = None
        self._guard = _PanelGuard()
        self._animations = _animations_enabled()
        self._anim: Optional[Dict[str, Any]] = None
        self._wave_canvas: Optional[tk.Canvas] = None
        self._wave_bars: List[Tuple[int, float]] = []
        self._wave_bar_width = 3.0
        self._wave_height = 1.0
        self._wave_start = 0.0
        self._wave_rate = 1.6
        self._busy_since: Optional[float] = None
        self._busy_with: Optional[str] = None
        self._step_label: Optional[Tuple[tk.Label, str, int, Optional[str]]] = None  # with its words, room and time
        self._copy_id: Optional[str] = None
        self._click_id: Optional[str] = None
        self._buttons_down = False
        self._notice_id: Optional[str] = None
        self._fade_start: Optional[float] = None
        self._veil: Optional[Veil] = None
        self._visible = False
        self._alpha = 0.0
        self._rect: Optional[Tuple[int, int, int, int]] = None
        self._target_rect: Optional[Tuple[int, int, int, int]] = None
        self._avoid_target: Optional[Tuple[int, int, int, int]] = None
        self._docked = False
        # Rect and edge the open compact panel resizes around; None follows the pointer.
        self._anchor: Optional[Tuple[Tuple[int, int, int, int], bool]] = None
        self._entry: Optional[AskBox] = None
        self.recent: Callable[[], Any] = tuple  # earlier requests, the newest first
        self._drop_button: Optional[tk.Label] = None
        self._tip: Optional[str] = None  # what the icon under the pointer does
        self._hint: Optional[tk.Label] = None
        self._height_id: Optional[str] = None
        self._entry_conversation: Any = None
        self._newest_row: Any = None
        self._scroll_held: Optional[int] = None  # where the user scrolled the talk to
        self._scroll_thread: Optional[str] = None
        self._input_frame: Optional[tk.Frame] = None
        self._turn_canvas: Optional[tk.Canvas] = None
        self._panel_content: Optional[tk.Frame] = None
        self._notice_content: Optional[tk.Frame] = None
        self._notice_label: Optional[tk.Label] = None
        self._notice_badge_w = 0
        self._source_label: Optional[tk.Label] = None
        self._scope_label: Optional[tk.Label] = None
        self._expand_button: Optional[tk.Label] = None
        self._close_button: Optional[tk.Label] = None
        self._quote_label: Optional[tk.Label] = None
        self._thumb_label: Optional[tk.Label] = None
        self._thumb_key: Any = None
        self._turns_host: Optional[tk.Frame] = None
        self._turns_key: Any = None
        # What was drawn around the coming answer, its frame, and the texts before it.
        self._pending_part: Optional[Tuple[Any, tk.Frame, int]] = None
        self._coming: Optional[Tuple[Any, _Answer]] = None  # its words so far, and the question
        self._waiting_row: Optional[tk.Frame] = None  # "Thinking" under those words
        self._actions: Optional[tk.Frame] = None
        self._actions_key: Any = None
        self._show_all: Optional[tk.Misc] = None
        self._footer: Optional[tk.Frame] = None
        self._footer_key: Any = None
        # The text in the box when Enter was pressed while Hermes was answering.
        self._send_next: Optional[str] = None
        # Says no while a spoken request is in line before a typed one.
        self.may_ask: Callable[[], bool] = lambda: True
        self.voice_waits: Callable[[], bool] = lambda: False  # behind this answer
        self._latest_answer_widget: Optional[tk.Text] = None
        self._texts: List[Tuple[tk.Text, tk.Frame, str, Optional[int]]] = []
        self._answers: Dict[str, _Answer] = {}  # by the name of the text box
        self._small_cap: Optional[int] = None  # the height of an answer on a low screen
        self._photos: Dict[Any, Any] = {}
        self._fonts: Dict[str, tkfont.Font] = {}

    def px(self, value: float) -> int:
        return int(round(float(value) * self._scale))

    def bounds(self) -> Optional[Tuple[int, int, int, int]]:
        return self._rect if self._visible else None

    def _ensure_window(self) -> None:
        if self._top is not None:
            return
        top = tk.Toplevel(self._root)
        top.withdraw()
        top.overrideredirect(True)
        top.configure(bg=CARD_BG)
        try:
            top.wm_attributes("-topmost", True)
        except tk.TclError:
            pass
        try:
            top.wm_attributes("-toolwindow", True)
        except tk.TclError:
            pass
        body = tk.Frame(top, bg=CARD_BG)
        body.pack(fill="both", expand=True)
        body.pack_propagate(False)
        self._top = top
        self._body = body
        self._fonts = self._build_fonts(top)
        top.update_idletasks()
        _keep_pixels(top)
        self._guard.attach(top)
        self._apply_dwm(top)
        top.bind("<Escape>", self._on_escape)
        top.bind("<Control-Return>", self._on_use)
        top.bind("<Control-Shift-KeyPress-S>", self._on_area)
        top.bind("<Control-Shift-KeyPress-s>", self._on_area)

    def _apply_dwm(self, top: tk.Toplevel) -> None:
        if not _IS_WINDOWS:
            return
        try:
            top.update_idletasks()
            client = int(top.winfo_id())
            parent = int(_user32.GetParent(client) or 0)
            hwnd = parent or client
            if not hwnd:
                return
            dwmapi = ctypes.windll.dwmapi
            dwmapi.DwmSetWindowAttribute.argtypes = [
                ctypes.c_void_p,
                ctypes.c_uint,
                ctypes.c_void_p,
                ctypes.c_uint,
            ]
            dwmapi.DwmSetWindowAttribute.restype = ctypes.c_long
            pref = ctypes.c_int(2)
            dwmapi.DwmSetWindowAttribute(
                hwnd, 33, ctypes.byref(pref), ctypes.sizeof(pref)
            )
            red, green, blue = _rgb(CARD_BORDER)
            color = ctypes.c_int(red | (green << 8) | (blue << 16))
            dwmapi.DwmSetWindowAttribute(
                hwnd, 34, ctypes.byref(color), ctypes.sizeof(color)
            )
        except Exception:
            pass

    def _build_fonts(self, top: tk.Toplevel) -> Dict[str, tkfont.Font]:
        families = set(tkfont.families(root=top))
        if "Segoe UI Semibold" in families:
            strong_family, strong_weight = "Segoe UI Semibold", "normal"
        else:
            strong_family, strong_weight = "Segoe UI", "bold"
        answer_family = (
            "Segoe UI Variable Text"
            if "Segoe UI Variable Text" in families
            else "Segoe UI"
        )
        symbol_family = "Segoe UI Symbol" if "Segoe UI Symbol" in families else "Segoe UI"
        # Windows' own icon font draws the header and question icons. Without
        # it, the panel falls back to plain symbols in Segoe UI Symbol.
        icon_family = next(
            (name for name in ICON_FAMILIES if name in families), None
        )
        self._glyphs = ICON_GLYPHS if icon_family else SYMBOL_GLYPHS
        icon_family = icon_family or symbol_family
        families_map = {
            "title": (strong_family, 13, strong_weight, "roman"),
            "source": ("Segoe UI", 12, "normal", "roman"),
            "question": ("Segoe UI", 14, "normal", "roman"),
            "answer": (answer_family, 15, "normal", "roman"),
            "answer_strong": (answer_family, 15, "bold", "roman"),
            "code": ("Cascadia Mono" if "Cascadia Mono" in families else "Consolas", 13, "normal", "roman"),
            "cell": (answer_family, 13, "normal", "roman"),
            # Segoe UI Variable has no Arabic or Hebrew. Windows then borrows another
            # font word by word, which puts the words in the wrong order.
            "answer_rtl": ("Segoe UI", 15, "normal", "roman"),
            "answer_strong_rtl": ("Segoe UI", 15, "bold", "roman"),
            "cell_rtl": ("Segoe UI", 13, "normal", "roman"),
            "cell_head": (strong_family, 12, strong_weight, "roman"),
            "muted": ("Segoe UI", 12, "normal", "roman"),
            "quote": ("Segoe UI", 12, "normal", "italic"),
            "badge": (strong_family, 10, strong_weight, "roman"),
            "button": (strong_family, 12, strong_weight, "roman"),
            "input": ("Segoe UI", 14, "normal", "roman"),
            "glyph": (icon_family, 13, "normal", "roman"),
            "icon": (icon_family, 11, "normal", "roman"),
            "tiny": (icon_family, 8, "normal", "roman"),
        }
        fonts = {}
        for name, (family, size, weight, slant) in families_map.items():
            fonts[name] = tkfont.Font(
                root=top,
                family=family,
                size=-max(1, self.px(size)),
                weight=weight,
                slant=slant,
            )
        fonts["link"] = tkfont.Font(
            root=top,
            family="Segoe UI",
            size=-max(1, self.px(12)),
            weight="normal",
            slant="roman",
            underline=True,
        )
        return fonts

    def _only_more_words(self, view: PanelView, previous: PanelView) -> bool:
        """Draw new words of the coming answer in place. False when more has to change."""
        if (
            not self._visible or not previous.partial or not view.partial or view.notice is not None
            or view.activity or previous.activity or self._coming is None or self._pending_part is None
            or replace(previous, partial=view.partial) != view
        ):
            return False
        expanded = view.mode == "expanded"
        shown = self._coming[1]
        words = view.partial if expanded else view.partial[: self._compact_max_lines() * 200]
        self._view = view
        turn = AskTurn(view.pending or "", words, typed=view.pending_typed)
        try:
            if not self._change_answer(shown, turn):
                return True
            height = str(shown.holder.cget("height"))
            self._fit_texts(self._small_cap)
            if str(shown.holder.cget("height")) != height:
                if not expanded or self._turn_canvas is None:
                    return False  # the panel grows
                self._top.update_idletasks()
                self._turn_canvas.configure(scrollregion=self._turn_canvas.bbox("all"))
                self._place_talk(self._turn_canvas)
            self._top.update_idletasks()
        except tk.TclError:
            return False
        return True

    def prepare(self) -> None:
        """Build the hidden window ahead of the first question."""
        self._ensure_window()
        self._ensure_content()
        self._ensure_input()

    def show(self, view: PanelView, activate: bool = False) -> None:
        previous = self._view
        if not activate and self._only_more_words(view, previous):
            return
        self._view = view
        if not view.busy:
            self._busy_since = None
        if view.mode == "closed":
            self._send_next = None
            self._cancel_timers()
            if self._visible:
                self._hide_animated()
            return
        self._ensure_window()
        self._cancel_timers()
        if self._visible and previous.mode == "closed":
            self._cancel_anim()
            self._finish_hide()
        first = not self._visible
        mode_changed = previous.mode not in ("closed", view.mode)
        if first or _new_thread(previous, view):
            self._anchor = None
            self._avoid_target = None
        if not self._guide_view(view):
            self._avoid_target = None
        # Freeze the client window, not the wrapper: WM_SETREDRAW on the wrapper
        # makes Tk treat the toplevel as unmapped and skip layout.
        client = 0
        if not first and self._top is not None:
            try:
                client = int(self._top.winfo_id())
            except tk.TclError:
                client = 0
        frozen = bool(client)
        if self._send_next is not None and not view.busy:
            # After an error or when a walkthrough starts, the user decides.
            if view.error is None and view.notice is None and not self._guide_view(view):
                self._root.after(1, self._send_waiting)  # not idle: drawing runs idle work
            else:
                self._send_next = None
        if frozen:
            _set_redraw(client, False)
        try:
            self._show_frame(view, previous, first, mode_changed, activate)
        finally:
            if frozen:
                _set_redraw(client, True)
                if self._top is not None:
                    _dwm_flush()
                    _repaint_now(self._top)
        if self._visible:
            self._maybe_fade_answer(view, previous)
            if view.notice is not None:
                self._notice_id = self._root.after(NOTICE_MS, self._notice_expired)
                self._cancel_copy_timer()
            elif view.copied:
                self._copy_id = self._root.after(COPIED_MS, self._copy_expired)
            if self._wave_canvas is not None and self._wave_bars:
                self._start_wave()
            if activate:
                self._focus_entry()

    def _show_frame(
        self,
        view: PanelView,
        previous: PanelView,
        first: bool,
        mode_changed: bool,
        activate: bool,
    ) -> None:
        if first and self._top is not None:
            # Map it transparent before layout: an unmapped Text has no width,
            # so the answer's display-line count (and the panel height) is wrong.
            if self._guard.wrapper is None:
                self._guard.attach(self._top)
            self._apply_dwm(self._top)
            self._alpha = 0.0
            self._set_alpha(0.0)
            self._guard.show_no_activate(self._top)
        self._build(view)
        target = self._target_rect
        if target is None or self._top is None:
            if first:
                self._finish_hide()
            return
        if first:
            slide = self.px(SLIDE_PX)
            start_rect = (target[0], target[1] + slide, target[2], target[3])
            self._rect = start_rect
            self._apply_rect(start_rect)
            self._visible = True
            self._start_click_watch()
            if activate:
                self.activate()
            if self._animations:
                self._start_anim("open", start_rect, target, OPEN_FADE_MS)
            else:
                self._rect = target
                self._apply_rect(target)
                self._alpha = 1.0
                self._set_alpha(1.0)
        else:
            if activate:
                self.activate()
            current = self._rect or target
            # A movement can be under way to an older target. It must not finish
            # there, also when the panel happens to be at the new one right now,
            # and a panel that was still fading in goes on doing so.
            fading = self._anim is not None and self._anim["kind"] == "open"
            moving = self._anim is not None and self._anim["to"] != target
            if current != target or moving:
                duration = MORPH_ANIM_MS if mode_changed else HEIGHT_ANIM_MS
                if self._animations and duration > 0:
                    self._start_anim("open" if fading else "move", current, target, duration)
                else:
                    self._rect = target
                    self._apply_rect(target)
                    self._set_alpha(1.0)
            else:
                self._apply_rect(target)
                self._set_alpha(1.0)

    def close(self) -> None:
        self._cancel_timers()
        if self._veil is not None:
            self._veil.close()
            self._veil = None
        self._cancel_anim()
        self._stop_wave()
        self._wave_canvas = None
        self._wave_bars = []
        self._set_fine(False)
        self._stop_click_watch()
        self._visible = False
        self._anchor = None
        self._avoid_target = None
        if self._top is not None:
            try:
                self._top.destroy()
            except Exception:
                pass
        self._top = None
        self._body = None
        self._content = None
        self._panel_content = None
        self._notice_content = None
        self._notice_label = None
        self._notice_badge_w = 0
        self._source_label = None
        self._scope_label = None
        self._expand_button = None
        self._close_button = None
        self._quote_label = None
        self._thumb_label = None
        self._thumb_key = None
        self._turns_host = None
        self._turns_key = None
        self._pending_part = None
        self._coming = None
        self._waiting_row = None
        self._actions = None
        self._actions_key = None
        self._footer = None
        self._footer_key = None
        self._entry = None
        self._hint = None
        self._drop_button = None
        self._tip = None
        self._entry_conversation = None
        self._input_frame = None
        self._turn_canvas = None
        self._latest_answer_widget = None
        self._texts = []
        self._answers = {}
        self._photos = {}
        self._guard.restore()

    def activate(self) -> None:
        if self._top is None:
            return
        self._guard.activate(self._top)
        self._focus_entry()

    def reassert_topmost(self) -> None:
        self._guard.reassert_topmost()

    @property
    def wrapper(self) -> Optional[int]:
        return self._guard.wrapper

    def handles(self) -> Tuple[int, ...]:
        return self._guard.handles()

    def owns_foreground(self) -> bool:
        if not _IS_WINDOWS:
            return False
        try:
            _user32.GetForegroundWindow.restype = ctypes.c_void_p
            foreground = int(_user32.GetForegroundWindow() or 0)
        except Exception:
            return False
        return bool(foreground and foreground in self._guard.handles())

    def release_focus(self) -> None:
        self._guard.set_activate(False)

    def _focus_entry(self) -> None:
        if self._top is None:
            return
        try:
            self._top.focus_force()
        except Exception:
            pass
        entry = self._entry
        if entry is None:
            return
        try:
            if str(entry.cget("state")) != "disabled":
                entry.focus_set()
        except Exception:
            pass

    def _set_alpha(self, value: float) -> None:
        self._alpha = min(1.0, max(0.0, float(value)))
        if self._top is None:
            return
        try:
            self._top.wm_attributes("-alpha", self._alpha)
        except Exception:
            pass

    def _apply_rect(self, rect: Optional[Tuple[int, int, int, int]]) -> None:
        if self._top is None or rect is None:
            return
        x, y, width, height = rect
        self._top.geometry(f"{width}x{height}+{x}+{y}")

    def dock(self, on: bool) -> None:
        """Keep the panel in the bottom right corner while a drawing has the room beside it."""
        if self._docked == on:
            return
        self._docked = on
        if on:
            self._refresh_guide_placement()

    def dock_rect(self) -> Tuple[int, int, int, int]:
        """The part of the screen a docked panel may use, as tall as the screen."""
        work = _work_area(self._top)
        view = self._view
        width = self.px(EXPANDED_WIDTH if view.mode == "expanded" else COMPACT_WIDTH)
        return work[2] - self.px(PANEL_MARGIN) - width, work[1], work[2], work[3]

    def _cornered(self, view: Optional[PanelView] = None) -> bool:
        return self._docked or self._guide_view(view)

    def _guide_view(self, view: Optional[PanelView] = None) -> bool:
        if view is None:
            view = getattr(self, "_view", None)
        turn = getattr(view, "latest_turn", None)
        return getattr(turn, "guide", None) is not None

    @staticmethod
    def _compact_guide_question(turns: Any, turn: Any) -> Tuple[Optional[str], bool]:
        guide = getattr(turn, "guide", None)
        question = getattr(turn, "question", "")
        if guide is None or classify_follow_up(question) not in ("advance", "check", "pressed"):
            return None, False
        goal = getattr(guide, "goal", "")
        if not isinstance(goal, str) or not goal.strip():
            state = guide_state(turns)
            goal = state[0] if state is not None else ""
        goal = goal.strip() if isinstance(goal, str) else ""
        return (goal if goal and goal != question.strip() else None), True

    def avoid_target(self, rect: Any) -> None:
        """Keep a visible guide panel off the confirmed target and its caption."""
        target = _valid_rect(rect)
        if not self._guide_view():
            return
        self._avoid_target = target
        if self._top is None or not self._visible:
            return
        self._refresh_guide_placement()

    def _guide_caption_rect(
        self,
        work: Tuple[int, int, int, int],
        target: Optional[Tuple[int, int, int, int]],
    ) -> Optional[Tuple[int, int, int, int]]:
        if target is None:
            return None
        view = getattr(self, "_view", None)
        turn = getattr(view, "latest_turn", None)
        guide = getattr(turn, "guide", None)
        if guide is None:
            return None
        caption = plain_answer(getattr(turn, "answer", "") or "")
        style = getattr(guide, "style", "ring")
        if not isinstance(style, str) or not style:
            style = "ring"
        step = getattr(guide, "number", 0)
        if not isinstance(step, int) or isinstance(step, bool):
            step = 0
        try:
            from .guide_ink import layout_guide

            layout = layout_guide(
                target,
                caption,
                work,
                style=style,
                step=step,
                scale=self._scale,
            )
        except Exception:
            return None
        return _valid_rect(layout.caption_rect)

    def _guide_placement(
        self,
        width: int,
        height: int,
        work: Tuple[int, int, int, int],
        margin: int,
        expanded: bool,
    ) -> Tuple[int, int, int, int]:
        target = self._avoid_target
        caption = self._guide_caption_rect(work, target)
        if not expanded:
            return place_guide((width, height), work, margin, target, caption)
        rect = place_expanded((width, height), work, margin)
        obstacles = [item for item in (target, caption) if item is not None]
        right_edge = (rect[0], rect[1], rect[0] + rect[2], rect[1] + rect[3])
        if obstacles and any(_overlap_area(right_edge, item) > 0 for item in obstacles):
            left_rect = (
                int(work[0]) + margin,
                int(work[1]) + margin,
                rect[2],
                rect[3],
            )
            left_edge = (
                left_rect[0],
                left_rect[1],
                left_rect[0] + left_rect[2],
                left_rect[1] + left_rect[3],
            )
            right_overlap = sum(_overlap_area(right_edge, item) for item in obstacles)
            left_overlap = sum(_overlap_area(left_edge, item) for item in obstacles)
            if left_overlap < right_overlap:
                rect = left_rect
        return rect

    def _refresh_guide_placement(self) -> None:
        if self._top is None or not self._visible or not self._cornered():
            return
        base = self._target_rect or self._rect
        if base is None:
            return
        work = _work_area(self._top)
        margin = self.px(PANEL_MARGIN)
        view = getattr(self, "_view", None)
        expanded = getattr(view, "mode", "compact") == "expanded"
        new_rect = self._guide_placement(
            base[2], base[3], work, margin, expanded
        )
        if new_rect == self._target_rect:
            return
        self._target_rect = new_rect
        self._anchor = (new_rect, True)
        if self._animations and self._rect is not None:
            opening = self._alpha < 1.0
            self._start_anim("open" if opening else "move", self._rect, new_rect, MORPH_ANIM_MS)
            return
        self._cancel_anim()
        self._rect = new_rect
        self._apply_rect(new_rect)
        self._set_alpha(1.0)

    def _set_fine(self, on: bool) -> None:
        if on != self._fine:
            self._fine = on
            _fine_timer(on)

    def _next_frame(self, delay: int, work: Callable[[], None]) -> str:
        """The fine timer costs battery. The click watch turns it off when nothing moves."""
        self._set_fine(True)
        return self._root.after(delay, work)

    def _cancel_anim(self) -> None:
        if self._anim_id is not None:
            try:
                self._root.after_cancel(self._anim_id)
            except Exception:
                pass
            self._anim_id = None
        self._anim = None

    def _start_anim(
        self,
        kind: str,
        from_rect: Tuple[int, int, int, int],
        to_rect: Tuple[int, int, int, int],
        duration_ms: int,
    ) -> None:
        self._cancel_anim()
        if self._top is not None:
            # Paint the first frame before the clock starts, or it swallows the motion.
            if kind == "open":
                _repaint_now(self._top)
            self._top.update_idletasks()
        start = time.monotonic()
        self._anim = {
            "kind": kind,
            "start": start,
            "from": from_rect,
            "to": to_rect,
            "ms": max(1, int(duration_ms)),
            "alpha": self._alpha,
        }
        self._tick_anim()

    def _tick_anim(self) -> None:
        self._anim_id = None
        anim = self._anim
        if anim is None:
            return
        now = time.monotonic()
        duration = float(anim["ms"])
        progress = min(1.0, max(0.0, (now - anim["start"]) * 1000.0 / duration))
        eased = ease_settle(progress)
        kind = anim["kind"]
        if kind == "fadeout":
            self._set_alpha(anim.get("from_alpha", 1.0) * (1.0 - eased))
            if progress >= 1.0:
                self._anim = None
                self._finish_hide()
                return
        else:
            from_rect = anim["from"]
            to_rect = anim["to"]
            rect = tuple(
                int(round(a + (b - a) * eased))
                for a, b in zip(from_rect, to_rect)
            )
            self._rect = rect
            self._apply_rect(rect)
            if kind == "open":
                first = float(anim["alpha"])
                self._set_alpha(first + (1.0 - first) * eased)
            if progress >= 1.0:
                self._anim = None
                if kind == "open":
                    self._set_alpha(1.0)
                return
        delay = next_frame_delay_ms(anim["start"], time.monotonic(), duration, ANIM_FPS)
        self._anim_id = self._next_frame(delay, self._tick_anim)

    def _hide_animated(self) -> None:
        self._stop_wave()
        if not self._animations or self._top is None or self._rect is None:
            self._finish_hide()
            return
        self._cancel_anim()
        start = time.monotonic()
        self._anim = {
            "kind": "fadeout",
            "start": start,
            "from": self._rect,
            "to": self._rect,
            "ms": CLOSE_FADE_MS,
            "from_alpha": self._alpha,
        }
        self._tick_anim()

    def _finish_hide(self) -> None:
        self._cancel_anim()
        self._stop_wave()
        self._set_fine(False)
        self._stop_click_watch()
        self._visible = False
        self._entry_conversation = None  # a draft doesn't outlive the panel
        self._alpha = 0.0
        self._anchor = None
        self._avoid_target = None
        if self._top is not None:
            try:
                self._top.withdraw()
            except Exception:
                pass
        self._guard.set_activate(False)

    def _cancel_copy_timer(self) -> None:
        if self._copy_id is not None:
            try:
                self._root.after_cancel(self._copy_id)
            except Exception:
                pass
            self._copy_id = None

    def _start_click_watch(self) -> None:
        """Close on a mouse press outside the panel; it never has focus to lose."""
        if not _IS_WINDOWS:
            return
        self._stop_click_watch()
        self._buttons_down = _mouse_buttons_down()
        self._click_id = self._root.after(CLICK_POLL_MS, self._tick_click_watch)

    def _stop_click_watch(self) -> None:
        if self._click_id is not None:
            try:
                self._root.after_cancel(self._click_id)
            except Exception:
                pass
            self._click_id = None

    def _stays_open(self) -> bool:
        """A click elsewhere must not throw away an answer on its way or a draft.

        Beside a drawing it may be a click on the drawing itself.
        """
        if self._cornered() or self._view.busy:
            return True
        try:
            return self._entry is not None and bool(self._entry.value.strip())
        except tk.TclError:
            return False

    def _tick_click_watch(self) -> None:
        self._click_id = None
        rect = self.bounds()
        if rect is None:
            return
        if self._anim_id is None and self._fade_id is None and self._wave_id is None:
            self._set_fine(False)
        down = _mouse_buttons_down()
        pressed = down and not self._buttons_down
        self._buttons_down = down
        if pressed:
            point = _cursor_pos()
            x, y, width, height = rect
            if point is not None and not (
                x <= point[0] < x + width and y <= point[1] < y + height
            ):
                if not self._stays_open():
                    self._on_action("close", None)
                    return
        self._click_id = self._root.after(CLICK_POLL_MS, self._tick_click_watch)

    def _cancel_timers(self) -> None:
        self._stop_wave()
        self._cancel_copy_timer()
        self._cancel_fade()
        if self._notice_id is not None:
            try:
                self._root.after_cancel(self._notice_id)
            except Exception:
                pass
            self._notice_id = None

    def _cancel_fade(self) -> None:
        if self._fade_id is not None:
            try:
                self._root.after_cancel(self._fade_id)
            except Exception:
                pass
            self._fade_id = None
        self._fade_start = None
        if self._veil is not None:
            self._veil.lift()

    def _answer_is_new(self, previous: PanelView, view: PanelView) -> bool:
        if previous.partial:
            return False
        latest = view.latest_turn
        if latest is None:
            return False
        if previous.mode == "closed" or previous.latest_turn is None:
            return True
        if previous.busy and not view.busy:
            return True
        return previous.latest_turn.answer != latest.answer

    def _maybe_fade_answer(self, view: PanelView, previous: PanelView) -> None:
        if self._latest_answer_widget is None or not self._animations or not self._answer_is_new(previous, view):
            return
        self._cancel_fade()
        if self._veil is None:
            self._veil = Veil(self._root, CARD_BG)
        self._fade_start = time.monotonic()
        self._tick_fade()

    def _answer_area(self) -> Optional[Tuple[int, int, int, int]]:
        """Where the newest answer is on the screen, inside the edges of the panel now."""
        widget, panel, top = self._latest_answer_widget, self._rect, self._top
        if widget is None or panel is None or top is None:
            return None
        holder = widget.master
        left = panel[0] + holder.winfo_rootx() - top.winfo_rootx()
        upper = panel[1] + holder.winfo_rooty() - top.winfo_rooty()
        edge = self.px(2)
        right = min(left + holder.winfo_width(), panel[0] + panel[2] - edge)
        lower = min(upper + holder.winfo_height(), panel[1] + panel[3] - edge)
        left, upper = max(left, panel[0] + edge), max(upper, panel[1] + edge)
        return left, upper, right - left, lower - upper

    def _tick_fade(self) -> None:
        self._fade_id = None
        start, veil = self._fade_start, self._veil
        if start is None or veil is None:
            return
        now = time.monotonic()
        progress = (now - start) * 1000.0 / ANSWER_FADE_MS
        try:
            area = self._answer_area() if progress < 1.0 else None
            if area is None:
                self._cancel_fade()
                return
            # The panel can still be fading in itself.
            veil.cover(area, (1.0 - ease_settle(progress)) * self._alpha)
        except tk.TclError:
            self._fade_start = None
            return
        self._fade_id = self._next_frame(next_frame_delay_ms(start, time.monotonic(), ANSWER_FADE_MS), self._tick_fade)

    def _copy_expired(self) -> None:
        self._copy_id = None
        self._on_action("copy_reset", None)

    def _notice_expired(self) -> None:
        self._notice_id = None
        if self._view.notice is not None:
            self._on_action("close", None)

    def _stop_wave(self) -> None:
        if self._wave_id is not None:
            try:
                self._root.after_cancel(self._wave_id)
            except Exception:
                pass
            self._wave_id = None

    def _drop_wave(self, region: tk.Misc) -> None:
        canvas = self._wave_canvas
        if canvas is None or not str(canvas).startswith(str(region) + "."):
            return
        self._stop_wave()
        self._wave_canvas = None
        self._wave_bars = []

    def _start_wave(self) -> None:
        if self._wave_canvas is None or not self._wave_bars:
            return
        self._stop_wave()
        self._wave_start = time.monotonic()
        self._update_wave()
        delay = wave_delay_ms(self._wave_start, time.monotonic(), WAVE_FPS)
        self._wave_id = self._next_frame(delay, self._tick_wave)

    def _tick_wave(self) -> None:
        self._wave_id = None
        if self._wave_canvas is None or not self._wave_bars:
            return
        self._update_wave()
        delay = wave_delay_ms(self._wave_start, time.monotonic(), WAVE_FPS)
        self._wave_id = self._next_frame(delay, self._tick_wave)

    def _update_wave(self) -> None:
        canvas = self._wave_canvas
        if canvas is None or not self._wave_bars:
            return
        self._show_step()
        elapsed = time.monotonic() - self._wave_start
        heights = wave_heights(elapsed, len(self._wave_bars), self._wave_rate)
        half = self._wave_height / 2.0
        minimum = max(self.px(1), self._wave_bar_width / 2.0)
        max_half = max(minimum, half - self.px(1))
        for (item, x), value in zip(self._wave_bars, heights):
            span = max(minimum, max_half * value)
            try:
                canvas.coords(
                    item,
                    round(x),
                    round(half - span),
                    round(x),
                    round(half + span),
                )
            except tk.TclError:
                return

    def _bar_canvas(
        self,
        parent: tk.Misc,
        height: int,
        bar_width: int,
        step: int,
    ) -> Tuple[tk.Canvas, int]:
        width = int(round(bar_width + step * (WAVE_BARS - 1)))
        canvas = tk.Canvas(
            parent,
            width=width,
            height=height,
            bg=CARD_BG,
            highlightthickness=0,
            bd=0,
        )
        return canvas, width

    def _make_wave(self, parent: tk.Misc, rate: float) -> tk.Canvas:
        height = max(8, self.px(18))
        bar_width = max(3, self.px(3))
        step = max(bar_width + 3, self.px(6))
        canvas, _width = self._bar_canvas(parent, height, bar_width, step)
        items = []
        middle = height / 2.0
        for index in range(WAVE_BARS):
            x = bar_width / 2.0 + index * step
            item = canvas.create_line(
                round(x),
                round(middle - bar_width),
                round(x),
                round(middle + bar_width),
                width=bar_width,
                capstyle="round",
                fill=WAVE,
            )
            items.append((item, x))
        self._wave_canvas = canvas
        self._wave_bars = items
        self._wave_bar_width = float(bar_width)
        self._wave_height = float(height)
        self._wave_rate = rate
        return canvas

    def _rounded_photo(
        self, width: int, height: int, radius: int, color: str
    ) -> Any:
        from PIL import Image, ImageDraw, ImageTk

        width = max(1, int(width))
        height = max(1, int(height))
        key = (width, height, int(radius), color)
        if key in self._photos:
            return self._photos[key]
        ss = SUPERSAMPLE
        big = Image.new("RGBA", (width * ss, height * ss), (0, 0, 0, 0))
        draw = ImageDraw.Draw(big)
        corner = max(0, min(int(radius), min(width, height) // 2)) * ss
        draw.rounded_rectangle(
            (0, 0, width * ss - 1, height * ss - 1), radius=corner, fill=color
        )
        small = big.resize((width, height), Image.LANCZOS)
        photo = ImageTk.PhotoImage(small, master=self._root)
        self._photos[key] = photo
        return photo

    def _thumbnail_photo(self, image: Any, inner_width: int) -> Any:
        from PIL import Image, ImageDraw, ImageTk

        data = getattr(image, "data", None)
        if not isinstance(data, (bytes, bytearray)) or not data:
            return None
        try:
            decoded = Image.open(io.BytesIO(bytes(data)))
            decoded.load()
            decoded = decoded.convert("RGB")
        except Exception:
            return None
        dims = thumbnail_size(decoded.size, inner_width, self.px(96))
        if dims is None:
            return None
        try:
            width, height = dims
            ss = SUPERSAMPLE
            big = decoded.resize((width * ss, height * ss), Image.LANCZOS).convert(
                "RGBA"
            )
            mask = Image.new("L", big.size, 0)
            corner = max(0, min(self.px(6), min(width, height) // 2)) * ss
            ImageDraw.Draw(mask).rounded_rectangle(
                (0, 0, big.size[0] - 1, big.size[1] - 1),
                radius=corner,
                fill=255,
            )
            out = Image.new("RGBA", big.size, (0, 0, 0, 0))
            out.paste(big, (0, 0), mask)
            ImageDraw.Draw(out).rounded_rectangle(
                (0, 0, big.size[0] - 1, big.size[1] - 1),
                radius=corner,
                outline=CARD_BORDER,
                width=ss,
            )
            small = out.resize((width, height), Image.LANCZOS)
            photo = ImageTk.PhotoImage(small, master=self._root)
            self._photos["thumbnail"] = photo
            return photo
        except Exception:
            return None

    def _badge(self, parent: tk.Misc) -> tk.Canvas:
        size = self.px(22)
        canvas = tk.Canvas(
            parent, width=size, height=size, bg=CARD_BG, highlightthickness=0, bd=0
        )
        photo = self._rounded_photo(size, size, self.px(6), BADGE_BG)
        canvas.create_image(0, 0, anchor="nw", image=photo)
        canvas.create_text(
            size / 2.0,
            size / 2.0,
            text="AP",
            font=self._fonts["badge"],
            fill=BADGE_TEXT,
        )
        return canvas

    def _icon_button(
        self,
        parent: tk.Misc,
        glyph: str,
        command: Callable[[], None],
        tip: str = "",
    ) -> tk.Label:
        def point(on: bool) -> None:
            label.configure(fg=ICON_HOVER if on else ICON_TEXT)
            if tip:
                self._tip = tip if on else None
                self._render_footer(self._view)

        label = tk.Label(
            parent,
            text=glyph,
            font=self._fonts["icon"],
            bg=parent.cget("bg"),
            fg=ICON_TEXT,
            cursor="hand2",
            padx=self.px(6),
            pady=self.px(2),
            bd=0,
        )
        label.bind("<Button-1>", lambda _event: command())
        label.bind("<Enter>", lambda _event: point(True))
        label.bind("<Leave>", lambda _event: point(False))
        return label

    def _button(
        self,
        parent: tk.Misc,
        text: str,
        kind: str,
        command: Callable[[], None],
    ) -> tk.Canvas:
        font = self._fonts["button"]
        pad_x = self.px(12)
        pad_y = self.px(8)
        width = font.measure(text) + 2 * pad_x
        height = font.metrics("linespace") + 2 * pad_y
        if kind == "primary":
            base = PRIMARY_BG
            hover = "#ffffff"
            foreground = PRIMARY_TEXT
        else:
            base = SECONDARY_BG
            hover = "#3a4d6c"
            foreground = SECONDARY_TEXT
        canvas = tk.Canvas(
            parent,
            width=width,
            height=height,
            bg=CARD_BG,
            highlightthickness=0,
            bd=0,
            cursor="hand2",
        )
        canvas.button_kind = kind
        radius = self.px(8)
        photo = self._rounded_photo(width, height, radius, base)
        hover_photo = self._rounded_photo(width, height, radius, hover)
        item = canvas.create_image(0, 0, anchor="nw", image=photo)
        canvas.create_text(
            width / 2.0,
            height / 2.0,
            text=text,
            font=font,
            fill=foreground,
        )
        canvas.bind(
            "<Enter>", lambda _event: canvas.itemconfigure(item, image=hover_photo)
        )
        canvas.bind(
            "<Leave>", lambda _event: canvas.itemconfigure(item, image=photo)
        )
        canvas.bind("<Button-1>", lambda _event: command())
        return canvas

    def _static_wave(self, parent: tk.Misc) -> tk.Canvas:
        height = max(8, self.px(14))
        bar_width = max(3, self.px(3))
        step = max(bar_width + 3, self.px(6))
        canvas, _width = self._bar_canvas(parent, height, bar_width, step)
        middle = height / 2.0
        max_half = max(2.0, middle - 1.0)
        pattern = (0.35, 0.7, 1.0, 0.7, 0.35)
        for index, factor in enumerate(pattern):
            x = bar_width / 2.0 + index * step
            half = max(bar_width / 2.0, max_half * factor)
            canvas.create_line(
                round(x),
                round(middle - half),
                round(x),
                round(middle + half),
                width=bar_width,
                capstyle="round",
                fill=WAVE,
            )
        return canvas

    def _answer_spacing(self) -> int:
        return max(1, self.px(3))

    def _answer_line_px(self) -> int:
        try:
            line = self._fonts["answer"].metrics("linespace")
        except Exception:
            line = self.px(20)
        return max(1, line + self._answer_spacing())

    def _compact_max_lines(self) -> int:
        return max(1, self.px(COMPACT_ANSWER_MAX) // self._answer_line_px())

    def _display_lines(self, widget: tk.Text, answer: str) -> int:
        try:
            count = widget.count("1.0", "end-1c", "displaylines")
            if count:
                return max(1, int(count[0]) + 1)
        except (tk.TclError, TypeError, ValueError, IndexError):
            pass
        try:
            return max(1, int(widget.index("end-1c").split(".")[0]))
        except (tk.TclError, ValueError):
            return max(1, answer.count("\n") + 1)

    def _on_answer_wheel(self, event: Any) -> str:
        widget = event.widget
        try:
            delta = int(event.delta)
        except Exception:
            return "break"
        if delta:
            try:
                before = widget.yview()
                widget.yview_scroll(-WHEEL_LINES if delta > 0 else WHEEL_LINES, "units")
                if widget.yview() == before:
                    self._on_wheel(event)  # at its edge: move the whole talk
            except tk.TclError:
                pass
        return "break"

    def _answer_height(self, widget: tk.Text, answer: str) -> int:
        """How tall the whole answer is, with its tables and code."""
        line_px = self._answer_line_px()
        if widget.window_names():
            try:
                measured = widget.count("1.0", "end", "update", "ypixels")
                return measured if isinstance(measured, int) else int(measured[0])
            except (tk.TclError, TypeError, ValueError, IndexError):
                pass
        shown = self._answers.get(str(widget))
        if shown is not None:
            try:
                return shown.count_rows() * line_px + 1
            except (tk.TclError, TypeError, ValueError):
                pass
        return self._display_lines(widget, answer) * line_px + 1

    def _fit_texts(self, cap_override: Optional[int] = None) -> None:
        line_px = self._answer_line_px()
        cap = self.px(COMPACT_ANSWER_MAX)
        if cap_override is not None:
            cap = max(line_px, min(cap, int(cap_override)))
        clipped = False
        heights = [self._answer_height(widget, answer) for widget, _h, answer, _m in self._texts]
        # Windows can't draw a window taller than 32767 pixels, so in a very long
        # talk the long answers scroll inside themselves.
        tallest = max(self.px(400), MAX_TALK_PX // max(1, len(heights)))
        long_talk = sum(heights) > MAX_TALK_PX
        for (widget, holder, _answer, max_lines), full in zip(self._texts, heights):
            height = full
            if long_talk and max_lines is None:
                height = min(full, tallest, self._talk_view_px() or tallest)
            if max_lines is not None:
                height = min(full, max_lines * line_px + 1, max(line_px, cap // line_px * line_px + 1), cap)
            height = max(line_px, height)
            cut = full > height + 1
            clipped = clipped or cut
            try:
                holder.configure(height=height)
                self._size_box(self._answers.get(str(widget)), height, cut)
            except tk.TclError:
                continue
            try:
                if cut and not widget.bind("<MouseWheel>"):
                    widget.bind("<MouseWheel>", self._on_answer_wheel)
                    widget.yview_moveto(0.0)
                elif not cut:
                    widget.unbind("<MouseWheel>")
            except tk.TclError:
                pass
        button = self._show_all
        if button is not None:
            try:
                if clipped:
                    button.pack(side="left", padx=(self.px(8), 0))
                else:
                    button.pack_forget()
            except tk.TclError:
                pass

    def _size_box(self, shown: Optional[_Answer], height: int, cut: bool) -> None:
        """Give the text box its height.

        A box draws all its lines again for each new height, so one that still gets
        words is taller than its frame, which hides the empty rest.
        """
        if shown is None:
            return
        if cut or not shown.growing:
            if shown.room:
                shown.room = 0
                shown.box.place_configure(relheight=1, height=0)
        elif height > shown.room:
            shown.room = max(MAX_TALK_PX + self.px(400), height)  # once, while it is still short
            shown.box.place_configure(relheight=0, height=shown.room)

    def _talk_view_px(self) -> int:
        """How much of the talk the expanded panel shows at once."""
        canvas = self._turn_canvas
        try:
            return int(canvas.winfo_height()) if canvas is not None else 0
        except tk.TclError:
            return 0

    def _place_talk(self, canvas: tk.Canvas) -> None:
        """Show the newest question from its top, or the end when it all fits."""
        view = self._view
        thread = (view.pending if view.busy else None) or getattr(view.latest_turn, "question", None)
        if thread != self._scroll_thread:
            self._scroll_thread = thread
            self._scroll_held = None
        bbox = canvas.bbox("all")
        total = max(1, (bbox[3] - bbox[1]) if bbox else 1)
        room = self._talk_view_px()
        top = total - room
        newest = self._newest_row
        if newest is not None:
            try:
                top = min(top, int(newest.winfo_y()))
            except tk.TclError:
                pass
        if self._scroll_held is not None:
            top = self._scroll_held
        canvas.yview_moveto(max(0, top) / total)

    def _copy_selection(self, widget: tk.Text) -> str:
        try:
            text, start, end = "", widget.index("sel.first"), widget.index("sel.last")
            while cut := widget.tag_nextrange("wrap", start, end):
                text += widget.get(start, cut[0])
                start = cut[1]
            text += widget.get(start, end)
        except tk.TclError:
            return "break"
        try:
            self._root.clipboard_clear()
            self._root.clipboard_append(text)
        except tk.TclError:
            pass
        return "break"

    def _divider(self, parent: tk.Misc) -> None:
        line = tk.Frame(parent, bg=DIVIDER, height=1)
        line.pack(fill="x", pady=self.px(8))

    def _open_source(self, url: str) -> str:
        def open_url() -> None:
            try:
                webbrowser.open(url)
            except Exception:
                pass

        try:
            threading.Thread(target=open_url, daemon=True).start()
        except Exception:
            pass
        return "break"

    def _add_sources(
        self, parent: tk.Misc, sites: List[Tuple[str, str]]
    ) -> None:
        row = tk.Frame(parent, bg=CARD_BG)
        row.pack(fill="x", pady=(self.px(4), 0))
        tk.Label(
            row,
            text="Sources: ",
            font=self._fonts["muted"],
            bg=CARD_BG,
            fg=MUTED_TEXT,
            padx=0,
            pady=0,
            bd=0,
        ).pack(side="left")
        link_font = self._fonts.get("link")
        for index, (name, url) in enumerate(sites):
            if index:
                tk.Label(
                    row,
                    text=" \u00b7 ",
                    font=self._fonts["muted"],
                    bg=CARD_BG,
                    fg=MUTED_TEXT,
                    padx=0,
                    pady=0,
                    bd=0,
                ).pack(side="left")
            link = tk.Label(
                row,
                text=name,
                font=self._fonts["muted"],
                bg=CARD_BG,
                fg=MUTED_TEXT,
                cursor="hand2",
                padx=0,
                pady=0,
                bd=0,
            )
            link.pack(side="left")
            link.bind(
                "<Button-1>", lambda _event, target=url: self._open_source(target)
            )
            if link_font is not None:
                link.bind(
                    "<Enter>",
                    lambda _event, w=link, f=link_font: w.configure(font=f),
                )
                link.bind(
                    "<Leave>",
                    lambda _event, w=link, m=self._fonts["muted"]: w.configure(font=m),
                )

    def _add_turn(
        self,
        parent: tk.Misc,
        turn: AskTurn,
        width: int,
        max_lines: Optional[int],
        question_override: Optional[str] = None,
        hide_glyph: bool = False,
    ) -> tk.Text:
        row = tk.Frame(parent, bg=CARD_BG)
        row.pack(fill="x")
        self._newest_row = row
        question_row = tk.Frame(row, bg=CARD_BG)
        question_row.pack(fill="x")
        glyph_space = 0 if hide_glyph else self.px(22)
        if turn.typed and not hide_glyph:
            glyph = tk.Label(
                question_row,
                text=self._glyphs["typed"],
                font=self._fonts["glyph"],
                bg=CARD_BG,
                fg=QUESTION_TEXT,
                padx=0,
                pady=0,
                bd=0,
                width=2,
                anchor="w",
            )
            glyph.pack(side="left", anchor="n", padx=(0, self.px(4)))
        elif not hide_glyph:
            glyph = self._static_wave(question_row)
            line = self._fonts["question"].metrics("linespace")
            middle = max(0, (line - int(glyph.cget("height"))) // 2 + self.px(1))
            glyph.pack(side="left", anchor="n", padx=(0, self.px(8)), pady=(middle, 0))
        asked = shown_question(
            question_override if question_override is not None else turn.question, max_lines is None
        )
        question = tk.Label(
            question_row,
            text=right_to_left(asked) if reads_right_to_left(asked) else asked,
            font=self._fonts["question"],
            bg=CARD_BG,
            fg=QUESTION_TEXT,
            anchor="w",
            justify="left",
            wraplength=max(1, width - glyph_space),
            padx=0,
            pady=0,
            bd=0,
        )
        question.pack(side="left", fill="x", expand=True)
        holder = tk.Frame(row, bg=CARD_BG, height=self._answer_line_px())
        holder.pack_propagate(False)
        holder.pack(fill="x", pady=(self.px(4), 0))
        answer = tk.Text(
            holder,
            bg=CARD_BG,
            fg=ANSWER_TEXT,
            font=self._fonts["answer"],
            bd=0,
            highlightthickness=0,
            relief="flat",
            wrap="word",
            width=1,
            height=1,
            padx=0,
            pady=0,
            spacing1=0,
            spacing3=self._answer_spacing(),
            spacing2=self._answer_spacing(),
            insertwidth=0,
            selectbackground=SELECT_BG,
            selectforeground="#ffffff",
        )
        answer.tag_configure("strong", font=self._fonts["answer_strong"])
        answer.tag_configure("strong_rtl", font=self._fonts["answer_strong_rtl"])
        answer.tag_configure("words_rtl", font=self._fonts["answer_rtl"])
        shown = _Answer(answer, holder, row, width)
        self._put_words(shown, turn)
        answer.configure(state="disabled")
        answer.place(x=0, y=0, relwidth=1, relheight=1)
        answer.bind("<<Copy>>", lambda _event, w=answer: self._copy_selection(w))
        self._texts.append((answer, holder, turn.answer, max_lines))
        self._answers[str(answer)] = shown
        self._add_origin(row, turn)
        return answer

    def _add_origin(self, row: tk.Frame, turn: AskTurn) -> None:
        """Where the answer comes from: web pages, or the user's screen."""
        if turn.mode == "answer":
            sites = source_sites(getattr(turn, "sources", ()))
            if sites:
                self._add_sources(row, sites)
            if getattr(turn, "used_screen", False):
                self._add_screen_chip(row, guide=getattr(turn, "guide", None) is not None)

    def _put_words(self, shown: _Answer, turn: AskTurn) -> bool:
        """Draw the lines, tables and code of an answer that are not there yet."""
        blocks = answer_blocks(turn.answer)
        typing = getattr(getattr(turn, "guide", None), "typing", "")
        if typing:
            blocks += (AnswerBlock("code", typing),)
        pieces: List[Any] = []
        for block in blocks:
            if block.kind == "text":
                pieces.extend(answer_lines(block.text))
            else:
                pieces.append(block)

        def put(target: Any, piece: Any) -> Tuple[int, Any]:
            if not isinstance(piece, AnswerBlock):
                return self._insert_line(target, shown.box, piece, shown.width)
            make = self._table_block if piece.kind == "table" else self._code_block
            window = make(shown.box, piece, shown.width)
            target.window_create("end", window=window, pady=self.px(4))
            return 1, window

        return shown.change(pieces, put, self._grow_block)

    def _font_for(self, role: str, text: str) -> tkfont.Font:
        rtl = self._fonts.get(role + "_rtl")
        return rtl if rtl is not None and has_right_to_left(text) else self._fonts[role]

    def _insert_line(self, target: Any, box: tk.Text, line: Any, width: int) -> Tuple[int, Any]:
        """Add one line of words. Says how many lines it became, and its window if it has one."""
        words = "".join(piece for piece, _bold in line)
        if reads_right_to_left(words):
            strong = all(bold for piece, bold in line if piece.strip())
            window = self._right_to_left_line(box, words, strong, width)
            target.window_create("end", window=window)
            return 1, window
        tag = "_rtl" if has_right_to_left(words) else ""
        cuts: List[int] = []
        if len(words) > LONG_LINE:
            # A text box lays out a long line again for each of its rows, which
            # takes seconds for a page without line breaks.
            bold_too = any(bold for _piece, bold in line)
            font = self._fonts[("answer_strong" if bold_too else "answer") + tag]
            cuts = wrap_points(words, font.measure, width - self.px(2))
        lines = 1 + len(cuts)
        done = 0
        for piece, bold in line:
            tags = ("strong" + tag,) if bold else ("words" + tag,) if tag else ()
            while cuts and cuts[0] <= done + len(piece):
                first = cuts.pop(0) - done
                target.insert("end", piece[:first], tags, "\n", ("wrap",))
                piece, done = piece[first:], done + first
            target.insert("end", piece, tags)
            done += len(piece)
        return lines, None

    def _right_to_left_line(self, parent: tk.Text, words: str, strong: bool, width: int) -> tk.Frame:
        """Arabic or Hebrew, wrapped here: a text box would put the words in the wrong order."""
        font = self._fonts["answer_strong_rtl" if strong else "answer_rtl"]
        frame = tk.Frame(parent, bg=CARD_BG, width=width)
        for row in wrap_words(words, font.measure, width - self.px(4)):
            tk.Label(
                frame, text=right_to_left(row), font=font, bg=CARD_BG, fg=ANSWER_TEXT,
                anchor="e", justify="right", bd=0, padx=0, pady=0,
            ).pack(fill="x", pady=(0, self._answer_spacing()))
        tk.Frame(frame, bg=CARD_BG, width=width, height=0).pack()
        self._forward_wheel(frame)
        return frame

    def _block_frame(self, parent: tk.Text, block: AnswerBlock, width: int) -> Tuple[tk.Frame, tk.Frame]:
        """A card inside the answer with its own Copy, for code and tables."""

        frame = tk.Frame(parent, bg=BLOCK_BG, width=width)
        frame.block, frame.room = block, width
        frame.pack_propagate(False)
        copy = tk.Label(
            frame, text="Copy", font=self._fonts["muted"], bg=BLOCK_BG, fg=ICON_TEXT, cursor="hand2", bd=0,
            padx=self.px(10), pady=self.px(5),
        )

        def copied(_event: Any = None) -> str:
            self._on_action("copy_part", frame.block.plain)
            copy.configure(text="\u2713 Copied", fg=WAVE)

            def reset() -> None:
                try:
                    copy.configure(text="Copy", fg=ICON_TEXT)
                except tk.TclError:
                    pass

            self._root.after(COPIED_MS, reset)
            return "break"

        copy.bind("<Button-1>", copied)
        copy.bind("<Enter>", lambda _event: copy.configure(fg=ICON_HOVER))
        copy.bind("<Leave>", lambda _event: copy.configure(fg=ICON_TEXT))
        one_line = block.kind == "code" and "\n" not in block.text
        body = tk.Frame(frame, bg=BLOCK_BG)
        if one_line:
            copy.pack(side="right", anchor="n", pady=(self.px(5), 0))
            body.pack(side="left", fill="both", expand=True, padx=(self.px(12), 0), pady=self.px(10))
        else:
            copy.pack(side="top", anchor="e")
            body.pack(side="top", fill="x", padx=self.px(12), pady=(0, self.px(10)))
        frame.body, frame.one_line = body, one_line
        frame.copy_width = copy.winfo_reqwidth() if one_line else self.px(12)
        return frame, body

    def _finish_block(self, frame: tk.Frame, body: tk.Frame) -> tk.Frame:
        self._fit_block(frame, body)
        self._round_corners(frame, self._corner_photos(self.px(8), CARD_BG, BLOCK_BG))
        self._forward_wheel(frame)
        return frame

    def _fit_block(self, frame: tk.Frame, body: tk.Frame) -> None:
        frame.update_idletasks()
        beside = body.pack_info()["side"] == "left"
        above = 0 if beside else max(
            child.winfo_reqheight() for child in frame.pack_slaves() if child is not body
        )
        frame.configure(height=body.winfo_reqheight() + self.px(20 if beside else 10) + above)

    def _grow_block(self, frame: Any, block: Any) -> bool:
        """Turn the table or code on the panel into this longer one. False when it can't."""
        if not isinstance(block, AnswerBlock) or getattr(frame, "block", None) is None:
            return False
        if frame.block.kind != block.kind or frame.fill is None or not frame.fill(block):
            return False
        frame.block = block
        self._fit_block(frame, frame.body)
        self._forward_wheel(frame)
        return True

    def _corner_photos(self, radius: int, outside: str, fill: str, border: str = "") -> List[Any]:
        key = ("corners", radius, outside, fill, border)
        if key in self._photos:
            return self._photos[key]
        from PIL import Image, ImageDraw, ImageTk

        big = Image.new("RGB", (radius * 2 * SUPERSAMPLE,) * 2, outside)
        draw = ImageDraw.Draw(big)
        draw.ellipse((0, 0, big.width - 1, big.height - 1), fill=border or fill)
        if border:
            draw.ellipse((SUPERSAMPLE, SUPERSAMPLE) + (big.width - 1 - SUPERSAMPLE,) * 2, fill=fill)
        disc = big.resize((radius * 2, radius * 2), Image.LANCZOS)
        self._photos[key] = [
            ImageTk.PhotoImage(
                disc.crop((x * radius, y * radius, (x + 1) * radius, (y + 1) * radius)), master=self._root
            )
            for x, y in ((0, 0), (1, 0), (0, 1), (1, 1))
        ]
        return self._photos[key]

    def _round_corners(self, frame: tk.Misc, photos: List[Any]) -> List[tk.Label]:
        """Lay rounded corners over the square ones of a flat frame."""
        labels = []
        for photo, (x, y, anchor) in zip(photos, ((0, 0, "nw"), (1, 0, "ne"), (0, 1, "sw"), (1, 1, "se"))):
            label = tk.Label(frame, image=photo, bd=0, padx=0, pady=0, highlightthickness=0)
            label.photo = photo
            label.place(relx=x, rely=y, anchor=anchor, bordermode="outside")
            labels.append(label)
        return labels

    def _dot(self, parent: tk.Misc, size: int, color: str) -> tk.Label:
        photo = self._rounded_photo(size, size, size // 2 + 1, color)
        label = tk.Label(parent, image=photo, bg=CARD_BG, bd=0, padx=0, pady=0, highlightthickness=0)
        label.photo = photo
        return label

    def _forward_wheel(self, widget: tk.Misc) -> None:
        widget.bind("<MouseWheel>", self._on_block_wheel)
        for child in widget.winfo_children():
            self._forward_wheel(child)

    def _on_block_wheel(self, event: Any) -> Optional[str]:
        widget = event.widget
        while widget is not None and not isinstance(widget, tk.Text):
            widget = widget.master
        if widget is None or not widget.bind("<MouseWheel>"):
            return None
        event.widget = widget
        return self._on_answer_wheel(event)

    def _code_block(self, parent: tk.Text, block: AnswerBlock, width: int) -> tk.Frame:
        frame, body = self._block_frame(parent, block, width)
        code = tk.Label(
            body, font=self._fonts["code"], bg=BLOCK_BG, fg=ANSWER_TEXT,
            justify="left", anchor="w", wraplength=max(1, width - self.px(14) - frame.copy_width),
            bd=0, padx=0, pady=0,
        )
        code.pack(fill="x")
        note = self._more_label(body, "")

        def fill(block: AnswerBlock) -> bool:
            if frame.one_line != ("\n" not in block.text):
                return False  # Copy moves from beside the code to above it
            block, more = shown_block(block)
            code.configure(text=block.text.expandtabs(4))
            note.configure(text=more)
            if more and not note.winfo_manager():
                note.pack(fill="x", pady=(self.px(8), 0))
            return True

        fill(block)
        frame.fill = fill
        return self._finish_block(frame, body)

    def _more_label(self, body: tk.Frame, text: str) -> tk.Label:
        return tk.Label(
            body, text=text, font=self._fonts["muted"], bg=BLOCK_BG, fg=BLOCK_HEAD, anchor="w", bd=0, padx=0, pady=0
        )

    def _table_block(self, parent: tk.Text, block: AnswerBlock, width: int) -> tk.Frame:
        frame, body = self._block_frame(parent, block, width)
        cells: Dict[Tuple[int, int], Tuple[tk.Label, Dict[str, Any]]] = {}
        side_by_side: Optional[bool] = None
        cards: List[Tuple[Any, List[tk.Misc]]] = []  # each row with its labels and lines
        note = self._more_label(body, "")

        def fill(block: AnswerBlock) -> bool:
            nonlocal side_by_side
            before = frame.block.rows
            if block.rows[0] != before[0] or len(block.rows) < len(before):
                return False
            (block, more, mirrored, fonts), widths = self._table_plan(block, width)
            if side_by_side not in (None, widths is not None):
                return False
            side_by_side = widths is not None
            if widths is None:
                self._fill_cards(body, block, width - self.px(26), mirrored, cards)
                last, columns = body.grid_size()[1], 2
            else:
                self._fill_cells(body, block, mirrored, fonts, widths, cells)
                last, columns = len(block.rows) * 2, len(widths)
            note.configure(text=more)
            if more and not note.winfo_manager():
                note.grid(row=last, column=0, columnspan=columns, sticky="ew", pady=(self.px(8), 0))
            return True

        fill(block)
        frame.fill = fill
        return self._finish_block(frame, body)

    def _table_plan(self, block: AnswerBlock, width: int) -> Tuple[Any, Optional[List[int]]]:
        """What to draw of a table, and the width of its columns if they fit side by side."""
        block, more = shown_block(block)
        mirrored = reads_right_to_left(" ".join(block.rows[0]))
        if mirrored:
            block = replace(block, rows=tuple(row[::-1] for row in block.rows))
        everything = " ".join(" ".join(row) for row in block.rows)
        fonts = [self._font_for("cell" if index else "cell_head", everything) for index in range(len(block.rows))]
        words = [
            max(font.measure(word) for font, cell in zip(fonts, column) for word in cell.split() or [""])
            for column in zip(*block.rows)
        ]
        widths = table_widths(
            [[font.measure(cell) for cell in row] for font, row in zip(fonts, block.rows)],
            width - self.px(26) - self.px(12) * (len(block.rows[0]) - 1),
            self.px(48),
            words,
        )
        return (block, more, mirrored, fonts), widths

    def _fill_cells(
        self, body: tk.Frame, block: AnswerBlock, mirrored: bool, fonts: List[Any], widths: List[int],
        cells: Dict[Tuple[int, int], Tuple[tk.Label, Dict[str, Any]]],
    ) -> None:
        """Draw a table, or what is new in it. ``cells`` has the labels that are there."""
        gap = self.px(12)
        amounts = {
            column for column, column_cells in enumerate(zip(*block.rows[1:]))
            if any(column_cells) and all(not cell or _AMOUNT.match(cell) for cell in column_cells)
        }
        drawn = max((index for index, _column in cells), default=-1)
        for index, row in enumerate(block.rows):
            for column, cell in enumerate(row):
                number = mirrored or column in amounts
                look = {
                    "text": cell, "font": fonts[index], "justify": "right" if number else "left",
                    "anchor": "ne" if number else "nw", "wraplength": widths[column],
                }
                there = cells.get((index, column))
                if there is not None:
                    changed = {name: value for name, value in look.items() if there[1][name] != value}
                    if changed:
                        there[0].configure(**changed)
                        there[1].update(changed)
                    continue
                label = tk.Label(
                    body, bg=BLOCK_BG, fg=ANSWER_TEXT if index else BLOCK_HEAD, bd=0, padx=0, pady=self.px(4), **look
                )
                label.grid(
                    row=index * 2, column=column, sticky="new",
                    padx=(0, gap if column < len(row) - 1 else 0),
                )
                cells[index, column] = (label, look)
            if max(0, drawn) <= index < len(block.rows) - 1:
                tk.Frame(body, bg=BLOCK_LINE, height=1).grid(
                    row=index * 2 + 1, column=0, columnspan=len(row), sticky="ew"
                )
        for column, size in enumerate(widths):
            body.grid_columnconfigure(column, minsize=size + (gap if column < len(widths) - 1 else 0))

    def _fill_cards(
        self, body: tk.Frame, block: AnswerBlock, room: int, mirrored: bool,
        cards: List[Tuple[Any, List[tk.Misc]]],
    ) -> None:
        """A table too wide for the panel, one row under the other. ``cards`` has what is there."""
        gap = self.px(12)
        head, *rows = (row[::-1] for row in block.rows) if mirrored else block.rows
        names = min(max(self._font_for("cell", name).measure(name) for name in head[1:]) + 1, room * 2 // 5)
        same = 0
        while same < min(len(rows), len(cards)) and cards[same][0] == rows[same]:
            same += 1
        for _row, widgets in cards[same:]:
            for widget in widgets:
                widget.destroy()
        del cards[same:]
        line = sum(len({int(widget.grid_info()["row"]) for widget in widgets}) for _row, widgets in cards)
        made: List[tk.Misc] = []

        def put(text: str, font: str, color: str, column: int, span: int, wrap: int, top: int) -> None:
            label = tk.Label(
                body, text=text, font=self._font_for(font, text), bg=BLOCK_BG, fg=color,
                justify="right" if mirrored else "left", anchor="ne" if mirrored else "nw",
                wraplength=wrap, bd=0, padx=0, pady=self.px(1),
            )
            label.grid(
                row=line, column=1 - column if mirrored and span == 1 else column, columnspan=span,
                sticky="new", padx=(gap if mirrored else 0, 0 if mirrored else gap) if span == 1 and not column else 0,
                pady=(top, 0),
            )
            made.append(label)

        for index, row in enumerate(rows[same:], same):
            made = []
            if index:
                rule = tk.Frame(body, bg=BLOCK_LINE, height=1)
                rule.grid(row=line, column=0, columnspan=2, sticky="ew", pady=(self.px(8), 0))
                made.append(rule)
                line += 1
            put(row[0] or head[0], "cell_head", ANSWER_TEXT, 0, 2, room, self.px(6) if index else 0)
            line += 1
            for name, cell in zip(head[1:], row[1:]):
                if cell:
                    put(name, "cell", BLOCK_HEAD, 0, 1, names, 0)
                    put(cell, "cell", ANSWER_TEXT, 1, 1, room - names - gap, 0)
                    line += 1
            cards.append((row, made))
        body.grid_columnconfigure(int(mirrored), minsize=names + gap)
        body.grid_columnconfigure(int(not mirrored), weight=1)

    def _add_screen_chip(self, parent: tk.Misc, guide: bool = False) -> None:
        row = tk.Frame(parent, bg=CARD_BG)
        row.pack(fill="x", pady=(self.px(4), 0))
        if guide:
            size = max(3, self.px(5))
            self._dot(row, size, MUTED_TEXT).pack(side="left", padx=(0, self.px(6)))
            tk.Label(row, text="Looked at your screen", font=self._fonts["muted"],
                     bg=CARD_BG, fg=MUTED_TEXT, padx=0, pady=0, bd=0).pack(side="left")
            return
        tk.Label(
            row,
            text="Looked at your screen",
            font=self._fonts["muted"],
            bg=SECONDARY_BG,
            fg=SECONDARY_TEXT,
            padx=self.px(8),
            pady=self.px(3),
            bd=0,
            highlightthickness=self.px(2),
            highlightbackground=SCREEN_CHIP_BORDER,
            highlightcolor=SCREEN_CHIP_BORDER,
        ).pack(side="left")

    def _add_subject(self, parent: tk.Misc, talk: AskConversation, width: int) -> None:
        """The text or screen area that the questions below it are about."""
        words = "Screen area" if talk.image is not None else selection_quote(
            talk.original_text, measure=self._fonts["quote"].measure, width=width
        )
        if words:
            tk.Label(
                parent, text=words, font=self._fonts["quote"], bg=CARD_BG, fg=QUOTE_TEXT,
                anchor="w", justify="left", padx=0, pady=0, bd=0,
            ).pack(fill="x", pady=(0, self.px(4)))

    def _add_pending(self, parent: tk.Misc, view: PanelView, width: int) -> None:
        if view.about is not None and self._coming is None:
            self._add_subject(parent, view.about, width)
        if view.partial:
            limit = self._compact_max_lines() if view.mode == "compact" else None
            # The small panel shows the first lines only, so leave the rest for the end.
            words = view.partial if limit is None else view.partial[: limit * 200]
            turn = AskTurn(view.pending or "", words, typed=view.pending_typed)
            asked = (view.pending, view.pending_typed, view.about)
            if self._coming is not None and self._coming[0] == asked:
                self._change_answer(self._coming[1], turn)
            else:
                box = self._add_turn(parent, turn, width, limit)
                self._coming = (asked, self._answers[str(box)])
                self._coming[1].growing = True
            if not view.activity:
                return
        frame = tk.Frame(parent, bg=CARD_BG)
        frame.pack(fill="x")
        self._waiting_row = frame
        if not view.partial:
            self._newest_row = frame
        if view.pending and not view.partial:
            question = tk.Label(
                frame,
                text=shown_question(view.pending, view.mode == "expanded"),
                font=self._fonts["question"],
                bg=CARD_BG,
                fg=QUESTION_TEXT,
                anchor="w",
                justify="left",
                wraplength=max(1, width),
                padx=0,
                pady=0,
                bd=0,
            )
            question.pack(fill="x")
        if not view.busy:
            return
        status = tk.Frame(frame, bg=CARD_BG)
        status.pack(fill="x", pady=(self.px(6), 0))
        wave = self._make_wave(status, 1.6)
        wave.pack(side="left")
        label = tk.Label(
            status,
            text="",
            font=self._fonts["muted"],
            bg=CARD_BG,
            fg=ANSWER_TEXT if view.activity == "waiting" else MUTED_TEXT,
            wraplength=max(1, width - self.px(60)),
            justify="left",
            padx=0,
            pady=0,
            bd=0,
        )
        label.pack(side="left", padx=(self.px(8), 0))
        words = ACTIVITY_TEXT.get(view.activity, "Thinking\u2026")
        if view.activity == "waiting":  # the one that needs reading in full
            label.configure(text=words)
            return
        if self._busy_since is None or self._busy_with != view.pending:
            self._busy_since, self._busy_with = time.monotonic(), view.pending
        if view.activity == "working" and view.step:
            words = view.step
        self._step_label = (label, words, max(1, width - self.px(60)), None)
        self._show_step()

    def _change_answer(self, shown: _Answer, turn: AskTurn) -> bool:
        """Show the new words of an answer that is already on the panel."""
        changed = self._put_words(shown, turn)
        self._texts = [
            (box, holder, turn.answer if box is shown.box else words, limit)
            for box, holder, words, limit in self._texts
        ]
        return changed

    def _keep_answer(self, view: PanelView, inner_w: int) -> bool:
        """The answer that was coming in is complete: keep its box and add what is missing."""
        coming, part, turn, talk = self._coming, self._pending_part, view.latest_turn, view.conversation
        if coming is None or part is None or turn is None or turn.guide is not None:
            return False
        (mode, before, width), holder, finished = part
        if (
            coming[0] != (turn.question, turn.typed, None)
            or (mode, width) != (view.mode, inner_w)
            or before is None
            or _other_text(talk, before)
            or (mode == "expanded" and talk.turns[:-1] != before.turns)
        ):
            return False
        shown = coming[1]
        self._drop_wave(holder)
        if self._waiting_row is not None:
            self._waiting_row.destroy()
        self._pending_part = self._coming = self._waiting_row = None
        self._change_answer(shown, turn)
        self._add_origin(shown.row, turn)
        if view.mode == "compact":
            for child in self._turns_host.winfo_children():
                if child is not holder:
                    child.destroy()
            holder.pack_configure(pady=0)
            del self._texts[:finished]
        self._answers = {str(entry[0]): self._answers[str(entry[0])] for entry in self._texts}
        self._latest_answer_widget = shown.box
        return True

    def _show_step(self) -> None:
        """One line: what is being done and, after a minute, for how long. The
        panel must not grow and shrink with every step."""

        if self._step_label is None or self._busy_since is None:
            return
        label, words, room, shown = self._step_label
        time_spent = for_how_long(time.monotonic() - self._busy_since)
        tail = f" \u00b7 {time_spent}" if time_spent else ""
        if tail == shown:
            return
        self._step_label = (label, words, room, tail)
        measure = self._fonts["muted"].measure
        text = selection_quote(words, limit=0, measure=measure, width=room - measure(tail)) + tail
        try:
            label.configure(text=text)
        except tk.TclError:
            self._step_label = None

    def _on_wheel(self, event: Any) -> None:
        canvas = self._turn_canvas
        if canvas is None:
            return
        try:
            delta = int(event.delta)
        except Exception:
            return
        if delta == 0:
            return
        steps = -int(round(delta / 120.0))
        if steps == 0:
            steps = -1 if delta > 0 else 1
        try:
            canvas.yview_scroll(steps, "units")
            self._scroll_held = int(canvas.canvasy(0))
        except tk.TclError:
            pass

    def _ensure_content(self) -> None:
        if self._body is None or self._panel_content is not None:
            return
        gap = self.px(10)
        panel = tk.Frame(self._body, bg=CARD_BG)
        self._panel_content = panel
        header = tk.Frame(panel, bg=CARD_BG)
        header.pack(fill="x")
        self._badge(header).pack(side="left")
        tk.Label(
            header,
            text="Ask Passport",
            font=self._fonts["title"],
            bg=CARD_BG,
            fg=TITLE_TEXT,
            padx=0,
            pady=0,
            bd=0,
        ).pack(side="left", padx=(self.px(8), 0))
        self._source_label = tk.Label(
            header,
            text="",
            font=self._fonts["source"],
            bg=CARD_BG,
            fg=SOURCE_TEXT,
            padx=0,
            pady=0,
            bd=0,
        )
        self._source_label.pack(side="left", padx=(self.px(8), 0))
        self._drop_button = self._icon_button(
            header, self._glyphs["close"], self._on_drop, DROP_TIP
        )
        self._drop_button.configure(font=self._fonts["tiny"], padx=self.px(4))
        self._scope_label = tk.Label(
            header,
            text="",
            font=self._fonts["source"],
            bg=SCOPE_BG,
            fg=SCOPE_TEXT,
            padx=self.px(6),
            pady=self.px(1),
            bd=0,
        )
        right = tk.Frame(header, bg=CARD_BG)
        right.pack(side="right")
        self._expand_button = self._icon_button(
            right,
            self._glyphs["expand"],
            lambda: self._on_action(
                "compact" if self._view.mode == "expanded" else "expand", None
            ),
        )
        self._expand_button.pack(side="left", padx=(0, self.px(4)))
        self._close_button = self._icon_button(
            right, self._glyphs["close"], lambda: self._on_action("close", None)
        )
        self._close_button.pack(side="left")
        self._turns_host = tk.Frame(panel, bg=CARD_BG)
        self._turns_host.pack(fill="x", pady=(gap, 0))
        self._actions = tk.Frame(panel, bg=CARD_BG)
        self._actions.pack(fill="x")
        self._footer = tk.Frame(panel, bg=CARD_BG)
        self._footer.pack(fill="x", pady=(gap, 0))
        notice = tk.Frame(self._body, bg=CARD_BG)
        self._notice_content = notice
        row = tk.Frame(notice, bg=CARD_BG)
        row.pack(fill="x")
        badge = self._badge(row)
        badge.pack(side="left", anchor="n")
        self._notice_badge_w = max(1, badge.winfo_reqwidth())
        self._notice_label = tk.Label(
            row,
            text="",
            font=self._fonts["question"],
            bg=CARD_BG,
            fg=ANSWER_TEXT,
            wraplength=1,
            justify="left",
            anchor="w",
            padx=0,
            pady=0,
            bd=0,
        )
        self._notice_label.pack(
            side="left", fill="x", expand=True, padx=(self.px(8), 0)
        )

    def _ensure_input(self) -> None:
        if self._input_frame is not None or self._panel_content is None:
            return
        wrap = tk.Frame(self._panel_content, bg=INPUT_BORDER, padx=1, pady=1)
        inner = tk.Frame(wrap, bg=INPUT_BG, padx=self.px(12))
        inner.pack(fill="x")
        self._icon_button(
            inner, self._glyphs["area"], lambda: self._on_area(), AREA_TIP
        ).pack(side="right", anchor="n", padx=(self.px(6), 0), pady=self.px(8))
        entry = AskBox(
            inner,
            self._entry_changed,
            self._input_height_changed,
            INPUT_PLACEHOLDER,
            width=1,
            font=self._fonts["input"],
            bg=INPUT_BG,
            fg=INPUT_TEXT,
            relief="flat",
            bd=0,
            padx=0,
            pady=0,
            highlightthickness=0,
            insertbackground=INPUT_TEXT,
            insertwidth=self.px(1),
            selectbackground=SELECT_BG,
            selectforeground=INPUT_TEXT,
            inactiveselectbackground=SELECT_BG,
            exportselection=False,
        )
        entry.pack(side="left", fill="x", expand=True, pady=self.px(8))
        entry.recent = lambda: self.recent()
        entry.on_backspace = self._on_drop
        hint = tk.Label(
            inner,
            font=self._fonts["input"],
            bg=INPUT_BG,
            fg=INPUT_PLACEHOLDER,
            padx=0,
            pady=0,
            bd=0,
            cursor="xterm",
        )
        hint.bind("<Button-1>", self._on_entry_click)
        self._entry = entry
        self._hint = hint
        self._input_frame = wrap
        radius = self.px(8)
        self._input_corners = {
            color: self._corner_photos(radius, CARD_BG, INPUT_BG, color) for color in (INPUT_BORDER, INPUT_FOCUS)
        }
        self._input_labels = self._round_corners(wrap, self._input_corners[INPUT_BORDER])
        entry.bind("<FocusIn>", self._on_entry_focus_in)
        entry.bind("<FocusOut>", self._on_entry_focus_out)
        entry.bind("<Button-1>", self._on_entry_click, add="+")
        entry.bind("<Return>", self._on_entry_return)
        entry.bind("<Control-Return>", self._on_use)
        entry.bind("<Control-c>", self._on_copy_key)

    def _render_turns(self, view: PanelView, inner_w: int, gap: int) -> None:
        host = self._turns_host
        if host is None:
            return
        thinking = view.busy and not view.listening and not view.replacing
        # A failed question stays on screen, with the part of the answer that came.
        thinking = thinking or bool(view.error and view.pending)
        drawn = (view.mode, view.conversation, inner_w)
        if thinking and self._pending_part is not None and self._pending_part[0] == drawn:
            # Only the coming answer changed: leave the finished ones alone.
            _drawn, holder, finished = self._pending_part
            self._drop_wave(holder)
            asked = (view.pending, view.pending_typed, view.about)
            if view.partial and self._coming is not None and self._coming[0] == asked:
                if self._waiting_row is not None:
                    self._waiting_row.destroy()
                    self._waiting_row = None
            else:
                self._coming = self._waiting_row = None
                _empty(holder)
                for entry in self._texts[finished:]:
                    self._answers.pop(str(entry[0]), None)
                del self._texts[finished:]
            self._add_pending(holder, view, inner_w)
            self._newest_row = holder
            return
        if not thinking and self._keep_answer(view, inner_w):
            return
        self._pending_part = self._coming = self._waiting_row = None
        self._drop_wave(host)
        self._newest_row = None
        _empty(host)
        self._texts = []
        self._answers = {}
        self._turn_canvas = None
        self._latest_answer_widget = None
        try:
            if self._top is not None:
                self._top.unbind("<MouseWheel>")
        except tk.TclError:
            pass
        conversation = view.conversation
        turns = conversation.turns if conversation is not None else ()
        if view.mode == "expanded" and conversation is not None:
            wrap = tk.Frame(host, bg=CARD_BG)
            wrap.pack(fill="both", expand=True)
            canvas = tk.Canvas(
                wrap,
                bg=CARD_BG,
                highlightthickness=0,
                bd=0,
                height=self.px(120),
            )
            inner = tk.Frame(canvas, bg=CARD_BG)
            canvas.create_window((0, 0), window=inner, anchor="nw", width=inner_w)
            canvas.pack(fill="both", expand=True)
            inner.bind(
                "<Configure>",
                lambda event, widget=canvas: widget.configure(
                    scrollregion=widget.bbox("all")
                ),
            )
            self._turn_canvas = canvas
            if self._top is not None:
                self._top.bind("<MouseWheel>", self._on_wheel)
            for talk in view.earlier:
                self._add_subject(inner, talk, inner_w)
                for turn in talk.turns:
                    self._add_turn(inner, turn, inner_w, None)
                    self._divider(inner)
            if view.earlier:
                self._add_subject(inner, conversation, inner_w)
            for index, turn in enumerate(turns):
                if index:
                    self._divider(inner)
                widget = self._add_turn(inner, turn, inner_w, None)
                if index == len(turns) - 1:
                    self._latest_answer_widget = widget
            if thinking:
                if turns:
                    self._divider(inner)
                holder = tk.Frame(inner, bg=CARD_BG)
                holder.pack(fill="x")
                self._pending_part = (drawn, holder, len(self._texts))
                self._add_pending(holder, view, inner_w)
                self._newest_row = holder
        else:
            max_lines = self._compact_max_lines()
            if turns:
                holder = tk.Frame(host, bg=CARD_BG)
                holder.pack(fill="x")
                question, hide_glyph = self._compact_guide_question(turns, turns[-1])
                self._latest_answer_widget = self._add_turn(
                    holder, turns[-1], inner_w, max_lines, question, hide_glyph
                )
            if thinking:
                holder = tk.Frame(host, bg=CARD_BG)
                holder.pack(fill="x", pady=(gap if turns else 0, 0))
                self._pending_part = (drawn, holder, len(self._texts))
                self._add_pending(holder, view, inner_w)

    def _render_actions(self, view: PanelView, inner_w: int, gap: int) -> None:
        actions = self._actions
        if actions is None:
            return
        latest = view.latest_turn if not view.busy or view.replacing else None
        allow_retry = may_retry(view.error)
        latest_guide = getattr(latest, "guide", None)
        key = (
            view.error,
            allow_retry,
            view.replacing,
            latest.mode if latest is not None else None,
            latest.answer if latest is not None else None,
            latest_guide is not None,
            getattr(latest_guide, "more", False),
            getattr(latest_guide, "number", 0),
            view.copied,
            view.can_replace,
            view.mode,
            inner_w,
        )
        has_actions = bool(
            view.error is not None or view.replacing or latest is not None
        )
        if key == self._actions_key:
            actions.pack_configure(pady=(gap, 0) if has_actions else (0, 0))
            return
        self._actions_key = key
        self._show_all = None
        _empty(actions)
        if view.error is not None:
            error = tk.Label(
                actions,
                text=view.error,
                font=self._fonts["muted"],
                bg=CARD_BG,
                fg=ERROR,
                anchor="w",
                justify="left",
                wraplength=max(80, inner_w - self.px(90)),
                padx=0,
                pady=0,
                bd=0,
            )
            error.pack(side="left", fill="x", expand=True)
            if allow_retry:
                retry = self._button(
                    actions, "Retry", "secondary", lambda: self._on_action("retry", None)
                )
                retry.pack(side="right")
        elif view.replacing:
            tk.Label(
                actions,
                text="Replacing\u2026",
                font=self._fonts["muted"],
                bg=CARD_BG,
                fg=MUTED_TEXT,
                anchor="w",
                padx=0,
                pady=0,
                bd=0,
            ).pack(side="left")
        elif latest is not None:
            if latest.mode == "replace":
                tk.Label(
                    actions,
                    text="Replaced the selection",
                    font=self._fonts["muted"],
                    bg=CARD_BG,
                    fg=MUTED_TEXT,
                    anchor="w",
                    padx=0,
                    pady=0,
                    bd=0,
                ).pack(side="left")
            else:
                guide = getattr(latest, "guide", None)
                more = bool(getattr(guide, "more", False))
                if guide is not None:
                    command = NEXT_STEP_TEXT if more else CHECK_STEP_TEXT
                    next_step = self._button(
                        actions,
                        command,
                        "primary" if more else "secondary",
                        lambda: self._on_action("typed_submit", command),
                    )
                    next_step.pack(side="left")
                else:
                    self._button(
                        actions,
                        "\u2713 Copied" if view.copied else "Copy",
                        "primary",
                        lambda answer=plain_answer(latest.answer): self._on_action("copy", answer),
                    ).pack(side="left")
                if view.can_replace:
                    replace_button = self._button(
                        actions,
                        "Replace selection",
                        "secondary",
                        lambda: self._on_action("replace", None),
                    )
                    replace_button.pack(side="left", padx=(self.px(8), 0))
                if view.mode != "expanded":
                    self._show_all = self._button(
                        actions,
                        "Show all",
                        "secondary",
                        lambda: self._on_action("expand", None),
                    )
        actions.pack_configure(pady=(gap, 0) if has_actions else (0, 0))

    def _footer_button(
        self,
        parent: tk.Misc,
        text: str,
        kind: str,
        command: Callable[[], None],
    ) -> tk.Canvas:
        font = self._fonts["muted"]
        pad_x = self.px(8)
        pad_y = self.px(4)
        width = max(self.px(40), font.measure(text) + 2 * pad_x)
        height = font.metrics("linespace") + 2 * pad_y
        if kind == "primary":
            base, hover, foreground = PRIMARY_BG, "#ffffff", PRIMARY_TEXT
        else:
            base, hover, foreground = SECONDARY_BG, "#3a4d6c", SECONDARY_TEXT
        canvas = tk.Canvas(
            parent,
            width=width,
            height=height,
            bg=CARD_BG,
            highlightthickness=0,
            bd=0,
            cursor="hand2",
        )
        radius = self.px(6)
        photo = self._rounded_photo(width, height, radius, base)
        hover_photo = self._rounded_photo(width, height, radius, hover)
        item = canvas.create_image(0, 0, anchor="nw", image=photo)
        canvas.create_text(
            width / 2.0,
            height / 2.0,
            text=text,
            font=font,
            fill=foreground,
        )
        canvas.bind(
            "<Enter>", lambda _event: canvas.itemconfigure(item, image=hover_photo)
        )
        canvas.bind(
            "<Leave>", lambda _event: canvas.itemconfigure(item, image=photo)
        )
        canvas.bind("<Button-1>", lambda _event: command())
        return canvas

    @staticmethod
    def _footer_guide(view: PanelView) -> bool:
        conversation = view.conversation
        if conversation is None or view.notice is not None:
            return False
        if not getattr(conversation, "is_companion", False):
            return False
        turns = getattr(conversation, "turns", ())
        if not turns:
            return False
        latest = turns[-1]
        if getattr(latest, "mode", "answer") != "answer":
            return False
        return getattr(latest, "guide", None) is not None

    def refresh_footer(self) -> None:
        if self._visible:
            self._render_footer(self._view)

    def _render_footer(self, view: PanelView) -> None:
        footer = self._footer
        if footer is None:
            return
        listening = bool(view.busy and view.listening)
        show_hands_free = bool(
            not listening and not view.busy and self._footer_guide(view)
        )
        queued = self._send_next is not None or (view.busy and self.voice_waits())
        key = (
            listening,
            view.hands_free,
            view.hands_free_hint,
            show_hands_free,
            view.busy,
            queued,
            words := self._footer_words(view, queued),
        )
        if self._footer_key == key:
            return
        self._footer_key = key
        self._drop_wave(footer)
        _empty(footer)
        if listening:
            wave = self._make_wave(footer, 1.2)
            wave.pack(side="left")
            tk.Label(
                footer,
                text="Listening\u2026",
                font=self._fonts["muted"],
                bg=CARD_BG,
                fg=WAVE,
                padx=0,
                pady=0,
                bd=0,
            ).pack(side="left", padx=(self.px(8), 0))
            return
        dot_size = max(4, self.px(6))
        self._dot(footer, dot_size, HINT_DOT).pack(side="left")
        if view.hands_free:
            tk.Label(
                footer,
                text=view.hands_free,
                font=self._fonts["muted"],
                bg=CARD_BG,
                fg=WAVE,
                padx=0,
                pady=0,
                bd=0,
            ).pack(side="left", padx=(self.px(8), 0))
            stop = self._footer_button(
                footer,
                HANDS_FREE_STOP_TEXT,
                "secondary",
                lambda: self._on_action("hands_free_stop", None),
            )
            stop.pack(side="right")
            return
        hint = view.hands_free_hint
        tk.Label(
            footer,
            text=hint or words,
            font=self._fonts["muted"],
            bg=CARD_BG,
            fg=ERROR if hint else MUTED_TEXT,
            padx=0,
            pady=0,
            bd=0,
        ).pack(side="left", padx=(self.px(8), 0))
        if show_hands_free:
            button = self._footer_button(
                footer,
                HANDS_FREE_TEXT,
                "secondary",
                lambda: self._on_action("hands_free", None),
            )
            button.pack(side="right")

    def _footer_words(self, view: PanelView, queued: bool) -> str:
        if self._tip:
            return self._tip
        if queued:
            return QUEUED_TEXT
        if view.busy:
            return WAITING_TEXT
        if self._typing():
            use = {"replace": "Ctrl+Enter replaces the selection", "insert": "Ctrl+Enter types it at the cursor"}
            if view.can_use in use:
                return f"{use[view.can_use]} \u00b7 Esc to close"
        return controls.ask_hint()

    def _typing(self) -> bool:
        """True while the box has the keyboard, so its shortcuts work."""
        try:
            return self._entry is not None and self._entry.focus_get() is self._entry
        except (tk.TclError, KeyError):
            return False

    def _build(self, view: PanelView) -> None:
        if self._top is None or self._body is None:
            return
        self._ensure_content()
        panel = self._panel_content
        notice = self._notice_content
        if panel is None or notice is None:
            return
        width = (
            self.px(NOTICE_WIDTH)
            if view.notice is not None
            else self.px(EXPANDED_WIDTH if view.mode == "expanded" else COMPACT_WIDTH)
        )
        pad_x = self.px(20)
        pad_y = self.px(16)
        gap = self.px(10)
        inner_w = max(1, width - 2 * pad_x)
        if view.notice is not None:
            panel.pack_forget()
            self._content = notice
            if self._notice_label is not None:
                self._notice_label.configure(
                    text=view.notice,
                    wraplength=max(
                        1, inner_w - self._notice_badge_w - self.px(8)
                    ),
                )
            self._layout_and_place(notice, view, width, pad_x, pad_y)
            return
        notice.pack_forget()
        self._content = panel
        conversation = view.conversation
        if self._source_label is not None:
            if conversation is None:
                self._source_label.configure(text="")
            else:
                turns = getattr(conversation, "turns", ())
                step = getattr(getattr(turns[-1], "guide", None), "number", 0) if turns else 0
                if isinstance(step, int) and not isinstance(step, bool) and step > 0:
                    source_text = f"\u00b7 Guide \u00b7 Step {step}"
                elif view.context:
                    source_text = f"\u00b7 {view.context}"
                elif getattr(conversation, "image", None) is not None:
                    source_text = "\u00b7 Screen area"
                elif conversation.rows:
                    source_text = "\u00b7 Selected cells"
                elif getattr(conversation, "is_companion", False):
                    source_text = ""
                elif conversation.editable:
                    source_text = "\u00b7 Selected text"
                else:
                    source_text = "\u00b7 Read-only page"
                self._source_label.configure(text=source_text)
                self._show_drop(bool(source_text) and view.context != "" and not step)
        if self._scope_label is not None:
            scope_text = view.scope_label
            if isinstance(scope_text, str):
                scope_text = scope_text.strip()
            else:
                scope_text = ""
            if scope_text:
                if len(scope_text) > 24:
                    scope_text = scope_text[:23] + "\u2026"
                self._scope_label.configure(text=scope_text)
                try:
                    managed = bool(self._scope_label.winfo_manager())
                except tk.TclError:
                    managed = True
                if not managed:
                    self._scope_label.pack(
                        side="left", padx=(self.px(8), 0)
                    )
            else:
                self._scope_label.pack_forget()
        if self._expand_button is not None and self._close_button is not None:
            if conversation is None:
                self._expand_button.pack_forget()
            else:
                self._expand_button.configure(
                    text=self._glyphs["collapse" if view.mode == "expanded" else "expand"]
                )
                try:
                    managed = bool(self._expand_button.winfo_manager())
                except tk.TclError:
                    managed = True
                if not managed:
                    self._expand_button.pack(
                        side="left",
                        padx=(0, self.px(4)),
                        before=self._close_button,
                    )
        image = (
            getattr(conversation, "image", None)
            if conversation is not None
            else None
        )
        if image is not None:
            thumb_key = (id(image), inner_w)
            if thumb_key != self._thumb_key or self._thumb_label is None:
                photo = self._thumbnail_photo(image, inner_w)
                if photo is None:
                    self._thumb_key = None
                    if self._thumb_label is not None:
                        self._thumb_label.pack_forget()
                else:
                    if self._thumb_label is None:
                        self._thumb_label = tk.Label(
                            panel, bg=CARD_BG, bd=0, padx=0, pady=0
                        )
                    self._thumb_label.configure(image=photo, bg=CARD_BG)
                    self._thumb_label.image = photo
                    self._thumb_key = thumb_key
                    try:
                        managed = bool(self._thumb_label.winfo_manager())
                    except tk.TclError:
                        managed = True
                    if not managed:
                        self._thumb_label.pack(
                            anchor="w", pady=(gap, 0), before=self._turns_host
                        )
        elif self._thumb_label is not None:
            self._thumb_label.pack_forget()
            self._thumb_key = None
        quote_text = ""
        in_list = view.mode == "expanded" and view.earlier  # each talk has its own there
        if conversation is not None and conversation.original_text and not in_list:
            quote_text = selection_quote(
                conversation.original_text,
                measure=self._fonts["quote"].measure,
                width=inner_w,
            )
        if quote_text:
            if self._quote_label is None:
                self._quote_label = tk.Label(
                    panel,
                    text=quote_text,
                    font=self._fonts["quote"],
                    bg=CARD_BG,
                    fg=QUOTE_TEXT,
                    anchor="w",
                    justify="left",
                    wraplength=0,
                    padx=0,
                    pady=0,
                    bd=0,
                )
            else:
                self._quote_label.configure(text=quote_text)
            try:
                managed = bool(self._quote_label.winfo_manager())
            except tk.TclError:
                managed = True
            if not managed:
                self._quote_label.pack(
                    fill="x", pady=(gap, 0), before=self._turns_host
                )
        elif self._quote_label is not None:
            self._quote_label.pack_forget()
        turns_key = (
            view.mode,
            conversation,
            view.busy,
            view.listening,
            view.pending,
            view.about,
            view.partial,
            view.activity,
            bool(view.error),
            inner_w,
        )
        expanded = view.mode == "expanded" and conversation is not None
        if self._turns_host is not None:
            self._turns_host.pack_configure(
                fill="both" if expanded else "x",
                expand=bool(expanded),
                pady=(gap, 0),
            )
        if turns_key != self._turns_key:
            self._turns_key = turns_key
            self._render_turns(view, inner_w, gap)
        elif view.activity == "working" and view.step and self._step_label is not None:
            label, _words, room, _tail = self._step_label
            self._step_label = (label, view.step, room, None)
            self._show_step()
        self._render_actions(view, inner_w, gap)
        if conversation is not None:
            self._ensure_input()
            frame = self._input_frame
            if frame is not None:
                try:
                    managed = bool(frame.winfo_manager())
                except tk.TclError:
                    managed = True
                if not managed and self._footer is not None:
                    frame.pack(fill="x", pady=(gap, 0), before=self._footer)
            if self._entry is not None and conversation is not self._entry_conversation:
                last, self._entry_conversation = self._entry_conversation, conversation
                # The next turn of the same talk keeps what the user is typing.
                same_talk = last is not None and bool(conversation.turns) and (
                    not last.turns or last.turns[-1] in conversation.turns
                )
                same_talk = same_talk or (last is not None and view.kept)
                if not same_talk:
                    try:
                        self._entry.clear()
                    except tk.TclError:
                        pass
            self._apply_entry_state()
        elif self._input_frame is not None:
            self._input_frame.pack_forget()
        self._render_footer(view)
        self._layout_and_place(panel, view, width, pad_x, pad_y)

    def _layout_and_place(
        self,
        content: tk.Frame,
        view: PanelView,
        width: int,
        pad_x: int,
        pad_y: int,
    ) -> None:
        if self._top is None or self._body is None:
            return
        work = _work_area(self._top)
        margin = self.px(PANEL_MARGIN)
        avail_h = max(1, (work[3] - work[1]) - 2 * margin)
        if view.mode == "expanded":
            temp_h = avail_h
        else:
            temp_h = self.px(2000)
        # Measure with the body placed at full size: packed, it only gets the
        # window's current height, so after a short notice or when content grows
        # the packer squeezes the last rows to nothing and the answer is
        # measured at 1 px wide.
        self._body.pack_forget()
        self._body.place(x=0, y=0, width=max(1, width), height=max(1, temp_h))
        # Compact content stays still while the window edge animates, so a resize
        # is a clean reveal with no native widgets moving each frame.
        if view.mode == "expanded":
            content.pack(fill="both", expand=True, padx=pad_x, pady=pad_y)
        else:
            content.pack(anchor="nw", fill="x", padx=pad_x, pady=pad_y)
        self._top.update_idletasks()
        self._small_cap = None
        if self._texts:
            self._fit_texts()
            self._top.update_idletasks()
        natural = content.winfo_reqheight() + 2 * pad_y
        if view.mode != "expanded" and natural > avail_h and self._texts:
            if any(max_lines is not None for _w, _h, _a, max_lines in self._texts):
                cap = self.px(COMPACT_ANSWER_MAX)
                min_cap = max(1, self._answer_line_px())
                for _ in range(4):
                    if natural <= avail_h or cap <= min_cap:
                        break
                    cap = max(min_cap, cap - (natural - avail_h))
                    self._small_cap = cap
                    self._fit_texts(cap_override=cap)
                    self._top.update_idletasks()
                    natural = content.winfo_reqheight() + 2 * pad_y
        # The body keeps its final size, so a moving edge uncovers it without laying it out again.
        self._body.place_configure(height=max(1, avail_h if view.mode == "expanded" else min(natural, avail_h)))
        if view.mode == "expanded":
            canvas = self._turn_canvas
            if canvas is not None:
                bbox = canvas.bbox("all")
                if bbox:
                    canvas.configure(scrollregion=bbox)
                self._place_talk(canvas)
            if self._cornered(view):
                self._target_rect = self._guide_placement(
                    width, avail_h, work, margin, True
                )
            else:
                self._target_rect = place_expanded((width, avail_h), work, margin)
        else:
            size_h = min(natural, avail_h)
            if self._cornered(view):
                rect = self._guide_placement(
                    width, size_h, work, margin, False
                )
                bottom_anchored = True
                self._anchor = (rect, bottom_anchored)
                self._target_rect = rect
            else:
                if self._anchor is None:
                    pointer = self._root.winfo_pointerxy()
                    rect = place_compact(pointer, (width, size_h), work, margin)
                    bottom_anchored = rect[1] < int(pointer[1])
                else:
                    bottom_anchored = self._anchor[1]
                    rect = place_anchored(
                        self._anchor[0], (width, size_h), work, margin, bottom_anchored
                    )
                self._anchor = (rect, bottom_anchored)
                self._target_rect = rect

    def _apply_entry_state(self) -> None:
        entry = self._entry
        if entry is None:
            return
        try:
            entry.set_waiting(self._view.listening or self._view.replacing)
        except tk.TclError:
            pass
        self._sync_hint()

    def _entry_changed(self) -> None:
        entry = self._entry
        if self._send_next is not None and entry is not None and entry.shown != self._send_next:
            self._send_next = None  # edited after Enter: wait for the next Enter
            self._render_footer(self._view)
        self._sync_hint()

    def _sync_hint(self) -> None:
        entry, hint = self._entry, self._hint
        if entry is None or hint is None:
            return
        try:
            if entry.shown:
                hint.place_forget()
            else:
                hint.configure(text=self._view.placeholder)
                hint.place(in_=entry, x=self.px(2), y=0, anchor="nw")
        except tk.TclError:
            pass

    def _input_height_changed(self) -> None:
        if self._height_id is None:
            self._height_id = self._root.after(1, self._show_again)

    def _show_again(self) -> None:
        """Lay the panel out for a box that grew or shrank."""
        self._height_id = None
        if self._visible and self._view.mode != "closed":
            self.show(self._view)

    def _color_input(self, color: str) -> None:
        self._input_frame.configure(bg=color)
        for label, photo in zip(self._input_labels, self._input_corners[color]):
            label.configure(image=photo)

    def _show_drop(self, on: bool) -> None:
        button = self._drop_button
        if button is None or on == bool(button.winfo_manager()):
            return
        if on:
            button.pack(side="left", after=self._source_label)
        else:
            button.pack_forget()

    def _on_drop(self) -> None:
        self._tip = None
        if self._view.context and not self._view.busy:
            self._on_action("drop_context", None)

    def _on_area(self, _event: Any = None) -> str:
        self._tip = None
        if not self._view.busy and self._view.conversation is not None:
            self._on_action("add_area", None)
        return "break"

    def _on_use(self, _event: Any = None) -> str:
        """Ctrl+Enter: send what is typed, or put the answer to use."""
        if self._entry is not None and self._entry.shown.strip():
            return self._on_entry_return()
        if self._view.can_use:
            self._on_action("use", None)
        return "break"

    def _on_copy_key(self, _event: Any = None) -> Optional[str]:
        entry, turn = self._entry, self._view.latest_turn
        if entry is None or entry.tag_ranges("sel"):
            return None
        if turn is not None and not self._view.busy:
            self._on_action("copy", plain_answer(turn.answer))
        return "break"

    @property
    def draft(self) -> str:
        """What is typed and not sent yet."""
        try:
            return self._entry.value.strip() if self._entry is not None and self._visible else ""
        except tk.TclError:
            return ""

    def _on_entry_focus_in(self, _event: Any = None) -> None:
        self._on_action("box_focus", None)
        self._render_footer(self._view)
        if self._input_frame is not None:
            try:
                self._color_input(INPUT_FOCUS)
            except tk.TclError:
                pass

    def _on_entry_focus_out(self, _event: Any = None) -> None:
        self._root.after(1, self.refresh_footer)
        if self._input_frame is not None:
            try:
                self._color_input(INPUT_BORDER)
            except tk.TclError:
                pass

    def _on_entry_click(self, _event: Any = None) -> None:
        self.activate()
        entry = self._entry
        if entry is not None:
            try:
                entry.focus_set()
            except tk.TclError:
                pass
        return None

    def _on_entry_return(self, _event: Any = None) -> str:
        entry = self._entry
        if entry is None:
            return "break"
        try:
            text = entry.value.strip()
        except tk.TclError:
            return "break"
        if not text:
            return "break"
        if self._view.busy:
            if not (self._view.listening or self._view.replacing):
                self._send_next = entry.shown
                self._render_footer(self._view)
            return "break"
        try:
            entry.clear()
        except tk.TclError:
            pass
        self._on_action("typed_submit", text)
        return "break"

    def _send_waiting(self) -> None:
        """Send the question typed ahead, after any spoken one before it."""
        if self._send_next is None or self._view.busy:
            return
        if not self.may_ask():
            self._root.after(SEND_RETRY_MS, self._send_waiting)
            return
        self._send_next = None
        self._on_entry_return()

    def _on_escape(self, _event: Any = None) -> None:
        self._on_action("close", None)


SAMPLE_SELECTION = (
    "When several requests arrive for the same key, the first starts a fetch. "
    "The others wait for its result. Once the fetch ends, we remove the entry."
)
SAMPLE_EDITABLE = "hey team the deploy is delayed cause the db migration failed again"


def _demo_conversation(
    text: str,
    editable: bool,
    turns: Tuple[Tuple[str, str, str, bool], ...] = (),
) -> AskConversation:
    from types import SimpleNamespace

    conversation = AskConversation.start(
        SimpleNamespace(text=text, editable=editable)
    )
    for question, answer, mode, typed in turns:
        conversation = conversation.after(
            question, AskResult(mode, answer), typed=typed
        )
    return conversation


def _demo_image() -> AskImage:
    from PIL import Image, ImageDraw

    picture = Image.new("RGB", (360, 220), "#22334d")
    draw = ImageDraw.Draw(picture)
    draw.rectangle((24, 28, 180, 92), fill="#638cfb")
    draw.ellipse((210, 40, 320, 150), fill="#6be3b6")
    draw.line((30, 170, 330, 170), fill="#edf2fa", width=6)
    buffer = io.BytesIO()
    picture.save(buffer, format="PNG")
    return AskImage("image/png", buffer.getvalue())


def _demo_states() -> List[Tuple[str, PanelView, bool]]:
    first_question = "Is this the same as caching?"
    first_answer = (
        "This is singleflight. It shares a fetch while it is running. "
        "A cache keeps the result for later. The giveaway is: we remove the entry."
    )
    second_question = "What if the fetch hangs?"
    second_answer = (
        "Callers without a timeout can get stuck. Give the shared fetch a "
        "deadline, let each caller stop waiting on its own, and clear the entry "
        "on failure so the next request can retry."
    )
    one_turn = _demo_conversation(
        SAMPLE_SELECTION, False, ((first_question, first_answer, "answer", False),)
    )
    two_turns = _demo_conversation(
        SAMPLE_SELECTION,
        False,
        (
            (first_question, first_answer, "answer", False),
            (second_question, second_answer, "answer", True),
        ),
    )
    translate_question = "Translate this into Indonesian."
    translate_answer = "Hai tim, deploy tertunda karena migrasi db gagal lagi."
    editable_turn = _demo_conversation(
        SAMPLE_EDITABLE,
        True,
        ((translate_question, translate_answer, "answer", True),),
    )
    empty_editable = _demo_conversation(SAMPLE_EDITABLE, True)
    area_conversation = AskConversation.from_image(_demo_image()).after(
        "What is shown here?",
        AskResult(
            "answer",
            "A blue bar, a green circle, and a line below them.",
        ),
        typed=True,
    )
    demo_sources = (
        AskSource("Python", "https://www.python.org/doc/"),
        AskSource("Example", "https://example.com/guide"),
        AskSource("MDN", "https://developer.mozilla.org/en-US/docs/Web"),
    )
    sourced_conversation = _demo_conversation(
        SAMPLE_SELECTION,
        False,
        ((first_question, first_answer, "answer", False),),
    ).after(
        "Where can I read more?",
        AskResult("answer", second_answer, sources=demo_sources),
        typed=True,
    )
    return [
        (
            "01-thinking",
            PanelView(
                mode="compact",
                conversation=_demo_conversation(SAMPLE_SELECTION, False),
                pending=first_question,
                busy=True,
            ),
            False,
        ),
        ("02-answer", PanelView(mode="compact", conversation=one_turn), False),
        (
            "03-typed-followup",
            PanelView(
                mode="compact",
                conversation=one_turn,
                pending=second_question,
                busy=True,
            ),
            False,
        ),
        ("04-followup-answer", PanelView(mode="compact", conversation=two_turns), False),
        ("05-expanded", PanelView(mode="expanded", conversation=two_turns), False),
        ("06-editable", PanelView(mode="compact", conversation=editable_turn), False),
        (
            "07-failed",
            PanelView(
                mode="compact", conversation=editable_turn, error=ERROR_TEXT
            ),
            False,
        ),
        (
            "08-hotkey-empty",
            PanelView(mode="compact", conversation=empty_editable),
            True,
        ),
        (
            "09-no-selection",
            PanelView(mode="compact", notice=NOTICE_TEXT),
            False,
        ),
        (
            "10-screen-area",
            PanelView(mode="compact", conversation=area_conversation),
            False,
        ),
        (
            "11-sources",
            PanelView(mode="compact", conversation=sourced_conversation),
            False,
        ),
    ]


def _pump(root: tk.Tk, milliseconds: int) -> None:
    end = time.monotonic() + max(0, milliseconds) / 1000.0
    while time.monotonic() < end:
        try:
            root.update()
        except tk.TclError:
            return
        time.sleep(0.01)


def run_demo(shots_dir: Optional[str] = None) -> None:
    enable_dpi_awareness()
    root = tk.Tk()
    root.withdraw()
    panel = AskPanel(root, lambda _name, _payload=None: None)
    if shots_dir:
        os.makedirs(shots_dir, exist_ok=True)
    try:
        for name, view, activate in _demo_states():
            panel.show(view, activate=bool(activate))
            _pump(root, 750)
            if shots_dir:
                rect = panel.bounds()
                if rect:
                    from PIL import ImageGrab

                    x, y, width, height = rect
                    image = ImageGrab.grab(
                        bbox=(x, y, x + width, y + height),
                        all_screens=True,
                    )
                    image.save(os.path.join(shots_dir, f"{name}.png"))
            panel.show(PanelView())
            _pump(root, 250)
    finally:
        panel.close()
        try:
            root.destroy()
        except Exception:
            pass


def main(argv: Optional[List[str]] = None) -> int:
    import argparse

    parser = argparse.ArgumentParser(description="Ask Passport answer panel demo")
    parser.add_argument("--demo", action="store_true")
    parser.add_argument("--shots", metavar="DIR")
    args = parser.parse_args(argv)
    if args.demo:
        run_demo(args.shots)
        return 0
    parser.print_help()
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))


__all__ = [
    "ANSWER_TEXT",
    "AskPanel",
    "CARD_BG",
    "CARD_BORDER",
    "CHECK_STEP_TEXT",
    "ERROR",
    "ERROR_TEXT",
    "STOPPED_TEXT",
    "HANDS_FREE_STOP_TEXT",
    "HANDS_FREE_TEXT",
    "MODES",
    "NEXT_STEP_TEXT",
    "PRESSED_TEXT",
    "NOTICE_TEXT",
    "PANEL_MARGIN",
    "PanelView",
    "may_retry",
    "REPLACE_ERROR_TEXT",
    "REPLACE_NOT_COPIED_TEXT",
    "STARTING_TEXT",
    "ease_settle",
    "next_frame_delay_ms",
    "place_compact",
    "place_expanded",
    "place_guide",
    "reduce",
    "selection_quote",
    "source_sites",
    "sources_text",
    "thumbnail_size",
    "wave_delay_ms",
    "wave_heights",
]
