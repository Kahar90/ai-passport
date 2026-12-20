"""Film a whole spoken task off screen: python checks/render_motion.py OUT_DIR [--still] [--scale N]

The real orb, companion, task panel and controller run on a virtual clock with
no window on the desktop. Writes flow.mp4, sheet.png and prints how far the
picture jumps between frames. ``--still`` plays the same flow without motion,
which is the known-bad case the jump numbers must catch.
"""

from __future__ import annotations

import heapq
import math
import statistics
import sys
import time
from pathlib import Path
from types import SimpleNamespace

import numpy as np
from PIL import Image, ImageDraw

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from bridge import layered, silk
from bridge.companion import CompanionVisuals
from bridge.orb import Orb
from bridge.silk import load_font
from bridge.stage import faded
from bridge.task_controller import TaskController
from bridge.task_panel import TaskPanel

FPS = 60
SIZE = (1280, 800)
AREA = (0, 0, SIZE[0], SIZE[1] - 40)
SHEET_COLUMNS = 6
MOMENTS = (
    0.28, 1.60, 2.60, 3.78, 3.85, 4.80,
    4.93, 4.97, 5.02, 5.08, 5.15, 5.30,
    6.95, 7.00, 7.10, 8.73, 8.78, 8.85,
    8.95, 9.80, 10.45, 10.50, 10.60, 10.80,
    11.25, 12.25, 12.32, 12.40, 12.70, 14.28,
)


class Clock:
    now = 100.0

    def __call__(self) -> float:
        return self.now


class Root:
    """Runs ``after`` callbacks in virtual time."""

    def __init__(self, clock: Clock) -> None:
        self.clock = clock
        self.jobs: list = []
        self.gone: set = set()
        self.count = 0

    def after(self, delay, callback=None):
        self.count += 1
        heapq.heappush(self.jobs, (self.clock.now + int(delay) / 1000.0, self.count, callback))
        return self.count

    def after_cancel(self, job) -> None:
        self.gone.add(job)

    def run(self, until: float) -> None:
        while self.jobs and self.jobs[0][0] <= until:
            due, job, callback = heapq.heappop(self.jobs)
            if job in self.gone:
                continue
            self.clock.now = max(self.clock.now, due)
            callback()
        self.clock.now = until


class Film:
    """Stands in for GDI: keeps the last picture each window pushed."""

    def __init__(self) -> None:
        self.windows: list = []
        self.costs: list = []

    def factory(self, root, scale, on_pointer=None, clock=time.monotonic):
        film = self

        class Window(layered.SceneWindow):
            shot = None

            def prepare(self) -> None:
                self._top = self._top or SimpleNamespace(
                    withdraw=lambda: None, destroy=lambda: None, geometry=lambda _: None
                )

            def set_cursor(self, name) -> None:
                pass

            def _place(self, rect, resting) -> None:
                pass

            def _hide(self) -> None:
                super()._hide()
                self.shot = None

            def _step(self, now):
                started = time.perf_counter()
                fps = super()._step(now)
                film.costs.append((time.perf_counter() - started) * 1000.0)
                return fps

        window = Window(root, scale, on_pointer, clock)
        window._guard = SimpleNamespace(
            wrapper=1, attach=lambda _: None, show_no_activate=lambda _: None, restore=lambda: None
        )
        window._surface = SimpleNamespace(
            push=lambda hwnd, image, x, y, alpha: setattr(window, "shot", (image, x, y, alpha)),
            release=lambda: None,
        )
        self.windows.append(window)
        return window


class Runner:
    last = None

    def __init__(self, goal, *, on_update, **_) -> None:
        self.on_update = on_update
        Runner.last = self

    def start(self) -> None:
        pass

    def stop(self) -> None:
        pass

    def approve(self, allowed) -> None:
        pass

    def say(self, state, title, steps, detail="") -> None:
        self.on_update(SimpleNamespace(state=state, title=title, steps=steps, detail=detail, calls=0))


