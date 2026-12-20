"""Read-only annotated walkthrough cues: luminous ink, a pointer and a caption.

The overlay is a passive :class:`SceneWindow`: it never activates, ignores the
mouse and stays out of screen capture.  All geometry and drawing are pure, so
the cues can be rendered deterministically off screen.
"""

from __future__ import annotations

import math
import time
from dataclasses import dataclass
from functools import lru_cache
from typing import Any, Callable, List, Optional, Tuple

import numpy as np
from PIL import Image, ImageDraw, ImageFilter

from .layered import SceneWindow
from .overlay import _rgb
from .silk import (
    INK,
    OPAL_1,
    OPAL_2,
    PANEL_TOP,
    reduced_motion,
    text_font,
)
from .stage import Element, Plate, Scene, faded, picture_element, rounded_mask

Rect = Tuple[int, int, int, int]
Point = Tuple[float, float]
Path = Tuple[Point, ...]

STYLES = ("ring", "underline", "arrow")
SMOOTH = 3
CUE_LIFE = 1.15
TEXT_BEARING = 2
ELLIPSIS = "\u2026"

CORE_COLOR = "#f3fdff"
GLOW_CYAN = "#82e1ff"
GLOW_VIOLET = "#968dff"
CAPTION_INK = INK
CAPTION_MUTED = OPAL_1
CURSOR_FILL = "#f8fcff"
CURSOR_EDGE = "#121722"

CURSOR_SHAPE: Tuple[Point, ...] = (
    (0.0, 0.0),
    (0.0, 17.5),
    (4.2, 13.3),
    (7.4, 20.4),
    (10.3, 19.0),
    (7.1, 12.0),
    (13.0, 12.0),
)


@dataclass(frozen=True)
class GuideLayout:
    """Everything needed to draw one cue, in screen pixels."""

    target: Rect
    work: Rect
    caption: str
    style: str
    step: int
    scale: float
    lines: Tuple[str, ...]
    caption_font_px: int
    line_height: int
    badge_text: str
    caption_rect: Rect
    cue_rect: Rect
    cue_paths: Tuple[Path, ...]
    pointer_rect: Rect
    pointer_start: Point
    pointer_click: Point


@dataclass(frozen=True)
class GuidePicture:
    plates: Tuple[Plate, ...]
    elements: Tuple[Element, ...]


def _finite(value: Any, fallback: float) -> float:
    try:
        number = float(value)
    except (TypeError, ValueError):
        return fallback
    if math.isnan(number) or math.isinf(number):
        return fallback
    return number


def _scale_factor(scale: Any) -> float:
    factor = _finite(scale, 1.0)
    if factor <= 0.0:
        return 1.0
    return min(factor, 8.0)


def _rect(value: Any, name: str) -> Rect:
    try:
        left, top, right, bottom = (int(round(float(part))) for part in value)
    except (TypeError, ValueError):
        raise ValueError(f"{name} must be a screen rectangle (left, top, right, bottom)")
    if left >= right or top >= bottom:
        raise ValueError(f"{name} must have positive width and height")
    return left, top, right, bottom


def _px(value: float, scale: float) -> int:
    return max(1, int(round(value * scale)))


def _gap(value: float, scale: float) -> int:
    return max(0, int(round(value * scale)))


def _clamp(value: float, low: float, high: float) -> float:
    if high < low:
        return low
    return min(high, max(low, value))


def _clamp01(value: float) -> float:
    return min(1.0, max(0.0, value))


def _ease_out(t: float) -> float:
    t = _clamp01(t)
    return 1.0 - (1.0 - t) ** 3


def _ease_in_out(t: float) -> float:
    t = _clamp01(t)
    return t * t * (3.0 - 2.0 * t)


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


def _wrap_text(text: Any, font: Any, max_width: float, max_lines: Optional[int]) -> List[str]:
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


def _badge_metrics(step: int, scale: float) -> Tuple[int, int, int, str]:
    if step <= 0:
        return 0, 0, 0, ""
    text = str(step)
    font_px = max(10, int(round(12 * scale)))
    font = text_font(text, font_px, True)
    height = max(_px(20, scale), int(round(font_px * 1.55)))
    width = max(height, int(math.ceil(_text_width(font, text))) + _px(14, scale))
    return width, height, font_px, text


