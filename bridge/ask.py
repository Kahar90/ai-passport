"""Conversation state for Ask Passport selection questions."""

from __future__ import annotations

import re
from functools import lru_cache
from dataclasses import dataclass, field, replace
from typing import Any, Callable, List, Optional, Tuple
from urllib.parse import urlsplit

from . import sums
from .guide import GuideStep

MAX_TEXT_CHARS = 200000
MAX_IMAGE_BYTES = 3 * 1024 * 1024
IMAGE_MIMES = ("image/jpeg", "image/png")
_COUNT_WORDS = re.compile(
    r"\b(how (?:much|many)|total|sum|add up|average|costs?|price|percent|calculate|convert|"
    r"berapa|jumlah|hitung|rata-rata|biaya|harga|persen)\b|[%*/×÷+]",
    re.I,
)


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


def supported(text: Any) -> bool:
    """True for text that can be sent and typed: no NUL and no half characters."""

    if not isinstance(text, str) or "\x00" in text:
        return False
    try:
        text.encode("utf-8")
    except UnicodeEncodeError:
        return False
    return True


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
    guide: Optional[GuideStep] = None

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
        if self.guide is not None and not isinstance(self.guide, GuideStep):
            raise ValueError("ask turn guide must be a GuideStep")


@dataclass(frozen=True)
class AskResult:
    mode: str
    text: str
    sources: Tuple[AskSource, ...] = ()
    used_screen: bool = False
    background: bool = False
    guide: Optional[GuideStep] = None
    guide_frame: Optional[Tuple[int, Tuple[int, int, int, int], bytes]] = field(
        default=None, repr=False, compare=False
    )
    drawn: bool = False  # the answer is being drawn on the screen, which also says it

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
        if self.guide is not None and not isinstance(self.guide, GuideStep):
            raise ValueError("ask guide must be a GuideStep")
        if self.guide_frame is not None:
            frame = self.guide_frame
            if (
                not isinstance(frame, tuple)
                or len(frame) != 3
                or not isinstance(frame[0], int)
                or isinstance(frame[0], bool)
                or not isinstance(frame[1], tuple)
                or len(frame[1]) != 4
                or not all(
                    isinstance(value, int) and not isinstance(value, bool)
                    for value in frame[1]
                )
                or not isinstance(frame[2], bytes)
            ):
                raise ValueError("ask guide_frame is invalid")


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
    # Every selected spreadsheet row, when ``text`` is cells. ``text`` can be a sample of them.
    rows: str = field(default="", repr=False)
    # Text is selected, but more of it than one question can hold.
    too_long: bool = False

    @classmethod
    def start(cls, snapshot: Any, window: int = 0) -> "AskConversation":
        selected = getattr(snapshot, "text", None)
        text = selected if isinstance(selected, str) else ""
        editable = getattr(snapshot, "editable", None) is not False
        return cls(
            snapshot=snapshot,
            original_text=text,
            text=text,
            editable=editable,
            turns=(),
            window=window,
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

    def settled(self, result: AskResult, *, table: Any = sums._UNPARSED) -> AskResult:
        """The result with its calculations worked out. A replacement with one that
        can't be worked out is shown as an answer instead of going into the document."""
        if result.mode == "task":
            return result
        selected = self.rows or self.text
        if result.mode == "replace":
            try:
                return replace(
                    result,
                    text=sums.settle(result.text, selected, plain=True, table=table),
                )
            except ValueError:
                result = replace(result, mode="answer")
        return replace(result, text=sums.settle(result.text, selected, table=table))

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
            guide=result.guide,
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
            rows=self.rows,
            too_long=self.too_long,
        )

    def without_context(self) -> "AskConversation":
        """The same talk about nothing in particular: no selection, picture or window."""

        return replace(AskConversation.companion(0, web=self.web), turns=self.turns)

    def is_follow_up(self, snapshot: Any) -> bool:
        selected = getattr(snapshot, "text", None)
        if self.is_companion:
            # A walkthrough can start while text is selected, and that text stays selected.
            return not isinstance(selected, str) or not selected or selected == self.original_text
        if self.image is not None and not self.original_text:
            return not isinstance(selected, str) or not selected
        if not isinstance(selected, str) or not selected:
            return True
        return selected == self.original_text or selected == self.text


