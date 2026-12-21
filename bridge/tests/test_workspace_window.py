import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))

import time
import unittest

try:
    import tkinter as tk

    _root = tk.Tk()
    _root.destroy()
    _HAS_TK = True
except Exception:
    _HAS_TK = False

if not _HAS_TK:
    raise unittest.SkipTest("tkinter is not available")

from bridge.workspace_contract import (
    ComposerRequest,
    TaskRecord,
    TaskStep,
    Thread,
    UnitRef,
)
from bridge.workspace_fakes import FakePreviewer, MemoryStore
from bridge.workspace_window import CompactStatus, WorkspaceActions, WorkspaceWindow


class _Recorder:
    def __init__(self):
        self.submits = []
        self.new_threads = 0
        self.selected = []
        self.stops = []
        self.approvals = []
        self.continues = []
        self.mics = []
        self.stop_listening = 0
        self.retries = 0
        self.setups = 0
        self.opens = []
        self.deleted = []
        self.restored = []
        self.purged = []
        self.searches = []


def self_store_search(rec, query):
    store = getattr(rec, "store", None)
    if store is None:
        return []
    return list(store.search(query))


def _actions(rec, **overrides):
    base = dict(
        on_submit=lambda req: rec.submits.append(req),
        on_new_thread=lambda: setattr(rec, "new_threads", rec.new_threads + 1),
        on_select_thread=lambda tid: rec.selected.append(tid),
        on_search=lambda q: (rec.searches.append(q) or self_store_search(rec, q)),
        on_delete_thread=lambda tid: rec.deleted.append(tid),
        on_restore_thread=lambda tid: rec.restored.append(tid),
        on_purge_thread=lambda tid: rec.purged.append(tid),
        on_stop=lambda tid: rec.stops.append(tid),
        on_approve=lambda tid, allow: rec.approvals.append((tid, allow)),
        on_continue=lambda tid: rec.continues.append(tid),
        on_mic=lambda tid, aid, unit: rec.mics.append((tid, aid, unit)),
        on_stop_listening=lambda: setattr(rec, "stop_listening", rec.stop_listening + 1),
        on_retry=lambda: setattr(rec, "retries", rec.retries + 1),
        on_setup=lambda: setattr(rec, "setups", rec.setups + 1),
        on_open_file=lambda p: rec.opens.append(p),
    )
    base.update(overrides)
    return WorkspaceActions(**base)


def _all_widgets(widget):
    out = []
    for child in widget.winfo_children():
        out.append(child)
        out.extend(_all_widgets(child))
    return out


class _Base(unittest.TestCase):
    def setUp(self):
        self.root = tk.Tk()
        self.root.withdraw()
        self.store = MemoryStore()
        self.previewer = FakePreviewer()
        self.rec = _Recorder()
        self.rec.store = self.store
        self.win = None

    def tearDown(self):
        if self.win is not None:
            try:
                self.win.hide()
            except Exception:
                pass
        try:
            self.root.destroy()
        except Exception:
            pass

    def make_thread_with_slides(self):
        thread = self.store.create_thread("Q3 review", "work")
        self.store.add_turn(thread.id, "user", "ask", "Summarize this deck")
        self.store.add_turn(thread.id, "assistant", "ask", "Here is the summary.")
        artifact, version = self.store.add_artifact(thread.id, "C:/fake/Q3 review.pptx")
        return thread, artifact, version

    def show(self, thread_id=None, actions=None, **kw):
        self.win = WorkspaceWindow(
            self.root,
            store=self.store,
            previewer=self.previewer,
            actions=actions or _actions(self.rec),
            scale=1.0,
        )
        self.win.show(thread_id)
        self._pump()
        return self.win

    def _pump(self, n=20):
        for _ in range(n):
            try:
                self.root.update()
            except tk.TclError:
                return
            time.sleep(0.005)


