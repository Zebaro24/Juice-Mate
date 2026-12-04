"""Start with Windows — a per-user `Run` entry, no admin (docs/architecture.md §4).

The installed build (PyInstaller) starts its own exe. A dev checkout starts `pythonw -m juice_mate`
from the same environment, so the owner can try the toggle before there is an installer.
"""

import contextlib
import sys
import winreg
from pathlib import Path

RUN_KEY = "Software\\Microsoft\\Windows\\CurrentVersion\\Run"
# Task Manager's Startup tab and Settings → Apps → Startup switch an app off here, leaving the Run
# entry in place: a first byte that is odd means "disabled".
APPROVED_KEY = "Software\\Microsoft\\Windows\\CurrentVersion\\Explorer\\StartupApproved\\Run"
NAME = "JuiceMate"


def launch() -> list[str]:
    """How to start Juice-Mate again: the installed exe, or this environment's pythonw in a checkout."""
    if getattr(sys, "frozen", False):
        return [sys.executable]
    return [str(Path(sys.executable).with_name("pythonw.exe")), "-m", "juice_mate"]


def command() -> str:
    return " ".join(f'"{part}"' if " " in part or part.endswith(".exe") else part for part in launch())


def is_enabled() -> bool:
    try:
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, RUN_KEY) as key:
            value, _kind = winreg.QueryValueEx(key, NAME)
    except OSError:
        return False
    return bool(value) and not _disabled_by_windows()


def _disabled_by_windows() -> bool:
    try:
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, APPROVED_KEY) as key:
            state, _kind = winreg.QueryValueEx(key, NAME)
    except OSError:
        return False
    return isinstance(state, bytes) and len(state) > 0 and state[0] % 2 == 1


def set_enabled(enabled: bool) -> None:
    with winreg.OpenKey(winreg.HKEY_CURRENT_USER, RUN_KEY, 0, winreg.KEY_SET_VALUE) as key:
        if enabled:
            winreg.SetValueEx(key, NAME, 0, winreg.REG_SZ, command())
        else:
            with contextlib.suppress(FileNotFoundError):
                winreg.DeleteValue(key, NAME)
    if enabled:
        _clear_windows_switch()


def _clear_windows_switch() -> None:
    """Turning it on here also undoes "Disabled" in Task Manager — otherwise the switch would lie."""
    try:
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, APPROVED_KEY, 0, winreg.KEY_SET_VALUE) as key:
            winreg.DeleteValue(key, NAME)
    except OSError:
        pass