_POLITE = r"^(?:(?:please|now|then|ok(?:ay)?|can you|could you|i want you to|tolong|coba|bisa(?:kah)? (?:kamu )?)[, ]+)*"
_CHANGES = re.compile(
    _POLITE + r"(?:sort|filter|highlight|colou?r|format|delete|remove|hide|unhide|merge|split|insert|add|fill|clean|"
    r"de-?dupe|replace|rename|move|paste|convert|change|make|create|build|set|put|apply|update|fix|freeze|save|"
    r"export|draw|plot|chart|turn|generate|prepare|normali[sz]e|urutkan|saring|warnai|hapus|tambah(?:kan)?|isi|"
    r"bersihkan|ganti|ubah|pindahkan|buat(?:kan)?|bikin|simpan|gabung(?:kan)?|pisah(?:kan)?)\b", re.I)
_WORDS_WANTED = re.compile(
    r"\b(?:summary|overview|comparison|formula|e-?mail|message|paragraph|sentences?|bullets?|title|question|"
    r"ringkasan|perbandingan|rumus|kalimat|pesan|judul)\b", re.I)
_ON_SCREEN = re.compile(
    r"\b(?:screen|window|chart|graph|picture|image|dialog|ribbon|button|error message|layar|jendela|grafik|gambar|tombol)\b", re.I)
_FILE = (
    r"(?:(?:slide )?decks?|slides|presentations?|power ?point(?! slide\b)(?: file| deck| slides| presentation)?|pptx|spreadsheets?|workbooks?|"
    r"excel(?: file| sheet| workbook)|xlsx|word (?:file|doc|document)|docx|pdf|draw\.?io(?: file| diagram)?|(?:architecture |network |flow )?diagrams?|"
    r"presentasi|salindia|file (?:excel|word|powerpoint)|dokumen word|diagram)")
_MAKES_FILE = re.compile(
    _POLITE + r"(?:make|create|build|generate|prepare|draft|turn|convert|put|export|save|write|draw|buat(?:kan)?|bikin|jadikan|ubah|simpan|gambar(?:kan)?)\b"
    r"(?:[ ,]+[\w'-]+){0,12}?[ ,]+" + _FILE
    + r"(?![\w-])(?! (?:title|outline|notes?|headline|caption|formula|script|text|name|description|summary)s?\b)", re.I)


def makes_file(instruction: str) -> bool:
    """True when the words ask for a document of its own, such as "turn this into slides"."""

    return bool(_MAKES_FILE.search(" ".join(instruction.split())))


_TO_TEXT = re.compile(
    _POLITE + r"(?:make (?:this|it|that|these)|rewrite|rephrase|translate|shorten|summari[sz]e|explain|proofread|"
    r"fix (?:the |my )?(?:grammar|spelling|typos?)|terjemahkan|ringkas(?:kan)?|jelaskan|perbaiki|jadikan|buat (?:ini|lebih))\b", re.I)


def about_selection(instruction: str) -> bool:
    """True when the words work on the selected text, also right after a walkthrough."""

    words = " ".join(instruction.split())
    return bool(_TO_TEXT.search(words) or _COUNT_WORDS.search(words)) and not _ON_SCREEN.search(words)


_REWRITES = re.compile(
    _POLITE + r"(?:make (?:this|it|that|these)|rewrite|rephrase|reword|translate|shorten|proofread|polish|correct|"
    r"fix|change|replace|rename|terjemahkan|perbaiki|perpendek|ganti|ubah|jadikan|buat (?:ini|lebih))\b", re.I)
