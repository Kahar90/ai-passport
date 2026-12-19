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

from .motion import IDLE_FPS, Spring

PANEL_TOP = "#292a30"
PANEL_BOTTOM = "#17181d"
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
    layer = Image.new("RGBA", (internal_w, internal_h), (0, 0, 0, 0))
    glows = (
        (73.0, 41.0, 39.0, (0x5D, 0xCF, 0xFF), 0x2B),
        (108.0, 41.0, 40.0, (0x87, 0x55, 0xFF), 0x40),
    )
    for gx, gy, gr, rgb, peak in glows:
        cx = gx * fx
        cy = gy * fy
        rx = gr * fx
        ry = gr * fy
        left = max(0, int(math.floor(cx - rx)))
        top = max(0, int(math.floor(cy - ry)))
        right = min(internal_w, int(math.ceil(cx + rx)) + 1)
        bottom = min(internal_h, int(math.ceil(cy + ry)) + 1)
        if right <= left or bottom <= top:
            continue
        single = Image.new("RGBA", (internal_w, internal_h), (0, 0, 0, 0))
        pixels = single.load()
        for py in range(top, bottom):
            dy = (py + 0.5 - cy) / ry
            for px in range(left, right):
                dx = (px + 0.5 - cx) / rx
                dist = math.sqrt(dx * dx + dy * dy)
                if dist >= 1.0:
                    continue
                alpha = int(round(peak * (1.0 - dist)))
                if alpha <= 0:
                    continue
                pixels[px, py] = (rgb[0], rgb[1], rgb[2], alpha)
        layer = Image.alpha_composite(layer, single)
    return layer


def _stroke(base: Image.Image, points: list, color: Tuple[int, int, int, int], width: int) -> None:
    pad = width + 2
    top = max(0, int(min(y for _, y in points)) - pad)
    bottom = min(base.height, int(max(y for _, y in points)) + pad + 1)
    layer = Image.new("RGBA", (base.width, bottom - top), (0, 0, 0, 0))
    ImageDraw.Draw(layer).line(
        [(x, y - top) for x, y in points], fill=color, width=max(1, width), joint="curve"
    )
    base.alpha_composite(layer, (0, top))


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

    supersample = SILK_SUPERSAMPLE
    while width * supersample * height * supersample > 4_000_000 and supersample > 1:
        supersample -= 1
    internal_w = width * supersample
    internal_h = height * supersample
    fx, fy = _scale_factors(width, height, supersample)
    px_per_width = fx * stroke_scale

    base = _glow_layer(width, height, supersample).copy()

    for j in range(SILK_STRANDS):
        z = j / 16.0
        points = []
        x = 15.0
        while x <= 165.0001:
            u = (x - 15.0) / 150.0
            envelope = math.sin(math.pi * u) ** 1.7
            wave = (0.5 + 26.0 * level) * (
                0.85
                * math.sin(10.0 * u + 2.5 * phase + 2.5 * z)
                + 0.24 * math.sin(19.0 * u - 3.0 * phase + z)
            )
            points.append((x * fx, SILK_CENTRE_Y * fy + wave * envelope * fy))
            x += 0.5
        color = (
            int(round(110 + 65 * z)),
            int(round(220 - 85 * z)),
            255,
            235 if j % 8 == 0 else 61,
        )
        logical_width = 1.65 if j % 8 == 0 else 0.9
        _stroke(
            base,
            points,
            color,
            max(1, int(round(logical_width * px_per_width))),
        )

    centre_points = []
    x = 15.0
    while x <= 165.0001:
        u = (x - 15.0) / 150.0
        envelope = math.sin(math.pi * u) ** 1.7
        wave = (0.4 + 14.0 * level) * math.sin(12.0 * u - 2.5 * phase)
        centre_points.append((x * fx, SILK_CENTRE_Y * fy + wave * envelope * fy))
        x += 0.5
    _stroke(
        base,
        centre_points,
        (0xE5, 0xE1, 0xFF, 255),
        max(1, int(round(1.35 * px_per_width))),
    )

    if supersample != 1:
        return base.resize((width, height), _LANCZOS)
    return base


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
        self._frames: Dict[Tuple[int, int], Tuple[float, Image.Image]] = {}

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
            return silk_image(width, height, *FIXED_FRAME)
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
