"""Which application owns the window in the foreground (Win32).

Used to refuse the automatic paste into apps where a stray dictation does harm:
the user starts talking to one window, switches to WhatsApp meanwhile, and the
transcription (plus Enter) would land in a chat. See config.PASTE_BLOCKED_*.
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
user32.GetWindowTextLengthW.argtypes = [wt.HWND]
user32.GetWindowTextLengthW.restype = ctypes.c_int
user32.GetWindowTextW.argtypes = [wt.HWND, wt.LPWSTR, ctypes.c_int]
user32.GetWindowTextW.restype = ctypes.c_int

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


def _window_title(hwnd: int) -> str:
    length = user32.GetWindowTextLengthW(hwnd)
    buffer = ctypes.create_unicode_buffer(length + 1)
    user32.GetWindowTextW(hwnd, buffer, length + 1)
    return buffer.value


def blocked_target(process: str, title: str) -> str | None:
    """Label of the blocked app for this window, or None when pasting is allowed.

    Blocked: a desktop app listed in PASTE_BLOCKED_PROCESSES, or a browser
    (PASTE_BLOCKED_BROWSERS) whose active tab title has a PASTE_BLOCKED_TITLE_WORDS
    word, which is how WhatsApp Web (and the Store build's WebView2 window) shows up.
    """
    process = process.lower()
    if process in config.PASTE_BLOCKED_PROCESSES:
        return config.PASTE_BLOCKED_PROCESSES[process]
    if process in config.PASTE_BLOCKED_BROWSERS:
        lowered = title.lower()
        for word, label in config.PASTE_BLOCKED_TITLE_WORDS.items():
            if word in lowered:
                return label
    return None


def blocked_paste_target() -> str | None:
    """Label of the blocked app in the foreground, or None when pasting is allowed."""
    hwnd = user32.GetForegroundWindow()
    if not hwnd:
        return None
    return blocked_target(_process_name(hwnd), _window_title(hwnd))
