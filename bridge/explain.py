"""Answers that Hermes draws on the screen: what it is told, and what it sends back.

Hermes writes a drawing as a small program in its reply. This module builds the
instructions for it, says where on the screen the drawing may go, and finds the
program in a reply that is still coming in. Nothing here touches a window.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from functools import lru_cache
from pathlib import Path
from typing import List, Optional, Tuple

Rect = Tuple[int, int, int, int]

FOLDER = Path(__file__).resolve().parent / "drawing"
CANVAS_WIDTH = 1280
CAPTION_FROM = 0.86
GAP = 24  # canvas units between the drawing, the Ask panel and the screen's edge
WORDS_PER_SECOND = 2.6
MAX_PROGRAM = 60000

_LEVEL = {
    "beats": "3 to 6",
    "calls": "70",
    "parts": "15-40 parts, with the small things that make it recognisable",
    "partsAtMost": "50",
}


@dataclass(frozen=True)
class Canvas:
    """One screen as Hermes sees it: ``width`` by ``height`` units over ``rect``."""

    rect: Rect  # screen pixels
    scale: float  # of Windows on that screen
    width: int
    height: int
    free: Rect  # the room for the drawing, in units

    @property
    def unit(self) -> float:
        """Screen pixels in one canvas unit."""
        return (self.rect[2] - self.rect[0]) / self.width


@dataclass(frozen=True)
class Reply:
    """A reply taken apart: the words around the program, and the program so far."""

    words: str
    program: str = ""
    waiting: bool = False  # a code block has begun that may still turn out a program


def make_canvas(rect: Rect, scale: float = 1.0, panel: Optional[Rect] = None) -> Canvas:
    """The canvas over ``rect``, with the largest free part beside ``panel``."""
    left, top, right, bottom = rect
    width = CANVAS_WIDTH
    unit = max(0.01, (right - left) / width)
    height = max(1, round((bottom - top) / unit))
    floor = int(height * CAPTION_FROM)
    whole = (GAP, GAP, width - GAP, floor)
    rooms: List[Rect] = [whole]
    if panel is not None:
        x0, y0, x1, y1 = (
            int((panel[0] - left) / unit) - GAP, int((panel[1] - top) / unit) - GAP,
            int((panel[2] - left) / unit) + GAP, int((panel[3] - top) / unit) + GAP,
        )
        if x0 < whole[2] and x1 > whole[0] and y0 < whole[3] and y1 > whole[1]:
            rooms = [
                (whole[0], whole[1], min(x0, whole[2]), whole[3]),
                (max(x1, whole[0]), whole[1], whole[2], whole[3]),
                (whole[0], whole[1], whole[2], min(y0, whole[3])),
                (whole[0], max(y1, whole[1]), whole[2], whole[3]),
            ]

    def use(room: Rect) -> float:
        across, down = max(0, room[2] - room[0]), max(0, room[3] - room[1])
        # A narrow strip holds little of a drawing, whatever its area.
        return min(across, down * 1.6) * min(down, across * 1.2)

    best = max(rooms, key=use)
    if best[2] - best[0] < 320 or best[3] - best[1] < 260:
        best = whole  # the panel fills the screen; it can be moved
    return Canvas(rect, scale, width, height, best)


@lru_cache(maxsize=1)
def _guide_text() -> str:
    return (FOLDER / "guide.md").read_text(encoding="utf-8")


def guide(canvas: Canvas, picture: Optional[Tuple[Rect, Tuple[int, int]]] = None) -> str:
    """What Hermes must know to draw on ``canvas``.

    ``picture`` is the picture that goes with the question: the part of the
    screen it shows, in pixels, and its own size.
    """
    x0, y0, x1, y1 = canvas.free
    room = (
        f"The room for your drawing: x {x0} to {x1}, y {y0} to {y1}"
        f" ({x1 - x0} wide, {y1 - y0} high). Fill most of it. The rest of the screen may"
        " hold Passport's own panel."
    )
    if picture is None:
        screen = (
            "You can't see what is on the screen under your drawing, so point at nothing on it."
        )
    else:
        (left, top, right, bottom), (across, down) = picture
        unit = canvas.unit
        at_x, at_y = (left - canvas.rect[0]) / unit, (top - canvas.rect[1]) / unit
        by_x, by_y = (right - left) / unit / max(1, across), (bottom - top) / unit / max(1, down)
        screen = (
            "The picture that came with the question shows a part of this screen. When the"
            " question is about something in it, point at it where it really is with a circle(),"
            " an arrow() from your card, or a highlight(). A point (px, py) in the picture"
            f" ({across} by {down} pixels) is at x = {at_x:.0f} + px * {by_x:.4f},"
            f" y = {at_y:.0f} + py * {by_y:.4f} on the canvas."
        )
    values = dict(
        _LEVEL,
        W=str(canvas.width),
        H=str(canvas.height),
        captionTop=str(int(canvas.height * CAPTION_FROM)),
        free=room,
        screen=screen,
    )
    return re.sub(r"\{\{(\w+)\}\}", lambda found: values[found.group(1)], _guide_text())


DRAW_TEXT = "Draw it on my screen."  # what the chat shows for the prompt with the rules
DRAW_NOW = (
    "The drawing is open. Reply to my question now with the ```js program and nothing else."
    " Boxes with arrows between them always go through diagram(), never rect() and arrow()."
    " If a drawing can't answer it, reply in words instead, with no program."
    " Never make up numbers. If the question is about figures that you were not given, find"
    " them first with your tools, or ask me for them in words with no program."
)
FOLLOW_HINT = (
    "Your last drawing is still on my screen. If the answer changes it, adds to it or needs"
    " another drawing, call draw_to_explain again. Otherwise answer in words."
)

_DRAW = re.compile(
    r"\b(draw|sketch|diagram|animate|visuali[sz]e|illustrate|in 3 ?d|3 ?d (?:model|view|drawing)|"
    r"(?:with|using|as|make|create|give|show)(?: me| us)? (?:a|an|some) (?:\w+ )?"
    r"(?:drawings?|pictures?|animations?|illustrations?|flow ?charts?|mind ?maps?|org ?charts?|decision trees?)(?!-)|"
    r"(?:use|using|on) (?:a|the) white ?board|"
    r"gambar(?:kan)?|ilustrasikan|visualisasikan)\b"
)
# "Draw up a contract", "what does this diagram mean", "draw a chart in my spreadsheet".
_NOT_A_PICTURE = re.compile(
    r"\bdraw (?:up|on)\b|\bdraw (?:a |an |any |the |your )?(?:conclusions?|blank|lots|line under)\b"
    r"|\b(?:this|that|these|my) (?:\w+ )?(?:diagram|sketch|drawing|picture|animation|illustration|flow ?chart)\b"
    r"|\b(?:in|into|on|to|inside) (?:(?:my|the|a|this|that) (?:\w+ )?)?(?:excel|word|powerpoint|ppt"
    r"|paint|onenote|visio|figma|canva|photoshop|autocad|excalidraw|draw\.io|spreadsheet|sheet"
    r"|workbook|slides?|deck|presentation|document|doc|notes?|file|folder|desktop)\b"
)
# Said while a drawing is up: "zoom in on the valve", "make the piston red", "quiz me".
_CHANGE = re.compile(
    r"\b(?:zoom|close[- ]?up|closer|quiz me|label (?:the|each|every|all|it)|step by step|point (?:at|to|out)"
    r"|(?:take|pull|break) (?:\w+ ){0,5}apart|show (?:me |us )?(?:where|how|what|which|it|the|inside)"
    r"|what (?:happens|would happen) (?:when|if|next))\b"
    r"|^\W*(?:(?:and|now|then|ok(?:ay)?|please|can you|could you)[ ,]+)*"
    r"(?:show(?: me)?|make|add|hide|remove|take away|bring back|highlight|mark|colou?r|rotate|turn|spin|flip|move"
    r"|slow|speed|play|enlarge|shrink|explode|open|cut|circle|continue|go on|next"
    r"|go back|undo|redo|redraw|restore|change|replace|rename|swap|switch|split|merge|combine|group"
    r"|shorten|simplify|expand|extend|double|halve|bigger|smaller|sort|order|rank|arrange|reverse|put|use|include|leave out|drop|delete)\b"
)
_STEPS = re.compile(r"\b(?:how (?:to|do i|can i|would i|do you)|where)\b")


def wants_drawing(text: str) -> bool:
    """True when the words themselves ask for a picture, not for steps in an app."""
    if not isinstance(text, str):
        return False
    words = text.lower()
    if _NOT_A_PICTURE.search(words):
        return False
    found = _DRAW.search(words)
    # "Show me how to draw a circle" is about an app.
    return found is not None and _STEPS.search(words[: found.start()]) is None


_BACK = re.compile(
    r"\b(?:go back|back to|bring (?:\w+ ){1,4}back|show (?:\w+ ){1,4}again|redraw|draw (?:it|that) again|continue|carry on|make|add"
    r"|change|colou?r|label|shorten|simplify|zoom|quiz me|turn|swap|remove|hide)\b"
)
_DRAWING = re.compile(
    r"\b(?:drawings?|pictures?|sketch|diagram|trees?|flow ?charts?|charts?|graph|bars?|time ?line|mind ?map|model"
    r"|box(?:es)?|arrows?|labels?|whiteboard|animation|redraw|draw)\b"
)


def wants_back(text: str) -> bool:
    """True when the words ask for a drawing that was closed a moment ago."""
    if not isinstance(text, str):
        return False
    words = re.sub(r"\b(?:this|that|these|my)\b", "the", text.lower())
    return (
        _NOT_A_PICTURE.search(words) is None
        and _BACK.search(words) is not None
        and _DRAWING.search(words) is not None
    )


def wants_change(text: str) -> bool:
    """True when the words ask to change or go on with the drawing that is up."""
    if not isinstance(text, str):
        return False
    words = text.lower()
    return _NOT_A_PICTURE.search(words) is None and _CHANGE.search(words) is not None


_FENCE = re.compile(r"^[ \t]*```[ \t]*(\w*)[^\n]*(\n|$)", re.MULTILINE)
_END = re.compile(r"^[ \t]*```[ \t]*$", re.MULTILINE)
_COMMENTS = re.compile(r"\A(?:\s+|//[^\n]*(?:\n|\Z)|/\*.*?\*/)*", re.DOTALL)
_FIRST = ("step(", "keep(", "say(")
_HASH = re.compile(r"^([ \t]*)#(?=[ \t#!]|$)", re.MULTILINE)


def _tidy(body: str) -> str:
    """Models sometimes write a comment as ``# words``, which ends a JavaScript program."""
    return _HASH.sub(r"\1//", body)