class ComposerTests(_Base):
    def test_enter_sends_request_with_chip_artifact_and_unit(self):
        thread, artifact, version = self.make_thread_with_slides()
        win = self.show(thread.id)
        unit = UnitRef(kind="slide", index=2, title="Revenue")
        win.select_unit(unit)
        win._composer_text.insert("1.0", "Make this clearer")
        win._send()
        self.assertEqual(len(self.rec.submits), 1)
        req = self.rec.submits[0]
        self.assertIsInstance(req, ComposerRequest)
        self.assertEqual(req.text, "Make this clearer")
        self.assertEqual(req.artifact_id, artifact.id)
        self.assertEqual(req.target_unit.key, "slide:2")

    def test_shift_enter_does_not_send(self):
        thread, artifact, version = self.make_thread_with_slides()
        win = self.show(thread.id)
        win._composer_text.insert("1.0", "line one")
        event = type("E", (), {"state": 0x0001})()
        win._on_return(event)
        self.assertEqual(self.rec.submits, [])


class SelectionTests(_Base):
    def test_selecting_thumbnail_sets_unit_chip(self):
        thread, artifact, version = self.make_thread_with_slides()
        win = self.show(thread.id)
        self.assertIsNotNone(win._preview)
        unit = win._preview.units[1].ref
        win.select_unit(unit)
        self.assertEqual(win._selected_unit.key, unit.key)
        self.assertEqual(win._selected_unit.index, 2)


class ActionTests(_Base):
    def _task(self, thread_id, state):
        return TaskRecord(
            id="t1",
            thread_id=thread_id,
            goal="Do the thing",
            state=state,
            title="Do the thing",
            started_at=time.time(),
            steps=(TaskStep("Step one", True), TaskStep("Step two", False)),
            needs_approval=(state == "confirm"),
        )

    def test_stop_allow_continue_call_actions_with_thread_id(self):
        thread, artifact, version = self.make_thread_with_slides()
        win = self.show(thread.id)
        win.set_task(self._task(thread.id, "confirm"))
        self._pump()
        win._approve(thread.id, True)
        win._stop(thread.id)
        win.set_task(self._task(thread.id, "waiting"))
        self._pump()
        win._continue(thread.id)
        self.assertEqual(self.rec.approvals, [(thread.id, True)])
        self.assertIn(thread.id, self.rec.stops)
        self.assertEqual(self.rec.continues, [thread.id])

    def test_attach_button_only_with_add_file_action(self):
        thread, artifact, version = self.make_thread_with_slides()
        win = self.show(thread.id)
        self.assertIsNone(win._attach_btn)
        win.hide()
        added = []
        win = self.show(thread.id, actions=_actions(self.rec, on_add_file=added.append))
        self.assertIsNotNone(win._attach_btn)
        win._add_file()
        self.assertEqual(added, [thread.id])

    def test_new_thread_clears_the_open_conversation(self):
        thread, artifact, version = self.make_thread_with_slides()
        win = self.show(thread.id)
        self.assertEqual(win._thread_id, thread.id)
        self.assertIsNotNone(win._artifact)
        win._on_new_thread()
        self._pump()
        self.assertEqual(self.rec.new_threads, 1)
        self.assertIsNone(win._thread_id)
        self.assertIsNone(win._artifact)
        self.assertEqual(win._turns, [])
        self.assertIsNone(win._preview)

    def test_refresh_turns_shows_new_turns_and_drops_the_stream(self):
        thread = self.store.create_thread("Plain chat", "work")
        self.store.add_turn(thread.id, "user", "ask", "first question")
        win = self.show(thread.id)
        self.assertFalse(win._conv_col.winfo_ismapped())  # no file, no task
        self.store.add_turn(thread.id, "user", "ask", "second question")
        win.append_stream(thread.id, "partial answer")
        win.refresh_turns(thread.id)
        self._pump()
        self.assertEqual([t.text for t in win._turns], ["first question", "second question"])
        self.assertEqual(win._stream_text.get(thread.id), "partial answer")
        self.store.add_turn(thread.id, "assistant", "ask", "full answer")
        win.refresh_turns(thread.id, done=True)
        self._pump()
        self.assertNotIn(thread.id, win._stream_text)
        self.assertEqual(win._turns[-1].text, "full answer")

    def test_stream_shows_in_activity_when_a_file_is_open(self):
        thread, artifact, version = self.make_thread_with_slides()
        win = self.show(thread.id)
        win.append_stream(thread.id, "streaming words here")
        time.sleep(0.12)
        self._pump()
        texts = [w.cget("text") for w in _all_widgets(win._conv_col) if isinstance(w, tk.Label)]
        self.assertIn("streaming words here", texts)

    def test_open_thread_selects_the_newest_file(self):
        thread, artifact, version = self.make_thread_with_slides()
        newer, _v = self.store.add_artifact(thread.id, "C:/fake/Budget.xlsx")
        win = self.show(thread.id)
        self.assertEqual(win._artifact.id, newer.id)

    def test_none_actions_do_not_create_buttons(self):
        thread, artifact, version = self.make_thread_with_slides()
        actions = WorkspaceActions(on_submit=lambda r: None)
        win = self.show(thread.id, actions=actions)
        win.set_task(self._task(thread.id, "confirm"))
        self._pump()
        texts = self._all_label_texts(win._conv_col)
        self.assertNotIn("Allow", texts)
        self.assertNotIn("Stop", texts)

    def _all_label_texts(self, widget):
        out = []
        try:
            if isinstance(widget, tk.Label):
                out.append(widget.cget("text"))
        except tk.TclError:
            pass
        for child in widget.winfo_children():
            out.extend(self._all_label_texts(child))
        return out


