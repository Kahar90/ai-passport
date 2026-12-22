"""Dictation and spoken requests with the PC's microphone and keyboard.

The Passport and the keyboard are two ways in to the same place: each has its own
recorder (a DirectSink with its DirectControl), and both hand their sound to one
DirectPipeline. So a Bluetooth link that drops never touches what the PC records.

The keyboard's thread calls the Actions of ``bridge.gestures``. They only put work
in line; one thread does it in order, so an early release waits for the start.
"""

from __future__ import annotations

import queue
import threading
import time
from collections import deque
from concurrent.futures import Future
from typing import Any, Callable, Deque, Optional

from .keyboard import foreground
from .pc_mic import SILENT_PEAK, MicError, OpusFrames, PcMic

# Sound from before the recording started: the microphone opens on the key press.
KEEP_BEFORE_MS = 400
# People let go of the key while the last word is still ringing.
TAIL_SECONDS = 0.10
# After this many blocks of 20 ms with nothing but the quiet room, no word rings on, so only
# the sound that Windows still holds has to come in. Any sound in it brings back the full wait.
# What the shorter wait leaves out is at most 40 ms behind 220 ms of quiet: no word fits there.
QUIET_BLOCKS = 8
# A silent press this short was a shortcut that never came, so it ends quietly.
SHORT_SECONDS = 1.2
LOOK_SECONDS = 1.5
# How long words that are already spoken wait for the rest of Passport to load.
WAIT_SECONDS = 20.0
MIC_TEXT = (
    "Passport can't use this PC's microphone. Check Windows Settings, Privacy & security, Microphone."
)
MUTED_TEXT = "This PC's microphone gives no sound. Check that it isn't muted."