class Dim:
    """The spotlight, reduced to its strength."""

    def __init__(self, clock: Clock) -> None:
        self.clock, self.since, self.start, self.end = clock, 0.0, 0.0, 0.0

    def _to(self, end: float) -> None:
        self.start, self.end, self.since = self.level(), end, self.clock.now

    def level(self) -> float:
        done = 1.0 if STILL else min(1.0, (self.clock.now - self.since) / 0.14)
        return self.start + (self.end - self.start) * (1 - (1 - done) ** 3)

    def dim(self) -> None:
        self._to(0.35)

    def light(self, _rect) -> None:
        self._to(0.35)

    def clear(self) -> None:
        self._to(0.0)

    def prepare(self) -> None:
        pass

    close = prepare


def desktop() -> Image.Image:
    image = Image.new("RGB", SIZE, (214, 222, 236))
    draw = ImageDraw.Draw(image)
    draw.rounded_rectangle((150, 60, 1130, 700), 10, fill=(252, 252, 253))
    draw.rectangle((150, 78, 1130, 104), fill=(238, 240, 245))
    for row in range(18):
        draw.rounded_rectangle((190, 130 + row * 30, 190 + 420 + (row * 157) % 460, 140 + row * 30), 4, fill=(222, 225, 232))
    return image


def flow(visuals, controller, background=False):
    """(seconds, action) for one spoken task with an approval in the middle."""
    words = "open notepad and write a packing list for three days in Bali".split()
    goal = "Open Notepad and write a packing list for three days in Bali"
    events = [(0.2, lambda: visuals.handle("press", {"kind": "companion", "bounds": (), "window": 0}))]
    for tick in range(64):
        level = abs(math.sin(tick * 0.55)) * (0.35 + 0.45 * abs(math.sin(tick * 0.17)))
        events.append((0.45 + tick * 0.05, lambda level=level: visuals.handle("level", {"level": level})))
    for count in range(1, len(words) + 1):
        text = " ".join(words[:count])
        events.append((0.7 + count * 0.22, lambda text=text: visuals.handle("transcript", {"text": text, "live": True})))
    events.append((3.7, lambda: visuals.handle("level", {"level": 0.0})))
    events.append((3.75, lambda: visuals.handle("transcript", {"text": goal + ".", "live": False})))

    def begin():
        visuals.handle("ended", {"reason": "task"})
        controller.start(goal, background)

    events.append((4.9, begin))
    a, b, c, d, e = "Opening Notepad", "Looking at the window", "Typing", "Clicking “Save”", "Looking at the result"
    say = lambda *values: lambda: Runner.last.say(*values)
    events += [
        (5.9, say("working", a, ((a, False),))),
        (6.9, say("working", b, ((a, True), (b, False)))),
        (7.7, say("working", c, ((a, True), (b, True), (c, False)))),
        (8.7, say("confirm", "Click “Save”?", ((a, True), (b, True), (c, True), (d, False)), "This action may send or change something. Confirm first.")),
        (10.4, say("working", d, ((a, True), (b, True), (c, True), (d, False)))),
        (11.2, say("working", e, ((a, True), (b, True), (c, True), (d, True), (e, False)))),
        (12.2, say("done", "I wrote a packing list for three days in Bali in a new Notepad tab and saved it.", ((a, True), (b, True), (c, True), (d, True), (e, True)))),
        (14.2, lambda: controller._on_close()),
    ]
    return sorted(events, key=lambda item: item[0]), 15.0


