import tempfile
import unittest
from pathlib import Path

from bridge.workspace_context import build_followup_context
from bridge.workspace_contract import UnitRef
from bridge.workspace_store import SqliteWorkspaceStore


class _Clock:
    def __init__(self, start=1_000_000.0):
        self.now = start

    def __call__(self):
        return self.now

    def advance(self, seconds):
        self.now += seconds


class ContextTest(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name) / "workspace"
        self.clock = _Clock()
        self.store = SqliteWorkspaceStore(self.root, clock=self.clock)

    def tearDown(self):
        self.store.close()
        self._tmp.cleanup()

    def _source(self, name="doc.txt", content=b"data"):
        src = Path(self._tmp.name) / name
        src.write_bytes(content)
        return src

    def test_includes_turns_older_than_one_hour(self):
        thread = self.store.create_thread("Work", "personal")
        self.store.add_turn(thread.id, "user", "ask", "old request about budgets")
        self.store.add_turn(thread.id, "assistant", "ask", "old answer about budgets")
        self.clock.advance(3600 * 5)
        text = build_followup_context(self.store, thread.id, "new question")
        self.assertIn("old request about budgets", text)
        self.assertIn("old answer about budgets", text)
        self.assertTrue(text.startswith("new question"))

    def test_two_threads_never_leak(self):
        t1 = self.store.create_thread("One", "personal")
        self.store.add_turn(t1.id, "user", "ask", "secret from thread one")
        t2 = self.store.create_thread("Two", "personal")
        self.store.add_turn(t2.id, "user", "ask", "content from thread two")
        text = build_followup_context(self.store, t1.id, "follow up")
        self.assertIn("secret from thread one", text)
        self.assertNotIn("content from thread two", text)

    def test_trimming_keeps_newest_and_bounded(self):
        thread = self.store.create_thread("Work", "personal")
        for i in range(50):
            self.store.add_turn(thread.id, "user", "ask", f"old turn number {i} " + "x" * 50)
        self.store.add_turn(thread.id, "user", "ask", "the newest request")
        text = build_followup_context(self.store, thread.id, "new", max_chars=400)
        self.assertLessEqual(len(text), 400)
        self.assertIn("the newest request", text)
        self.assertNotIn("old turn number 0 ", text)

    def test_target_unit_line_present(self):
        thread = self.store.create_thread("Work", "personal")
        ref = UnitRef("slide", 3, "Revenue")
        text = build_followup_context(
            self.store, thread.id, "change it", target_unit=ref
        )
        self.assertIn('Apply the change to slide 3 ("Revenue") only.', text)

    def test_artifact_latest_version_and_source(self):
        thread = self.store.create_thread("Work", "personal")
        src = self._source("orig.txt", b"original")
        artifact, _v1 = self.store.add_artifact(thread.id, str(src))
        edited = self._source("edited.txt", b"edited")
        v2 = self.store.add_version(artifact.id, str(edited))
        text = build_followup_context(self.store, thread.id, "update it")
        self.assertIn(artifact.name, text)
        self.assertIn(v2.path, text)
        self.assertIn(str(src), text)
        self.assertIn("Do not overwrite the original file", text)

    def test_chosen_artifact_by_id(self):
        thread = self.store.create_thread("Work", "personal")
        src_a = self._source("a.txt", b"a")
        art_a, _ = self.store.add_artifact(thread.id, str(src_a))
        src_b = self._source("b.txt", b"b")
        art_b, _ = self.store.add_artifact(thread.id, str(src_b))
        text = build_followup_context(
            self.store, thread.id, "work on a", artifact_id=art_a.id
        )
        self.assertIn(art_a.name, text)
        self.assertNotIn(art_b.name, text)

    def test_bounded_with_artifact_and_unit(self):
        thread = self.store.create_thread("Work", "personal")
        for i in range(50):
            self.store.add_turn(thread.id, "user", "ask", f"old turn {i} " + "z" * 60)
        src = self._source("orig.txt", b"original")
        artifact, _ = self.store.add_artifact(thread.id, str(src))
        ref = UnitRef("slide", 2, "Title")
        text = build_followup_context(
            self.store, thread.id, "new", target_unit=ref, max_chars=600
        )
        self.assertLessEqual(len(text), 600)
        self.assertIn(artifact.name, text)
        self.assertIn("Apply the change to slide 2", text)


if __name__ == "__main__":
    unittest.main()