# What a model gets wrong when it can't think first.
_NEEDS_THOUGHT = re.compile(
    r"\b(?:sort|order|rank|count|calculate|total|sum|average|percent\w*|code|bugs?|function|script|query|formula|"
    r"json|table|columns?|rows?|dates?|numbers?|urutkan|hitung|jumlah|rumus|tabel|kolom|baris|angka|tanggal)\b", re.I)


def rewrites(instruction: str) -> bool:
    """True when the words ask for a plain change of the wording, such as "make this shorter"."""

    words = " ".join(instruction.split())
    return bool(_REWRITES.search(words)) and not _NEEDS_THOUGHT.search(words)


_CONTEXT_WORDS = re.compile(
    r"\b(?:this(?! (?:morning|afternoon|evening|week|month|year)\b)|these|here|selected|selection|highlighted|above|below|cursor|page|tab|"
    r"document|slide|spreadsheet|worksheet|cells?|columns?|rows?|screenshot|clipboard|"
    r"ini|sini|terpilih|halaman|dokumen|sel|kolom|baris|kursor)\b", re.I)
_ACTION_WORDS = re.compile(
    _POLITE + r"(?:open|launch|click|send|download|upload|close|run|search|browse|copy|"
    r"rewrite|rephrase|translate|summari[sz]e|buka|klik|kirim|unduh|jalankan|cari|salin|"
    r"terjemahkan|ringkas)\b", re.I)


def plain_voice_question(instruction: str) -> bool:
    words = " ".join(instruction.split())
    return not any(pattern.search(words) for pattern in (
        _ON_SCREEN, _CONTEXT_WORDS, _CHANGES, _ACTION_WORDS, _MAKES_FILE,
    ))


def reads_cells(instruction: str, tasks: bool) -> bool:
    """True when a question about a spreadsheet needs the values of the selected cells.

    With ``tasks``, words such as "sort these" ask for work in the sheet instead."""

    words = " ".join(instruction.split())
    if _ON_SCREEN.search(words):
        return False
    return not (tasks and _CHANGES.search(words) and not _WORDS_WANTED.search(words))


_MARKED = re.compile(
    r"`([^`\n]+)`"
    r"|(?<!\d)\*\*(?=\S)(.+?)(?<=\S)\*\*"
    r"|(?<![\w*])\*(?=[^\s*])([^*\n]+?)(?<=\S)\*(?![\w*])"
    r"|(?<!!)\[([^\]\n]+)\]\((https?://[^\s)]+)\)"
    r"|\\\((.+?)\\\)|\\\[(.+?)\\\]|\$\$(.+?)\$\$|\$(?=[^\s$])([^$\n]*[\\^_][^$\n]*?)(?<=\S)\$(?!\d)",
    re.S,
)
_HEADING = re.compile(r"#{1,6}\s+")
_FENCE = re.compile(r"^\s*(```|~~~)")
_RULE_LINE = re.compile(r"\s*(?:(?:-\s*){3,}|(?:\*\s*){3,}|(?:_\s*){3,})$")
_CHECKBOX = {"[ ] ": "\u2610 ", "[x] ": "\u2611 ", "[X] ": "\u2611 "}
_RULE_ROW = re.compile(r"^\s*\|?\s*:?-{2,}:?\s*(?:\|\s*:?-{2,}:?\s*)*\|?\s*$")


@dataclass(frozen=True)
class AnswerBlock:
    """A part of an answer: words, code to copy as it is, or a table."""

    kind: str
    text: str = ""
    rows: Tuple[Tuple[str, ...], ...] = ()

    @property
    def plain(self) -> str:
        if self.kind == "table":
            return "\n".join("\t".join(row) for row in self.rows)
        if self.kind == "code":
            return self.text
        return "".join(run for run, _bold in answer_spans(self.text))


def _cells(line: str) -> Tuple[str, ...]:
    inner = line.strip()
    inner = inner[1:] if inner.startswith("|") else inner
    inner = inner[:-1] if inner.endswith("|") and not inner.endswith("\\|") else inner
    return tuple(
        "".join(run for run, _bold in _inline_spans(cell.replace("\\|", "|").replace("<br>", " ").strip()))
        for cell in re.split(r"(?<!\\)\|", inner)
    )


