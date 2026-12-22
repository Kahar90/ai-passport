import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))

from bridge.install import (
    EXE_NAME,
    RUN_VALUE_NAME,
    SHORTCUT_NAME,
    InstallError,
    Registry,
    clear_start_at_signin,
    copy_exe,
    create_shortcut,
    install,
    install_dir,
    installed_exe,
    is_installed,
    run_command,
    running_exe,
    set_start_at_signin,
    start_menu_shortcut,
    uninstall,
    update_install,
)


class FakeRegistry:
    def __init__(
        self,
        value=None,
        *,
        get_error=None,
        set_error=None,
        clear_error=None,
    ):
        self.values = {}
        if value is not None:
            self.values[RUN_VALUE_NAME] = value
        self.get_error = get_error
        self.set_error = set_error
        self.clear_error = clear_error
        self.calls = []

    def get_run(self, name=RUN_VALUE_NAME):
        self.calls.append(("get", name))
        if self.get_error is not None:
            raise self.get_error
        return self.values.get(name)

    def set_run(self, name, value):
        self.calls.append(("set", name, value))
        if self.set_error is not None:
            raise self.set_error
        self.values[name] = value

    def clear_run(self, name=RUN_VALUE_NAME):
        self.calls.append(("clear", name))
        if self.clear_error is not None:
            raise self.clear_error
        if name in self.values:
            del self.values[name]
            return True
        return False


class FakeKey:
    def __init__(self, parent):
        self.parent = parent

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc, tb):
        return False


class FakeWinreg:
    HKEY_CURRENT_USER = object()
    KEY_READ = 1
    KEY_SET_VALUE = 2
    REG_SZ = 1

    def __init__(
        self,
        values=None,
        *,
        open_error=None,
        create_error=None,
        set_error=None,
        delete_error=None,
    ):
        self.values = dict(values or {})
        self.open_error = open_error
        self.create_error = create_error
        self.set_error = set_error
        self.delete_error = delete_error
        self.calls = []

    def OpenKey(self, root, path, reserved, access):
        self.calls.append(("open", path, access))
        if self.open_error is not None:
            raise self.open_error
        return FakeKey(self)

    def CreateKeyEx(self, root, path, reserved, access):
        self.calls.append(("create", path, access))
        if self.create_error is not None:
            raise self.create_error
        return FakeKey(self)

    def QueryValueEx(self, key, name):
        self.calls.append(("query", name))
        if name not in self.values:
            raise FileNotFoundError(name)
        return self.values[name], self.REG_SZ

    def SetValueEx(self, key, name, reserved, kind, value):
        self.calls.append(("set", name, kind, value))
        if self.set_error is not None:
            raise self.set_error
        self.values[name] = value

    def DeleteValue(self, key, name):
        self.calls.append(("delete", name))
        if self.delete_error is not None:
            raise self.delete_error
        if name not in self.values:
            raise FileNotFoundError(name)
        del self.values[name]


def make_env(root: Path):
    return {
        "LOCALAPPDATA": str(root / "Local"),
        "APPDATA": str(root / "Roaming"),
    }


def write_file(path: Path, data=b"MZfake-exe"):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(data)
    return path


