"""Render the Passport workspace window to PNGs: python checks/render_workspace.py OUT_DIR

Opens the real window with an in-memory store and a fake previewer on synthetic
data only (no user data), then saves one screenshot per state. Prints only file
names and sizes and exits 0.
"""

from __future__ import annotations

import ctypes
import ctypes.wintypes
import sys
import time
from pathlib import Path

root = Path(__file__).resolve().parents[1]
if str(root) not in sys.path:
    sys.path.insert(0, str(root))


def _set_dpi_aware() -> None:
    try:
        ctypes.windll.shcore.SetProcessDpiAwareness(2)
        return
    except Exception:
        pass
    try:
        ctypes.windll.user32.SetProcessDPIAware()
    except Exception:
        pass


_set_dpi_aware()

import tkinter as tk

from PIL import ImageGrab

from bridge.workspace_contract import Preview, TaskRecord, TaskStep
from bridge.workspace_fakes import FakePreviewer, MemoryStore
from bridge.workspace_window import CompactStatus, WorkspaceActions, WorkspaceWindow

WINDOW_W = 1440
WINDOW_H = 900
NARROW_W = 900
NARROW_H = 700


def _pump(root: tk.Tk, seconds: float = 0.6, win=None) -> None:
    end = time.time() + seconds
    while time.time() < end:
        try:
            if win is not None:
                _drain(win)
            root.update()
        except tk.TclError:
            return
        time.sleep(0.01)
    if win is not None:
        _drain(win)
        try:
            root.update()
        except tk.TclError:
            pass


def _drain(win) -> None:
    import queue as _queue

    while True:
        try:
            job = win._results.get_nowait()
        except _queue.Empty:
            break
        try:
            job()
        except Exception:
            pass


def _pump_until(root: tk.Tk, win, ready, timeout: float = 3.0) -> None:
    end = time.time() + timeout
    while time.time() < end:
        try:
            _drain(win)
            root.update()
        except tk.TclError:
            return
        if ready():
            break
        time.sleep(0.02)
    _pump(root, 0.15, win)


def _client_bbox(win: tk.Toplevel):
    win.update_idletasks()
    try:
        hwnd = int(win.wm_frame(), 16)
    except (tk.TclError, ValueError):
        hwnd = win.winfo_id()
    rect = ctypes.wintypes.RECT()
    ctypes.windll.user32.GetClientRect(hwnd, ctypes.byref(rect))
    pt = ctypes.wintypes.POINT(0, 0)
    ctypes.windll.user32.ClientToScreen(hwnd, ctypes.byref(pt))
    w = rect.right - rect.left
    h = rect.bottom - rect.top
    if w <= 0 or h <= 0:
        x = win.winfo_rootx()
        y = win.winfo_rooty()
        return (x, y, x + win.winfo_width(), y + win.winfo_height())
    return (pt.x, pt.y, pt.x + w, pt.y + h)


def _grab(win: tk.Toplevel, out: Path, name: str, ws=None, ready=None) -> None:
    if ready is not None:
        _pump_until(win.master, ws, ready)
    else:
        _pump(win.master, 0.4, ws)
    try:
        win.lift()
        win.attributes("-topmost", True)
    except tk.TclError:
        pass
    for _ in range(3):
        try:
            win.update_idletasks()
            win.update()
        except tk.TclError:
            pass
        time.sleep(0.2)
    bbox = _client_bbox(win)
    image = ImageGrab.grab(bbox=bbox, all_screens=True)
    image.save(out / name)
    try:
        win.attributes("-topmost", False)
    except tk.TclError:
        pass
    print(f"{name}  {image.width}x{image.height}")



