# Windows 桌面窗口

CC Frontstage 1.8 把已有工作台嵌入 Win32 主窗口。普通使用不需要启动 Chrome、Edge 或浏览器标签页；绘制界面用的是系统 **Microsoft Edge WebView2 Evergreen x64**。已有的项目、历史数据库、Claude Code 工作目录及原生 session 均沿用。没有引入新的模型客户端、系统提示词或消息代理。

1.11 起，顶行同时显示品牌、项目/会话与窗口控件；不再重复显示原生标题栏。外框保留 Win32 原生缩放、最大化、系统菜单与贴靠。WebView2 菜单按钮不占用窗口拖动区。Windows 11 的贴靠布局受系统设置控制。

## 操作

| 操作 | 结果 |
|---|---|
| 双击便携 EXE，或在开始菜单打开「CC Frontstage」 | 打开独立窗口；相同数据目录已经运行时唤醒原窗口，不会开第二份历史。 |
| 点击最小化 | 窗口留在任务栏；点击任务栏图标即可切回。 |
| 右键任务栏图标 | 可由用户选择「固定到任务栏」。Windows 快捷任务：新建对话、添加项目文件夹、搜索会话、连接与设置、软件更新。不强制固定；系统策略可能隐藏快捷任务。 |
| 点击窗口 × | 默认隐藏到右下角通知区，生成继续，当前页面和草稿不卸载。关闭「连接与设置 → 关闭窗口时驻留通知区」后，改为询问是否退出。 |
| 单击通知区图标 | 恢复原窗口；图标也可能在 Windows 隐藏图标 `^` 中。 |
| 右键通知区图标 | 打开CC Frontstage、新建对话、添加项目、搜索、设置、软件更新或退出。软件更新只打开更新区，不会自动下载安装。 |
| 退出 | 需确认；有正在生成的回答时须先停止它。退出后没有后台工作台。 |

先将便携包解压到打算长期保留的位置再固定。移动 EXE 后请从新位置启动，必要时取消旧固定再重新固定；不要固定临时解压目录中的文件。通知区图标注册失败时，关窗不会将窗口藏到无法找回的地方。没有适用的 WebView2 运行时会提示修复，不会悄悄回退到浏览器。

侧栏从上到下是**常用操作 → 会话搜索/列表选项 → 置顶及项目分组 → 设置**。「已归档」再次点击可返回未归档列表；更多筛选仍在列表选项中。`Ctrl+K` 聚焦搜索，`Ctrl+Alt+N` 在当前项目新建，`Alt+L` 打开会话链接。会话行的右键操作、手动排序、侧栏宽度、窄窗抽屉及会话内部链接仍由原有状态层负责。

## 调研与取舍