class PathAndCommandTests(unittest.TestCase):
    def test_paths_follow_windows_layout(self):
        env = {
            "LOCALAPPDATA": r"C:\Users\me\AppData\Local",
            "APPDATA": r"C:\Users\me\AppData\Roaming",
        }
        self.assertEqual(
            install_dir(env),
            Path(r"C:\Users\me\AppData\Local") / "Programs" / "Passport",
        )
        self.assertEqual(
            installed_exe(env),
            Path(r"C:\Users\me\AppData\Local")
            / "Programs"
            / "Passport"
            / EXE_NAME,
        )
        self.assertEqual(
            start_menu_shortcut(env),
            Path(r"C:\Users\me\AppData\Roaming")
            / "Microsoft"
            / "Windows"
            / "Start Menu"
            / "Programs"
            / SHORTCUT_NAME,
        )

    def test_paths_fall_back_to_home(self):
        home = Path(r"C:\Home")
        with mock.patch("bridge.install.Path.home", return_value=home):
            self.assertEqual(
                install_dir({}),
                home / "AppData" / "Local" / "Programs" / "Passport",
            )
            self.assertEqual(
                start_menu_shortcut({}),
                home
                / "AppData"
                / "Roaming"
                / "Microsoft"
                / "Windows"
                / "Start Menu"
                / "Programs"
                / SHORTCUT_NAME,
            )

    def test_run_command_quotes_path(self):
        exe = Path(r"C:\Program Files\Passport\Passport.exe")
        self.assertEqual(run_command(exe), f'"{exe}"')

    def test_running_exe_requires_frozen_process(self):
        with mock.patch.object(sys, "frozen", False, create=True):
            self.assertIsNone(running_exe())
        exe = Path(r"C:\Apps\Passport.exe")
        with mock.patch.object(sys, "frozen", True, create=True), mock.patch.object(
            sys, "executable", str(exe)
        ):
            self.assertEqual(running_exe(), exe)
        with mock.patch.object(sys, "frozen", True, create=True), mock.patch.object(
            sys, "executable", ""
        ):
            self.assertIsNone(running_exe())


