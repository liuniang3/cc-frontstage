"""Public desktop links and read-only local session discovery."""

import json
import os
import threading
import time

from codex_events import ident, reverse_lines, tidy
from engine import Problem


def open_desktop(tid=None):
    uri = 'codex://threads/' + ident(tid) if tid else 'codex://threads/new'
    try:
        os.startfile(uri)
    except (AttributeError, OSError):
        raise Problem("请安装或打开 Codex 桌面端。", 409) from None
    return {"opened": True}


def desktop_title(home, tid):
    try:
        for line in reverse_lines(home / "session_index.jsonl"):
            if tid.encode() not in line:
                continue
            try:
                row = json.loads(line)
            except ValueError:
                continue
            if row.get("id") == tid:
                title = tidy(row.get("thread_name") or row.get("title"), 160)
                if title:
                    return title
    except FileNotFoundError:
        pass


def desktop_index(home, query=""):
    # This index contains titles, not conversation bodies. Never crawl unrelated transcripts.
    found = {}
    p = home / "session_index.jsonl"
    try:
        with p.open("rb") as f:
            n = max(0, p.stat().st_size - 1024 * 1024)
            f.seek(n)
            if n:
                f.readline()
            for line in f:
                try:
                    row = json.loads(line)
                    tid = ident(row["id"])
                    title = tidy(row.get("thread_name") or row.get("title"), 160)
                    if title and query.casefold() in (title + " " + tid).casefold():
                        found[tid] = {"id": tid, "title": title}
                except (ValueError, KeyError, TypeError, Problem):
                    continue
    except FileNotFoundError:
        pass
    return list(reversed(found.values()))


def watch_directory(root, stop, changed):
    """OS notifications carry no file contents; the consumer stats only linked transcripts."""
    if os.name != "nt":
        return
    import ctypes
    from ctypes import wintypes as w

    k = ctypes.WinDLL("kernel32", use_last_error=True)
    k.FindFirstChangeNotificationW.argtypes = [w.LPCWSTR, w.BOOL, w.DWORD]
    k.FindFirstChangeNotificationW.restype = w.HANDLE
    k.WaitForSingleObject.argtypes = [w.HANDLE, w.DWORD]
    k.FindNextChangeNotification.argtypes = [w.HANDLE]
    k.FindCloseChangeNotification.argtypes = [w.HANDLE]
    while not stop.is_set():
        handle = k.FindFirstChangeNotificationW(str(root), True, 1 | 8 | 16)
        if handle in (None, ctypes.c_void_p(-1).value):
            stop.wait(3)
            continue
        try:
            while not stop.is_set():
                r = k.WaitForSingleObject(handle, 800)
                if r == 258:
                    continue
                if r != 0 or not k.FindNextChangeNotification(handle):
                    break
                changed.set()
                stop.wait(0.35)
        finally:
            k.FindCloseChangeNotification(handle)


class DesktopPresence:
    """Check only top-level window owners' Windows package names, not command lines."""

    def __init__(self):
        self.at = 0
        self.value = None

    def get(self):
        if os.name != "nt" or time.monotonic() - self.at < 5:
            return self.value
        import ctypes
        from ctypes import wintypes as w

        self.at = time.monotonic()
        found = False
        k = ctypes.WinDLL("kernel32")
        user = ctypes.WinDLL("user32")
        k.OpenProcess.argtypes = [w.DWORD, w.BOOL, w.DWORD]
        k.OpenProcess.restype = w.HANDLE
        k.CloseHandle.argtypes = [w.HANDLE]
        k.GetPackageFamilyName.argtypes = [w.HANDLE, ctypes.POINTER(w.UINT), w.LPWSTR]
        user.GetWindowThreadProcessId.argtypes = [w.HWND, ctypes.POINTER(w.DWORD)]
        user.IsWindowVisible.argtypes = [w.HWND]
        fn = ctypes.WINFUNCTYPE(w.BOOL, w.HWND, w.LPARAM)
        user.EnumWindows.argtypes = [fn, w.LPARAM]
        inspected = set()

        @fn
        def window(hwnd, _):
            nonlocal found
            if not user.IsWindowVisible(hwnd):
                return True
            pid = w.DWORD()
            user.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
            if pid.value in inspected:
                return True
            inspected.add(pid.value)
            handle = k.OpenProcess(0x1000, False, pid.value)
            if handle:
                try:
                    buf = ctypes.create_unicode_buffer(256)
                    n = w.UINT(len(buf))
                    found = k.GetPackageFamilyName(
                        handle, ctypes.byref(n), buf
                    ) == 0 and buf.value.lower().startswith("openai.codex_")
                finally:
                    k.CloseHandle(handle)
            return not found

        user.EnumWindows(window, 0)
        self.value = found
        return self.value
