"""Find the installed Hermes command.

Passport talks to Hermes through its gateway and registers its tools with
``hermes mcp``. Both need the Hermes launcher, or better the installed
package's own Python, which this module finds.
"""

from __future__ import annotations

import os
import shutil
from pathlib import Path
from typing import List, Optional


def find_hermes_executable(configured: Optional[str] = None) -> Optional[str]:
    """An explicit path first, then ``hermes.exe`` and ``hermes`` on PATH."""

    if configured:
        candidate = Path(configured)
        if candidate.is_file():
            return str(candidate)
        found = shutil.which(configured)
        if found:
            return found
        return None
    return shutil.which("hermes.exe") or shutil.which("hermes")


def _launcher_candidates() -> List[str]:
    """Every ``hermes`` launcher worth trying, PATH first, then LOCALAPPDATA.

    Hermes Desktop registers a WindowsApps ``hermes.exe`` alias that wins on
    PATH but has no ``installs`` folder beside it, so the LOCALAPPDATA launcher
    is always checked too.
    """

    found: List[str] = []
    on_path = shutil.which("hermes.exe") or shutil.which("hermes")
    if on_path:
        found.append(on_path)
    local_appdata = os.environ.get("LOCALAPPDATA", "").strip()
    if local_appdata:
        candidate = Path(local_appdata) / "hermes" / "bin" / "hermes.exe"
        try:
            if candidate.is_file() and str(candidate) not in found:
                found.append(str(candidate))
        except OSError:
            pass
    return found


def _find_launcher() -> Optional[str]:
    """Locate the official ``hermes`` launcher, on PATH or in LOCALAPPDATA."""

    candidates = _launcher_candidates()
    return candidates[0] if candidates else None


def _find_package_venv(launcher: str) -> Optional[str]:
    """Find the newest package venv python beside a launcher's ``bin`` folder.

    The official launcher re-bootstraps a dependency runtime inside every
    non-default ``HERMES_HOME`` and its worker crashes, so launching the
    installed package's own venv directly is the reliable path. The venv lives
    at ``<root>\\installs\\*\\environments\\*\\venv`` and the sibling
    ``workspace\\hermes_cli\\__init__.py`` marks a usable install.
    """

    try:
        root = Path(launcher).parent.parent
    except (OSError, ValueError):
        return None
    installs = root / "installs"
    try:
        if not installs.is_dir():
            return None
    except OSError:
        return None
    best: Optional[Path] = None
    best_mtime = -1.0
    try:
        install_dirs = list(installs.glob("*"))
    except OSError:
        return None
    for install in install_dirs:
        try:
            environments = list(install.glob("environments"))
        except OSError:
            continue
        for env_root in environments:
            try:
                env_dirs = list(env_root.glob("*"))
            except OSError:
                continue
            for env in env_dirs:
                python = env / "venv" / "Scripts" / "python.exe"
                marker = env / "workspace" / "hermes_cli" / "__init__.py"
                try:
                    if not python.is_file() or not marker.is_file():
                        continue
                    mtime = python.stat().st_mtime
                except OSError:
                    continue
                if mtime > best_mtime:
                    best_mtime = mtime
                    best = python
    return str(best) if best is not None else None


def find_hermes_command(configured: Optional[str] = None) -> Optional[List[str]]:
    """Return the argv to launch Hermes ACP, or None when none is found.

    With ``configured`` set, keep the explicit-path behaviour. Otherwise find
    the official launcher and, when it has a usable package venv, run that
    venv's python directly (the launcher re-bootstraps and hangs per scope).
    """

    if configured:
        executable = find_hermes_executable(configured)
        if executable is None:
            return None
        return [executable, "acp"]
    launchers = _launcher_candidates()
    if not launchers:
        return None
    for launcher in launchers:
        python = _find_package_venv(launcher)
        if python is not None:
            return [python, "-m", "hermes_cli.main", "acp"]
    return [launchers[0], "acp"]
