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

    def test_missing_pin_is_passport_chat(self):
        self.assertEqual(ht.resolve_target(self.target, foreground=False), ht.PASSPORT_CHAT)
        self.assertEqual(ht.resolve_target(self.target, foreground=True), ht.PASSPORT_CHAT)

    def test_valid_pin_not_foreground(self):
        self._pin()
        self.assertEqual(ht.resolve_target(self.target, foreground=False), "kestrel-123")

    def test_remote_profile_rejected(self):
        self._pin(profile="customer")
        self.assertEqual(ht.resolve_target(self.target, foreground=False), ht.PASSPORT_CHAT)

    def test_bad_version_rejected(self):
        self._pin(version=2)
        self.assertEqual(ht.resolve_target(self.target, foreground=False), ht.PASSPORT_CHAT)

    def test_invalid_pin_id_rejected(self):
        for bad in ("", None, 123, "x" * (ht.MAX_ID_LEN + 1), "bad\nid"):
            self._pin(pinned=bad)
            self.assertEqual(
                ht.resolve_target(self.target, foreground=False), ht.PASSPORT_CHAT, bad
            )

    def test_corrupt_json_is_passport_chat(self):
        self.target.write_text("{not json", encoding="utf-8")
        self.assertEqual(ht.resolve_target(self.target, foreground=False), ht.PASSPORT_CHAT)

    def test_non_object_json_is_passport_chat(self):
        self.target.write_text("[1,2,3]", encoding="utf-8")
        self.assertEqual(ht.resolve_target(self.target, foreground=False), ht.PASSPORT_CHAT)

    def test_foreground_requires_fresh_focus(self):
        self._pin()
        # No focus file at all -> falls back to the pin while foreground.
        self.assertEqual(ht.resolve_target(self.target, foreground=True), "kestrel-123")

    def test_foreground_fresh_focus_returns_focused(self):
        self._pin(pinned="kestrel-123")
        self._focus_record(focused="kestrel-999")
        self.assertEqual(ht.resolve_target(self.target, foreground=True), "kestrel-999")

    def test_foreground_stale_focus_falls_back_to_pin(self):
        self._pin()
        self._focus_record(heartbeat=time.time() - (ht.FOCUS_MAX_AGE_S + 5))
        self.assertEqual(ht.resolve_target(self.target, foreground=True), "kestrel-123")

    def test_foreground_future_focus_falls_back_to_pin(self):
        self._pin()
        self._focus_record(heartbeat=time.time() + (ht.FOCUS_MAX_SKEW_S + 5))
        self.assertEqual(ht.resolve_target(self.target, foreground=True), "kestrel-123")

    def test_foreground_remote_focus_rejected(self):
        self._pin()
        self._focus_record(profile="customer")
        self.assertEqual(ht.resolve_target(self.target, foreground=True), "kestrel-123")

    def test_foreground_bad_focus_version_rejected(self):
        self._pin()
        self._focus_record(version=2)
        self.assertEqual(ht.resolve_target(self.target, foreground=True), "kestrel-123")

    def test_foreground_invalid_focused_id_rejected(self):
        self._pin()
        self._focus_record(focused="")
        self.assertEqual(ht.resolve_target(self.target, foreground=True), "kestrel-123")

    def test_foreground_bad_heartbeat_type_rejected(self):
        self._pin()
        _write(self.focus, {
            "version": 1, "profile": "default",
            "focused": "kestrel-123", "heartbeat": "soon",
        })
        self.assertEqual(ht.resolve_target(self.target, foreground=True), "kestrel-123")

    def test_foreground_focus_without_pin_returns_focus(self):
        self._focus_record(focused="kestrel-999")
        self.assertEqual(ht.resolve_target(self.target, foreground=True), "kestrel-999")

    def test_foreground_bad_focus_no_pin_is_passport_chat(self):
        self._focus_record(profile="customer")
        self.assertEqual(ht.resolve_target(self.target, foreground=True), ht.PASSPORT_CHAT)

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
            self.assertEqual(ht.resolve_target(self.target), "kestrel-123")

    def test_default_path_points_at_vault(self):
        with mock.patch.dict(os.environ, {"APPDATA": str(self.root)}):
            expected = (self.root / "Hermes" / "plugin-files" / "data"
                        / "passport-voice" / "target.json")
            self.assertEqual(ht.default_path(), expected)

    def test_detect_foreground_never_raises(self):
        # On any platform this must return a bool, never throw.
        self.assertIsInstance(ht._detect_foreground(), bool)

    def test_default_plugin_source_exists_in_repo(self):
        self.assertTrue(ht.default_plugin_source().is_file())

    def test_default_plugin_target_is_hermes_home_desktop_plugins(self):
        with mock.patch.dict(os.environ, {"LOCALAPPDATA": str(self.root)}):
            self.assertEqual(
                ht.default_plugin_target(),
                self.root / "hermes" / "desktop-plugins" / "passport-voice" / "plugin.js",
            )

    def test_ensure_plugin_installed_copies_and_updates(self):
        source = self.root / "plugin.js"
        target = self.root / "hermes" / "desktop-plugins" / "passport-voice" / "plugin.js"
        source.write_text("export default { id: 'passport-voice' }\n", encoding="utf-8")
        installed = ht.ensure_plugin_installed(source, target)
        self.assertEqual(installed, target)
        self.assertEqual(target.read_text(encoding="utf-8"), source.read_text(encoding="utf-8"))
        first_mtime = target.stat().st_mtime_ns
        time.sleep(0.01)
        ht.ensure_plugin_installed(source, target)
        self.assertEqual(target.stat().st_mtime_ns, first_mtime)
        source.write_text("export default { id: 'passport-voice', v: 2 }\n", encoding="utf-8")
        ht.ensure_plugin_installed(source, target)
        self.assertIn("v: 2", target.read_text(encoding="utf-8"))

    def test_ensure_plugin_installed_missing_source_raises(self):
        source = self.root / "missing.js"
        target = self.root / "installed" / "plugin.js"
        with self.assertRaises(OSError):
            ht.ensure_plugin_installed(source, target)
        self.assertFalse(target.exists())


if __name__ == "__main__":
    unittest.main()
