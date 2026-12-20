"""Halo task panel: a pure renderer and a thin clickable layered window."""

from __future__ import annotations

import math
import time
from dataclasses import dataclass, replace
from functools import lru_cache
from typing import Any, Callable, Dict, List, Optional, Tuple

from PIL import Image, ImageDraw

from .layered import SceneWindow
from .motion import SWAP
from .overlay import _rgb
from .silk import (
    DANGER_FILL,
    DANGER_TEXT,
    FIXED_FRAME,
    INK,
    LABEL,
    OPAL_1,
    OPAL_2,
    OPAL_3,
    PANEL_TOP,
    WARN,
    SilkVoice,
    WaveOrigin,
    reduced_motion,
    silk_image,
    text_font,
    working_wave,
)
from .stage import FOREVER, Element, Plate, Rect, Scene, picture_element, rounded_mask

STATES = ("consent", "working", "confirm", "waiting", "done", "partial", "failed", "stopped")
QUESTIONS = ("consent", "confirm", "waiting")
# States the user can shrink to a pill, to see and use the screen under the card.
COLLAPSIBLE = ("working", "waiting")

CONSENT_DETAIL = (
    "It can click and type in your apps, read and change your files, and run commands. "
    "DeepSeek sees what it works on. Passport asks this once, then once for each app. "
    "You can stop a task anytime."
)
WAITING_DETAIL = "Press Continue when it's done, or hold \u25bc and answer."

TAG_TEXT = {
    "consent": "Permission needed",
    "working": "Working",
    "confirm": "Needs your OK",
    "waiting": "Waiting for you",
    "done": "Done",
    "partial": "Not finished",
    "failed": "Couldn't finish",
    "stopped": "Stopped",
}

BACKGROUND_TAG = "Working in the background"

BUTTONS: Dict[str, Tuple[Tuple[str, str, str], ...]] = {
    "consent": (("allow", "Allow", "primary"), ("deny", "Not now", "neutral")),
    "working": (("stop", "Stop", "danger"),),
    "confirm": (("allow", "Allow", "primary"), ("stop", "Stop", "danger")),
    "waiting": (("continue", "Continue", "primary"), ("stop", "Stop", "danger")),
    "done": (("close", "Close", "neutral"),),
    "partial": (("close", "Close", "neutral"),),
    "failed": (("close", "Close", "neutral"),),
    "stopped": (("close", "Close", "neutral"),),
}
RESULT_BUTTONS = (("copy", "Copy", "primary"), ("close", "Close", "neutral"))
COPIED_LABEL = "Copied"

ELLIPSIS = "\u2026"

PANEL_WIDTH = 386
PANEL_RADIUS = 22
PANEL_PADDING = 19
SHADOW_MARGIN = 30
SHADOW_OFFSET_Y = 14
SHADOW_BLUR = 10

CONTENT_GAP = 12
TAG_LINE_H = 16
TAG_DOT = 6
TAG_DOT_GAP = 6
TITLE_GAP = 4
TITLE_FONT_PX = 17
TITLE_LINE_H = 23
TITLE_MAX_LINES = 3
FINAL_TITLE_MAX_LINES = 6
BLOCK_GAP = 9
QUOTE_PAD_X = 12
QUOTE_PAD_Y = 9
QUOTE_BAR = 2
QUOTE_LINE_H = 18
QUOTE_MAX_LINES = 2
DETAIL_LINE_H = 19
PARAGRAPH_GAP = 6
DETAIL_ALPHA = 209
STEPS_GAP_TOP = 12
STEPS_PAD_TOP = 8
STEPS_LINE_H = 17
STEPS_LINE_GAP = 2
STEPS_MAX = 4
STEPS_DONE_ALPHA = 158
STEP_MARK_W = 9
STEP_MARK_H = 7
STEP_MARK_STROKE = 1.6
STEP_MARK_COLUMN = 16
STEP_DOT = 6
ACTIONS_GAP_TOP = 15
BUTTON_HEIGHT = 34
BUTTON_GAP = 6
BUTTON_RADIUS = 9
MARK_SIZE = 32
EDGE_ALPHA = 28
SEPARATOR_ALPHA = 36

COMPACT_WIDTH = 320
COMPACT_HEIGHT = 56
COMPACT_RADIUS = 18
COMPACT_PAD_X = 14
COMPACT_SILK_WIDTH = 56
COMPACT_SILK_HEIGHT = 26
COMPACT_GAP = 11
COMPACT_STOP = 30
COMPACT_TEXT_GAP = 2

STOPPED_FILL = "#64748b"
MARK_INK = "#301e12"

