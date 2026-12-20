"""Locate one visible, uniquely labelled UI target without performing actions.

The public :func:`locate` function is read-only.  It first asks UI Automation
for visible controls whose accessible name matches ``label``.  When UI
Automation has no visible match, it runs the offline Windows OCR engine on the
captured image bytes.  Any ambiguity, stale window, occlusion, password field,
malformed input, or timeout produces ``None`` instead of a guess.

:func:`controls` lists what can be clicked in a window, so that the model picks
a control instead of describing one. It reads names and places, never contents.
"""

from __future__ import annotations

import base64
import ctypes
import io
import json
import math
import os
import re
import shutil
import subprocess
import sys
import threading
import unicodedata
from typing import Any, List, NamedTuple, Optional, Tuple

from PIL import Image

_IS_WINDOWS = sys.platform == "win32"
_HELPER_TIMEOUT = 8.0
_CONTROLS_TIMEOUT = 5.0
_MAX_CONTROLS = 250
_MAX_CONTROL_NAME = 60
# A browser names its profile button after the signed-in account.
_ADDRESS = re.compile(r"[^\s@]+@[^\s@]+\.[^\s@]+")
_CREATE_NO_WINDOW = 0x08000000
_MAX_IMAGE_BYTES = 64 * 1024 * 1024
_MAX_IMAGE_PIXELS = 50_000_000
_MAX_LABEL_LENGTH = 1024
_INT32_MIN = -(2**31)
_INT32_MAX = 2**31 - 1

_MATCH_HELPERS_PS = r"""
function Test-UiaNestedRect {
    param([int[]]$Outer, [int[]]$Inner)
    if ($null -eq $Outer -or $null -eq $Inner -or
        $Outer.Length -ne 4 -or $Inner.Length -ne 4) { return $false }
    $tolerance = 1
    return ($Inner[0] -ge ($Outer[0] - $tolerance) -and
        $Inner[1] -ge ($Outer[1] - $tolerance) -and
        $Inner[2] -le ($Outer[2] + $tolerance) -and
        $Inner[3] -le ($Outer[3] + $tolerance))
}

function Test-UiaCandidateValid {
    param($Candidate)
    if ($null -eq $Candidate) { return $false }
    if ($null -eq $Candidate.PSObject.Properties['Rect']) { return $false }
    $rect = @($Candidate.Rect)
    if ($rect.Count -ne 4) { return $false }
    foreach ($value in $rect) {
        if (-not ($value -is [int] -or $value -is [long])) { return $false }
        if ($value -lt [int]::MinValue -or $value -gt [int]::MaxValue) { return $false }
    }
    if ($rect[2] -le $rect[0] -or $rect[3] -le $rect[1]) { return $false }
    if ($null -eq $Candidate.PSObject.Properties['Actionable']) { return $false }
    if (-not ($Candidate.Actionable -is [bool])) { return $false }
    if ($null -eq $Candidate.PSObject.Properties['Ancestors']) { return $false }
    return $true
}

function Resolve-UiaMatches {
    param($Candidates)
    $none = [PSCustomObject]@{ Status = 'none'; Rect = $null }
    $ambiguous = [PSCustomObject]@{ Status = 'ambiguous'; Rect = $null }
    if ($null -eq $Candidates) { return $none }
    $list = @($Candidates)
    $count = $list.Count
    if ($count -eq 0) { return $none }
    for ($i = 0; $i -lt $count; $i++) {
        if (-not (Test-UiaCandidateValid $list[$i])) { return $ambiguous }
    }
    [int[]]$parents = 0..($count - 1)
    for ($i = 0; $i -lt $count; $i++) {
        $candidate = $list[$i]
        foreach ($rawAncestor in @($candidate.Ancestors)) {
            if (-not ($rawAncestor -is [int] -or $rawAncestor -is [long])) {
                return $ambiguous
            }
            [int]$ancestorIndex = [int]$rawAncestor
            if ($ancestorIndex -lt 0 -or $ancestorIndex -ge $count -or $ancestorIndex -eq $i) {
                return $ambiguous
            }
            $ancestor = $list[$ancestorIndex]
            if ([bool]$candidate.Actionable -eq [bool]$ancestor.Actionable) { continue }
            $candidateRect = [int[]]$candidate.Rect
            $ancestorRect = [int[]]$ancestor.Rect
            $nested = (Test-UiaNestedRect -Outer $candidateRect -Inner $ancestorRect) -or
                (Test-UiaNestedRect -Outer $ancestorRect -Inner $candidateRect)
            if (-not $nested) { continue }
            $rootA = $i
            while ($parents[$rootA] -ne $rootA) { $rootA = $parents[$rootA] }
            $rootB = $ancestorIndex
            while ($parents[$rootB] -ne $rootB) { $rootB = $parents[$rootB] }
            if ($rootA -ne $rootB) { $parents[$rootA] = $rootB }
        }
    }
    $groups = @{}
    for ($i = 0; $i -lt $count; $i++) {
        $root = $i
        while ($parents[$root] -ne $root) { $root = $parents[$root] }
        if (-not $groups.ContainsKey($root)) {
            $groups[$root] = New-Object 'System.Collections.Generic.List[int]'
        }
        $groups[$root].Add($i)
    }
    if ($groups.Count -ne 1) { return $ambiguous }
    $members = $null
    foreach ($group in $groups.Values) { $members = $group }
    $actionableMembers = New-Object 'System.Collections.Generic.List[int]'
    foreach ($index in $members) {
        if ([bool]$list[$index].Actionable) { $actionableMembers.Add($index) }
    }
    if ($actionableMembers.Count -gt 1) { return $ambiguous }
    if ($actionableMembers.Count -eq 1) {
        return [PSCustomObject]@{
            Status = 'found'
            Rect = [int[]]$list[$actionableMembers[0]].Rect
        }
    }
    if ($members.Count -eq 1) {
        return [PSCustomObject]@{
            Status = 'found'
            Rect = [int[]]$list[$members[0]].Rect
        }
    }
    return $ambiguous
}
"""

_NEAR_HELPERS_PS = r"""
function Get-SpotDistance {
    param([int[]]$Rect, [int[]]$Near)
    $dx = [Math]::Max(0, [Math]::Max($Rect[0] - $Near[0], $Near[0] - $Rect[2]))
    $dy = [Math]::Max(0, [Math]::Max($Rect[1] - $Near[1], $Near[1] - $Rect[3]))
    return [Math]::Sqrt($dx * $dx + $dy * $dy)
}

# Of several controls with one name, the one clearly nearest the spot, or nothing.
# The halves of a split button touch, so they never compete with each other.
function Select-NearRect {
    param($Rects, [int[]]$Near, [int[]]$Bounds, [bool]$Strict)
    $list = @($Rects)
    if ($list.Count -eq 0 -or $null -eq $Near) { return $null }
    $size = [Math]::Max($Bounds[2] - $Bounds[0], $Bounds[3] - $Bounds[1])
    $best = $null
    $bestDistance = [double]::PositiveInfinity
    foreach ($rect in $list) {
        $distance = Get-SpotDistance -Rect $rect -Near $Near
        if ($distance -lt $bestDistance) { $best = $rect; $bestDistance = $distance }
    }
    $close = $bestDistance -le [Math]::Max(60, $size * 0.08)
    if (-not $close -and ($Strict -or $bestDistance -gt $size * 0.2)) { return $null }
    $lead = $size * 0.025
    if (-not $close) { $lead = $bestDistance }
    foreach ($rect in $list) {
        if ([object]::ReferenceEquals($rect, $best)) { continue }
        $apart = $rect[0] -gt $best[2] + 2 -or $best[0] -gt $rect[2] + 2 -or
            $rect[1] -gt $best[3] + 2 -or $best[1] -gt $rect[3] + 2
        if ($apart -and (Get-SpotDistance -Rect $rect -Near $Near) - $bestDistance -lt $lead) {
            return $null
        }
    }
    return ,([int[]]$best)
}

# An icon's accessible name has to agree with the label or the spoken caption.
function Test-RelatedName {
    param([string]$Name, [string]$Label, [string]$Caption)
    if ([string]::IsNullOrWhiteSpace($Name)) { return $false }
    $ignore = [StringComparison]::OrdinalIgnoreCase
    if ($Label -and ($Name.StartsWith($Label, $ignore) -or $Label.StartsWith($Name, $ignore))) { return $true }
    if ($Label -and [Regex]::IsMatch($Name, '(?<!\w)' + [Regex]::Escape($Label) + '(?!\w)', 'IgnoreCase')) { return $true }
    if ($Name.Length -lt 2) { return $false }
    # OK and No are names only in their own capitals.
    $case = if ($Name.Length -eq 2) { 'None' } else { 'IgnoreCase' }
    return [Regex]::IsMatch($Caption, '(?<!\w)' + [Regex]::Escape($Name) + '(?!\w)', $case)
}

# A gallery item such as "White, Table Style Light 1" shares only some words
# with "the first Light style", and "Line and Paragraph Spacing" with "Line Spacing".
function Get-SharedWordCount {
    param([string]$Name, [string]$Caption)
    $shared = 0
    foreach ($word in @([Regex]::Matches($Name, '\w{4,}') | ForEach-Object { $_.Value.ToLower() } | Select-Object -Unique)) {
        # The first six letters, so that Percent matches Percentage.
        $pattern = '(?<!\w)' + $word + 's?(?!\w)'
        if ($word.Length -ge 6) { $pattern = '(?<!\w)' + $word.Substring(0, 6) }
        if ([Regex]::IsMatch($Caption, $pattern, 'IgnoreCase')) { $shared++ }
    }
    return $shared
}

# How well a control near the spot fits the words, or 0. The spot can be a little
# off, so a name that the caption gives in full, such as "Insert Column or Bar
# Chart", counts for more than a weaker match exactly under it.
function Get-SpotScore {
    param([string]$Name, [string]$Label, [string]$Caption, [bool]$Under, [bool]$Beside, [bool]$Listed)
    $shared = 0
    if (-not $Label) { $shared = Get-SharedWordCount -Name $Name -Caption $Caption }
    $words = $Caption
    if ($Label -and -not $Under) { $words = '' }
    $named = Test-RelatedName -Name $Name -Label $Label -Caption $words
    if ($Under -and $Listed -and ($named -or $shared -ge 1)) { return 1000 }
    if ($named -and $Name.Contains(' ') -and (Test-RelatedName -Name $Name -Label '' -Caption $Caption)) { return 500 + [Math]::Min(400, $Name.Length) }
    if ($Under -and $named) { return 300 }
    if ($Under -and $shared -ge 2) { return 200 + $shared }
    if ($Beside -and $named) { return 100 }
    if ($shared -ge 2) { return $shared }
    return 0
}
"""

