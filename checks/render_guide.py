"""Render a deterministic contact sheet of guide cues:

    python -m checks.render_guide OUT.png

Every panel is drawn from scratch on a simulated desktop (no screen capture,
no Tk windows, no clock) at a fixed animation moment. The same command always
writes the same PNG.
"""

from __future__ import annotations

import math
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import List, Tuple

import numpy as np
from PIL import Image, ImageDraw

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from bridge.guide_ink import guide_frame, layout_guide  # noqa: E402
from bridge.silk import load_font, text_font  # noqa: E402

PANEL_W, PANEL_H = 740, 440
SS = 2
COLUMNS = 3
GAP = 20
PAD = 24
HEADER = 74
CANVAS_BG = (16, 18, 24)


@dataclass(frozen=True)
class PanelSpec:
    title: str
    scale: float
    style: str
    step: int
    age: float
    caption: str
    kind: str
    target: Tuple[int, int, int, int]


PANELS: Tuple[PanelSpec, ...] = (
    PanelSpec(
        title="100%  ·  ring  ·  step 1  ·  t = 0.10 s",
        scale=1.0,
        style="ring",
        step=1,
        age=0.10,
        caption="Click Ask Passport to ask about your screen.",
        kind="app",
        target=(492, 104, 644, 142),
    ),
    PanelSpec(
        title="100%  ·  ring  ·  step 1  ·  t = 1.10 s",
        scale=1.0,
        style="ring",
        step=1,
        age=1.10,
        caption="Click Ask Passport to ask about your screen.",
        kind="app",
        target=(492, 104, 644, 142),
    ),
    PanelSpec(
        title="150%  ·  underline  ·  step 2  ·  t = 0.20 s",
        scale=1.5,
        style="underline",
        step=2,
        age=0.20,
        caption="Select the text, then hold ▼ and ask your question.",
        kind="editor",
        target=(146, 196, 508, 250),
    ),
    PanelSpec(
        title="150%  ·  arrow  ·  step 3  ·  t = 0.62 s",
        scale=1.5,
        style="arrow",
        step=3,
        age=0.62,
        caption="Press Ctrl+Alt+/ to open Ask anywhere.",
        kind="ask",
        target=(176, 142, 398, 202),
    ),
    PanelSpec(
        title="200%  ·  arrow  ·  t = 1.10 s",
        scale=2.0,
        style="arrow",
        step=0,
        age=1.10,
        caption="Ask about anything on screen.",
        kind="ask",
        target=(122, 300, 356, 370),
    ),
    PanelSpec(
        title="200%  ·  underline  ·  step 4  ·  t = 1.10 s",
        scale=2.0,
        style="underline",
        step=4,
        age=1.10,
        caption="Open Dictation settings to check your speech model.",
        kind="settings",
        target=(556, 302, 690, 382),
    ),
)


def _rgba(color: Tuple[int, int, int], alpha: int = 255) -> Tuple[int, int, int, int]:
    return color[0], color[1], color[2], alpha


def _wallpaper(width: int, height: int) -> Image.Image:
    ys = np.linspace(0.0, 1.0, height, dtype=np.float32)[:, None]
    xs = np.linspace(0.0, 1.0, width, dtype=np.float32)[None, :]
    red = 22.0 + 16.0 * xs + 10.0 * ys
    green = 34.0 + 22.0 * xs + 14.0 * ys
    blue = 52.0 + 32.0 * xs + 22.0 * ys
    pixels = np.stack(
        (np.broadcast_to(red, (height, width)),
         np.broadcast_to(green, (height, width)),
         np.broadcast_to(blue, (height, width))),
        axis=-1,
    )
    return Image.fromarray(np.clip(pixels, 0, 255).astype(np.uint8), "RGB").convert("RGBA")


def _r(draw: ImageDraw.ImageDraw, box: Tuple[float, float, float, float],
       radius: float, fill=None, outline=None, width: int = 1) -> None:
    x0, y0, x1, y1 = (int(round(v * SS)) for v in box)
    draw.rounded_rectangle(
        (x0, y0, x1, y1),
        radius=max(0, int(round(radius * SS))),
        fill=fill,
        outline=outline,
        width=width,
    )


