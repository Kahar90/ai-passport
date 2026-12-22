"""Turn one Hermes Desktop turn into an AskResult.

Hermes may call a Passport tool while it writes its reply. The asker opens a
hands turn, sends the prompt (with an optional screen image) to the gateway,
closes the turn, and maps the recorded action to an AskResult. Standard library
plus ``bridge.ask`` and ``bridge.passport_mcp`` only.
"""

from __future__ import annotations

import time
from dataclasses import dataclass
from typing import Callable, Iterable, Optional, Sequence, Tuple

from .ask import AskImage, AskResult
from .explain import DRAW_NOW, DRAW_TEXT, FOLLOW_HINT, read_reply, spoken_lines
from .passport_mcp import Hands

# Numeric reason codes for the ``hermes_unavailable`` status event.
REASON_NOT_INSTALLED = 1
REASON_NOT_REACHABLE = 2
REASON_REJECTED = 3
REASON_OTHER = 4
REASON_BUSY = 5
REASON_LOST = 6

_FAILURE_TEXT = {
    REASON_NOT_INSTALLED: "Hermes is offline. Install Hermes Desktop, then try again.",
    REASON_NOT_REACHABLE: "Hermes is offline. Start Hermes Desktop, then try again.",
    REASON_REJECTED: "Hermes couldn't answer. Check its model setup in Hermes Desktop.",
    REASON_BUSY: "Hermes is still busy in this chat. Try again in a moment.",
    REASON_LOST: "Hermes stopped before it finished the answer. Try again.",
}


def failure_text(code: int) -> str:
    """What to tell the user about one ``hermes_unavailable`` reason code."""

    return _FAILURE_TEXT.get(code, "Hermes couldn't finish the answer. Try again.")


def is_offline(code: int) -> bool:
    return code in (REASON_NOT_INSTALLED, REASON_NOT_REACHABLE)


_NOT_REACHABLE_WORDS = (
    "no target",
    "gateway unavailable",
    "not ready",
    "closed",
    "disconnected",
    "timeout",
)


def reason_code(exc: BaseException) -> int:
    """Map a gateway failure to one of the numeric reason codes."""

    try:
        from .hermes_gateway import GatewayRejected
    except Exception:
        GatewayRejected = None  # type: ignore[assignment]
    if GatewayRejected is not None:
        try:
            if isinstance(exc, GatewayRejected):
                return REASON_REJECTED
        except TypeError:
            pass
    message = str(exc).strip().lower()
    if message in ("session busy", "gateway busy"):
        return REASON_BUSY
    if message == "connection lost":
        return REASON_LOST
    if any(word in message for word in _NOT_REACHABLE_WORDS):
        return REASON_NOT_REACHABLE
    return REASON_OTHER


def compose_prompt(
    instruction: str,
    *,
    selected: str = "",
    rows: str = "",
    where: str = "",
    known: str = "",
    editable: bool = False,
    screen: bool = False,
) -> str:
    """The instruction plus the context lines that apply, in a fixed order."""

    blocks = []
    if selected:
        blocks.append("Selected text:\n" + selected)
    if rows:
        header = "Selected cells in " + where + ":" if where else "Selected cells:"
        blocks.append(header + "\n" + rows)
    if editable and selected:
        blocks.append("Passport can replace the selected text for the user.")
    if screen:
        blocks.append("A picture of the window the user is looking at is attached.")
    if known:
        blocks.append("Checked numbers:\n" + known)
    body = instruction.strip()
    if not blocks:
        return body
    return body + "\n\n" + "\n".join(blocks)


# Hermes has its own terminal and computer tools, but their approval prompts
# never reach the user from a ▼ request. These lines send that work to
# Passport, which shows its own consent and progress.
_ACTION_HINTS = (
    ("replace", "When the user asks to change the selected text (fix, rewrite, shorten, "
                "translate, reorder, remove a part), call Passport's replace_selection tool "
                "and do not write the new text in the answer. Its arguments are {text: the whole "
                "new text}, or when most of the text stays as it is {changes: [{find, replace, "
                "all}]}. The changes are made at the same time, so two names can swap. all: true "
                "changes every place where find is a whole word. Without it find must be there "
                "once. Any other question about the text gets an answer in words."),
    ("task", "To do something on this computer, call Passport's do_on_computer tool "
             "instead of using your own terminal or computer tools."),
    ("walkthrough", "To show the user how to do something on their screen, call "
                    "Passport's show_me_how tool."),
)


# Without this, "plan a train trip" had Hermes look up fares for over eight minutes.
WAITING_NOTE = (
    "The user asked this in Passport, a small panel over their work, and waits for "
    "the answer. Look things up when that helps, but only for about a minute (five "
    "look-ups at most). Then answer with what you have. If something that matters "
    "could not be checked, say what in a few words. Otherwise say nothing about "
    "checking. Take longer only when the user asks for deep research.\n"
    "Give the answer once. The panel has a Copy button, so add no second copy to "
    "paste. Write a table as a Markdown table. When the user asks for new code or "
    "a new text, write it in the answer. Make files only when the user asks for a file."
)


def _notes(allowed: frozenset) -> str:
    """What Hermes should know with every question. The chat does not show it."""
    return "\n".join([WAITING_NOTE, *(text for kind, text in _ACTION_HINTS if kind in allowed)])


# A panel that is opened again starts a new chat, but "draw a chart of that" is
# still about the text edited a minute ago.
RECAP_SECONDS = 600.0
_RECAP_CHARS = 2500


def _short(text: str) -> str:
    text = text.strip()
    return text if len(text) <= _RECAP_CHARS else text[:_RECAP_CHARS] + " [...]"


