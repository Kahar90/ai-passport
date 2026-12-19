"""Conversation state for Ask Passport selection questions."""

from __future__ import annotations

import base64
import re
from dataclasses import dataclass
from typing import Any, Dict, List, Optional, Tuple
from urllib.parse import urlsplit

MAX_ASK_HISTORY = 12
MAX_TEXT_CHARS = 200000
MAX_IMAGE_BYTES = 3 * 1024 * 1024
MAX_ASK_SOURCES = 5
IMAGE_MIMES = ("image/jpeg", "image/png")


def _valid_source_url(url: Any) -> bool:
    if not isinstance(url, str) or not url or url != url.strip():
        return False
    if any(ch.isspace() or ord(ch) < 32 for ch in url):
        return False
    try:
        parts = urlsplit(url)
    except ValueError:
        return False
    return parts.scheme in ("http", "https") and bool(parts.netloc)


@dataclass(frozen=True)
class AskImage:
    mime: str
    data: bytes

    def __post_init__(self) -> None:
        if self.mime not in IMAGE_MIMES:
            raise ValueError("ask image mime must be image/jpeg or image/png")
        if not isinstance(self.data, bytes) or not self.data:
            raise ValueError("ask image data must be non-empty bytes")
        if len(self.data) > MAX_IMAGE_BYTES:
            raise ValueError("ask image is too large")


@dataclass(frozen=True)
class AskSource:
    title: str
    url: str

    def __post_init__(self) -> None:
        if not isinstance(self.title, str) or not self.title.strip():
            raise ValueError("ask source title must be non-empty")
        if not _valid_source_url(self.url):
            raise ValueError("ask source url must be http or https")


@dataclass(frozen=True)
class AskTurn:
    question: str
    answer: str
    mode: str = "answer"
    typed: bool = False
    sources: Tuple[AskSource, ...] = ()
    used_screen: bool = False

    def __post_init__(self) -> None:
        if self.mode not in ("replace", "answer"):
            raise ValueError("ask turn mode must be replace or answer")
        if not isinstance(self.typed, bool):
            raise ValueError("ask turn typed must be a bool")
        if not isinstance(self.sources, tuple) or not all(
            isinstance(source, AskSource) for source in self.sources
        ):
            raise ValueError("ask turn sources must be AskSource values")
        if not isinstance(self.used_screen, bool):
            raise ValueError("ask turn used_screen must be a bool")


@dataclass(frozen=True)
class AskResult:
    mode: str
    text: str
    sources: Tuple[AskSource, ...] = ()
    used_screen: bool = False
    background: bool = False

    def __post_init__(self) -> None:
        if self.mode not in ("replace", "answer", "task"):
            raise ValueError("ask mode must be replace, answer or task")
        if not isinstance(self.text, str):
            raise ValueError("ask text must be a string")
        if self.mode == "task" and not self.text.strip():
            raise ValueError("ask task text must be non-empty")
        if not isinstance(self.sources, tuple) or not all(
            isinstance(source, AskSource) for source in self.sources
        ):
            raise ValueError("ask sources must be AskSource values")
        if self.mode == "task" and self.sources:
            raise ValueError("ask task results cannot have sources")
        if not isinstance(self.used_screen, bool):
            raise ValueError("ask used_screen must be a bool")
        if not isinstance(self.background, bool):
            raise ValueError("ask background must be a bool")


