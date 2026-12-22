"""Opal palette and the Silk voice-motion renderer.

Pure Pillow drawing with no Tk so it can be unit tested and reused by the orb
and the task panel.
"""

from __future__ import annotations

import ctypes
import math
import os
import sys
import time
from dataclasses import dataclass
from functools import lru_cache
from typing import Callable, Dict, Optional, Tuple

from PIL import Image, ImageDraw, ImageFont

from .arrays import np

from .motion import IDLE_FPS, Spring

# Navy, the ground every Passport surface shares (see bridge/kit.py).
PANEL_TOP = "#1d2c48"
PANEL_BOTTOM = "#111b2e"
INK = "#f8f8fc"
LABEL = "#d6d8ff"
OPAL_1 = "#b0f4ff"
OPAL_2 = "#968dff"
OPAL_3 = "#513fd9"
EDGE = "#ffffff1c"
WARN = "#ffcf90"
DANGER_TEXT = "#ffd4cf"
DANGER_FILL = "#553337"

FONT_FOLDER = r"C:\Windows\Fonts"
FONT_REGULAR_PATH = r"C:\Windows\Fonts\segoeui.ttf"
FONT_SEMIBOLD_PATH = r"C:\Windows\Fonts\seguisb.ttf"

REDUCED_LEVEL = 0.3
REDUCED_PHASE = 1.2
FIXED_FRAME = (REDUCED_LEVEL, REDUCED_PHASE)

SILK_WIDTH = 180
SILK_HEIGHT = 82
SILK_CENTRE_Y = 41.0
SILK_STRANDS = 17
SILK_SUPERSAMPLE = 2

_SPI_GETCLIENTAREAANIMATION = 0x1042

_LANCZOS = getattr(Image, "Resampling", Image).LANCZOS


def _finite(value: float, fallback: float) -> float:
    try:
        number = float(value)
    except (TypeError, ValueError):
        return fallback
    if math.isnan(number) or math.isinf(number):
        return fallback
    return number


def _clamp_level(level: float) -> float:
    return min(1.0, max(0.0, _finite(level, 0.0)))


def _font_path(semibold: bool) -> Optional[str]:
    path = FONT_SEMIBOLD_PATH if semibold else FONT_REGULAR_PATH
    return path if os.path.isfile(path) else None


def load_font(size: int, semibold: bool = False) -> ImageFont.ImageFont:
    pixels = max(1, int(round(size)))
    path = _font_path(semibold)
    if path is not None:
        try:
            return ImageFont.truetype(path, pixels)
        except OSError:
            pass
    try:
        return ImageFont.load_default(size=pixels)
    except TypeError:
        return ImageFont.load_default()


def _script_font(text: str) -> Optional[str]:
    """Segoe UI has no CJK glyphs and Pillow does not fall back by itself."""
    for char in text:
        code = ord(char)
        if 0xAC00 <= code <= 0xD7AF or 0x1100 <= code <= 0x11FF:
            return "malgun"
        if 0x2E80 <= code <= 0x9FFF or 0xF900 <= code <= 0xFAFF or 0xFF00 <= code <= 0xFFEF:
            return "msyh"
    return None


@lru_cache(maxsize=32)
def _font(script: Optional[str], size: int, semibold: bool) -> ImageFont.ImageFont:
    if script is not None:
        ending = ".ttc" if script == "msyh" else ".ttf"
        for name in ((script + "bd", script) if semibold else (script,)):
            try:
                return ImageFont.truetype(os.path.join(FONT_FOLDER, name + ending), size)
            except OSError:
                continue
    return load_font(size, semibold)


def text_font(text: str, size: int, semibold: bool = False) -> ImageFont.ImageFont:
    """The font that can draw ``text`` at this pixel size."""
    return _font(_script_font(text), max(1, int(size)), semibold)


def _scale_factors(width: int, height: int, supersample: int) -> Tuple[float, float]:
    return (
        width * supersample / SILK_WIDTH,
        height * supersample / SILK_HEIGHT,
    )


