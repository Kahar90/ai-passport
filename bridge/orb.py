"""Passive companion orb: a Silk strip, a status chip and a transcript bubble.

The pure display model lives at module level so it can be unit tested without a
display.  The :class:`Orb` window is built lazily on the first ``show()`` and
never takes focus.  Transcript text is only ever drawn, never logged.
"""

from __future__ import annotations

import ctypes
import math
import re
import sys
import time
import tkinter as tk
from dataclasses import dataclass
from functools import lru_cache
from typing import Any, Callable, List, Optional, Tuple

from PIL import Image, ImageDraw

from .layered import SceneWindow
from .motion import SWAP
from .overlay import FADE_MS, _rgb, enable_dpi_awareness
from .silk import (
    FIXED_FRAME,
    INK,
    LABEL,
    SilkVoice,
    WaveOrigin,
    reduced_motion,
    silk_image,
    text_font,
    working_wave,
)
from .stage import FOREVER, Element, Plate, picture_element

ORB_STATES = ("hidden", "listening", "thinking", "looking")

ELLIPSIS = "\u2026"

# Design constants (at scale 1).
SILK_WIDTH = 180
SILK_HEIGHT = 82
BUBBLE_TEXT = INK
BUBBLE_LIVE = LABEL
CHIP_TEXT = INK

TRANSCRIPT_MAX_CHARS = 36
TRANSCRIPT_MAX_LINES = 3

_GAP = 10
_CHIP_PAD_X = 10
_CHIP_PAD_Y = 4
_BUBBLE_PAD_X = 18
_BUBBLE_PAD_Y = 10
_BUBBLE_RADIUS = 14
_BUBBLE_LINE_H = 25
_BUBBLE_FONT_PX = 18
_CHIP_FONT_PX = 13
_CARET_W = 2

_SHADOW_MARGIN = 18
_SHADOW_Y = 5
_SHADOW_BLUR = 7
_WORD_RISE = 5

_PREPARE_WORK_AREA = (0, 0, 1920, 1080)


@dataclass(frozen=True)
class OrbView:
    """What the orb shows for one moment.  Holds the transcript to draw only."""

    state: str
    transcript: str = ""
    live: bool = False
    label: str = ""
    level: float = 0.0

    def __post_init__(self) -> None:
        if self.state not in ORB_STATES:
            raise ValueError(f"invalid orb state: {self.state!r}")
        try:
            level = float(self.level)
        except (TypeError, ValueError):
            level = 0.0
        if math.isnan(level) or math.isinf(level):
            level = 0.0
        object.__setattr__(self, "level", min(1.0, max(0.0, level)))


def status_text(view: OrbView) -> str:
    """The chip label for a view."""

    if view.state == "listening":
        return "Listening\u2026"
    if view.state == "thinking":
        return "Thinking\u2026"
    if view.state == "looking":
        return view.label or "Looking\u2026"
    return ""


def _wrap_words(words: List[str], max_chars: int) -> List[str]:
    lines: List[str] = []
    current = ""
    for word in words:
        if not current:
            current = word
        elif len(current) + 1 + len(word) <= max_chars:
            current = current + " " + word
        else:
            lines.append(current)
            current = word
    if current:
        lines.append(current)
    return lines


def fit_transcript(text: str, max_chars: int, max_lines: int) -> List[str]:
    """Word-wrap ``text`` to at most ``max_lines`` lines of ``max_chars``.

    Whitespace is collapsed.  When the text does not fit, the END (newest
    words) is kept and the first line gets a leading ellipsis.  A word longer
    than ``max_chars`` is hard-split.  Empty text gives ``[]``.
    """

    if max_chars < 1 or max_lines < 1:
        return []
    collapsed = " ".join(str(text).split())
    if not collapsed:
        return []

    words: List[str] = []
    for word in collapsed.split(" "):
        while len(word) > max_chars:
            words.append(word[:max_chars])
            word = word[max_chars:]
        if word:
            words.append(word)

    lines = _wrap_words(words, max_chars)

    if len(lines) <= max_lines:
        return lines

    kept = lines[-max_lines:]
    first = kept[0]
    if len(first) + 1 <= max_chars:
        kept[0] = ELLIPSIS + first
    else:
        kept[0] = ELLIPSIS + first[1:]
    return kept


