import os
import subprocess
import sys
import tempfile
import unittest
import zipfile
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))

from bridge import download
from bridge import install as installing
from bridge.install import (
    EXE_NAME,
    LIST_NAME,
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


class BuildTests(unittest.TestCase):
    """The packed app, put in its place by the download."""

    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name)
        self.env = make_env(self.root)
        self.target = installed_exe(self.env)
        for patch in (
            mock.patch.dict(os.environ, self.env),
            mock.patch.object(installing, "BUSY_SECONDS", 0.05),
            mock.patch.object(tempfile, "tempdir", str(self.root)),
        ):
            patch.start()
            self.addCleanup(patch.stop)

    def build(self, number, **files):
        data = {"library.dll": b"library " + number.encode(), "pictures/ready.png": b"picture"}
        data.update({name.replace("_", "."): content for name, content in files.items()})
        exe = b"small " + number.encode()
        listing = installing.write_listing(
            f"app-1.0-{number}", installing.check_of(exe),
            {name: installing.check_of(content) for name, content in data.items()})
        return installing.Build(listing, lambda name: exe if name == EXE_NAME else data[name])

    def update(self, build):
        """Open the download while an app is installed. The exit code and what it started."""
        started = []
        process = SimpleNamespace(wait=lambda: 7)
        code = download.run(build, [], start=lambda exe, argv: started.append((exe, argv)) or process)
        return code, started

    def installed(self, number="1"):
        write_file(self.target, b"an app from before")
        self.assertEqual(self.update(self.build(number)), (0, [(self.target, [])]))
        return self.target.parent / f"app-1.0-{number}"

    def names(self):
        return sorted(path.name for path in self.target.parent.iterdir())

    def test_an_update_leaves_only_the_new_files(self):
        write_file(self.target.parent / "DictationEngine" / "minutes.exe")
        self.installed("1")
        folder = self.installed("2")
        self.assertEqual(self.target.read_bytes(), b"small 2")
        self.assertEqual((folder / "pictures" / "ready.png").read_bytes(), b"picture")
        self.assertEqual(self.names(), ["DictationEngine", "Passport.exe", "app-1.0-2"])

    def test_the_same_download_again_writes_nothing(self):
        self.installed()
        with mock.patch.object(installing, "_write_whole", side_effect=AssertionError):
            self.assertFalse(installing.put_in_place(self.build("1"), self.target))

    def test_a_copy_that_was_cut_off_is_completed(self):
        folder = self.target.parent / "app-1.0-1"
        write_file(folder / "library.dll", b"libr")
        self.installed()
        self.assertEqual((folder / "library.dll").read_bytes(), b"library 1")

    def test_lost_and_damaged_files_come_back(self):
        folder = self.installed()
        library, picture = folder / "library.dll", folder / "pictures" / "ready.png"
        picture.unlink()
        library.write_bytes(bytes(len(library.read_bytes())))  # the right size, all zeros
        (folder / LIST_NAME).unlink()
        self.assertTrue(installing.put_in_place(self.build("1"), self.target))
        self.assertEqual((library.read_bytes(), picture.read_bytes()), (b"library 1", b"picture"))
        self.target.write_bytes(b"small 0")
        self.assertTrue(installing.put_in_place(self.build("1"), self.target))
        self.assertEqual(self.target.read_bytes(), b"small 1")

    def test_a_repair_that_windows_refuses_leaves_the_app_as_it_was(self):
        """A virus scanner holds what was just written, so the last step fails (error 5)."""
        folder = self.installed()
        library, picture = folder / "library.dll", folder / "pictures" / "ready.png"
        picture.write_bytes(b"PICTURE")
        with mock.patch.object(os, "replace", side_effect=PermissionError(5, "no")):
            with self.assertRaises(InstallError):
                installing.put_in_place(self.build("1"), self.target)
        self.assertEqual((library.read_bytes(), picture.read_bytes()), (b"library 1", b"PICTURE"))
        self.assertEqual(self.target.read_bytes(), b"small 1")
        self.assertEqual(self.names(), ["Passport.exe", "app-1.0-1"])
        self.assertTrue(installing.put_in_place(self.build("1"), self.target))
        self.assertEqual(picture.read_bytes(), b"picture")

    @unittest.skipUnless(os.name == "nt", "Windows only")
    def test_a_repair_goes_around_a_file_that_is_in_use(self):
        folder = self.installed()
        library, picture = folder / "library.dll", folder / "pictures" / "ready.png"
        picture.unlink()
        with open(library, "rb"):
            self.assertTrue(installing.put_in_place(self.build("1"), self.target))
            self.assertEqual(picture.read_bytes(), b"picture")
            picture.write_bytes(b"PICTURE")
            with open(picture, "rb"), self.assertRaises(InstallError):
                installing.put_in_place(self.build("1"), self.target)
            self.assertEqual((library.read_bytes(), picture.read_bytes()), (b"library 1", b"PICTURE"))
        self.assertEqual(sorted(path.name for path in folder.iterdir()),
                         ["library.dll", LIST_NAME, "pictures"])

    def test_an_update_that_fails_leaves_the_app_from_before_and_no_waste(self):
        self.installed("1")
        broken = self.build("2")
        broken._read = lambda name: b"not what the list says"
        with self.assertRaises(InstallError):
            installing.put_in_place(broken, self.target)
        self.assertEqual((self.names(), self.target.read_bytes()), (["Passport.exe", "app-1.0-1"], b"small 1"))

    @unittest.skipUnless(os.name == "nt", "Windows only")
    def test_when_the_app_cannot_be_replaced_the_download_runs_by_itself(self):
        self.installed("1")
        with open(self.target, "rb"):
            code, started = self.update(self.build("2"))
        self.assertEqual((code, len(started)), (7, 1))
        self.assertNotEqual(started[0][0], self.target)
        self.assertFalse(started[0][0].parent.exists())  # gone again once it has ended
        self.assertEqual((self.names(), self.target.read_bytes()), (["Passport.exe", "app-1.0-1"], b"small 1"))
        log = (Path(self.env["LOCALAPPDATA"]) / "Passport" / "bridge.log").read_text("utf-8")
        self.assertIn("install_update_error PermissionError", log)

    @unittest.skipUnless(os.name == "nt", "Windows only")
    def test_files_in_use_stay_whole_until_the_next_update(self):
        folder = self.installed("1")
        with open(folder / "library.dll", "rb"):
            self.installed("2")
            self.assertTrue((folder / "library.dll").exists())
        self.installed("3")
        self.assertEqual(self.names(), ["Passport.exe", "app-1.0-3"])

    def test_folders_and_files_of_the_user_stay(self):
        mine = [
            write_file(self.target.parent / "app-0.17.0-20261223" / "notes.txt"),
            write_file(self.target.parent / "app-backup" / "notes.txt"),
        ]
        folder = self.installed("1")
        mine.append(write_file(folder / "pictures" / "mine.png"))
        self.installed("2")
        self.assertFalse((folder / "library.dll").exists())
        self.assertTrue(all(path.exists() for path in mine))
        uninstall(env=self.env, registry=FakeRegistry())
        self.assertTrue(all(path.exists() for path in mine))
        self.assertEqual(self.names(), ["app-0.17.0-20261223", "app-1.0-1", "app-backup"])

    def test_a_list_cannot_name_files_outside_the_folder(self):
        for name in ("../notes.txt", "a/../../b", "C:/notes.txt", "/notes.txt", "a\\b", "", "a//b", "."):
            with self.subTest(name), self.assertRaises(InstallError):
                installing.Build(installing.write_listing("app-1.0-1", installing.Check(0, 0),
                                                          {name: installing.Check(0, 0)}), print)

    @unittest.skipUnless(os.name == "nt", "Windows only")
    def test_uninstall_leaves_a_locked_app_whole(self):
        library = self.installed() / "library.dll"
        with open(self.target, "rb"), self.assertRaises(InstallError):
            uninstall(env=self.env, registry=FakeRegistry())
        self.assertTrue(library.exists())
        uninstall(env=self.env, registry=FakeRegistry())
        self.assertFalse(self.target.parent.exists())

    def test_before_the_first_setup_the_download_installs_nothing(self):
        code, started = self.update(self.build("1"))
        self.assertEqual((code, len(started)), (7, 1))
        self.assertFalse(self.target.parent.exists())
        self.assertFalse(started[0][0].parent.exists())

    def test_setup_installs_the_app_that_runs(self):
        running = self.root / "temporary" / EXE_NAME
        installing.put_in_place(self.build("1"), running)
        with mock.patch.object(sys, "frozen", True, create=True), \
                mock.patch.object(sys, "executable", str(running)), \
                mock.patch.object(sys, "_MEIPASS", str(running.parent / "app-1.0-1"), create=True):
            install(env=self.env, registry=FakeRegistry(),
                    shortcut_creator=lambda exe, path: path.write_bytes(b"lnk"))
        self.assertEqual(self.target.read_bytes(), b"small 1")
        self.assertFalse(installing.put_in_place(self.build("1"), self.target))

    def test_setup_does_not_install_the_exe_without_its_files(self):
        running = self.root / "temporary" / EXE_NAME
        installing.put_in_place(self.build("1"), running)
        files = running.parent / "app-1.0-1"
        (files / installing.LIST_NAME).unlink()
        with mock.patch.object(sys, "frozen", True, create=True), \
                mock.patch.object(sys, "executable", str(running)), \
                mock.patch.object(sys, "_MEIPASS", str(files), create=True), \
                self.assertRaises(InstallError):
            install(env=self.env, registry=FakeRegistry(),
                    shortcut_creator=lambda exe, path: path.write_bytes(b"lnk"))
        self.assertFalse(self.target.exists())

    def test_a_download_with_arguments_changes_nothing(self):
        self.installed("1")
        started = []
        process = SimpleNamespace(wait=lambda: 3)
        code = download.run(self.build("2"), ["--version"],
                            start=lambda exe, argv: started.append(argv) or process)
        self.assertEqual((code, started, self.target.read_bytes()), (3, [["--version"]], b"small 1"))