@lru_cache(maxsize=8)
def _glow_layer(width: int, height: int, supersample: int) -> Image.Image:
    fx, fy = _scale_factors(width, height, supersample)
    internal_w = width * supersample
    internal_h = height * supersample
    layer = np.zeros((internal_h, internal_w, 4), dtype=np.float64)
    glows = (
        (73.0, 41.0, 39.0, (0x5D, 0xCF, 0xFF), 0x2B),
        (108.0, 41.0, 40.0, (0x87, 0x55, 0xFF), 0x40),
    )
    ys = np.arange(internal_h, dtype=np.float64) + 0.5
    xs = np.arange(internal_w, dtype=np.float64) + 0.5
    for gx, gy, gr, rgb, peak in glows:
        cx = gx * fx
        cy = gy * fy
        rx = gr * fx
        ry = gr * fy
        if rx <= 0.0 or ry <= 0.0:
            continue
        dx = (xs - cx) / rx
        dy = (ys - cy) / ry
        dist = np.sqrt(dx[None, :] ** 2 + dy[:, None] ** 2)
        inside = dist < 1.0
        alpha = np.where(inside, np.round(peak * (1.0 - dist)), 0.0)
        alpha = np.clip(alpha, 0.0, 255.0)
        src_a = alpha / 255.0
        dst_a = layer[:, :, 3] / 255.0
        out_a = src_a + dst_a * (1.0 - src_a)
        safe = np.where(out_a > 0.0, out_a, 1.0)
        for channel in range(3):
            layer[:, :, channel] = (
                rgb[channel] * src_a
                + layer[:, :, channel] * dst_a * (1.0 - src_a)
            ) / safe
        layer[:, :, 3] = out_a * 255.0
    return Image.fromarray(np.clip(layer, 0, 255).astype(np.uint8), "RGBA")


@lru_cache(maxsize=8)
def _glow_array(width: int, height: int) -> np.ndarray:
    return np.array(_glow_layer(width, height, 1), dtype=np.float32)


@lru_cache(maxsize=8)
def _strand_static(width: int, height: int, supersample: int):
    fx, fy = _scale_factors(width, height, supersample)
    internal_w = width * supersample
    internal_h = height * supersample
    x_logical = np.arange(15.0, 165.0001, 0.5, dtype=np.float64)
    u = (x_logical - 15.0) / 150.0
    envelope = np.sin(np.pi * u) ** 1.7
    z = np.arange(SILK_STRANDS, dtype=np.float64) / 16.0
    colors = np.empty((SILK_STRANDS, 4), dtype=np.float64)
    colors[:, 0] = np.round(110 + 65 * z)
    colors[:, 1] = np.round(220 - 85 * z)
    colors[:, 2] = 255.0
    colors[:, 3] = np.where(np.arange(SILK_STRANDS) % 8 == 0, 235.0, 61.0)
    logical_width = np.where(np.arange(SILK_STRANDS) % 8 == 0, 1.65, 0.9)
    col_start = max(0, int(15.0 * fx))
    col_end = min(internal_w, int(math.ceil(165.0 * fx)) + 1)
    if col_end <= col_start:
        col_end = col_start
    x_cols = np.arange(col_start, col_end, dtype=np.float32)
    u_cols = np.clip((x_cols / fx - 15.0) / 150.0, 0.0, 1.0).astype(np.float32)
    env_cols = np.maximum(np.sin(np.pi * u_cols), 0.0).astype(np.float32) ** 1.7
    return (
        fx,
        fy,
        internal_w,
        internal_h,
        x_logical,
        u,
        envelope,
        z,
        colors,
        logical_width,
        x_cols,
        u_cols,
        env_cols,
    )