class NarrowTaskCardTests(_Base):
    def _task(self, thread_id, state, steps):
        return TaskRecord(
            id="t1",
            thread_id=thread_id,
            goal="Do the thing",
            state=state,
            title="Do the thing",
            started_at=time.time(),
            steps=tuple(TaskStep("Step %d" % i, i == 0) for i in range(steps)),
            needs_approval=(state == "confirm"),
        )

    def _show_narrow(self, thread_id):
        win = self.show(thread_id)
        try:
            win._top.geometry("1000x700")
        except tk.TclError:
            pass
        self._pump()
        return win

    def _pills(self, widget, text):
        out = []
        try:
            if isinstance(widget, tk.Label) and widget.cget("text") == text:
                out.append(widget)
        except tk.TclError:
            pass
        for child in widget.winfo_children():
            out.extend(self._pills(child, text))
        return out

    def _assert_inside_band(self, win, pill):
        self.assertTrue(pill.winfo_ismapped(), "pill is not mapped")
        top = win._conv_col.winfo_rooty()
        bottom = top + win._conv_col.winfo_height()
        ptop = pill.winfo_rooty()
        pbottom = ptop + pill.winfo_height()
        self.assertGreaterEqual(ptop, top, "pill top above the band")
        self.assertLessEqual(pbottom, bottom, "pill bottom below the band")

    def test_confirm_buttons_visible_in_narrow_layout(self):
        thread, artifact, version = self.make_thread_with_slides()
        win = self._show_narrow(thread.id)
        win.set_task(self._task(thread.id, "confirm", 6))
        self._pump()
        allow = self._pills(win._conv_col, "Allow")
        stop = self._pills(win._conv_col, "Stop")
        self.assertTrue(allow, "no Allow pill")
        self.assertTrue(stop, "no Stop pill")
        for pill in (allow[0], stop[0]):
            self._assert_inside_band(win, pill)

    def test_band_fits_whole_card_in_narrow_layout(self):
        thread, artifact, version = self.make_thread_with_slides()
        win = self._show_narrow(thread.id)
        win.set_task(self._task(thread.id, "confirm", 4))
        self._pump()
        cards = [
            child for child in win._conv_col.winfo_children()
            if isinstance(child, tk.Frame)
        ]
        self.assertTrue(cards, "no card frame in the activity band")
        card = cards[0]
        top = win._conv_col.winfo_rooty()
        bottom = top + win._conv_col.winfo_height()
        ctop = card.winfo_rooty()
        cbottom = ctop + card.winfo_height()
        self.assertGreaterEqual(ctop, top, "card top above the band")
        self.assertLessEqual(cbottom, bottom, "card bottom below the band")

    def test_working_stop_visible_in_narrow_layout(self):
        thread, artifact, version = self.make_thread_with_slides()
        win = self._show_narrow(thread.id)
        win.set_task(self._task(thread.id, "working", 6))
        self._pump()
        stop = self._pills(win._conv_col, "Stop")
        self.assertTrue(stop, "no Stop pill")
        self._assert_inside_band(win, stop[0])