def _edge_margin(work: Rect, scale: float) -> int:
    width, height = work[2] - work[0], work[3] - work[1]
    base = _px(16, scale)
    return min(base, max(0, (width - 1) // 8), max(0, (height - 1) // 8))


def _caption_card(
    caption: str, work: Rect, step: int, scale: float
) -> Tuple[Tuple[str, ...], int, int, int, str, int, int]:
    font_px = max(11, int(round(14 * scale)))
    badge_w, badge_h, _badge_font, badge_text = _badge_metrics(step, scale)
    line_h = max(int(round(font_px * 1.46)), badge_h if badge_text else 0)
    pad_x, pad_y = _px(14, scale), _px(10, scale)
    accent_w = max(2, int(round(3 * scale)))
    accent_gap = _px(10, scale)
    badge_gap = _px(8, scale) if badge_text else 0
    edge = _edge_margin(work, scale)
    work_w = work[2] - work[0]
    fixed = 2 * pad_x + accent_w + accent_gap + (badge_w + badge_gap if badge_text else 0)
    max_card_w = min(_px(342, scale), max(1, work_w - 2 * edge))
    max_text_w = max(1, max_card_w - fixed)
    font = text_font(caption, font_px, False)
    max_lines = max(1, (work[3] - work[1] - 2 * edge - 2 * pad_y) // max(1, line_h))
    max_lines = min(max_lines, 6)
    lines = tuple(_wrap_text(caption, font, max_text_w, max_lines))
    text_w = max((int(math.ceil(_text_width(font, line))) for line in lines), default=0)
    card_w = max(fixed + text_w, 1)
    if not lines:
        card_w = max(fixed + _px(40, scale), 1)
    content_h = max(1, len(lines)) * line_h
    card_h = content_h + 2 * pad_y
    return lines, font_px, line_h, badge_w if badge_text else 0, badge_text, card_w, card_h


def _intersects(a: Rect, b: Rect) -> bool:
    return a[0] < b[2] and b[0] < a[2] and a[1] < b[3] and b[1] < a[3]


def _overlap_area(a: Rect, b: Rect) -> int:
    width = max(0, min(a[2], b[2]) - max(a[0], b[0]))
    height = max(0, min(a[3], b[3]) - max(a[1], b[1]))
    return width * height


def _place_caption(
    target: Rect, work: Rect, width: int, height: int, scale: float, style: str
) -> Rect:
    edge = _edge_margin(work, scale)
    left_bound, top_bound = work[0] + edge, work[1] + edge
    right_bound, bottom_bound = work[2] - edge, work[3] - edge
    if right_bound - left_bound < width:
        left_bound, right_bound = work[0], work[2]
    if bottom_bound - top_bound < height:
        top_bound, bottom_bound = work[1], work[3]
    gap = _px(46 if style == "arrow" else 26, scale)

    def clamped_x(preferred: int) -> int:
        return int(_clamp(preferred, left_bound, right_bound - width))

    def clamped_y(preferred: int) -> int:
        return int(_clamp(preferred, top_bound, bottom_bound - height))

    tcx, tcy = (target[0] + target[2]) // 2, (target[1] + target[3]) // 2
    candidates: List[Rect] = []
    below_y = target[3] + gap
    if below_y >= top_bound and below_y + height <= bottom_bound:
        x = clamped_x(tcx - width // 2)
        candidates.append((x, below_y, x + width, below_y + height))
    right_x = target[2] + gap
    if right_x >= left_bound and right_x + width <= right_bound:
        y = clamped_y(tcy - height // 2)
        candidates.append((right_x, y, right_x + width, y + height))
    left_x = target[0] - gap - width
    if left_x >= left_bound and left_x + width <= right_bound:
        y = clamped_y(tcy - height // 2)
        candidates.append((left_x, y, left_x + width, y + height))
    above_y = target[1] - gap - height
    if above_y >= top_bound and above_y + height <= bottom_bound:
        x = clamped_x(tcx - width // 2)
        candidates.append((x, above_y, x + width, above_y + height))

    for rect in candidates:
        if not _intersects(rect, target):
            return rect

    xs = {
        left_bound,
        right_bound - width,
        clamped_x((left_bound + right_bound - width) // 2),
        clamped_x(target[0]),
        clamped_x(target[2] - width),
    }
    ys = {
        top_bound,
        bottom_bound - height,
        clamped_y((top_bound + bottom_bound - height) // 2),
        clamped_y(target[1] - gap - height),
        clamped_y(target[3] + gap),
    }
    best: Optional[Rect] = None
    best_score: Optional[Tuple[int, int, int, int]] = None
    for x in sorted(xs):
        for y in sorted(ys):
            rect = (x, y, x + width, y + height)
            if rect[0] < left_bound or rect[1] < top_bound:
                continue
            if rect[2] > right_bound or rect[3] > bottom_bound:
                continue
            overlap = _overlap_area(rect, target)
            cx, cy = (rect[0] + rect[2]) // 2, (rect[1] + rect[3]) // 2
            distance = abs(cx - tcx) + abs(cy - tcy)
            score = (overlap, distance, rect[1], rect[0])
            if best_score is None or score < best_score:
                best, best_score = rect, score
    if best is not None:
        return best
    x = int(_clamp(work[0], work[0], max(work[0], work[2] - width)))
    y = int(_clamp(work[1], work[1], max(work[1], work[3] - height)))
    return x, y, x + width, y + height


def _resample(points: List[Point], count: int) -> List[Point]:
    if len(points) < 2:
        return list(points)
    lengths = [math.dist(a, b) for a, b in zip(points, points[1:])]
    total = sum(lengths)
    if total <= 0.0:
        return [points[0]] * max(2, count)
    out: List[Point] = []
    step = total / max(1, count - 1)
    index = 0
    walked = 0.0
    for i in range(count):
        target_len = min(total, i * step)
        while index < len(lengths) - 1 and walked + lengths[index] < target_len:
            walked += lengths[index]
            index += 1
        seg = lengths[index]
        part = 0.0 if seg <= 0 else (target_len - walked) / seg
        a, b = points[index], points[index + 1]
        out.append((a[0] + (b[0] - a[0]) * part, a[1] + (b[1] - a[1]) * part))
    return out


def _rounded_rect_points(rect: Rect, radius: float, step: float = 4.0) -> List[Point]:
    left, top, right, bottom = (float(v) for v in rect)
    r = max(0.0, min(radius, (right - left) / 2.0, (bottom - top) / 2.0))
    if r <= 0.01:
        return [(left, top), (right, top), (right, bottom), (left, bottom), (left, top)]
    pts: List[Point] = []

    def line_to(x0: float, y0: float, x1: float, y1: float) -> None:
        length = math.hypot(x1 - x0, y1 - y0)
        count = max(1, int(math.ceil(length / step)))
        for i in range(count):
            t = i / count
            pts.append((x0 + (x1 - x0) * t, y0 + (y1 - y0) * t))

    def arc(cx: float, cy: float, start: float, end: float) -> None:
        count = max(4, int(math.ceil(abs(end - start) * r / step)))
        for i in range(count + 1):
            angle = start + (end - start) * i / count
            pts.append((cx + math.cos(angle) * r, cy + math.sin(angle) * r))

    line_to(left + r, top, right - r, top)
    arc(right - r, top + r, -math.pi / 2, 0.0)
    line_to(right, top + r, right, bottom - r)
    arc(right - r, bottom - r, 0.0, math.pi / 2)
    line_to(right - r, bottom, left + r, bottom)
    arc(left + r, bottom - r, math.pi / 2, math.pi)
    line_to(left, bottom - r, left, top + r)
    arc(left + r, top + r, math.pi, 3 * math.pi / 2)
    return pts


def _wobble_path(
    source: List[Point], amplitude: float, cycles: float, phase: float
) -> List[Point]:
    if len(source) < 2:
        return list(source)
    dense = _resample(source, max(48, min(420, len(source))))
    lengths = [0.0]
    for a, b in zip(dense, dense[1:]):
        lengths.append(lengths[-1] + math.dist(a, b))
    total = lengths[-1]
    if total <= 0.0:
        return dense
    out: List[Point] = []
    for i, (x, y) in enumerate(dense):
        prev_pt = dense[max(0, i - 1)]
        next_pt = dense[min(len(dense) - 1, i + 1)]
        tx, ty = next_pt[0] - prev_pt[0], next_pt[1] - prev_pt[1]
        norm = math.hypot(tx, ty)
        if norm <= 0.0:
            nx, ny = 0.0, 0.0
        else:
            nx, ny = -ty / norm, tx / norm
        s = lengths[i] / total
        offset = amplitude * (
            math.sin(2.0 * math.pi * cycles * s + phase)
            + 0.45 * math.sin(2.0 * math.pi * cycles * 2.3 * s + phase * 1.7)
        )
        out.append((x + nx * offset, y + ny * offset))
    return out


def _ring_path(target: Rect, work: Rect, scale: float) -> List[Point]:
    gap = _px(7, scale)
    glow = _glow_pad(scale)
    left = max(work[0] + glow, target[0] - gap)
    top = max(work[1] + glow, target[1] - gap)
    right = min(work[2] - glow, target[2] + gap)
    bottom = min(work[3] - glow, target[3] + gap)
    if right - left < _px(12, scale) or bottom - top < _px(12, scale):
        left, top, right, bottom = target
    radius = min(_px(13, scale), (right - left) / 3.0, (bottom - top) / 3.0)
    base = _rounded_rect_points((left, top, right, bottom), radius, max(3.0, 4.0 * scale))
    loop = _resample(base, 220)
    overlap = max(2, int(len(loop) * 0.055))
    extended = loop + loop[: overlap + 1]
    phase = ((target[0] * 0.013 + target[1] * 0.017) % (2.0 * math.pi))
    return _wobble_path(extended, 1.25 * scale, 2.0, phase)


def _underline_path(target: Rect, work: Rect, scale: float) -> List[Point]:
    glow = _glow_pad(scale)
    gap = _px(6, scale)
    inset = _px(4, scale)
    x0 = float(target[0] + min(inset, max(0, (target[2] - target[0]) // 4)))
    x1 = float(target[2] - min(inset, max(0, (target[2] - target[0]) // 4)))
    if x1 <= x0:
        x0, x1 = float(target[0]), float(target[2])
    y = float(target[3] + gap)
    if y + glow > work[3]:
        y = max(float(work[1] + glow), float(target[3] - inset))
    x0 = max(float(work[0] + glow), x0 - _px(2, scale))
    x1 = min(float(work[2] - glow), x1 + _px(3, scale))
    if x1 <= x0:
        x1 = x0 + 2.0
    arch = 2.0 * scale
    phase = ((target[0] * 0.011 + target[3] * 0.019) % (2.0 * math.pi))
    source: List[Point] = []
    count = 90
    for i in range(count):
        t = i / (count - 1)
        x = x0 + (x1 - x0) * t
        wobble = 1.0 * scale * (
            math.sin(2.0 * math.pi * 1.8 * t + phase)
            + 0.35 * math.sin(2.0 * math.pi * 4.1 * t + phase * 1.3)
        )
        source.append((x, y + arch * math.sin(math.pi * t) + wobble))
    return source


def _ray_rect_exit(origin: Point, direction: Point, rect: Rect) -> Point:
    """Point where a ray leaving inside ``rect`` crosses its border."""
    ox, oy = origin
    dx, dy = direction
    hits: List[float] = []
    if dx > 1e-9:
        hits.append((rect[2] - ox) / dx)
    elif dx < -1e-9:
        hits.append((rect[0] - ox) / dx)
    if dy > 1e-9:
        hits.append((rect[3] - oy) / dy)
    elif dy < -1e-9:
        hits.append((rect[1] - oy) / dy)
    valid = [t for t in hits if t > 0.0]
    t = min(valid) if valid else 0.0
    return ox + dx * t, oy + dy * t


def _rotate(vector: Point, angle: float) -> Point:
    cos_a, sin_a = math.cos(angle), math.sin(angle)
    return (
        vector[0] * cos_a - vector[1] * sin_a,
        vector[0] * sin_a + vector[1] * cos_a,
    )


def _arrow_paths(
    target: Rect, work: Rect, caption_rect: Rect, scale: float
) -> Tuple[List[Point], List[Point], List[Point]]:
    tcx, tcy = (target[0] + target[2]) / 2.0, (target[1] + target[3]) / 2.0
    ccx, ccy = (
        (caption_rect[0] + caption_rect[2]) / 2.0,
        (caption_rect[1] + caption_rect[3]) / 2.0,
    )
    vx, vy = ccx - tcx, ccy - tcy
    length = math.hypot(vx, vy)
    if length < 1e-6:
        ux, uy = 0.0, 1.0
    else:
        ux, uy = vx / length, vy / length
    border = _ray_rect_exit((tcx, tcy), (ux, uy), target)
    tip = (border[0] + ux * _px(2, scale), border[1] + uy * _px(2, scale))

    direction_to_tip = (tip[0] - ccx, tip[1] - ccy)
    dlen = math.hypot(*direction_to_tip)
    if dlen < 1e-6:
        d = (0.0, -1.0)
    else:
        d = (direction_to_tip[0] / dlen, direction_to_tip[1] / dlen)
    tail_gap = _px(8, scale)
    expanded = (
        caption_rect[0] - tail_gap,
        caption_rect[1] - tail_gap,
        caption_rect[2] + tail_gap,
        caption_rect[3] + tail_gap,
    )
    start = _ray_rect_exit((ccx, ccy), d, expanded)
    if math.dist(start, tip) < _px(10, scale):
        start = (
            (start[0] + tip[0]) / 2.0,
            (start[1] + tip[1]) / 2.0,
        )
    if start[0] == tip[0] and start[1] == tip[1]:
        start = (start[0] - ux * _px(12, scale), start[1] - uy * _px(12, scale))

    svx, svy = tip[0] - start[0], tip[1] - start[1]
    slen = max(1e-6, math.hypot(svx, svy))
    sx, sy = svx / slen, svy / slen
    perp = (-sy, sx)
    bend = min(_px(14, scale), max(_px(6, scale), slen * 0.16))
    control = (
        (start[0] + tip[0]) / 2.0 + perp[0] * bend,
        (start[1] + tip[1]) / 2.0 + perp[1] * bend,
    )
    control = (
        _clamp(control[0], work[0] + _px(4, scale), work[2] - _px(4, scale)),
        _clamp(control[1], work[1] + _px(4, scale), work[3] - _px(4, scale)),
    )
    shaft: List[Point] = []
    samples = 48
    for i in range(samples):
        t = i / (samples - 1)
        one = 1.0 - t
        shaft.append(
            (
                one * one * start[0] + 2.0 * one * t * control[0] + t * t * tip[0],
                one * one * start[1] + 2.0 * one * t * control[1] + t * t * tip[1],
            )
        )
    phase = ((target[0] * 0.017 + target[1] * 0.011) % (2.0 * math.pi))
    shaft = _wobble_path(shaft, 0.75 * scale, 1.25, phase)

    back = (shaft[-2][0] - shaft[-1][0], shaft[-2][1] - shaft[-1][1])
    blen = math.hypot(*back)
    if blen < 1e-6:
        back = (-sx, -sy)
    else:
        back = (back[0] / blen, back[1] / blen)
    barb_len = _px(11, scale)
    b1 = _rotate(back, 0.52)
    b2 = _rotate(back, -0.52)
    barb1 = _wobble_path(
        [tip, (tip[0] + b1[0] * barb_len, tip[1] + b1[1] * barb_len)],
        0.35 * scale,
        0.8,
        phase + 0.6,
    )
    barb2 = _wobble_path(
        [tip, (tip[0] + b2[0] * barb_len, tip[1] + b2[1] * barb_len)],
        0.35 * scale,
        0.8,
        phase + 1.4,
    )
    return shaft, barb1, barb2


def _glow_pad(scale: float) -> int:
    return max(10, int(round(14 * scale)))


def _bounds_of_paths(paths: List[List[Point]], pad: int) -> Rect:
    xs = [x for path in paths for x, _ in path]
    ys = [y for path in paths for _, y in path]
    if not xs or not ys:
        return 0, 0, 1, 1
    left = math.floor(min(xs)) - pad
    top = math.floor(min(ys)) - pad
    right = math.ceil(max(xs)) + pad + 1
    bottom = math.ceil(max(ys)) + pad + 1
    return int(left), int(top), int(right), int(bottom)


def _click_point(target: Rect, scale: float) -> Point:
    """Rest the pointer on the lower-right inside edge so its body clears text."""
    inset_x = min(_px(8, scale), max(0, (target[2] - target[0] - 2) // 2))
    inset_y = min(_px(8, scale), max(0, (target[3] - target[1] - 2) // 2))
    return float(target[2] - inset_x), float(target[3] - inset_y)


def _pointer_start(
    click: Point, caption_rect: Rect, work: Rect, scale: float
) -> Point:
    ccx, ccy = (
        (caption_rect[0] + caption_rect[2]) / 2.0,
        (caption_rect[1] + caption_rect[3]) / 2.0,
    )
    vx, vy = click[0] - ccx, click[1] - ccy
    length = math.hypot(vx, vy)
    if length < 1e-6:
        d = (0.0, -1.0)
    else:
        d = (vx / length, vy / length)
    edge = _ray_rect_exit((ccx, ccy), d, caption_rect)
    unit = 1.05 * scale
    reach_x = max(px for px, _ in CURSOR_SHAPE) * unit + _px(2, scale)
    reach_y = max(py for _, py in CURSOR_SHAPE) * unit + _px(2, scale)
    inset = _px(4, scale)
    left, top, right, bottom = (
        work[0] + inset, work[1] + inset, work[2] - inset, work[3] - inset
    )
    gap, step = float(_px(7, scale)), max(1.0, 2.0 * scale)
    while gap <= _px(36, scale):
        start = (
            _clamp(edge[0] + d[0] * gap, left, right),
            _clamp(edge[1] + d[1] * gap, top, bottom),
        )
        cursor = (start[0], start[1], start[0] + reach_x, start[1] + reach_y)
        if not _intersects(cursor, caption_rect):
            return start
        gap += step
    return (
        _clamp(click[0] + d[0] * _px(16, scale), left, right),
        _clamp(click[1] + d[1] * _px(16, scale), top, bottom),
    )


def _pointer_rect(
    click: Point, start: Point, scale: float
) -> Rect:
    unit = 1.05 * scale
    pad = max(_px(10, scale), int(round(8 * scale)))
    ripple = _px(20, scale)
    xs: List[float] = []
    ys: List[float] = []
    for tip in (click, start):
        for px, py in CURSOR_SHAPE:
            xs.append(tip[0] + px * unit)
            ys.append(tip[1] + py * unit)
    xs.extend((click[0] - ripple, click[0] + ripple))
    ys.extend((click[1] - ripple, click[1] + ripple))
    left = math.floor(min(xs)) - pad
    top = math.floor(min(ys)) - pad
    right = math.ceil(max(xs)) + pad
    bottom = math.ceil(max(ys)) + pad
    return int(left), int(top), int(right), int(bottom)


def layout_guide(
    target: Rect,
    caption: str,
    work: Rect,
    *,
    style: str = "ring",
    step: int = 0,
    scale: float = 1.0,
) -> GuideLayout:
    """Lay out a cue without touching a window or the desktop."""
    if style not in STYLES:
        raise ValueError(f"unknown guide style: {style!r}")
    target_rect = _rect(target, "target")
    work_rect = _rect(work, "work")
    factor = _scale_factor(scale)
    try:
        step_number = max(0, int(step))
    except (TypeError, ValueError):
        step_number = 0
    caption_text = "" if caption is None else str(caption)
    lines, font_px, line_h, _badge_w, badge_text, card_w, card_h = _caption_card(
        caption_text, work_rect, step_number, factor
    )
    caption_rect = _place_caption(
        target_rect, work_rect, card_w, card_h, factor, style
    )

    if style == "ring":
        cue_paths: Tuple[Path, ...] = (tuple(_ring_path(target_rect, work_rect, factor)),)
    elif style == "underline":
        cue_paths = (tuple(_underline_path(target_rect, work_rect, factor)),)
    else:
        shaft, barb1, barb2 = _arrow_paths(
            target_rect, work_rect, caption_rect, factor
        )
        cue_paths = (tuple(shaft), tuple(barb1), tuple(barb2))
    cue_rect = _bounds_of_paths([list(path) for path in cue_paths], _glow_pad(factor))
    click = _click_point(target_rect, factor)
    start = _pointer_start(click, caption_rect, work_rect, factor)
    pointer_rect = _pointer_rect(click, start, factor)
    pointer_rect = (
        max(work_rect[0], pointer_rect[0]), max(work_rect[1], pointer_rect[1]),
        min(work_rect[2], pointer_rect[2]), min(work_rect[3], pointer_rect[3]),
    )
    return GuideLayout(
        target=target_rect,
        work=work_rect,
        caption=caption_text,
        style=style,
        step=step_number,
        scale=factor,
        lines=lines,
        caption_font_px=font_px,
        line_height=line_h,
        badge_text=badge_text,
        caption_rect=caption_rect,
        cue_rect=cue_rect,
        cue_paths=cue_paths,
        pointer_rect=pointer_rect,
        pointer_start=start,
        pointer_click=click,
    )


@lru_cache(maxsize=256)
def _text_image(text: str, px: int, semibold: bool, height: int, color: str = CAPTION_INK) -> Image.Image:
    font = text_font(text, px, semibold)
    image = Image.new(
        "RGBA",
        (int(math.ceil(_text_width(font, text))) + 2 * TEXT_BEARING, height),
        _rgba(color, 0),
    )
    box = font.getbbox("Hg")
    ImageDraw.Draw(image).text(
        (TEXT_BEARING, round((height - box[1] - box[3]) / 2.0)),
        text,
        font=font,
        fill=_rgba(color),
    )
    return image


def _vertical_gradient(width: int, height: int, top_color: str, bottom_color: str) -> Image.Image:
    top = np.array(_rgb(top_color), dtype=np.float32)
    bottom = np.array(_rgb(bottom_color), dtype=np.float32)
    ramp = np.linspace(0.0, 1.0, max(1, height), dtype=np.float32)[:, None]
    rows = np.round(top[None, :] + (bottom - top)[None, :] * ramp).astype(np.uint8)
    pixels = np.repeat(rows[:, None, :], max(1, width), axis=1)
    return Image.fromarray(pixels, "RGB").convert("RGBA")


@lru_cache(maxsize=64)
def _accent_image(width: int, height: int, radius: int) -> Image.Image:
    image = _vertical_gradient(width, height, OPAL_1, OPAL_2)
    mask = rounded_mask(width, height, max(1, min(radius, width, height)))
    image.putalpha(mask)
    return image


@lru_cache(maxsize=64)
def _badge_image(
    text: str, width: int, height: int, radius: int, font_px: int
) -> Image.Image:
    image = _vertical_gradient(width, height, OPAL_1, OPAL_2)
    image.putalpha(rounded_mask(width, height, max(1, min(radius, width, height))))
    font = text_font(text, font_px, True)
    box = font.getbbox(text)
    tw, th = box[2] - box[0], box[3] - box[1]
    x = (width - tw) / 2.0 - box[0]
    y = (height - th) / 2.0 - box[1]
    ImageDraw.Draw(image).text((x, y), text, font=font, fill=_rgba(PANEL_TOP))
    return image


def _visible_polylines(
    paths: Tuple[Path, ...], progress: float, origin: Tuple[int, int]
) -> List[List[Point]]:
    amount = _clamp01(progress)
    if amount <= 0.0:
        return []
    lengths: List[List[float]] = []
    totals: List[float] = []
    for path in paths:
        segs = [math.dist(a, b) for a, b in zip(path, path[1:])]
        lengths.append(segs)
        totals.append(sum(segs))
    left = sum(totals) * amount
    ox, oy = origin
    out: List[List[Point]] = []
    for path, segs, total in zip(paths, lengths, totals):
        if left <= 0.0 or len(path) < 2:
            break
        points: List[Point] = [(path[0][0] - ox, path[0][1] - oy)]
        for (a, b), seg in zip(zip(path, path[1:]), segs):
            if left <= 0.0:
                break
            if seg <= 0.0:
                continue
            take = min(1.0, left / seg)
            points.append(
                (
                    a[0] + (b[0] - a[0]) * take - ox,
                    a[1] + (b[1] - a[1]) * take - oy,
                )
            )
            left -= seg * take
            if take < 1.0:
                break
        if len(points) >= 2:
            out.append(points)
    return out


@lru_cache(maxsize=8)
def _render_ink(
    paths: Tuple[Path, ...], rect: Rect, progress: float, scale: float
) -> Image.Image:
    width, height = max(1, rect[2] - rect[0]), max(1, rect[3] - rect[1])
    amount = _clamp01(progress)
    if amount <= 0.0:
        return Image.new("RGBA", (width, height), (0, 0, 0, 0))
    polylines = _visible_polylines(paths, amount, (rect[0], rect[1]))
    if not polylines:
        return Image.new("RGBA", (width, height), (0, 0, 0, 0))
    ss = SMOOTH
    size = (width * ss, height * ss)
    core_width = max(1, int(round(max(1.8, 2.25 * scale) * ss)))
    mask = Image.new("L", size, 0)
    draw = ImageDraw.Draw(mask)
    for line in polylines:
        pts = [(x * ss, y * ss) for x, y in line]
        if len(pts) < 2:
            continue
        draw.line(pts, fill=255, width=core_width, joint="curve")
        radius = core_width / 2.0
        for px, py in (pts[0], pts[-1]):
            draw.ellipse((px - radius, py - radius, px + radius, py + radius), fill=255)
    final_size = (width, height)
    soft = mask.resize(final_size, Image.LANCZOS) if size != final_size else mask
    canvas = Image.new("RGBA", final_size, (0, 0, 0, 0))

    violet_blur = soft.filter(
        ImageFilter.GaussianBlur(radius=max(1.0, 5.0 * scale))
    )
    violet = Image.new("RGBA", final_size, _rgba(GLOW_VIOLET, 0))
    violet.putalpha(violet_blur.point(lambda value: min(255, int(value * 0.62))))
    canvas.alpha_composite(violet)

    cyan_blur = soft.filter(
        ImageFilter.GaussianBlur(radius=max(1.0, 2.4 * scale))
    )
    cyan = Image.new("RGBA", final_size, _rgba(GLOW_CYAN, 0))
    cyan.putalpha(cyan_blur.point(lambda value: min(255, int(value * 0.92))))
    canvas.alpha_composite(cyan)

    core = Image.new("RGBA", final_size, _rgba(CORE_COLOR, 0))
    core.putalpha(soft)
    canvas.alpha_composite(core)
    return canvas


def _draw_cue(layout: GuideLayout, age: float, motion: bool) -> Image.Image:
    if motion:
        progress = _ease_out(_clamp01((age - 0.04) / 0.52))
    else:
        progress = 1.0
    return _render_ink(layout.cue_paths, layout.cue_rect, progress, layout.scale)


def _draw_pointer(layout: GuideLayout, age: float, motion: bool) -> Image.Image:
    if not motion or age >= 0.98:
        return _still_pointer(layout)
    return _draw_pointer_moving(layout, age, motion)


@lru_cache(maxsize=8)
def _still_pointer(layout: GuideLayout) -> Image.Image:
    return _draw_pointer_moving(layout, 0.0, False)


def _draw_pointer_moving(
    layout: GuideLayout, age: float, motion: bool
) -> Image.Image:
    rect = layout.pointer_rect
    width, height = max(1, rect[2] - rect[0]), max(1, rect[3] - rect[1])
    scale = layout.scale
    click = layout.pointer_click
    start = layout.pointer_start
    if motion:
        travel = _ease_in_out(_clamp01((age - 0.10) / 0.46))
        tip = (
            start[0] + (click[0] - start[0]) * travel,
            start[1] + (click[1] - start[1]) * travel,
        )
        alpha = _clamp01((age - 0.04) / 0.10)
        ripple_age = age - 0.56
        ripple: Optional[Tuple[float, float]] = None
        if 0.0 <= ripple_age < 0.42:
            t = ripple_age / 0.42
            radius = (2.0 + 18.0 * _ease_out(t)) * scale
            ripple = (radius, (1.0 - t) ** 1.6)
    else:
        tip = click
        alpha = 1.0
        ripple = None
    if alpha <= 0.0 and ripple is None:
        return Image.new("RGBA", (width, height), (0, 0, 0, 0))
    ss = SMOOTH
    size = (width * ss, height * ss)
    ox, oy = rect[0], rect[1]
    canvas = Image.new("RGBA", size, (0, 0, 0, 0))

    if ripple is not None and ripple[1] > 0.0:
        radius, fade = ripple
        cx, cy = (click[0] - ox) * ss, (click[1] - oy) * ss
        ring_mask = Image.new("L", size, 0)
        ring_w = max(1, int(round(max(1.5, 2.0 * scale) * ss)))
        ImageDraw.Draw(ring_mask).ellipse(
            (cx - radius * ss, cy - radius * ss, cx + radius * ss, cy + radius * ss),
            outline=int(255 * fade),
            width=ring_w,
        )
        glow = ring_mask.filter(ImageFilter.GaussianBlur(radius=max(1.0, 2.2 * scale * ss)))
        ring = Image.new("RGBA", size, _rgba(GLOW_CYAN, 0))
        ring.putalpha(glow.point(lambda value: min(255, int(value * 0.8))))
        canvas.alpha_composite(ring)
        core = Image.new("RGBA", size, _rgba(CORE_COLOR, 0))
        core.putalpha(ring_mask.point(lambda value: min(255, int(value * fade))))
        canvas.alpha_composite(core)

    if alpha > 0.0:
        pts = [((tip[0] + px * 1.05 * scale - ox) * ss,
                (tip[1] + py * 1.05 * scale - oy) * ss) for px, py in CURSOR_SHAPE]
        glow_mask = Image.new("L", size, 0)
        ImageDraw.Draw(glow_mask).polygon(pts, fill=140)
        glow_soft = glow_mask.filter(ImageFilter.GaussianBlur(radius=max(1.0, 2.6 * scale * ss)))
        glow_layer = Image.new("RGBA", size, _rgba(GLOW_CYAN, 0))
        glow_layer.putalpha(glow_soft.point(lambda value: min(255, int(value * 0.8 * alpha))))
        canvas.alpha_composite(glow_layer)

        shadow_pts = [
            ((x + 1.4 * scale * ss), (y + 2.2 * scale * ss)) for x, y in pts
        ]
        shadow_mask = Image.new("L", size, 0)
        ImageDraw.Draw(shadow_mask).polygon(shadow_pts, fill=int(110 * alpha))
        shadow_soft = shadow_mask.filter(
            ImageFilter.GaussianBlur(radius=max(1.0, 1.6 * scale * ss))
        )
        shadow_layer = Image.new("RGBA", size, (5, 9, 24, 0))
        shadow_layer.putalpha(shadow_soft)
        canvas.alpha_composite(shadow_layer)

        pointer_layer = Image.new("RGBA", size, (0, 0, 0, 0))
        draw = ImageDraw.Draw(pointer_layer)
        draw.polygon(pts, fill=_rgba(CURSOR_FILL, int(255 * alpha)))
        outline = max(1, int(round(max(1.8, 2.0 * scale) * ss)))
        draw.line(pts + [pts[0]], fill=_rgba(CURSOR_EDGE, int(255 * alpha)),
                  width=outline, joint="curve")
        for px, py in pts:
            r = outline / 2.0
            draw.ellipse((px - r, py - r, px + r, py + r), fill=_rgba(CURSOR_EDGE, int(255 * alpha)))
        canvas.alpha_composite(pointer_layer)

    image = canvas.resize((width, height), Image.LANCZOS)
    if alpha < 0.996 and ripple is None:
        image = faded(image, alpha)
    return image


def guide_picture(layout: GuideLayout, motion: bool = True) -> GuidePicture:
    """Build the plates and elements for one laid out cue."""
    scale = layout.scale
    radius = _px(12, scale)
    margin = _px(18, scale)
    shadow_y = _px(6, scale)
    blur = _px(5, scale)
    plate = Plate("guide-caption", layout.caption_rect, radius, margin, shadow_y, blur)

    left, top, right, bottom = layout.caption_rect
    pad_x, pad_y = _px(14, scale), _px(10, scale)
    accent_w = max(2, int(round(3 * scale)))
    accent_gap = _px(10, scale)
    x = left + pad_x
    y = top + pad_y
    content_h = max(layout.line_height, (bottom - top) - 2 * pad_y)
    elements: List[Element] = []
    accent = _accent_image(accent_w, content_h, max(1, accent_w // 2))
    elements.append(
        picture_element(
            ("guide-accent", accent_w, content_h), accent, x, y, clip="guide-caption"
        )
    )
    x += accent_w + accent_gap
    if layout.badge_text:
        badge_w, badge_h, badge_font, badge_text = _badge_metrics(layout.step, scale)
        badge = _badge_image(
            badge_text, badge_w, badge_h, max(1, badge_h // 2), badge_font
        )
        badge_y = y + max(0, (layout.line_height - badge_h) // 2)
        elements.append(
            picture_element(
                ("guide-step", badge_text, badge_w), badge, x, badge_y, clip="guide-caption"
            )
        )
        x += badge_w + _px(8, scale)
    for index, line in enumerate(layout.lines):
        image = _text_image(
            line, layout.caption_font_px, False, layout.line_height, CAPTION_INK
        )
        elements.append(
            picture_element(
                ("guide-line", index, line),
                image,
                x - TEXT_BEARING,
                y + index * layout.line_height,
                clip="guide-caption",
            )
        )

    life = CUE_LIFE if motion else 0.0
    cue_w = layout.cue_rect[2] - layout.cue_rect[0]
    cue_h = layout.cue_rect[3] - layout.cue_rect[1]
    pointer_w = layout.pointer_rect[2] - layout.pointer_rect[0]
    pointer_h = layout.pointer_rect[3] - layout.pointer_rect[1]
    key_base = (
        layout.target,
        layout.work,
        layout.caption,
        layout.style,
        layout.step,
        scale,
    )
    elements.append(
        Element(
            ("guide-cue",) + key_base,
            lambda age: _draw_cue(layout, age, motion),
            layout.cue_rect[0],
            layout.cue_rect[1],
            cue_w,
            cue_h,
            life=life,
        )
    )
    elements.append(
        Element(
            ("guide-pointer",) + key_base,
            lambda age: _draw_pointer(layout, age, motion),
            layout.pointer_rect[0],
            layout.pointer_rect[1],
            pointer_w,
            pointer_h,
            life=life,
        )
    )
    return GuidePicture((plate,), tuple(elements))


def guide_frame(
    layout: GuideLayout, age: float = CUE_LIFE, motion: bool = True
) -> Tuple[Image.Image, int, int]:
    """Render a cue off screen at ``age`` seconds. Same inputs give same pixels."""
    picture = guide_picture(layout, motion=motion)
    scene = Scene(still=not motion)
    scene.set(picture.plates, picture.elements, 0.0)
    now = max(0.0, float(age)) if motion else 0.0
    drawn = scene.frame(now)
    if drawn is None:
        transparent = Image.new("RGBA", (1, 1), (0, 0, 0, 0))
        return transparent, layout.cue_rect[0], layout.cue_rect[1]
    return drawn


class GuideInk:
    """A click-through guide overlay. The caller decides when it comes and goes."""

    def __init__(
        self,
        root: Any,
        scale: float = 1.0,
        *,
        window_factory: Optional[Callable[..., Any]] = None,
        clock: Callable[[], float] = time.monotonic,
        reduced: Optional[Callable[[], bool]] = None,
    ) -> None:
        self._root = root
        self._scale = _scale_factor(scale)
        self._clock = clock
        self._reduced = reduced
        self._window = (window_factory or SceneWindow)(
            root, self._scale, None, clock
        )
        self._layout: Optional[GuideLayout] = None
        self._visible = False
        self._closed = False

    @property
    def visible(self) -> bool:
        return self._visible

    @property
    def layout(self) -> Optional[GuideLayout]:
        return self._layout

    def show(
        self,
        target: Rect,
        caption: str,
        work: Rect,
        *,
        style: str = "ring",
        step: int = 0,
    ) -> None:
        """Lay out and show a cue. Coordinates are physical screen pixels."""
        if self._closed:
            return
        layout = layout_guide(
            target, caption, work, style=style, step=step, scale=self._scale
        )
        moving = not self._reduced_motion()
        picture = guide_picture(layout, motion=moving)
        self._layout = layout
        self._visible = True
        self._window.present(picture.plates, picture.elements)

    def _reduced_motion(self) -> bool:
        source = self._reduced or reduced_motion
        try:
            return bool(source())
        except Exception:
            return False

    def clear(self) -> None:
        """Hide the cue. The window is reused by the next ``show``."""
        if self._closed or not self._visible:
            return
        self._visible = False
        self._window.dismiss()

    def close(self) -> None:
        """Release the window. The root stays owned by the caller."""
        if self._closed:
            return
        self._closed = True
        self._visible = False
        self._layout = None
        self._window.close()
