// STA Win32 host. No scripting bridge, shell commands, remote UI or provider SDK.
#include "shell.h"
#include "frame.h"
#include <dwmapi.h>
#include <windowsx.h>
#include <WebView2.h>
#include <wrl.h>
#include <shellapi.h>
#include <shlwapi.h>
#include <shobjidl.h>
#include <commdlg.h>
#include <urlmon.h>
#include <gdiplus.h>
#include <mmsystem.h>
#include <atomic>
#include <deque>
#include <algorithm>

using namespace Microsoft::WRL;
using namespace ink;
using Notify = int(WINAPI *)(int);
namespace {
constexpr UINT actionMsg = WM_APP + 41, trayMsg = WM_APP + 42, failMsg = WM_APP + 43, saveMsg = WM_APP + 44;
constexpr UINT zoomMsg = WM_APP + 45, frameMsg = WM_APP + 46;
constexpr UINT startupTimer = 1, trayTimer = 2;
constexpr PCWSTR title = L"CC Frontstage";
std::atomic<HWND> target{nullptr};
std::atomic<unsigned> status{0}; // native handles never cross the HTTP API
struct Text {
    LPWSTR ptr = nullptr;
    LPWSTR *operator&() { return &ptr; }
    ~Text() { CoTaskMemFree(ptr); }
    std::wstring str() const { return ptr ? ptr : L""; }
};
struct State {
    HWND window = nullptr;
    HICON icon = nullptr, smallIcon = nullptr;
    bool ownedIcon = false, ownedSmallIcon = false, tray = false, closeToTray = true, ready = false;
    UINT taskbarCreated = 0, taskbarButtonCreated = 0;
    ComPtr<ITaskbarList3> taskbar;
    ULONG_PTR graphics = 0;
    HICON completionIcon = nullptr;
    unsigned completions = 0, badgeLabel = 0;
    UINT badgeSize = 0;
    bool completionSound = false, completionBadge = false;
    int result = 0;
    ShellSpec spec;
    Frame frame;
    Notify notify = nullptr;
    std::wstring origin, auth, profile;
    std::deque<int> queue;
    ComPtr<ICoreWebView2DownloadStartingEventArgs> save;
    ComPtr<ICoreWebView2Deferral> saveDeferral;
    ComPtr<ICoreWebView2Controller> ctl;
    ComPtr<ICoreWebView2> view;
} h;

std::wstring completionDescription() {
    return std::to_wstring(h.completions) + L" 项任务结束";
}
HICON makeCompletionIcon(UINT size, unsigned label) {
    using namespace Gdiplus;
    Bitmap bitmap(size, size, PixelFormat32bppARGB);
    const REAL side = static_cast<REAL>(size);
    {
        Graphics draw(&bitmap);
        draw.Clear(Color(0, 0, 0, 0));
        draw.SetSmoothingMode(SmoothingModeAntiAlias);
        draw.SetTextRenderingHint(TextRenderingHintAntiAliasGridFit);
        const SolidBrush border(Color(255, 248, 246, 255)), fill(Color(255, 89, 54, 184));
        const SolidBrush text(Color(255, 255, 255, 255));
        const REAL inset = side / 16;
        draw.FillEllipse(&border, 0.f, 0.f, side, side);
        draw.FillEllipse(&fill, inset, inset, side - 2 * inset, side - 2 * inset);
        FontFamily family(L"Segoe UI");
        Font font(&family, side * (label < 10 ? .69f : .55f), FontStyleBold, UnitPixel);
        StringFormat center;
        center.SetAlignment(StringAlignmentCenter);
        center.SetLineAlignment(StringAlignmentCenter);
        center.SetFormatFlags(StringFormatFlagsNoWrap | StringFormatFlagsNoClip);
        auto value = label < 10 ? std::to_wstring(label) : L"9+";
        draw.DrawString(value.c_str(), -1, &font, RectF(0.f, -inset / 2, side, side), &center, &text);
    }
    HICON icon{};
    return bitmap.GetHICON(&icon) == Ok ? icon : nullptr;
}
void trayAppearance(NOTIFYICONDATAW &d) {
    d.hIcon = !IsWindowVisible(h.window) && h.completionIcon ? h.completionIcon : h.smallIcon;
    auto tip = h.completions ? std::wstring(title) + L" · " + completionDescription() : title;
    wcscpy_s(d.szTip, tip.c_str());
}
void refreshCompletion() {
    const UINT size = MulDiv(16, GetDpiForWindow(h.window), 96);
    const unsigned label = std::min(10u, h.completions);
    HICON previous = nullptr;
    if (h.badgeSize != size || h.badgeLabel != label) {
        previous = h.completionIcon;
        h.completionIcon = label && h.graphics ? makeCompletionIcon(size, label) : nullptr;
        h.badgeSize = size;
        h.badgeLabel = label;
    }
    const bool visible = IsWindowVisible(h.window);
    unsigned location = 0;
    if (h.taskbar && visible) {
        const auto description = completionDescription();
        if (SUCCEEDED(h.taskbar->SetOverlayIcon(h.window, h.completionIcon,
                     h.completionIcon ? description.c_str() : nullptr)) && h.completionIcon)
            location = 16;
    }
    if (h.tray) {
        NOTIFYICONDATAW d{};
        d.cbSize = sizeof(d);
        d.hWnd = h.window;
        d.uID = 1;
        d.uFlags = NIF_ICON | NIF_TIP | NIF_SHOWTIP;
        trayAppearance(d);
        if (Shell_NotifyIconW(NIM_MODIFY, &d) && !visible && h.completionIcon)
            location = 32;
    }
    if (previous) DestroyIcon(previous);
    // Ready/shortcut/tray bits remain in the low nibble; the count is read on request.
    status = (status.load() & 15u) | location | (h.completions << 8);
}
void clearCompletion() {
    if (h.completions) {
        h.completions = 0;
        refreshCompletion();
    }
}
bool viewingWindow() {
    return IsWindowVisible(h.window) && !IsIconic(h.window) &&
           GetAncestor(GetForegroundWindow(), GA_ROOTOWNER) == h.window;
}
void show() {
    ShowWindow(h.window, IsIconic(h.window) ? SW_RESTORE : SW_SHOW);
    if (h.ctl)
        h.ctl->put_IsVisible(TRUE);
    if (!SetForegroundWindow(h.window)) {
        FLASHWINFO info{sizeof(info), h.window, FLASHW_TRAY, 2, 0};
        FlashWindowEx(&info);
    }
    if (viewingWindow()) clearCompletion();
    else if (h.completions) refreshCompletion();
    if (h.ctl)
        h.ctl->MoveFocus(COREWEBVIEW2_MOVE_FOCUS_REASON_PROGRAMMATIC);
}
void tray(bool add) {
    NOTIFYICONDATAW d{};
    d.cbSize = sizeof(d);
    d.hWnd = h.window;
    d.uID = 1;
    d.uFlags = NIF_ICON | NIF_TIP | NIF_MESSAGE | NIF_SHOWTIP;
    d.uCallbackMessage = trayMsg;
    trayAppearance(d);
    h.tray = add && Shell_NotifyIconW(NIM_ADD, &d);
    if (!add)
        Shell_NotifyIconW(NIM_DELETE, &d);
    if (h.tray) {
        d.uVersion = NOTIFYICON_VERSION_4;
        Shell_NotifyIconW(NIM_SETVERSION, &d);
        status.fetch_or(1);
        KillTimer(h.window, trayTimer);
    } else {
        status.fetch_and(~1u);
        if (add) {
            SetTimer(h.window, trayTimer, 5000, nullptr);
            if (!IsWindowVisible(h.window))
                show();
        }
    }
}
void action(int id) {
    if (id == TaskCompleted) {
        if (h.completionSound)
            PlaySoundW(L"SystemAsterisk", nullptr, SND_ALIAS | SND_ASYNC | SND_NODEFAULT | SND_NOSTOP | SND_SYSTEM);
        if (h.completionBadge && !viewingWindow()) {
            h.completions = std::min(h.completions + 1, 999999u);
            refreshCompletion();
        }
        return;
    }
    if (id == SoundOn || id == SoundOff) { h.completionSound = id == SoundOn; return; }
    if (id == BadgeOn || id == BadgeOff) {
        h.completionBadge = id == BadgeOn;
        if (!h.completionBadge) clearCompletion();
        return;
    }
    if (id == End) {
        DestroyWindow(h.window);
        return;
    }
    if (id == ToTray || id == ToExit) {
        h.closeToTray = id == ToTray;
        return;
    }
    if (id < Open || id > Quit)
        return;
    show();
    if (id == Open)
        return;
    if (id == Quit && !h.ready) {
        if (MessageBoxW(h.window, L"退出本机工作台？已有对话会保留。", title,
                        MB_YESNO | MB_ICONQUESTION | MB_DEFBUTTON2) == IDYES &&
            !h.notify(TryExit))
            MessageBoxW(h.window, L"请先停止正在生成的回答。", title, MB_OK | MB_ICONINFORMATION);
    } else if (!h.ready) {
        if (h.queue.size() < 32)
            h.queue.push_back(id);
    } else if (h.view)
        h.view->PostWebMessageAsString(actionName(id));
}
void frameState() {
    if (!h.view || !h.ctl || !h.ready) return;
    double zoom = 1.0;
    h.ctl->get_ZoomFactor(&zoom);
    auto message = L"frame:" + std::to_wstring(zoom) + L":" + (IsZoomed(h.window) ? L"1:" : L"0:") + (h.frame.active ? L"1" : L"0");
    h.view->PostWebMessageAsString(message.c_str());
}
void fit() {
    if (!h.frame.surface || IsIconic(h.window)) return;
    auto rc = h.frame.layout();
    if (h.ctl) h.ctl->put_Bounds(rc);
}
void failed() {
    if (h.window)
        PostMessageW(h.window, failMsg, 0, 0);
}
bool external(const std::wstring &url) {
    if (!(url.starts_with(L"https://") || url.starts_with(L"http://")) ||
        url.find_first_of(L"\\\r\n\t") != std::wstring::npos)
        return false;
    // The operating system only receives a user-selected, canonical HTTP(S) URI.
    ComPtr<IUri> uri;
    if (FAILED(CreateUri(url.c_str(), Uri_CREATE_CANONICALIZE, 0, &uri)))
        return false;
    BSTR host = nullptr, user = nullptr;
    uri->GetHost(&host);
    uri->GetUserInfo(&user);
    bool ok = host && *host && (!user || !*user) && _wcsicmp(host, L"127.0.0.1") &&
              _wcsicmp(host, L"localhost") && _wcsicmp(host, L"[::1]");
    SysFreeString(host);
    SysFreeString(user);
    return ok;
}
void saveMarkdown(ICoreWebView2DownloadStartingEventArgs *a) {
    ComPtr<ICoreWebView2DownloadOperation> op;
    Text uri, dest;
    if (FAILED(a->get_DownloadOperation(&op)) || FAILED(op->get_Uri(&uri)) ||
        !uri.str().starts_with(L"blob:" + h.origin + L"/"))
        return;
    a->get_ResultFilePath(&dest);
    std::wstring name = dest.str();
    name = name.substr(name.find_last_of(L"/\\") + 1);
    if (name.size() < 3 || name.size() > 150 || _wcsicmp(name.c_str() + name.size() - 3, L".md"))
        name = L"对话.md";
    ComPtr<IFileSaveDialog> dialog;
    if (FAILED(CoCreateInstance(CLSID_FileSaveDialog, nullptr, CLSCTX_INPROC_SERVER, IID_PPV_ARGS(&dialog))))
        return;
    FILEOPENDIALOGOPTIONS opts{};
    COMDLG_FILTERSPEC spec{L"Markdown (*.md)", L"*.md"};
    if (FAILED(dialog->GetOptions(&opts)) ||
        FAILED(dialog->SetOptions(opts | FOS_FORCEFILESYSTEM | FOS_OVERWRITEPROMPT | FOS_PATHMUSTEXIST |
                                  FOS_NOCHANGEDIR)) ||
        FAILED(dialog->SetFileTypes(1, &spec)) || FAILED(dialog->SetDefaultExtension(L"md")) ||
        FAILED(dialog->SetFileName(name.c_str())))
        return;
    // Keep export history independent of unrelated system/project pickers. A previous
    // removable or deleted project folder must not prevent the Save dialog from opening.
    static const GUID exportDialogID{
        0x3a1e2b08, 0xe41b, 0x43a1, {0xb6, 0x15, 0x08, 0x2e, 0x19, 0xb9, 0xf5, 0x21}};
    dialog->SetClientGuid(exportDialogID);
    dialog->SetTitle(L"导出会话为 Markdown");
    ComPtr<IShellItem> item;
    Text path;
    if (SUCCEEDED(dialog->Show(h.window)) && SUCCEEDED(dialog->GetResult(&item)) &&
        SUCCEEDED(item->GetDisplayName(SIGDN_FILESYSPATH, &path)) &&
        SUCCEEDED(a->put_ResultFilePath(path.ptr)))
        a->put_Cancel(FALSE);
}
HRESULT configure(ICoreWebView2Controller *controller) {
    if (!h.window)
        return E_ABORT;
    h.ctl = controller;
    HRESULT hr = controller->get_CoreWebView2(&h.view);
    if (FAILED(hr))
        return hr;
    auto v = h.view.Get();
    ComPtr<ICoreWebView2Settings> prefs;
    if (FAILED(hr = v->get_Settings(&prefs)))
        return hr;
    prefs->put_AreDevToolsEnabled(FALSE);
    prefs->put_AreHostObjectsAllowed(FALSE);
    prefs->put_IsStatusBarEnabled(FALSE);
    prefs->put_AreDefaultContextMenusEnabled(FALSE);
    prefs->put_AreDefaultScriptDialogsEnabled(FALSE);
    prefs->put_IsZoomControlEnabled(FALSE);  // The host handles the three explicit shortcuts below.
    ComPtr<ICoreWebView2Settings3> p3;
    if (SUCCEEDED(prefs.As(&p3)))
        p3->put_AreBrowserAcceleratorKeysEnabled(FALSE);
    EventRegistrationToken reg{};
    if (FAILED(hr = controller->add_AcceleratorKeyPressed(
                   Callback<ICoreWebView2AcceleratorKeyPressedEventHandler>([](auto *, auto *a) -> HRESULT {
                       COREWEBVIEW2_KEY_EVENT_KIND kind{};
                       UINT key = 0;
                       if (FAILED(a->get_KeyEventKind(&kind)) || FAILED(a->get_VirtualKey(&key))) return S_OK;
                       COREWEBVIEW2_PHYSICAL_KEY_STATUS physical{};
                       a->get_PhysicalKeyStatus(&physical);
                       if (key == VK_SPACE && (kind == COREWEBVIEW2_KEY_EVENT_KIND_KEY_DOWN ||
                           kind == COREWEBVIEW2_KEY_EVENT_KIND_SYSTEM_KEY_DOWN) &&
                           (physical.IsMenuKeyDown || (GetKeyState(VK_MENU) & 0x8000))) {
                           a->put_Handled(TRUE);
                           PostMessageW(h.window, frameMsg, 4, 0);
                           return S_OK;
                       }
                       if (kind != COREWEBVIEW2_KEY_EVENT_KIND_KEY_DOWN || !(GetKeyState(VK_CONTROL) & 0x8000) ||
                           (GetKeyState(VK_MENU) & 0x8000)) return S_OK;
                       unsigned cmd = 0;
                       if (key == VK_OEM_PLUS || key == VK_ADD) cmd = 1;
                       if (key == VK_OEM_MINUS || key == VK_SUBTRACT) cmd = 2;
                       if (key == '0' || key == VK_NUMPAD0) cmd = 3;
                       if (cmd) {
                           a->put_Handled(TRUE);
                           // WebView callbacks are synchronous; call the controller after returning.
                           PostMessageW(h.window, zoomMsg, cmd, 0);
                       }
                       return S_OK;
                   }).Get(), &reg)))
        return hr;
    if (FAILED(hr = v->add_NavigationStarting(
                   Callback<ICoreWebView2NavigationStartingEventHandler>([](auto *, auto *a) -> HRESULT {
                       Text url;
                       a->get_Uri(&url);
                       if (url.str() != h.origin + L"/")
                           a->put_Cancel(TRUE);
                       else {
                           h.ready = false;
                           status.fetch_and(~8u);
                           SetTimer(h.window, startupTimer, 45000, nullptr);
                       }
                       return S_OK;
                   }).Get(),
                   &reg)))
        return hr;
    if (FAILED(hr = v->add_FrameNavigationStarting(
                   Callback<ICoreWebView2NavigationStartingEventHandler>([](auto *, auto *a) -> HRESULT {
                       return a->put_Cancel(TRUE);
                   }).Get(),
                   &reg)))
        return hr;
    if (FAILED(hr = v->add_NewWindowRequested(
                   Callback<ICoreWebView2NewWindowRequestedEventHandler>([](auto *, auto *a) -> HRESULT {
                       a->put_Handled(TRUE);
                       BOOL gesture = FALSE;
                       a->get_IsUserInitiated(&gesture);
                       Text url;
                       a->get_Uri(&url);
                       if (gesture && external(url.str()))
                           ShellExecuteW(h.window, L"open", url.ptr, nullptr, nullptr, SW_SHOWNORMAL);
                       return S_OK;
                   }).Get(),
                   &reg)))
        return hr;
    if (FAILED(hr = v->AddWebResourceRequestedFilter((h.origin + L"/api/*").c_str(),
                                                     COREWEBVIEW2_WEB_RESOURCE_CONTEXT_ALL)))
        return hr;
    if (FAILED(
            hr = v->add_WebResourceRequested(
                Callback<ICoreWebView2WebResourceRequestedEventHandler>([](auto *sender, auto *a) -> HRESULT {
                    ComPtr<ICoreWebView2WebResourceRequest> req;
                    ComPtr<ICoreWebView2HttpRequestHeaders> headers;
                    Text uri, source;
                    if (SUCCEEDED(a->get_Request(&req)) && SUCCEEDED(req->get_Uri(&uri)) &&
                        uri.str().starts_with(h.origin + L"/api/") &&
                        SUCCEEDED(sender->get_Source(&source)) && source.str() == h.origin + L"/" &&
                        SUCCEEDED(req->get_Headers(&headers)))
                        headers->SetHeader(L"Authorization", h.auth.c_str());
                    return S_OK;
                }).Get(),
                &reg)))
        return hr;
    if (FAILED(hr = v->add_WebMessageReceived(
                   Callback<ICoreWebView2WebMessageReceivedEventHandler>([](auto *, auto *a) -> HRESULT {
                       Text from, msg;
                       a->get_Source(&from);
                       if (from.str() != h.origin + L"/" || FAILED(a->TryGetWebMessageAsString(&msg))) return S_OK;
                       auto cmd = msg.str();
                       if (cmd != L"ready") {
                           if (cmd == L"frame:dark") h.frame.color(true);
                           if (cmd == L"frame:light") h.frame.color(false);
                           if (cmd == L"frame:minimize") PostMessageW(h.window, frameMsg, 1, 0);
                           if (cmd == L"frame:toggle") PostMessageW(h.window, frameMsg, 2, 0);
                           if (cmd == L"frame:close") PostMessageW(h.window, frameMsg, 3, 0);
                           if (cmd == L"frame:menu") PostMessageW(h.window, frameMsg, 4, 0);
                           if (cmd == L"frame:drag") PostMessageW(h.window, frameMsg, 5, 0);
                           return S_OK;
                       }
                       if (!h.ready) {
                           h.ready = true;
                           status.fetch_or(8);
                           KillTimer(h.window, startupTimer);
                           h.notify(Ready);
                           frameState();
                           auto queued = std::move(h.queue);
                           h.queue.clear();
                           for (auto id : queued)
                               action(id);
                       }
                       return S_OK;
                   }).Get(),
                   &reg)))
        return hr;
    ComPtr<ICoreWebView2_4> v4;
    if (FAILED(hr = h.view.As(&v4)))
        return hr;
    if (FAILED(hr = v4->add_DownloadStarting(
                   Callback<ICoreWebView2DownloadStartingEventHandler>([](auto *, auto *a) -> HRESULT {
                       a->put_Handled(TRUE);
                       a->put_Cancel(TRUE);
                       // Do not enter a modal file dialog on the WebView2 event stack.
                       if (!h.save && SUCCEEDED(a->GetDeferral(&h.saveDeferral))) {
                           h.save = a;
                           PostMessageW(h.window, saveMsg, 0, 0);
                       }
                       return S_OK;
                   }).Get(),
                   &reg)))
        return hr;
    if (FAILED(hr = v->add_PermissionRequested(
                   Callback<ICoreWebView2PermissionRequestedEventHandler>([](auto *, auto *a) -> HRESULT {
                       COREWEBVIEW2_PERMISSION_KIND kind{};
                       BOOL gesture = FALSE;
                       Text u;
                       a->get_PermissionKind(&kind);
                       a->get_IsUserInitiated(&gesture);
                       a->get_Uri(&u);
                       return a->put_State(kind == COREWEBVIEW2_PERMISSION_KIND_CLIPBOARD_READ && gesture &&
                                                   u.str() == h.origin + L"/"
                                               ? COREWEBVIEW2_PERMISSION_STATE_ALLOW
                                               : COREWEBVIEW2_PERMISSION_STATE_DENY);
                   }).Get(),
                   &reg)))
        return hr;
    v->add_ProcessFailed(
        Callback<ICoreWebView2ProcessFailedEventHandler>([](auto *sender, auto *a) -> HRESULT {
            COREWEBVIEW2_PROCESS_FAILED_KIND kind{};
            a->get_ProcessFailedKind(&kind);
            if (kind == COREWEBVIEW2_PROCESS_FAILED_KIND_RENDER_PROCESS_EXITED) {
                if (FAILED(sender->Reload()))
                    failed();
            } else if (kind == COREWEBVIEW2_PROCESS_FAILED_KIND_BROWSER_PROCESS_EXITED)
                failed();
            return S_OK;
        }).Get(),
        &reg);
    fit();
    return v->Navigate((h.origin + L"/").c_str());
}
HRESULT startView() {
    return CreateCoreWebView2EnvironmentWithOptions(
        nullptr, h.profile.c_str(), nullptr,
        Callback<ICoreWebView2CreateCoreWebView2EnvironmentCompletedHandler>([](HRESULT hr,
                                                                                auto *env) -> HRESULT {
            if (!h.window)
                return S_OK;
            if (FAILED(hr) || !env) {
                failed();
                return S_OK;
            }
            hr = env->CreateCoreWebView2Controller(
                h.frame.surface,
                Callback<ICoreWebView2CreateCoreWebView2ControllerCompletedHandler>([](HRESULT res,
                                                                                       auto *ctl) -> HRESULT {
                    if (h.window && (FAILED(res) || !ctl || FAILED(configure(ctl))))
                        failed();
                    return S_OK;
                }).Get());
            if (FAILED(hr))
                failed();
            return S_OK;
        }).Get());
}
LRESULT CALLBACK proc(HWND w, UINT m, WPARAM wp, LPARAM lp) {
    if (h.taskbarCreated && m == h.taskbarCreated) {
        tray(true);
        if (h.completions) refreshCompletion();
        return 0;
    }
    if (h.taskbarButtonCreated && m == h.taskbarButtonCreated) {
        h.taskbar.Reset();
        if (SUCCEEDED(CoCreateInstance(CLSID_TaskbarList, nullptr, CLSCTX_INPROC_SERVER,
                                       IID_PPV_ARGS(&h.taskbar))) && FAILED(h.taskbar->HrInit()))
            h.taskbar.Reset();
        if (h.completions) refreshCompletion();
        return 0;
    }
    switch (m) {
    case WM_NCCALCSIZE:
        if (wp && IsZoomed(w)) {
            auto r = &reinterpret_cast<NCCALCSIZE_PARAMS *>(lp)->rgrc[0];
            MONITORINFO mi{sizeof(mi)};
            if (GetMonitorInfoW(MonitorFromRect(r, MONITOR_DEFAULTTONEAREST), &mi)) {
                RECT work{};
                if (IntersectRect(&work, r, &mi.rcWork)) *r = work;
            }
        }
        return 0;
    case WM_NCHITTEST:
        if (h.frame.window) return h.frame.hit({GET_X_LPARAM(lp), GET_Y_LPARAM(lp)});
        break;
    case WM_NCMOUSEMOVE: {
        TRACKMOUSEEVENT t{sizeof(t), TME_LEAVE | TME_NONCLIENT, w, 0};
        TrackMouseEvent(&t);
        h.frame.hilite((int)wp);
        // Win11 uses normal non-client hover processing for the Snap Layout flyout.
        LRESULT result{};
        if (DwmDefWindowProc(w, m, wp, lp, &result)) return result;
        break;
    }
    case WM_NCMOUSELEAVE: {
        h.frame.hilite(0);
        LRESULT result{};
        DwmDefWindowProc(w, m, wp, lp, &result);
        break;
    }
    case WM_NCLBUTTONDBLCLK:
        if (wp == HTCAPTION) { h.frame.command(HTMAXBUTTON); return 0; }
        break;
    case WM_NCLBUTTONDOWN:
        if (wp == HTMINBUTTON || wp == HTMAXBUTTON || wp == HTCLOSE) {
            SetCapture(w); h.frame.press = (int)wp;
            InvalidateRect(w, nullptr, FALSE);
            return 0;
        }
        break;
    case WM_MOUSEMOVE:
        if (h.frame.press) {
            POINT p{GET_X_LPARAM(lp), GET_Y_LPARAM(lp)}; ClientToScreen(w, &p);
            h.frame.hilite(h.frame.hit(p));
            return 0;
        }
        break;
    case WM_LBUTTONUP:
        if (h.frame.press) {
            POINT p{GET_X_LPARAM(lp), GET_Y_LPARAM(lp)}; ClientToScreen(w, &p);
            int down = h.frame.press, up = h.frame.hit(p);
            ReleaseCapture();
            h.frame.hilite(up);
            if (down == up) h.frame.command(up);
            return 0;
        }
        break;
    case WM_CAPTURECHANGED:
        h.frame.press = 0;
        InvalidateRect(w, nullptr, FALSE);
        break;
    case WM_NCRBUTTONUP:
        if (wp == HTCAPTION) { h.frame.menu({GET_X_LPARAM(lp), GET_Y_LPARAM(lp)}); return 0; }
        break;
    case WM_SYSKEYDOWN:
        if (wp == VK_SPACE && (lp & (1L << 29))) { PostMessageW(w, frameMsg, 4, 0); return 0; }
        break;
    case WM_SYSCOMMAND:
        if ((wp & 0xfff0) == SC_KEYMENU && lp == L' ') { PostMessageW(w, frameMsg, 4, 0); return 0; }
        break;
    case WM_NCACTIVATE: {
        h.frame.active = wp != FALSE;
        InvalidateRect(w, nullptr, FALSE);
        frameState();
        return DefWindowProcW(w, m, wp, -1); // suppress non-client overpainting
    }
    case WM_ACTIVATE:
        h.frame.active = LOWORD(wp) != WA_INACTIVE;
        if (h.frame.active && !HIWORD(wp) && IsWindowVisible(w)) clearCompletion();
        InvalidateRect(w, nullptr, FALSE);
        frameState();
        break;
    case WM_ERASEBKGND:
        if (h.frame.window) return 1;
        break;
    case WM_PAINT:
        if (h.frame.window) { h.frame.paint(); return 0; }
        break;
    case frameMsg:
        if (wp == 5) {
            // Only the non-interactive portion of the WebView header requests
            // a native move after a pointer gesture passes the drag threshold.
            if ((GetAsyncKeyState(VK_LBUTTON) & 0x8000) && GetForegroundWindow() == w) {
                POINT p{}; GetCursorPos(&p);
                ReleaseCapture();
                SendMessageW(w, WM_NCLBUTTONDOWN, HTCAPTION, MAKELPARAM(p.x, p.y));
            }
        } else if (wp == 4) {
            auto r = h.frame.viewRect(); POINT p{r.left, r.top + h.frame.px(Frame::titleHeight)};
            ClientToScreen(w, &p); h.frame.menu(p);
        } else if (wp >= 1 && wp <= 3) {
            const int hits[] = {HTMINBUTTON, HTMAXBUTTON, HTCLOSE};
            h.frame.command(hits[wp-1]);
        }
        return 0;
    case WM_TIMER:
        if (wp == startupTimer) {
            KillTimer(w, startupTimer);
            failed();
        } else if (wp == trayTimer)
            tray(true);
        return 0;
    case WM_GETMINMAXINFO: {
        UINT dpi = GetDpiForWindow(w);
        auto a = reinterpret_cast<MINMAXINFO *>(lp);
        a->ptMinTrackSize = {MulDiv(470, dpi, 96), MulDiv(370, dpi, 96)};
        MONITORINFO mi{sizeof(mi)};
        if (GetMonitorInfoW(MonitorFromWindow(w, MONITOR_DEFAULTTONEAREST), &mi)) {
            a->ptMinTrackSize.x = std::min<LONG>(a->ptMinTrackSize.x, mi.rcWork.right - mi.rcWork.left);
            a->ptMinTrackSize.y = std::min<LONG>(a->ptMinTrackSize.y, mi.rcWork.bottom - mi.rcWork.top);
        }
        return 0;
    }
    case WM_DPICHANGED: {
        auto r = reinterpret_cast<RECT *>(lp);
        SetWindowPos(w, nullptr, r->left, r->top, r->right - r->left, r->bottom - r->top,
                     SWP_NOZORDER | SWP_NOACTIVATE);
        fit();
        if (h.completions) refreshCompletion();
        return 0;
    }
    case WM_SIZE:
        fit();
        if (h.ctl)
            h.ctl->put_IsVisible(wp != SIZE_MINIMIZED && IsWindowVisible(w));
        frameState();
        return 0;
    case WM_MOVE:
        if (h.ctl)
            h.ctl->NotifyParentWindowPositionChanged();
        return 0;
    case WM_SETFOCUS:
        if (h.ctl)
            h.ctl->MoveFocus(COREWEBVIEW2_MOVE_FOCUS_REASON_PROGRAMMATIC);
        return 0;
    case WM_CLOSE:
        if (h.closeToTray && h.tray) {
            if (h.taskbar && h.completions) h.taskbar->SetOverlayIcon(w, nullptr, nullptr);
            h.taskbar.Reset();
            ShowWindow(w, SW_HIDE);
            if (h.completions) refreshCompletion();
            if (h.ctl)
                h.ctl->put_IsVisible(FALSE);
        } else
            action(Quit);
        return 0;
    case actionMsg:
        action(static_cast<int>(wp));
        return 0;
    case trayMsg: {
        UINT event = LOWORD(lp);
        if (event == NIN_SELECT || event == NIN_KEYSELECT || event == WM_LBUTTONDBLCLK) {
            show();
            return 0;
        }
        if (event == WM_CONTEXTMENU) {
            POINT p{static_cast<short>(LOWORD(wp)), static_cast<short>(HIWORD(wp))};
            if (p.x == -1 && p.y == -1)
                GetCursorPos(&p);
            auto menu = trayMenu();
            SetForegroundWindow(w);
            int id =
                TrackPopupMenuEx(menu, TPM_RETURNCMD | TPM_RIGHTBUTTON | TPM_NONOTIFY, p.x, p.y, w, nullptr);
            DestroyMenu(menu);
            PostMessageW(w, WM_NULL, 0, 0);
            if (id)
                action(id);
        }
        return 0;
    }
    case zoomMsg:
        if (h.ctl) {
            constexpr double steps[]{.5, .67, .8, .9, 1., 1.1, 1.25, 1.5, 1.75, 2.};
            double factor = 1.0;
            if (SUCCEEDED(h.ctl->get_ZoomFactor(&factor))) {
                double next = wp == 3 ? 1.0 : factor;
                for (double step : steps) {
                    if (wp == 1 && step > factor + .001) { next = step; break; }
                    if (wp == 2 && step < factor - .001) next = step;
                }
                if (next != factor) { h.ctl->put_ZoomFactor(next); frameState(); }
            }
        }
        return 0;
    case saveMsg:
        if (h.save) {
            auto args = std::move(h.save);
            auto deferral = std::move(h.saveDeferral);
            saveMarkdown(args.Get());
            deferral->Complete();
        }
        return 0;
    case failMsg:
        // A render failure must not silently kill an active CLI job.
        if (!h.notify(TryExit)) {
            show();
            MessageBoxW(w, L"桌面视图中断，当前生成会继续。稍后请退出并重新打开。", title,
                        MB_OK | MB_ICONWARNING);
            h.ready = false;
            return 0;
        }
        h.result = 2;
        DestroyWindow(w);
        return 0;
    case WM_DESTROY:
        target.store(nullptr);
        KillTimer(w, startupTimer);
        KillTimer(w, trayTimer);
        tray(false);
        h.taskbar.Reset();
        if (h.completionIcon) DestroyIcon(h.completionIcon);
        h.completionIcon = nullptr;
        if (h.saveDeferral)
            h.saveDeferral->Complete();
        h.saveDeferral.Reset();
        h.save.Reset();
        if (h.ctl)
            h.ctl->Close();
        h.view.Reset();
        h.ctl.Reset();
        h.window = nullptr;
        h.frame.window = h.frame.surface = nullptr;
        PostQuitMessage(0);
        return 0;
    default:
        break;
    }
    return DefWindowProcW(w, m, wp, lp);
}
} // namespace
extern "C" __declspec(dllexport) unsigned WINAPI InkStatus() { return status.load(); }
extern "C" __declspec(dllexport) BOOL WINAPI InkAction(int id) {
    auto w = target.load();
    return w && PostMessageW(w, actionMsg, id, 0);
}
extern "C" __declspec(dllexport) int WINAPI InkRun(PCWSTR origin, PCWSTR token, PCWSTR profile, PCWSTR exe,
                                                   PCWSTR args, PCWSTR icon, PCWSTR id, PCWSTR shortcut, PCWSTR displayResource, int newIcon,
                                                   int closeToTray, int completionOptions, Notify notify) {
    if (FAILED(OleInitialize(nullptr)))
        return 1;
    h.spec = {exe, args, icon, id, shortcut, displayResource, newIcon != 0};
    h.notify = notify;
    h.origin = origin;
    h.profile = profile;
    h.auth = L"Bearer " + std::wstring(token);
    h.closeToTray = closeToTray != 0;
    h.completionSound = (completionOptions & 1) != 0;
    h.completionBadge = (completionOptions & 2) != 0;
    Gdiplus::GdiplusStartupInput graphics;
    Gdiplus::GdiplusStartup(&h.graphics, &graphics, nullptr);
    SetThreadDpiAwarenessContext(DPI_AWARENESS_CONTEXT_PER_MONITOR_AWARE_V2);
    SetCurrentProcessExplicitAppUserModelID(id);
    HINSTANCE mod = GetModuleHandleW(nullptr);
    WNDCLASSEXW cls{sizeof(cls)};
    cls.lpfnWndProc = proc;
    cls.hInstance = mod;
    cls.lpszClassName = L"CCFrontstage.Desktop";
    UINT dpi = GetDpiForSystem();
    if (_wcsicmp(PathFindExtensionW(icon), L".ico") == 0) {
        h.icon = (HICON)LoadImageW(nullptr, icon, IMAGE_ICON, GetSystemMetricsForDpi(SM_CXICON, dpi),
                                  GetSystemMetricsForDpi(SM_CYICON, dpi), LR_LOADFROMFILE);
        h.smallIcon = (HICON)LoadImageW(nullptr, icon, IMAGE_ICON, GetSystemMetricsForDpi(SM_CXSMICON, dpi),
                                       GetSystemMetricsForDpi(SM_CYSMICON, dpi), LR_LOADFROMFILE);
    } else {
        ExtractIconExW(icon, 0, &h.icon, &h.smallIcon, 1);
    }
    h.ownedIcon = h.icon != nullptr;
    h.ownedSmallIcon = h.smallIcon != nullptr && h.smallIcon != h.icon;
    if (!h.icon) h.icon = LoadIconW(nullptr, IDI_APPLICATION);
    if (!h.smallIcon) h.smallIcon = h.icon;
    cls.hIcon = h.icon;
    cls.hIconSm = h.smallIcon;
    cls.hCursor = LoadCursorW(nullptr, IDC_ARROW);
    cls.hbrBackground = (HBRUSH)(COLOR_WINDOW + 1);
    RegisterClassExW(&cls);
    RECT work{};
    SystemParametersInfoW(SPI_GETWORKAREA, 0, &work, 0);
    int width = std::min<LONG>(work.right - work.left, MulDiv(1180, dpi, 96)),
        height = std::min<LONG>(work.bottom - work.top, MulDiv(815, dpi, 96));
    HWND w = CreateWindowExW(WS_EX_APPWINDOW, cls.lpszClassName, title, WS_OVERLAPPEDWINDOW | WS_CLIPCHILDREN,
                             work.left + (work.right - work.left - width) / 2,
                             work.top + (work.bottom - work.top - height) / 2, width, height, nullptr,
                             nullptr, mod, nullptr);
    h.window = w;
    if (w && h.frame.attach(w, mod)) {
        h.frame.layout();
        SetWindowPos(w, nullptr, 0, 0, 0, 0, SWP_NOMOVE | SWP_NOSIZE | SWP_NOZORDER | SWP_NOACTIVATE | SWP_FRAMECHANGED);
        target.store(w);
        h.taskbarCreated = RegisterWindowMessageW(L"TaskbarCreated");
        h.taskbarButtonCreated = RegisterWindowMessageW(L"TaskbarButtonCreated");
        auto registered = registerShell(w, h.spec);
        status = (registered.shortcut ? 2 : 0) | (registered.tasks ? 4 : 0);
        tray(true);
        ShowWindow(w, SW_SHOWNORMAL);
        UpdateWindow(w);
        notify(Window);
        SetTimer(w, startupTimer, 45000, nullptr);
        if (FAILED(startView()))
            failed();
        MSG msg{};
        while (GetMessageW(&msg, nullptr, 0, 0) > 0) {
            TranslateMessage(&msg);
            DispatchMessageW(&msg);
        }
    } else {
        h.result = 1;
        if (w) DestroyWindow(w);
    }
    if (h.ownedSmallIcon) DestroyIcon(h.smallIcon);
    if (h.ownedIcon) DestroyIcon(h.icon);
    status = 0;
    h.auth.clear();
    if (h.graphics) Gdiplus::GdiplusShutdown(h.graphics);
    OleUninitialize();
    return h.result;
}
