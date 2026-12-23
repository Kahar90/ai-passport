"""Turn one Hermes Desktop turn into an AskResult.

Hermes may call a Passport tool while it writes its reply. The asker opens a
hands turn, sends the prompt (with an optional screen image) to the gateway,
closes the turn, and maps the recorded action to an AskResult. Standard library
plus ``bridge.ask`` and ``bridge.passport_mcp`` only.
"""

from __future__ import annotations

import json
import re
import time
from dataclasses import dataclass
from typing import Any, Callable, Iterable, Optional, Sequence, Tuple

from .ask import AskImage, AskResult
from .explain import DRAW_NOW, DRAW_TEXT, FOLLOW_HINT, read_reply, spoken_lines
from .passport_mcp import Hands, HandsError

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
                "translate, reorder, remove a part), answer with only the change, in one of two "
                "forms:\n"
                "<new_text>the whole new text</new_text>\n"
                '<changes>[{"find": "...", "replace": "...", "all": false}]</changes>\n'
                "Use changes when the text is long and most of it stays as it is. They are made "
                "at the same time, so two names can swap. find is copied exactly and is there "
                "once. all: true changes every place where find is a whole word. Passport puts "
                "the change in the user's text and shows them that, so say nothing else and call "
                "no tool. Any other question about the text gets an answer in words, without "
                "these forms."),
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


EDIT_NOW = "The user wants the selected text changed. Write only the change, at once."
EDIT_AGAIN = "Give the whole new text."
_CHANGE = re.compile(r"<(new_text|changes)>(.*)</\1>", re.DOTALL)
_OPENINGS = ("<new_text>", "<changes>")


class _Edit:
    """Takes a change to the selected text out of the reply itself.

    With a tool, Hermes asks its model three times or more, one after the other: to look
    the tool up, to call it, and to end the answer. In the reply, one time is enough.
    """

    def __init__(self, hands: Hands, on_chunk) -> None:
        self._hands, self._on_chunk = hands, on_chunk
        self._held: Optional[str] = ""  # None once the reply is known to be words

    def chunk(self, delta: str) -> None:
        """Words go to the panel as they come. A change does not."""
        if self._held is not None:
            self._held += delta
            start = self._held.lstrip()
            if any(start.startswith(tag) or tag.startswith(start) for tag in _OPENINGS):
                return
            delta, self._held = self._held, None
        if self._on_chunk is not None:
            self._on_chunk(delta)

    def then(self, reply: str) -> str:
        """Record the change. Returns what to ask Hermes when it can't be made."""
        found = _CHANGE.search(reply)
        if found is None:
            if not reply.lstrip().startswith(_OPENINGS):
                return ""
            problem = "The change was cut off"
        else:
            try:
                self._record(*found.groups())
                return ""
            except (HandsError, ValueError) as exc:
                problem = str(exc) if isinstance(exc, HandsError) else "changes was not valid JSON"
        self._held = ""
        return (
            f"{problem}. Write the whole new text as <new_text>...</new_text>. If the user's "
            "request can't be done, say why in words instead."
        )

    def _record(self, form: str, body: str) -> None:
        if form == "changes":
            self._hands.change(json.loads(body))
            return
        for end in ("\r\n", "\n"):
            body = body.removeprefix(end).removesuffix(end)
        self._hands.record("replace", body)

    def settle(self, reply: str) -> str:
        """Record the change of a second reply. One that can't be made either becomes words."""
        if not self.then(reply) and not _CHANGE.search(reply):
            return reply
        return re.sub(r"</?(?:new_text|changes)>", "", reply).strip() or reply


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
        rewrite: bool = False,
    ) -> AskResult:
        """``drawing_guide`` lets Hermes answer with a drawing. ``drawing_up`` says
        that its last one is still on the screen, and ``draw`` that the user asks
        for one. ``redraw`` asks for a closed one again. ``selected`` is the text
        that Hermes may change. ``rewrite`` says that the user asks for just that, and
        that it needs no thinking."""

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
        edit = _Edit(self._hands, on_chunk) if "replace" in allowed else None
        if edit is not None:
            on_chunk = edit.chunk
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
        if edit is not None:
            if rewrite and not extra.get("hidden"):
                extra["hidden"] = EDIT_NOW
            draws = extra.get("then")

            def then(reply: str) -> Any:
                problem = edit.then(reply)
                return (EDIT_AGAIN, problem) if problem else draws(reply) if draws else ""

            extra["then"] = then
        try:
            reply = self._gateway.ask(
                target,
                prompt,
                on_chunk=on_chunk,
                on_state=on_state,
                images=images,
                new_chat=new_chat,
                enough=self._hands.acts_now,
                **extra,
            )
            if edit is not None and not self._hands.acts_now():
                reply = edit.settle(reply)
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
