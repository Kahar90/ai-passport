"""Turn one Hermes Desktop turn into an AskResult.

Hermes may call a Passport tool while it writes its reply. The asker opens a
hands turn, sends the prompt (with an optional screen image) to the gateway,
closes the turn, and maps the recorded action to an AskResult. Standard library
plus ``bridge.ask`` and ``bridge.passport_mcp`` only.
"""

from __future__ import annotations

from typing import Callable, Iterable, Optional, Sequence

from .ask import AskImage, AskResult
from .explain import DRAW_HINT, FOLLOW_HINT, wants_drawing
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
    ("task", "To do something on this computer, call Passport's do_on_computer tool "
             "instead of using your own terminal or computer tools."),
    ("walkthrough", "To show the user how to do something on their screen, call "
                    "Passport's show_me_how tool."),
)


def _with_hints(prompt: str, allowed: frozenset) -> str:
    hints = [text for kind, text in _ACTION_HINTS if kind in allowed]
    if not hints:
        return prompt
    return prompt + "\n\n" + "\n".join(hints)


class HermesAsker:
    """Send one request to Hermes and map its tool call to an AskResult."""

    def __init__(self, gateway, hands: Hands) -> None:
        self._gateway = gateway
        self._hands = hands
        self.last_walkthrough: Optional[str] = None

    def _start_drawing(self, drawing_guide: Callable[[], str]) -> str:
        """The rules of the drawing. Hermes writes it right away: a model that plans
        every line first leaves the user in front of an empty screen for a minute."""
        guide = drawing_guide()
        stop = getattr(self._gateway, "stop_thinking", None)
        if callable(stop):
            stop()
        return guide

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
    ) -> AskResult:
        """``drawing_guide`` lets Hermes answer with a drawing. ``drawing_up`` says
        that its last one is still on the screen."""

        self.last_walkthrough = None
        allowed = frozenset(allowed)
        if drawing_guide is not None:
            allowed |= {"drawing"}
            # Other questions stay as they were asked: they are read again in Hermes,
            # and the tool itself says when a drawing helps.
            hint = FOLLOW_HINT if drawing_up else DRAW_HINT if wants_drawing(prompt) else ""
            prompt = "\n\n".join(part for part in (prompt, hint) if part)
        if drawing_guide is not None:
            token = self._hands.open_turn(allowed, lambda: self._start_drawing(drawing_guide))
        else:
            token = self._hands.open_turn(allowed)
        try:
            reply = self._gateway.ask(
                target,
                _with_hints(prompt, allowed),
                on_chunk=on_chunk,
                on_state=on_state,
                images=images,
                new_chat=new_chat,
            )
        finally:
            action = self._hands.close_turn(token)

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