_PS_SCRIPT = r"""
$ErrorActionPreference = 'Stop'
$ProgressPreference = 'SilentlyContinue'
$WarningPreference = 'SilentlyContinue'
$VerbosePreference = 'SilentlyContinue'
$DebugPreference = 'SilentlyContinue'
$InformationPreference = 'SilentlyContinue'

# @@MATCH_HELPERS@@
# @@NEAR_HELPERS@@

$script:WinRtTimeoutMs = 4000

function Write-Result {
    param($Value)
    $json = $Value | ConvertTo-Json -Compress -Depth 6
    # Plain ASCII, because the console's own encoding depends on the computer.
    $json = [Regex]::Replace($json, '[^\x20-\x7e]', { param($found) '\u{0:x4}' -f [int][char]$found.Value })
    [Console]::Out.WriteLine($json)
}

function Normalize-Text {
    param([string]$Text)
    if ($null -eq $Text) { return '' }
    try { $Text = $Text.Normalize([Text.NormalizationForm]::FormKC) } catch { }
    return [Regex]::Replace($Text, '\s+', ' ').Trim()
}

function Test-ElementActionable {
    param($Element)
    $patterns = @(
        [System.Windows.Automation.InvokePattern]::Pattern,
        [System.Windows.Automation.TogglePattern]::Pattern,
        [System.Windows.Automation.SelectionItemPattern]::Pattern,
        [System.Windows.Automation.ExpandCollapsePattern]::Pattern
    )
    foreach ($pattern in $patterns) {
        try {
            $found = $Element.GetCurrentPattern($pattern)
            if ($null -ne $found) { return $true }
        } catch { }
    }
    return $false
}

$nativeSource = @'
using System;
using System.Collections.Generic;
using System.Runtime.InteropServices;
using System.Windows.Automation;
using Accessibility;

public static class PassportGuideNative
{
    [StructLayout(LayoutKind.Sequential)]
    private struct RECT { public int Left; public int Top; public int Right; public int Bottom; }

    [StructLayout(LayoutKind.Sequential)]
    private struct POINT { public int X; public int Y; }

    [DllImport("user32.dll")]
    private static extern bool IsWindow(IntPtr hWnd);
    [DllImport("user32.dll")]
    private static extern bool IsWindowVisible(IntPtr hWnd);
    [DllImport("user32.dll")]
    private static extern bool IsIconic(IntPtr hWnd);
    [DllImport("user32.dll")]
    private static extern IntPtr GetAncestor(IntPtr hWnd, uint flags);
    [DllImport("user32.dll")]
    private static extern IntPtr GetWindow(IntPtr hWnd, uint cmd);
    [DllImport("user32.dll")]
    private static extern IntPtr WindowFromPoint(POINT point);
    [DllImport("user32.dll", SetLastError = true)]
    private static extern bool GetWindowRect(IntPtr hWnd, out RECT rect);
    [DllImport("user32.dll", EntryPoint = "GetWindowLongW")]
    private static extern int WindowStyle(IntPtr hwnd, int index);
    [DllImport("user32.dll", EntryPoint = "GetWindowThreadProcessId")]
    private static extern uint WindowThread(IntPtr hwnd, IntPtr process);
    [DllImport("dwmapi.dll")]
    private static extern int DwmGetWindowAttribute(IntPtr hwnd, int attr, out RECT rect, int size);
    [DllImport("user32.dll")]
    private static extern bool SetProcessDPIAware();
    [DllImport("user32.dll")]
    private static extern IntPtr SetThreadDpiAwarenessContext(IntPtr context);

    public static void EnableDpiAwareness()
    {
        try
        {
            if (SetThreadDpiAwarenessContext(new IntPtr(-4)) == IntPtr.Zero)
            {
                SetProcessDPIAware();
            }
        }
        catch
        {
            try { SetProcessDPIAware(); } catch { }
        }
    }

    public static bool WindowExists(IntPtr hwnd)
    {
        return hwnd != IntPtr.Zero && IsWindow(hwnd) && IsWindowVisible(hwnd) && !IsIconic(hwnd);
    }

    public static int[] GetFrame(IntPtr hwnd)
    {
        RECT rect = new RECT();
        int hr = -1;
        try
        {
            hr = DwmGetWindowAttribute(hwnd, 9, out rect, Marshal.SizeOf(typeof(RECT)));
        }
        catch
        {
            hr = -1;
            rect = new RECT();
        }
        if (hr != 0 || rect.Right <= rect.Left || rect.Bottom <= rect.Top)
        {
            if (!GetWindowRect(hwnd, out rect))
            {
                return null;
            }
        }
        if (rect.Right <= rect.Left || rect.Bottom <= rect.Top)
        {
            return null;
        }
        return new int[] { rect.Left, rect.Top, rect.Right, rect.Bottom };
    }

    public static IntPtr GetRoot(IntPtr hwnd)
    {
        if (hwnd == IntPtr.Zero) return IntPtr.Zero;
        return GetAncestor(hwnd, 2);
    }

    public static IntPtr TopRootAt(int x, int y)
    {
        POINT point = new POINT();
        point.X = x;
        point.Y = y;
        IntPtr hit = WindowFromPoint(point);
        if (hit == IntPtr.Zero) return IntPtr.Zero;
        return GetAncestor(hit, 2);
    }

    public static bool IsOwnedBy(IntPtr top, IntPtr targetRoot)
    {
        // A submenu belongs to the menu that opened it, which belongs to the window.
        for (int depth = 0; depth < 8 && top != IntPtr.Zero && targetRoot != IntPtr.Zero; depth++)
        {
            if (top == targetRoot || GetAncestor(top, 2) == targetRoot) return true;
            IntPtr owner = GetWindow(top, 4);
            // A drop-down list can have no owner. It has no title bar and runs on the dialog's thread.
            if (owner == IntPtr.Zero) return (WindowStyle(top, -16) & 0xC00000) != 0xC00000 &&
                WindowThread(top, IntPtr.Zero) == WindowThread(targetRoot, IntPtr.Zero);
            top = owner;
        }
        return false;
    }

    // Every control that a click can use, in reading order. One call reads the whole
    // window. Each entry is name, group, left, top, right, bottom and "menu" or "".
    public static List<string[]> ListControls(IntPtr hwnd, int[] bounds)
    {
        List<string[]> found = new List<string[]>();
        CacheRequest request = new CacheRequest();
        request.TreeScope = TreeScope.Subtree;
        foreach (AutomationProperty property in Read) request.Add(property);
        AutomationElement root;
        using (request.Activate()) root = AutomationElement.FromHandle(hwnd);
        // Browsers, and apps built on one, describe their page only after somebody asked for it.
        for (int i = 0; i < 5 && root.Cached.ClassName.StartsWith("Chrome_WidgetWin") && !PageIsRead(root); i++)
        {
            System.Threading.Thread.Sleep(200);
            using (request.Activate()) root = AutomationElement.FromHandle(hwnd);
        }
        ListChildren(new List<AutomationElement>(new AutomationElement[] { root }), "", hwnd, GetRoot(hwnd), bounds, found, new string[] { "" });
        return found;
    }

    private static bool PageIsRead(AutomationElement element)
    {
        foreach (AutomationElement child in element.CachedChildren)
        {
            if (child.Cached.ControlType == ControlType.Document ? child.CachedChildren.Count > 0 : PageIsRead(child)) return true;
        }
        return false;
    }

    private static readonly AutomationProperty[] Clicks = {
        AutomationElement.IsInvokePatternAvailableProperty, AutomationElement.IsExpandCollapsePatternAvailableProperty,
        AutomationElement.IsSelectionItemPatternAvailableProperty, AutomationElement.IsTogglePatternAvailableProperty
    };
    private static readonly AutomationProperty[] Read = {
        AutomationElement.NameProperty, AutomationElement.BoundingRectangleProperty, AutomationElement.ControlTypeProperty,
        AutomationElement.IsOffscreenProperty, AutomationElement.IsPasswordProperty, AutomationElement.IsEnabledProperty,
        AutomationElement.NativeWindowHandleProperty, AutomationElement.FrameworkIdProperty, AutomationElement.ClassNameProperty,
        AutomationElement.HelpTextProperty,
        SelectionItemPattern.IsSelectedProperty, TogglePattern.ToggleStateProperty, Clicks[0], Clicks[1], Clicks[2], Clicks[3]
    };

    private static bool OnPage(AutomationElement element) { return element.Cached.FrameworkId == "Chrome"; }

    // A page often draws an icon, such as the dots that open a row's menu, with nothing but a tooltip to name it.
    private static bool IsIcon(AutomationElement element)
    {
        if (!OnPage(element) || element.Cached.ControlType != ControlType.Group || (element.Cached.Name ?? "").Trim() != "" ||
            (element.Cached.HelpText ?? "").Trim() == "") return false;
        foreach (char letter in Words(element, 80)) if (char.IsLetterOrDigit(letter)) return false;
        System.Windows.Rect box = element.Cached.BoundingRectangle;
        return box.Width <= 120 && box.Height <= 80;
    }

    // What sets one table row apart from the next: the first words in it.
    private static string RowName(AutomationElement row)
    {
        foreach (AutomationElement cell in row.CachedChildren)
        {
            string words = (cell.Cached.Name ?? "").Trim();
            if (words == "") words = Words(cell, 40);
            foreach (char letter in words) if (char.IsLetterOrDigit(letter)) return words + " row";
        }
        return "";
    }

    private static bool CanClick(AutomationElement element)
    {
        ControlType type = element.Cached.ControlType;
        if (element.Cached.IsOffscreen || !element.Cached.IsEnabled || element.Cached.BoundingRectangle.IsEmpty) return false;
        if (type == ControlType.Edit || IsIcon(element)) return true;
        bool invokes = true.Equals(element.GetCachedPropertyValue(Clicks[0]));
        // Spreadsheet cells can be invoked too, but a web page marks rows as such only when a click does something.
        if (type == ControlType.DataItem || type == ControlType.Header || type == ControlType.HeaderItem) return invokes && OnPage(element);
        foreach (AutomationProperty click in Clicks) if (true.Equals(element.GetCachedPropertyValue(click))) return true;
        return false;
    }

    // The words shown inside an element, such as the text of a menu entry that a web page draws itself.
    private static string Words(AutomationElement element, int most)
    {
        string words = "";
        foreach (AutomationElement child in element.CachedChildren)
        {
            if (words.Length >= most) break;
            if (child.Cached.IsOffscreen || child.Cached.IsPassword || child.Cached.ControlType == ControlType.Edit) continue;
            string name = (child.Cached.Name ?? "").Trim();
            if (name == "") name = Words(child, most - words.Length);
            if (name != "") words += (words == "" ? "" : " ") + name;
        }
        return words;
    }

    // A control without a name is called what a person would call it: by the words in it, by the
    // text before a field, or by the row that a tick box is in.
    private static string NameOf(List<AutomationElement> above, AutomationElement element, string before)
    {
        string name = (element.Cached.Name ?? "").Trim();
        if (name != "") return name;
        ControlType type = element.Cached.ControlType;
        if (type == ControlType.Edit || type == ControlType.ComboBox) return before;
        if (IsIcon(element)) return element.Cached.HelpText.Trim();
        name = Words(element, 80);
        bool small = type == ControlType.CheckBox || type == ControlType.RadioButton;
        for (int i = above.Count - 1; small && name == "" && i > 0 && i >= above.Count - 3; i--) name = Words(above[i], 80);
        return name;
    }

    // Excel's pivot pane names a whole row "Cost. CheckboxUnchecked" and puts the real box, "Cost", inside.
    private static bool IsPivotRow(string name) { return name.EndsWith(". CheckboxUnchecked") || name.EndsWith(". CheckboxChecked"); }

    // Whether a box is ticked already, so that nobody is told to tick it again and clear it.
    private static string StateOf(AutomationElement element)
    {
        ControlType type = element.Cached.ControlType;
        if (true.Equals(element.GetCachedPropertyValue(Clicks[3])))
        {
            object state = element.GetCachedPropertyValue(TogglePattern.ToggleStateProperty);
            return ToggleState.On.Equals(state) ? "on" : ToggleState.Off.Equals(state) ? "off" : "";
        }
        if (type != ControlType.RadioButton && type != ControlType.TabItem) return "";
        return true.Equals(element.GetCachedPropertyValue(SelectionItemPattern.IsSelectedProperty)) ? "on" : "";
    }

    private static bool HoldsControls(AutomationElement element)
    {
        foreach (AutomationElement child in element.CachedChildren)
            if ((child.Cached.ControlType != ControlType.Text && CanClick(child)) || HoldsControls(child)) return true;
        return false;
    }

    private static void ListChildren(List<AutomationElement> above, string group, IntPtr window, IntPtr root, int[] bounds, List<string[]> found, string[] before, bool onPage = false)
    {
        if (above.Count > 60) return;
        foreach (AutomationElement child in above[above.Count - 1].CachedChildren)
        {
            if (child.Cached.IsPassword) continue;
            IntPtr own = child.Cached.NativeWindowHandle != 0 ? (IntPtr)child.Cached.NativeWindowHandle : window;
            ControlType type = child.Cached.ControlType;
            string named = (child.Cached.Name ?? "").Trim();
            bool clickable = CanClick(child) && !IsPivotRow(named);
            // The titles of the user's other browser tabs are not the walkthrough's business.
            if (type == ControlType.TabItem && !onPage && OnPage(child) && !true.Equals(child.GetCachedPropertyValue(SelectionItemPattern.IsSelectedProperty))) continue;
            // A clickable box around other controls is the page's layout, not a control.
            if (clickable && named == "" && type != ControlType.DataItem && HoldsControls(child)) clickable = false;
            string name = clickable ? NameOf(above, child, before[0]) : named;
            if (type == ControlType.Text && named != "" && !child.Cached.IsOffscreen) before[0] = named;
            if (name != "" && clickable)
            {
                System.Windows.Rect box = child.Cached.BoundingRectangle;
                int left = (int)box.Left, top = (int)box.Top, right = (int)box.Right, bottom = (int)box.Bottom;
                // The arrow of a split button can lie over its centre, so point at the other half.
                foreach (AutomationElement part in child.CachedChildren)
                {
                    if (type == ControlType.DataItem || !CanClick(part)) continue;
                    System.Windows.Rect arrow = part.Cached.BoundingRectangle;
                    if (!arrow.Contains((left + right) / 2, (top + bottom) / 2)) continue;
                    if (arrow.Top > top + 4) bottom = (int)arrow.Top; else if (arrow.Left > left + 4) right = (int)arrow.Left;
                }
                IntPtr over = TopRootAt((left + right) / 2, (top + bottom) / 2);
                if (right - left > 3 && bottom - top > 3 && left >= bounds[0] && top >= bounds[1] && right <= bounds[2] && bottom <= bounds[3] &&
                    over != IntPtr.Zero && over == GetRoot(own))
                    found.Add(new string[] { name, type == ControlType.Edit && group == "" ? "text field" : group, left.ToString(), top.ToString(), right.ToString(), bottom.ToString(), over == root ? "" : "menu", StateOf(child) });
            }
            above.Add(child);
            string inside = type == ControlType.Group && named != "" && !IsPivotRow(named) ? named : group;
            if (onPage && type == ControlType.DataItem && named == "") { string row = RowName(child); if (row != "") inside = row; }
            ListChildren(above, inside, own, root, bounds, found, before, onPage || type == ControlType.Document);
            above.RemoveAt(above.Count - 1);
        }
    }

    [DllImport("oleacc.dll")]
    private static extern int AccessibleObjectFromWindow(IntPtr hwnd, uint id, ref Guid iid, [MarshalAs(UnmanagedType.Interface)] out IAccessible found);
    [DllImport("oleacc.dll")]
    private static extern int AccessibleChildren(IAccessible parent, int start, int count, [Out, MarshalAs(UnmanagedType.LPArray, SizeParamIndex = 2)] object[] children, out int got);

    // Word's older dialogs only answer the accessibility interface before UI Automation.
    public static List<int[]> FindInDialog(IntPtr hwnd, string label)
    {
        List<int[]> rects = new List<int[]>();
        IAccessible top;
        Guid iid = typeof(IAccessible).GUID;
        if (GetWindow(hwnd, 4) == IntPtr.Zero || AccessibleObjectFromWindow(hwnd, 0xFFFFFFFC, ref iid, out top) != 0 || top == null) return rects;
        Queue<IAccessible> waiting = new Queue<IAccessible>();
        waiting.Enqueue(top);
        for (int seen = 0; waiting.Count > 0 && seen < 400; seen++)
        {
            IAccessible parent = waiting.Dequeue();
            try
            {
                int count = parent.accChildCount, got;
                if (count <= 0 || count > 400) continue;
                object[] children = new object[count];
                AccessibleChildren(parent, 0, count, children, out got);
                for (int i = 0; i < got; i++)
                {
                    IAccessible child = children[i] as IAccessible;
                    IAccessible owner = child ?? parent;
                    object id = child == null ? children[i] : 0;
                    if (child != null) waiting.Enqueue(child);
                    try
                    {
                        string name = owner.get_accName(id);
                        int state = Convert.ToInt32(owner.get_accState(id));
                        if (name == null || (state & 0x20018000) != 0 ||
                            !name.Replace("&", "").Trim().Equals(label, StringComparison.OrdinalIgnoreCase)) continue;
                        int x, y, w, h;
                        owner.accLocation(out x, out y, out w, out h, id);
                        if (w > 0 && h > 0) rects.Add(new int[] { x, y, x + w, y + h, Convert.ToInt32(owner.get_accRole(id)) });
                    }
                    catch { }
                }
            }
            catch { }
        }
        return rects;
    }
}
'@

Add-Type -AssemblyName UIAutomationClient
Add-Type -AssemblyName UIAutomationTypes
[void](Add-Type -TypeDefinition $nativeSource -ReferencedAssemblies Accessibility, UIAutomationClient, UIAutomationTypes, WindowsBase)
Add-Type -AssemblyName System.Runtime.WindowsRuntime
[void][Windows.Media.Ocr.OcrEngine, Windows.Foundation, ContentType = WindowsRuntime]
[void][Windows.Media.Ocr.OcrResult, Windows.Foundation, ContentType = WindowsRuntime]
[void][Windows.Graphics.Imaging.BitmapDecoder, Windows.Graphics, ContentType = WindowsRuntime]
[void][Windows.Graphics.Imaging.BitmapTransform, Windows.Graphics, ContentType = WindowsRuntime]
[void][Windows.Graphics.Imaging.SoftwareBitmap, Windows.Graphics, ContentType = WindowsRuntime]
[void][Windows.Graphics.Imaging.BitmapPixelFormat, Windows.Graphics, ContentType = WindowsRuntime]
[void][Windows.Graphics.Imaging.BitmapAlphaMode, Windows.Graphics, ContentType = WindowsRuntime]
[void][Windows.Graphics.Imaging.ExifOrientationMode, Windows.Graphics, ContentType = WindowsRuntime]
[void][Windows.Graphics.Imaging.ColorManagementMode, Windows.Graphics, ContentType = WindowsRuntime]

$script:AsTaskGeneric = $null
foreach ($method in [System.WindowsRuntimeSystemExtensions].GetMethods()) {
    if ($method.Name -eq 'AsTask' -and $method.IsGenericMethodDefinition -and
        $method.GetParameters().Count -eq 1) {
        $parameterType = $method.GetParameters()[0].ParameterType
        if ($parameterType.Name -eq 'IAsyncOperation`1') {
            $script:AsTaskGeneric = $method
            break
        }
    }
}
if ($null -eq $script:AsTaskGeneric) {
    throw 'winrt task bridge unavailable'
}

function Await-Result {
    param($Operation, [Type]$ResultType, [int]$TimeoutMs)
    $method = $script:AsTaskGeneric.MakeGenericMethod($ResultType)
    $task = $method.Invoke($null, @($Operation))
    if (-not $task.Wait($TimeoutMs)) {
        throw [System.TimeoutException]::new('winrt timeout')
    }
    return $task.Result
}

function Test-WindowStillAtBounds {
    param([IntPtr]$Hwnd, [int[]]$Bounds)
    if (-not [PassportGuideNative]::WindowExists($Hwnd)) { return $false }
    if ([PassportGuideNative]::GetRoot($Hwnd) -eq [IntPtr]::Zero) { return $false }
    $frame = [PassportGuideNative]::GetFrame($Hwnd)
    if ($null -eq $frame -or $frame.Length -ne 4) { return $false }
    for ($i = 0; $i -lt 4; $i++) {
        if ([int]$frame[$i] -ne [int]$Bounds[$i]) { return $false }
    }
    return $true
}

function Test-ContainsRect {
    param([int[]]$Outer, [int[]]$Inner)
    return ($Inner[0] -ge $Outer[0] -and $Inner[1] -ge $Outer[1] -and
        $Inner[2] -le $Outer[2] -and $Inner[3] -le $Outer[3] -and
        $Inner[2] -gt $Inner[0] -and $Inner[3] -gt $Inner[1])
}

function Test-RectOverlap {
    param([int[]]$A, [int[]]$B)
    return ($A[0] -lt $B[2] -and $B[0] -lt $A[2] -and
        $A[1] -lt $B[3] -and $B[1] -lt $A[3])
}

function Test-VisibleRect {
    param([IntPtr]$Hwnd, [int[]]$Rect, [int[]]$Bounds)
    if (-not (Test-ContainsRect -Outer $Bounds -Inner $Rect)) { return $false }
    $root = [PassportGuideNative]::GetRoot($Hwnd)
    if ($root -eq [IntPtr]::Zero) { return $false }
    [double]$left = $Rect[0]
    [double]$top = $Rect[1]
    [double]$right = $Rect[2]
    [double]$bottom = $Rect[3]
    [double]$width = $right - $left
    [double]$height = $bottom - $top
    [double]$inset = [Math]::Min(4.0, [Math]::Min($width, $height) / 4.0)
    if ($inset -lt 1.0) { $inset = 0.0 }
    [double[]]$xs = @((($left + $right) / 2.0), ($left + $inset), ($right - $inset))
    [double[]]$ys = @((($top + $bottom) / 2.0), ($top + $inset), ($bottom - $inset))
    foreach ($x in $xs) {
        foreach ($y in $ys) {
            [int]$px = [int][Math]::Floor($x)
            [int]$py = [int][Math]::Floor($y)
            if ($px -lt $Bounds[0]) { $px = $Bounds[0] }
            if ($px -ge $Bounds[2]) { $px = $Bounds[2] - 1 }
            if ($py -lt $Bounds[1]) { $py = $Bounds[1] }
            if ($py -ge $Bounds[3]) { $py = $Bounds[3] - 1 }
            $topRoot = [PassportGuideNative]::TopRootAt($px, $py)
            if (-not [PassportGuideNative]::IsOwnedBy($topRoot, $root)) {
                return $false
            }
        }
    }
    return $true
}

# An open menu covers the controls behind it, so where a menu is on top the
# control has to be part of that menu.
function Test-ControlOnTop {
    param($Element, [IntPtr]$Hwnd, [int[]]$Rect, [int[]]$Bounds)
    if (-not (Test-VisibleRect -Hwnd $Hwnd -Rect $Rect -Bounds $Bounds)) { return $false }
    $top = [PassportGuideNative]::TopRootAt([int](($Rect[0] + $Rect[2]) / 2), [int](($Rect[1] + $Rect[3]) / 2))
    if ($top -eq [PassportGuideNative]::GetRoot($Hwnd)) { return $true }
    $walker = [System.Windows.Automation.TreeWalker]::RawViewWalker
    for ($node = $Element; $null -ne $node; $node = $walker.GetParent($node)) {
        $handle = [IntPtr]$node.Current.NativeWindowHandle
        if ($handle -ne [IntPtr]::Zero) { return [PassportGuideNative]::GetRoot($handle) -eq $top }
    }
    return $false
}

function Get-ElementRect {
    param($Element, [int[]]$Bounds, [bool]$RequireVisible)
    try {
        if ($RequireVisible -and [bool]$Element.Current.IsOffscreen) { return $null }
        $br = $Element.Current.BoundingRectangle
        if ($null -eq $br) { return $null }
        [double]$x = [double]$br.X
        [double]$y = [double]$br.Y
        [double]$w = [double]$br.Width
        [double]$h = [double]$br.Height
        if ([double]::IsNaN($x) -or [double]::IsInfinity($x) -or
            [double]::IsNaN($y) -or [double]::IsInfinity($y) -or
            [double]::IsNaN($w) -or [double]::IsInfinity($w) -or
            [double]::IsNaN($h) -or [double]::IsInfinity($h)) {
            return $null
        }
        if ($w -le 0.0 -or $h -le 0.0) { return $null }
        [int]$l = [int][Math]::Round($x, 0, [MidpointRounding]::AwayFromZero)
        [int]$t = [int][Math]::Round($y, 0, [MidpointRounding]::AwayFromZero)
        [int]$r = [int][Math]::Round(($x + $w), 0, [MidpointRounding]::AwayFromZero)
        [int]$b = [int][Math]::Round(($y + $h), 0, [MidpointRounding]::AwayFromZero)
        if ($l -lt $Bounds[0]) {
            if (($Bounds[0] - $l) -le 1) { $l = $Bounds[0] } else { return $null }
        }
        if ($t -lt $Bounds[1]) {
            if (($Bounds[1] - $t) -le 1) { $t = $Bounds[1] } else { return $null }
        }
        if ($r -gt $Bounds[2]) {
            if (($r - $Bounds[2]) -le 1) { $r = $Bounds[2] } else { return $null }
        }
        if ($b -gt $Bounds[3]) {
            if (($b - $Bounds[3]) -le 1) { $b = $Bounds[3] } else { return $null }
        }
        if ($r -le $l -or $b -le $t) { return $null }
        return ,([int[]]@($l, $t, $r, $b))
    } catch {
        return $null
    }
}

function Get-NamedElements {
    param($Root, [string]$Label)
    $scope = [System.Windows.Automation.TreeScope]::Descendants
    $named = New-Object System.Windows.Automation.PropertyCondition(
        [System.Windows.Automation.AutomationElement]::NameProperty, $Label,
        [System.Windows.Automation.PropertyConditionFlags]::IgnoreCase)
    $found = @($Root.FindAll($scope, $named))
    if ($found.Count -gt 0) { return $found }
    # Names can hold wide letters or odd spaces, so read every name in one call.
    $request = New-Object System.Windows.Automation.CacheRequest
    $request.Add([System.Windows.Automation.AutomationElement]::NameProperty)
    $active = $request.Activate()
    try {
        $all = $Root.FindAll($scope, [System.Windows.Automation.Automation]::ControlViewCondition)
    } finally { $active.Dispose() }
    return @(foreach ($element in $all) {
        $name = $element.Cached.Name
        if ($name -and [string]::Equals((Normalize-Text $name), $Label, [StringComparison]::OrdinalIgnoreCase)) { $element }
    })
}

function Find-Cells {
    param($Root, [string]$Address, [int[]]$Bounds)
    $all = $null
    foreach ($corner in $Address.Split(':')) {
        $named = New-Object System.Windows.Automation.PropertyCondition(
            [System.Windows.Automation.AutomationElement]::AutomationIdProperty, $corner)
        $cell = $Root.FindFirst([System.Windows.Automation.TreeScope]::Descendants, $named)
        if ($null -eq $cell) { if ($null -eq $all) { return $null }; break }
        $rect = Get-ElementRect -Element $cell -Bounds $Bounds -RequireVisible $true
        if ($null -eq $rect) { if ($null -eq $all) { return $null }; break }
        if ($null -eq $all) { $all = $rect } else {
            $all = [int[]]@([Math]::Min($all[0], $rect[0]), [Math]::Min($all[1], $rect[1]), [Math]::Max($all[2], $rect[2]), [Math]::Max($all[3], $rect[3]))
        }
    }
    return ,$all
}

function Get-PasswordRects {
    param($Root, [int[]]$Bounds)
    if ($null -eq $Root) { return @() }
    $condition = New-Object System.Windows.Automation.PropertyCondition(
        [System.Windows.Automation.AutomationElement]::IsPasswordProperty, $true)
    foreach ($element in $Root.FindAll([System.Windows.Automation.TreeScope]::Descendants, $condition)) {
        $rect = Get-ElementRect -Element $element -Bounds $Bounds -RequireVisible $true
        if ($null -ne $rect) { ,$rect }
    }
}

function Find-UiaMatches {
    param([IntPtr]$Hwnd, [string]$Label, [int[]]$Bounds)
    $none = [PSCustomObject]@{ Status = 'none'; Rect = $null }
    $rootElement = [System.Windows.Automation.AutomationElement]::FromHandle($Hwnd)
    if ($null -eq $rootElement) { return $none }
    $walker = [System.Windows.Automation.TreeWalker]::ControlViewWalker
    $elements = New-Object 'System.Collections.Generic.List[object]'
    $candidates = New-Object 'System.Collections.Generic.List[object]'
    $rectToIndex = @{}
    $elementIndex = @()
    foreach ($element in @(Get-NamedElements -Root $rootElement -Label $Label)) {
        $rect = Get-ElementRect -Element $element -Bounds $Bounds -RequireVisible $true
        if ($null -eq $rect -or -not (Test-ControlOnTop -Element $element -Hwnd $Hwnd -Rect $rect -Bounds $Bounds)) { continue }
        $ancestors = @()
        $secret = $false
        try {
            $node = $element
            while ($null -ne $node -and -not [System.Windows.Automation.Automation]::Compare($node, $rootElement)) {
                if ([bool]$node.Current.IsPassword) { $secret = $true; break }
                $node = $walker.GetParent($node)
                if ($null -ne $node) {
                    for ($i = 0; $i -lt $elements.Count; $i++) {
                        if ([System.Windows.Automation.Automation]::Compare($node, $elements[$i])) {
                            $ancestors += @($elementIndex[$i])
                        }
                    }
                }
            }
        } catch { $secret = $true }
        if ($secret) { continue }
        $actionable = Test-ElementActionable -Element $element
        $key = $rect -join ','
        if ($rectToIndex.ContainsKey($key)) {
            $index = [int]$rectToIndex[$key]
            if ($actionable) { $candidates[$index].Actionable = $true }
        } else {
            $index = $candidates.Count
            $rectToIndex[$key] = $index
            $candidates.Add([PSCustomObject]@{
                Rect = $rect
                Actionable = $actionable
                Ancestors = @($ancestors | Where-Object { $_ -ne $index } | Select-Object -Unique)
            })
        }
        $elements.Add($element)
        $elementIndex += $index
    }
    $resolution = Resolve-UiaMatches -Candidates $candidates.ToArray()
    $usable = @($candidates | Where-Object { $_.Actionable })
    if ($usable.Count -eq 0) { $usable = $candidates.ToArray() }
    $resolution | Add-Member -NotePropertyName Rects -NotePropertyValue @($usable | ForEach-Object { ,$_.Rect })
    return $resolution
}

function Get-CachedElements {
    param($Root, $Condition = [System.Windows.Automation.Automation]::ControlViewCondition)
    $type = [System.Windows.Automation.AutomationElement]
    $request = New-Object System.Windows.Automation.CacheRequest
    foreach ($property in $type::NameProperty, $type::BoundingRectangleProperty, $type::IsPasswordProperty, $type::ControlTypeProperty) {
        $request.Add($property)
    }
    if ($null -eq $Root) { return @() }
    $active = $request.Activate()
    try { return @($Root.FindAll([System.Windows.Automation.TreeScope]::Descendants, $Condition)) } finally { $active.Dispose() }
}

# "Click Column in the Charts group" must not land on Column under Sparklines.
function Find-ControlInGroup {
    param([IntPtr]$Hwnd, [int[]]$Near, [string]$Label, [string]$Caption, [int[]]$Bounds)
    $named = [Regex]::Match($Caption, '\bin the ([\w&-]+(?: [\w&-]+){0,3}?) group\b|\b[Gg]rup ([A-Z][\w-]*(?: (?:&|[A-Z][\w-]*))*)')
    if (-not $named.Success) { return $null }
    $title = $named.Groups[1].Value + $named.Groups[2].Value
    $type = [System.Windows.Automation.AutomationElement]
    $isGroup = New-Object System.Windows.Automation.PropertyCondition($type::ControlTypeProperty, [System.Windows.Automation.ControlType]::Group)
    $exact = @()
    $partial = @()
    foreach ($group in (Get-CachedElements -Root $type::FromHandle($Hwnd) -Condition $isGroup)) {
        if ($group.Cached.Name -ne $title) { continue }
        foreach ($element in (Get-CachedElements -Root $group)) {
            $name = Normalize-Text $element.Cached.Name
            if ($name -notmatch ('(?<!\w)' + [Regex]::Escape($Label) + '(?!\w)') -or $element.Cached.IsPassword -or
                -not (Test-ElementActionable -Element $element)) { continue }
            $rect = Get-ElementRect -Element $element -Bounds $Bounds -RequireVisible $true
            if ($null -eq $rect -or -not (Test-ControlOnTop -Element $element -Hwnd $Hwnd -Rect $rect -Bounds $Bounds)) { continue }
            if ($name -eq $Label) { $exact += ,$rect } else { $partial += ,$rect }
        }
    }
    foreach ($rects in $exact, $partial) {
        if ($rects.Count -eq 1) { return ,$rects[0] }
        if ($rects.Count -gt 1) { return ,(Select-NearRect -Rects $rects -Near $Near -Bounds $Bounds) }
    }
    return $null
}

function Find-ControlAtSpot {
    param([IntPtr]$Hwnd, [int[]]$Near, [string]$Label, [string]$Caption, [int[]]$Bounds)
    # "in the Font group" says where to look, not what to click.
    $Caption = [Regex]::Replace($Caption, '\b(?:in|on|under|from) the [\w& -]+? (?:group|tab|menu|section)\b|\b(?:di|pada) (?:grup|tab|menu) \w+', ' ', 'IgnoreCase')
    $all = Get-CachedElements -Root ([System.Windows.Automation.AutomationElement]::FromHandle($Hwnd))
    $reach = [Math]::Max(60, ($Bounds[2] - $Bounds[0]) * 0.08)
    $slip = [Math]::Max(24, ($Bounds[2] - $Bounds[0]) * 0.02)
    $candidates = @(foreach ($element in $all) {
        $box = $element.Cached.BoundingRectangle
        if ($box.IsEmpty) { continue }
        $away = Get-SpotDistance -Rect @([int]$box.Left, [int]$box.Top, [int]$box.Right, [int]$box.Bottom) -Near $Near
        if ($away -gt $reach) { continue }
        if ($element.Cached.IsPassword) { if ($away -eq 0) { return $null } else { continue } }
        $name = (Normalize-Text $element.Cached.Name).TrimEnd('.', [char]0x2026)
        $score = Get-SpotScore -Name $name -Label $Label -Caption $Caption -Under ($away -eq 0) -Beside ($away -le $slip) `
            -Listed ($element.Cached.ControlType -eq [System.Windows.Automation.ControlType]::ListItem)
        if ($score -gt 0) { [PSCustomObject]@{ Element = $element; Score = $score } }
    })
    foreach ($tier in ($candidates | Group-Object Score | Sort-Object { [int]$_.Name } -Descending)) {
        $rects = @()
        foreach ($entry in $tier.Group) {
            if (-not (Test-ElementActionable -Element $entry.Element)) { continue }
            $rect = Get-ElementRect -Element $entry.Element -Bounds $Bounds -RequireVisible $true
            if ($null -ne $rect -and (Test-ControlOnTop -Element $entry.Element -Hwnd $Hwnd -Rect $rect -Bounds $Bounds)) { $rects += ,$rect }
        }
        if ($rects.Count -gt 0) { return ,(Select-NearRect -Rects $rects -Near $Near -Bounds $Bounds -Strict $true) }
    }
    return $null
}

function Convert-ImageRectToScreen {
    param([double[]]$Raw, [int[]]$ImageSize, [int[]]$Bounds)
    if ($ImageSize[0] -le 0 -or $ImageSize[1] -le 0) { return $null }
    [double]$sx = ([double]($Bounds[2] - $Bounds[0])) / [double]$ImageSize[0]
    [double]$sy = ([double]($Bounds[3] - $Bounds[1])) / [double]$ImageSize[1]
    [double]$l = [double]$Bounds[0] + ([double]$Raw[0] * $sx)
    [double]$t = [double]$Bounds[1] + ([double]$Raw[1] * $sy)
    [double]$r = [double]$Bounds[0] + ([double]$Raw[2] * $sx)
    [double]$b = [double]$Bounds[1] + ([double]$Raw[3] * $sy)
    [int]$li = [int][Math]::Floor($l + 0.5)
    [int]$ti = [int][Math]::Floor($t + 0.5)
    [int]$ri = [int][Math]::Floor($r + 0.5)
    [int]$bi = [int][Math]::Floor($b + 0.5)
    if ($li -lt $Bounds[0]) { $li = $Bounds[0] }
    if ($ti -lt $Bounds[1]) { $ti = $Bounds[1] }
    if ($ri -gt $Bounds[2]) { $ri = $Bounds[2] }
    if ($bi -gt $Bounds[3]) { $bi = $Bounds[3] }
    if ($ri -le $li -or $bi -le $ti) { return $null }
    return ,([int[]]@($li, $ti, $ri, $bi))
}

function Get-OcrMatches {
    param([string]$ImageBase64, [string]$Label)
    $matchesList = New-Object 'System.Collections.Generic.List[double[]]'
    $engine = [Windows.Media.Ocr.OcrEngine]::TryCreateFromUserProfileLanguages()
    if ($null -eq $engine) {
        $languages = [Windows.Media.Ocr.OcrEngine]::AvailableRecognizerLanguages
        if ($languages.Count -gt 0) {
            $engine = [Windows.Media.Ocr.OcrEngine]::TryCreateFromLanguage($languages[0])
        }
    }
    if ($null -eq $engine) {
        return [PSCustomObject]@{ Matches = $matchesList; ImageSize = [int[]]@(0, 0) }
    }
    $bytes = [Convert]::FromBase64String($ImageBase64)
    $stream = [System.IO.MemoryStream]::new($bytes)
    $ras = $null
    $bitmap = $null
    try {
        $ras = [System.IO.WindowsRuntimeStreamExtensions]::AsRandomAccessStream($stream)
        $decoder = Await-Result -Operation ([Windows.Graphics.Imaging.BitmapDecoder]::CreateAsync($ras)) -ResultType ([Windows.Graphics.Imaging.BitmapDecoder]) -TimeoutMs $script:WinRtTimeoutMs
        $origW = [int]$decoder.PixelWidth
        $origH = [int]$decoder.PixelHeight
        if ($origW -le 0 -or $origH -le 0) {
            return [PSCustomObject]@{ Matches = $matchesList; ImageSize = [int[]]@(0, 0) }
        }
        $maxDim = [int][Windows.Media.Ocr.OcrEngine]::MaxImageDimension
        if ($maxDim -le 0 -or $maxDim -gt 6000) { $maxDim = 6000 }
        $scale = [Math]::Min(1.0, [Math]::Min([double]$maxDim / [double]$origW, [double]$maxDim / [double]$origH))
        if ($scale -lt 1.0) {
            $scaledW = [uint32][Math]::Max(1, [Math]::Floor($origW * $scale))
            $scaledH = [uint32][Math]::Max(1, [Math]::Floor($origH * $scale))
            $transform = New-Object Windows.Graphics.Imaging.BitmapTransform
            $transform.ScaledWidth = $scaledW
            $transform.ScaledHeight = $scaledH
            $bitmap = Await-Result -Operation ($decoder.GetSoftwareBitmapAsync(
                [Windows.Graphics.Imaging.BitmapPixelFormat]::Bgra8,
                [Windows.Graphics.Imaging.BitmapAlphaMode]::Premultiplied,
                $transform,
                [Windows.Graphics.Imaging.ExifOrientationMode]::IgnoreExifOrientation,
                [Windows.Graphics.Imaging.ColorManagementMode]::DoNotColorManage
            )) -ResultType ([Windows.Graphics.Imaging.SoftwareBitmap]) -TimeoutMs $script:WinRtTimeoutMs
        } else {
            $bitmap = Await-Result -Operation ($decoder.GetSoftwareBitmapAsync()) -ResultType ([Windows.Graphics.Imaging.SoftwareBitmap]) -TimeoutMs $script:WinRtTimeoutMs
        }
        $decW = [int]$bitmap.PixelWidth
        $decH = [int]$bitmap.PixelHeight
        if ($decW -le 0 -or $decH -le 0) {
            return [PSCustomObject]@{ Matches = $matchesList; ImageSize = [int[]]@($origW, $origH) }
        }
        $ocr = Await-Result -Operation ($engine.RecognizeAsync($bitmap)) -ResultType ([Windows.Media.Ocr.OcrResult]) -TimeoutMs $script:WinRtTimeoutMs
        [double]$toOrigX = [double]$origW / [double]$decW
        [double]$toOrigY = [double]$origH / [double]$decH
        foreach ($line in $ocr.Lines) {
            $words = New-Object 'System.Collections.Generic.List[object]'
            $lineText = ''
            foreach ($word in $line.Words) {
                $wordText = Normalize-Text ([string]$word.Text)
                if ([string]::IsNullOrEmpty($wordText)) { continue }
                if ($lineText.Length -gt 0) { $lineText += ' ' }
                $start = $lineText.Length
                $lineText += $wordText
                $end = $lineText.Length
                $wordRect = $word.BoundingRect
                [double]$wx = [double]$wordRect.X
                [double]$wy = [double]$wordRect.Y
                [double]$ww = [double]$wordRect.Width
                [double]$wh = [double]$wordRect.Height
                $words.Add(@{
                    Start = $start
                    End = $end
                    X = $wx
                    Y = $wy
                    R = ($wx + $ww)
                    B = ($wy + $wh)
                })
            }
            if ($words.Count -eq 0 -or $lineText.Length -eq 0) { continue }
            $searchAt = 0
            while ($searchAt -lt $lineText.Length) {
                $index = $lineText.IndexOf($Label, $searchAt, [StringComparison]::OrdinalIgnoreCase)
                if ($index -lt 0) { break }
                $matchEnd = $index + $Label.Length
                $beforeOk = ($index -eq 0 -or -not [char]::IsLetterOrDigit($lineText[$index - 1]))
                $afterOk = ($matchEnd -eq $lineText.Length -or -not [char]::IsLetterOrDigit($lineText[$matchEnd]))
                if ($beforeOk -and $afterOk) {
                    [double]$minX = [double]::PositiveInfinity
                    [double]$minY = [double]::PositiveInfinity
                    [double]$maxR = [double]::NegativeInfinity
                    [double]$maxB = [double]::NegativeInfinity
                    $overlapped = $false
                    foreach ($entry in $words) {
                        if ($entry.End -gt $index -and $entry.Start -lt $matchEnd) {
                            if ($entry.X -lt $minX) { $minX = $entry.X }
                            if ($entry.Y -lt $minY) { $minY = $entry.Y }
                            if ($entry.R -gt $maxR) { $maxR = $entry.R }
                            if ($entry.B -gt $maxB) { $maxB = $entry.B }
                            $overlapped = $true
                        }
                    }
                    if ($overlapped -and $maxR -gt $minX -and $maxB -gt $minY) {
                        $matchesList.Add([double[]]@(
                            ($minX * $toOrigX),
                            ($minY * $toOrigY),
                            ($maxR * $toOrigX),
                            ($maxB * $toOrigY)
                        ))
                    }
                }
                $searchAt = $index + 1
            }
        }
        return [PSCustomObject]@{
            Matches = $matchesList
            ImageSize = [int[]]@($origW, $origH)
        }
    } finally {
        if ($null -ne $bitmap) { try { $bitmap.Dispose() } catch { } }
        if ($null -ne $ras) { try { $ras.Dispose() } catch { } }
        try { $stream.Dispose() } catch { }
    }
}

function Invoke-GuideRequest {
    $rawInput = [Console]::In.ReadToEnd()
    if ([string]::IsNullOrWhiteSpace($rawInput)) {
        return @{ ok = $false; reason = 'input' }
    }
    $request = $rawInput | ConvertFrom-Json
    if ($null -eq $request) {
        return @{ ok = $false; reason = 'input' }
    }
    if ($request.mode -eq 'controls') {
        $hwnd = [IntPtr][int64]$request.hwnd
        $bounds = [int[]]$request.bounds
        [PassportGuideNative]::EnableDpiAwareness()
        if (-not (Test-WindowStillAtBounds -Hwnd $hwnd -Bounds $bounds)) { return @{ ok = $false; reason = 'moved' } }
        return @{ ok = $true; controls = [PassportGuideNative]::ListControls($hwnd, $bounds) }
    }
    $label = Normalize-Text ([string]$request.label)
    $near = $null
    if ($null -ne $request.near) { $near = [int[]]@([int]$request.near[0], [int]$request.near[1]) }
    if ([string]::IsNullOrWhiteSpace($label) -and $null -eq $near) {
        return @{ ok = $false; reason = 'label' }
    }
    if ($null -eq $request.bounds -or $request.bounds.Count -ne 4) {
        return @{ ok = $false; reason = 'bounds' }
    }
    $bounds = [int[]]@(
        [int]$request.bounds[0],
        [int]$request.bounds[1],
        [int]$request.bounds[2],
        [int]$request.bounds[3]
    )
    if ($bounds[2] -le $bounds[0] -or $bounds[3] -le $bounds[1]) {
        return @{ ok = $false; reason = 'bounds' }
    }
    $imageBase64 = [string]$request.image
    if ([string]::IsNullOrEmpty($imageBase64)) {
        return @{ ok = $false; reason = 'image' }
    }
    try {
        $imageBytes = [Convert]::FromBase64String($imageBase64)
    } catch {
        return @{ ok = $false; reason = 'image' }
    }
    if ($imageBytes.Length -eq 0) {
        return @{ ok = $false; reason = 'image' }
    }
    $mode = [string]$request.mode
    if ($mode -eq 'ocr') {
        $ocr = Get-OcrMatches -ImageBase64 $imageBase64 -Label $label
        if ($null -eq $ocr -or $ocr.Matches.Count -eq 0) {
            return @{ ok = $true; source = 'none' }
        }
        if ($ocr.Matches.Count -gt 1) {
            return @{ ok = $true; source = 'ambiguous' }
        }
        return @{
            ok = $true
            source = 'ocr'
            rect = $ocr.Matches[0]
            image_size = $ocr.ImageSize
        }
    }
    if ($mode -ne 'locate') {
        return @{ ok = $false; reason = 'mode' }
    }
    $hwndValue = [long]$request.hwnd
    if ($hwndValue -le 0) {
        return @{ ok = $true; source = 'none' }
    }
    $hwnd = [IntPtr]$hwndValue
    [PassportGuideNative]::EnableDpiAwareness()
    if (-not (Test-WindowStillAtBounds -Hwnd $hwnd -Bounds $bounds)) {
        return @{ ok = $true; source = 'none' }
    }
    # A cell's address can also be words on the sheet, such as a "C5" instance type.
    if ($label -cmatch '^[A-Z]{1,3}[1-9]\d{0,6}(:[A-Z]{1,3}[1-9]\d{0,6})?$') {
        $sheet = [System.Windows.Automation.AutomationElement]::FromHandle($hwnd)
        if ($sheet.Current.ClassName -eq 'XLMAIN') {
            $cell = Find-Cells -Root $sheet -Address $label -Bounds $bounds
            if ($null -eq $cell) { return @{ ok = $true; source = 'none' } }
            return @{ ok = $true; source = 'uia'; rect = $cell }
        }
    }
    $uia = [PSCustomObject]@{ Status = 'none'; Rect = $null; Rects = @() }
    if ($label -and $null -ne $near) {
        $grouped = Find-ControlInGroup -Hwnd $hwnd -Near $near -Label $label -Caption ([string]$request.caption) -Bounds $bounds
        if ($null -ne $grouped) { $uia.Status = 'found'; $uia.Rect = $grouped }
    }
    if ($label -and $uia.Status -ne 'found') { $uia = Find-UiaMatches -Hwnd $hwnd -Label $label -Bounds $bounds }
    if ($null -ne $near -and $null -eq $grouped) {
        # A one-letter icon such as B also names a column, so it has to be close by.
        if ($uia.Status -eq 'ambiguous' -or ($uia.Status -eq 'found' -and $label.Length -le 2)) {
            $chosen = Select-NearRect -Rects $uia.Rects -Near $near -Bounds $bounds -Strict ($label.Length -le 2)
            $uia.Rect = $chosen
            if ($null -ne $chosen) { $uia.Status = 'found' } elseif ($uia.Status -eq 'found') { $uia.Status = 'none' }
        }
        if ($uia.Status -ne 'found') {
            $spot = Find-ControlAtSpot -Hwnd $hwnd -Near $near -Label $label -Caption ([string]$request.caption) -Bounds $bounds
            if ($null -ne $spot) { $uia.Status = 'found'; $uia.Rect = $spot }
        }
    }
    if ($uia.Status -eq 'ambiguous') {
        return @{ ok = $true; source = 'ambiguous' }
    }
    if ($uia.Status -eq 'found') {
        if (-not (Test-WindowStillAtBounds -Hwnd $hwnd -Bounds $bounds)) {
            return @{ ok = $true; source = 'none' }
        }
        return @{ ok = $true; source = 'uia'; rect = $uia.Rect }
    }
    if ($uia.Status -ne 'none' -or -not $label) {
        return @{ ok = $true; source = 'none' }
    }
    $seen = @{}
    $inDialog = @([PassportGuideNative]::FindInDialog($hwnd, $label))
    # A box and the text in front of it share a name. The box is the one to click.
    $boxes = @($inDialog | Where-Object { $_[4] -ne 41 })
    if ($boxes.Count -gt 0) { $inDialog = $boxes }
    foreach ($found in $inDialog) {
        $rect = @($found[0..3])
        $top = [PassportGuideNative]::TopRootAt([int](($rect[0] + $rect[2]) / 2), [int](($rect[1] + $rect[3]) / 2))
        # An open drop-down list is a window of its own over the dialog.
        $inList = $found[4] -eq 34 -and [PassportGuideNative]::IsOwnedBy($top, $hwnd)
        if (($inList -or $top -eq [PassportGuideNative]::GetRoot($hwnd)) -and
            (Test-VisibleRect -Hwnd $hwnd -Rect $rect -Bounds $bounds)) { $seen[$rect -join ','] = $rect }
    }
    if ($seen.Count -eq 1) {
        return @{ ok = $true; source = 'uia'; rect = @($seen.Values)[0] }
    }
    if ($seen.Count -gt 1) {
        $chosen = Select-NearRect -Rects @($seen.Values) -Near $near -Bounds $bounds
        if ($null -eq $chosen) { return @{ ok = $true; source = 'ambiguous' } }
        return @{ ok = $true; source = 'uia'; rect = $chosen }
    }
    $ocr = Get-OcrMatches -ImageBase64 $imageBase64 -Label $label
    if ($null -eq $ocr -or $ocr.Matches.Count -eq 0) {
        return @{ ok = $true; source = 'none' }
    }
    $passwordRects = @(Get-PasswordRects -Root ([System.Windows.Automation.AutomationElement]::FromHandle($hwnd)) -Bounds $bounds)
    $visibleMatches = New-Object 'System.Collections.Generic.List[double[]]'
    $screenMatches = @()
    foreach ($rawRect in $ocr.Matches) {
        $screenRect = Convert-ImageRectToScreen -Raw $rawRect -ImageSize $ocr.ImageSize -Bounds $bounds
        if ($null -eq $screenRect) { continue }
        if (-not (Test-ContainsRect -Outer $bounds -Inner $screenRect)) { continue }
        $inPassword = $false
        foreach ($passwordRect in $passwordRects) {
            if (Test-RectOverlap -A $screenRect -B $passwordRect) {
                $inPassword = $true
                break
            }
        }
        if ($inPassword) { continue }
        if (-not (Test-VisibleRect -Hwnd $hwnd -Rect $screenRect -Bounds $bounds)) { continue }
        $visibleMatches.Add($rawRect)
        $screenMatches += ,$screenRect
    }
    if ($visibleMatches.Count -gt 1 -and $null -ne $near) {
        $chosen = Select-NearRect -Rects $screenMatches -Near $near -Bounds $bounds
        for ($i = 0; $i -lt $screenMatches.Count; $i++) {
            if ($null -ne $chosen -and ($screenMatches[$i] -join ',') -eq ($chosen -join ',')) {
                $visibleMatches = @(,$visibleMatches[$i])
                break
            }
        }
    }
    if ($visibleMatches.Count -gt 1) {
        return @{ ok = $true; source = 'ambiguous' }
    }
    if ($visibleMatches.Count -eq 0) {
        return @{ ok = $true; source = 'none' }
    }
    if (-not (Test-WindowStillAtBounds -Hwnd $hwnd -Bounds $bounds)) {
        return @{ ok = $true; source = 'none' }
    }
    return @{
        ok = $true
        source = 'ocr'
        rect = $visibleMatches[0]
        image_size = $ocr.ImageSize
    }
}

try {
    $result = Invoke-GuideRequest
    if ($null -eq $result) {
        $result = @{ ok = $false; reason = 'error' }
    }
} catch {
    $result = @{ ok = $false; reason = 'error' }
}
Write-Result -Value $result
"""