def orb_position(
    work_area: Tuple[int, int, int, int],
    width: int,
    height: int,
    scale: float,
) -> Tuple[int, int]:
    """Top-left corner for a centred orb whose bottom sits at 12% up.

    ``work_area`` is ``(left, top, right, bottom)``.  The orb is horizontally
    centred on the work area; its bottom edge is at 12% of the work area
    height above the work area bottom.
    """

    left, top, right, bottom = work_area
    area_width = right - left
    area_height = bottom - top
    try:
        scale = float(scale)
    except (TypeError, ValueError):
        scale = 1.0
    if math.isnan(scale) or math.isinf(scale) or scale <= 0:
        scale = 1.0
    x = left + (area_width - width) // 2
    bottom_margin = int(round(area_height * 0.12))
    y = bottom - bottom_margin - height
    return int(x), int(y)


def _finite_float(value: Any, fallback: float) -> float:
    try:
        number = float(value)
    except (TypeError, ValueError):
        return fallback
    if math.isnan(number) or math.isinf(number):
        return fallback
    return number


def _normalize_scale(scale: Any) -> float:
    factor = _finite_float(scale, 1.0)
    if factor <= 0.0:
        factor = 1.0
    return min(factor, 8.0)


def orb_frame(view: OrbView, scale: float = 1.0, t: float = 0.0) -> Image.Image:
    """One off-screen Silk frame for ``view`` at time ``t`` seconds."""

    factor = _normalize_scale(scale)
    seconds = _finite_float(t, 0.0)
    width = max(1, int(round(SILK_WIDTH * factor)))
    height = max(1, int(round(SILK_HEIGHT * factor)))
    if reduced_motion():
        level, phase = FIXED_FRAME
    elif view.state == "listening":
        level = view.level
        phase = 1.2 * seconds
    elif view.state in ("thinking", "looking"):
        level, phase = working_wave(seconds)
    else:
        level, phase = 0.0, 0.0
    return silk_image(width, height, level, phase)


def _advance(font: Any, text: str) -> float:
    try:
        return float(font.getlength(text))
    except Exception:
        size = float(getattr(font, "size", 1) or 1)
        return len(text) * size * 0.55


def _text_width(text: str, size: int) -> int:
    return int(math.ceil(max(0.0, _advance(text_font(text, size), text))))


def _render_text(text: str, size: int, color: str, height: int) -> Image.Image:
    font = text_font(text, size)
    width = max(1, int(math.ceil(max(0.0, _advance(font, text)))))
    image = Image.new("RGBA", (width, height), (0, 0, 0, 0))
    draw = ImageDraw.Draw(image)
    try:
        draw.text((0, height / 2.0), text, font=font, fill=color, anchor="lm")
    except Exception:
        try:
            bbox = font.getbbox(text)
            top = (height - (bbox[3] - bbox[1])) / 2.0 - bbox[1]
            draw.text((0, top), text, font=font, fill=color)
        except Exception:
            draw.text((0, 0), text, font=font, fill=color)
    return image


@lru_cache(maxsize=1024)
def _word_image(word: str, size: int, color: str) -> Image.Image:
    height = max(1, int(round(size * _BUBBLE_LINE_H / _BUBBLE_FONT_PX)))
    return _render_text(word, size, color, height)


@lru_cache(maxsize=128)
def _chip_image(text: str, size: int, color: str, height: int) -> Image.Image:
    return _render_text(text, size, color, height)


def _caret_picture(width: int, height: int) -> Callable[[float], Image.Image]:
    color = _rgb(BUBBLE_LIVE)

    def picture(age: float) -> Image.Image:
        opacity = 0.35 + 0.65 * (0.5 + 0.5 * math.cos(2.0 * math.pi * age / 1.1))
        alpha = max(0, min(255, int(round(opacity * 255))))
        return Image.new("RGBA", (width, height), color + (alpha,))

    return picture