MAX_UNSURE = 400
_DECLARES = re.compile(r"(?:c(?:o(?:n(?:st?)?)?)?|l(?:et?)?|var?)(?:\s|\Z)")
# A statement that draws on the board, with its place: ``card(c.x, c.y, …``.
_DRAWS = re.compile(
    r"^[ \t]*(?:(?:const|let|var)\s+[\w$]+\s*=\s*)?(?:card|figure|chart|timeline|diagram|molecule|cell"
    r"|mechanism|mitosis|circulation|dna)\(\s*[\w$.+\-*/ ]+,[\w$.+\-*/ ]+,",
    re.MULTILINE,
)


def _is_program(body: str, alone: bool = True) -> Optional[bool]:
    """Whether code is a drawing. None while it is too short to tell."""
    start = body[_COMMENTS.match(body).end():]
    if start.startswith(_FIRST):
        return True
    if any(first.startswith(start) for first in _FIRST) or start.startswith("/"):
        return None
    if _DRAWS.search(body):  # it forgot to start with step(1)
        return True
    # A drawing without its first step() starts with its card's box. Other code does too.
    return None if alone and _DECLARES.match(start) and len(start) < MAX_UNSURE else False


_STRINGS = re.compile(r""""(?:\\.|[^"\\\n])*"|'(?:\\.|[^'\\\n])*'|`(?:\\.|[^`\\])*`""")
_NAMES = re.compile(r"\b(?:const|let|var|function)\s+([A-Za-z_$][\w$]*)")
_ARGUMENTS = re.compile(r"(?:\(([^()]*)\)|([A-Za-z_$][\w$]*))\s*=>")
_BEAT = re.compile(r"\b(?:step|say)\([^)]*\)[ \t]*;?")
_STEP = re.compile(r"\bstep\(\s*(\d+)")
# What only a new drawing starts with.
_BOARD = re.compile(
    r"\b(?:card|figure|photo|chart|timeline|diagram|molecule|cell|mechanism|mitosis"
    r"|circulation|dna)\("
)


