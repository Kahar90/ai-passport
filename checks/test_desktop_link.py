"""Cross-lane contracts for Passport's opt-in Hermes Desktop path."""
import unittest
from unittest.mock import patch


class DesktopContract(unittest.TestCase):
    def test_talk(self):
        import passport
        with patch("bridge.hermes_command.find_hermes_command", return_value=["hermes"]):
            self.assertTrue(passport.hermes_desktop_installed())
        with patch("bridge.hermes_command.find_hermes_command", return_value=None):
            self.assertFalse(passport.hermes_desktop_installed())