_PS_SCRIPT = _PS_SCRIPT.replace("# @@MATCH_HELPERS@@", _MATCH_HELPERS_PS)
_PS_SCRIPT = _PS_SCRIPT.replace("# @@NEAR_HELPERS@@", _NEAR_HELPERS_PS)


def _encoded_powershell(script: str) -> str:
    return base64.b64encode(script.encode("utf-16-le")).decode("ascii")


def _packed_helper() -> bytes:
    return base64.b64encode(_PS_SCRIPT.encode("utf-8")) + b"\n"


# The script is too long for a Windows command line, so it goes in on standard
# input as the first line, with the request after it.
_HELPER = _packed_helper()
_LOADER = _encoded_powershell(
    "$ErrorActionPreference='Stop';"
    "$ProgressPreference='SilentlyContinue';"
    "$b=[Convert]::FromBase64String([Console]::In.ReadLine());"
    "& ([ScriptBlock]::Create([Text.Encoding]::UTF8.GetString($b)))"
)


def _powershell_path() -> Optional[str]:
    if os.name != "nt":
        return None
    root = os.environ.get("SystemRoot", r"C:\Windows")
    candidate = os.path.join(
        root, "System32", "WindowsPowerShell", "v1.0", "powershell.exe"
    )
    if os.path.isfile(candidate):
        return candidate
    return shutil.which("powershell.exe")