def _split_words(text: str) -> List[str]:
    collapsed = " ".join(str(text).split())
    if not collapsed:
        return []
    words: List[str] = []
    for word in collapsed.split(" "):
        while len(word) > TRANSCRIPT_MAX_CHARS:
            words.append(word[:TRANSCRIPT_MAX_CHARS])
            word = word[TRANSCRIPT_MAX_CHARS:]
        if word:
            words.append(word)
    return words


_ALONE = "\u2e80-\u9fff\uac00-\ud7af\uf900-\ufaff\uff00-\uffef"
_PIECE = re.compile(f"[{_ALONE}]|[^{_ALONE}]+")


def _pieces(word: str) -> List[str]:
    """Chinese, Japanese and Korean grow by the character, not by the spaced word."""
    return _PIECE.findall(word)


def _count_pieces(words: List[str]) -> int:
    return sum(len(_pieces(word)) for word in words)


def _token_lines(words: List[str]) -> List[List[str]]:
    lines: List[List[str]] = []
    current: List[str] = []
    length = 0
    for word in words:
        if not current:
            current = [word]
            length = len(word)
        elif length + 1 + len(word) <= TRANSCRIPT_MAX_CHARS:
            current.append(word)
            length += 1 + len(word)
        else:
            lines.append(current)
            current = [word]
            length = len(word)
    if current:
        lines.append(current)
    return lines


