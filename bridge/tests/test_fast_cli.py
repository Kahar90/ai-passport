import os
import sys
import unittest
from types import SimpleNamespace
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))

from bridge import cli
from bridge import direct as direct_module
from bridge import fast as fast_module
from bridge import keys as keys_module


class FakeFast:
    instances = []

    def __init__(self, exe):
        self.exe = exe
        self.closed = 0
        FakeFast.instances.append(self)

    def close(self):
        self.closed += 1


class FastCliTests(unittest.TestCase):
    def test_fast_ac_flag_defaults_off(self):
        args = cli.build_parser().parse_args([])
        self.assertFalse(args.fast_ac)
        args = cli.build_parser().parse_args(["--fast-ac"])
        self.assertTrue(args.fast_ac)

    def build_direct(self, args):
        with mock.patch.object(cli, "create_opus_decoder", lambda: SimpleNamespace(available=True)), \
                mock.patch.object(cli, "_event_printer", lambda name, number: None), \
                mock.patch.object(cli, "_load_selection_adapter", lambda: None), \
                mock.patch.object(direct_module, "find_minutes_exe", lambda explicit: "C:/Minutes/Minutes.exe"), \
                mock.patch.object(direct_module, "MinutesTranscriber", lambda exe, timeout: SimpleNamespace()), \
                mock.patch.object(direct_module, "MinutesEditor", lambda exe: SimpleNamespace()), \
                mock.patch.object(direct_module, "MinutesPolisher", lambda exe: SimpleNamespace()), \
                mock.patch.object(direct_module, "WindowsClipboardPaster", lambda sink: SimpleNamespace()), \
                mock.patch.object(direct_module, "WindowsForegroundTracker", lambda: SimpleNamespace(current=lambda: 7)), \
                mock.patch.object(fast_module, "FastDictation", FakeFast), \
                mock.patch.object(keys_module, "WindowsKeySink", lambda: object()):
            return cli._build_direct_runtime(args, SimpleNamespace(send=lambda packet: None))

    def test_fast_runtime_off_by_default_and_stays_unused(self):
        FakeFast.instances = []
        args = cli.build_parser().parse_args(["--mode", "direct"])
        sink, control, close = self.build_direct(args)
        try:
            self.assertEqual(FakeFast.instances, [])
            self.assertIsNone(sink._fast)
        finally:
            close()

    def test_fast_ac_flag_wires_engine_and_closes_it_on_shutdown(self):
        FakeFast.instances = []
        args = cli.build_parser().parse_args(["--mode", "direct", "--fast-ac"])
        sink, control, close = self.build_direct(args)
        self.assertEqual(len(FakeFast.instances), 1)
        engine = FakeFast.instances[0]
        self.assertEqual(engine.exe, "C:/Minutes/Minutes.exe")
        self.assertIs(sink._fast, engine)
        close()
        self.assertGreaterEqual(engine.closed, 1)


if __name__ == "__main__":
    unittest.main()