def answer_blocks(text: str) -> Tuple[AnswerBlock, ...]:
    """Split a model answer into words, code and tables."""

    blocks: List[AnswerBlock] = []
    words: List[str] = []

    def flush() -> None:
        body = "\n".join(words).strip("\n")
        words.clear()
        if body.strip():
            blocks.append(AnswerBlock("text", body))

    lines = text.split("\n")
    index = 0
    while index < len(lines):
        line = lines[index]
        fence = _FENCE.match(line)
        if fence and line.count(fence.group(1)) == 1:
            end = index + 1
            while end < len(lines) and not lines[end].lstrip().startswith(fence.group(1)):
                end += 1
            code = "\n".join(lines[index + 1:end]).strip("\n")
            if code.strip():
                flush()
                blocks.append(AnswerBlock("code", code))
            index = end + 1
            continue
        if "|" in line and index + 1 < len(lines) and "|" in lines[index + 1] and _RULE_ROW.match(lines[index + 1]):
            header = _cells(line)
            rows = [header]
            index += 2
            while index < len(lines) and "|" in lines[index] and lines[index].strip():
                row = _cells(lines[index])[: len(header)]
                rows.append(row + ("",) * (len(header) - len(row)))
                index += 1
            flush()
            blocks.append(AnswerBlock("table", rows=tuple(rows)))
            continue
        words.append(line)
        index += 1
    flush()
    return tuple(blocks)


_MATH_WORDS = {
    "times": "\u00d7", "cdot": "\u00b7", "div": "\u00f7", "pm": "\u00b1", "approx": "\u2248",
    "neq": "\u2260", "ne": "\u2260", "leq": "\u2264", "le": "\u2264", "geq": "\u2265", "ge": "\u2265",
    "infty": "\u221e", "int": "\u222b", "sum": "\u2211", "prod": "\u220f", "partial": "\u2202",
    "to": "\u2192", "rightarrow": "\u2192", "Rightarrow": "\u21d2", "in": "\u2208", "degree": "\u00b0",
    "circ": "\u00b0", "cdots": "\u2026", "ldots": "\u2026", "dots": "\u2026", "quad": "  ", "left": "", "right": "",
    "alpha": "\u03b1", "beta": "\u03b2", "gamma": "\u03b3", "delta": "\u03b4", "epsilon": "\u03b5",
    "theta": "\u03b8", "lambda": "\u03bb", "mu": "\u03bc", "pi": "\u03c0", "rho": "\u03c1", "sigma": "\u03c3",
    "tau": "\u03c4", "phi": "\u03c6", "omega": "\u03c9", "Delta": "\u0394", "Sigma": "\u03a3", "Omega": "\u03a9",
}
_RAISED = str.maketrans("0123456789+-=()ni", "\u2070\u00b9\u00b2\u00b3\u2074\u2075\u2076\u2077\u2078\u2079\u207a\u207b\u207c\u207d\u207e\u207f\u2071")
_LOWERED = str.maketrans("0123456789+-=()", "\u2080\u2081\u2082\u2083\u2084\u2085\u2086\u2087\u2088\u2089\u208a\u208b\u208c\u208d\u208e")