class DeleteRestoreTests(_Base):
    def test_delete_confirm_then_restore(self):
        thread = self.store.create_thread("To delete", "work")
        win = self.show(thread.id)
        win._ask_delete(thread.id)
        win._do_delete(thread.id)
        self.assertIn(thread.id, self.rec.deleted)
        self.store.delete_thread(thread.id)
        win._toggle_deleted()
        self._pump()
        win._on_restore_thread(thread.id)
        self.assertIn(thread.id, self.rec.restored)


class SearchTests(_Base):
    def _pump_until(self, ready, n=200):
        for _ in range(n):
            try:
                self.root.update()
            except tk.TclError:
                return
            if ready():
                return
            time.sleep(0.005)

    def test_search_results_list(self):
        self.store.create_thread("Budget planning", "work")
        win = self.show()
        hits = self.store.search("budget")
        self.assertTrue(hits)
        win._search_var.set("budget")
        win._on_search_key()
        self._pump_until(lambda: win._search_hits)
        self.assertEqual(len(win._search_hits), len(hits))

    def test_search_runs_off_the_ui_thread_and_discards_stale_hits(self):
        self.store.create_thread("Budget planning", "work")
        win = self.show()
        win._search_var.set("budget")
        win._on_search_key()
        win._search_var.set("other")
        win._on_search_key()
        self._pump_until(lambda: self.rec.searches == ["budget", "other"])
        self._pump()
        self.assertEqual(win._search_gen, 2)
        self.assertEqual(win._search_hits, list(self.store.search("other")))


class StreamTests(_Base):
    def test_append_stream_updates_transcript_text(self):
        thread = self.store.create_thread("Stream", "work")
        win = self.show(thread.id)
        win.append_stream(thread.id, "partial answer")
        self._pump()
        self.assertEqual(win._stream_text.get(thread.id), "partial answer")

    def test_streaming_twenty_chunks_keeps_one_transcript_holder(self):
        thread = self.store.create_thread("Stream", "work")
        win = self.show(thread.id)
        for i in range(20):
            win.append_stream(thread.id, "chunk " + "x" * (i + 1))
            self._pump(3)
        self._pump()
        holders = [
            child for child in win._preview_col.winfo_children()
            if isinstance(child, tk.Frame)
        ]
        self.assertEqual(len(holders), 1)
        self.assertEqual(win._stream_text.get(thread.id), "chunk " + "x" * 20)


class SkeletonTests(_Base):
    def test_loading_skeleton_blocks_use_fraction_widths(self):
        thread = self.store.create_thread("Loading", "work")
        win = self.show(thread.id)
        win.set_status("loading")
        self._pump()
        rows = [c for c in win._preview_col.winfo_children()]
        self.assertTrue(rows)
        blocks = []
        for row in self._walk(win._preview_col):
            if hasattr(row, "_fraction"):
                blocks.append(row)
        self.assertEqual(len(blocks), 4)
        fractions = [b._fraction for b in blocks]
        self.assertEqual(fractions, [0.4, 0.9, 0.85, 0.7])
        for row in blocks:
            block = row._block
            self.assertNotEqual(block.pack_info().get("expand"), "1")
            self.assertGreater(block.winfo_reqwidth(), 0)
        widths = [b._block.winfo_reqwidth() for b in blocks]
        self.assertLess(widths[0], widths[1])
        self.assertLess(widths[3], widths[1])

    def _walk(self, widget):
        out = [widget]
        for child in widget.winfo_children():
            out.extend(self._walk(child))
        return out


