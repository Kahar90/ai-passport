"""What a press on the keyboard means. Pure: keys and time go in, actions come out.

The dictation key works like a walkie-talkie. Hold it and talk, let go and the
words are typed. Two quick taps keep listening until the next tap. The request
keys, Ctrl+Alt+Space, open the box on a tap and listen while they are held.

The dictation key is also a normal modifier key, so every way of using it as one
must leave no trace: another key or a mouse button drops the recording.
"""

from __future__ import annotations

from enum import Enum

# Importing typing takes longer than all of this module, and the keys wait for it at every start.
TYPE_CHECKING = False
if TYPE_CHECKING:
    from typing import Protocol
else:
    Protocol = object

ESCAPE = 0x1B
SPACE = 0x20

# A key held shorter than this may still be the start of a shortcut. The microphone takes
# about as long to open, so a shorter time would not show the recording any sooner.
HOLD_SECONDS = 0.12
TAP_SECONDS = 0.30
DOUBLE_TAP_SECONDS = 0.35
# Another key this soon after the start means a shortcut, whatever was heard.
SHORTCUT_SECONDS = 2.0
REQUEST_TAP_SECONDS = 0.25
# The microphone needs a moment, and a tap that only opens the box shouldn't use it.
REQUEST_ARM_SECONDS = 0.12
# Just under what one recording can hold (bridge.audio.MAX_PCM_SECONDS).
MAX_SECONDS = 295.0


class Actions(Protocol):
    """Every method returns at once. Work goes on elsewhere."""

    def arm(self) -> None: "Open the microphone and keep the last moment of sound."

    def disarm(self) -> None: "Close it again; nothing was said to Passport."

    def dictate(self) -> None: "Start a dictation, with the sound since arm()."

    def look(self) -> None: "Remember what is in front of the user."

    def open_box(self) -> None: "The request keys were tapped."

    def speak(self) -> None: "Start a spoken request, with the sound since arm()."

    def finish(self) -> None: "Let go: use what was said."

    def cancel(self) -> None: "Drop what was said."

    def heard(self) -> bool: "Whether somebody spoke since the recording started."


class State(Enum):
    IDLE = "idle"
    ARMED = "armed"  # dictation key down, not sure yet
    HOLDING = "holding"  # recording for as long as the key is down
    TAPPED = "tapped"  # tapped once, a second tap may follow
    DOUBLE = "double"  # recording, second press still down
    LOCKED = "locked"  # recording hands-free
    ENDING = "ending"  # the tap that ends it is down
    IGNORED = "ignored"  # used in a shortcut: wait until it is up
    ASK_ARMED = "ask_armed"  # request keys down, not sure yet
    ASKING = "asking"  # recording a request


RECORDING = frozenset({State.HOLDING, State.DOUBLE, State.LOCKED, State.ENDING, State.ASKING})