def _splat_strokes(
    buffer: np.ndarray,
    xs: np.ndarray,
    ys: np.ndarray,
    colors: np.ndarray,
    widths: np.ndarray,
) -> None:
    internal_h, internal_w = buffer.shape[0], buffer.shape[1]
    if xs.shape[0] == 0 or xs.shape[1] == 0:
        return
    half = np.maximum(0.5, widths * 0.5)
    radius = np.ceil(half).astype(np.int64) + 1
    max_r = int(radius.max())
    offsets = np.arange(-max_r, max_r + 1, dtype=np.intp)
    flat_buffer = buffer.reshape(-1, 4)
    for k in range(xs.shape[0]):
        r = int(radius[k])
        h = float(half[k])
        off = offsets[max_r - r: max_r + r + 1]
        cols = xs[k]
        rows = ys[k]
        base_row = np.floor(rows).astype(np.intp)
        py = base_row[:, None] + off[None, :]
        dy = (py + 0.5) - rows[:, None]
        coverage = np.clip(h + 0.5 - np.abs(dy), 0.0, 1.0)
        col_idx = cols.astype(np.intp)[:, None]
        inside = (
            (py >= 0)
            & (py < internal_h)
            & (col_idx >= 0)
            & (col_idx < internal_w)
        )
        coverage = np.where(inside, coverage, 0.0)
        if not np.any(coverage > 0.0):
            continue
        src_a = coverage * (colors[k, 3] / 255.0)
        idx = (py * internal_w + col_idx).reshape(-1)
        a = src_a.reshape(-1)
        keep = a > 0.0
        if not np.any(keep):
            continue
        idx = idx[keep]
        a = a[keep]
        region = flat_buffer[idx]
        dst_a = region[:, 3] / 255.0
        out_a = a + dst_a * (1.0 - a)
        safe = np.where(out_a > 0.0, out_a, 1.0)
        for channel in range(3):
            region[:, channel] = (
                colors[k, channel] * a
                + region[:, channel] * dst_a * (1.0 - a)
            ) / safe
        region[:, 3] = out_a * 255.0
        flat_buffer[idx] = region


def silk_image(
    width: int,
    height: int,
    level: float,
    phase: float,
    scale: float = 1.0,
) -> Image.Image:
    """Render the Silk waves into an RGBA image of ``width`` x ``height``."""

    width = int(round(_finite(width, 0.0)))
    height = int(round(_finite(height, 0.0)))
    if width < 1 or height < 1:
        raise ValueError("silk image size must be positive")
    width = min(width, 4096)
    height = min(height, 4096)
    level = _clamp_level(level)
    phase = _finite(phase, 0.0)
    stroke_scale = _finite(scale, 1.0)
    if stroke_scale <= 0.0:
        stroke_scale = 1.0
    stroke_scale = min(stroke_scale, 8.0)

    supersample = 1
    fx, fy = _scale_factors(width, height, supersample)
    px_per_width = fx * stroke_scale

    (
        _fx,
        _fy,
        internal_w,
        internal_h,
        x_logical,
        u,
        envelope,
        z,
        colors,
        logical_width,
        x_cols,
        u_cols,
        env_cols,
    ) = _strand_static(width, height, supersample)

    base = _glow_array(width, height).copy()

    u2 = u_cols[None, :]
    z2 = z[:, None]
    wave = (0.5 + 26.0 * level) * (
        0.85 * np.sin(10.0 * u2 + 2.5 * phase + 2.5 * z2)
        + 0.24 * np.sin(19.0 * u2 - 3.0 * phase + z2)
    )
    ys_all = (SILK_CENTRE_Y * fy + wave * env_cols[None, :] * fy).astype(
        np.float32
    )
    xs_all = np.broadcast_to(x_cols[None, :], ys_all.shape)
    widths = np.maximum(1.0, np.round(logical_width * px_per_width))

    _splat_strokes(
        base,
        xs_all,
        ys_all,
        colors,
        widths,
    )

    centre_wave = (0.4 + 14.0 * level) * np.sin(12.0 * u_cols - 2.5 * phase)
    centre_y = (SILK_CENTRE_Y * fy + centre_wave * env_cols * fy).astype(
        np.float32
    )
    centre_color = np.array([[0xE5, 0xE1, 0xFF, 255.0]], dtype=np.float64)
    centre_width = np.array(
        [max(1.0, round(1.35 * px_per_width))], dtype=np.float64
    )
    _splat_strokes(
        base,
        x_cols[None, :],
        centre_y[None, :],
        centre_color,
        centre_width,
    )

    return Image.fromarray(np.clip(base, 0, 255).astype(np.uint8), "RGBA")