class CompareVersionTests(_Base):
    def test_picking_compare_version_reruns_comparison(self):
        thread, artifact, version = self.make_thread_with_slides()
        self.store.add_version(artifact.id, "C:/fake/Q3 review v2.pptx", note="Restyled")
        self.store.add_version(artifact.id, "C:/fake/Q3 review v3.pptx", note="More")
        win = self.show(thread.id)
        win._toggle_compare()
        self._pump_until(lambda: win._comparison is not None)
        self.assertIsNotNone(win._comparison)
        versions = list(self.store.versions(artifact.id))
        self.assertEqual(len(versions), 3)
        win._set_compare_version("left", versions[0].id)
        self._pump_until(lambda: win._compare_left_id == versions[0].id and win._comparison is not None)
        self.assertEqual(win._compare_left_id, versions[0].id)
        self.assertEqual(win._compare_right_id, versions[-1].id)
        self.assertIsNotNone(win._comparison)

    def _pump_until(self, ready, n=200):
        for _ in range(n):
            try:
                self.root.update()
            except tk.TclError:
                return
            if ready():
                return
            time.sleep(0.005)



class SignalTests(_Base):
    def test_listen_shows_signal_and_esc_calls_stop(self):
        thread, artifact, version = self.make_thread_with_slides()
        win = self.show(thread.id)
        win.listen(level=0.6, words="hello there")
        self._pump()
        self.assertTrue(win._listening)
        self.assertTrue(win._signal.winfo_ismapped())
        win._on_escape(type("E", (), {})())
        self.assertEqual(self.rec.stop_listening, 1)
        self.assertFalse(win._listening)


class PreviewCompareTests(_Base):
    def _labels(self, widget):
        out = []
        try:
            if isinstance(widget, tk.Label):
                out.append(widget.cget("text"))
        except tk.TclError:
            pass
        for child in widget.winfo_children():
            out.extend(self._labels(child))
        return out

    def test_fake_compare_returns_real_changes(self):
        thread, artifact, version = self.make_thread_with_slides()
        self.store.add_version(artifact.id, "C:/fake/Q3 review v2.pptx", note="Restyled")
        versions = list(self.store.versions(artifact.id))
        comp = self.previewer.compare(versions[0].path, versions[-1].path)
        changed = [c for c in comp.changes if c.change == "changed"]
        added = [c for c in comp.changes if c.change == "added"]
        self.assertTrue(changed)
        self.assertEqual(changed[0].ref.index, 2)
        self.assertNotEqual(changed[0].before, changed[0].after)
        self.assertEqual(len(added), 1)

    def test_compare_view_shows_version_pickers_and_unit_chips(self):
        thread, artifact, version = self.make_thread_with_slides()
        self.store.add_version(artifact.id, "C:/fake/Q3 review v2.pptx", note="Restyled")
        win = self.show(thread.id)
        win._toggle_compare()
        self._pump_until(lambda: win._comparison is not None)
        texts = self._labels(win._preview_col)
        self.assertTrue(any(t.startswith("Before: v") for t in texts), texts)
        self.assertTrue(any(t.startswith("After: v") for t in texts), texts)
        self.assertIsNotNone(win._compare_selected_key)
        changed_keys = {c.ref.key for c in win._comparison.changes if c.change != "same"}
        self.assertIn(win._compare_selected_key, changed_keys)

    def test_selecting_changed_unit_chip_changes_diff(self):
        thread, artifact, version = self.make_thread_with_slides()
        self.store.add_version(artifact.id, "C:/fake/Q3 review v2.pptx", note="Restyled")
        win = self.show(thread.id)
        win._toggle_compare()
        self._pump_until(lambda: win._comparison is not None)
        changed = [c for c in win._comparison.changes if c.change != "same"]
        self.assertGreaterEqual(len(changed), 2)
        target = changed[-1].ref.key
        win._select_compare_unit(target)
        self._pump()
        self.assertEqual(win._compare_selected_key, target)

    def test_slide_stage_image_is_mapped(self):
        thread, artifact, version = self.make_thread_with_slides()
        win = self.show(thread.id)
        self._pump_until(lambda: win._preview is not None)
        win.select_unit("slide:2")
        self._pump()
        stage_photos = [k for k in win._photos if k == "stage"]
        self.assertTrue(stage_photos, "stage photo was not created")
        labels = self._image_labels(win._preview_col)
        self.assertTrue(labels, "no image label on the slide stage")
        mapped = [lbl for lbl in labels if lbl.winfo_ismapped()]
        self.assertTrue(mapped, "slide stage image label is not mapped (invisible)")

    def _image_labels(self, widget):
        out = []
        try:
            if isinstance(widget, tk.Label) and widget.cget("image"):
                out.append(widget)
        except tk.TclError:
            pass
        for child in widget.winfo_children():
            out.extend(self._image_labels(child))
        return out

    def test_compare_side_resolves_selected_unit(self):
        thread, artifact, version = self.make_thread_with_slides()
        self.store.add_version(artifact.id, "C:/fake/Q3 review v2.pptx", note="Restyled")
        win = self.show(thread.id)
        win._toggle_compare()
        self._pump_until(lambda: win._comparison is not None)
        # Select the changed slide 2: both sides must resolve to slide 2.
        win._select_compare_unit("slide:2")
        self._pump()
        left_unit = win._compare_side_unit(win._comparison.left)
        right_unit = win._compare_side_unit(win._comparison.right)
        self.assertIsNotNone(left_unit)
        self.assertIsNotNone(right_unit)
        self.assertEqual(left_unit.ref.key, "slide:2")
        self.assertEqual(right_unit.ref.key, "slide:2")
        # Select the added slide: neither side has a rendered unit for it, so
        # both fall back to the "not in this version" placeholder rather than
        # showing a misleading slide 1.
        added = [c for c in win._comparison.changes if c.change == "added"]
        self.assertTrue(added)
        win._select_compare_unit(added[0].ref.key)
        self._pump()
        self.assertIsNone(win._compare_side_unit(win._comparison.left))
        self.assertIsNone(win._compare_side_unit(win._comparison.right))

    def _pump_until(self, ready, n=200):
        for _ in range(n):
            try:
                self.root.update()
            except tk.TclError:
                return
            if ready():
                return
            time.sleep(0.005)