def _rect(draw: ImageDraw.ImageDraw, box: Tuple[float, float, float, float], fill) -> None:
    x0, y0, x1, y1 = (int(round(v * SS)) for v in box)
    draw.rectangle((x0, y0, x1, y1), fill=fill)


def _ellipse(draw: ImageDraw.ImageDraw, box: Tuple[float, float, float, float], fill) -> None:
    x0, y0, x1, y1 = (int(round(v * SS)) for v in box)
    draw.ellipse((x0, y0, x1, y1), fill=fill)


def _text(draw: ImageDraw.ImageDraw, xy: Tuple[float, float], text: str,
          size: float, color, bold: bool = False) -> None:
    font = text_font(text, max(1, int(round(size * SS))), bold)
    draw.text((int(round(xy[0] * SS)), int(round(xy[1] * SS))), text, font=font, fill=color)


def _fit_text(draw: ImageDraw.ImageDraw, box: Tuple[int, int, int, int], text: str,
              color, bold: bool = True, pad: int = 10) -> None:
    x0, y0, x1, y1 = box
    width = max(1, x1 - x0 - 2 * pad)
    height = max(1, y1 - y0)
    size = max(8.0, min(height * 0.46, 17.0))
    while size > 7.0:
        font = text_font(text, max(1, int(round(size * SS))), bold)
        if font.getlength(text) <= width * SS:
            break
        size -= 0.5
    font = text_font(text, max(1, int(round(size * SS))), bold)
    bbox = font.getbbox("Hg")
    text_h = bbox[3] - bbox[1]
    x = x0 + pad
    y = y0 + (height - text_h / SS) / 2.0 - bbox[1] / SS
    draw.text((int(round(x * SS)), int(round(y * SS))), text, font=font, fill=color)


