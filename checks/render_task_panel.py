"""Render Halo task panels and orb frames: python checks/render_task_panel.py OUT_DIR

Writes one PNG per panel state on a mid-grey 520x420 background, plus the
listening, thinking and looking orb frames.
"""
from pathlib import Path
import sys

from PIL import Image

root = Path(__file__).resolve().parents[1]
if str(root) not in sys.path:
    sys.path.insert(0, str(root))

from bridge.orb import OrbView, orb_frame
from bridge.task_panel import TaskPanelView, render_panel

BACKGROUND = (128, 128, 128)
CANVAS_SIZE = (520, 420)
GOAL = "Open Notepad and write a shopping list: eggs, milk and bread"
STEPS_RUNNING = (
    ("Opening Notepad", True),
    ("Looking at the window", True),
    ("Typing", False),
)
STEPS_STOPPED = (("Opening Notepad", True), ("Typing", False))
TIME = 0.8


def _views():
    return (
        (
            "panel-consent",
            TaskPanelView(
                state="consent",
                goal=GOAL,
                title="Let Passport use Notepad?",
            ),
        ),
        (
            "panel-working",
            TaskPanelView(
                state="working",
                goal=GOAL,
                steps=STEPS_RUNNING,
            ),
        ),
        (
            "panel-confirm",
            TaskPanelView(
                state="confirm",
                goal=GOAL,
                title="Click \u201cSend\u201d?",
                detail="Passport will click Send in Mail to send your message.",
            ),
        ),
        (
            "panel-done",
            TaskPanelView(
                state="done",
                goal=GOAL,
                title="I opened Notepad and wrote your shopping list.",
            ),
        ),
        (
            "panel-failed",
            TaskPanelView(
                state="failed",
                goal=GOAL,
                title="Couldn't finish",
                detail="Notepad didn't open. Nothing was typed.",
                steps=STEPS_STOPPED,
            ),
        ),
        (
            "panel-stopped",
            TaskPanelView(
                state="stopped",
                goal=GOAL,
                title="Nothing else will run.",
            ),
        ),
        (
            "panel-working-background",
            TaskPanelView(
                state="working",
                goal=GOAL,
                title="Write your shopping list",
                background=True,
            ),
        ),
    )


def _orbs():
    return (
        ("orb-listening", OrbView(state="listening", level=0.7)),
        ("orb-thinking", OrbView(state="thinking")),
        ("orb-looking", OrbView(state="looking")),
    )


def _composite(image):
    width, height = CANVAS_SIZE
    canvas = Image.new("RGBA", CANVAS_SIZE, BACKGROUND + (255,))
    x = max(0, (width - image.width) // 2)
    y = max(0, (height - image.height) // 2)
    canvas.alpha_composite(image, (x, y))
    return canvas.convert("RGB")


def main():
    if len(sys.argv) < 2:
        print("usage: python checks/render_task_panel.py OUT_DIR")
        return 2
    out = Path(sys.argv[1]).resolve()
    out.mkdir(parents=True, exist_ok=True)
    count = 0
    for name, view in _views():
        image, _ = render_panel(view, 1.0, TIME)
        _composite(image).save(out / f"{name}.png")
        count += 1
    for name, view in _orbs():
        _composite(orb_frame(view, 1.0, TIME)).save(out / f"{name}.png")
        count += 1
    print(f"{count} images in {out}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