def goes_on(program: str, before: str, done: bool = False) -> Optional[bool]:
    """Whether a program goes on with the drawing of the program ``before``.

    Such a program starts with ``keep()``, but models forget that and use the
    names of the first program, which would then be gone with its drawing.
    None while the program is too short to tell.
    """
    if program[_COMMENTS.match(program).end():].startswith("keep("):
        return True
    if not before.strip():
        return False
    code = _STRINGS.sub("''", re.sub(r"//[^\n]*", "", _STRINGS.sub("''", program)))
    if not done:
        code = code[: code.rfind("\n") + 1]
    step = _STEP.search(code)
    names = set(_NAMES.findall(before))
    for line in _BEAT.sub("", code).splitlines():
        names.difference_update(_NAMES.findall(line))
        for several, one in _ARGUMENTS.findall(line):
            names.difference_update(re.findall(r"[A-Za-z_$][\w$]*", several or one))
        used = re.findall(r"(?<![\w$.])([A-Za-z_$][\w$]*)\s*(?=[.,)\]+*/-])", line)
        if names.intersection(used):
            return True
        if _BOARD.search(line):
            return False
        if "(" in line:
            return step is not None and int(step.group(1)) > 1
    return False if done else None


def read_reply(text: str, done: bool = False) -> Reply:
    """Take a whole reply, or as much of it as has come, apart."""
    if "```" not in text and _is_program(text):  # the code block's fence was forgotten
        return Reply("", text[:MAX_PROGRAM])
    for fence in _FENCE.finditer(text):
        if fence.group(1).lower() not in ("", "js", "javascript"):
            continue
        body = _tidy(text[fence.end():])
        verdict = _is_program(body, not text[: fence.start()].strip())
        if verdict is None and not done and not _END.search(body):
            return Reply(text[: fence.start()].strip(), waiting=True)
        if verdict:
            end = _END.search(body)
            program = body[: end.start()] if end else body
            after = body[end.end():] if end else ""
            words = "\n\n".join(part for part in (text[: fence.start()].strip(), after.strip()) if part)
            return Reply(words, program[:MAX_PROGRAM])
        break
    return Reply(text)


_SAY = re.compile(r"""\bsay\(\s*("(?:\\.|[^"\\])*"|'(?:\\.|[^'\\])*'|`(?:\\.|[^`\\])*`)""")


def spoken_lines(program: str) -> List[str]:
    """The lines a program says, as far as they can be read without running it."""
    lines = []
    for found in _SAY.finditer(program):
        text = re.sub(r"\\(.)", r"\1", found.group(1)[1:-1])
        text = " ".join(re.sub(r"\$\{[^}]*\}", "", text).split())
        if text:
            lines.append(text)
    return lines


def seconds_to_say(text: str) -> float:
    return max(0.8, len(text.split()) / WORDS_PER_SECOND)
