"""The cells that are selected in Excel, as the text a person would copy.

Copying them would replace the user's clipboard with Excel's many formats, so the
values come from Excel itself. A range too long for one question goes along as a
sample, while the sums over it still use every row."""

from __future__ import annotations

import base64
import ctypes
import json
import os
import subprocess
import threading
from collections import Counter
from concurrent.futures import Future
from dataclasses import dataclass
from typing import Optional

from . import sums

MAX_CELL_CHARS = 12_000_000
MAX_SENT_CHARS = 60_000
_SAMPLE_ROWS = 60
_TIMEOUT = 12.0
_EXCEL_CLASS = "XLMAIN"
_NO_WINDOW = 0x08000000

_SCRIPT = r"""
$ErrorActionPreference = 'Stop'
$ProgressPreference = 'SilentlyContinue'
[Console]::OutputEncoding = New-Object Text.UTF8Encoding $false
Add-Type -TypeDefinition @"
using System; using System.Collections.Generic; using System.Globalization; using System.Runtime.InteropServices; using System.Text;
public static class PassportCells {
    [DllImport("user32.dll", CharSet = CharSet.Unicode)] private static extern IntPtr FindWindowEx(IntPtr parent, IntPtr after, string name, string title);
    [DllImport("oleacc.dll")] private static extern int AccessibleObjectFromWindow(IntPtr hwnd, uint id, ref Guid iid, [MarshalAs(UnmanagedType.IDispatch)] out object found);
    public static object Window(IntPtr hwnd) {
        IntPtr desk = FindWindowEx(hwnd, IntPtr.Zero, "XLDESK", null);
        IntPtr sheet = desk == IntPtr.Zero ? desk : FindWindowEx(desk, IntPtr.Zero, "EXCEL7", null);
        Guid dispatch = new Guid("00020400-0000-0000-C000-000000000046");
        object found;
        return sheet != IntPtr.Zero && AccessibleObjectFromWindow(sheet, 0xFFFFFFF0, ref dispatch, out found) == 0 ? found : null;
    }
    private static string Written(object value) {
        if (value == null) return "";
        if (value is DateTime) { DateTime at = (DateTime)value; return at.ToString(at.TimeOfDay == TimeSpan.Zero ? "yyyy-MM-dd" : "yyyy-MM-dd HH:mm:ss", CultureInfo.InvariantCulture); }
        if (value is double) {
            double number = (double)value;
            return Math.Abs(number) < 1e27 && Math.Abs(number) >= 1e-20 || number == 0 ? decimal.Parse(number.ToString("R", CultureInfo.InvariantCulture), NumberStyles.Float, CultureInfo.InvariantCulture).ToString(CultureInfo.InvariantCulture) : number.ToString("R", CultureInfo.InvariantCulture);
        }
        if (value is bool) return (bool)value ? "TRUE" : "FALSE";
        if (value is int) return "#ERROR";
        return Convert.ToString(value, CultureInfo.InvariantCulture).Replace("\t", " ").Replace("\r\n", " ").Replace('\n', ' ').Replace('\r', ' ').Trim();
    }
    public static void Add(StringBuilder text, object values, object seen, int most) {
        object[,] shown = seen as object[,];
        object[,] grid = values as object[,];
        if (grid == null) { text.Append(Written(values)).Append('\n'); return; }
        for (int row = grid.GetLowerBound(0); row <= grid.GetUpperBound(0) && text.Length < most; row++) {
            if (shown != null && 0.0.Equals(shown[row, 1])) continue;
            for (int column = grid.GetLowerBound(1); column <= grid.GetUpperBound(1); column++) {
                if (column > grid.GetLowerBound(1)) text.Append('\t');
                text.Append(Written(grid[row, column]));
            }
            text.Append('\n');
        }
    }
}
"@
$window = [PassportCells]::Window([IntPtr][long]$env:PASSPORT_WINDOW)
if ($null -eq $window) { exit 2 }
$range = $window.RangeSelection
if ($range.CountLarge -lt 2) { exit 3 }
$sheet = $range.Worksheet
$used = $window.Application.Intersect($range, $sheet.UsedRange)
if ($null -eq $used -or $used.CountLarge -lt 2) { exit 3 }
$text = New-Object Text.StringBuilder
$most = [int]$env:PASSPORT_MOST
foreach ($area in $used.Areas) {
    $seen = $null
    # A filter hides rows that the user doesn't see as selected. One formula asks about every row at once.
    if ($sheet.FilterMode) {
        $first = $area.Cells(1, 1).Address($false, $false)
        $seen = $sheet.Evaluate("SUBTOTAL(103,OFFSET($first,ROW(1:$($area.Rows.Count))-1,0,1,$($area.Columns.Count)))")
    }
    [PassportCells]::Add($text, $area.Value(10), $seen, $most)
    if ($text.Length -ge $most) { break }
}
$where = "'" + $sheet.Name + "'!" + $range.Address($false, $false)
ConvertTo-Json -Compress @{ where = $where; cut = ($text.Length -ge $most); text = $text.ToString() }
"""