@dataclass
class _Before:
    """What a new chat should know about the one before it."""

    when: float = float("-inf")
    asked: str = ""
    answered: str = ""
    stopped: str = ""  # asked after that, and then stopped or failed
    program: str = ""  # of the last drawing


def _recap(before: _Before, drawing: bool) -> str:
    parts = []
    if before.asked:
        parts.append(
            "A moment ago, in another chat, the user asked you the request below. Use it only if "
            "this question refers to it. Otherwise ignore it and do not mention it.\n"
            "<earlier_request>\n" + _short(before.asked) + "\n</earlier_request>\n"
            "<earlier_answer>\n" + (_short(before.answered) or "(no answer)")
            + "\n</earlier_answer>"
        )
    if before.stopped:
        parts.append(
            "The user then asked the request below and stopped it. Do not carry it out, "
            "unless this question asks for it again.\n"
            "<stopped_request>\n" + _short(before.stopped) + "\n</stopped_request>"
        )
    if drawing:
        parts.append(
            "This program made the last drawing. It is closed now, and the user wants it "
            "back. Write the whole program again with the changes they ask for, and without "
            "keep(). You need no tools for that.\n"
            "<last_drawing>\n" + before.program + "\n</last_drawing>"
        )
    return "\n\n".join(parts)


class _Board:
    """Gets a drawing written at once, by rules that the model follows.

    A model that thinks plans every line, and the user looks at an empty screen
    for one to four minutes. Thinking can only be off for a whole prompt, and
    Hermes tells the model not to follow what a tool returns. So the rules go
    with a prompt: with the question when it asks for a drawing, else with a
    second one after Hermes has called the tool.
    """

    def __init__(self, guide: Callable[[], str], on_chunk) -> None:
        self._guide, self._on_chunk = guide, on_chunk
        self._rules = ""  # for the second prompt
        self._given = False
        self._held = ""

    def rules(self) -> str:
        """The rules to send with the question. Empty when nothing can be drawn."""
        try:
            rules = self._guide()
        except Exception:
            return ""
        self._given = True
        return rules + "\n\n" + DRAW_NOW

    def tool(self) -> str:
        """What Hermes gets when it calls the tool."""
        if self._given:
            return "Draw now"
        self._rules = self._guide() + "\n\n" + DRAW_NOW
        self._given = True
        return "Now say only: OK"

    def chunk(self, delta: str) -> None:
        if self._rules:
            self._held += delta
            if "```" not in self._held:
                return
            self._rules, delta = "", self._held  # it draws right away after all
        if self._on_chunk is not None:
            self._on_chunk(delta)

    def then(self, reply: str) -> str:
        rules, self._rules = self._rules, ""
        return "" if "```" in reply else rules


class HermesAsker:
    """Send one request to Hermes and map its tool call to an AskResult."""

    def __init__(self, gateway, hands: Hands) -> None:
        self._gateway = gateway
        self._hands = hands
        self.last_walkthrough: Optional[str] = None
        self._before = _Before()

    def uses(self, gateway, hands: Hands) -> bool:
        return self._gateway is gateway and self._hands is hands

    def ask(
        self,
        target: str,
        prompt: str,
        *,
        images: Sequence[AskImage] = (),
        allowed: Iterable[str] = (),
        on_chunk=None,
        on_state=None,
        new_chat: bool = False,
        drawing_guide: Optional[Callable[[], str]] = None,
        drawing_up: bool = False,
        selected: str = "",
        draw: bool = False,
        redraw: bool = False,
    ) -> AskResult:
        """``drawing_guide`` lets Hermes answer with a drawing. ``drawing_up`` says
        that its last one is still on the screen, and ``draw`` that the user asks
        for one. ``redraw`` asks for a closed one again. ``selected`` is the text
        that Hermes may change."""

        self.last_walkthrough = None
        allowed = frozenset(allowed)
        extra = {"note": _notes(allowed)}
        before = self._before
        if new_chat and time.monotonic() - before.when < RECAP_SECONDS:
            redraw = redraw and drawing_guide is not None and bool(before.program)
            draw = draw or redraw
            extra["note"] += "\n\n" + _recap(before, redraw)
        before.when, before.stopped = time.monotonic(), prompt
        self._before = before
        if drawing_guide is None:
            token = self._hands.open_turn(allowed, selection=selected)
        else:
            board = _Board(drawing_guide, on_chunk)
            on_chunk = board.chunk
            hidden = board.rules() if draw else ""
            if drawing_up and not hidden:
                extra["note"] += "\n\n" + FOLLOW_HINT
            extra |= {"hidden": hidden, "then": board.then, "then_text": DRAW_TEXT}
            token = self._hands.open_turn(allowed | {"drawing"}, board.tool, selected)
        try:
            reply = self._gateway.ask(
                target,
                prompt,
                on_chunk=on_chunk,
                on_state=on_state,
                images=images,
                new_chat=new_chat,
                **extra,
            )
        finally:
            action = self._hands.close_turn(token)

        said = read_reply(reply, True)
        self._before = _Before(
            time.monotonic(), prompt,
            action.text if action is not None and action.kind == "replace"
            else " ".join(filter(None, [said.words, *spoken_lines(said.program)])),
            program=said.program or before.program,
        )
        used_screen = bool(images)
        if action is None:
            return AskResult("answer", reply, used_screen=used_screen)
        if action.kind == "replace":
            return AskResult("replace", action.text, used_screen=used_screen)
        if action.kind == "task":
            return AskResult(
                "task", action.text, background=action.background, used_screen=used_screen
            )
        if action.kind == "walkthrough":
            self.last_walkthrough = action.text
            return AskResult("answer", reply, used_screen=used_screen)
        return AskResult("answer", reply, used_screen=used_screen)


__all__ = [
    "HermesAsker",
    "compose_prompt",
    "failure_text",
    "is_offline",
    "reason_code",
]