def _seed(store: MemoryStore, previewer: FakePreviewer):
    """Create synthetic threads, turns, tasks and artifacts. Returns ids."""

    slides = store.create_thread("Q3 review deck", "work")
    store.add_turn(slides.id, "user", "ask", "Summarize this deck for the exec review.")
    store.add_turn(slides.id, "assistant", "ask",
                   "Five slides: the quarter at a glance, revenue by region, what changed, next quarter, and a closing slide.")
    store.add_artifact(slides.id, "C:/synthetic/Q3 review.pptx")

    sheet = store.create_thread("Budget sheet", "work")
    store.add_turn(sheet.id, "user", "task", "Add a change column to the budget.")
    store.add_artifact(sheet.id, "C:/synthetic/Budget.xlsx")

    doc = store.create_thread("Launch memo", "work")
    store.add_turn(doc.id, "user", "ask", "Tighten the summary section.")
    store.add_artifact(doc.id, "C:/synthetic/Launch memo.docx")

    offrec = store.create_thread("Private notes", "temporary", off_record=True)
    store.add_turn(offrec.id, "user", "ask", "Keep this off the record.")

    task_thread = store.create_thread("Rename slides", "work")
    store.add_turn(task_thread.id, "user", "task", "Rename every slide to match the agenda.")
    store.add_artifact(task_thread.id, "C:/synthetic/Agenda.pptx")
    task = TaskRecord(
        id="task-1",
        thread_id=task_thread.id,
        goal="Rename every slide to match the agenda.",
        state="confirm",
        title="Rename 5 slides to match the agenda",
        started_at=time.time() - 12,
        steps=(
            TaskStep("Opened the deck", True),
            TaskStep("Read the agenda", True),
            TaskStep("Rename slide 3 to Revenue", False),
        ),
        needs_approval=True,
    )
    store.save_task(task)

    return {
        "slides": slides.id,
        "sheet": sheet.id,
        "doc": doc.id,
        "offrec": offrec.id,
        "task": task_thread.id,
    }


def _make_actions():
    noop = lambda *a, **k: None
    return WorkspaceActions(
        on_submit=noop,
        on_new_thread=noop,
        on_select_thread=noop,
        on_search=lambda q: [],
        on_delete_thread=noop,
        on_restore_thread=noop,
        on_purge_thread=noop,
        on_add_file=noop,
        on_open_file=noop,
        on_show_in_folder=noop,
        on_stop=noop,
        on_approve=noop,
        on_continue=noop,
        on_mic=noop,
        on_stop_listening=noop,
        on_retry=noop,
        on_setup=noop,
        on_close=noop,
    )