def orb_picture(
    view: OrbView,
    scale: float,
    work_area: Tuple[int, int, int, int],
    wave: Callable[[int, int], Image.Image],
) -> Tuple[List[Plate], List[Element]]:
    """The plates and elements for a view, in screen pixels."""

    factor = _normalize_scale(scale)

    def px(value: float) -> int:
        return max(1, int(round(value * factor)))

    silk_w, silk_h = px(SILK_WIDTH), px(SILK_HEIGHT)
    gap = px(_GAP)
    chip_font = px(_CHIP_FONT_PX)
    chip_h = chip_font + 2 * px(_CHIP_PAD_Y)
    bubble_font = px(_BUBBLE_FONT_PX)
    line_h = px(_BUBBLE_LINE_H)
    bubble_pad_x, bubble_pad_y = px(_BUBBLE_PAD_X), px(_BUBBLE_PAD_Y)
    chip_pad_x = px(_CHIP_PAD_X)

    chip_text = status_text(view)
    chip_w = _text_width(chip_text, chip_font) + 2 * chip_pad_x

    lines = fit_transcript(
        view.transcript, TRANSCRIPT_MAX_CHARS, TRANSCRIPT_MAX_LINES
    )
    bubble_h = 0
    bubble_w = 0
    if lines:
        bubble_h = len(lines) * line_h + 2 * bubble_pad_y
        longest = max(_text_width(line, bubble_font) for line in lines)
        caret_extra = px(3 + _CARET_W) if view.live else 0
        bubble_w = max(longest + caret_extra + 2 * bubble_pad_x, px(60))

    center_x, block_bottom = orb_position(work_area, 0, 0, factor)
    chip_bottom = block_bottom
    chip_top = chip_bottom - chip_h
    wave_top = chip_top - gap - silk_h
    bubble_bottom = wave_top - gap
    bubble_top = bubble_bottom - bubble_h

    wave_x = center_x - silk_w // 2
    chip_x = center_x - chip_w // 2
    bubble_x = center_x - bubble_w // 2

    shadow_margin = px(_SHADOW_MARGIN)
    shadow_y = px(_SHADOW_Y)
    shadow_blur = px(_SHADOW_BLUR)

    plates: List[Plate] = []
    elements: List[Element] = []

    if lines:
        plates.append(
            Plate(
                "bubble",
                (bubble_x, bubble_top, bubble_x + bubble_w, bubble_top + bubble_h),
                px(_BUBBLE_RADIUS),
                shadow_margin,
                shadow_y,
                shadow_blur,
            )
        )
    if chip_text:
        plates.append(
            Plate(
                "chip",
                (chip_x, chip_top, chip_x + chip_w, chip_top + chip_h),
                chip_h // 2,
                shadow_margin,
                shadow_y,
                shadow_blur,
            )
        )

    elements.append(
        Element(
            "wave",
            lambda _age: wave(silk_w, silk_h),
            wave_x,
            wave_top,
            silk_w,
            silk_h,
            life=FOREVER,
        )
    )

    if chip_text:
        chip_picture = _chip_image(chip_text, chip_font, CHIP_TEXT, chip_h)
        chip_ix = chip_x + (chip_w - chip_picture.width) // 2
        chip_iy = chip_top + (chip_h - chip_picture.height) // 2
        elements.append(
            picture_element(
                ("chip", chip_text),
                chip_picture,
                chip_ix,
                chip_iy,
                clip="chip",
                delay=SWAP,
            )
        )

    if lines:
        spoken = _split_words(view.transcript)
        overflow = len(_token_lines(spoken)) > TRANSCRIPT_MAX_LINES
        # Counted from the end, so a word keeps its number when the start scrolls away.
        shown = " ".join(lines)[1 if overflow else 0:]
        number = _count_pieces(spoken) - _count_pieces(shown.split())

        color = BUBBLE_LIVE if view.live else BUBBLE_TEXT
        rise = px(_WORD_RISE)
        for line_index, line in enumerate(lines):
            y = bubble_top + bubble_pad_y + line_index * line_h
            has_ellipsis = (
                overflow and line_index == 0 and line.startswith(ELLIPSIS)
            )
            body_start = 1 if has_ellipsis else 0
            line_font = text_font(line, bubble_font)
            if has_ellipsis:
                ellipsis_picture = _word_image(ELLIPSIS, bubble_font, color)
                ellipsis_x = bubble_x + bubble_pad_x
                elements.append(
                    picture_element(
                        "ellipsis",
                        ellipsis_picture,
                        ellipsis_x,
                        y,
                        clip="bubble",
                        rise=rise,
                    )
                )
            body = line[body_start:]
            if not body:
                continue
            cursor = 0
            for word in body.split(" "):
                for piece in _pieces(word):
                    start = body_start + cursor
                    x = bubble_x + bubble_pad_x + int(
                        round(_advance(line_font, line[:start])))
                    elements.append(
                        picture_element(
                            ("word", number, piece, view.live),
                            _word_image(piece, bubble_font, color),
                            x,
                            y,
                            clip="bubble",
                            rise=rise,
                            delay=0.0 if view.live else SWAP,
                        )
                    )
                    number += 1
                    cursor += len(piece)
                cursor += 1

    if view.live and lines:
        last = lines[-1]
        last_font = text_font(last, bubble_font)
        caret_x = (
            bubble_x
            + bubble_pad_x
            + int(round(_advance(last_font, last)))
            + px(3)
        )
        caret_y = bubble_top + bubble_pad_y + (len(lines) - 1) * line_h + px(4)
        caret_w = px(_CARET_W)
        caret_h = max(1, line_h - 2 * px(4))
        elements.append(
            Element(
                "caret",
                _caret_picture(caret_w, caret_h),
                caret_x,
                caret_y,
                caret_w,
                caret_h,
                life=FOREVER,
            )
        )

    return plates, elements


_IS_WINDOWS = sys.platform == "win32"

if _IS_WINDOWS:
    _user32 = ctypes.windll.user32
else:
    _user32 = None


