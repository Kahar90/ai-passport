import os
import stat
import tempfile
import time
import unittest
from pathlib import Path

from bridge.workspace_contract import TaskRecord, TaskStep
from bridge.workspace_store import SqliteWorkspaceStore


class _Clock:
    def __init__(self, start=1_000_000.0):
        self.now = start

    def __call__(self):
        return self.now

    def advance(self, seconds):
        self.now += seconds


class StoreTest(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name) / "workspace"
        self.clock = _Clock()

    def tearDown(self):
        self._tmp.cleanup()

    def _store(self, **kwargs):
        return SqliteWorkspaceStore(self.root, clock=self.clock, **kwargs)

    def _make_source(self, name="doc.txt", content=b"hello world"):
        src = Path(self._tmp.name) / name
        src.write_bytes(content)
        return src

    def test_restart_keeps_everything(self):
        store = self._store()
        thread = store.create_thread("Q3 review", "personal")
        store.add_turn(thread.id, "user", "ask", "summarize this")
        store.add_turn(thread.id, "assistant", "ask", "here is a summary")
        task = TaskRecord(
            id="task1",
            thread_id=thread.id,
            goal="do work",
            state="done",
            title="Work",
            started_at=self.clock.now,
            steps=(TaskStep("one", True), TaskStep("two", False)),
        )
        store.save_task(task)
        src = self._make_source()
        artifact, version = store.add_artifact(thread.id, str(src))
        edited = self._make_source("edited.txt", b"edited content")
        store.add_version(artifact.id, str(edited), note="edit")
        store.close()

        store2 = self._store()
        try:
            threads = store2.recent_threads()
            self.assertEqual([t.id for t in threads], [thread.id])
            turns = store2.turns(thread.id)
            self.assertEqual([t.text for t in turns], ["summarize this", "here is a summary"])
            tasks = store2.tasks(thread.id)
            self.assertEqual(len(tasks), 1)
            self.assertEqual(tasks[0].steps, (TaskStep("one", True), TaskStep("two", False)))
            arts = store2.artifacts(thread.id)
            self.assertEqual(len(arts), 1)
            versions = store2.versions(arts[0].id)
            self.assertEqual([v.number for v in versions], [1, 2])
            self.assertEqual(versions[0].origin, "original")
        finally:
            store2.close()

    def test_search_finds_turns_and_titles(self):
        store = self._store()
        try:
            t1 = store.create_thread("Budget planning", "personal")
            store.add_turn(t1.id, "user", "ask", "the quarterly revenue forecast")
            t2 = store.create_thread("Other", "personal")
            store.add_turn(t2.id, "user", "ask", "unrelated content")
            hits = store.search("revenue")
            self.assertEqual(len(hits), 1)
            self.assertEqual(hits[0].thread_id, t1.id)
            self.assertIn("revenue", hits[0].snippet.lower())
            title_hits = store.search("Budget")
            self.assertTrue(any(h.thread_id == t1.id for h in title_hits))
        finally:
            store.close()

    def test_search_excludes_deleted_and_offrecord(self):
        store = self._store()
        try:
            t1 = store.create_thread("Visible", "personal")
            store.add_turn(t1.id, "user", "ask", "needle text here")
            t2 = store.create_thread("Deleted", "personal")
            store.add_turn(t2.id, "user", "ask", "needle text here")
            store.delete_thread(t2.id)
            t3 = store.create_thread("Off", "temporary")
            store.add_turn(t3.id, "user", "ask", "needle text here")
            hits = store.search("needle")
            self.assertEqual([h.thread_id for h in hits], [t1.id])
        finally:
            store.close()

    def test_offrecord_leaves_no_db_row_and_temp_folder_gone(self):
        store = self._store()
        marker = "OFFRECORDUNIQUEMARKER12345"
        thread = store.create_thread("Secret", "temporary")
        store.add_turn(thread.id, "user", "ask", marker)
        src = self._make_source("secret.txt", marker.encode())
        store.add_artifact(thread.id, str(src))
        self.assertTrue(store.recent_threads())
        self.assertTrue(any(t.off_record for t in store.recent_threads()))
        store.close()

        db_bytes = b""
        for name in ("workspace.db", "workspace.db-wal", "workspace.db-shm"):
            p = self.root / name
            if p.exists():
                db_bytes += p.read_bytes()
        self.assertNotIn(marker.encode(), db_bytes)

    def test_offrecord_writes_no_copy_and_keeps_the_original(self):
        store = self._store()
        thread = store.create_thread("Secret", "temporary")
        src = self._make_source("secret.txt", b"data")
        artifact, version = store.add_artifact(thread.id, str(src))
        self.assertEqual(version.path, str(src))
        self.assertEqual(version.size, 4)
        self.assertEqual(list((self.root / "versions").iterdir()), [])
        edited = self._make_source("edited.txt", b"more data")
        version2 = store.add_version(artifact.id, str(edited))
        self.assertEqual(version2.path, str(edited))
        self.assertEqual(version2.number, 2)
        store.close()
        self.assertTrue(src.exists())
        self.assertEqual(src.read_bytes(), b"data")

    def test_purge_removes_copies_keeps_original(self):
        store = self._store()
        try:
            thread = store.create_thread("Work", "personal")
            src = self._make_source("orig.txt", b"original bytes")
            before_mtime = src.stat().st_mtime
            artifact, version = store.add_artifact(thread.id, str(src))
            edited = self._make_source("edit.txt", b"edited bytes")
            store.add_version(artifact.id, str(edited))
            copy_paths = [Path(v.path) for v in store.versions(artifact.id)]
            for p in copy_paths:
                self.assertTrue(p.exists())
            store.purge_thread(thread.id)
            for p in copy_paths:
                self.assertFalse(p.exists())
            self.assertTrue(src.exists())
            self.assertEqual(src.read_bytes(), b"original bytes")
            self.assertEqual(src.stat().st_mtime, before_mtime)
            self.assertEqual(store.turns(thread.id), [])
            self.assertEqual(store.artifacts(thread.id), [])
        finally:
            store.close()

    def test_source_never_modified(self):
        store = self._store()
        try:
            thread = store.create_thread("Work", "personal")
            src = self._make_source("orig.txt", b"pristine")
            before = (src.read_bytes(), src.stat().st_mtime)
            store.add_artifact(thread.id, str(src))
            after = (src.read_bytes(), src.stat().st_mtime)
            self.assertEqual(before, after)
        finally:
            store.close()

    def test_snapshot_is_read_only(self):
        store = self._store()
        try:
            thread = store.create_thread("Work", "personal")
            src = self._make_source("orig.txt", b"data")
            _artifact, version = store.add_artifact(thread.id, str(src))
            mode = os.stat(version.path).st_mode
            self.assertFalse(mode & stat.S_IWRITE)
        finally:
            store.close()

    def test_fts_and_like_give_same_hits(self):
        store_fts = SqliteWorkspaceStore(Path(self._tmp.name) / "fts", clock=self.clock, use_fts=True)
        store_like = SqliteWorkspaceStore(Path(self._tmp.name) / "like", clock=self.clock, use_fts=False)
        try:
            for store in (store_fts, store_like):
                t = store.create_thread("Alpha report", "personal")
                store.add_turn(t.id, "user", "ask", "the gamma value is high")
                t2 = store.create_thread("Beta", "personal")
                store.add_turn(t2.id, "user", "ask", "nothing here")

            def shape(hits):
                return sorted((h.thread_title, h.snippet) for h in hits)

            self.assertEqual(shape(store_fts.search("gamma")), shape(store_like.search("gamma")))
            self.assertEqual(shape(store_fts.search("Alpha")), shape(store_like.search("Alpha")))
            self.assertEqual(len(store_fts.search("gamma")), 1)
        finally:
            store_fts.close()
            store_like.close()

    def test_search_special_chars_do_not_raise(self):
        store = self._store()
        try:
            t = store.create_thread("Test", "personal")
            store.add_turn(t.id, "user", "ask", "some text")
            for q in ['"', "AND", "a*", "NEAR(", "foo:bar", "()"]:
                store.search(q)
        finally:
            store.close()

    def test_soft_delete_and_restore(self):
        store = self._store()
        try:
            t = store.create_thread("Temp", "personal")
            store.delete_thread(t.id)
            self.assertEqual(store.recent_threads(), [])
            self.assertEqual([x.id for x in store.recent_threads(include_deleted=True)], [t.id])
            self.assertTrue(store.get_thread(t.id).deleted)
            store.restore_thread(t.id)
            self.assertEqual([x.id for x in store.recent_threads()], [t.id])
        finally:
            store.close()

    def test_snippet_bounded(self):
        store = self._store()
        try:
            t = store.create_thread("Long", "personal")
            store.add_turn(t.id, "user", "ask", "x" * 500 + " needle " + "y" * 500)
            hits = store.search("needle")
            self.assertEqual(len(hits), 1)
            self.assertLessEqual(len(hits[0].snippet), 160)
        finally:
            store.close()

    def test_fts_backfill_after_reopen_from_like_mode(self):
        like_store = SqliteWorkspaceStore(self.root, clock=self.clock, use_fts=False)
        t = like_store.create_thread("Alpha report", "personal")
        like_store.add_turn(t.id, "user", "ask", "the gamma value")
        like_store.close()
        fts_store = SqliteWorkspaceStore(self.root, clock=self.clock, use_fts=True)
        try:
            self.assertEqual(len(fts_store.search("gamma")), 1)
            self.assertEqual(len(fts_store.search("Alpha")), 1)
        finally:
            fts_store.close()

    def test_fts_title_search_zero_turn_thread(self):
        store = self._store(use_fts=True)
        try:
            store.create_thread("Empty thread title", "personal")
            hits = store.search("Empty")
            self.assertEqual(len(hits), 1)
            self.assertEqual(hits[0].thread_title, "Empty thread title")
        finally:
            store.close()

    def test_search_returns_one_hit_per_thread(self):
        store = self._store(use_fts=True)
        try:
            t = store.create_thread("Many", "personal")
            for i in range(40):
                store.add_turn(t.id, "user", "ask", f"needle number {i}")
            t2 = store.create_thread("Other", "personal")
            store.add_turn(t2.id, "user", "ask", "needle here too")
            hits = store.search("needle")
            ids = [h.thread_id for h in hits]
            self.assertEqual(len(ids), len(set(ids)))
            self.assertEqual(set(ids), {t.id, t2.id})
        finally:
            store.close()


if __name__ == "__main__":
    unittest.main()
