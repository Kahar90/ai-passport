"""Tests for precise, read-only guide label location."""

from __future__ import annotations

import base64
import ctypes
import io
import json
import os
import subprocess
import unittest
from unittest import mock

from PIL import Image, ImageDraw, ImageFont

from bridge import guide_find


def _png_bytes(size=(320, 120), color="white", fmt="PNG"):
    image = Image.new("RGB", size, color)
    buffer = io.BytesIO()
    image.save(buffer, format=fmt)
    return buffer.getvalue()


def _text_image(text="Save", size=(400, 120), positions=((60, 30),), fmt="PNG"):
    image = Image.new("RGB", size, "white")
    draw = ImageDraw.Draw(image)
    fonts = os.path.join(os.environ.get("WINDIR", r"C:\Windows"), "Fonts")
    font = None
    for name in ("arial.ttf", "segoeui.ttf", "calibri.ttf"):
        path = os.path.join(fonts, name)
        if os.path.exists(path):
            font = ImageFont.truetype(path, 48)
            break
    if font is None:
        font = ImageFont.load_default()
    for x, y in positions:
        draw.text((x, y), text, fill="black", font=font)
    buffer = io.BytesIO()
    image.save(buffer, format=fmt)
    return buffer.getvalue()


def _request(sent: bytes) -> dict:
    """The lookup request; the script itself goes in on the line before it."""
    script, request = sent.split(b"\n", 1)
    assert b"Invoke-GuideRequest" in base64.b64decode(script)
    return json.loads(request)


def _response(payload):
    return subprocess.CompletedProcess(
        ["powershell.exe"], 0, json.dumps(payload).encode("utf-8"), b""
    )


class GeometryTests(unittest.TestCase):
    def test_maps_unscaled_ocr_box_to_screen(self):
        self.assertEqual(
            guide_find._map_rect(
                [10, 20, 30, 40], (200, 100), (100, 200, 500, 400)
            ),
            (120, 240, 160, 280),
        )

    def test_maps_resized_ocr_box_with_negative_screen_coordinates(self):
        self.assertEqual(
            guide_find._map_rect(
                [5, 10, 25, 30], (100, 50), (-1000, -300, 0, 200)
            ),
            (-950, -200, -750, 0),
        )

    def test_mapping_clamps_to_window_and_rejects_empty_intersection(self):
        self.assertEqual(
            guide_find._map_rect(
                [-10, -10, 210, 110], (200, 100), (100, 200, 500, 400)
            ),
            (100, 200, 500, 400),
        )
        self.assertIsNone(
            guide_find._map_rect([300, 0, 350, 20], (200, 100), (100, 200, 500, 400))
        )
        self.assertIsNone(
            guide_find._map_rect([0, 0, 10, 10], (0, 100), (100, 200, 500, 400))
        )
        self.assertIsNone(
            guide_find._map_rect([0, 0, 10, 10], (200, 100), (500, 200, 100, 400))
        )

    def test_normalizes_label_whitespace_and_width_without_lowercasing(self):
        self.assertEqual(guide_find._normalize_label("  Ｓａｖｅ\t As \n"), "Save As")
        self.assertIsNone(guide_find._normalize_label(" \t\n"))
        self.assertIsNone(guide_find._normalize_label(123))