def _is_int(value: Any) -> bool:
    return isinstance(value, int) and not isinstance(value, bool)


def _valid_bounds(bounds: Any) -> Optional[Tuple[int, int, int, int]]:
    if not isinstance(bounds, (tuple, list)) or len(bounds) != 4:
        return None
    values = []
    for value in bounds:
        if not _is_int(value) or value < _INT32_MIN or value > _INT32_MAX:
            return None
        values.append(value)
    left, top, right, bottom = values
    if right <= left or bottom <= top:
        return None
    return left, top, right, bottom


def _normalize_label(label: Any) -> Optional[str]:
    if not isinstance(label, str):
        return None
    text = unicodedata.normalize("NFKC", label)
    text = " ".join(text.split())
    if not text or len(text) > _MAX_LABEL_LENGTH:
        return None
    return text


def _prepare_image(image: Any) -> Optional[Tuple[bytes, Tuple[int, int]]]:
    if not isinstance(image, (bytes, bytearray, memoryview)):
        return None
    data = bytes(image)
    if not data or len(data) > _MAX_IMAGE_BYTES:
        return None
    try:
        with Image.open(io.BytesIO(data)) as opened:
            if opened.format not in ("PNG", "JPEG"):
                return None
            width, height = opened.size
            if width <= 0 or height <= 0 or width * height > _MAX_IMAGE_PIXELS:
                return None
            opened.verify()
    except Exception:
        return None
    return data, (int(width), int(height))