@dataclass(frozen=True)
class Cells:
    """``text`` has every selected row with tabs between the columns."""

    where: str
    text: str

    @property
    def sent(self) -> str:
        """What goes to the model: all of it, or a sample when that is too long."""

        return sample(self.text)


def sample(text: str) -> str:
    """The first rows, with the values that each column has further down."""

    if len(text) <= MAX_SENT_CHARS:
        return text
    lines = text.splitlines()
    parts = ["\n".join(line[:600] for line in lines[:_SAMPLE_ROWS])]
    table = sums.read_table(text)
    count = len(table.rows) if table else len(lines)
    parts.append(
        f"(The selection has {count:,} rows and these are the first {_SAMPLE_ROWS}. A calculation over the "
        f"columns covers all {count:,} rows, so give its result as the result for the whole selection. Only "
        "when a question needs to read rows that aren't here, say that you saw part of them.)"
    )
    if table:
        for index, title in enumerate(table.header[:40]):
            seen = Counter(row[index] for row in table.rows)
            if len(seen) <= 60:
                values = ", ".join(f"{value[:60] or 'empty'} ({number:,})" for value, number in seen.most_common())
                parts.append(f"All values of {title[:60]}, with how many rows have each: {values}")
    return "\n".join(parts)


@dataclass(frozen=True)
class Selection:
    """Selected cells as Ask sees a selection. An edit can't go back into them."""

    text: str
    editable: bool = False


def is_excel(window: int) -> bool:
    if os.name != "nt" or not window:
        return False
    name = ctypes.create_unicode_buffer(64)
    ctypes.windll.user32.GetClassNameW(ctypes.c_void_p(window), name, 64)
    return name.value == _EXCEL_CLASS


def read_cells(window: int) -> Optional[Cells]:
    """The selected cells, or nothing for a single cell, a chart or a cell being typed in."""

    if not is_excel(window):
        return None
    script = base64.b64encode(_SCRIPT.encode("utf-16-le")).decode("ascii")
    try:
        done = subprocess.run(
            ["powershell", "-NoProfile", "-NonInteractive", "-EncodedCommand", script],
            stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
            env={**os.environ, "PASSPORT_WINDOW": str(window), "PASSPORT_MOST": str(MAX_CELL_CHARS)},
            timeout=_TIMEOUT, creationflags=_NO_WINDOW, check=False,
        )
        found = json.loads(done.stdout.decode("utf-8-sig")) if done.returncode == 0 else {}
    except (OSError, ValueError, subprocess.SubprocessError):
        return None
    text = found.get("text")
    if not isinstance(text, str) or not text.strip() or found.get("cut") is not False or "\x00" in text:
        return None
    return Cells(str(found.get("where", ""))[:200], text.rstrip("\n"))


def start_reading(window: int) -> "Optional[Future[Optional[Cells]]]":
    """Read the cells on another thread, so that nobody waits for Excel."""

    if not is_excel(window):
        return None
    found: "Future[Optional[Cells]]" = Future()

    def read() -> None:
        try:
            found.set_result(read_cells(window))
        except Exception:
            found.set_result(None)

    threading.Thread(target=read, name="passport-cells", daemon=True).start()
    return found


__all__ = ["Cells", "Selection", "is_excel", "read_cells", "sample", "start_reading"]