DONE_HIDE_MS = 8000
STOPPED_HIDE_MS = 3000
# A result stays as long as ▼ can follow it up (CONTEXT_SECONDS in task_controller).
RESULT_HIDE_MS = 60_000
COLLAPSE_SIZE = 26
COLLAPSE_GLYPH = 10
LINGER_MS = 2500
CLICK_GUARD = 0.35
DOUBLE_CLICK = 0.5
BACKGROUND_MARGIN = 24
BOTTOM_FRACTION = 0.08

SMOOTH = 4
_BEARING = 2
MARK_LIFE = 0.45
MARK_GROW = 0.32
MARK_DRAW = (0.12, 0.38)
CHECK_LIFE = 0.22
TEXT_RISE = 6
HOVER = 0.6
TINT = ("#ffffff", 46)
PRIMARY_TINT = (OPAL_2, 110)


@dataclass(frozen=True)
class TaskPanelView:
    state: str
    goal: str = ""
    title: str = ""
    detail: str = ""
    steps: Tuple[Tuple[str, bool], ...] = ()
    background: bool = False
    copied: bool = False
    # The label of a button that opens what the task made, such as "Open report.docx".
    open_label: str = ""

    @property
    def has_result(self) -> bool:
        """The task ended with something to read, so the card waits for the reader."""
        return self.state in ("done", "partial") and bool(self.detail or "://" in self.title)

    def __post_init__(self) -> None:
        if self.state not in STATES:
            raise ValueError(f"invalid task panel state: {self.state!r}")
        normalized: List[Tuple[str, bool]] = []
        for step in tuple(self.steps or ()):
            if isinstance(step, (tuple, list)) and len(step) >= 2:
                normalized.append((str(step[0]), bool(step[1])))
            else:
                normalized.append((str(step), False))
        object.__setattr__(self, "steps", tuple(normalized))
        object.__setattr__(
            self, "goal", "" if self.goal is None else str(self.goal)
        )
        object.__setattr__(
            self, "title", "" if self.title is None else str(self.title)
        )
        object.__setattr__(
            self, "detail", "" if self.detail is None else str(self.detail)
        )
        object.__setattr__(self, "background", bool(self.background))
        object.__setattr__(
            self, "open_label", "" if self.open_label is None else str(self.open_label)
        )


@dataclass(frozen=True)
class PanelPicture:
    """What the panel shows for one view, in screen pixels."""

    plates: Tuple[Plate, ...]
    elements: Tuple[Element, ...]
    hits: Dict[str, Rect]


def _finite(value: Any, fallback: float) -> float:
    try:
        number = float(value)
    except (TypeError, ValueError):
        return fallback
    if math.isnan(number) or math.isinf(number):
        return fallback
    return number


def _panel_scale(scale: Any) -> float:
    factor = _finite(scale, 1.0)
    if factor <= 0.0:
        return 1.0
    return min(factor, 8.0)


def _px(value: float, scale: float) -> int:
    return max(1, int(round(value * scale)))


def _gap(value: float, scale: float) -> int:
    return max(0, int(round(value * scale)))


def _rgba(color: str, alpha: int = 255) -> Tuple[int, int, int, int]:
    red, green, blue = _rgb(color)
    return red, green, blue, max(0, min(255, int(alpha)))


def _text_width(font: Any, text: str) -> float:
    try:
        return float(font.getlength(text))
    except Exception:
        pass
    try:
        return float(font.getsize(text)[0])
    except Exception:
        return float(len(text)) * 7.0


def _max_prefix(font: Any, text: str, max_width: float) -> int:
    low, high = 0, len(text)
    while low < high:
        mid = (low + high + 1) // 2
        if _text_width(font, text[:mid]) <= max_width:
            low = mid
        else:
            high = mid - 1
    if low == 0 and text and max_width > 0:
        return 1
    return low


def _append_ellipsis(font: Any, line: str, max_width: float) -> str:
    budget = max_width - _text_width(font, ELLIPSIS)
    if budget <= 0:
        return ""
    low, high = 0, len(line)
    while low < high:
        mid = (low + high + 1) // 2
        if _text_width(font, line[:mid].rstrip()) <= budget:
            low = mid
        else:
            high = mid - 1
    return line[:low].rstrip() + ELLIPSIS


def _wrap_text(
    text: Any, font: Any, max_width: float, max_lines: Optional[int]
) -> List[str]:
    collapsed = " ".join(str(text).split())
    if not collapsed or max_width <= 0:
        return []
    lines: List[str] = []
    current = ""
    for word in collapsed.split(" "):
        while word and _text_width(font, word) > max_width:
            prefix = _max_prefix(font, word, max_width)
            if current:
                lines.append(current)
                current = ""
            lines.append(word[:prefix])
            word = word[prefix:]
        if not word:
            continue
        if not current:
            current = word
        elif _text_width(font, current + " " + word) <= max_width:
            current = current + " " + word
        else:
            lines.append(current)
            current = word
    if current:
        lines.append(current)
    if max_lines is not None and len(lines) > max_lines:
        kept = lines[:max_lines]
        kept[-1] = _append_ellipsis(font, kept[-1], max_width)
        return kept
    return lines