def _command() -> Optional[List[str]]:
    powershell = _powershell_path()
    if powershell is None:
        return None
    return [
        powershell,
        "-NoProfile",
        "-NonInteractive",
        "-Sta",
        "-WindowStyle",
        "Hidden",
        "-EncodedCommand",
        _LOADER,
    ]


# Starting the helper takes over half a second, so during a walkthrough one waits
# for the next request. Each helper answers once, and ends if Passport does.
_spare: Optional[subprocess.Popen] = None
_spare_lock = threading.Lock()


def warm() -> None:
    """Have a helper ready for the next request."""

    global _spare
    with _spare_lock:
        if not _IS_WINDOWS or (_spare is not None and _spare.poll() is None):
            return
        _spare = None
        command = _command()
        if command is None:
            return
        try:
            started = subprocess.Popen(
                command,
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.DEVNULL,
                creationflags=_CREATE_NO_WINDOW,
            )
        except OSError:
            return
        _spare = started
    try:
        started.stdin.write(_HELPER)
        started.stdin.flush()
    except OSError:
        cool()


def _take_spare() -> Optional[subprocess.Popen]:
    global _spare
    with _spare_lock:
        spare, _spare = _spare, None
    return spare


def cool() -> None:
    """End the waiting helper."""

    spare = _take_spare()
    if spare is not None:
        spare.kill()
        spare.communicate()