class Orb:
    """A passive on-screen orb with a status chip and a transcript bubble."""

    def __init__(
        self,
        root: Any,
        scale: float = 1.0,
        window_factory: Optional[Callable[..., Any]] = None,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._scale = _normalize_scale(scale)
        self._clock = clock
        factory = window_factory if window_factory is not None else SceneWindow
        self._window = factory(root, self._scale, None, clock)
        self._voice = SilkVoice(clock)
        self._view = OrbView(state="hidden")
        self._work_area: Tuple[int, int, int, int] = _PREPARE_WORK_AREA
        self._prepared = False
        self._closed = False

    @property
    def view(self) -> OrbView:
        return self._view

    def _silk_size(self) -> Tuple[int, int]:
        return (
            max(1, int(round(SILK_WIDTH * self._scale))),
            max(1, int(round(SILK_HEIGHT * self._scale))),
        )

    @staticmethod
    def _working(state: str) -> bool:
        return state in ("thinking", "looking")

    def prepare(self) -> None:
        if self._closed:
            return
        self._window.prepare()
        if self._prepared:
            return
        self._prepared = True
        orb_picture(
            OrbView(state="listening"),
            self._scale,
            _PREPARE_WORK_AREA,
            self._voice.picture,
        )
        self._voice.picture(*self._silk_size())

    def _present(self, view: OrbView) -> None:
        plates, elements = orb_picture(
            view, self._scale, self._work_area, self._voice.picture
        )
        self._window.present(plates, elements)

    def show(self, view: OrbView, work_area: Tuple[int, int, int, int]) -> None:
        if self._closed:
            return
        self._window.prepare()
        self._view = view
        self._work_area = work_area
        self._voice = SilkVoice(self._clock)
        self._voice.work(self._working(view.state))
        self._present(view)

    def update(self, view: OrbView) -> None:
        if self._closed or not self._window.visible:
            return
        self._view = view
        self._voice.work(self._working(view.state))
        self._present(view)

    def hear(self, level: float) -> None:
        self._voice.hear(level)

    def hide(self) -> None:
        if self._closed:
            return
        self._window.dismiss()

    def close(self) -> None:
        if self._closed:
            return
        self._closed = True
        self._window.close()

    def wave_origin(self) -> Optional[WaveOrigin]:
        window = self._window
        if not window.visible:
            return None
        try:
            scene = window.scene
            rect = scene.place("wave", self._clock())
        except Exception:
            return None
        if rect is None:
            return None
        return WaveOrigin(rect, self._voice, lambda: scene.drop("wave"))


def _primary_work_area() -> Tuple[int, int, int, int]:
    if _IS_WINDOWS and _user32 is not None:
        try:
            from ctypes import wintypes

            rect = wintypes.RECT()
            if _user32.SystemParametersInfoW(0x0030, 0, ctypes.byref(rect), 0):
                return (rect.left, rect.top, rect.right, rect.bottom)
        except Exception:
            pass
    return (0, 0, 1920, 1080)


def _demo() -> None:
    enable_dpi_awareness()
    root = tk.Tk()
    root.withdraw()
    orb = Orb(root)
    work_area = _primary_work_area()
    words = "what is this error in the terminal".split()
    state: dict = {"i": 0, "phase": "listen"}

    def listen_tick() -> None:
        if state["phase"] != "listen":
            return
        i = state["i"]
        if i < len(words):
            text = " ".join(words[: i + 1])
            orb.update(OrbView(state="listening", transcript=text, live=True))
            state["i"] = i + 1
            root.after(300, listen_tick)
        else:
            state["phase"] = "think"
            orb.update(
                OrbView(state="thinking", transcript=" ".join(words), live=False)
            )
            root.after(1500, look_phase)

    def look_phase() -> None:
        if state["phase"] != "think":
            return
        state["phase"] = "look"
        orb.update(
            OrbView(
                state="looking",
                transcript=" ".join(words),
                live=False,
                label="Looking at Terminal\u2026",
            )
        )
        root.after(1500, finish)

    def finish() -> None:
        orb.hide()
        root.after(FADE_MS + 100, root.destroy)

    orb.show(OrbView(state="listening", transcript="", live=True), work_area)
    root.after(50, listen_tick)
    root.mainloop()


if __name__ == "__main__":
    if "--demo" in sys.argv:
        _demo()