@lru_cache(maxsize=128)
def _lines(text: str, px: int, bold: bool, width: int, limit: Optional[int]) -> Tuple[str, ...]:
    return tuple(_wrap_text(text, text_font(text, px, bold), width, limit))


def _paragraphs(
    text: str, px: int, width: int, line_h: int, gap: int, room: float
) -> List[Tuple[str, int]]:
    """Every line that fits in ``room`` with its offset, and an ellipsis when some do not."""
    placed: List[Tuple[str, int]] = []
    y = 0
    for part in text.split("\n"):
        for line in _lines(part, px, False, width, None):
            if placed and y + line_h > room:
                last, at = placed[-1]
                placed[-1] = (_append_ellipsis(text_font(last, px, False), last, width), at)
                return placed
            placed.append((line, y))
            y += line_h
        y += gap
    return placed


@lru_cache(maxsize=256)
def _text(text: str, px: int, bold: bool, height: int, color: str = INK) -> Image.Image:
    """One line of text. Every line of a size shares a baseline, whatever its letters."""
    font = text_font(text, px, bold)
    image = Image.new(
        "RGBA", (int(math.ceil(_text_width(font, text))) + 2 * _BEARING, height), _rgba(color, 0)
    )
    box = font.getbbox("Hg")
    ImageDraw.Draw(image).text(
        (_BEARING, round((height - box[1] - box[3]) / 2.0)), text, font=font, fill=_rgba(color)
    )
    return image