def _ask_spare(request: bytes, timeout: float) -> Optional[bytes]:
    spare = _take_spare()
    if spare is None:
        return None
    try:
        output, _ = spare.communicate(request, timeout=timeout)
        return output if spare.returncode == 0 else None
    except (OSError, ValueError):
        spare.kill()
        return None
    except subprocess.TimeoutExpired:
        spare.kill()
        spare.communicate()
        raise


def _run_helper(payload: dict, timeout: float = _HELPER_TIMEOUT) -> Optional[dict]:
    try:
        request = json.dumps(
            payload, ensure_ascii=True, separators=(",", ":")
        ).encode("ascii")
        output = _ask_spare(request, timeout)
        if output is None:
            command = _command()
            if command is None:
                return None
            completed = subprocess.run(
                command,
                input=_HELPER + request,
                stdout=subprocess.PIPE,
                stderr=subprocess.DEVNULL,
                timeout=timeout,
                creationflags=_CREATE_NO_WINDOW if os.name == "nt" else 0,
                check=False,
            )
            if completed.returncode != 0:
                return None
            output = completed.stdout
        if not isinstance(output, (bytes, bytearray)) or not output:
            return None
        parsed = json.loads(bytes(output).decode("utf-8-sig").strip())
        if not isinstance(parsed, dict):
            return None
        return parsed
    except (OSError, subprocess.SubprocessError, ValueError, UnicodeError, TypeError):
        return None


