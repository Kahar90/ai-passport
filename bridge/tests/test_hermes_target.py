import json
import os
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))

from bridge import hermes_target as ht


def _write(path: Path, obj) -> None:
    path.write_text(json.dumps(obj), encoding="utf-8")


class ResolveTargetTest(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.target = self.root / "target.json"
        self.focus = self.root / "focus.json"

    def tearDown(self):
        self._tmp.cleanup()

    def _pin(self, pinned="kestrel-123", profile="default", version=1):
        _write(self.target, {"version": version, "profile": profile, "pinned": pinned})

    def _focus_record(self, focused="kestrel-123", profile="default",
                      heartbeat=None, version=1):
        if heartbeat is None:
            heartbeat = time.time()
        _write(self.focus, {
            "version": version,
            "profile": profile,
            "focused": focused,
            "heartbeat": heartbeat,
        })

    def test_missing_pin_is_none(self):
        self.assertIsNone(ht.resolve_target(self.target, foreground=False))
        self.assertIsNone(ht.resolve_target(self.target, foreground=True))

    def test_valid_pin_not_foreground(self):
        self._pin()
        self.assertEqual(ht.resolve_target(self.target, foreground=False), "kestrel-123")

    def test_remote_profile_rejected(self):
        self._pin(profile="customer")
        self.assertIsNone(ht.resolve_target(self.target, foreground=False))

    def test_bad_version_rejected(self):
        self._pin(version=2)
        self.assertIsNone(ht.resolve_target(self.target, foreground=False))

    def test_invalid_pin_id_rejected(self):
        for bad in ("", None, 123, "x" * (ht.MAX_ID_LEN + 1), "bad\nid"):
            self._pin(pinned=bad)
            self.assertIsNone(ht.resolve_target(self.target, foreground=False), bad)

    def test_corrupt_json_is_none(self):
        self.target.write_text("{not json", encoding="utf-8")
        self.assertIsNone(ht.resolve_target(self.target, foreground=False))

    def test_non_object_json_is_none(self):
        self.target.write_text("[1,2,3]", encoding="utf-8")
        self.assertIsNone(ht.resolve_target(self.target, foreground=False))

    def test_foreground_requires_fresh_focus(self):
        self._pin()
        # No focus file at all -> None while foreground.
        self.assertIsNone(ht.resolve_target(self.target, foreground=True))

    def test_foreground_fresh_focus_returns_focused(self):
        self._pin(pinned="kestrel-123")
        self._focus_record(focused="kestrel-999")
        self.assertEqual(ht.resolve_target(self.target, foreground=True), "kestrel-999")

    def test_foreground_stale_focus_is_none(self):
        self._pin()
        self._focus_record(heartbeat=time.time() - (ht.FOCUS_MAX_AGE_S + 5))
        self.assertIsNone(ht.resolve_target(self.target, foreground=True))

    def test_foreground_future_focus_is_none(self):
        self._pin()
        self._focus_record(heartbeat=time.time() + (ht.FOCUS_MAX_SKEW_S + 5))
        self.assertIsNone(ht.resolve_target(self.target, foreground=True))

    def test_foreground_remote_focus_rejected(self):
        self._pin()
        self._focus_record(profile="customer")
        self.assertIsNone(ht.resolve_target(self.target, foreground=True))

    def test_foreground_bad_focus_version_rejected(self):
        self._pin()
        self._focus_record(version=2)
        self.assertIsNone(ht.resolve_target(self.target, foreground=True))

    def test_foreground_invalid_focused_id_rejected(self):
        self._pin()
        self._focus_record(focused="")
        self.assertIsNone(ht.resolve_target(self.target, foreground=True))

    def test_foreground_bad_heartbeat_type_rejected(self):
        self._pin()
        _write(self.focus, {
            "version": 1, "profile": "default",
            "focused": "kestrel-123", "heartbeat": "soon",
        })
        self.assertIsNone(ht.resolve_target(self.target, foreground=True))

    def test_minimized_uses_pin_even_with_stale_focus(self):
        self._pin(pinned="kestrel-123")
        self._focus_record(focused="kestrel-999",
                           heartbeat=time.time() - (ht.FOCUS_MAX_AGE_S + 5))
        self.assertEqual(ht.resolve_target(self.target, foreground=False), "kestrel-123")

    def test_foreground_detected_when_none(self):
        self._pin()
        with mock.patch.object(ht, "_detect_foreground", return_value=False):
            self.assertEqual(ht.resolve_target(self.target), "kestrel-123")
        with mock.patch.object(ht, "_detect_foreground", return_value=True):
            self.assertIsNone(ht.resolve_target(self.target))

    def test_default_path_points_at_vault(self):
        with mock.patch.dict(os.environ, {"APPDATA": str(self.root)}):
            expected = (self.root / "Hermes" / "plugin-files" / "data"
                        / "passport-voice" / "target.json")
            self.assertEqual(ht.default_path(), expected)

    def test_detect_foreground_never_raises(self):
        # On any platform this must return a bool, never throw.
        self.assertIsInstance(ht._detect_foreground(), bool)


if __name__ == "__main__":
    unittest.main()