def _plain_math(formula: str) -> str:
    """A formula as a person would type it: \\frac{1}{2} becomes 1/2."""

    def part(text: str) -> str:
        return text if re.fullmatch(r"[\w.,%\u03b1-\u03c9]+", text) else f"({text})"

    def script(table: Any, mark: str) -> Callable[[Any], str]:
        def change(match: Any) -> str:
            text = match.group(1) or match.group(2)
            small = text.translate(table)
            if all(old != new for old, new in zip(text, small)):
                return small
            return mark + (text if len(text) == 1 else f"({text})")

        return change

    text = re.sub(r"\\(?:text|mathrm|mathbf|operatorname)\{([^{}]*)\}", r"\1", formula)
    for _ in range(4):  # fractions inside fractions
        text, count = re.subn(
            r"\\[dt]?frac\{([^{}]*)\}\{([^{}]*)\}",
            lambda match: f"{part(match.group(1))}/{part(match.group(2))}",
            text,
        )
        text, roots = re.subn(r"\\sqrt\{([^{}]*)\}", lambda match: "\u221a" + part(match.group(1)), text)
        if not count and not roots:
            break
    text = re.sub(r"\\([A-Za-z]+)", lambda match: _MATH_WORDS.get(match.group(1), match.group(1)), text)
    text = re.sub(r"\\[,;:! ]", " ", text)
    text = re.sub(r"\\([%$&#_{}])", r"\1", text)
    text = re.sub(r"\^(?:\{([^{}]*)\}|(\w))", script(_RAISED, "^"), text)
    text = re.sub(r"_(?:\{([^{}]*)\}|(\w))", script(_LOWERED, "_"), text)
    return " ".join(text.split())


def _inline_spans(text: str) -> Tuple[Tuple[str, bool], ...]:
    """Drop the markers inside a line and keep which words were bold."""

    spans: List[Tuple[str, bool]] = []
    pos = 0
    for match in _MARKED.finditer(text):
        if match.start() > pos:
            spans.append((text[pos:match.start()], False))
        code, bold, italic, label, link, *formulas = match.groups()
        if code is not None:
            spans.append((code, False))
        elif bold is not None:
            spans.append(("".join(run for run, _bold in _inline_spans(bold)), True))
        elif italic is not None:
            spans.extend(_inline_spans(italic))
        elif label is not None:
            spans.append((label if label == link else f"{label} ({link})", False))
        else:
            spans.append((_plain_math(next(one for one in formulas if one is not None)), False))
        pos = match.end()
    if pos < len(text):
        spans.append((text[pos:], False))
    return tuple(spans)


@lru_cache(maxsize=32)  # while an answer comes in, all but its last part stay the same
def answer_spans(text: str) -> Tuple[Tuple[str, bool], ...]:
    """Split the words of a model answer into (text, bold) runs, dropping Markdown markers.

    Models answer with **bold**, "* " bullets, "# " headings, "> " quotes or `code` even
    when asked for plain text. The panel shows the bold runs; copy and Replace
    use the joined text so no marker reaches the user's document.
    """
    lines: List[str] = []
    for line in re.sub(r"<br\s*/?>", "\n", text).split("\n"):
        line = line.rstrip()
        if _RULE_LINE.match(line):
            line = ""
        while line.startswith(("> ", ">")) and not line[1:2].isalnum():
            line = line[1:].removeprefix(" ")
        body = line.lstrip()
        indent = line[: len(line) - len(body)]
        if body.startswith(("* ", "- ", "+ ")):
            item = body[2:].lstrip()
            box = _CHECKBOX.get(item[:4])
            line = indent + (box + item[4:] if box else "\u2022 " + body[2:])
        else:
            heading = _HEADING.match(body)
            if heading and body[heading.end():].strip():
                line = indent + "**" + body[heading.end():].strip().replace("**", "") + "**"
        if line or not lines or lines[-1]:
            lines.append(line)
    return _inline_spans("\n".join(lines))


def plain_answer(text: str) -> str:
    """The answer as a person would paste it: no markers, and tabs between table columns."""

    blocks = answer_blocks(text)
    if not blocks or (len(blocks) == 1 and blocks[0].kind == "text"):
        return "".join(run for run, _bold in answer_spans(text))
    return "\n\n".join(block.plain for block in blocks)


__all__ = [
    "AnswerBlock",
    "AskConversation",
    "AskImage",
    "AskResult",
    "AskSource",
    "AskTurn",
    "IMAGE_MIMES",
    "MAX_IMAGE_BYTES",
    "MAX_TEXT_CHARS",
    "about_selection",
    "answer_blocks",
    "answer_spans",
    "makes_file",
    "plain_answer",
    "reads_cells",
]
