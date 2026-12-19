"""What a task card shows: its updates, its output and how a reply is laid out."""

import re
from dataclasses import dataclass
from typing import Any, Optional, Tuple

MAX_TITLE_CHARS = 140
TITLE_NOTE = "Adjusting to what you said"
NOTE_LABEL = "You: {}"
MAX_NOTE_CHARS = 1000
NOTE_TEXT = (
    "The user added this while you worked: \"{}\". Follow it from now on. Where it differs "
    "from the goal, it replaces that part of the goal."
)


@dataclass(frozen=True)
class TaskOutput:
    """Something the task made that the card can open: a saved file or an app window."""

    kind: str
    target: Any
    label: str


@dataclass(frozen=True)
class TaskUpdate:
    state: str
    title: str
    steps: Tuple[Tuple[str, bool], ...]
    detail: str = ""
    calls: int = 0
    launches: int = 0
    output: Optional[TaskOutput] = None


MAX_LABEL_CHARS = 16


def _label(verb: str, name: str, fallback: str) -> str:
    label = f"{verb} {name}"
    return label if name and len(label) <= MAX_LABEL_CHARS else f"{verb} {fallback}"


_LINK_MARK_RE = re.compile(r"\[([^\]\n]+)\]\((https?:(?:[^()\s]|\([^()\s]*\))*)\)")
_BOLD_RE = re.compile(r"(?<![A-Za-z0-9*/])\*\*(?=\S)([^\n]+?)(?<=\S)\*\*(?![A-Za-z0-9*/])")
_SENTENCE_END_RE = re.compile(r"(?<=[.!?])\s+(?=[^\W\d])|(?<=[\u3002\uff01\uff1f])(?=.)")


def _plain_line(line: str) -> str:
    line = re.sub(r"^#+\s+", "", line.strip())
    line = re.sub(r"^[*-]\s+", "\u2022 ", line)
    if len(line) > 1 and line.startswith("|") and line.endswith("|"):
        cells = [cell.strip() for cell in line[1:-1].split("|")]
        if all(re.fullmatch(r":?-+:?", cell) for cell in cells):
            return ""
        values = ", ".join(cell or "-" for cell in cells[1:])
        line = ": ".join(part for part in (cells[0], values) if part)
    return line


def _split_result(text: str) -> Tuple[str, str]:
    """The sentence for the card's title, and the rest of the reply under it."""
    plain = _LINK_MARK_RE.sub(r"\1 (\2)", text)
    plain = _BOLD_RE.sub(r"\1", plain)
    plain = re.sub(r"`([^`\n]+)`", r"\1", plain).strip()
    title, _, rest = plain.partition("\n")
    title = _plain_line(title)
    lines = [line for line in map(_plain_line, rest.split("\n")) if line]
    if len(title) > MAX_TITLE_CHARS:
        first, *others = _SENTENCE_END_RE.split(title, maxsplit=1)
        if len(first) > MAX_TITLE_CHARS:
            lines.insert(0, title)
            title = first[:MAX_TITLE_CHARS].rsplit(" ", 1)[0].rstrip() + "\u2026"
        else:
            title = first
            lines[:0] = others
    return title, "\n".join(lines)