class LocateTests(unittest.TestCase):
    def setUp(self):
        self.bounds = (100, 200, 500, 400)
        self.image = _png_bytes()

    def _call(self, payload, return_value=None, side_effect=None):
        with mock.patch.object(guide_find.subprocess, "run") as run:
            if side_effect is not None:
                run.side_effect = side_effect
            else:
                run.return_value = _response(payload)
            result = guide_find.locate(12345, "  Save  ", self.bounds, self.image)
        return result, run

    def test_uia_result_is_returned_with_bounded_hidden_helper(self):
        result, run = self._call(
            {"ok": True, "source": "uia", "rect": [120, 230, 180, 260]}
        )
        self.assertEqual(result, (120, 230, 180, 260))
        run.assert_called_once()
        args, kwargs = run.call_args
        command = args[0]
        self.assertIsInstance(command, list)
        self.assertIn("-EncodedCommand", command)
        self.assertEqual(kwargs["timeout"], guide_find._HELPER_TIMEOUT)
        self.assertGreater(kwargs["timeout"], 0)
        self.assertLessEqual(kwargs["timeout"], 15)
        self.assertTrue(kwargs["creationflags"] & 0x08000000)
        self.assertNotIn("Save", " ".join(command))
        self.assertNotIn(base64.b64encode(self.image).decode("ascii"), " ".join(command))
        sent = _request(kwargs["input"])
        self.assertEqual(sent["mode"], "locate")
        self.assertEqual(sent["hwnd"], 12345)
        self.assertEqual(sent["label"], "Save")
        self.assertEqual(sent["bounds"], list(self.bounds))
        self.assertEqual(base64.b64decode(sent["image"]), self.image)

    def test_ocr_result_is_mapped_from_image_pixels_to_screen(self):
        # A 200x100 encoded image covers a 400x200 screen window (2x scale).
        image = _png_bytes((200, 100))
        bounds = (100, 200, 500, 400)
        with mock.patch.object(guide_find.subprocess, "run") as run:
            run.return_value = _response(
                {
                    "ok": True,
                    "source": "ocr",
                    "rect": [10, 20, 30, 40],
                    "image_size": [200, 100],
                }
            )
            result = guide_find.locate(12345, "Save", bounds, image)
        self.assertEqual(result, (120, 240, 160, 280))

    def test_encoded_jpeg_is_accepted(self):
        image = _png_bytes((200, 100), fmt="JPEG")
        with mock.patch.object(guide_find.subprocess, "run") as run:
            run.return_value = _response(
                {"ok": True, "source": "uia", "rect": [110, 210, 190, 240]}
            )
            result = guide_find.locate(12345, "Save", self.bounds, image)
        self.assertEqual(result, (110, 210, 190, 240))
        sent = _request(run.call_args.kwargs["input"])
        self.assertEqual(base64.b64decode(sent["image"]), image)

    def test_ocr_result_rejects_image_size_mismatch(self):
        result, _ = self._call(
            {
                "ok": True,
                "source": "ocr",
                "rect": [10, 20, 30, 40],
                "image_size": [201, 100],
            }
        )
        self.assertIsNone(result)

    def test_ambiguous_or_none_results_return_none(self):
        for payload in (
            {"ok": True, "source": "ambiguous"},
            {"ok": True, "source": "none"},
            {"ok": True, "source": "none", "rect": None},
        ):
            with self.subTest(payload=payload):
                result, _ = self._call(payload)
                self.assertIsNone(result)

    def test_out_of_bounds_or_malformed_uia_rect_is_rejected(self):
        for rect in (
            [99, 230, 180, 260],
            [120, 230, 501, 260],
            [180, 230, 120, 260],
            [120, 230, 180],
            "120,230,180,260",
        ):
            with self.subTest(rect=rect):
                result, _ = self._call(
                    {"ok": True, "source": "uia", "rect": rect}
                )
                self.assertIsNone(result)

    def test_malformed_inputs_return_none_without_starting_helper(self):
        valid_image = _png_bytes()
        gif = _png_bytes(fmt="GIF")
        truncated = valid_image[:30]
        cases = [
            (True, "Save", self.bounds, valid_image),
            (0, "Save", self.bounds, valid_image),
            (-1, "Save", self.bounds, valid_image),
            ("123", "Save", self.bounds, valid_image),
            (123, "", self.bounds, valid_image),
            (123, "   ", self.bounds, valid_image),
            (123, None, self.bounds, valid_image),
            (123, "Save", (100, 200, 100, 400), valid_image),
            (123, "Save", (100, 200, 500), valid_image),
            (123, "Save", (100, 200, 500, 400.0), valid_image),
            (123, "Save", (100, 200, 2**31, 400), valid_image),
            (123, "Save", self.bounds, b""),
            (123, "Save", self.bounds, "not bytes"),
            (123, "Save", self.bounds, b"not an image"),
            (123, "Save", self.bounds, truncated),
            (123, "Save", self.bounds, gif),
        ]
        with mock.patch.object(guide_find.subprocess, "run") as run:
            for case in cases:
                with self.subTest(case=case[:3] + (str(case[3])[:20],)):
                    self.assertIsNone(guide_find.locate(*case))
            run.assert_not_called()

    def test_helper_failures_and_bad_output_return_none(self):
        failures = [
            subprocess.TimeoutExpired("powershell.exe", 1),
            OSError("no powershell"),
            subprocess.CompletedProcess([], 1, b"", b""),
            subprocess.CompletedProcess([], 0, b"not json", b""),
            subprocess.CompletedProcess([], 0, b"[]", b""),
            subprocess.CompletedProcess(
                [], 0, json.dumps({"ok": False, "reason": "error"}).encode(), b""
            ),
        ]
        with mock.patch.object(guide_find.subprocess, "run") as run:
            for failure in failures:
                with self.subTest(failure=repr(failure)[:80]):
                    if isinstance(failure, BaseException):
                        run.side_effect = failure
                        run.return_value = None
                    else:
                        run.side_effect = None
                        run.return_value = failure
                    self.assertIsNone(
                        guide_find.locate(12345, "Save", self.bounds, self.image)
                    )

    @unittest.skipUnless(os.name == "nt", "Windows is required")
    def test_controls_are_read_safely_with_open_menus_first(self):
        rows = [
            ["Save", "File", "10", "10", "40", "30", ""],
            ["Save", "File", "10", "10", "40", "30", ""],
            ["", "", "1", "1", "9", "9", ""],
            ["Broken", "", "1", "1", "x", "9", ""],
            ["Inside out", "", "9", "9", "1", "1", ""],
            ["N" * 90, "", "50", "10", "90", "30", "menu"],
            ["Wrap Text", "", "10", "40", "40", "60", "", "on"],
            ["Ask ana@example.com", "", "10", "70", "40", "90", "", "other"],
        ]
        bounds = (0, 0, 100, 100)
        with mock.patch.object(guide_find.ctypes.windll.user32, "IsWindow", return_value=1), mock.patch.object(
            guide_find, "_drawn_where_measured", return_value=True
        ), mock.patch.object(guide_find, "_run_helper", return_value={"ok": True, "controls": rows}) as helper:
            found = guide_find.controls(7, bounds)
            self.assertEqual(
                found,
                (
                    ("N" * 60, "", (50, 10, 90, 30), True, ""),
                    ("Save", "File", (10, 10, 40, 30), False, ""),
                    ("Wrap Text", "", (10, 40, 40, 60), False, "on"),
                    ("Ask …", "", (10, 70, 40, 90), False, ""),
                ),
            )
            for answer in (None, {"ok": False}, {"ok": True}, {"ok": True, "controls": {}}):
                helper.return_value = answer
                self.assertEqual(guide_find.controls(7, bounds), ())

    @unittest.skipUnless(os.name == "nt", "Windows helper is required")
    def test_waiting_helper_answers_once_and_can_be_ended(self):
        self.addCleanup(guide_find.cool)
        guide_find.warm()
        waiting = guide_find._spare
        guide_find.warm()
        self.assertIs(guide_find._spare, waiting, "one is enough")
        with mock.patch.object(guide_find.subprocess, "run", side_effect=AssertionError("started another")):
            self.assertEqual(guide_find._run_helper({"mode": "controls", "hwnd": 1, "bounds": [0, 0, 9, 9]})["ok"], False)
        self.assertIsNone(guide_find._spare)
        guide_find.warm()
        last = guide_find._spare
        guide_find.cool()
        self.assertIsNotNone(last.poll())

    @unittest.skipUnless(os.name == "nt", "Windows helper is required")
    def test_names_in_any_language_survive_the_helper(self):
        line = _helper_lines("Write-Result -Value @{ ok = $true; controls = @(,@('Größe … 行', '')) }")[0]
        self.assertTrue(line.isascii())
        self.assertEqual(json.loads(line)["controls"][0][0], "Größe … 行")

    @unittest.skipUnless(os.name == "nt", "Windows helper is required")
    def test_stale_fake_window_returns_none_with_real_helper(self):
        self.assertIsNone(
            guide_find.locate(0x7FFF0001, "Save", self.bounds, self.image)
        )


