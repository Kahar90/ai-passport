"""Setup flow: a pure state machine and the controller that runs its slow work.

The Passport shows its code only after Windows starts pairing. So the flow finds the Passport,
starts pairing at once, and asks for the code when Windows asks for it.
"""

from __future__ import annotations

import asyncio
import inspect
import threading
from dataclasses import dataclass, replace
from enum import Enum
from typing import Any, Callable, Optional, Tuple, Union

from . import config, direct, engine, pairing
from .config import Config, clean_name
from .pairing import PairOutcome, clean_pin

MINUTES_URL = "https://github.com/Kahar90/ai-passport/releases/latest"


class Step(str, Enum):
    NAME = "name"
    MINUTES = "minutes"
    FIND = "find"
    LINK = "link"
    CODE = "code"
    FINISH = "finish"
    DONE = "done"
    FAILED = "failed"


PAIRING_STEPS = (Step.LINK, Step.CODE, Step.FINISH)


@dataclass(frozen=True)
class SetupState:
    step: Step = Step.NAME
    name: str = ""
    minutes_missing: bool = False
    model_missing: bool = False
    address: str = ""
    error: str = ""


@dataclass(frozen=True)
class SubmitName:
    name: str


@dataclass(frozen=True)
class MinutesChecked:
    found: bool
    has_model: bool = True


@dataclass(frozen=True)
class CheckMinutesAgain:
    pass


@dataclass(frozen=True)
class ScanFinished:
    address: str = ""
    error: str = ""


@dataclass(frozen=True)
class CodeRequested:
    pass


@dataclass(frozen=True)
class SubmitCode:
    code: str


@dataclass(frozen=True)
class PairFinished:
    outcome: PairOutcome


@dataclass(frozen=True)
class TryAgain:
    pass


@dataclass(frozen=True)
class UseKeyboard:
    """There is no Passport: this PC's keyboard and microphone do everything."""


Event = Union[
    SubmitName,
    MinutesChecked,
    CheckMinutesAgain,
    ScanFinished,
    CodeRequested,
    SubmitCode,
    PairFinished,
    TryAgain,
    UseKeyboard,
]

FAILURES = {
    PairOutcome.ALREADY_PAIRED: (
        "Windows still remembers an old pairing. Open Windows Settings, then Bluetooth "
        "& devices, remove Passport Minutes and try again."
    ),
    PairOutcome.REJECTED: "The code did not match, or it ran out of time.",
    PairOutcome.TIMED_OUT: "The code ran out of time.",
    PairOutcome.CANCELLED: "Pairing was cancelled.",
    PairOutcome.FAILED: "The Passport did not finish pairing.",
}


def transition(state: SetupState, event: Event) -> SetupState:
    """Return the next state. An event that does not fit the step changes nothing."""

    step = state.step
    if isinstance(event, SubmitName) and step is Step.NAME:
        name = clean_name(event.name)
        if not name:
            return replace(state, error="Enter a name for this computer.")
        return replace(state, step=Step.MINUTES, name=name, minutes_missing=False, error="")
    if isinstance(event, MinutesChecked) and step is Step.MINUTES:
        if not event.found:
            return replace(state, minutes_missing=True, model_missing=False)
        if not event.has_model:
            return replace(state, minutes_missing=False, model_missing=True)
        return replace(state, step=Step.FIND, minutes_missing=False, model_missing=False, error="")
    if isinstance(event, CheckMinutesAgain) and step is Step.MINUTES:
        return replace(state, minutes_missing=False)
    if isinstance(event, ScanFinished) and step is Step.FIND:
        if event.address:
            return replace(state, step=Step.LINK, address=event.address, error="")
        return replace(state, error=event.error)
    if isinstance(event, CodeRequested) and step is Step.LINK:
        return replace(state, step=Step.CODE, error="")
    if isinstance(event, SubmitCode) and step is Step.CODE:
        if clean_pin(event.code) is None:
            return replace(state, error="Enter all 6 digits.")
        return replace(state, step=Step.FINISH, error="")
    if isinstance(event, PairFinished) and step in PAIRING_STEPS:
        if event.outcome is PairOutcome.PAIRED:
            return replace(state, step=Step.DONE, error="")
        return replace(state, step=Step.FAILED, error=FAILURES[event.outcome])
    if isinstance(event, UseKeyboard) and step is Step.FIND:
        return replace(state, step=Step.DONE, address="", error="")
    if isinstance(event, TryAgain) and step is Step.FAILED:
        return replace(state, step=Step.FIND, address="", error="")
    return state


async def _find_nearest() -> str:
    found = await pairing.scan_for_pairing(3.0)
    return found[0].address if found else ""


def _run_thread(work: Callable[[], None]) -> None:
    threading.Thread(target=work, name="passport-setup", daemon=True).start()