def working_wave(t: float) -> Tuple[float, float]:
    """Voice level and phase for the working wave when nobody is speaking."""

    seconds = _finite(t, 0.0)
    level = 0.28 + 0.14 * math.sin(2.0 * seconds)
    return level, 0.4 * seconds


def reduced_motion() -> bool:
    """True when Windows asks apps to reduce animation.  False when unknown."""

    if sys.platform != "win32":
        return False
    try:
        spi = ctypes.windll.user32.SystemParametersInfoW
        spi.argtypes = [
            ctypes.c_uint,
            ctypes.c_uint,
            ctypes.c_void_p,
            ctypes.c_uint,
        ]
        spi.restype = ctypes.c_int
        animations = ctypes.c_int(1)
        ok = spi(
            _SPI_GETCLIENTAREAANIMATION,
            0,
            ctypes.byref(animations),
            0,
        )
        if not ok:
            return False
        return not bool(animations.value)
    except Exception:
        return False


VOICE_ATTACK = 0.20
VOICE_RELEASE = 0.42
WORK_BLEND = 0.7


class SilkVoice:
    """The wave's running state. It moves between windows, so the wave never restarts."""

    def __init__(self, clock: Callable[[], float] = time.monotonic) -> None:
        self._clock = clock
        self._born = clock()
        self._last = self._born
        self._phase = 0.0
        self._voice = Spring(0.0)
        self._work = Spring(0.0)
        self._frames: Dict[Tuple[Any, ...], Tuple[float, Image.Image]] = {}

    def hear(self, level: float) -> None:
        level = _clamp_level(level)
        response = VOICE_ATTACK if level > self._voice.target else VOICE_RELEASE
        self._voice.to(level, self._clock(), response)

    def work(self, working: bool) -> None:
        now = self._clock()
        self._work.to(1.0 if working else 0.0, now, WORK_BLEND)
        if working:
            self._voice.to(0.0, now, VOICE_RELEASE)

    def level(self) -> float:
        now = self._clock()
        work = _clamp_level(self._work.at(now))
        breath = 0.05 + 0.03 * math.sin(2.2 * (now - self._born))
        voice = max(breath, self._voice.at(now))
        busy, _ = working_wave(now - self._born)
        return _clamp_level(voice + (busy - voice) * work)

    def picture(self, width: int, height: int) -> Image.Image:
        """The wave now. Frames are shared for 1/30 s, which the eye cannot tell."""
        if reduced_motion():
            key = (width, height, "static")
            cached = self._frames.get(key)
            if cached is not None:
                return cached[1]
            image = silk_image(width, height, *FIXED_FRAME)
            self._frames[key] = (self._clock(), image)
            return image
        now = self._clock()
        made, image = self._frames.get((width, height), (-1.0, None))
        if image is not None and now - made < 0.9 / IDLE_FPS:
            return image
        level = self.level()
        self._phase += min(0.1, max(0.0, now - self._last)) * (0.45 + 1.5 * level)
        self._last = now
        image = silk_image(width, height, level, self._phase)
        self._frames[(width, height)] = (now, image)
        return image


@dataclass(frozen=True)
class WaveOrigin:
    """A wave already on screen that another window can take over.

    Draw ``voice`` at ``rect`` (screen pixels) first, then call ``release`` so
    the old window stops drawing it. In that order the wave never blinks.
    """

    rect: Tuple[int, int, int, int]
    voice: SilkVoice
    release: Callable[[], None]
