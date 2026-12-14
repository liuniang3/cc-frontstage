"""Exercise a real Win32 window/WebView2 on an isolated profile, no provider credentials."""

import ctypes
import json
import os
from pathlib import Path
import subprocess
import sys
import time
from urllib.error import HTTPError

import pytest
from offline_lab import Lab, ROOT

pytestmark = pytest.mark.skipif(os.name != "nt", reason="Windows shell integration")


def until(fn, seconds=18):
    end = time.monotonic() + seconds
    while time.monotonic() < end:
        value = fn()
        if value:
            return value
        time.sleep(0.08)
    raise AssertionError("Timed out waiting for desktop state")


class DesktopLab(Lab):
    launch_flags = ()

    def start(self):
        for folder in ("Desktop", "Documents", "Downloads"):
            (self.home / folder).mkdir(parents=True, exist_ok=True)
        # Let COM resolve its standard shell folders inside the disposable profile.
        appdata = self.home / "AppData" / "Roaming"
        self.env["APPDATA"] = str(appdata)
        self.env["LOCALAPPDATA"] = str(self.home / "AppData" / "Local")
        for sub in (
            "Recent/CustomDestinations",
            "Recent/AutomaticDestinations",
            "Start Menu/Programs",
        ):
            (appdata / "Microsoft" / "Windows" / sub).mkdir(parents=True, exist_ok=True)
        Path(self.env["LOCALAPPDATA"]).mkdir(parents=True, exist_ok=True)
        super().start()

    def second(self, action):
        cmd = (
            [str(self.exe)]
            if self.exe
            else [sys.executable, str(ROOT / "inkharbor.py")]
        )
        return subprocess.run(
            [*cmd, "--data-dir", str(self.data), "--action", action],
            env=self.env,
            cwd=self.root,
            timeout=25,
            creationflags=subprocess.CREATE_NO_WINDOW,
        ).returncode

    def window(self):
        import win32gui as g, win32process as proc

        pid = json.loads((self.data / "instance.json").read_text())["pid"]

        def find():
            found = []
            g.EnumWindows(
                lambda w, _: (
                    found.append(w)
                    if g.GetClassName(w) == "CCFrontstage.Desktop"
                    and proc.GetWindowThreadProcessId(w)[1] == pid
                    else None
                ),
                None,
            )
            return found[0] if found else None

        return until(find)


@pytest.fixture
def desktop(tmp_path):
    lab = DesktopLab(tmp_path, os.getenv("INKHARBOR_TEST_EXE"))
    try:
        yield lab
    finally:
        lab.close()


def control(app, kind, name, seconds=10):
    el = app.child_window(title=name, control_type=kind)
    return el.wait("exists visible", timeout=seconds)


def send_desktop_text(app, text):
    import win32gui
    from pywinauto import Desktop as UI

    # A UIA element can report focus in a WebView whose Win32 window is not
    # in front. Real SendInput goes to the foreground window instead.
    hwnd = app.handle
    UI(backend="win32").window(handle=hwnd).set_focus()
    until(lambda: win32gui.GetForegroundWindow() == hwnd)
    editor = app.child_window(title="消息", control_type="Edit")
    # WebView can swap focus after an asynchronous tray activation. Reacquire
    # the fixture editor before typing; never submit until its text is exact.
    for attempt in range(3):
        box = editor.wait("exists visible enabled", timeout=10)
        box.set_focus()
        until(lambda: win32gui.GetForegroundWindow() == hwnd and box.has_keyboard_focus())
        if box.get_value() != text:
            box.type_keys("^a{BACKSPACE}" + text, with_spaces=True, turn_off_numlock=False,
                          set_foreground=False)
        try:
            until(lambda: editor.get_value() == text, seconds=2)
        except AssertionError:
            if attempt == 2:
                raise
        else:
            break
    app.child_window(title="发送", control_type="Button").wait(
        "exists visible enabled", timeout=10
    ).invoke()