def _round_pixel(value: float) -> int:
    return int(math.floor(value + 0.5))


def _map_rect(
    raw_rect: Any,
    image_size: Any,
    bounds: Any,
) -> Optional[Tuple[int, int, int, int]]:
    try:
        safe_bounds = _valid_bounds(bounds)
        if safe_bounds is None:
            return None
        if not isinstance(image_size, (tuple, list)) or len(image_size) != 2:
            return None
        image_width, image_height = image_size
        if (
            not _is_int(image_width)
            or not _is_int(image_height)
            or image_width <= 0
            or image_height <= 0
        ):
            return None
        if not isinstance(raw_rect, (tuple, list)) or len(raw_rect) != 4:
            return None
        values = []
        for value in raw_rect:
            if (
                isinstance(value, bool)
                or not isinstance(value, (int, float))
                or not math.isfinite(value)
            ):
                return None
            values.append(float(value))
        x0, y0, x1, y1 = values
        if x1 <= x0 or y1 <= y0:
            return None
        left, top, right, bottom = safe_bounds
        scale_x = (right - left) / image_width
        scale_y = (bottom - top) / image_height
        screen_left = _round_pixel(left + x0 * scale_x)
        screen_top = _round_pixel(top + y0 * scale_y)
        screen_right = _round_pixel(left + x1 * scale_x)
        screen_bottom = _round_pixel(top + y1 * scale_y)
        screen_left = max(left, min(right, screen_left))
        screen_top = max(top, min(bottom, screen_top))
        screen_right = max(left, min(right, screen_right))
        screen_bottom = max(top, min(bottom, screen_bottom))
        if screen_right <= screen_left or screen_bottom <= screen_top:
            return None
        return screen_left, screen_top, screen_right, screen_bottom
    except Exception:
        return None