def play(scale: float, background: bool):
    clock, film = Clock(), Film()
    root = Root(clock)
    dim = Dim(clock)
    visuals = CompanionVisuals(
        root, scale,
        spotlight_factory=lambda _: dim,
        orb_factory=lambda r, s: Orb(r, s, window_factory=film.factory, clock=clock),
        foreground=lambda: 0, title=lambda _: "", work_area=lambda _: AREA,
    )
    visuals.prepare()
    controller = TaskController(
        root, scale, find_runtime=lambda: "x", post=lambda work: work(),
        load_consent=lambda: True, save_consent=lambda _: None,
        panel_factory=lambda r, s: TaskPanel(r, s, window_factory=film.factory, clock=clock),
        runner_factory=Runner, origin=visuals.wave_origin,
    )
    controller._work_area = lambda: AREA
    controller.prepare()
    events, length = flow(visuals, controller, background)
    start, back = clock.now, np.asarray(desktop(), dtype=np.float32)
    film.costs.clear()
    frames, dimmed = [], {}
    for index in range(int(length * FPS)):
        moment = index / FPS
        while events and events[0][0] <= moment:
            events.pop(0)[1]()
        root.run(start + moment)
        level = round(dim.level(), 3)
        if level not in dimmed:
            dimmed[level] = Image.fromarray((back * (1.0 - level)).astype(np.uint8)).convert("RGBA")
        picture = dimmed[level].copy()
        for window in film.windows:
            if window.shot is not None and window.visible:
                image, x, y, alpha = window.shot
                left, top = max(0, -x), max(0, -y)
                picture.alpha_composite(faded(image.crop((left, top, *image.size)), alpha), (x + left, y + top))
        frames.append(picture.convert("RGB"))
    return frames, film.costs


def jumps(frames):
    """Share of the picture, in percent, that changes a lot from one frame to the next."""
    small = [np.asarray(frame.convert("L"), dtype=np.int16) for frame in frames]
    return [float((abs(b - a) > 48).mean() * 100.0) for a, b in zip(small, small[1:])]


def write_film(frames, path: Path) -> None:
    import av

    with av.open(str(path), "w") as out:
        stream = out.add_stream("libx264", rate=FPS, options={"crf": "18", "preset": "veryfast"})
        stream.width, stream.height, stream.pix_fmt = SIZE[0], SIZE[1], "yuv420p"
        for frame in frames:
            for packet in stream.encode(av.VideoFrame.from_image(frame)):
                out.mux(packet)
        for packet in stream.encode():
            out.mux(packet)


def write_sheet(frames, moments, box, path: Path) -> None:
    width, height = box[2] - box[0], box[3] - box[1]
    sheet = Image.new("RGB", (width * SHEET_COLUMNS, height * math.ceil(len(moments) / SHEET_COLUMNS)))
    draw = ImageDraw.Draw(sheet)
    for index, moment in enumerate(moments):
        at = (index % SHEET_COLUMNS * width, index // SHEET_COLUMNS * height)
        sheet.paste(frames[min(len(frames) - 1, round(moment * FPS))].crop(box), at)
        draw.text((at[0] + 8, at[1] + 6), f"{moment:.2f} s", font=load_font(17, True), fill=(200, 30, 90))
    sheet.save(path)


STILL = "--still" in sys.argv


def main() -> int:
    if len(sys.argv) < 2 or sys.argv[1].startswith("--"):
        print(__doc__)
        return 2
    out = Path(sys.argv[1])
    out.mkdir(parents=True, exist_ok=True)
    scale = float(sys.argv[sys.argv.index("--scale") + 1]) if "--scale" in sys.argv else 1.0
    background = "--background" in sys.argv
    layered.reduced_motion = silk.reduced_motion = lambda: STILL
    frames, costs = play(scale, background)
    write_film(frames, out / "flow.mp4")
    box = (820, 330, 1280, 780) if background else (420, 330, 860, 780)
    write_sheet(frames, MOMENTS, box, out / "sheet.png")
    moved = jumps(frames)
    costs.sort()
    worst = sorted(range(len(moved)), key=lambda i: -moved[i])[:4]
    print(f"frames {len(frames)}  largest jump {max(moved):.2f}%  at " + ", ".join(f"{i / FPS:.2f}s={moved[i]:.2f}%" for i in worst))
    print(f"frame cost ms  p50 {statistics.median(costs):.1f}  p95 {costs[int(len(costs) * 0.95)]:.1f}  max {costs[-1]:.1f}  (GDI push not included)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