- [ZCode 设计系统](https://github.com/zai-org/ZCode/blob/a4b4445141eb7d3b3e99eada9292775383bfc44e/DESIGN.md)、[侧栏导航](https://github.com/zai-org/ZCode/blob/a4b4445141eb7d3b3e99eada9292775383bfc44e/packages/ui/src/project-sidebar/ProjectSidebarNavigation.tsx)、[Windows 托盘说明](https://github.com/zai-org/ZCode/blob/a4b4445141eb7d3b3e99eada9292775383bfc44e/docs/windows-tray.md)：参考文字与图标并排的紧凑导航、弱选中态、关窗驻留和恢复同一窗口。没有移植 ZCode 自动化、插件商店或其 Agent。
- [OpenCode 侧栏](https://github.com/anomalyco/opencode/blob/4e0645ac7ab36282e9bc0e122b140046f7e8bdeb/packages/app/src/shell/navigation/sidebar.tsx)：参考导航与工作区分组分离。既有的 DSH 项目树、会话菜单和聊天渲染继续使用，避免引入第二套状态。
- [Wry Windows 宿主](https://github.com/tauri-apps/wry/blob/eb9c719f957bb43c5d5507647ee56ebde6d76801/src/webview2/mod.rs)：参考导航、新窗口和下载分开处理。CC Frontstage直接使用微软 SDK 的静态加载器和原生 Shell API，不需要 Electron、Rust 或 .NET 运行时。

## 边界与开发

- 桌面进程内加载宿主 DLL；稳定的 `AppUserModelID` 连接窗口、开始菜单快捷方式和 Jump List。非默认数据目录使用不同 ID，其快捷方式只写入该数据目录。Windows 管理是否固定，不写用户的固定列表。
- UI 仅导航至本实例回环首页。只有对同一实例 `/api/` 的请求才由宿主附加本机访问凭据；凭据不进入窗口 URL、命令行、剪贴板或快捷方式。不在产品中启用远程调试，不提供执行任意 JavaScript、系统命令或路径的宿主接口。只有用户点击的外部 HTTP(S) 链接交给默认浏览器。许可证在窗口内阅读，Markdown 导出用本机另存为对话框。
- 桌面模式关闭闲置自动退出；`--no-browser` 保留为显式无窗口模式，用于本机测试，不创建托盘、快捷方式或 Jump List。不同实例之间只接受枚举 UI 动作，不能通过快捷任务向 CLI 发送消息。
- Windows x64 源码运行：安装 Visual Studio 的 **使用 C++ 的桌面开发**和 Windows SDK、WebView2 Evergreen，运行 `./scripts/build-desktop.ps1` 后 `python inkharbor.py`。脚本从 NuGet 获取固定版本的 SDK 并验证 SHA-256，也可传 `-SdkPackage <已下载的 nupkg 或 zip>` 做离线构建。`scripts/build-windows.ps1` 自动构建、嵌入宿主并打包单 EXE。SDK 许可见 `packaging/notices` 和包内第三方许可。
- `tests/test_desktop.py` 在临时用户配置和数据目录中运行，通过 Windows UI Automation 测真实 HWND、托盘原生菜单、跳转任务/快捷方式、关窗/恢复、CLI 续聊、附件、导出和生成中退出保护。须在已登录、未锁屏的交互式 Windows 桌面执行；依赖 `pywin32`、`pywinauto`。不要并行运行需要键盘焦点的桌面测试。

1.9 起，「会话详情 → 原生终端」使用 Windows ConPTY 与本地打包的 xterm.js。不会弹出命令行窗口、运行任意可配置的 shell 或启动外部浏览器；切换面板或隐藏至托盘不会结束连接；在终端里退出 CLI、点击「结束终端连接」或退出CC Frontstage才释放本机终端。连接已有后台 worker 时仅退出查看端。终端屏幕保存在内存中，不导出、持久化或作为提示词发送；CLI 自身的会话留存行为不变。

### 安装与快捷方式（1.10 起）

当前用户安装器创建桌面和开始菜单入口；桌面启动与托盘恢复使用同一已安装 EXE。便携版不擅自创建桌面图标。卸载在 Windows「已安装的应用」里进行，不删除数据；签名更新不会改变快捷方式目标。

### 任务结束通知

「连接与设置」可分别开启 **任务结束提示音** 和 **任务栏数字角标**，两项默认关闭。工作台里的 Claude 对话、内置原生终端和可写的 Codex 工作区在任务结束（完成或失败）时发出提醒；主动停止和只读历史同步不提醒。提示音遵循 Windows 声音设置，不会弹窗或抢占焦点。

窗口最小化或在后台时，任务栏角标累计结束次数，超过 9 项显示 `9+`；关闭窗口驻留通知区时改由托盘图标显示。回到应用窗口或关闭角标设置会清零，不影响各会话的已读状态。Windows 关闭任务栏角标时，任务栏可能不显示数字。

### Windows 任务栏图标（1.11.2）

安装器和桌面窗口使用同一个按图标内容命名的 `ccfrontstage-<哈希>.ico`。从旧 `InkHarbor.exe` 原地升级后，第一次启动新版就会修正指向这份程序的当前用户桌面、开始菜单和任务栏固定快捷方式。只更新图标位置；目标、参数、工作目录、自定义名称和固定状态不变。引用正确时不再保存快捷方式或刷新全局图标缓存。安装目录只读时，便携版使用其数据目录保存图标。不需要删除系统缓存或重新固定应用。
