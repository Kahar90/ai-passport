import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))

from bridge import hermes_command as he


class FindHermesCommandTests(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="hermes-cmd-"))
        self.addCleanup(self._cleanup)
        self.root = self.tmp / "hermes"
        (self.root / "bin").mkdir(parents=True)
        self.launcher = self.root / "bin" / "hermes.exe"
        self.launcher.write_text("", encoding="utf-8")

    def _cleanup(self):
        import shutil

        shutil.rmtree(self.tmp, ignore_errors=True)

    def _make_venv(self, install, env, mtime):
        env_dir = self.root / "installs" / install / "environments" / env
        python = env_dir / "venv" / "Scripts" / "python.exe"
        python.parent.mkdir(parents=True)
        python.write_text("", encoding="utf-8")
        marker = env_dir / "workspace" / "hermes_cli" / "__init__.py"
        marker.parent.mkdir(parents=True)
        marker.write_text("", encoding="utf-8")
        os.utime(python, (mtime, mtime))
        return python

    def test_venv_found_returns_module_command(self):
        python = self._make_venv("i1", "e1", 1000.0)
        with mock.patch.object(he.shutil, "which", return_value=str(self.launcher)), \
                mock.patch.dict(os.environ, {"LOCALAPPDATA": ""}):
            command = he.find_hermes_command()
        self.assertEqual(command, [str(python), "-m", "hermes_cli.main", "acp"])

    def test_two_venvs_pick_newest(self):
        self._make_venv("i1", "e1", 1000.0)
        newest = self._make_venv("i2", "e2", 2000.0)
        with mock.patch.object(he.shutil, "which", return_value=str(self.launcher)), \
                mock.patch.dict(os.environ, {"LOCALAPPDATA": ""}):
            command = he.find_hermes_command()
        self.assertEqual(command, [str(newest), "-m", "hermes_cli.main", "acp"])

    def test_no_venv_falls_back_to_launcher(self):
        with mock.patch.object(he.shutil, "which", return_value=str(self.launcher)), \
                mock.patch.dict(os.environ, {"LOCALAPPDATA": ""}):
            command = he.find_hermes_command()
        self.assertEqual(command, [str(self.launcher), "acp"])

    def test_no_launcher_returns_none(self):
        with mock.patch.object(he.shutil, "which", return_value=None), \
                mock.patch.dict(os.environ, {"LOCALAPPDATA": str(self.tmp / "empty")}):
            command = he.find_hermes_command()
        self.assertIsNone(command)

    def test_localappdata_launcher_used(self):
        with mock.patch.object(he.shutil, "which", return_value=None), \
                mock.patch.dict(os.environ, {"LOCALAPPDATA": str(self.tmp)}):
            command = he.find_hermes_command()
        self.assertEqual(command, [str(self.launcher), "acp"])

    def test_desktop_alias_on_path_still_finds_local_venv(self):
        python = self._make_venv("i1", "e1", 1000.0)
        alias_dir = self.tmp / "Microsoft" / "WindowsApps"
        alias_dir.mkdir(parents=True)
        alias = alias_dir / "hermes.exe"
        alias.write_text("", encoding="utf-8")
        with mock.patch.object(he.shutil, "which", return_value=str(alias)), \
                mock.patch.dict(os.environ, {"LOCALAPPDATA": str(self.tmp)}):
            command = he.find_hermes_command()
        self.assertEqual(command, [str(python), "-m", "hermes_cli.main", "acp"])

    def test_desktop_alias_without_any_venv_uses_alias(self):
        alias_dir = self.tmp / "Microsoft" / "WindowsApps"
        alias_dir.mkdir(parents=True)
        alias = alias_dir / "hermes.exe"
        alias.write_text("", encoding="utf-8")
        with mock.patch.object(he.shutil, "which", return_value=str(alias)), \
                mock.patch.dict(os.environ, {"LOCALAPPDATA": str(self.tmp)}):
            command = he.find_hermes_command()
        self.assertEqual(command, [str(alias), "acp"])

    def test_configured_path_returns_path_command(self):
        configured = self.tmp / "custom-hermes.exe"
        configured.write_text("", encoding="utf-8")
        command = he.find_hermes_command(str(configured))
        self.assertEqual(command, [str(configured), "acp"])


if __name__ == "__main__":
    unittest.main()