@lru_cache(maxsize=64)
def _shape(width: int, height: int, radius: int, color: str, alpha: int = 255) -> Image.Image:
    image = Image.new("RGBA", (width, height), _rgba(color))
    image.putalpha(rounded_mask(width, height, radius).point(lambda value: value * alpha // 255))
    return image


def _ease_out(t: float) -> float:
    return 1.0 - (1.0 - min(1.0, max(0.0, t))) ** 3


def _overshoot(t: float) -> float:
    """Ease out, pass the target by a little and come back."""
    back = min(1.0, max(0.0, t)) - 1.0
    return 1.0 + 3.2 * back ** 3 + 2.2 * back ** 2


def _stroke(draw: ImageDraw.ImageDraw, points: Any, amount: float, width: float, fill: Any) -> None:
    """The first ``amount`` of a line through ``points``, with round ends."""
    lengths = [math.dist(a, b) for a, b in zip(points, points[1:])]
    left = sum(lengths) * amount
    path = [points[0]]
    for a, b, length in zip(points, points[1:], lengths):
        if left <= 0.0:
            break
        part = min(1.0, left / length)
        path.append((a[0] + (b[0] - a[0]) * part, a[1] + (b[1] - a[1]) * part))
        left -= length
    if len(path) < 2:
        return
    draw.line(path, fill=fill, width=max(1, round(width)), joint="curve")
    half = width / 2.0
    for x, y in (path[0], path[-1]):
        draw.ellipse((x - half, y - half, x + half, y + half), fill=fill)


@lru_cache(maxsize=128)
def _mark(state: str, size: int, box: int, frame: int) -> Image.Image:
    """The state's round badge, ``frame`` sixtieths of a second after it appeared."""
    age = frame / 60.0
    unit = size / 32.0 * SMOOTH * (0.6 + 0.4 * _overshoot(age / MARK_GROW))
    middle = box * SMOOTH / 2.0
    start, end = MARK_DRAW
    drawn = _ease_out((age - start) / (end - start))
    badge, ink = {
        "done": (OPAL_3, INK), "stopped": (STOPPED_FILL, INK)
    }.get(state, (WARN, MARK_INK))
    image = Image.new("RGBA", (box * SMOOTH, box * SMOOTH), _rgba(badge, 0))
    draw = ImageDraw.Draw(image)

    def around(x0: float, y0: float, x1: float, y1: float) -> Tuple[float, ...]:
        return middle + x0 * unit, middle + y0 * unit, middle + x1 * unit, middle + y1 * unit

    draw.ellipse(around(-16, -16, 16, 16), fill=_rgba(badge))
    if state == "done":
        points = [(middle + x * unit, middle + y * unit) for x, y in ((-7, 0), (-2, 5), (7, -6))]
        _stroke(draw, points, drawn, 3 * unit, _rgba(ink))
    elif drawn > 0.0:
        layer = Image.new("RGBA", image.size, _rgba(ink, 0))
        glyph, fill = ImageDraw.Draw(layer), _rgba(ink, int(255 * drawn))
        if state in QUESTIONS:
            glyph.rounded_rectangle(around(-5.5, -6, -1.5, 6), radius=unit, fill=fill)
            glyph.rounded_rectangle(around(1.5, -6, 5.5, 6), radius=unit, fill=fill)
        elif state == "stopped":
            glyph.rounded_rectangle(around(-5.5, -5.5, 5.5, 5.5), radius=2 * unit, fill=fill)
        else:
            glyph.rounded_rectangle(around(-1.7, -8, 1.7, 2.5), radius=1.7 * unit, fill=fill)
            glyph.ellipse(around(-2, 4.5, 2, 8.5), fill=fill)
        image.alpha_composite(layer)
    return image.resize((box, box), Image.LANCZOS)


@lru_cache(maxsize=64)
def _step_check(width: int, height: int, stroke: float, frame: int) -> Image.Image:
    pad = SMOOTH + stroke * SMOOTH / 2.0
    right, bottom = width * SMOOTH - pad, height * SMOOTH - pad
    image = Image.new("RGBA", (width * SMOOTH, height * SMOOTH), _rgba(OPAL_1, 0))
    points = [(pad, pad + (bottom - pad) * 0.6), (pad + (right - pad) * 0.375, bottom), (right, pad)]
    amount = _ease_out(frame / 60.0 / (CHECK_LIFE - 0.02))
    _stroke(ImageDraw.Draw(image), points, amount, stroke * SMOOTH, _rgba(OPAL_1))
    return image.resize((width, height), Image.LANCZOS)


def _frame(age: float, life: float) -> int:
    return round(min(age, life) * 60.0)


def _card_rect(work_area: Rect, width: int, height: int, scale: float) -> Rect:
    """Every card lives in the corner, out of the way of what the user needs to see."""
    _left, _top, right, bottom = work_area
    edge = _px(BACKGROUND_MARGIN, scale)
    x, y = right - edge - width, bottom - edge - height
    return x, y, x + width, y + height


def _play(size: int, color: str) -> Image.Image:
    image = Image.new("RGBA", (size, size), (0, 0, 0, 0))
    ImageDraw.Draw(image).polygon(
        [(size * 0.18, 0), (size * 0.18, size), (size, size / 2)], fill=_rgba(color)
    )
    return image


def _card(rect: Rect, radius: int, scale: float) -> Plate:
    return Plate(
        "card", rect, _px(radius, scale), _px(SHADOW_MARGIN, scale),
        _px(SHADOW_OFFSET_Y, scale), _px(SHADOW_BLUR, scale),
    )


def _button(
    name: str, rect: Rect, radius: int, colors: Tuple[str, int], tint: Tuple[str, int],
    label: Image.Image, hover: Optional[str], pressed: Optional[str], scale: float,
) -> List[Element]:
    x, y, right, bottom = rect
    width, height = right - x, bottom - y
    glow = 1.0 if pressed == name else HOVER if hover == name else 0.0
    common = {"clip": "card", "pin": "bottom", "delay": 0.06}
    return [
        picture_element(("button", name, width), _shape(width, height, radius, *colors), x, y, **common),
        picture_element(
            ("tint", name, width), _shape(width, height, radius, *tint), x, y, alpha=glow, **common
        ),
        picture_element(
            ("label", name, label.width), label, x + (width - label.width) // 2,
            y + (height - label.height) // 2 + (_px(1, scale) if pressed == name else 0), **common,
        ),
    ]


def _pill(view, scale, work_area, wave, hover, pressed) -> PanelPicture:
    """The card shrunk to one line. A click on it brings the card back."""
    rect = _card_rect(work_area, _px(COMPACT_WIDTH, scale), _px(COMPACT_HEIGHT, scale), scale)
    left, top, right, bottom = rect
    height, pad = bottom - top, _px(COMPACT_PAD_X, scale)
    silk_w, silk_h = _px(COMPACT_SILK_WIDTH, scale), _px(COMPACT_SILK_HEIGHT, scale)
    stop = _px(COMPACT_STOP, scale)
    stop_x, stop_y = right - pad - stop, top + (height - stop) // 2
    text_x = left + pad + silk_w + _px(COMPACT_GAP, scale)
    text_w = stop_x - _px(8, scale) - text_x
    tag_h, title_h = _px(14, scale), _px(17, scale)
    elements = [
        Element(
            "wave-small", lambda _: wave(silk_w, silk_h), left + pad, top + (height - silk_h) // 2,
            silk_w, silk_h, life=FOREVER, clip="card",
        )
    ]
    title = _lines(view.title, _px(13, scale), True, text_w, 1)
    block = tag_h + (_px(COMPACT_TEXT_GAP, scale) + title_h if title else 0)
    y = top + (height - block) // 2
    words = BACKGROUND_TAG if view.background and view.state == "working" else TAG_TEXT[view.state]
    tag = _text(words, _px(11, scale), True, tag_h, LABEL)
    elements.append(picture_element("pill-tag", tag, text_x - _BEARING, y, clip="card"))
    for line in title:
        elements.append(
            picture_element(
                ("pill-title", line), _text(line, _px(13, scale), True, title_h), text_x - _BEARING,
                y + block - title_h, clip="card", rise=_px(TEXT_RISE, scale), delay=SWAP,
            )
        )
    hit = (stop_x, stop_y, stop_x + stop, stop_y + stop)
    square = _px(9, scale)
    if view.state == "waiting":
        name = "continue"
        elements += _button(
            name, hit, stop // 2, (INK, 255), PRIMARY_TINT, _play(_px(10, scale), PANEL_TOP),
            hover, pressed, scale,
        )
    else:
        name = "stop"
        elements += _button(
            name, hit, stop // 2, (DANGER_FILL, 255), TINT,
            _shape(square, square, _px(2, scale), DANGER_TEXT), hover, pressed, scale,
        )
    # The button comes first, so a click on it is not a click on the pill.
    return PanelPicture((_card(rect, COMPACT_RADIUS, scale),), tuple(elements), {name: hit, "expand": rect})


def panel_picture(
    view: TaskPanelView,
    scale: float,
    work_area: Rect,
    wave: Callable[[int, int], Image.Image],
    hover: Optional[str] = None,
    pressed: Optional[str] = None,
    collapsed: bool = False,
) -> PanelPicture:
    """Lay out a view. Equal keys in two pictures are what glides between them."""
    working = view.state == "working"
    if collapsed and view.state in COLLAPSIBLE:
        return _pill(view, scale, work_area, wave, hover, pressed)

    width, pad = _px(PANEL_WIDTH, scale), _px(PANEL_PADDING, scale)
    content = width - 2 * pad
    rise = _px(TEXT_RISE, scale)
    body, title_px = _px(13, scale), _px(TITLE_FONT_PX, scale)
    elements: List[Element] = []

    def put(key: Any, image: Image.Image, x: float, y: float, **extra: Any) -> None:
        elements.append(picture_element(key, image, round(x), round(y), clip="card", **extra))

    # Coordinates below are relative to the card's content box until the height is known.
    if working:
        silk_w, y = _px(180, scale), _px(82, scale)
        silk_h = y
        elements.append(
            Element(
                "wave", lambda _: wave(silk_w, silk_h), (content - silk_w) // 2, 0,
                silk_w, silk_h, life=FOREVER, clip="card",
            )
        )
    else:
        size, state = _px(MARK_SIZE, scale), view.state
        spare = math.ceil(size / 8)
        box, y = size + 2 * spare, size
        elements.append(
            Element(
                ("mark", state), lambda age: _mark(state, size, box, _frame(age, MARK_LIFE)),
                (content - box) // 2, -spare, box, box, life=MARK_LIFE, clip="card", delay=0.05,
            )
        )
    y += _px(CONTENT_GAP, scale)

    tag_h, dot = _px(TAG_LINE_H, scale), _px(TAG_DOT, scale)
    put("tag-dot", _shape(dot, dot, dot // 2, LABEL), 0, y + (tag_h - dot) // 2 - _px(1, scale))
    put(
        ("tag", view.state), _text(TAG_TEXT[view.state], _px(12, scale), True, tag_h, LABEL),
        dot + _gap(TAG_DOT_GAP, scale) - _BEARING, y, delay=SWAP,
    )
    y += tag_h

    limit = FINAL_TITLE_MAX_LINES if view.state in ("done", "partial", "failed") else TITLE_MAX_LINES
    title = _lines(view.title, title_px, True, content, limit)
    if title:
        y += _px(TITLE_GAP, scale)
        for index, line in enumerate(title):
            put(
                ("title", view.title, index), _text(line, title_px, True, _px(TITLE_LINE_H, scale)),
                -_BEARING, y, rise=rise, delay=SWAP,
            )
            y += _px(TITLE_LINE_H, scale)

    bar, quote_pad = _px(QUOTE_BAR, scale), _px(QUOTE_PAD_X, scale)
    # What follows the first paragraph is for the task, such as where selected text is saved.
    quote = _lines(view.goal.strip().split("\n\n")[0], body, False, content - 2 * quote_pad - bar, QUOTE_MAX_LINES)
    if quote:
        y += _px(BLOCK_GAP, scale)
        line_h, pad_y = _px(QUOTE_LINE_H, scale), _px(QUOTE_PAD_Y, scale)
        height = 2 * pad_y + len(quote) * line_h
        put(("quote-box", height), _quote_box(content, height, bar, _px(BUTTON_RADIUS, scale)), 0, y)
        for index, line in enumerate(quote):
            put(
                ("quote", line, index), _text(line, body, False, line_h),
                bar + quote_pad - _BEARING, y + pad_y + index * line_h,
            )
        y += height

    detail = view.detail or {"consent": CONSENT_DETAIL}.get(view.state, "")
    if view.state == "waiting":
        detail = f"{detail}\n{WAITING_DETAIL}".strip()
    footer = _px(ACTIONS_GAP_TOP, scale) + _px(BUTTON_HEIGHT, scale) + 2 * pad
    room = round((work_area[3] - work_area[1]) * (1 - BOTTOM_FRACTION)) - _px(BACKGROUND_MARGIN, scale)
    start, line_h = y + _px(BLOCK_GAP, scale), _px(DETAIL_LINE_H, scale)
    space = room - footer - start if view.has_result else math.inf
    lines = _paragraphs(detail, body, content, line_h, _px(PARAGRAPH_GAP, scale), space)
    for index, (line, at) in enumerate(lines):
        put(
            ("detail", line, index), _text(line, body, False, line_h),
            -_BEARING, start + at, alpha=DETAIL_ALPHA / 255.0, rise=rise, delay=SWAP,
        )
        y = start + at + line_h

    shown = [] if view.has_result else list(enumerate(view.steps))[-STEPS_MAX:]
    if shown:
        y += _px(STEPS_GAP_TOP, scale)
        put("separator", _shape(content, 1, 0, "#ffffff", SEPARATOR_ALPHA), 0, y)
        y += 1 + _px(STEPS_PAD_TOP, scale)
        line_h, column = _px(STEPS_LINE_H, scale), _px(STEP_MARK_COLUMN, scale)
        mark_w, mark_h = _px(STEP_MARK_W + 4, scale), _px(STEP_MARK_H + 4, scale)
        dot, stroke = _px(STEP_DOT, scale), STEP_MARK_STROKE * scale
        middle = STEP_MARK_W * scale / 2.0
        for index, (label, done) in shown:
            for line in _lines(label, body, False, content - column, 1):
                put(
                    ("step", index, line), _text(line, body, False, line_h), column - _BEARING, y,
                    alpha=STEPS_DONE_ALPHA / 255.0 if done else 1.0, delay=SWAP,
                )
            if done:
                elements.append(
                    Element(
                        ("step-check", index),
                        lambda age: _step_check(mark_w, mark_h, stroke, _frame(age, CHECK_LIFE)),
                        round(middle - mark_w / 2.0), round(y + (line_h - mark_h) / 2.0) - _px(1, scale),
                        mark_w, mark_h, life=CHECK_LIFE, clip="card", delay=SWAP,
                    )
                )
            else:
                put(
                    ("step-dot", index), _shape(dot, dot, dot // 2, LABEL),
                    middle - dot / 2.0, y + (line_h - dot) // 2 - _px(1, scale), delay=SWAP,
                )
            y += line_h + _gap(STEPS_LINE_GAP, scale)
        y -= _gap(STEPS_LINE_GAP, scale)

    y += _px(ACTIONS_GAP_TOP, scale)
    button_h, gap = _px(BUTTON_HEIGHT, scale), _gap(BUTTON_GAP, scale)
    rect = _card_rect(work_area, width, y + button_h + 2 * pad, scale)
    left, top = rect[0] + pad, rect[1] + pad
    placed = [replace(item, x=item.x + left, y=item.y + top) for item in elements]
    hits: Dict[str, Rect] = {}
    if view.state in COLLAPSIBLE:
        size, glyph = _px(COLLAPSE_SIZE, scale), _px(COLLAPSE_GLYPH, scale)
        corner = rect[2] - pad - size + _px(6, scale), rect[1] + pad - _px(6, scale)
        hits["collapse"] = (*corner, corner[0] + size, corner[1] + size)
        placed += _button(
            "collapse", hits["collapse"], size // 2, ("#ffffff", EDGE_ALPHA), TINT,
            _shape(glyph, _px(2, scale), _px(1, scale), INK), hover, pressed, scale,
        )
    specs = _buttons(view)
    room = content - gap * (len(specs) - 1)
    x = left
    for index, (name, label, kind) in enumerate(specs):
        end = x + room // len(specs) + (1 if index < room % len(specs) else 0)
        hits[name] = (x, top + y, end, top + y + button_h)
        fill, ink, tint = {
            "primary": ((INK, 255), PANEL_TOP, PRIMARY_TINT),
            "danger": ((DANGER_FILL, 255), DANGER_TEXT, TINT),
        }.get(kind, (("#ffffff", EDGE_ALPHA), INK, TINT))
        placed += _button(
            name, hits[name], _px(BUTTON_RADIUS, scale), fill, tint,
            _text(COPIED_LABEL if name == "copy" and view.copied else label, _px(12, scale), True, button_h, ink),
            hover, pressed, scale,
        )
        x = end + gap
    return PanelPicture((_card(rect, PANEL_RADIUS, scale),), tuple(placed), hits)


@lru_cache(maxsize=16)
def _buttons(view: TaskPanelView) -> Tuple[Tuple[str, str, str], ...]:
    if view.open_label and view.state in ("done", "partial"):
        copy = (("copy", "Copy", "neutral"),) if view.has_result else ()
        return (("open", view.open_label, "primary"),) + copy + (("close", "Close", "neutral"),)
    return RESULT_BUTTONS if view.has_result else BUTTONS[view.state]


def _quote_box(width: int, height: int, bar: int, radius: int) -> Image.Image:
    image = _shape(width, height, radius, "#ffffff", EDGE_ALPHA).copy()
    side = Image.new("RGBA", (bar, height), _rgba(LABEL))
    side.putalpha(rounded_mask(width, height, radius).crop((0, 0, bar, height)))
    image.paste(side, (0, 0))
    return image


def render_panel(
    view: TaskPanelView, scale: float = 1.0, t: float = 0.0, collapsed: Optional[bool] = None
) -> Tuple[Image.Image, Dict[str, Rect]]:
    """The panel at rest, with its button rectangles in image pixels. A background task
    starts collapsed, as the panel shows it."""
    factor = _panel_scale(scale)
    level, phase = FIXED_FRAME if reduced_motion() else working_wave(_finite(t, 0.0))
    picture = panel_picture(
        view, factor, (0, 0, 1920, 1080), lambda width, height: silk_image(width, height, level, phase),
        collapsed=view.background if collapsed is None else collapsed,
    )
    scene = Scene(still=True)
    scene.set(picture.plates, picture.elements, 0.0)
    image, x, y = scene.frame(1.0)
    return image, {
        name: (left - x, top - y, right - x, bottom - y)
        for name, (left, top, right, bottom) in picture.hits.items()
    }


def _within(rect: Rect, point: Optional[Tuple[int, int]]) -> bool:
    return point is not None and rect[0] <= point[0] < rect[2] and rect[1] <= point[1] < rect[3]


class TaskPanel:
    """The task card: what it shows, what the pointer does, when it leaves."""

    def __init__(
        self,
        root: Any,
        scale: float = 1.0,
        window_factory: Optional[Callable[..., Any]] = None,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._root = root
        self._scale = _panel_scale(scale)
        self._clock = clock
        self._window = (window_factory or SceneWindow)(root, self._scale, self._on_pointer, clock)
        self._voice = SilkVoice(clock)
        self._view: Optional[TaskPanelView] = None
        self._work_area: Rect = (0, 0, 1920, 1080)
        self._picture = PanelPicture((), (), {})
        self._pointer: Optional[Tuple[int, int]] = None
        self._pressed: Optional[str] = None
        self._lit: Tuple[Optional[str], Optional[str]] = (None, None)
        self._guarded: Dict[str, float] = {}
        self._shown = False
        self._collapsed = False
        self._leave_job: Any = None
        self.on_allow: Optional[Callable[[], None]] = None
        self.on_deny: Optional[Callable[[], None]] = None
        self.on_stop: Optional[Callable[[], None]] = None
        self.on_close: Optional[Callable[[], None]] = None
        self.on_continue: Optional[Callable[[], None]] = None
        self.on_open: Optional[Callable[[], None]] = None

    def prepare(self) -> None:
        """Build the window and warm the drawing caches, so the first card is on time."""
        self._window.prepare()
        render_panel(TaskPanelView("working", goal="Goal", title="Title", steps=(("Step", False),)), self._scale)

    def show(
        self, view: TaskPanelView, work_area: Rect, origin: Optional[WaveOrigin] = None
    ) -> None:
        """Show a card. With ``origin`` it grows out of the wave that was listening."""
        self._work_area = work_area
        self._shown = True
        self._pointer = None
        self._view = None
        # A background task starts as the pill; the user can open it.
        self._collapsed = view.background
        takes = (
            origin is not None
            and view.state == "working"
            and not view.background
            and _within(work_area, (origin.rect[0], origin.rect[1]))
        )
        self._voice = origin.voice if takes else SilkVoice(self._clock)
        self._voice.work(True)
        self._set_view(view, {"wave": origin.rect, "card": origin.rect} if takes else None)
        if takes:
            origin.release()

    def update(self, view: TaskPanelView) -> None:
        if self._shown:
            self._set_view(view)

    def hide(self) -> None:
        self._shown = False
        self._cancel_leave()
        self._window.dismiss()

    def close(self) -> None:
        self._shown = False
        self._cancel_leave()
        self._window.close()

    def _set_view(self, view: TaskPanelView, starts: Optional[Dict[str, Rect]] = None) -> None:
        if self._question(view) not in (None, self._question(self._view)):
            self._guard("allow", CLICK_GUARD)
            self._guard("continue", CLICK_GUARD)
            self._pressed = None
        if self._view is None or self._view.state != view.state:
            self._pressed = None
            if view.state != "working":
                # A question or a result needs the user: the card opens again.
                self._collapsed = False
            # A result puts these where Stop was.
            self._guard("copy", CLICK_GUARD)
            self._guard("close", CLICK_GUARD)
            self._guard("open", CLICK_GUARD)
        self._view = view
        self._present(starts)
        self._cancel_leave()
        if self._leaves(view):
            self._leave_after(STOPPED_HIDE_MS if view.state == "stopped" else DONE_HIDE_MS)
        elif view.state in ("done", "partial", "failed"):
            self._leave_after(RESULT_HIDE_MS)

    @staticmethod
    def _leaves(view: TaskPanelView) -> bool:
        if view.state == "stopped":
            return True
        return view.state == "done" and not view.has_result and not view.open_label

    def _copy(self) -> None:
        self._root.clipboard_clear()
        self._root.clipboard_append(f"{self._view.title}\n\n{self._view.detail}".strip())
        self._set_view(replace(self._view, copied=True))

    @staticmethod
    def _question(view: Optional[TaskPanelView]) -> Optional[Tuple[str, ...]]:
        if view is None or view.state not in QUESTIONS:
            return None
        return view.state, view.title, view.goal, view.detail

    def _guard(self, name: str, seconds: float) -> None:
        """Ignore a button for a moment, because it may appear under a moving finger."""
        self._guarded[name] = self._clock() + seconds

    def _hovered(self) -> Optional[str]:
        return next(
            (name for name, rect in self._picture.hits.items() if _within(rect, self._pointer)), None
        )

    def _present(self, starts: Optional[Dict[str, Rect]] = None) -> None:
        self._lit = (self._hovered(), self._pressed)
        self._picture = panel_picture(
            self._view, self._scale, self._work_area,
            lambda width, height: self._voice.picture(width, height), *self._lit,
            collapsed=self._collapsed,
        )
        self._window.present(self._picture.plates, self._picture.elements, starts)

    def _on_pointer(self, kind: str, x: int, y: int) -> None:
        if not self._shown:
            return
        self._pointer = None if kind == "leave" else (x, y)
        name = self._hovered()
        fire = None
        if kind == "press":
            self._pressed = None if self._clock() < self._guarded.get(name, 0.0) else name
        elif kind == "release":
            fire, self._pressed = (name if name == self._pressed else None), None
        if (name, self._pressed) != self._lit:
            self._window.set_cursor("hand2" if name else "")
            self._present()
        if self._leaves(self._view) and self._leave_job is None and not self._on_card():
            self._leave_after(LINGER_MS)
        if fire == "allow":
            # Stop takes this place now. The second half of a double click must not press it.
            self._guard("stop", DOUBLE_CLICK)
        if fire == "copy":
            self._copy()
            return
        if fire in ("collapse", "expand"):
            self._collapsed = fire == "collapse"
            # The card's buttons open under the finger that opened it.
            for name in ("stop", "continue", "allow"):
                self._guard(name, CLICK_GUARD)
            self._pressed = None
            self._present()
            return
        callback = getattr(self, f"on_{fire}") if fire else None
        if callback is not None:
            callback()

    def _on_card(self) -> bool:
        return any(_within(plate.rect, self._pointer) for plate in self._picture.plates)

    def _cancel_leave(self) -> None:
        if self._leave_job is not None:
            self._root.after_cancel(self._leave_job)
            self._leave_job = None

    def _leave_after(self, delay: int) -> None:
        self._cancel_leave()
        self._leave_job = self._root.after(delay, self._leave)

    def _leave(self) -> None:
        self._leave_job = None
        if self._on_card():
            # Not while the user reads it: go a moment after the pointer leaves.
            self._leave_after(LINGER_MS)
            return
        self.hide()
        if self.on_close is not None:
            self.on_close()