class PcVoice:
    def __init__(
        self,
        *,
        look: Callable[[], Any],
        open_box: Callable[[Any], None],
        notify: Callable[[str], None] = lambda message: None,
        starting: Callable[[], None] = lambda: None,
        mic_found: Callable[[bool], None] = lambda found: None,
        coming: Callable[[], bool] = lambda: False,
        mic: Callable[[Callable[[bytes], None]], Any] = PcMic,
        encoder: Callable[[], Any] = OpusFrames,
        clock: Callable[[], float] = time.monotonic,
        log: Callable[[str, int], None] = lambda name, number: print(f"event {name} {number}", flush=True),
    ) -> None:
        self._look = look
        self._open_box = open_box
        self._notify = notify
        self._starting = starting
        self._mic_found = mic_found
        self._coming = coming  # whether a pipeline is on its way while there is none
        self.look_seconds = LOOK_SECONDS
        self._new_mic = mic
        self._new_encoder = encoder
        self._clock = clock
        self._log = log
        # Work to do, a (microphone, sound) pair, or None at the end.
        self._work: "queue.Queue[Any]" = queue.Queue()
        self._thread: Optional[threading.Thread] = None
        self._sink: Any = None
        self._control: Any = None
        self._mic: Any = None
        self._mic_error = False
        self._before: Deque[bytes] = deque()
        self._before_bytes = 0
        self._encoder: Any = None
        self._recording = False
        self._began = 0.0
        self._packets = 0
        self._seen: "Future[Any]" = Future()
        self._request: Any = None  # the look of the spoken request that is being recorded
        self._opened = 0.0
        # A recording that began before there was a pipeline: how to start it there, and its
        # microphone once the user has let go.
        self._held: Optional[Callable[[], Any]] = None
        self._held_mic: Any = None

    # -- the pipeline comes and goes with each session ---------------------------

    def attach(self, sink: Any, control: Any) -> None:
        self._put(lambda: self._attach(sink, control))

    def _attach(self, sink: Any, control: Any) -> None:
        if self._recording:
            self._drop()
        self._sink, self._control = sink, control
        if control is None or self._held is None:
            return
        press, mic = self._held, self._held_mic
        self._held = self._held_mic = None
        if self._begin(press) and mic is not None:
            self._hand_over(mic)

    @property
    def recording(self) -> bool:
        return self._recording

    def close(self) -> None:
        thread, self._thread = self._thread, None
        if thread is not None:
            self._work.put(self._drop)
            self._work.put(None)
            thread.join(1.0)

    def _put(self, work: Callable[[], None]) -> None:
        if self._thread is None:
            self._thread = threading.Thread(target=self._run, name="passport-pc-voice", daemon=True)
            self._thread.start()
        self._work.put(work)

    def _run(self) -> None:
        while (work := self._work.get()) is not None:
            try:
                self._sound(*work) if isinstance(work, tuple) else work()
            except Exception as exc:
                self._log(f"pc_voice_error_{type(exc).__name__}", 0)
                try:
                    self._drop()
                except Exception:
                    pass

    # -- Actions, called on the keyboard's thread --------------------------------

    def arm(self) -> None:
        self._put(self._arm)

    def disarm(self) -> None:
        self._put(self._close_mic)

    def dictate(self, window: Optional[int] = None) -> None:
        """``window`` was in front when the user pressed the key."""
        if window is None:
            window = foreground()
        self._put(lambda: self._start(lambda: self._press_dictation(window)))

    def look(self) -> None:
        """Look at once: a moment later the user may be somewhere else."""
        seen: "Future[Any]" = Future()
        self._seen = seen

        def work() -> None:
            try:
                seen.set_result(self._look())
            except Exception as exc:
                seen.set_exception(exc)

        threading.Thread(target=work, name="passport-look", daemon=True).start()

    def open_box(self) -> None:
        seen = self._seen

        def work() -> None:
            try:
                self._open_box(seen.result(self.look_seconds))
            except Exception as exc:
                self._log(f"box_error_{type(exc).__name__}", 0)

        threading.Thread(target=work, name="passport-open-box", daemon=True).start()

    def speak(self) -> None:
        seen = self._seen
        self._put(lambda: self._start(lambda: self._press_request(seen)))

    def finish(self) -> None:
        self._put(self._finish)

    def cancel(self) -> None:
        self._put(self._cancel)

    def heard(self) -> bool:
        mic = self._mic
        return bool(mic is not None and mic.speech)

    # -- the work, all on one thread ---------------------------------------------

    def _arm(self) -> None:
        if self._mic is not None or self._recording or self._held is not None:
            return
        self._forget_sound()
        self._mic_error = False
        started = self._clock()
        # The callback runs on the sound driver's thread and only passes the sound on.
        mic = self._new_mic(lambda sound: self._work.put((mic, sound)))
        try:
            mic.start()
        except MicError:
            self._mic_error = True
            return
        self._mic = mic
        self._opened = self._clock() - started

    def _close_mic(self) -> None:
        self._stop_mic()
        if self._held_mic is None:
            self._forget_sound()

    def _stop_mic(self) -> None:
        mic, self._mic = self._mic, None
        if mic is not None:
            mic.stop()

    def _forget_sound(self) -> None:
        self._before.clear()
        self._before_bytes = 0

    def _sound(self, mic: Any, sound: bytes) -> None:
        if mic is not self._mic:
            return
        if self._recording:
            self._send(self._encoder.feed(sound))
            return
        self._before.append(sound)
        self._before_bytes += len(sound)
        if self._held is not None:
            return
        while self._before_bytes > KEEP_BEFORE_MS * 32:  # 16 samples a millisecond, 2 bytes each
            self._before_bytes -= len(self._before.popleft())

    def _send(self, packets: Any) -> None:
        for packet in packets:
            self._sink.write(packet)
            self._packets += 1

    def _start(self, press: Callable[[], Any]) -> None:
        if self._held is not None:  # the words before these still wait
            self._starting()
            return
        self._arm()
        if self._mic is None:
            if self._mic_error:
                self._log("mic_error", 0)
                self._mic_found(False)
                self._notify(MIC_TEXT)
            return
        if self._control is None:
            if self._coming():
                self._held = press
                self._began = self._clock()
                return
            self._close_mic()
            self._starting()
            return
        if self._begin(press):
            self._began = self._clock()

    def _begin(self, press: Callable[[], Any]) -> bool:
        """Start the recording in the pipeline, with the sound that is here already."""
        self._request = None
        self._encoder = self._new_encoder()
        self._packets = 0
        try:
            if press() is False:  # requests can't be taken yet
                self._close_mic()
                self._starting()
                return False
        except Exception as exc:
            self._close_mic()
            if getattr(exc, "overlap", False) is True:
                return False  # the control has said so
            raise
        self._mic_found(True)
        self._recording = True
        self._log("mic_ms", int(self._opened * 1000))
        before = list(self._before)
        self._forget_sound()
        for sound in before:
            self._send(self._encoder.feed(sound))
        return True

    def _press_dictation(self, window: int) -> None:
        self._control.press(stops_task=False, window=window)

    def _press_request(self, seen: "Future[Any]") -> bool:
        try:
            look = seen.result(self.look_seconds)
        except Exception:
            look = None
        self._request = look
        return self._control.press_edit(look=look)

    def _finish(self) -> None:
        mic = self._mic
        if mic is None or not (self._recording or self._held is not None):
            self._close_mic()
            return
        ending = getattr(self._sink, "ending", None)
        if callable(ending):
            ending()
        released = self._clock()
        if mic.quiet_blocks >= QUIET_BLOCKS:
            self._listen_on(min(mic.delay, TAIL_SECONDS))
        if mic.quiet_blocks < QUIET_BLOCKS:
            self._listen_on(released + TAIL_SECONDS - self._clock())
        silent = not mic.speech
        if silent and self._clock() - self._began < SHORT_SECONDS:
            self._drop()
            return
        if self._held is not None:
            self._stop_mic()
            self._held_mic = mic
            timer = threading.Timer(WAIT_SECONDS, lambda: self._put(lambda: self._give_up(mic)))
            timer.daemon = True
            timer.start()
            return
        self._hand_over(mic)

    def _give_up(self, mic: Any) -> None:
        if self._held_mic is mic:
            self._drop()
            self._starting()

    def _hand_over(self, mic: Any) -> None:
        """The recording is complete: let the pipeline turn it into text."""
        sound_ends = getattr(self._sink, "sound_ends", None)
        if callable(sound_ends) and hasattr(self._encoder, "samples"):
            sound_ends(self._encoder.samples)
        self._send(self._encoder.finish())
        self._recording = False
        self._close_mic()
        if self._packets < getattr(self._sink, "min_frames", 0):
            self._control.abort()
            return
        if mic.peak <= SILENT_PEAK:
            self._control.abort()
            self._log("mic_muted", mic.peak)
            self._notify(MUTED_TEXT)
            return
        look, self._request = self._request, None
        if look is not None and not look.own:
            # Only now are the shortcut's keys up, so the app can be asked with Ctrl+C.
            self._control.finish_look(look)
        self._sink.flush()
        self._control.release()

    def _listen_on(self, seconds: float) -> None:
        """Take in the sound that is still on its way."""
        end = self._clock() + seconds
        later = []
        while (left := end - self._clock()) > 0:
            try:
                work = self._work.get(timeout=left)
            except queue.Empty:
                break
            if isinstance(work, tuple):
                self._sound(*work)
            else:
                later.append(work)  # a press that came meanwhile, for after this recording
        for work in later:
            self._work.put(work)

    def _cancel(self) -> None:
        if self._held_mic is None:  # else the words are spoken, and only the next press ends
            self._drop()

    def _drop(self) -> None:
        recording, self._recording = self._recording, False
        self._held = self._held_mic = None
        self._close_mic()
        self._request = None
        if recording and self._control is not None:
            self._control.abort()


__all__ = ["MIC_TEXT", "MUTED_TEXT", "PcVoice"]