def _resolve_uia_cases(cases):
    script = (
        guide_find._MATCH_HELPERS_PS
        + r"""
$raw = [Console]::In.ReadToEnd()
$request = ConvertFrom-Json -InputObject $raw
$results = New-Object 'System.Collections.Generic.List[object]'
foreach ($case in @($request.cases)) {
    $candidates = @($case.candidates)
    $results.Add((Resolve-UiaMatches -Candidates $candidates))
}
$json = $results | ConvertTo-Json -Compress -Depth 5
if ($results.Count -eq 1) { $json = '[' + $json + ']' }
[Console]::Out.WriteLine($json)
"""
    )
    encoded = base64.b64encode(script.encode("utf-16-le")).decode("ascii")
    completed = subprocess.run(
        [
            guide_find._powershell_path(),
            "-NoProfile",
            "-NonInteractive",
            "-EncodedCommand",
            encoded,
        ],
        input=json.dumps({"cases": cases}).encode("ascii"),
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        timeout=30,
        creationflags=0x08000000,
        check=False,
    )
    if completed.returncode != 0:
        raise AssertionError(completed.stderr.decode("utf-8", "replace"))
    return json.loads(completed.stdout.decode("utf-8-sig").strip())


def _helper_lines(calls: str) -> list:
    """Run lines against the helper's own functions and return what they print."""
    functions = guide_find._PS_SCRIPT.split("\ntry {\n    $result = Invoke-GuideRequest")[0]
    completed = subprocess.run(
        [guide_find._powershell_path(), "-NoProfile", "-NonInteractive", "-EncodedCommand", guide_find._LOADER],
        input=base64.b64encode((functions + "\n" + calls).encode("utf-8")) + b"\n",
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        timeout=30,
        creationflags=0x08000000,
        check=False,
    )
    if completed.returncode != 0:
        raise AssertionError(completed.stderr.decode("utf-8", "replace"))
    return completed.stdout.decode("utf-8-sig").split("\r\n")[:-1]