class PackedAppTests(unittest.TestCase):
    def test_what_is_packed_can_be_opened(self):
        sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "packaging"))
        self.addCleanup(sys.path.pop, 0)
        import app_archive

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            exe = write_file(root / "PassportInstalled.exe", b"small")
            files = [("av\\libs.dll", str(write_file(root / "a", b"a" * 5000))),
                     ("_tcl_data/tzdata/Oslo", str(write_file(root / "b", b"zone")))]
            app_archive.pack(exe, files, "app-1.0-1", root / "app.zip")
            packed, before = (root / "app.zip").read_bytes(), b"exe " * 100
            # As PyInstaller lays it out: the program, its archive, a table, and the end mark.
            table = b"".join(
                download.ENTRY.pack(download.ENTRY.size + len(name), start, size, size, 0, kind) + name
                for start, size, kind, name in ((0, 4, b"m", b"struct\0"), (4, len(packed), b"a", b"app\0")))
            body = b"code" + packed + table
            end = download.COOKIE.pack(download.COOKIE_MAGIC, len(body) + download.COOKIE.size,
                                       4 + len(packed), len(table), 314, b"python314.dll")
            whole = write_file(root / "Passport.exe", before + body + end)
            with open(whole, "rb") as file, zipfile.ZipFile(download.packed_app(file)) as archive:
                build = download.open_build(archive)
                self.assertEqual((build.folder, list(build.files)), ("app-1.0-1", ["av/libs.dll"]))
                self.assertEqual(build.read("av/libs.dll"), b"a" * 5000)
                self.assertEqual(build.read(EXE_NAME), b"small")
            write_file(whole, b"x" * 500)
            with open(whole, "rb") as file, self.assertRaises(InstallError):
                download.packed_app(file)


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
