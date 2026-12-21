"""Cross-lane contracts for Passport's opt-in Hermes Desktop path."""
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch


class DesktopContract(unittest.TestCase):
    def test_pin(self):
        from bridge.hermes_target import resolve_target, PASSPORT_CHAT
        with tempfile.TemporaryDirectory() as root:
            path = Path(root) / "target.json"
            self.assertEqual(resolve_target(path, foreground=False), PASSPORT_CHAT)
            record = {"version": 1, "profile": "default", "pinned": "kestrel-123"}
            path.write_text(json.dumps(record), encoding="utf-8")
            self.assertEqual(resolve_target(path, foreground=False), "kestrel-123")
            record["profile"] = "customer"
            path.write_text(json.dumps(record), encoding="utf-8")
            self.assertEqual(resolve_target(path, foreground=False), PASSPORT_CHAT)

    def test_wire(self):
        from bridge.hermes_gateway import DesktopGateway, GatewayError
        with patch("subprocess.run", side_effect=AssertionError("no discovery on invalid input")):
            client = DesktopGateway()
            try:
                for target, words in [("", "test"), ("kestrel-123", " ")]:
                    with self.assertRaises(GatewayError):
                        client.ask(target, words)
            finally:
                client.close()

    def test_talk(self):
        import passport
        with patch("bridge.hermes_command.find_hermes_command", return_value=["hermes"]):
            self.assertTrue(passport.hermes_desktop_installed())
        with patch("bridge.hermes_command.find_hermes_command", return_value=None):
            self.assertFalse(passport.hermes_desktop_installed())