def main() -> int:
    argv = sys.argv[1:]
    scale = 1.0
    out_arg = None
    i = 0
    while i < len(argv):
        a = argv[i]
        if a == "--scale":
            if i + 1 < len(argv):
                scale = float(argv[i + 1])
                i += 2
                continue
        elif a.startswith("--scale="):
            scale = float(a.split("=", 1)[1])
        elif not a.startswith("--"):
            out_arg = a
        i += 1
    if out_arg is None:
        print("usage: python checks/render_workspace.py OUT_DIR [--scale 1.5]")
        return 2
    out = Path(out_arg).resolve()
    out.mkdir(parents=True, exist_ok=True)

    store = MemoryStore()
    previewer = FakePreviewer()
    ids = _seed(store, previewer)
    actions = _make_actions()

    root = tk.Tk()
    root.withdraw()
    win = WorkspaceWindow(root, store=store, previewer=previewer, actions=actions, scale=scale)
    win._ensure_window()
    top = win._top
    top.geometry(f"{WINDOW_W}x{WINDOW_H}+40+40")
    top.deiconify()
    _pump(root)

    # empty: fresh store with no threads
    empty_store = MemoryStore()
    empty_win = WorkspaceWindow(root, store=empty_store, previewer=previewer, actions=actions, scale=scale)
    empty_win._ensure_window()
    empty_top = empty_win._top
    empty_top.geometry(f"{WINDOW_W}x{WINDOW_H}+40+40")
    empty_top.deiconify()
    empty_win._render_all()
    _grab(empty_top, out, "ws-empty.png")
    empty_top.withdraw()

    # slides thread with slide 2 selected
    win.open_thread(ids["slides"])
    _pump_until(root, win, lambda: win._preview is not None)
    win.select_unit("slide:2")
    _pump(root, 0.3, win)
    _grab(top, out, "ws-thread-slides.png", win)

    # slides thread at 150% scaling
    win150 = WorkspaceWindow(root, store=store, previewer=previewer, actions=actions, scale=1.5)
    win150._ensure_window()
    top150 = win150._top
    top150.geometry(f"{WINDOW_W}x{WINDOW_H}+40+40")
    top150.deiconify()
    win150.open_thread(ids["slides"])
    _pump_until(root, win150, lambda: win150._preview is not None)
    win150.select_unit("slide:2")
    _pump(root, 0.4, win150)
    _grab(top150, out, "ws-thread-slides@150.png", win150)
    win150.hide()

    # task confirm with progress card
    win.open_thread(ids["task"])
    _pump_until(root, win, lambda: win._preview is not None)
    _grab(top, out, "ws-task-confirm.png", win)

    # compare: add a second version to the slides artifact
    art = list(store.artifacts(ids["slides"]))[0]
    store.add_version(art.id, "C:/synthetic/Q3 review v2.pptx", origin="task", note="Restyled slide 3")
    win.open_thread(ids["slides"])
    _pump_until(root, win, lambda: win._preview is not None)
    win._toggle_compare()
    _pump_until(root, win, lambda: win._comparison is not None)
    _grab(top, out, "ws-compare.png", win)
    win._toggle_compare()

    # sheet
    win.open_thread(ids["sheet"])
    _pump_until(root, win, lambda: win._preview is not None)
    _grab(top, out, "ws-sheet.png", win)

    # doc
    win.open_thread(ids["doc"])
    _pump_until(root, win, lambda: win._preview is not None)
    _grab(top, out, "ws-doc.png", win)

    # search
    win.open_thread(ids["slides"])
    _pump_until(root, win, lambda: win._preview is not None)
    win._search_var.set("budget")
    win._on_search_key()
    _pump(root, 0.3, win)
    _grab(top, out, "ws-search.png", win)
    win._clear_search()

    # signal listening
    win.open_thread(ids["slides"])
    _pump_until(root, win, lambda: win._preview is not None)
    win.select_unit("slide:2")
    win.listen(level=0.75, words="Make the revenue chart clearer and add a note about the North region")
    _pump(root, 0.6, win)
    _grab(top, out, "ws-signal.png", win)
    win.stop_listening()
    _pump(root, 0.3, win)

    # error
    win.set_status("error", "The preview could not be loaded.")
    _pump(root, 0.3, win)
    _grab(top, out, "ws-error.png", win)

    # fallback
    win.open_thread(ids["slides"])
    _pump_until(root, win, lambda: win._preview is not None)
    win._preview = Preview(path="C:/synthetic/x.bin", kind="other", fallback="Open in app")
    win.set_status("ready")
    win._render_center()
    _pump(root, 0.3, win)
    _grab(top, out, "ws-fallback.png", win)

    # narrow
    win.open_thread(ids["slides"])
    _pump_until(root, win, lambda: win._preview is not None)
    top.geometry(f"{NARROW_W}x{NARROW_H}+40+40")
    _pump(root, 0.6, win)
    _grab(top, out, "ws-narrow.png", win)
    top.geometry(f"{WINDOW_W}x{WINDOW_H}+40+40")
    _pump(root, 0.3, win)

    # compact task
    compact = CompactStatus(root, scale, lambda: None, lambda: None)
    task = store.tasks(ids["task"])[0]
    compact.show_task(task)
    for _ in range(20):
        root.update()
        time.sleep(0.02)
    compact._draw()
    _grab(compact._top, out, "compact-task.png")

    # compact listening
    compact.show_listening(0.7, "Listening")
    for _ in range(20):
        root.update()
        time.sleep(0.02)
    compact._draw()
    _grab(compact._top, out, "compact-listening.png")
    compact.hide()

    win.hide()
    try:
        root.destroy()
    except tk.TclError:
        pass
    return 0


if __name__ == "__main__":
    sys.exit(main())