@unittest.skipUnless(os.name == "nt", "Windows PowerShell is required")
class WindowsSpotTests(unittest.TestCase):
    def test_nearest_of_same_named_controls(self):
        near = "-Near @(100, 100) -Bounds @(0, 0, 1400, 900)"
        lines = _helper_lines(
            "\n".join(
                f"(Select-NearRect -Rects @({rects}) {near} {extra}) -join ','"
                for rects, extra in (
                    (",@(90,90,130,110); ,@(700,90,740,110)", ""),  # one close by
                    (",@(90,90,130,110); ,@(90,110,130,130)", ""),  # halves of a split button
                    (",@(90,90,130,110); ,@(90,125,130,140)", ""),  # two rivals
                    (",@(300,90,340,110); ,@(900,90,940,110)", ""),  # far, but clearly the nearest
                    (",@(300,90,340,110); ,@(900,90,940,110)", "-Strict $true"),
                    (",@(800,90,840,110)", ""),  # nowhere near
                )
            )
        )
        self.assertEqual(lines, ["90,90,130,110", "90,90,130,110", "", "300,90,340,110", "", ""])

    def test_names_that_fit_the_words(self):
        cases = (
            ("Bold", "", "Click the Bold button.", True),
            ("Sort & Filter", "Filter", "Click Filter.", True),
            ("Font Color", "", "Click Bold in the Font group.", False),
            ("Filters", "Filter by", "Click it.", False),
        )
        lines = _helper_lines(
            "\n".join(
                f"Test-RelatedName -Name '{name}' -Label '{label}' -Caption '{caption}'"
                for name, label, caption, _ in cases
            )
            + "\nGet-SharedWordCount -Name 'White, Table Style Light 1' -Caption 'Pick the first Light style.'"
            + "\nGet-SharedWordCount -Name 'Line and Paragraph Spacing' -Caption 'Click Line Spacing.'"
            + "\nGet-SharedWordCount -Name 'Percent Style' -Caption 'Click the Percentage Style button.'"
            + "\nGet-SharedWordCount -Name 'Grid' -Caption 'Pick the first Light style.'"
        )
        self.assertEqual(lines, [str(expected) for *_, expected in cases] + ["2", "2", "2", "0"])

    def test_best_fit_near_the_spot_wins(self):
        def scores(caption, *controls, label=""):
            return [
                int(line)
                for line in _helper_lines(
                    "\n".join(
                        f"Get-SpotScore -Name '{name}' -Label '{label}' -Caption '{caption}' "
                        f"-Under ${under} -Beside $true -Listed ${listed}"
                        for name, under, listed in controls
                    )
                )
            ]

        chart, column, tree = scores(
            "Click the Insert Column or Bar Chart icon.",
            ("Insert Column or Bar Chart", False, False),
            ("Column", True, False),
            ("Insert Hierarchy Chart", True, False),
        )
        self.assertGreater(chart, column)
        self.assertGreater(chart, tree)
        item, menu = scores(
            "Pick a data bar style to add data bars.",
            ("Blue Data Bar", True, True),
            ("Data Bars", False, False),
        )
        self.assertGreater(item, menu)
        button, longer = scores(
            "Click the Print button.", ("Print", True, False), ("Print Preview", False, False), label="Print"
        )
        self.assertGreater(button, longer)
        ok, on = scores("Click OK on the Home tab.", ("OK", True, False), ("On", True, False))
        self.assertGreater(ok, 0)
        self.assertEqual(on, 0)
        bold, other = scores("Click the Bold button.", ("Bold", False, False), ("Italic", True, False))
        self.assertGreater(bold, 0)
        self.assertEqual(other, 0)

    def test_drop_down_list_without_an_owner_belongs_to_its_dialog(self):
        user32 = ctypes.WinDLL("user32")
        user32.CreateWindowExW.restype = ctypes.c_void_p
        user32.CreateWindowExW.argtypes = [ctypes.c_ulong, ctypes.c_wchar_p, ctypes.c_wchar_p, ctypes.c_ulong] + [
            ctypes.c_int
        ] * 4 + [ctypes.c_void_p] * 4
        user32.DestroyWindow.argtypes = [ctypes.c_void_p]

        def window(style):
            return user32.CreateWindowExW(0, "STATIC", "", style, 0, 0, 80, 60, None, None, None, None)

        titled, popup = 0x00CF0000, 0x80000000
        made = [window(titled), window(popup), window(titled)]
        self.addCleanup(lambda: [user32.DestroyWindow(handle) for handle in made])
        dialog, its_list, other = made
        foreign = user32.GetShellWindow()
        answers = _helper_lines(
            "\n".join(
                f"[PassportGuideNative]::IsOwnedBy([IntPtr]{top}, [IntPtr]{dialog})"
                for top in (dialog, its_list, other, foreign)
            )
        )
        self.assertEqual(answers, ["True", "True", "False", "False"])

    def test_no_accessible_match_leaves_the_rest_to_text_recognition(self):
        lines = _helper_lines(
            "function Get-NamedElements { return @() }\n"
            "$desktop = [System.Windows.Automation.AutomationElement]::RootElement.Current.NativeWindowHandle\n"
            "(Find-UiaMatches -Hwnd $desktop -Label 'x' -Bounds @(0, 0, 10, 10)).Status"
        )
        self.assertEqual(lines, ["none"])