class Gestures:
    def __init__(self, actions: Actions) -> None:
        self._do = actions
        self.state = State.IDLE
        self._since = 0.0  # when the current state's key went down or up
        self._started = 0.0  # when the recording started
        self._armed = False

    @property
    def active(self) -> bool:
        """True while time matters, so tick() must be called."""
        return self.state not in (State.IDLE, State.IGNORED)

    @property
    def recording(self) -> bool:
        return self.state in RECORDING

    # -- the dictation key ------------------------------------------------------

    def key_down(self, now: float, alone: bool = True) -> None:
        """``alone`` is false when another key or a mouse button is down already."""
        state = self.state
        if state is State.IDLE:
            if not alone:
                self.state = State.IGNORED
                return
            self._to(State.ARMED, now)
            self._arm()
        elif state is State.TAPPED:
            self._to(State.DOUBLE, now)
            self._started = now
            self._armed = False
            self._do.dictate()
        elif state is State.LOCKED:
            self._to(State.ENDING, now)

    def key_up(self, now: float) -> None:
        state, held = self.state, now - self._since
        if state is State.ARMED:
            self._to(State.TAPPED, now)
        elif state is State.HOLDING:
            # Only a press near the limit is a tap here: the first of two, and not talk.
            if held < TAP_SECONDS and not self._do.heard():
                self._do.cancel()
                self._to(State.TAPPED, now)
                self._arm()
            else:
                self._end(self._do.finish)
        elif state is State.DOUBLE:
            if held < TAP_SECONDS:
                self._to(State.LOCKED, now)
            else:
                self._end(self._do.finish)
        elif state is State.ENDING:
            self._end(self._do.finish)
        elif state is State.IGNORED:
            self.state = State.IDLE

    # -- the request keys -------------------------------------------------------

    def ask_down(self, now: float) -> None:
        if self.recording or self.state is State.ASK_ARMED:
            return
        self._disarm()
        self._to(State.ASK_ARMED, now)
        self._do.look()

    def ask_up(self, now: float) -> None:
        if self.state is State.ASK_ARMED:
            self._disarm()
            self.state = State.IDLE
            self._do.open_box()
        elif self.state is State.ASKING:
            self._end(self._do.finish)

    # -- everything else --------------------------------------------------------

    def other_key(self, now: float) -> None:
        """Another key or a mouse button went down."""
        state = self.state
        if state in (State.ARMED, State.TAPPED):
            self._disarm()
            self.state = State.IGNORED if state is State.ARMED else State.IDLE
        elif state in (State.HOLDING, State.DOUBLE):
            if now - self._started < SHORTCUT_SECONDS or not self._do.heard():
                self._do.cancel()
                self.state = State.IGNORED
        elif state is State.ENDING:
            self._to(State.LOCKED, now)  # Ctrl and a letter, not the last tap

    def escape(self, now: float) -> None:
        if self.recording:
            key_is_down = self.state in (State.HOLDING, State.DOUBLE, State.ENDING)
            self._do.cancel()
            self.state = State.IGNORED if key_is_down else State.IDLE
        elif self.state is State.ASK_ARMED:
            self.reset()
        else:
            self.other_key(now)

    def away(self) -> None:
        """The PC was locked, or the keyboard belongs to somebody else for a while.

        A dictation keeps its words. Half a request is dropped, because it would be acted on.
        """
        if self.recording and self.state is not State.ASKING:
            self._end(self._do.finish)
        else:
            self.reset()

    def reset(self) -> None:
        if self.recording:
            self._do.cancel()
        self._disarm()
        self.state = State.IDLE

    def tick(self, now: float) -> None:
        state, held = self.state, now - self._since
        if state is State.ARMED and held >= HOLD_SECONDS:
            self.state = State.HOLDING  # _since stays at the press
            self._started = now
            self._armed = False
            self._do.dictate()
        elif state is State.TAPPED and held >= DOUBLE_TAP_SECONDS:
            self._disarm()
            self.state = State.IDLE
        elif state is State.ASK_ARMED:
            if held >= REQUEST_ARM_SECONDS:
                self._arm()
            if held >= REQUEST_TAP_SECONDS:
                self.state = State.ASKING
                self._started = now
                self._armed = False
                self._do.speak()
        elif self.recording and now - self._started >= MAX_SECONDS:
            self._end(self._do.finish)
            if state in (State.HOLDING, State.DOUBLE, State.ENDING):
                self.state = State.IGNORED

    # -- parts ------------------------------------------------------------------

    def _to(self, state: State, now: float) -> None:
        self.state, self._since = state, now

    def _arm(self) -> None:
        if not self._armed:
            self._armed = True
            self._do.arm()

    def _disarm(self) -> None:
        if self._armed:
            self._armed = False
            self._do.disarm()

    def _end(self, how) -> None:
        self.state = State.IDLE
        how()


__all__ = ["Actions", "ESCAPE", "Gestures", "RECORDING", "SPACE", "State"]