@dataclass(frozen=True)
class AskConversation:
    snapshot: Any
    original_text: str
    text: str
    editable: bool
    turns: Tuple[AskTurn, ...]
    image: Optional[AskImage] = None
    web: bool = True
    window: int = 0

    @classmethod
    def start(cls, snapshot: Any) -> "AskConversation":
        selected = getattr(snapshot, "text", None)
        text = selected if isinstance(selected, str) else ""
        editable = getattr(snapshot, "editable", None) is not False
        return cls(
            snapshot=snapshot,
            original_text=text,
            text=text,
            editable=editable,
            turns=(),
        )

    @classmethod
    def from_image(
        cls, image: AskImage, web: bool = True
    ) -> "AskConversation":
        if not isinstance(image, AskImage):
            raise ValueError("ask image must be an AskImage")
        if not isinstance(web, bool):
            raise ValueError("ask web must be a bool")
        return cls(
            snapshot=None,
            original_text="",
            text="",
            editable=False,
            turns=(),
            image=image,
            web=web,
        )

    def request(
        self,
        instruction: str,
        screen: Optional[AskImage] = None,
        task: bool = False,
    ) -> Dict[str, Any]:
        history: List[Dict[str, str]] = [
            {"question": turn.question, "answer": turn.answer}
            for turn in self.turns[-MAX_ASK_HISTORY:]
        ]
        payload: Dict[str, Any] = {
            "text": self.text,
            "instruction": instruction,
            "editable": self.editable,
            "history": history,
            "web": self.web,
        }
        if self.image is not None:
            payload["image"] = {
                "mime": self.image.mime,
                "data": base64.b64encode(self.image.data).decode("ascii"),
            }
        elif self.is_companion and isinstance(screen, AskImage):
            payload["screen"] = {
                "mime": screen.mime,
                "data": base64.b64encode(screen.data).decode("ascii"),
            }
        if task and self.is_companion:
            payload["task"] = True
        return payload

    @classmethod
    def companion(cls, window: int, web: bool = True) -> "AskConversation":
        if not isinstance(window, int) or isinstance(window, bool) or window < 0:
            raise ValueError("companion window must be a non-negative int")
        if not isinstance(web, bool):
            raise ValueError("ask web must be a bool")
        return cls(
            snapshot=None,
            original_text="",
            text="",
            editable=False,
            turns=(),
            web=web,
            window=window,
        )

    @property
    def is_companion(self) -> bool:
        return self.text == "" and self.image is None and self.snapshot is None

    def after(
        self, instruction: str, result: AskResult, typed: bool = False
    ) -> "AskConversation":
        if result.mode == "replace":
            new_text = result.text
            prefix = "Replaced the selection with: "
            room = max(0, MAX_TEXT_CHARS - len(prefix))
            answer = prefix + new_text[:room]
        else:
            new_text = self.text
            answer = result.text
        turn = AskTurn(
            question=instruction,
            answer=answer,
            mode=result.mode,
            typed=bool(typed),
            sources=result.sources,
            used_screen=result.used_screen,
        )
        return AskConversation(
            snapshot=self.snapshot,
            original_text=self.original_text,
            text=new_text,
            editable=self.editable,
            turns=self.turns + (turn,),
            image=self.image,
            web=self.web,
            window=self.window,
        )

    def is_follow_up(self, snapshot: Any) -> bool:
        selected = getattr(snapshot, "text", None)
        if self.is_companion:
            return not isinstance(selected, str) or not selected
        if self.image is not None:
            return not isinstance(selected, str) or not selected
        if not isinstance(selected, str) or not selected:
            return True
        return selected == self.original_text or selected == self.text


_BOLD = re.compile(r"\*\*(?=\S)(.+?)(?<=\S)\*\*", re.S)
_HEADING = re.compile(r"#{1,6}\s+")


def answer_spans(text: str) -> Tuple[Tuple[str, bool], ...]:
    """Split a model answer into (text, bold) runs, dropping Markdown markers.

    DeepSeek sometimes answers with **bold**, "* " bullets or "# " headings even
    when asked for plain text. The panel shows the bold runs; copy and Replace
    use the joined text so no marker reaches the user's document.
    """
    lines = []
    for line in text.split("\n"):
        body = line.lstrip()
        indent = line[: len(line) - len(body)]
        if body.startswith(("* ", "- ")):
            line = indent + "\u2022 " + body[2:]
        else:
            heading = _HEADING.match(body)
            if heading and body[heading.end():].strip():
                line = indent + "**" + body[heading.end():].strip() + "**"
        lines.append(line)
    joined = "\n".join(lines)
    spans: List[Tuple[str, bool]] = []
    pos = 0
    for match in _BOLD.finditer(joined):
        if match.start() > pos:
            spans.append((joined[pos:match.start()], False))
        spans.append((match.group(1), True))
        pos = match.end()
    if pos < len(joined):
        spans.append((joined[pos:], False))
    return tuple(spans)


def plain_answer(text: str) -> str:
    return "".join(run for run, _bold in answer_spans(text))


__all__ = [
    "AskConversation",
    "AskImage",
    "AskResult",
    "AskSource",
    "AskTurn",
    "IMAGE_MIMES",
    "MAX_ASK_HISTORY",
    "MAX_ASK_SOURCES",
    "MAX_IMAGE_BYTES",
    "MAX_TEXT_CHARS",
    "answer_spans",
    "plain_answer",
]