def tray_labels(w):
    import win32gui as g, win32con as c, win32process

    u = ctypes.windll.user32
    # Ask the real window to perform the Explorer context-menu callback; inspect
    # the actual native popup HWND and HMENU, then dismiss only that popup.
    g.PostMessage(w, c.WM_APP + 42, (110 << 16) | 110, c.WM_CONTEXTMENU)
    thread = win32process.GetWindowThreadProcessId(w)[0]

    def popup():
        found = []
        g.EnumThreadWindows(
            thread,
            lambda h, _: found.append(h) if g.GetClassName(h) == "#32768" else None,
            None,
        )
        return found[0] if found else None

    m = until(popup)
    handle = g.SendMessage(m, 0x01E1, 0, 0)  # MN_GETHMENU
    labels = []
    for i in range(g.GetMenuItemCount(handle)):
        text = ctypes.create_unicode_buffer(100)
        u.GetMenuStringW(ctypes.c_void_p(handle), i, text, len(text), c.MF_BYPOSITION)
        if text.value:
            labels.append(text.value)
    g.PostMessage(m, c.WM_KEYDOWN, c.VK_ESCAPE, 0)
    until(lambda: not g.IsWindow(m))
    return labels


def test_desktop_window_shell_and_real_session(desktop, tmp_path):
    import win32gui as g, win32con as c, win32process
    from win32com.shell import shell
    from win32com.propsys import propsys, pscon
    import pythoncom, psutil
    from pywinauto import Desktop as UI

    lab = desktop
    w = lab.window()
    app = UI(backend="uia").window(handle=w)
    prefs = lambda: lab.api("desktop/preferences")
    state = until(lambda: (s if (s := prefs())["ready"] else None))
    assert all(state[k] for k in ("closeToTray", "tray", "shortcut", "tasks"))
    assert (
        g.IsWindowVisible(w) and g.GetWindowLong(w, c.GWL_EXSTYLE) & c.WS_EX_APPWINDOW
    )
    window_pid = win32process.GetWindowThreadProcessId(w)[1]
    link = pythoncom.CoCreateInstance(
        shell.CLSID_ShellLink,
        None,
        pythoncom.CLSCTX_INPROC_SERVER,
        shell.IID_IShellLink,
    )
    link.QueryInterface(pythoncom.IID_IPersistFile).Load(
        str(lab.data / "CC Frontstage.lnk")
    )
    assert Path(link.GetPath(0)[0]).name.lower() == (
        Path(lab.exe).name.lower() if lab.exe else "pythonw.exe"
    )
    assert str(lab.data) in link.GetArguments() and "#key=" not in link.GetArguments()
    aid = (
        link.QueryInterface(propsys.IID_IPropertyStore)
        .GetValue(pscon.PKEY_AppUserModel_ID)
        .GetValue()
    )
    assert aid.startswith("CCFrontstage.Desktop.")
    assert (
        propsys.SHGetPropertyStoreForWindow(w, propsys.IID_IPropertyStore)
        .GetValue(pscon.PKEY_AppUserModel_ID)
        .GetValue()
        == aid
    )
    indirect = (
        propsys.SHGetPropertyStoreForWindow(w, propsys.IID_IPropertyStore)
        .GetValue(pscon.PKEY_AppUserModel_RelaunchDisplayNameResource)
        .GetValue()
    )
    pretty = ctypes.create_unicode_buffer(256)
    assert (
        ctypes.windll.shlwapi.SHLoadIndirectString(indirect, pretty, 256, None) == 0
        and pretty.value == "CC Frontstage"
    )
    taskfiles = list(
        (lab.home / "AppData/Roaming/Microsoft/Windows/Recent/CustomDestinations").glob(
            "*.customDestinations-ms"
        )
    )
    tasks = b"".join(f.read_bytes() for f in taskfiles)
    for cmd in ("new", "project", "search", "settings", "updates"):
        assert ("--action " + cmd).encode("utf-16le") in tasks
    assert lab.key.encode("utf-16le") not in tasks
    processes = [
        psutil.Process(window_pid),
        *psutil.Process(window_pid).children(recursive=True),
    ]
    assert any(p.name().lower() == "msedgewebview2.exe" for p in processes)
    assert all(
        lab.key not in " ".join(p.cmdline()) for p in processes if p.is_running()
    )
    assert tray_labels(w) == [
        "打开 CC Frontstage",
        "新建对话",
        "添加项目文件夹…",
        "搜索会话",
        "连接与设置",
        "软件更新",
        "退出 CC Frontstage…",
    ]
    box = control(app, "Edit", "消息")
    box.set_edit_text("未发送的桌面草稿")
    g.PostMessage(w, c.WM_CLOSE, 0, 0)
    until(lambda: not g.IsWindowVisible(w))
    assert lab.api("health")["desktop"] and lab.second("open") == 0
    until(lambda: g.IsWindowVisible(w))
    assert lab.window() == w
    assert control(app, "Edit", "消息").get_value() == "未发送的桌面草稿"
    g.ShowWindow(w, c.SW_MINIMIZE)
    until(lambda: g.IsIconic(w))
    assert g.IsWindowVisible(w)
    g.PostMessage(w, c.WM_APP + 42, 0, 0x400)  # NIN_SELECT
    until(lambda: g.IsWindowVisible(w) and not g.IsIconic(w))
    assert lab.second("updates") == 0
    check = control(app, "Button", "检查更新")
    until(check.has_keyboard_focus)
    control(app, "CheckBox", "关闭窗口时驻留通知区").toggle()
    until(lambda: not prefs()["closeToTray"])
    control(app, "Button", "关闭弹窗").invoke()
    g.PostMessage(w, c.WM_CLOSE, 0, 0)
    control(app, "Button", "取消").invoke()
    assert lab.second("search") == 0
    search = control(app, "Edit", "搜索对话")
    until(search.has_keyboard_focus)
    assert lab.second("project") == 0
    control(app, "Button", "关闭弹窗").invoke()
    assert lab.second("new") == 0
    send_desktop_text(app, "PINE-27")
    control(app, "Text", "收到。这里是本机验收回复，不消耗线上额度。", 30)
    cid = lab.api("chats")["chats"][0]["id"]
    assert lab.api(f"chats/{cid}")["messages"][0]["text"] == "PINE-27"
    until(lambda: not lab.api("health")["busy"])
    app.child_window(title="停止", control_type="Button").wait_not(
        "visible", timeout=10
    )
    send_desktop_text(app, "RECALL_MARKER")
    control(app, "Text", "记得：PINE-27。", 30)
    assert lab.mock.calls[-1]["prior_marker"]
    with pytest.raises(HTTPError) as err:
        lab.api("desktop/activate", "POST", {"action": "not-a-command"})
    assert err.value.code == 400
    with pytest.raises(HTTPError) as err:
        lab.api("desktop/preferences", "PATCH", {"closeToTray": "true"})
    assert err.value.code == 400
    g.PostMessage(w, c.WM_CLOSE, 0, 0)
    control(app, "Button", "确认退出").invoke()
    assert lab.proc.wait(timeout=20) == 0 and not (lab.data / "instance.json").exists()
    lab.start()
    until(lambda: prefs()["ready"])
    assert prefs()["closeToTray"] is False and len(lab.api("chats")["chats"]) == 1