@unittest.skipUnless(os.name == "nt", "Windows PowerShell is required")
class WindowsUiaMatchTests(unittest.TestCase):
    def test_nested_parent_button_and_text_label_collapse_to_single_match(self):
        cases = [
            {
                "candidates": [
                    {"Rect": [10, 20, 110, 60], "Actionable": True, "Ancestors": []},
                    {"Rect": [20, 30, 100, 50], "Actionable": False, "Ancestors": [0]},
                ]
            },
            {
                "candidates": [
                    {"Rect": [10, 20, 110, 60], "Actionable": False, "Ancestors": []},
                    {"Rect": [20, 30, 100, 50], "Actionable": True, "Ancestors": [0]},
                ]
            },
        ]
        results = _resolve_uia_cases(cases)
        self.assertEqual(results[0]["Status"], "found")
        self.assertEqual(results[0]["Rect"], [10, 20, 110, 60])
        self.assertEqual(results[1]["Status"], "found")
        self.assertEqual(results[1]["Rect"], [20, 30, 100, 50])

    def test_ambiguous_or_disjoint_matches_are_never_collapsed(self):
        cases = [
            {
                "candidates": [
                    {"Rect": [0, 0, 100, 40], "Actionable": True, "Ancestors": []},
                    {"Rect": [200, 0, 300, 40], "Actionable": True, "Ancestors": []},
                ]
            },
            {
                "candidates": [
                    {"Rect": [0, 0, 100, 40], "Actionable": True, "Ancestors": []},
                    {"Rect": [10, 10, 90, 30], "Actionable": True, "Ancestors": [0]},
                ]
            },
            {
                "candidates": [
                    {"Rect": [0, 0, 100, 40], "Actionable": False, "Ancestors": []},
                    {"Rect": [10, 10, 90, 30], "Actionable": False, "Ancestors": [0]},
                ]
            },
            {
                "candidates": [
                    {"Rect": [0, 0, 100, 40], "Actionable": True, "Ancestors": []},
                    {"Rect": [200, 0, 300, 40], "Actionable": False, "Ancestors": [0]},
                ]
            },
            {
                "candidates": [
                    {"Rect": [0, 0, 100, 40], "Actionable": True, "Ancestors": []},
                    {"Rect": [10, 10, 90, 30], "Actionable": False, "Ancestors": [0]},
                    {"Rect": [200, 0, 300, 40], "Actionable": True, "Ancestors": []},
                ]
            },
            {
                "candidates": [
                    {"Rect": [0, 0, 100, 40], "Actionable": True, "Ancestors": []},
                    {"Rect": [10, 10, 90, 30], "Actionable": False, "Ancestors": [0]},
                    {"Rect": [20, 10, 80, 30], "Actionable": True, "Ancestors": [0, 1]},
                ]
            },
        ]
        for case in cases:
            with self.subTest(case=case):
                result = _resolve_uia_cases([case])[0]
                self.assertEqual(result["Status"], "ambiguous")
                self.assertIsNone(result["Rect"])

    def test_single_and_malformed_candidates_are_safe(self):
        cases = [
            {"candidates": []},
            {
                "candidates": [
                    {"Rect": [10, 20, 110, 60], "Actionable": False, "Ancestors": []}
                ]
            },
            {
                "candidates": [
                    {"Rect": [10, 20, 110, 60], "Actionable": True, "Ancestors": []},
                    {"Rect": [20, 30, 100, 50], "Actionable": False},
                ]
            },
        ]
        results = _resolve_uia_cases(cases)
        self.assertEqual(results[0]["Status"], "none")
        self.assertEqual(results[1]["Status"], "found")
        self.assertEqual(results[1]["Rect"], [10, 20, 110, 60])
        self.assertEqual(results[2]["Status"], "ambiguous")
        self.assertIsNone(results[2]["Rect"])


