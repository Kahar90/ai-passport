import os
import sys
import tempfile
import time
import unittest
from pathlib import Path

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))

from bridge import lifecycle
from bridge.lifecycle import Lifecycle, Run, read_run, write_run


class Clock:
    def __init__(self, now: float) -> None:
        self.now = now

    def __call__(self) -> float:
        return self.now


class LifecycleTests(unittest.TestCase):
    def setUp(self) -> None:
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.dir = Path(temp.name)
        self.path = self.dir / "run.json"
        self.wer = self.dir / "wer"
        self.wer.mkdir()
        self.lines = []
        self.clock = Clock(1_000_000.0)

    def make(self, pid: int, boot: float = 0.0) -> Lifecycle:
        return Lifecycle(
            self.path,
            pid=pid,
            clock=self.clock,
            log=self.lines.append,
            boot=lambda: boot,
            parents=lambda _: "Passport.exe<explorer.exe",
            crash_folders=lambda: [self.wer],
            health=lambda: "health stub",
        )

    def unclean(self):
        return [line for line in self.lines if line.startswith("unclean_exit")]

    def test_clean_exit_is_not_reported_next_time(self):
        first = self.make(10)
        first.begin()
        first.finish()
        self.make(11).begin()
        self.assertEqual(self.unclean(), [])
        self.assertIn("run_start parents=Passport.exe<explorer.exe", self.lines)

    def test_killed_run_is_reported_with_its_last_heartbeat(self):
        first = self.make(10)
        first.begin()
        self.clock.now += 600
        first.beat()
        self.clock.now += 3600
        self.make(11, boot=self.clock.now - 86_400).begin()

        [line] = self.unclean()
        self.assertIn("pid=10 parents=Passport.exe<explorer.exe", line)
        self.assertIn(f"last_alive={time.strftime('%Y-%m-%dT%H:%M:%S', time.localtime(1_000_600.0))}", line)
        self.assertIn("uptime_s=600", line)
        self.assertIn("rebooted=0 crash_reports=0", line)

    def test_restart_after_the_last_heartbeat_reads_as_reboot(self):
        self.make(10).begin()
        self.clock.now += 120
        self.make(11, boot=self.clock.now - 60).begin()
        self.assertIn("rebooted=1", self.unclean()[0])

    def test_only_passport_crash_reports_since_its_start_count(self):
        self.make(10).begin()
        started = self.clock.now
        old = self.wer / "AppCrash_Passport.exe_old"
        old.mkdir()
        os.utime(old, (started - 100, started - 100))
        (self.wer / "AppCrash_Passport.exe_abc_123").mkdir()
        (self.wer / "AppHang_Passport.exe_def").mkdir()
        (self.wer / "AppCrash_passport-engine.exe_xyz").mkdir()
        self.clock.now = time.time() + 10
        self.make(11).begin()
        self.assertIn("crash_reports=2", self.unclean()[0])

    def test_damaged_state_file_is_ignored(self):
        self.path.write_text("{not json", encoding="utf-8")
        self.make(11).begin()
        self.assertEqual(self.unclean(), [])
        self.assertFalse(read_run(self.path).clean)

    def test_heartbeat_updates_the_record_and_logs_health(self):
        run = self.make(10)
        run.begin()
        original = lifecycle.HEALTH_EVERY_BEATS
        lifecycle.HEALTH_EVERY_BEATS = 2
        self.addCleanup(setattr, lifecycle, "HEALTH_EVERY_BEATS", original)
        self.clock.now += 5
        run.start_heartbeat(interval=0.01)
        deadline = time.monotonic() + 5
        while "health stub" not in self.lines and time.monotonic() < deadline:
            time.sleep(0.01)
        run.finish()
        self.assertIn("health stub", self.lines)
        saved = read_run(self.path)
        self.assertTrue(saved.clean)
        self.assertEqual(saved.alive, self.clock.now)

    def test_write_replaces_the_record_atomically(self):
        write_run(self.path, Run(1, 2.0, 3.0, "a<b"))
        write_run(self.path, Run(4, 5.0, 6.0, "c"))
        self.assertEqual(read_run(self.path), Run(4, 5.0, 6.0, "c"))
        self.assertEqual(sorted(p.name for p in self.dir.iterdir()), ["run.json", "wer"])


@unittest.skipUnless(sys.platform == "win32", "Windows process APIs")
class WindowsProbeTests(unittest.TestCase):
    def test_parent_chain_names_this_process_parents(self):
        chain = lifecycle.parent_chain(os.getpid())
        self.assertTrue(chain)
        self.assertTrue(all(name.lower().endswith(".exe") or name == "?" for name in chain.split("<")))

    def test_health_line_reports_real_numbers(self):
        line = lifecycle.health_line()
        self.assertRegex(line, r"^health rss_mb=\d+ handles=\d+ threads=\d+$")

    def test_boot_time_is_in_the_past(self):
        self.assertLess(lifecycle.boot_time(), time.time())


if __name__ == "__main__":
    unittest.main()