def file_dialog(lab, title=None):
    import win32gui as g, win32process
    import psutil
    from pywinauto import Desktop as UI

    def find():
        p = psutil.Process(lab.proc.pid)
        pids = {p.pid, *(q.pid for q in p.children(recursive=True))}
        found = []
        g.EnumWindows(
            lambda w, _: (
                found.append(w)
                if g.IsWindowVisible(w)
                and g.GetClassName(w) == "#32770"
                and win32process.GetWindowThreadProcessId(w)[1] in pids
                and (not title or g.GetWindowText(w) == title)
                else None
            ),
            None,
        )
        if found:
            return UI(backend="win32").window(handle=found[0])

    return until(find)


def complete_file_dialog(dialog, path):
    import win32gui
    from pywinauto import Desktop as UI

    # Wait for the real filename editor and its committed value. Posting a
    # bare WM_COMMAND/IDOK as the shell initializes can accept an empty name.
    hwnd = dialog.handle
    root = UI(backend="uia").window(handle=hwnd)
    if win32gui.GetWindowText(hwnd) == "导出会话为 Markdown":
        edit = root.child_window(auto_id="FileNameControlHost", control_type="ComboBox").child_window(control_type="Edit")
    else:
        edit = root.child_window(auto_id="1148", control_type="Edit")
    edit.wait("visible enabled ready", timeout=10)
    edit.set_edit_text(str(path))
    until(lambda: edit.get_value() == str(path))
    accept = root.child_window(auto_id="1", control_type="Button")
    accept.wait("visible enabled ready", timeout=10).invoke()
    until(lambda: not win32gui.IsWindowVisible(hwnd))