class SetupController:
    """Owns the state on the UI thread. Slow work runs elsewhere and posts events back."""

    def __init__(
        self,
        *,
        post: Callable[[Callable[[], None]], None],
        on_change: Callable[[SetupState], None],
        on_paired: Callable[[], None],
        find_minutes: Callable[[], Any] = direct.find_minutes_exe,
        has_model: Callable[[], bool] = engine.has_speech_model,
        open_engine: Callable[[str], None] = engine.open_settings,
        scan: Callable[[], Any] = _find_nearest,
        pair: Callable[[str, Callable[[], Optional[str]]], Any] = pairing.pair,
        load_config: Callable[[], Optional[Config]] = config.load,
        save_config: Callable[[Config], None] = config.save,
        default_name: Callable[[], str] = config.default_name,
        spawn: Callable[[Callable[[], None]], None] = _run_thread,
    ) -> None:
        self._post = post
        self._on_change = on_change
        self._on_paired = on_paired
        self._find_minutes = find_minutes
        self._has_model = has_model
        self._open_engine = open_engine
        self._scan = scan
        self._pair = pair
        self._load_config = load_config
        self._save_config = save_config
        self._spawn = spawn
        self._closed = False
        self._code: Optional[str] = None
        self._code_ready = threading.Event()
        saved = load_config()
        self.state = SetupState(name=saved.name if saved is not None else default_name())

    def dispatch(self, event: Event) -> None:
        if self._closed:
            return
        previous = self.state
        current = transition(previous, event)
        if current is previous:
            return
        if current.step is Step.MINUTES and previous.step is Step.NAME:
            try:
                self._save_name(current.name)
            except OSError:
                current = replace(previous, error="Could not save the name. Try again.")
        if isinstance(event, SubmitCode) and current.step is Step.FINISH:
            self._code = clean_pin(event.code)
            self._code_ready.set()
        if isinstance(event, PairFinished):
            self._release_code()
        self.state = current
        self._on_change(current)
        self._start_work(previous, event)

    def close(self) -> None:
        """Stop reacting, and release a pairing that still waits for the code."""

        self._closed = True
        self._release_code()

    def _release_code(self) -> None:
        self._code = None
        self._code_ready.set()

    def _check_minutes(self) -> MinutesChecked:
        self._find_minutes()
        return MinutesChecked(True, self._has_model())

    def choose_model(self) -> None:
        """Open the window where the user downloads a speech model."""

        def run() -> None:
            try:
                self._open_engine(self._find_minutes())
            except Exception as exc:
                print(f"engine_error {type(exc).__name__}", flush=True)

        self._spawn(run)

    def _save_name(self, name: str) -> None:
        saved = self._load_config()
        if saved is not None:
            self._save_config(replace(saved, name=name))
        else:
            self._save_config(Config(name=name, mode="direct"))

    def _start_work(self, previous: SetupState, event: Event) -> None:
        current = self.state
        if current.step is Step.MINUTES and not current.minutes_missing:
            # While the user downloads a speech model, look again until it is there.
            self._work(self._check_minutes, lambda event: event,
                       lambda exc: MinutesChecked(False),
                       delay=2.0 if current.model_missing else 0.0)
        elif current.step is Step.FIND:
            # Scan until the Passport appears, so the user acts only on the Passport.
            self._work(
                self._scan,
                lambda address: ScanFinished(address or ""),
                lambda exc: ScanFinished(error="To connect a Passport, turn on Bluetooth in Windows."),
                delay=1.0 if isinstance(event, ScanFinished) and event.error else 0.0,
            )
        elif current.step is Step.LINK and previous.step is Step.FIND:
            self._code = None
            self._code_ready.clear()
            self._work(
                lambda: self._pair(current.address, self._wait_for_code),
                PairFinished,
                lambda exc: PairFinished(PairOutcome.FAILED),
            )
        elif current.step is Step.DONE and previous.step is not Step.DONE:
            self._on_paired()

    def _wait_for_code(self) -> Optional[str]:
        self._post(lambda: self.dispatch(CodeRequested()))
        self._code_ready.wait(60.0)
        return self._code

    def _work(
        self,
        work: Callable[[], Any],
        on_ok: Callable[[Any], Event],
        on_error: Callable[[Exception], Event],
        delay: float = 0.0,
    ) -> None:
        def run() -> None:
            if delay:
                threading.Event().wait(delay)
            try:
                result = work()
                if inspect.isawaitable(result):
                    result = asyncio.run(_await(result))
                event = on_ok(result)
            except Exception as exc:
                event = on_error(exc)
            self._post(lambda: self.dispatch(event))

        self._spawn(run)


async def _await(value: Any) -> Any:
    return await value


__all__: Tuple[str, ...] = (
    "CheckMinutesAgain",
    "CodeRequested",
    "FAILURES",
    "MINUTES_URL",
    "MinutesChecked",
    "PAIRING_STEPS",
    "PairFinished",
    "ScanFinished",
    "SetupController",
    "SetupState",
    "Step",
    "SubmitCode",
    "SubmitName",
    "TryAgain",
    "UseKeyboard",
    "transition",
)
