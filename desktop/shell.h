#pragma once
#include <windows.h>
#include <string>

namespace ink {
enum Action : int {
    Open = 1, New, Project, Search, Settings, Updates, Quit, End, ToTray, ToExit,
    TaskCompleted, SoundOn, SoundOff, BadgeOn, BadgeOff,
};
enum Event : int { Window = 1, Ready, TryExit };
struct ShellSpec {
    std::wstring exe, args, icon, id, shortcut, displayResource;
    bool newIcon;
};
struct ShellStatus {
    bool shortcut = false, tasks = false;
};
ShellStatus registerShell(HWND window, const ShellSpec &spec);
const wchar_t *actionName(int id);
HMENU trayMenu();
} // namespace ink
