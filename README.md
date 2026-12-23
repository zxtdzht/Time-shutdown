# 定时关机 Time-shutdown

一个免安装、无外部运行时依赖的 Windows 桌面小工具：指定时间点或倒计时，到点自动关机，并支持重启、注销、睡眠、休眠、锁定。

- 适用系统：Windows 10 / Windows 11
- 当前版本：v1.06
- 界面语言：简体中文
- 技术栈：Python 3 + tkinter（标准库），PyInstaller 打包为单文件 exe

## 功能

| 功能 | 说明 |
| --- | --- |
| 指定时间关机 | 输入 `23:30`（也接受 `2330`、`9：05` 等写法），时间点已过可顺延到明天 |
| 倒计时关机 | 输入分钟数，例如 `90` 表示 90 分钟后执行 |
| 六种电源动作 | 关机、重启、注销、睡眠、休眠、锁定 |
| 实时剩余时间 | 主界面显示倒计时与状态，到点前 60 秒托盘提醒 |
| 10 秒确认窗口 | 执行前弹出倒计时提示，可「取消关机」或「立即执行」 |
| 系统托盘常驻 | 关闭窗口不退出，托盘菜单可显示主界面、取消定时、退出程序 |
| 后台可靠执行 | 独立守护线程 + 绝对时间比对，最小化、窗口隐藏、系统时间调整后仍能准点执行 |
| 单实例保护 | 重复启动时提示已在运行，避免多个定时器冲突 |
| 高分屏适配 | 按系统 DPI 线性缩放窗口与字体，100% / 125% / 150% / 200% 缩放下排版一致 |
| 运行日志 | 记录启动、设定、取消、执行等事件 |

## 快速开始

### 方式一：直接使用成品 exe

单文件 exe 不含在源码仓库中（二进制构建产物应放在 GitHub Releases）。可自行构建，或把已生成的 `定时关机.exe` 上传到本仓库的 Releases 页面供下载。

```text
双击 定时关机.exe 即可运行，无需安装 Python，无需管理员权限。
```

### 方式二：源码运行

需要 Python 3.8+（Windows 官方安装包自带 tkinter）。

```powershell
python -m pip install -r requirements.txt
python shutdown_timer.py
```

### 方式三：打包为单文件 exe

```powershell
python -m pip install -r requirements.txt
python build.py
```

构建脚本会自动生成 `app.ico` 图标，调用 PyInstaller 打包，并把成品输出为仓库根目录下的 `定时关机.exe`（约 20 MB）。`build/`、`dist/`、`*.spec`、图标与 exe 均已被 `.gitignore` 忽略。

## 使用方法

1. 启动后「关机时间」自动填入电脑当前时间，可直接修改或用「+5 分 / +30 分」微调。
2. 选择「指定时间」或「倒计时」模式，选择要执行的动作。
3. 点击「启动定时」；主界面显示剩余时间，托盘图标常驻。
4. 到点前 10 秒弹出确认窗口，可取消或立即执行；不操作则倒计时结束后自动执行。
5. 随时可点击「取消定时」或托盘菜单取消；退出程序请使用托盘菜单中的「退出程序」。

> 关机/重启优先调用系统 API `InitiateSystemShutdownW`（配合 `SeShutdownPrivilege`），失败时回退 `shutdown.exe /s /f /t 0`；定时期间通过 `SetThreadExecutionState` 阻止系统睡眠。

## 命令行参数

主要用于自检、演示和跨 DPI 复测，普通用户无需关心：

| 参数 | 说明 |
| --- | --- |
| `--selftest` | 运行内置自检（9 项），验证解析、定时器、命令构造、确认状态机等，不会改动系统 |
| `--dryrun` | 演示模式，到点只记录日志，不真正执行电源动作 |
| `--demo=N` | 以 N 秒倒计时演示完整链路，强制 dry run |
| `--confirm=N` | 自定义执行前确认窗口秒数（默认 10，`0` 跳过） |
| `--minimize` | 启动后自动最小化，用于验证后台执行 |
| `--dpi=N` | 手动指定缩放系数（如 `1.25`），仅用于布局复测或应急 |

```powershell
python shutdown_timer.py --selftest
python shutdown_timer.py --demo=15 --confirm=5
```

## 运行日志

优先写入 `C:\timer_log.log`；普通权限下 C 盘根目录不可写时自动回退到 exe 同目录的 `timer_log.log`，并在日志首行注明回退位置。以管理员身份运行可固定写入 C 盘根目录。

## 目录结构

```text
Time-shutdown/
├── .github/workflows/selftest.yml  # GitHub Actions：自检
├── .gitignore                     # 忽略虚拟环境、构建产物、日志
├── CHANGELOG.md                   # 版本记录
├── LICENSE                        # MIT License（Copyright © 2026 YZCC.NET）
├── README.md                      # 项目说明
├── build.py                       # 生成图标 + PyInstaller 打包
├── requirements.txt               # 运行/构建依赖
└── shutdown_timer.py              # 程序源码（含 UI、定时引擎、自检）
```

## 实现要点

- **TimerEngine**：以绝对时间为准的定时状态机，带线程锁，支持到点提醒与触发判定。
- **ConfirmGate**：10 秒确认状态机，取消 / 立即执行 / 超时自动执行均线程安全。
- **守护线程**：独立于 Tk 主循环的后台循环，UI 停摆或窗口最小化时仍能触发动作。
- **DPI 适配**：`GetDpiForSystem()` 取系统缩放，几何与字体统一线性缩放，避免字体被二次放大。
- **execute_action()**：统一封装六种电源动作，`dry_run=True` 时不改动系统。

## 许可与版权

本项目采用 [MIT License](LICENSE) 开源，保留版权声明：Copyright © 2026 YZCC.NET。