def _desktop(spec: PanelSpec) -> Image.Image:
    width, height = PANEL_W * SS, PANEL_H * SS
    image = _wallpaper(width, height)
    draw = ImageDraw.Draw(image)
    scale = spec.scale

    # A few calm desktop icons on the left.
    icon = round(26 + 6 * scale)
    for index in range(3):
        x = 18
        y = 96 + index * (icon + 24)
        _r(draw, (x, y, x + icon, y + icon), 7, fill=(255, 255, 255, 46))
        _rect(draw, (x + 6, y + 6, x + icon - 6, y + icon - 6), (180, 214, 255, 90))
        _rect(draw, (x + 1, y + icon + 4, x + icon * 0.72, y + icon + 8), (220, 230, 246, 90))

    # Taskbar and tray badge.
    tray_h = round(30 + 4 * scale)
    _rect(draw, (0, PANEL_H - tray_h, PANEL_W, PANEL_H), (17, 22, 31, 232))
    _rect(draw, (0, PANEL_H - tray_h, PANEL_W, PANEL_H - tray_h + 1), (255, 255, 255, 32))
    _text(draw, (18, PANEL_H - tray_h + 8), "Start", 12, (222, 230, 244, 220), True)
    tray_x = PANEL_W - 42
    tray_y = PANEL_H - tray_h / 2.0
    _ellipse(draw, (tray_x - 7, tray_y - 7, tray_x + 7, tray_y + 7), (126, 224, 255, 235))
    _ellipse(draw, (tray_x - 3, tray_y - 3, tray_x + 3, tray_y + 3), (34, 46, 66, 255))
    _text(draw, (PANEL_W - 126, PANEL_H - tray_h + 8), "9:41", 12, (222, 230, 244, 220))

    # The mock app window.
    left, top, right, bottom = 38, 54, PANEL_W - 38, PANEL_H - tray_h - 18
    _r(draw, (left + 5, top + 7, right + 5, bottom + 7), 13, fill=(4, 8, 18, 70))
    _r(draw, (left, top, right, bottom), 13, fill=(244, 246, 250, 255))
    bar_h = round(24 + 9 * scale)
    _r(draw, (left, top, right, top + bar_h), 13, fill=(232, 237, 245, 255))
    _rect(draw, (left, top + bar_h - 10, right, top + bar_h), (232, 237, 245, 255))
    _rect(draw, (left, top + bar_h, right, top + bar_h + 1), (204, 212, 224, 255))
    title = {
        "app": "Passport Notes",
        "editor": "Passport Notes — Draft",
        "ask": "Passport Ask",
        "settings": "Passport Settings",
    }[spec.kind]
    _text(draw, (left + 18, top + max(4, (bar_h - 15) / 2)), title, 13, (46, 56, 74, 255), True)
    for index, color in enumerate(((236, 106, 94), (245, 191, 79), (98, 197, 122))):
        cx = right - 22 - (2 - index) * 19
        cy = top + bar_h / 2.0
        _ellipse(draw, (cx - 5, cy - 5, cx + 5, cy + 5), color + (255,))

    if spec.kind == "app":
        _text(draw, (left + 22, top + bar_h + 16), "Today", 13, (40, 50, 68, 255), True)
        for i in range(5):
            y = top + bar_h + 44 + i * 24
            _rect(draw, (left + 24, y, left + 24 + (170 + (i * 53) % 160), y + 8),
                  (176, 186, 202, 255))
        _r(draw, spec.target, 8, fill=(54, 112, 244, 255))
        _fit_text(draw, spec.target, "Ask Passport", (255, 255, 255, 255), True)
    elif spec.kind == "editor":
        _r(draw, (left + 18, top + bar_h + 14, left + 188, top + bar_h + 38),
           7, fill=(255, 255, 255, 255), outline=(206, 214, 226, 255), width=2)
        _text(draw, (left + 30, top + bar_h + 19), "File   Edit   View", 12, (70, 82, 102, 255))
        for i in range(4):
            y = top + bar_h + 56 + i * 29
            _rect(draw, (left + 30, y, left + 30 + (230 + (i * 71) % 240), y + 9),
                  (176, 186, 202, 255))
        _r(draw, spec.target, 6, fill=(186, 210, 255, 255))
        _fit_text(draw, spec.target,
                  "Passport Ask reads the text you select.",
                  (28, 44, 78, 255), False, pad=10)
        for i in range(2):
            y = spec.target[3] + 26 + i * 29
            _rect(draw, (left + 30, y, left + 30 + (310 - i * 80), y + 9),
                  (176, 186, 202, 255))
    elif spec.kind == "ask":
        card_left = max(left + 20, min(spec.target[0] - 26, right - 230))
        card_top = max(top + bar_h + 16, spec.target[1] - 66)
        card_right = min(right - 18, max(spec.target[2] + 26, card_left + 300))
        card_bottom = min(bottom - 14, max(spec.target[3] + 34, card_top + 146))
        if spec.scale >= 1.8:
            card_left, card_top = left + 18, top + bar_h + 14
            card_right, card_bottom = right - 18, bottom - 12
        _r(draw, (card_left + 4, card_top + 5, card_right + 4, card_bottom + 5), 14,
           fill=(50, 64, 88, 28))
        _r(draw, (card_left, card_top, card_right, card_bottom), 14,
           fill=(255, 255, 255, 255), outline=(210, 218, 230, 255), width=2)
        _text(draw, (card_left + 18, card_top + 14), "Ask Passport", 13,
              (62, 78, 110, 255), True)
        _r(draw, (card_left + 16, card_top + 40, card_right - 16, card_top + 72),
           8, fill=(240, 244, 250, 255), outline=(214, 222, 234, 255), width=2)
        _text(draw, (card_left + 26, card_top + 48), "What is on my screen?", 12,
              (86, 98, 118, 255))
        _r(draw, spec.target, 10, fill=(54, 112, 244, 255))
        _fit_text(draw, spec.target, "Ask about this screen", (255, 255, 255, 255), True)
        if card_bottom - card_top > 150:
            _rect(draw, (card_left + 18, card_top + 118, card_right - 100, card_top + 126),
                  (190, 200, 214, 255))
            _rect(draw, (card_left + 18, card_top + 136, card_right - 150, card_top + 144),
                  (206, 214, 226, 255))
    else:
        sidebar_right = left + 178
        _rect(draw, (left + 1, top + bar_h + 1, sidebar_right, bottom - 1),
              (236, 240, 247, 255))
        _rect(draw, (sidebar_right, top + bar_h + 1, sidebar_right + 1, bottom - 1),
              (206, 214, 226, 255))
        for i, label in enumerate(("General", "Audio", "Dictation", "Plugins")):
            y = top + bar_h + 22 + i * 30
            _text(draw, (left + 22, y), label, 12, (66, 78, 98, 255), i == 2)
        _text(draw, (sidebar_right + 22, top + bar_h + 20), "Dictation", 14,
              (40, 50, 68, 255), True)
        for i in range(3):
            y = top + bar_h + 58 + i * 44
            _rect(draw, (sidebar_right + 22, y, sidebar_right + 178, y + 10),
                  (176, 186, 202, 255))
            _rect(draw, (sidebar_right + 22, y + 19, sidebar_right + 118, y + 26),
                  (202, 210, 222, 255))
        _r(draw, spec.target, 8, fill=(54, 112, 244, 255))
        _fit_text(draw, spec.target, "Choose a model…", (255, 255, 255, 255), True)

    # Quiet panel annotation for the contact sheet.
    label_font = load_font(12 * SS, True)
    label_w = label_font.getlength(spec.title) / SS
    pill = (12, 10, 12 + label_w + 20, 34)
    _r(draw, pill, 10, fill=(13, 17, 25, 210))
    _text(draw, (22, 15), spec.title, 12, (226, 236, 250, 240), True)
    return image.resize((PANEL_W, PANEL_H), Image.LANCZOS)


