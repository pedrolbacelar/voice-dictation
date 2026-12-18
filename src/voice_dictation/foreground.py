"""Which application owns the window in the foreground (Win32).

Used to refuse the automatic paste everywhere but a short list of apps: the
user starts talking to one window, switches to another meanwhile, and the
transcription (plus Enter) would land in a chat or a form. Only the apps in
config.PASTE_ALLOWED_PROCESSES receive it.
"""

import ctypes
import ctypes.wintypes as wt
from pathlib import Path

from . import config

PROCESS_QUERY_LIMITED_INFORMATION = 0x1000

user32 = ctypes.WinDLL("user32", use_last_error=True)
kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)

user32.GetForegroundWindow.argtypes = []
user32.GetForegroundWindow.restype = wt.HWND
user32.GetWindowThreadProcessId.argtypes = [wt.HWND, ctypes.POINTER(wt.DWORD)]
user32.GetWindowThreadProcessId.restype = wt.DWORD

kernel32.OpenProcess.argtypes = [wt.DWORD, wt.BOOL, wt.DWORD]
kernel32.OpenProcess.restype = wt.HANDLE
kernel32.QueryFullProcessImageNameW.argtypes = [wt.HANDLE, wt.DWORD, wt.LPWSTR, ctypes.POINTER(wt.DWORD)]
kernel32.QueryFullProcessImageNameW.restype = wt.BOOL
kernel32.CloseHandle.argtypes = [wt.HANDLE]
kernel32.CloseHandle.restype = wt.BOOL


def _process_name(hwnd: int) -> str:
    """Executable file name of the process that owns hwnd, lowercase ('' if unknown)."""
    pid = wt.DWORD()
    user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
    if not pid.value:
        return ""
    handle = kernel32.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, False, pid.value)
    if not handle:
        return ""
    try:
        size = wt.DWORD(32_768)
        buffer = ctypes.create_unicode_buffer(size.value)
        if not kernel32.QueryFullProcessImageNameW(handle, 0, buffer, ctypes.byref(size)):
            return ""
        return Path(buffer.value).name.lower()
    finally:
        kernel32.CloseHandle(handle)


def blocked_target(process: str) -> str | None:
    """Label of the app that owns this window when the paste is refused, else None.

    Allowed: only the executables in PASTE_ALLOWED_PROCESSES. A window whose
    process cannot be read is refused too: when in doubt, the text is not pasted.
    """
    process = process.lower()
    if process in config.PASTE_ALLOWED_PROCESSES:
        return None
    return process.removesuffix(".exe") or "an unknown app"


def blocked_paste_target() -> str | None:
    """Label of the app in the foreground when the paste is refused, else None."""
    hwnd = user32.GetForegroundWindow()
    if not hwnd:
        return "no window"
    return blocked_target(_process_name(hwnd))