def _parse_result(
    response: Any,
    bounds: Tuple[int, int, int, int],
    image_size: Tuple[int, int],
) -> Optional[Tuple[int, int, int, int]]:
    if not isinstance(response, dict) or response.get("ok") is not True:
        return None
    source = response.get("source")
    if source in ("none", "ambiguous"):
        return None
    if source == "uia":
        rect = response.get("rect")
        if not isinstance(rect, (list, tuple)) or len(rect) != 4:
            return None
        if not all(_is_int(value) for value in rect):
            return None
        left, top, right, bottom = rect
        win_left, win_top, win_right, win_bottom = bounds
        if (
            left < win_left
            or top < win_top
            or right > win_right
            or bottom > win_bottom
            or right <= left
            or bottom <= top
        ):
            return None
        return left, top, right, bottom
    if source == "ocr":
        reported_size = response.get("image_size")
        if (
            not isinstance(reported_size, (list, tuple))
            or len(reported_size) != 2
            or not all(_is_int(value) for value in reported_size)
            or tuple(reported_size) != tuple(image_size)
        ):
            return None
        return _map_rect(response.get("rect"), image_size, bounds)
    return None


def _prepare_lookup(
    label: Any,
    bounds: Any,
    image: Any,
    spotted: bool = False,
) -> Optional[Tuple[str, Tuple[int, int, int, int], bytes, Tuple[int, int]]]:
    normalized_label = _normalize_label(label)
    if normalized_label is None and spotted and isinstance(label, str) and not label.strip():
        normalized_label = ""
    if normalized_label is None:
        return None
    safe_bounds = _valid_bounds(bounds)
    if safe_bounds is None:
        return None
    prepared = _prepare_image(image)
    if prepared is None:
        return None
    data, image_size = prepared
    if not _IS_WINDOWS:
        return None
    return normalized_label, safe_bounds, data, image_size


def _run_lookup(
    mode: str,
    label: Any,
    bounds: Any,
    image: Any,
    extra: Optional[dict] = None,
    timeout: float = _HELPER_TIMEOUT,
) -> Optional[Tuple[int, int, int, int]]:
    try:
        prepared = _prepare_lookup(
            label, bounds, image, spotted=bool(extra and extra.get("near"))
        )
        if prepared is None:
            return None
        normalized_label, safe_bounds, data, image_size = prepared
        payload = {
            "mode": mode,
            "label": normalized_label,
            "bounds": list(safe_bounds),
            "image": base64.b64encode(data).decode("ascii"),
        }
        if extra:
            payload.update(extra)
        response = _run_helper(payload, timeout=timeout)
        if response is None:
            return None
        return _parse_result(response, safe_bounds, image_size)
    except Exception:
        return None


def _drawn_where_measured(hwnd: int) -> bool:
    """False on a display whose scaling differs from this app's.

    The bounds are physical pixels, but Windows rescales what a system-DPI
    process draws there, so a cue would land beside its control.
    """
    try:
        user32 = ctypes.WinDLL("user32")
        set_context = user32.SetThreadDpiAwarenessContext
        set_context.argtypes, set_context.restype = [ctypes.c_void_p], ctypes.c_void_p
        own = user32.GetDpiForSystem()
        previous = set_context(ctypes.c_void_p(-4))
        if not previous:
            return True
        try:
            user32.MonitorFromWindow.argtypes = [ctypes.c_void_p, ctypes.c_uint]
            user32.MonitorFromWindow.restype = ctypes.c_void_p
            monitor = user32.MonitorFromWindow(hwnd, 2)
            x, y = ctypes.c_uint(), ctypes.c_uint()
            failed = ctypes.WinDLL("shcore").GetDpiForMonitor(
                ctypes.c_void_p(monitor), 0, ctypes.byref(x), ctypes.byref(y)
            )
        finally:
            set_context(ctypes.c_void_p(previous))
        return bool(failed) or x.value == own
    except (AttributeError, OSError):
        return True


class Control(NamedTuple):
    """Something a click can use: what it is called, where it is, and whether it is in
    an open menu. ``state`` is "on" or "off" for something that can be ticked or chosen."""

    name: str
    group: str
    rect: Tuple[int, int, int, int]
    in_menu: bool = False
    state: str = ""


def controls(hwnd: int, bounds: Tuple[int, int, int, int]) -> Tuple[Control, ...]:
    """What the user can click in the window now, or nothing when that can't be read."""

    if not _IS_WINDOWS or not ctypes.windll.user32.IsWindow(ctypes.c_void_p(hwnd)):
        return ()
    if not _drawn_where_measured(hwnd):
        return ()
    response = _run_helper(
        {"mode": "controls", "hwnd": hwnd, "bounds": list(bounds)}, timeout=_CONTROLS_TIMEOUT
    )
    rows = response.get("controls") if response and response.get("ok") is True else None
    found: dict = {}
    for row in rows if isinstance(rows, list) else ():
        try:
            name, group = (_ADDRESS.sub("…", _normalize_label(text) or "") for text in row[:2])
            rect = _valid_bounds([int(value) for value in row[2:6]])
            in_menu = row[6] == "menu"
            state = row[7] if row[7:] and row[7] in ("on", "off") else ""
        except (TypeError, ValueError, IndexError):
            continue
        if name and rect:
            found.setdefault(
                (name, rect), Control(name[:_MAX_CONTROL_NAME], group[:_MAX_CONTROL_NAME], rect, in_menu, state)
            )
    # An open menu holds the next step, so a crowded window must not push it out.
    return tuple(sorted(found.values(), key=lambda control: not control.in_menu)[:_MAX_CONTROLS])


def locate(
    hwnd: int,
    label: str,
    bounds: tuple[int, int, int, int],
    image: bytes,
    near: Optional[Tuple[int, int]] = None,
    caption: str = "",
) -> tuple[int, int, int, int] | None:
    """Return the unique visible screen-pixel LTRB for ``label`` or ``None``.

    ``bounds`` is the visible window's screen-pixel LTRB at capture time.
    ``image`` is encoded JPEG or PNG bytes, possibly resized relative to
    ``bounds``.  UI Automation is consulted first; offline Windows OCR is used
    only when UI Automation has no visible exact match.  Ambiguous, hidden,
    occluded, stale, password-field, malformed, or timed-out lookups return
    ``None``.  No input or UI action is performed.

    ``near`` is the screen pixel where the control was seen.  It picks between
    controls that share a name, and finds an icon whose accessible name agrees
    with ``label`` or ``caption``.
    """
    try:
        if not _is_int(hwnd) or hwnd <= 0 or hwnd > 0xFFFFFFFFFFFFFFFF:
            return None
    except Exception:
        return None
    if _IS_WINDOWS and not _drawn_where_measured(hwnd):
        return None
    extra: dict = {"hwnd": hwnd}
    if near is not None:
        extra.update(near=list(near), caption=caption)
    return _run_lookup("locate", label, bounds, image, extra=extra)


def _ocr_only(
    image: bytes,
    bounds: tuple[int, int, int, int],
    label: str,
    timeout: float = _HELPER_TIMEOUT,
) -> tuple[int, int, int, int] | None:
    """Run only the OCR half of the helper; used to verify Windows OCR."""
    return _run_lookup("ocr", label, bounds, image, timeout=timeout)


__all__ = ["Control", "controls", "cool", "locate", "warm"]