def _composite_clipped(panel: Image.Image, frame: Image.Image, x: int, y: int) -> None:
    left = max(0, -x)
    top = max(0, -y)
    right = min(frame.width, panel.width - x)
    bottom = min(frame.height, panel.height - y)
    if right <= left or bottom <= top:
        return
    if (left, top, right, bottom) != (0, 0, frame.width, frame.height):
        frame = frame.crop((left, top, right, bottom))
    panel.alpha_composite(frame, (x + left, y + top))


def _render_panel(spec: PanelSpec) -> Image.Image:
    panel = _desktop(spec)
    layout = layout_guide(
        spec.target,
        spec.caption,
        (0, 0, PANEL_W, PANEL_H),
        style=spec.style,
        step=spec.step,
        scale=spec.scale,
    )
    frame, left, top = guide_frame(layout, spec.age, motion=True)
    _composite_clipped(panel, frame, left, top)
    return panel.convert("RGB")


def render_sheet() -> Image.Image:
    rows = math.ceil(len(PANELS) / COLUMNS)
    width = PAD * 2 + COLUMNS * PANEL_W + (COLUMNS - 1) * GAP
    height = HEADER + rows * PANEL_H + (rows - 1) * GAP + PAD
    sheet = Image.new("RGB", (width, height), CANVAS_BG)
    draw = ImageDraw.Draw(sheet)
    title_font = load_font(28, True)
    sub_font = load_font(14, False)
    draw.text((PAD, 16), "Passport Ask · guide ink", font=title_font, fill=(244, 248, 255))
    draw.text(
        (PAD, 50),
        "Read-only annotated cues at 100%, 150% and 200% on a simulated desktop",
        font=sub_font,
        fill=(158, 172, 194),
    )
    for index, spec in enumerate(PANELS):
        column = index % COLUMNS
        row = index // COLUMNS
        x = PAD + column * (PANEL_W + GAP)
        y = HEADER + row * (PANEL_H + GAP)
        sheet.paste(_render_panel(spec), (x, y))
    return sheet


def main(argv: List[str] | None = None) -> int:
    args = list(sys.argv[1:] if argv is None else argv)
    if len(args) != 1:
        print("usage: python -m checks.render_guide OUTPUT.png")
        return 2
    output = Path(args[0]).resolve()
    output.parent.mkdir(parents=True, exist_ok=True)
    sheet = render_sheet()
    sheet.save(output, format="PNG")
    print(f"wrote {output}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