class CopyExeTests(unittest.TestCase):
    def test_copy_is_atomic_and_skips_identical_file(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            source = write_file(root / "source" / "Passport.exe", b"version-1")
            target = root / "Local" / "Programs" / "Passport" / "Passport.exe"
            temp = target.with_name(target.name + ".tmp")

            self.assertTrue(copy_exe(source, target))
            self.assertEqual(target.read_bytes(), b"version-1")
            self.assertFalse(temp.exists())

            self.assertFalse(copy_exe(source, target))
            self.assertEqual(target.read_bytes(), b"version-1")

            source.write_bytes(b"version-2")
            self.assertTrue(copy_exe(source, target))
            self.assertEqual(target.read_bytes(), b"version-2")
            self.assertFalse(temp.exists())

    def test_copy_removes_stale_temp_and_accepts_same_file(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            source = write_file(root / "source" / "Passport.exe", b"payload")
            target = root / "target" / "Passport.exe"
            temp = target.with_name(target.name + ".tmp")
            temp.parent.mkdir(parents=True)
            temp.write_bytes(b"stale")

            self.assertTrue(copy_exe(source, target))
            self.assertEqual(target.read_bytes(), b"payload")
            self.assertFalse(temp.exists())
            self.assertFalse(copy_exe(source, source))
            self.assertEqual(source.read_bytes(), b"payload")

    def test_copy_rejects_missing_directory_and_empty_source(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            target = root / "target" / "Passport.exe"
            with self.assertRaises(InstallError):
                copy_exe(root / "missing.exe", target)
            with self.assertRaises(InstallError):
                copy_exe(root, target)
            empty = write_file(root / "empty.exe", b"")
            with self.assertRaises(InstallError):
                copy_exe(empty, target)
            self.assertFalse(target.exists())


class RegistryWrapperTests(unittest.TestCase):
    def test_set_and_clear_start_at_signin(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            exe = write_file(root / "Passport.exe")
            registry = FakeRegistry()

            set_start_at_signin(exe, registry=registry)
            self.assertEqual(registry.values[RUN_VALUE_NAME], run_command(exe))
            self.assertTrue(clear_start_at_signin(registry=registry))
            self.assertFalse(clear_start_at_signin(registry=registry))

    def test_set_start_at_signin_uses_installed_exe(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            env = make_env(root)
            registry = FakeRegistry()
            with self.assertRaises(InstallError):
                set_start_at_signin(env=env, registry=registry)
            target = write_file(installed_exe(env))
            set_start_at_signin(env=env, registry=registry)
            self.assertEqual(registry.values[RUN_VALUE_NAME], run_command(target))

    def test_registry_wrapper_errors_are_install_errors(self):
        with tempfile.TemporaryDirectory() as tmp:
            exe = write_file(Path(tmp) / "Passport.exe")
            with self.assertRaises(InstallError):
                set_start_at_signin(
                    exe, registry=FakeRegistry(set_error=RuntimeError("denied"))
                )
            with self.assertRaises(InstallError):
                clear_start_at_signin(
                    registry=FakeRegistry(clear_error=RuntimeError("denied"))
                )
            with self.assertRaises(InstallError):
                clear_start_at_signin(
                    registry=FakeRegistry(clear_error=InstallError("custom"))
                )

    def test_registry_class_reads_and_writes_fake_winreg(self):
        fake = FakeWinreg()
        registry = Registry(winreg_module=fake)
        self.assertIsNone(registry.get_run())
        registry.set_run(RUN_VALUE_NAME, '"C:\\Passport.exe"')
        self.assertEqual(fake.values[RUN_VALUE_NAME], '"C:\\Passport.exe"')
        self.assertEqual(registry.get_run(), '"C:\\Passport.exe"')
        self.assertTrue(registry.clear_run())
        self.assertFalse(registry.clear_run())

        non_string = Registry(
            winreg_module=FakeWinreg({RUN_VALUE_NAME: 123})
        )
        self.assertIsNone(non_string.get_run())

        missing_delete = Registry(
            winreg_module=FakeWinreg(delete_error=FileNotFoundError("missing"))
        )
        self.assertFalse(missing_delete.clear_run())

    def test_registry_class_wraps_os_errors(self):
        with self.assertRaises(InstallError):
            Registry(
                winreg_module=FakeWinreg(open_error=PermissionError("denied"))
            ).get_run()
        with self.assertRaises(InstallError):
            Registry(
                winreg_module=FakeWinreg(create_error=PermissionError("denied"))
            ).set_run(RUN_VALUE_NAME, '"C:\\Passport.exe"')
        with self.assertRaises(InstallError):
            Registry(
                winreg_module=FakeWinreg(delete_error=PermissionError("denied"))
            ).clear_run()
        with self.assertRaises(InstallError):
            Registry(winreg_module=FakeWinreg()).set_run(RUN_VALUE_NAME, "")

    def test_registry_default_rejects_non_windows(self):
        with mock.patch.object(os, "name", "posix"):
            with self.assertRaises(InstallError):
                Registry()


class ShortcutTests(unittest.TestCase):
    def test_create_shortcut_builds_command_and_environment(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            exe = root / "dir with spaces" / "Passport.exe"
            shortcut = root / "Start Menu" / "Passport.lnk"
            captured = {}

            def runner(command, **kwargs):
                captured["command"] = command
                captured["kwargs"] = kwargs
                return SimpleNamespace(returncode=0)

            create_shortcut(exe, shortcut, run=runner)

            self.assertTrue(shortcut.parent.is_dir())
            command = captured["command"]
            self.assertIn("-NoProfile", command)
            self.assertIn("-NonInteractive", command)
            self.assertIn("WScript.Shell", command[-1])
            self.assertIn("$env:PASSPORT_LNK_PATH", command[-1])
            kwargs = captured["kwargs"]
            env = kwargs["env"]
            self.assertEqual(env["PASSPORT_LNK_PATH"], str(shortcut))
            self.assertEqual(env["PASSPORT_LNK_TARGET"], str(exe))
            self.assertEqual(env["PASSPORT_LNK_WORKDIR"], str(exe.parent))
            self.assertEqual(env["PASSPORT_LNK_ICON"], f"{exe},0")
            self.assertFalse(kwargs["shell"])
            self.assertEqual(kwargs["timeout"], 30.0)
            self.assertIs(kwargs["stdout"], subprocess.DEVNULL)
            self.assertIs(kwargs["stdin"], subprocess.DEVNULL)
            self.assertIs(kwargs["stderr"], subprocess.PIPE)

    def test_create_shortcut_failures_raise_install_error(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            exe = root / "Passport.exe"
            shortcut = root / "Passport.lnk"

            def nonzero(command, **kwargs):
                return SimpleNamespace(returncode=1)

            def timeout(command, **kwargs):
                raise subprocess.TimeoutExpired(command, 30)

            def os_error(command, **kwargs):
                raise OSError("missing powershell")

            def other_error(command, **kwargs):
                raise RuntimeError("boom")

            for runner in (nonzero, timeout, os_error, other_error):
                with self.assertRaises(InstallError):
                    create_shortcut(exe, shortcut, run=runner)

            called = []
            with self.assertRaises(InstallError):
                create_shortcut(
                    exe,
                    root / "Passport.tmp",
                    run=lambda *a, **k: called.append(1),
                )
            self.assertEqual(called, [])


class InstallTests(unittest.TestCase):
    def test_install_writes_files_registry_and_is_idempotent(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            env = make_env(root)
            source = write_file(root / "download" / "Passport.exe", b"payload")
            registry = FakeRegistry()
            shortcut_calls = []

            def write_shortcut(exe, path):
                shortcut_calls.append((exe, path))
                path.write_bytes(b"lnk:" + str(exe).encode())

            target = install(
                source,
                env=env,
                registry=registry,
                shortcut_creator=write_shortcut,
            )
            shortcut = start_menu_shortcut(env)

            self.assertEqual(target, installed_exe(env))
            self.assertEqual(target.read_bytes(), b"payload")
            self.assertTrue(shortcut.is_file())
            self.assertEqual(shortcut.read_bytes(), b"lnk:" + str(target).encode())
            self.assertEqual(registry.values[RUN_VALUE_NAME], run_command(target))
            self.assertEqual(len(shortcut_calls), 1)
            self.assertEqual(shortcut_calls[0][0], target)
            shortcut_temp = shortcut.with_name("Passport.tmp.lnk")
            self.assertEqual(shortcut_calls[0][1], shortcut_temp)
            self.assertTrue(str(shortcut_calls[0][1]).endswith(".lnk"))
            self.assertTrue(is_installed(env=env, registry=registry))
            self.assertFalse(target.with_name(target.name + ".tmp").exists())
            self.assertFalse(shortcut_temp.exists())

            again = install(
                source,
                env=env,
                registry=registry,
                shortcut_creator=write_shortcut,
            )
            self.assertEqual(again, target)
            self.assertEqual(len(shortcut_calls), 2)
            self.assertEqual(target.read_bytes(), b"payload")
            self.assertTrue(is_installed(env=env, registry=registry))

    def test_install_updates_changed_source(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            env = make_env(root)
            source = write_file(root / "Passport.exe", b"old")
            registry = FakeRegistry()

            def write_shortcut(exe, path):
                path.write_bytes(b"shortcut")

            install(
                source,
                env=env,
                registry=registry,
                shortcut_creator=write_shortcut,
            )
            target = installed_exe(env)
            source.write_bytes(b"new")
            install(
                source,
                env=env,
                registry=registry,
                shortcut_creator=write_shortcut,
            )
            self.assertEqual(target.read_bytes(), b"new")
            self.assertTrue(is_installed(env=env, registry=registry))

    def test_update_install_replaces_an_installed_copy(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            env = make_env(root)
            target = write_file(installed_exe(env), b"old")
            download = write_file(root / "download" / "Passport.exe", b"new")
            self.assertTrue(update_install(download, env=env))
            self.assertEqual(target.read_bytes(), b"new")
            self.assertFalse(update_install(download, env=env))

    def download(self, root, build):
        """An unpacked download that carries the app of this build."""
        unpacked = root / f"_MEI{build}"
        write_file(unpacked / "library.dll", b"library " + build.encode())
        write_file(unpacked / "installed" / f"app-1.0-{build}" / "Passport.exe", b"small " + build.encode())
        return mock.patch.object(sys, "_MEIPASS", str(unpacked), create=True)

    def test_the_download_installs_its_unpacked_files_once(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            env = make_env(root)
            target = write_file(installed_exe(env), b"an old one-file app")
            source = write_file(root / "download" / "Passport.exe", b"one file")
            with self.download(root, "1"):
                self.assertTrue(update_install(source, env=env))
                self.assertFalse(update_install(source, env=env))
            self.assertEqual(target.read_bytes(), b"small 1")
            self.assertEqual((target.parent / "app-1.0-1" / "library.dll").read_bytes(), b"library 1")
            self.assertFalse((target.parent / "app-1.0-1" / "installed").exists())

    def test_an_update_leaves_only_the_new_files(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            env = make_env(root)
            target = write_file(installed_exe(env), b"old")
            source = write_file(root / "download" / "Passport.exe", b"one file")
            write_file(target.parent / "DictationEngine" / "minutes.exe")
            for build in ("1", "2"):
                with self.download(root, build):
                    self.assertTrue(update_install(source, env=env))
            self.assertEqual(target.read_bytes(), b"small 2")
            self.assertEqual(
                sorted(path.name for path in target.parent.iterdir()),
                ["DictationEngine", "Passport.exe", "app-1.0-2"],
            )

    def test_a_copy_that_was_cut_off_is_done_again(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            env = make_env(root)
            target = write_file(installed_exe(env), b"old")
            source = write_file(root / "download" / "Passport.exe", b"one file")
            write_file(target.parent / "app-1.0-1.new" / "half")
            with self.download(root, "1"):
                self.assertTrue(update_install(source, env=env))
            self.assertEqual(
                sorted(path.name for path in target.parent.iterdir()), ["Passport.exe", "app-1.0-1"]
            )
            self.assertFalse((target.parent / "app-1.0-1" / "half").exists())

    def test_files_in_use_stay_whole_until_the_next_update(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            env = make_env(root)
            target = write_file(installed_exe(env), b"old")
            source = write_file(root / "download" / "Passport.exe", b"one file")
            with self.download(root, "1"):
                update_install(source, env=env)
            with open(target.parent / "app-1.0-1" / "library.dll", "rb"), self.download(root, "2"):
                self.assertTrue(update_install(source, env=env))
                self.assertTrue((target.parent / "app-1.0-1" / "library.dll").exists())
            with self.download(root, "3"):
                update_install(source, env=env)
            self.assertEqual(
                sorted(path.name for path in target.parent.iterdir()), ["Passport.exe", "app-1.0-3"]
            )

    def test_starting_the_download_again_brings_back_a_lost_file(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            env = make_env(root)
            target = write_file(installed_exe(env), b"old")
            source = write_file(root / "download" / "Passport.exe", b"one file")
            library = target.parent / "app-1.0-1" / "library.dll"
            with self.download(root, "1"):
                update_install(source, env=env)
                library.unlink()
                self.assertTrue(update_install(source, env=env))
            self.assertEqual(library.read_bytes(), b"library 1")

    def test_uninstall_leaves_the_users_folders_and_a_locked_app_whole(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            env = make_env(root)
            target = write_file(installed_exe(env), b"old")
            source = write_file(root / "download" / "Passport.exe", b"one file")
            mine = write_file(target.parent / "app-backup" / "notes.txt")
            library = target.parent / "app-1.0-1" / "library.dll"
            with self.download(root, "1"):
                update_install(source, env=env)
            with open(target, "rb"), self.assertRaises(InstallError):
                uninstall(env=env, registry=FakeRegistry())
            self.assertTrue(library.exists())
            uninstall(env=env, registry=FakeRegistry())
            self.assertFalse(library.exists())
            self.assertTrue(mine.exists())

    def test_uninstall_removes_the_unpacked_files(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            env = make_env(root)
            target = write_file(installed_exe(env), b"old")
            source = write_file(root / "download" / "Passport.exe", b"one file")
            with self.download(root, "1"):
                update_install(source, env=env)
            uninstall(env=env, registry=FakeRegistry())
            self.assertFalse(target.parent.exists())

    def test_update_install_needs_an_existing_install(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            env = make_env(root)
            download = write_file(root / "download" / "Passport.exe", b"new")
            self.assertFalse(update_install(download, env=env))
            self.assertFalse(installed_exe(env).exists())

    def test_update_install_skips_the_installed_copy_itself(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            env = make_env(root)
            target = write_file(installed_exe(env), b"same")
            self.assertFalse(update_install(target, env=env))
            self.assertEqual(target.read_bytes(), b"same")

    def test_install_requires_source_and_valid_shortcut(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            env = make_env(root)
            registry = FakeRegistry()
            with self.assertRaises(InstallError):
                install(
                    root / "missing.exe",
                    env=env,
                    registry=registry,
                    shortcut_creator=lambda exe, path: path.write_bytes(b"lnk"),
                )
            with mock.patch("bridge.install.running_exe", return_value=None):
                with self.assertRaises(InstallError):
                    install(
                        env=env,
                        registry=registry,
                        shortcut_creator=lambda exe, path: path.write_bytes(b"lnk"),
                    )

            source = write_file(root / "Passport.exe", b"payload")
            with self.assertRaises(InstallError):
                install(
                    source,
                    env=env,
                    registry=registry,
                    shortcut_creator=lambda exe, path: None,
                )
            self.assertEqual(registry.calls, [])

            def broken(exe, path):
                raise RuntimeError("cannot create shortcut")

            with self.assertRaises(InstallError):
                install(
                    source,
                    env=env,
                    registry=registry,
                    shortcut_creator=broken,
                )
            self.assertEqual(registry.calls, [])
            self.assertFalse(start_menu_shortcut(env).exists())
            self.assertFalse(
                start_menu_shortcut(env)
                .with_name("Passport.tmp.lnk")
                .exists()
            )

    def test_is_installed_checks_every_component(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            env = make_env(root)
            source = write_file(root / "Passport.exe", b"payload")
            registry = FakeRegistry()

            def write_shortcut(exe, path):
                path.write_bytes(b"lnk")

            self.assertFalse(is_installed(env=env, registry=registry))
            target = install(
                source,
                env=env,
                registry=registry,
                shortcut_creator=write_shortcut,
            )
            self.assertTrue(is_installed(env=env, registry=registry))
            self.assertFalse(
                is_installed(
                    env=env,
                    registry=FakeRegistry(value='"C:\\wrong.exe"'),
                )
            )
            self.assertFalse(
                is_installed(
                    env=env,
                    registry=FakeRegistry(get_error=RuntimeError("denied")),
                )
            )
            start_menu_shortcut(env).unlink()
            self.assertFalse(is_installed(env=env, registry=registry))
            write_shortcut(target, start_menu_shortcut(env))
            target.unlink()
            self.assertFalse(is_installed(env=env, registry=registry))

    def test_uninstall_removes_install_and_keeps_settings(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            env = make_env(root)
            source = write_file(root / "Passport.exe", b"payload")
            registry = FakeRegistry()

            def write_shortcut(exe, path):
                path.write_bytes(b"lnk")

            target = install(
                source,
                env=env,
                registry=registry,
                shortcut_creator=write_shortcut,
            )
            shortcut = start_menu_shortcut(env)
            settings = Path(env["LOCALAPPDATA"]) / "Passport" / "settings.json"
            settings.parent.mkdir(parents=True)
            settings.write_text("{}", encoding="utf-8")
            target_temp = target.with_name(target.name + ".tmp")
            shortcut_temp = shortcut.with_name("Passport.tmp.lnk")
            target_temp.write_bytes(b"stale")
            shortcut_temp.write_bytes(b"stale")

            uninstall(env=env, registry=registry)

            self.assertFalse(target.exists())
            self.assertFalse(target_temp.exists())
            self.assertFalse(shortcut.exists())
            self.assertFalse(shortcut_temp.exists())
            self.assertFalse(target.parent.exists())
            self.assertIsNone(registry.values.get(RUN_VALUE_NAME))
            self.assertEqual(settings.read_text(encoding="utf-8"), "{}")
            self.assertFalse(is_installed(env=env, registry=registry))

            uninstall(env=env, registry=registry)
            self.assertTrue(settings.exists())

    def test_uninstall_continues_after_registry_error(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            env = make_env(root)
            source = write_file(root / "Passport.exe", b"payload")

            def write_shortcut(exe, path):
                path.write_bytes(b"lnk")

            target = install(
                source,
                env=env,
                registry=FakeRegistry(),
                shortcut_creator=write_shortcut,
            )
            shortcut = start_menu_shortcut(env)
            registry = FakeRegistry(clear_error=InstallError("cannot clear"))
            with self.assertRaises(InstallError):
                uninstall(env=env, registry=registry)
            self.assertFalse(target.exists())
            self.assertFalse(shortcut.exists())
            self.assertFalse(target.parent.exists())
            self.assertEqual(registry.calls, [("clear", RUN_VALUE_NAME)])


if __name__ == "__main__":
    unittest.main()
