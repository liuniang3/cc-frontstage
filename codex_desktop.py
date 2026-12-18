"""Public desktop links and read-only local session discovery."""

import json
import os
import threading
import time
from collections import defaultdict
from contextlib import ExitStack
from dataclasses import dataclass

from codex_events import ident, reverse_lines, tidy
from engine import Problem

DESKTOP_FAMILY = 'OpenAI.Codex_2p2nqsd0c76g0'


def package_family(ctypes, k, handle):
    from ctypes import wintypes as w

    buf = ctypes.create_unicode_buffer(256)
    size = w.UINT(len(buf))
    result = k.GetPackageFamilyName(handle, ctypes.byref(size), buf)
    if result == 0:
        return buf.value
    if result == 15700:  # APPMODEL_ERROR_NO_PACKAGE
        return ''


@dataclass(frozen=True)
class Process:
    pid: int
    parent: int
    born: int
    family: str | None = ''


def desktop_targets(processes, protected):
    by_pid = {proc.pid: proc for proc in processes}
    children = defaultdict(list)
    for proc in by_pid.values():
        children[proc.parent].append(proc)
    # An older child cannot belong to a recycled PID. Inherit exclusion on
    # ambiguous timestamps, and require strict order to infer termination.
    blocked = set(protected)
    queue = list(blocked)
    for pid in queue:
        parent = by_pid.get(pid)
        for child in children[pid]:
            if child.pid not in blocked and (not parent or parent.born <= child.born):
                blocked.add(child.pid)
                queue.append(child.pid)
    targets = [proc for proc in by_pid.values() if proc.family == DESKTOP_FAMILY and proc.pid not in blocked]
    seen = blocked | {proc.pid for proc in targets}
    for proc in targets:
        for child in children[proc.pid]:
            if child.pid not in seen and child.family == '' and proc.born < child.born:
                seen.add(child.pid)
                targets.append(child)
    return targets


def close_desktop(protected):
    if os.name != 'nt':
        raise Problem('只有 Windows 版支持强制接管。', 409)
    import ctypes as c
    from ctypes import wintypes as w

    class Entry(c.Structure):
        _fields_ = [('size', w.DWORD), ('usage', w.DWORD), ('pid', w.DWORD),
                    ('heap', c.c_size_t), ('module', w.DWORD), ('threads', w.DWORD),
                    ('parent', w.DWORD), ('priority', w.LONG), ('flags', w.DWORD),
                    ('name', w.WCHAR * 260)]

    k = c.WinDLL('kernel32', use_last_error=True)
    h, dw, bp, ft = w.HANDLE, w.DWORD, c.POINTER(w.DWORD), c.POINTER(w.FILETIME)
    for name, result, args in (
        ('CreateToolhelp32Snapshot', h, [dw, dw]),
        ('Process32FirstW', w.BOOL, [h, c.POINTER(Entry)]),
        ('Process32NextW', w.BOOL, [h, c.POINTER(Entry)]),
        ('ProcessIdToSessionId', w.BOOL, [dw, bp]),
        ('OpenProcess', h, [dw, w.BOOL, dw]),
        ('CloseHandle', w.BOOL, [h]),
        ('GetProcessTimes', w.BOOL, [h, ft, ft, ft, ft]),
        ('GetSystemTimePreciseAsFileTime', None, [ft]),
        ('GetPackageFamilyName', w.LONG, [h, c.POINTER(w.UINT), w.LPWSTR]),
        ('TerminateProcess', w.BOOL, [h, w.UINT]),
        ('WaitForSingleObject', dw, [h, dw]),
    ):
        api = getattr(k, name)
        api.restype, api.argtypes = result, args

    def ticks(value):
        return (value.dwHighDateTime << 32) | value.dwLowDateTime

    def created(handle):
        born, rest = w.FILETIME(), w.FILETIME()
        return ticks(born) if k.GetProcessTimes(handle, c.byref(born), *[c.byref(rest)] * 3) else 0

    def running(handle):
        result = k.WaitForSingleObject(handle, 0)
        if result not in (0, 258):
            raise c.WinError(c.get_last_error())
        return result == 258

    with ExitStack() as cleanup:
        session, other, before = dw(), dw(), w.FILETIME()
        if not k.ProcessIdToSessionId(os.getpid(), c.byref(session)):
            raise c.WinError(c.get_last_error())
        k.GetSystemTimePreciseAsFileTime(c.byref(before))
        snapshot = k.CreateToolhelp32Snapshot(2, 0)  # TH32CS_SNAPPROCESS
        if snapshot == c.c_void_p(-1).value:
            raise c.WinError(c.get_last_error())
        cleanup.callback(k.CloseHandle, snapshot)
        entry = Entry(size=c.sizeof(Entry))
        if not k.Process32FirstW(snapshot, c.byref(entry)):
            raise c.WinError(c.get_last_error())
        handles, processes = {}, []
        while True:
            pid = entry.pid
            if k.ProcessIdToSessionId(pid, c.byref(other)) and other.value == session.value:
                handle = k.OpenProcess(0x101000, False, pid)  # SYNCHRONIZE | QUERY_LIMITED_INFORMATION
                if handle:
                    cleanup.callback(k.CloseHandle, handle)
                    born = created(handle)
                    if 0 < born < ticks(before):
                        handles[pid] = handle
                        processes.append(Process(pid, entry.parent, born, package_family(c, k, handle)))
            if not k.Process32NextW(snapshot, c.byref(entry)):
                if c.get_last_error() != 18:  # ERROR_NO_MORE_FILES
                    raise c.WinError(c.get_last_error())
                break

        # Pin and verify every target before the first termination. A numeric
        # PID alone is never used to terminate a process from the snapshot.
        targets = []
        for proc in desktop_targets(processes, {os.getpid(), *protected}):
            if not running(handles[proc.pid]):
                continue
            handle = k.OpenProcess(0x101001, False, proc.pid)  # add PROCESS_TERMINATE
            if handle:
                cleanup.callback(k.CloseHandle, handle)
            if not handle or created(handle) != proc.born:
                if not running(handles[proc.pid]):
                    continue
                raise Problem('无法取得 Codex 桌面端的退出权限。', 409)
            targets.append(handle)

        failed = False
        for handle in targets:
            if running(handle) and not k.TerminateProcess(handle, 1) and running(handle):
                failed = True
        until = time.monotonic() + 8
        for handle in targets:
            if k.WaitForSingleObject(handle, max(0, int((until - time.monotonic()) * 1000))) != 0:
                failed = True
        if failed:
            raise Problem('未能确认 Codex 桌面端已退出。请检查桌面端后重试。', 409)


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
                    found = package_family(ctypes, k, handle) == DESKTOP_FAMILY
                finally:
                    k.CloseHandle(handle)
            return not found

        user.EnumWindows(window, 0)
        self.value = found
        return self.value