def ocr(image, bounds, label):
    """Look for the label with Windows OCR only."""
    return guide_find._run_lookup("ocr", label, bounds, image, timeout=guide_find._HELPER_TIMEOUT)


@unittest.skipUnless(os.name == "nt", "Windows OCR is required")
class WindowsOcrTests(unittest.TestCase):
    def test_synthetic_pillow_png_is_found_and_scaled(self):
        image = _text_image("Save", fmt="PNG")
        # A 400x120 capture covers a 800x240 screen rectangle.
        bounds = (100, 200, 900, 440)
        result = ocr(image, bounds, "Save")
        self.assertIsNotNone(result)
        left, top, right, bottom = result
        self.assertGreaterEqual(left, bounds[0])
        self.assertGreaterEqual(top, bounds[1])
        self.assertLessEqual(right, bounds[2])
        self.assertLessEqual(bottom, bounds[3])
        self.assertGreater(right, left)
        self.assertGreater(bottom, top)
        # The text was drawn at (60, 30) in image pixels and is 2x scaled.
        self.assertGreaterEqual(left, 150)
        self.assertLessEqual(left, 350)
        self.assertGreaterEqual(top, 220)
        self.assertLessEqual(top, 360)
        self.assertGreaterEqual(right - left, 60)

    def test_synthetic_pillow_jpeg_is_found_with_negative_bounds(self):
        image = _text_image("Save", fmt="JPEG")
        bounds = (-900, -440, -100, -200)
        result = ocr(image, bounds, "save")
        self.assertIsNotNone(result)
        left, top, right, bottom = result
        self.assertGreaterEqual(left, bounds[0])
        self.assertGreaterEqual(top, bounds[1])
        self.assertLessEqual(right, bounds[2])
        self.assertLessEqual(bottom, bounds[3])
        self.assertGreater(right, left)
        self.assertGreater(bottom, top)
        self.assertGreaterEqual(left, -800)
        self.assertLessEqual(left, -500)
        self.assertGreaterEqual(top, -420)
        self.assertLessEqual(top, -260)
        self.assertGreaterEqual(right - left, 60)

    def test_ocr_punctuation_suffix_matches_clean_label(self):
        for text, label in (("Settings:", "Settings"), ("Save\u2026", "Save")):
            with self.subTest(text=text, label=label):
                image = _text_image(text, size=(600, 160), positions=((40, 40),))
                bounds = (0, 0, 600, 160)
                result = ocr(image, bounds, label)
                self.assertIsNotNone(result)
                left, top, right, bottom = result
                self.assertGreaterEqual(left, bounds[0])
                self.assertGreaterEqual(top, bounds[1])
                self.assertLessEqual(right, bounds[2])
                self.assertLessEqual(bottom, bounds[3])
                self.assertGreater(right, left)
                self.assertGreater(bottom, top)

    def test_ocr_does_not_match_word_substrings(self):
        for text, label in (("Unsaved", "Save"), ("Settings", "Setting")):
            with self.subTest(text=text, label=label):
                image = _text_image(text, size=(600, 160), positions=((40, 40),))
                bounds = (0, 0, 600, 160)
                self.assertIsNone(ocr(image, bounds, label))


if __name__ == "__main__":
    unittest.main()