def test_desktop_export_attachment_and_resident_generation(desktop, tmp_path):
    import threading
    import win32gui as g, win32con as c
    from pywinauto import Desktop as UI, mouse

    lab = desktop
    w = lab.window()
    app = UI(backend="uia").window(handle=w)
    until(lambda: lab.api("desktop/preferences")["ready"])
    sample = tmp_path / "桌面附件.txt"
    sample.write_text("南山样本", "utf8")

    def click_visible(kind, name):
        target = control(app, kind, name)
        # WebView can finish laying out the composer after its HWND becomes ready.
        # A point somewhere in the right top-level window is not necessarily on the button.
        screen = UI(backend="uia")
        previous = None

        def usable_point():
            nonlocal previous
            if g.GetForegroundWindow() != w or not target.is_enabled():
                previous = None
                return None
            rect = target.rectangle()
            point = ((rect.left + rect.right)//2, (rect.top + rect.bottom)//2)
            if g.GetAncestor(g.WindowFromPoint(point), c.GA_ROOT) != w:
                previous = None
                return None
            hit = screen.from_point(*point)
            for _ in range(4):
                if not hit: break
                if hit.element_info == target.element_info:
                    stable = previous == point
                    previous = point
                    return point if stable else None
                hit = hit.parent()
            previous = None
            return None

        mouse.click(coords=until(usable_point))

    UI(backend="win32").window(handle=w).set_focus()
    # Trusted clicks keep WebView's transient user activation for pickers and downloads.
    click_visible("Button", "添加材料")
    complete_file_dialog(file_dialog(lab), sample)
    control(app, "Button", "移除 桌面附件.txt")
    send_desktop_text(app, "FILE_MARKER")
    control(app, "Text", "材料摘要：南山样本。", 30)
    until(lambda: not lab.api("health")["busy"])
    click_visible("Button", "对话选项")
    click_visible("MenuItem", "导出 Markdown")
    out = tmp_path / "导出 样本.md"
    complete_file_dialog(file_dialog(lab, "导出会话为 Markdown"), out)
    until(lambda: out.is_file() and "材料摘要：南山样本。" in out.read_text("utf-8-sig"))
    gate = lab.mock.markdown_continue = threading.Event()
    try:
        send_desktop_text(app, "MARKDOWN_STREAM_QA")
        until(lambda: lab.api("health")["busy"])
        g.PostMessage(w, c.WM_CLOSE, 0, 0)
        until(lambda: not g.IsWindowVisible(w))
        with pytest.raises(HTTPError) as blocked:
            lab.api("quit", "POST", {})
        assert blocked.value.code == 409 and lab.api("health")["busy"]
        gate.set()
        until(lambda: not lab.api("health")["busy"], 30)
        assert not g.IsWindowVisible(w) and lab.second("open") == 0
        control(app, "Text", "排版完成。", 20)
    finally:
        gate.set()


def test_tray_exit_confirms_and_stops_all_live_sessions(desktop):
    import threading
    import win32gui as g, win32con as c
    from pywinauto import Desktop as UI

    lab = desktop
    w = lab.window()
    app = UI(backend="uia").window(handle=w)
    until(lambda: lab.api("desktop/preferences")["ready"])
    gate = lab.mock.markdown_continue = threading.Event()
    ids = [lab.api("chats", "POST", {})["id"] for _ in range(2)]
    runs = [lab.turn(cid, "MARKDOWN_STREAM_QA") for cid in ids]
    try:
        for rid in runs:
            until(lambda: lab.api(f"runs/{rid}")["text"])
        g.PostMessage(w, c.WM_CLOSE, 0, 0)
        until(lambda: not g.IsWindowVisible(w))
        # Same native dispatcher as the tray's Quit command (desktop/shell.h).
        g.PostMessage(w, c.WM_APP + 41, 7, 0)
        control(app, "Button", "停止任务并退出").invoke()
        assert lab.proc.wait(timeout=25) == 0
        gate.set()
        lab.start()
        assert lab.api("runs")["runs"] == []
        for cid in ids:
            saved = lab.api(f"chats/{cid}")["messages"][-1]
            assert saved["state"] == "stopped" and "流式预览" in saved["text"]
    finally:
        gate.set()


def test_webview_zoom_shortcuts_resize_native_controls(desktop):
    import win32gui as g, win32con as c
    from pywinauto import Desktop as UI, keyboard

    w = desktop.window()
    app = UI(backend="uia").window(handle=w)
    until(lambda: desktop.api("desktop/preferences")["ready"])
    g.SetWindowPos(w, None, 0, 0, 930, 615, c.SWP_NOZORDER | c.SWP_NOMOVE)
    UI(backend="win32").window(handle=w).set_focus()
    control(app, "Edit", "消息").set_focus()
    target = control(app, "Button", "添加材料")
    original = target.rectangle().height()

    def send(keys):
        assert g.GetForegroundWindow() == w
        keyboard.send_keys(keys, vk_packet=False, turn_off_numlock=False)

    def height():
        return target.rectangle().height()

    send("^{VK_ADD}"); until(lambda: height() > original + 1)
    first_step = height()
    send("^{VK_ADD}"); until(lambda: height() > first_step + 1)
    send("^{VK_SUBTRACT}"); until(lambda: abs(height() - first_step) <= 1)
    send("^0"); until(lambda: abs(height() - original) <= 1)
    send("^{VK_SUBTRACT}"); until(lambda: height() < original - 1)
    send("^0"); until(lambda: abs(height() - original) <= 1)
    assert not desktop.mock.calls



def test_custom_caption_preserves_window_semantics(desktop):
    import win32gui as g, win32api as a, win32con as c
    from pywinauto import Desktop as UI, keyboard, mouse

    w = desktop.window(); app = UI(backend="uia").window(handle=w)
    until(lambda: desktop.api("desktop/preferences")["ready"])
    g.SetWindowPos(w, None, 100, 94, 900, 630, c.SWP_NOZORDER)
    UI(backend="win32").window(handle=w).set_focus()
    dpi = ctypes.windll.user32.GetDpiForWindow(w)
    px = lambda n: (n*dpi+48)//96
    normal = g.GetWindowRect(w)
    assert g.GetClientRect(w)[3] == normal[3]-normal[1]  # no stock caption
    assert g.GetWindowText(w) == "CC Frontstage"
    x0, y0, x1, y1 = normal
    y = y0 + px(25); edge = x1-px(6); ww = px(46)
    maximize, close, drag = (edge-ww-ww//2, y), (edge-ww//2, y), (edge-3*ww-px(18), y)
    hit = lambda p: g.SendMessage(w, c.WM_NCHITTEST, 0, a.MAKELONG(*p))
    assert hit(maximize) == c.HTMAXBUTTON  # Win11 Snap Layouts contract
    assert hit(close) == c.HTCLOSE and hit(drag) == c.HTCAPTION
    assert hit((x1-2, (y0+y1)//2)) == c.HTRIGHT and hit((x0+70,y0+1)) == c.HTTOP
    assert g.WindowFromPoint(maximize) == w
    brand = (x0+px(24), y)
    mouse.press(coords=brand)
    try:
        time.sleep(.12)
        mouse.move(coords=(brand[0]+9,brand[1]+3))
        time.sleep(.23)
        mouse.move(coords=(brand[0]+48,brand[1]+21))
        time.sleep(.18)
    finally:
        mouse.release(coords=(brand[0]+48,brand[1]+21))
    until(lambda: g.GetWindowRect(w)[0] >= x0 + 25)
    left, top, right, _ = g.GetWindowRect(w)
    drag = (right-px(6)-3*ww-px(18),top+px(25))
    assert hit(drag) == c.HTCAPTION and g.WindowFromPoint(drag) == w
    mouse.move(coords=drag)
    time.sleep(ctypes.windll.user32.GetDoubleClickTime()/1000 + .1)
    mouse.double_click(coords=drag)
    until(lambda: ctypes.windll.user32.IsZoomed(w))
    monitor = a.GetMonitorInfo(a.MonitorFromWindow(w, c.MONITOR_DEFAULTTONEAREST))["Work"]
    client = g.GetClientRect(w)
    assert g.ClientToScreen(w, (0,0)) == monitor[:2]
    assert g.ClientToScreen(w, client[2:]) == monitor[2:]
    # Restore via the actual native caption button; then verify WebView buttons
    # share the top bar but still accept click/keyboard interaction.
    point=(monitor[2]-ww-ww//2,monitor[1]+px(22))
    mouse.click(coords=point); until(lambda: not ctypes.windll.user32.IsZoomed(w))
    left, top, _, _ = g.GetWindowRect(w)
    click_brand=(left+px(24),top+px(25))
    mouse.move(coords=click_brand); time.sleep(.22)
    mouse.double_click(coords=click_brand)
    until(lambda: ctypes.windll.user32.IsZoomed(w))
    mouse.click(coords=point); until(lambda: not ctypes.windll.user32.IsZoomed(w))
    control(app,"Button","切换项目").click_input()
    control(app,"Button","关闭弹窗").invoke()
    control(app,"Edit","消息").set_focus()
    # The fixture machine already registers Alt+Space globally; post the real
    # Win32 key message without interfering with that unrelated hotkey owner.
    from ctypes import wintypes
    from win32process import GetWindowThreadProcessId

    class GuiThreadInfo(ctypes.Structure):
        _fields_ = [("cbSize", wintypes.DWORD), ("flags", wintypes.DWORD)] + [
            (name, wintypes.HWND) for name in ("active", "focus", "capture", "menu", "move", "caret")
        ] + [("rcCaret", wintypes.RECT)]

    info = GuiThreadInfo(); info.cbSize = ctypes.sizeof(info)
    thread, _ = GetWindowThreadProcessId(w)
    def system_menu_open():
        # On newer Windows the native menu can sit on DWM's composed surface;
        # observe the owning GUI thread, not a desktop-global #32768 lookup.
        return bool(ctypes.windll.user32.GetGUIThreadInfo(thread, ctypes.byref(info))
                    and info.flags & c.GUI_INMENUMODE and info.menu == w)

    anchor = control(app,"Edit","消息").rectangle()
    mouse.click(coords=(anchor.left+15, anchor.top+10))
    until(lambda: g.GetForegroundWindow() == w)
    time.sleep(.2)
    g.PostMessage(w, c.WM_SYSKEYDOWN, c.VK_SPACE, 1 << 29)
    try:
        until(system_menu_open,8)
    finally:
        keyboard.send_keys("{ESC}",vk_packet=False,turn_off_numlock=False)
    until(lambda: not system_menu_open())
    mouse.click(coords=(g.GetWindowRect(w)[2]-px(6)-ww//2,g.GetWindowRect(w)[1]+px(25)))
    until(lambda: not g.IsWindowVisible(w))
    assert desktop.second("open") == 0
    until(lambda: g.IsWindowVisible(w))
    assert not desktop.mock.calls


def test_hashed_shell_icon_changes_only_with_contents(tmp_path):
    import hashlib
    from desktop_host import shell_icon

    source = tmp_path / "source.ico"
    source.write_bytes(b"first synthetic image")
    blocked = tmp_path / "not-a-directory"
    blocked.write_bytes(b"keep me")
    folders = [blocked, tmp_path / "profile-icons"]
    first, changed = shell_icon(source, folders)
    assert changed and first.name == "ccfrontstage-" + hashlib.sha256(source.read_bytes()).hexdigest()[:16] + ".ico"
    assert first.read_bytes() == source.read_bytes()
    before = first.stat().st_mtime_ns
    assert shell_icon(source, folders) == (first, False) and first.stat().st_mtime_ns == before
    source.write_bytes(b"second synthetic image")
    second, changed = shell_icon(source, folders)
    assert changed and second != first and first.read_bytes() == b"first synthetic image"
    assert blocked.read_bytes() == b"keep me" and second.read_bytes() == source.read_bytes()


def test_taskbar_shell_repairs_only_icon_and_is_idempotent(desktop):
    import hashlib
    import pythoncom
    from win32com.shell import shell
    from win32com.propsys import propsys, pscon

    lab = desktop
    primary = lab.data / "CC Frontstage.lnk"
    ico = ROOT / "packaging" / "ccfrontstage.ico"
    name = "ccfrontstage-" + hashlib.sha256(ico.read_bytes()).hexdigest()[:16] + ".ico"
    def ready():
        until(lambda: lab.api("desktop/preferences")["ready"])
        return propsys.SHGetPropertyStoreForWindow(lab.window(), propsys.IID_IPropertyStore)
    def link(path=None):
        item = pythoncom.CoCreateInstance(shell.CLSID_ShellLink, None, pythoncom.CLSCTX_INPROC_SERVER, shell.IID_IShellLink)
        if path: item.QueryInterface(pythoncom.IID_IPersistFile).Load(str(path))
        return item
    def snapshot(path):
        l = link(path)
        return (l.GetPath(0)[0], l.GetArguments(), l.GetDescription(), l.GetWorkingDirectory(),
                l.GetHotkey(), l.GetShowCmd(), l.QueryInterface(propsys.IID_IPropertyStore).GetValue(pscon.PKEY_AppUserModel_ID).GetValue())
    window = ready()
    exe, args = snapshot(primary)[:2]
    wanted = (Path(exe).parent if lab.exe else lab.data / "shell-icons") / name
    assert wanted.read_bytes() == ico.read_bytes()
    assert window.GetValue(pscon.PKEY_AppUserModel_RelaunchIconResource).GetValue() == str(wanted) + ",0"
    del window
    lab.halt()
    root = lab.data / "Shell"
    mine = [primary, root / "Desktop" / "renamed.lnk", root / "Programs" / "Sub" / "custom.lnk", root / "User Pinned" / "TaskBar" / "pin.lnk"]
    other = mine[-1].with_name("unrelated.lnk")
    for path in [*mine, other]:
        path.parent.mkdir(parents=True, exist_ok=True)
        l = link()
        l.SetPath(exe if path != other else str(Path(os.environ['WINDIR']) / 'notepad.exe'))
        l.SetArguments(args + ' --action settings'); l.SetWorkingDirectory(str(lab.root)); l.SetDescription('User description '+path.stem)
        l.SetHotkey(0x0231); l.SetShowCmd(3); l.SetIconLocation(exe, 0)
        store = l.QueryInterface(propsys.IID_IPropertyStore)
        store.SetValue(pscon.PKEY_AppUserModel_ID, propsys.PROPVARIANTType('Test.Shortcut.'+path.stem)); store.Commit()
        l.QueryInterface(pythoncom.IID_IPersistFile).Save(str(path), True)
    before = {p: snapshot(p) for p in mine}; unrelated = other.read_bytes(), other.stat().st_mtime_ns
    lab.start(); window = ready()
    assert window.GetValue(pscon.PKEY_AppUserModel_RelaunchIconResource).GetValue() == str(wanted) + ",0"
    del window
    assert all(snapshot(p)==before[p] and link(p).GetIconLocation()==(str(wanted),0) for p in mine)
    assert (other.read_bytes(),other.stat().st_mtime_ns) == unrelated
    stamp = {p:(p.read_bytes(),p.stat().st_mtime_ns) for p in [*mine, wanted]}
    lab.halt(); lab.start(); ready()
    assert {p:(p.read_bytes(),p.stat().st_mtime_ns) for p in stamp} == stamp


def test_completion_options_and_native_badge(desktop):
    from ctypes import wintypes
    import win32con as c
    import win32gui as g
    from pywinauto import Desktop as UI

    lab = desktop
    w = lab.window()
    app = UI(backend="uia").window(handle=w)
    prefs = lambda: lab.api("desktop/preferences")
    state = until(lambda: (state if (state := prefs())["ready"] else None))
    assert not state["completionBadge"] and not state["completionSound"] and state["completionCount"] == 0

    def minimize():
        # Drive the real Win32 state directly, without racing a WebView/UIA focus handoff.
        assert ctypes.windll.user32.ShowWindowAsync(wintypes.HWND(w), c.SW_SHOWMINNOACTIVE)
        until(lambda: g.IsIconic(w))

    def complete():
        cid = lab.api("chats", "POST", {})["id"]
        run = lab.turn(cid, "Completion notification QA")
        assert lab.finish(run)[0]["state"] == "done"

    def badged(count, location):
        state = prefs()
        return state["completionCount"] == count and state["completionBadgeLocation"] == location

    assert lab.second("settings") == 0
    badge = control(app, "CheckBox", "任务栏数字角标")
    sound = control(app, "CheckBox", "任务结束提示音")
    assert not badge.get_toggle_state() and not sound.get_toggle_state()
    badge.toggle()
    until(lambda: prefs()["completionBadge"])
    assert not prefs()["completionSound"]
    dialog_close = app.child_window(title="关闭弹窗", control_type="Button")
    dialog_close.wait("exists visible", timeout=10).invoke()
    dialog_close.wait_not("visible", timeout=10)

    minimize()
    complete()
    until(lambda: badged(1, "taskbar"))
    complete()
    until(lambda: badged(2, "taskbar"))
    assert g.IsIconic(w)  # A completion never restores/activates the window.
    assert lab.second("open") == 0
    until(lambda: g.IsWindowVisible(w) and not g.IsIconic(w))
    UI(backend="win32").window(handle=w).set_focus()
    until(lambda: g.GetForegroundWindow() == w and badged(0, None))
    complete()
    assert badged(0, None)

    g.PostMessage(w, c.WM_CLOSE, 0, 0)
    until(lambda: not g.IsWindowVisible(w))
    complete()
    until(lambda: badged(1, "tray"))
    assert not g.IsWindowVisible(w)
    lab.api("desktop/preferences", "PATCH", {"completionBadge": False})
    until(lambda: badged(0, None))
    complete()
    assert badged(0, None)
    lab.api("desktop/preferences", "PATCH", {"completionSound": True})
    lab.halt()
    lab.start()
    state = until(lambda: (state if (state := prefs())["ready"] else None))
    assert state["completionSound"] and not state["completionBadge"] and state["completionCount"] == 0