class EmptyStateTests(_Base):
    def _labels(self, widget):
        out = []
        try:
            if isinstance(widget, tk.Label):
                out.append(widget.cget("text"))
        except tk.TclError:
            pass
        for child in widget.winfo_children():
            out.extend(self._labels(child))
        return out

    def test_empty_state_hides_activity_column_and_heading(self):
        win = self.show()
        self.assertTrue(win._is_empty())
        self.assertFalse(win._conv_col.winfo_ismapped())
        self.assertNotIn("Activity", self._labels(win._conv_col))
        texts = self._labels(win._preview_col)
        self.assertIn("Summarize this deck", texts)
        self.assertIn("Make a chart of Q3 revenue", texts)
        self.assertIn("Fix the typos in my report", texts)

    def test_example_chip_fills_composer(self):
        win = self.show()
        win._fill_composer("Summarize this deck")
        self.assertEqual(win._composer_text_value(), "Summarize this deck")


class DocSheetTests(_Base):
    def _labels(self, widget):
        out = []
        try:
            if isinstance(widget, tk.Label):
                out.append(widget.cget("text"))
        except tk.TclError:
            pass
        for child in widget.winfo_children():
            out.extend(self._labels(child))
        return out

    def test_doc_renders_section_cards(self):
        thread = self.store.create_thread("Launch memo", "work")
        self.store.add_turn(thread.id, "user", "ask", "Tighten it")
        self.store.add_artifact(thread.id, "C:/fake/Launch memo.docx")
        win = self.show(thread.id)
        self._pump_until(lambda: win._preview is not None)
        texts = self._labels(win._preview_col)
        self.assertIn("Summary", texts)
        self.assertIn("Highlights", texts)
        self.assertIn("Risks", texts)

    def _pump_until(self, ready, n=200):
        for _ in range(n):
            try:
                self.root.update()
            except tk.TclError:
                return
            if ready():
                return
            time.sleep(0.005)


class CompactTests(_Base):
    def test_compact_show_task_and_hide(self):
        task = TaskRecord(
            id="c1", thread_id="x", goal="g", state="working", title="Working",
            started_at=time.time(), steps=(TaskStep("a", True),),
        )
        opened = []
        compact = CompactStatus(self.root, 1.0, lambda: opened.append(True), lambda: None)
        compact.show_task(task)
        self._pump()
        self.assertTrue(compact._top.winfo_exists())
        compact.hide()
        self._pump()


if __name__ == "__main__":
    unittest.main()
