# -*- coding: utf-8 -*-
"""
定时关机 Shutdown Timer
一个免安装、无外部运行时依赖的 Windows 桌面程序（Windows 10 / 11）。

功能：
  * 指定时间点关机（如 23:30），已过时间可顺延到明天
  * 倒计时关机（如 90 分钟后）
  * 关机 / 重启 / 注销 / 睡眠 / 休眠 / 锁定
  * 实时剩余时间、系统托盘常驻、到点前提醒、随时取消
  * 执行前 10 秒弹出倒计时提示窗口，可「取消关机」或「立即执行」

版权所有 (c) 2026 YZCC.NET，按 MIT License 授权，详见 LICENSE。
"""

import ctypes
import datetime
import math
import os
import re
import subprocess
import sys
import threading
import time
import traceback

import tkinter as tk
from tkinter import ttk

APP_NAME = "定时关机"
APP_VERSION = "1.06"
WARN_SECONDS = 60
CONFIRM_SECONDS = 10          # 执行前的确认倒计时（秒）
LOG_DIR = "C:\\"              # 运行日志优先放 C 盘根目录
LOG_FILE_NAME = "timer_log.log"
CREATE_NO_WINDOW = 0x08000000

# ----------------------------------------------------------------------------
# 配色
# ----------------------------------------------------------------------------
WHITE = "#FFFFFF"
BG = "#FFFFFF"
INK = "#1B2333"
MUTED = "#7A8499"
LINE = "#E3E8F2"
BLUE = "#3B6EF6"
BLUE_DARK = "#2F5FDE"
BLUE_LIGHT = "#EDF3FF"
RED = "#E5484D"
RED_LIGHT = "#FDEEEF"
GREEN = "#16A34A"
CARD = "#F1F5FF"

ACTIONS = [
    ("关机", "shutdown"),
    ("重启", "restart"),
    ("注销", "logoff"),
    ("睡眠", "sleep"),
    ("休眠", "hibernate"),
    ("锁定", "lock"),
]
ACTION_LABELS = dict((key, label) for label, key in ACTIONS)  # key -> 中文名
ACTION_KEYS = dict(ACTIONS)                                     # 中文名 -> key

# ----------------------------------------------------------------------------
# 通用工具
# ----------------------------------------------------------------------------

FROZEN = getattr(sys, "frozen", False)


def safe_print(*args):
    try:
        print(*args)
    except Exception:
        pass


def app_dir():
    if FROZEN:
        return os.path.dirname(sys.executable)
    return os.path.dirname(os.path.abspath(__file__))


def resource_path(name):
    if FROZEN:
        return os.path.join(sys._MEIPASS, name)
    return os.path.join(app_dir(), name)


def enable_dpi_awareness():
    """Win10 1703+ 使用 Per-Monitor v2，旧系统退回系统级 DPI 感知。"""
    try:
        u = ctypes.windll.user32
        if not u.SetProcessDpiAwarenessContext(ctypes.c_void_p(-4)):
            u.SetProcessDPIAware()
    except Exception:
        try:
            ctypes.windll.user32.SetProcessDPIAware()
        except Exception:
            pass


def dpi_scale():
    """系统缩放系数：96dpi=1.0，120dpi=1.25，144dpi=1.5，192dpi=2.0。"""
    dpi = 0
    try:
        # Win10 1607+ 直接取系统 DPI；进程已声明 Per-Monitor v2 感知
        dpi = ctypes.windll.user32.GetDpiForSystem()
    except Exception:
        pass
    if not dpi:
        try:
            u = ctypes.windll.user32
            hdc = u.GetDC(0)
            dpi = ctypes.windll.gdi32.GetDeviceCaps(hdc, 88)  # LOGPIXELSX
            u.ReleaseDC(0, hdc)
        except Exception:
            pass
    if dpi and dpi > 0:
        return max(1.0, min(3.0, dpi / 96.0))
    return 1.0


def acquire_single_instance():
    """返回 True 表示本进程是第一个实例。"""
    try:
        k = ctypes.windll.kernel32
        k.CreateMutexW.argtypes = [ctypes.c_void_p, ctypes.c_int, ctypes.c_wchar_p]
        k.CreateMutexW.restype = ctypes.c_void_p
        handle = k.CreateMutexW(None, 1, "Local\\WorkBuddyShutdownTimer_v1")
        if not handle or k.GetLastError() == 183:  # ERROR_ALREADY_EXISTS
            return False
        return True
    except Exception:
        return True


# ----------------------------------------------------------------------------
# 纯逻辑层（不依赖 GUI，可独立测试）
# ----------------------------------------------------------------------------

class TimerEngine(object):
    """以绝对时间为准的定时器，系统休眠 / 时间调整后仍能正确判断。"""

    def __init__(self, warn_seconds=WARN_SECONDS):
        self._lock = threading.RLock()
        self.target = None
        self.action = "shutdown"
        self.active = False
        self.warned = False
        self.fired = False
        self.warn_seconds = warn_seconds

    def start(self, target, action):
        if not isinstance(target, datetime.datetime):
            raise TypeError("target must be datetime")
        if action not in ACTION_LABELS:
            raise ValueError("unknown action: %s" % action)
        with self._lock:
            self.target = target
            self.action = action
            self.active = True
            self.warned = False
            self.fired = False

    def cancel(self):
        with self._lock:
            self.active = False
            self.target = None
            self.warned = False

    def remaining(self, now=None):
        with self._lock:
            if not self.active or self.target is None:
                return 0.0
            now = now or datetime.datetime.now()
            return (self.target - now).total_seconds()

    def poll(self, now=None):
        """返回 (状态, 剩余秒数)。状态: idle / running / warn / fire。线程安全。"""
        with self._lock:
            if not self.active or self.target is None:
                return ("idle", 0.0)
            now = now or datetime.datetime.now()
            left = (self.target - now).total_seconds()
            if left <= 0:
                self.fired = True
                self.active = False
                return ("fire", 0.0)
            if left <= self.warn_seconds and not self.warned:
                self.warned = True
                return ("warn", left)
            return ("running", left)


class ConfirmGate(object):
    """到点后的 N 秒确认状态机（线程安全、纯逻辑、不依赖 GUI）。

    提示窗口只负责展示：即使窗口没弹出、被遮挡或 Tk 事件循环停摆，
    守护线程也会在倒计时结束后照常执行，不会重演「最小化后不关机」。
    只有显式 cancel() 才会中止执行。
    """

    def __init__(self, seconds=CONFIRM_SECONDS):
        self._lock = threading.RLock()
        self.seconds = float(seconds)
        self.reset()

    def reset(self):
        with self._lock:
            self.action = None
            self.deadline = None
            self.cancelled = False

    def begin(self, action, seconds=None, now=None):
        with self._lock:
            self.reset()
            self.action = action
            secs = self.seconds if seconds is None else float(seconds)
            self.deadline = (now or datetime.datetime.now()) + datetime.timedelta(seconds=secs)
            return self.deadline

    def waiting(self):
        with self._lock:
            return self.deadline is not None and not self.cancelled

    def remaining(self, now=None):
        with self._lock:
            if self.deadline is None or self.cancelled:
                return 0.0
            return max(0.0, (self.deadline - (now or datetime.datetime.now())).total_seconds())

    def cancel(self):
        """取消本次执行；返回是否真的拦下了一个待执行的动作。"""
        with self._lock:
            if self.deadline is None or self.cancelled:
                return False
            self.cancelled = True
            return True

    def execute_now(self, now=None):
        """「立即执行」：跳过剩余倒计时，下一轮 poll 即返回 fire。
        now 仅用于确定性自检，实际运行使用系统当前时间。
        """
        with self._lock:
            if self.deadline is None or self.cancelled:
                return False
            self.deadline = (now or datetime.datetime.now()) - datetime.timedelta(seconds=1)
            return True

    def poll(self, now=None):
        """返回 (state, left, action)：idle / waiting / cancelled / fire。
        fire 与 cancelled 都只会返回一次，随后自动回到 idle。
        """
        with self._lock:
            if self.deadline is None:
                return ("idle", 0.0, None)
            act = self.action
            if self.cancelled:
                self.reset()
                return ("cancelled", 0.0, act)
            left = (self.deadline - (now or datetime.datetime.now())).total_seconds()
            if left <= 0:
                self.reset()
                return ("fire", 0.0, act)
            return ("waiting", left, act)


def parse_hhmm(text):
    """宽松解析时间：23:30 / 2330 / 9:05 / 9：05 -> (hour, minute)"""
    s = (text or "").strip().replace("：", ":").replace(" ", "")
    if not s:
        raise ValueError("请输入关机时间，例如 23:30")
    if ":" in s:
        parts = s.split(":")
        if len(parts) != 2:
            raise ValueError("时间格式不正确，请按 HH:MM 输入")
        hs, ms = parts
    else:
        if not s.isdigit():
            raise ValueError("时间格式不正确，请按 HH:MM 输入")
        if len(s) == 3:
            hs, ms = s[0], s[1:]
        elif len(s) == 4:
            hs, ms = s[:2], s[2:]
        elif len(s) <= 2:
            hs, ms = s, "0"
        else:
            raise ValueError("时间格式不正确，请按 HH:MM 输入")
    if not hs.isdigit() or not ms.isdigit():
        raise ValueError("时间只能包含数字，例如 23:30")
    h, m = int(hs), int(ms)
    if h < 0 or h > 23 or m < 0 or m > 59:
        raise ValueError("小时需在 0-23、分钟需在 0-59 之间")
    return h, m


def target_from_clock(text, rollover=True, now=None):
    now = now or datetime.datetime.now()
    h, m = parse_hhmm(text)
    t = now.replace(hour=h, minute=m, second=0, microsecond=0)
    if t <= now:
        if rollover:
            t = t + datetime.timedelta(days=1)
        else:
            raise ValueError("所设时间已过，请勾选「顺延到明天」或输入更晚的时间")
    return t


def target_from_countdown(minutes, now=None):
    now = now or datetime.datetime.now()
    if isinstance(minutes, str):
        minutes = minutes.strip().replace("：", ":")
        if not re.match(r"^\d+(\.\d+)?$", minutes):
            raise ValueError("倒计时请填写分钟数，例如 90")
        minutes = float(minutes)
    minutes = float(minutes)
    if minutes <= 0 or minutes > 60 * 24 * 7:
        raise ValueError("倒计时需在 1 分钟到 7 天之间")
    return now + datetime.timedelta(minutes=minutes)


def format_delta(seconds):
    sec = int(math.ceil(max(0.0, float(seconds))))
    days, rem = divmod(sec, 86400)
    h, rem = divmod(rem, 3600)
    m, s = divmod(rem, 60)
    if days:
        return "%d天 %02d:%02d:%02d" % (days, h, m, s)
    return "%02d:%02d:%02d" % (h, m, s)


def shutdown_exe():
    windir = os.environ.get("WINDIR", r"C:\Windows")
    return os.path.join(windir, "System32", "shutdown.exe")


def build_command(action):
    exe = shutdown_exe()
    if action == "shutdown":
        return [exe, "/s", "/f", "/t", "0"]
    if action == "restart":
        return [exe, "/r", "/f", "/t", "0"]
    if action == "logoff":
        return [exe, "/l"]
    raise ValueError("该操作不经命令行执行")


def enable_shutdown_privilege():
    """为当前进程启用 SeShutdownPrivilege（标准用户默认也有，只是未启用）。"""
    try:
        from ctypes import wintypes
        TOKEN_ADJUST_PRIVILEGES, TOKEN_QUERY, SE_PRIVILEGE_ENABLED = 0x0020, 0x0008, 0x0002

        class LUID(ctypes.Structure):
            _fields_ = [("LowPart", wintypes.DWORD), ("HighPart", wintypes.LONG)]

        class LUID_AND_ATTRIBUTES(ctypes.Structure):
            _fields_ = [("Luid", LUID), ("Attributes", wintypes.DWORD)]

        class TOKEN_PRIVILEGES(ctypes.Structure):
            _fields_ = [("PrivilegeCount", wintypes.DWORD),
                        ("Privileges", LUID_AND_ATTRIBUTES * 1)]

        adv = ctypes.WinDLL("advapi32", use_last_error=True)
        k32 = ctypes.WinDLL("kernel32", use_last_error=True)
        k32.GetCurrentProcess.restype = wintypes.HANDLE
        adv.OpenProcessToken.argtypes = [wintypes.HANDLE, wintypes.DWORD,
                                         ctypes.POINTER(wintypes.HANDLE)]
        adv.OpenProcessToken.restype = wintypes.BOOL
        adv.LookupPrivilegeValueW.argtypes = [wintypes.LPWSTR, wintypes.LPWSTR,
                                              ctypes.POINTER(LUID)]
        adv.LookupPrivilegeValueW.restype = wintypes.BOOL
        adv.AdjustTokenPrivileges.argtypes = [wintypes.HANDLE, wintypes.BOOL,
                                              ctypes.POINTER(TOKEN_PRIVILEGES),
                                              wintypes.DWORD, ctypes.c_void_p, ctypes.c_void_p]
        adv.AdjustTokenPrivileges.restype = wintypes.BOOL

        token = wintypes.HANDLE()
        if not adv.OpenProcessToken(k32.GetCurrentProcess(),
                                    TOKEN_ADJUST_PRIVILEGES | TOKEN_QUERY,
                                    ctypes.byref(token)):
            return False
        try:
            luid = LUID()
            if not adv.LookupPrivilegeValueW(None, "SeShutdownPrivilege", ctypes.byref(luid)):
                return False
            tp = TOKEN_PRIVILEGES()
            tp.PrivilegeCount = 1
            tp.Privileges[0].Luid = luid
            tp.Privileges[0].Attributes = SE_PRIVILEGE_ENABLED
            ok = adv.AdjustTokenPrivileges(token, False, ctypes.byref(tp),
                                           ctypes.sizeof(tp), None, None)
            return bool(ok) and ctypes.get_last_error() == 0
        finally:
            k32.CloseHandle(token)
    except Exception:
        return False


def native_shutdown(reboot=False):
    """直接调用系统 API 发起强制关机 / 重启，不依赖子进程，窗口隐藏时也有效。"""
    from ctypes import wintypes
    enable_shutdown_privilege()
    adv = ctypes.WinDLL("advapi32", use_last_error=True)
    adv.InitiateSystemShutdownW.argtypes = [wintypes.LPWSTR, wintypes.LPWSTR,
                                            wintypes.DWORD, wintypes.BOOL, wintypes.BOOL]
    adv.InitiateSystemShutdownW.restype = wintypes.BOOL
    # (机器名, 提示消息, 超时秒, 强制关闭程序, 关机后重启)
    if not adv.InitiateSystemShutdownW(None, None, 0, True, bool(reboot)):
        err = ctypes.get_last_error()
        raise OSError(err, "InitiateSystemShutdownW failed, err=%d" % err)


def execute_action(action, dry_run=False):
    """执行电源动作，返回描述文本。dry_run 用于自检 / 演示，不改动系统。"""
    label = ACTION_LABELS.get(action, action)
    if dry_run:
        return "演示模式：本应执行「%s」，已跳过" % label
    try:
        if action in ("shutdown", "restart"):
            # 优先用系统 API 直接发起（同步、可靠，不受窗口状态 / 子进程回收影响）；
            # 失败时回退到 shutdown.exe 命令行。
            try:
                native_shutdown(reboot=(action == "restart"))
                return "已通过系统 API 执行「%s」" % label
            except Exception as exc_api:
                cmd = build_command(action)
                subprocess.Popen(
                    cmd,
                    stdin=subprocess.DEVNULL,
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                    creationflags=CREATE_NO_WINDOW,
                    close_fds=True,
                )
                return "已执行「%s」（API 不可用，已回退命令行：%s）" % (label, exc_api)
        elif action == "logoff":
            subprocess.Popen(
                build_command(action),
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                creationflags=CREATE_NO_WINDOW,
                close_fds=True,
            )
        elif action in ("sleep", "hibernate"):
            ctypes.windll.powrprof.SetSuspendState(1 if action == "hibernate" else 0, 0, 0)
        elif action == "lock":
            ctypes.windll.user32.LockWorkStation()
        else:
            raise ValueError("未知操作")
        return "已执行「%s」" % label
    except Exception as exc:
        return "执行「%s」失败：%s" % (label, exc)


# ----------------------------------------------------------------------------
# 自检（--selftest）
# ----------------------------------------------------------------------------

def run_selftest():
    results = []

    def check(name, fn):
        try:
            fn()
            results.append("PASS  " + name)
        except Exception as exc:
            results.append("FAIL  %s  -> %s" % (name, exc))

    def t_parse():
        assert parse_hhmm("23:30") == (23, 30)
        assert parse_hhmm("2330") == (23, 30)
        assert parse_hhmm("9:05") == (9, 5)
        assert parse_hhmm("9：05") == (9, 5)
        assert parse_hhmm("930") == (9, 30)
        assert parse_hhmm("7") == (7, 0)
        for bad in ("25:00", "12:60", "abc", "", "1:2:3"):
            try:
                parse_hhmm(bad)
                raise AssertionError("should reject: %r" % bad)
            except ValueError:
                pass

    def t_clock():
        now = datetime.datetime(2026, 11, 11, 22, 0, 0)
        assert target_from_clock("23:30", True, now) == datetime.datetime(2026, 11, 11, 23, 30)
        assert target_from_clock("08:00", True, now) == datetime.datetime(2026, 11, 12, 8, 0)
        try:
            target_from_clock("08:00", False, now)
            raise AssertionError("should reject past time")
        except ValueError:
            pass

    def t_countdown():
        now = datetime.datetime(2026, 11, 11, 22, 0, 0)
        assert target_from_countdown(90, now) == now + datetime.timedelta(minutes=90)
        assert target_from_countdown("0.5", now) == now + datetime.timedelta(seconds=30)
        try:
            target_from_countdown(0, now)
            raise AssertionError("should reject 0")
        except ValueError:
            pass

    def t_format():
        assert format_delta(0) == "00:00:00"
        assert format_delta(8157) == "02:15:57"
        assert format_delta(90061) == "1天 01:01:01"
        assert format_delta(-5) == "00:00:00"

    def t_command():
        assert build_command("shutdown")[-4:] == ["/s", "/f", "/t", "0"]
        assert build_command("restart")[1] == "/r"
        assert build_command("logoff")[1] == "/l"

    def t_engine():
        e = TimerEngine(warn_seconds=60)
        now = datetime.datetime(2026, 11, 11, 22, 0, 0)
        target = now + datetime.timedelta(minutes=5)
        e.start(target, "shutdown")
        assert e.poll(now)[0] == "running"
        assert e.poll(now + datetime.timedelta(minutes=3))[0] == "running"
        assert e.poll(now + datetime.timedelta(minutes=4, seconds=1))[0] == "warn"
        assert e.poll(now + datetime.timedelta(minutes=4, seconds=30))[0] == "running"
        assert e.poll(now + datetime.timedelta(minutes=5))[0] == "fire"
        assert e.poll(now + datetime.timedelta(minutes=6))[0] == "idle"
        e.start(target, "restart")
        e.cancel()
        assert not e.active and e.poll()[0] == "idle"

    def t_dryrun():
        r = execute_action("shutdown", dry_run=True)
        assert "演示模式" in r

    def t_threadsafe():
        e = TimerEngine()
        base = datetime.datetime(2026, 11, 11, 22, 0, 0)
        errors = []

        def worker():
            try:
                for _ in range(150):
                    e.start(base + datetime.timedelta(minutes=1), "shutdown")
                    e.poll(base)
                    e.remaining(base)
                    e.cancel()
            except Exception as exc:
                errors.append(exc)

        ts = [threading.Thread(target=worker) for _ in range(4)]
        for t in ts:
            t.start()
        for t in ts:
            t.join(5)
        assert not errors, errors
        assert not any(t.is_alive() for t in ts), "deadlock"

    def t_gate():
        g = ConfirmGate(seconds=10)
        now = datetime.datetime(2026, 11, 11, 22, 0, 0)
        assert g.poll(now)[0] == "idle"
        assert g.begin("shutdown", now=now) == now + datetime.timedelta(seconds=10)
        assert g.waiting()
        assert g.poll(now + datetime.timedelta(seconds=3)) == ("waiting", 7.0, "shutdown")
        assert g.poll(now + datetime.timedelta(seconds=10)) == ("fire", 0.0, "shutdown")
        assert g.poll(now + datetime.timedelta(seconds=11))[0] == "idle"   # 不重复执行

        g.begin("restart", now=now)
        assert g.cancel() and not g.cancel()
        assert not g.waiting()
        assert g.poll(now + datetime.timedelta(seconds=30)) == ("cancelled", 0.0, "restart")
        assert g.poll(now + datetime.timedelta(seconds=31))[0] == "idle"

        g.begin("lock", now=now)
        assert g.execute_now(now=now)       # 传固定时间，避免自检结果依赖运行日期
        assert g.poll(now)[0] == "fire"
        assert g.poll(now)[0] == "idle"

    check("时间解析 parse_hhmm", t_parse)
    check("指定时间 + 跨天顺延 target_from_clock", t_clock)
    check("倒计时 target_from_countdown", t_countdown)
    check("剩余时间格式化 format_delta", t_format)
    check("系统命令构造 build_command", t_command)
    check("计时状态机 TimerEngine.poll", t_engine)
    check("演示模式不执行真实关机", t_dryrun)
    check("计时状态机线程安全", t_threadsafe)
    check("10 秒确认 / 取消 / 立即执行 ConfirmGate", t_gate)

    passed = sum(1 for r in results if r.startswith("PASS"))
    priv = "可用" if enable_shutdown_privilege() else "不可用（自动回退 shutdown.exe）"
    text = "定时关机 %s  自检结果：%d/%d 通过\n\n%s\n\n系统关机特权：%s\n" % (
        APP_VERSION, passed, len(results), "\n".join(results), priv)
    out = os.path.join(app_dir(), "selftest.txt")
    try:
        with open(out, "w", encoding="utf-8") as f:
            f.write(text)
    except Exception:
        pass
    safe_print(text)
    return 0 if passed == len(results) else 1


# ----------------------------------------------------------------------------
# 圆角自绘控件
# ----------------------------------------------------------------------------

def round_rect(canvas, x1, y1, x2, y2, r, fill, outline=""):
    r = min(r, (x2 - x1) / 2, (y2 - y1) / 2)
    canvas.create_rectangle(x1 + r, y1, x2 - r, y2, fill=fill, outline=outline)
    canvas.create_rectangle(x1, y1 + r, x2, y2 - r, fill=fill, outline=outline)
    canvas.create_arc(x1, y1, x1 + 2 * r, y1 + 2 * r, start=90, extent=90,
                      fill=fill, outline=outline)
    canvas.create_arc(x2 - 2 * r, y1, x2, y1 + 2 * r, start=0, extent=90,
                      fill=fill, outline=outline)
    canvas.create_arc(x1, y2 - 2 * r, x1 + 2 * r, y2, start=180, extent=90,
                      fill=fill, outline=outline)
    canvas.create_arc(x2 - 2 * r, y2 - 2 * r, x2, y2, start=270, extent=90,
                      fill=fill, outline=outline)


class RoundButton(tk.Canvas):
    def __init__(self, master, w, h, text, bg, fg, font, command=None,
                 hover=None, radius=10, master_bg=WHITE, disabled_bg="#F1F3F8"):
        tk.Canvas.__init__(self, master, width=w, height=h, bd=0,
                           highlightthickness=0, bg=master_bg)
        self._cw, self._ch = w, h
        self._text = text
        self._bg, self._fg = bg, fg
        self._hover = hover or bg
        self._font = font
        self._cmd = command
        self._radius = radius
        self._enabled = True
        self._disabled_bg = disabled_bg
        self._master_bg = master_bg
        self._pressed = False
        self.bind("<Enter>", self._on_enter)
        self.bind("<Leave>", self._on_leave)
        self.bind("<ButtonPress-1>", self._on_press)
        self.bind("<ButtonRelease-1>", self._on_release)
        self._draw(self._bg)

    def _draw(self, color):
        self.delete("all")
        round_rect(self, 1, 1, self._cw - 1, self._ch - 1, self._radius, color)
        fg = self._fg if self._enabled else "#AEB6C6"
        self.create_text(self._cw / 2.0, self._ch / 2.0 + 1, text=self._text,
                         fill=fg, font=self._font)

    def _on_enter(self, _):
        if self._enabled:
            self._draw(self._hover)
            self.configure(cursor="hand2")

    def _on_leave(self, _):
        self._pressed = False
        self._draw(self._bg if self._enabled else self._disabled_bg)
        self.configure(cursor="")

    def _on_press(self, _):
        if self._enabled:
            self._pressed = True
            self._draw(self._hover)

    def _on_release(self, _):
        self._draw(self._bg if self._enabled else self._disabled_bg)
        if self._enabled and self._pressed and self._cmd:
            self._cmd()
        self._pressed = False

    def set_enabled(self, value):
        self._enabled = bool(value)
        self._draw(self._bg if self._enabled else self._disabled_bg)

    def set_style(self, text=None, bg=None, fg=None, hover=None):
        if text is not None:
            self._text = text
        if bg is not None:
            self._bg = bg
        if fg is not None:
            self._fg = fg
        if hover is not None:
            self._hover = hover
        self._draw(self._bg if self._enabled else self._disabled_bg)


def make_entry(parent, width, font, text=""):
    """1px 边框的输入框，返回 (容器, Entry)。"""
    border = tk.Frame(parent, bg=LINE, padx=1, pady=1)
    entry = tk.Entry(border, bd=0, relief="flat", bg=WHITE, fg=INK,
                     font=font, width=width, insertbackground=BLUE,
                     highlightthickness=0, justify="center")
    entry.pack(fill="both", expand=True, ipady=4)
    if text:
        entry.insert(0, text)
    return border, entry


def make_icon_image(size=64):
    from PIL import Image, ImageDraw
    img = Image.new("RGBA", (size, size), (0, 0, 0, 0))
    d = ImageDraw.Draw(img)
    pad = int(size * 0.04)
    d.rounded_rectangle([pad, pad, size - pad, size - pad],
                        radius=int(size * 0.22), fill=(59, 110, 246, 255))
    cx, cy = size / 2.0, size / 2.0
    r = size * 0.24
    lw = max(2, int(size * 0.075))
    # 电源符号：开口圆环 + 竖线
    d.arc([cx - r, cy - r, cx + r, cy + r], start=-55, end=235,
          fill=(255, 255, 255, 255), width=lw)
    d.line([(cx, cy - r * 1.28), (cx, cy - r * 0.28)],
           fill=(255, 255, 255, 255), width=lw)
    return img


# ----------------------------------------------------------------------------
# 主界面
# ----------------------------------------------------------------------------

class App(object):
    def __init__(self, root, dry_run=False, demo_seconds=0,
                 confirm_seconds=CONFIRM_SECONDS, scale_override=None):
        self.root = root
        self.dry_run = dry_run
        self.demo_seconds = demo_seconds
        self.confirm_seconds = max(0.0, float(confirm_seconds))
        self.scale = scale_override if scale_override else dpi_scale()
        self.engine = TimerEngine()
        self.gate = ConfirmGate(self.confirm_seconds)
        self.confirm_win = None
        self.confirm_count = None
        self.confirm_note = None
        self.confirm_buttons = []
        self._confirm_after_id = None
        self._confirm_label = "关机"
        self._last_confirm_shown = None
        self.mode = "clock"          # clock | countdown
        self.rollover = tk.BooleanVar(value=True)
        self.tray = None
        self.tray_ready = False
        self._ticking = False
        self._closing = False
        self._tick_after_id = None
        self._stop_event = threading.Event()
        self._log_lock = threading.Lock()
        self._log_path = None
        self._awake_on = False
        self._last_awake = 0.0

        s = self.s

        # 字体统一用负号「像素」单位，与几何 s() 同一套线性缩放，不再被
        # tk scaling 二次放大（100%/125%/150%/200% 下版式比例完全一致）。
        # 数值为原 point 字号的 1.5 倍，保持本机 150% 下已认可的观感。
        def fpx(px):
            return -s(px * 1.5)

        self.fpx = fpx
        self.F = {
            "title": ("Microsoft YaHei UI", fpx(20), "bold"),
            "sub": ("Microsoft YaHei UI", fpx(9)),
            "clock": ("Microsoft YaHei UI", fpx(9)),
            "label": ("Microsoft YaHei UI", fpx(10), "bold"),
            "hint": ("Microsoft YaHei UI", fpx(9)),
            "entry": ("Consolas", fpx(17), "bold"),
            "combo": ("Microsoft YaHei UI", fpx(10)),
            "big": ("Consolas", fpx(30), "bold"),
            "card": ("Microsoft YaHei UI", fpx(9)),
            "btn": ("Microsoft YaHei UI", fpx(11), "bold"),
            "mode": ("Microsoft YaHei UI", fpx(10), "bold"),
            "chip": ("Microsoft YaHei UI", fpx(9)),
            "status": ("Microsoft YaHei UI", fpx(9)),
        }

        self._setup_window()
        self._build_header()
        self._build_body()
        self._setup_tray()
        self._refresh_mode()
        self._refresh_idle()
        self._tick()
        self._start_watchdog()
        self._write_log("程序启动")

        if self.demo_seconds:
            self.root.after(300, lambda: self._start_demo(self.demo_seconds))

    def s(self, px):
        return max(1, int(round(px * self.scale)))

    # ---- 窗口 --------------------------------------------------------------
    def _setup_window(self):
        r = self.root
        r.title(APP_NAME)
        w, h = self.s(440), self.s(720)
        sw, sh = r.winfo_screenwidth(), r.winfo_screenheight()
        r.geometry("%dx%d+%d+%d" % (w, h, max(0, (sw - w) // 2), max(0, (sh - h) // 3)))
        r.resizable(False, False)
        r.configure(bg=BG)
        try:
            # 固定为 96dpi 基准，避免 ttk 主题度量再随系统 DPI 变化；
            # 界面尺寸统一由 s() 线性缩放，字体用负像素字号（不受 scaling 影响）
            r.tk.call("tk", "scaling", 96.0 / 72.0)
        except Exception:
            pass
        ico = resource_path("app.ico")
        try:
            if FROZEN:
                r.iconbitmap(default=sys.executable)
            elif os.path.exists(ico):
                r.iconbitmap(default=ico)
        except Exception:
            pass
        r.protocol("WM_DELETE_WINDOW", self._on_close)

    def _build_header(self):
        s = self.s
        h = s(92)
        c = tk.Canvas(self.root, width=self.s(440), height=h, bd=0,
                      highlightthickness=0, bg=WHITE)
        c.pack(fill="x")
        self.header = c
        top, bot = (61, 111, 246), (108, 147, 255)
        for y in range(h):
            t = float(y) / max(1, h - 1)
            col = "#%02X%02X%02X" % tuple(int(top[i] + (bot[i] - top[i]) * t) for i in range(3))
            c.create_line(0, y, self.s(440), y, fill=col)
        # 电源图标
        content = []
        cx, cy, rr = s(40), s(46), s(17)
        content.append(c.create_arc(cx - rr, cy - rr, cx + rr, cy + rr,
                                    start=-55, extent=290, style="arc",
                                    outline=WHITE, width=s(3)))
        content.append(c.create_line(cx, cy - rr * 1.3, cx, cy - rr * 0.25,
                                     fill=WHITE, width=s(3), capstyle="round"))
        self.header_title = c.create_text(s(72), s(33), text=APP_NAME, anchor="w",
                                          fill=WHITE, font=self.F["title"])
        content.append(self.header_title)
        # 纯文字版本号：紧贴标题右侧，底边与标题底边对齐（下标式角标）
        try:
            _x1, _ty1, tx2, ty2 = c.bbox(self.header_title)
        except Exception:
            tx2, ty2 = s(185), s(46)
        self.header_version = c.create_text(tx2 + s(10), ty2,
                                            text="v%s" % APP_VERSION, anchor="w",
                                            fill="#DCE7FF",
                                            font=("Microsoft YaHei UI", self.fpx(9)))
        vb = c.bbox(self.header_version)
        if vb:
            c.move(self.header_version, 0, ty2 - vb[3])
        content.append(self.header_version)
        content.append(c.create_text(s(73), s(63),
                                     text="设定时间，到点自动执行 · 支持 Win10 / Win11",
                                     anchor="w", fill="#DCE7FF", font=self.F["sub"]))
        self.header_clock = c.create_text(self.s(412), s(25), anchor="e",
                                          fill="#DCE7FF", font=self.F["clock"],
                                          text=datetime.datetime.now().strftime("%H:%M:%S"))
        content.append(self.header_clock)
        # 内容按实际渲染包围盒整体垂直居中（不同 DPI / 字体下都精确对齐）
        boxes = [c.bbox(i) for i in content]
        boxes = [b for b in boxes if b]
        if boxes:
            dy = int(round(h / 2.0 - (min(b[1] for b in boxes) +
                                      max(b[3] for b in boxes)) / 2.0))
            if dy:
                for i in content:
                    c.move(i, 0, dy)

    # ---- 主体 --------------------------------------------------------------
    def _build_body(self):
        s = self.s
        body = tk.Frame(self.root, bg=BG)
        body.pack(fill="both", expand=True, padx=s(26), pady=(s(18), 0))
        self.body = body

        # 模式切换
        modes = tk.Frame(body, bg=BG)
        modes.pack(fill="x", pady=(0, s(16)))
        bw, bh, gap = s(188), s(36), s(8)
        self.clock_mode_btn = RoundButton(
            modes, bw, bh, "指定时间", BLUE, WHITE, self.F["mode"],
            command=lambda: self._set_mode("clock"), radius=s(9))
        self.count_mode_btn = RoundButton(
            modes, bw, bh, "倒计时", "#F2F5FB", MUTED, self.F["mode"],
            command=lambda: self._set_mode("countdown"), hover="#E8EEF9", radius=s(9))
        self.clock_mode_btn.pack(side="left")
        self.count_mode_btn.pack(side="left", padx=(gap, 0))

        # 输入区容器（两个模式面板叠放在此）
        self.input_area = tk.Frame(body, bg=BG)
        self.input_area.pack(fill="x", pady=(0, s(14)))

        # ---- 指定时间面板 ----
        self.clock_panel = tk.Frame(self.input_area, bg=BG)
        head = tk.Frame(self.clock_panel, bg=BG)
        head.pack(fill="x")
        self._label(head, "关机时间").pack(side="left")
        tk.Button(head, text="现在", font=self.F["chip"], bd=0, relief="flat",
                  bg="#EEF2F8", fg=MUTED, activebackground="#DFE6F2",
                  activeforeground=INK, cursor="hand2", padx=s(6), pady=s(1),
                  command=self._set_now).pack(side="right")
        row = tk.Frame(self.clock_panel, bg=BG)
        row.pack(fill="x", pady=(s(7), 0))
        now_text = datetime.datetime.now().strftime("%H:%M")
        self.time_box, self.time_entry = make_entry(row, 6, self.F["entry"], now_text)
        self.time_box.pack(side="left")
        chip_specs = [("+15分", 15), ("+30分", 30), ("+1时", 60), ("+2时", 120)]
        for text, mins in chip_specs:
            b = tk.Button(row, text=text, font=self.F["chip"], bd=0, relief="flat",
                          bg=BLUE_LIGHT, fg=BLUE, activebackground="#DFE9FF",
                          activeforeground=BLUE_DARK, cursor="hand2",
                          padx=s(5), pady=s(4),
                          command=lambda m=mins: self._bump_time(m))
            b.pack(side="left", padx=(s(5), 0))
        tk.Checkbutton(
            self.clock_panel, text="时间已过时，顺延到明天（24 小时内）",
            variable=self.rollover, font=self.F["hint"], bg=BG, fg=MUTED,
            activebackground=BG, activeforeground=INK, selectcolor=WHITE,
            bd=0, highlightthickness=0, cursor="hand2",
        ).pack(anchor="w", pady=(s(8), 0))
        self._hint(self.clock_panel, "支持 23:30、2330、9:05 等写法")

        # ---- 倒计时面板 ----
        self.count_panel = tk.Frame(self.input_area, bg=BG)
        self._label(self.count_panel, "多长时间后执行").pack(anchor="w")
        row2 = tk.Frame(self.count_panel, bg=BG)
        row2.pack(fill="x", pady=(s(7), 0))
        self.min_box, self.min_entry = make_entry(row2, 7, self.F["entry"], "60")
        self.min_box.pack(side="left")
        tk.Label(row2, text="分钟", font=self.F["hint"], bg=BG, fg=MUTED).pack(
            side="left", padx=(s(8), 0))
        for text, mins in [("30 分", 30), ("1 小时", 60), ("2 小时", 120)]:
            b = tk.Button(row2, text=text, font=self.F["chip"], bd=0, relief="flat",
                          bg=BLUE_LIGHT, fg=BLUE, activebackground="#DFE9FF",
                          activeforeground=BLUE_DARK, cursor="hand2",
                          padx=s(8), pady=s(4),
                          command=lambda m=mins: self._set_minutes(m))
            b.pack(side="left", padx=(s(6), 0))
        self._hint(self.count_panel, "可填小数，例如 0.5 表示 30 秒（便于测试）")

        # ---- 执行操作 ----
        act_row = tk.Frame(body, bg=BG)
        act_row.pack(fill="x", pady=(0, s(8)))
        self._label(act_row, "执行操作").pack(side="left")
        self.action_var = tk.StringVar(value="关机")
        style = ttk.Style()
        try:
            style.theme_use("clam")
        except Exception:
            pass
        style.configure("App.TCombobox", fieldbackground=WHITE, background=WHITE,
                        foreground=INK, bordercolor=LINE, lightcolor=LINE,
                        darkcolor=LINE, arrowcolor=BLUE, font=self.F["combo"])
        style.map("App.TCombobox", fieldbackground=[("readonly", WHITE)],
                  foreground=[("readonly", INK)])
        self.action_combo = ttk.Combobox(
            act_row, textvariable=self.action_var, state="readonly",
            values=[a[0] for a in ACTIONS], width=9,
            font=self.F["combo"], style="App.TCombobox")
        self.action_combo.pack(side="right")
        self.action_combo.current(0)
        tk.Label(body, text="到点将强制结束程序，请提前保存工作",
                 font=self.F["hint"], bg=BG, fg="#C08A32",
                 anchor="w").pack(fill="x", pady=(0, s(10)))

        # ---- 倒计时卡片 ----
        self.card = tk.Canvas(body, width=self.s(388), height=s(116), bd=0,
                              highlightthickness=0, bg=BG)
        self.card.pack(pady=(0, s(18)))
        round_rect(self.card, 1, 1, self.s(387), s(115), s(12), CARD)
        self.card_label = self.card.create_text(self.s(20), s(20), anchor="w",
                                                text="剩余时间", fill=MUTED,
                                                font=self.F["card"])
        self.card_big = self.card.create_text(self.s(194), s(60), anchor="center",
                                              text="--:--:--", fill=INK,
                                              font=self.F["big"])
        self.card_target = self.card.create_text(self.s(194), s(100), anchor="center",
                                                 text="尚未设置定时任务", fill=MUTED,
                                                 font=self.F["card"])

        # ---- 按钮 ----
        bw2, bh2 = self.s(388), s(44)
        self.start_btn = RoundButton(
            body, bw2, bh2, "启动定时", BLUE, WHITE, self.F["btn"],
            command=self.start, hover=BLUE_DARK, radius=s(10))
        self.start_btn.pack(pady=(0, s(10)))
        self.cancel_btn = RoundButton(
            body, bw2, s(40), "取消定时", RED_LIGHT, RED, self.F["btn"],
            command=self.cancel, hover="#FBDCDD", radius=s(10))
        self.cancel_btn.pack()

        # ---- 状态栏 ----
        self.status = tk.Label(body, text="●  未设置定时任务", font=self.F["status"],
                               bg=BG, fg=MUTED, anchor="w")
        self.status.pack(fill="x", pady=(s(14), 0))
        foot = tk.Frame(body, bg=BG)
        foot.pack(fill="x", pady=(s(6), 0))
        tk.Label(foot, text="关窗后台继续计时 · 到点前 10 秒可取消",
                 font=self.F["hint"], bg=BG, fg="#A6AEC0", anchor="w").pack(side="left")
        self.copyright = tk.Label(body, text="Copyright © 2026 YZCC.NET",
                                  font=("Microsoft YaHei UI", self.fpx(8)),
                                  bg=BG, fg="#A6AEC0")
        self.copyright.pack(side="bottom", pady=(0, s(10)))

    def _label(self, parent, text):
        return tk.Label(parent, text=text, font=self.F["label"], bg=BG, fg=INK)

    def _hint(self, parent, text):
        tk.Label(parent, text=text, font=self.F["hint"], bg=BG, fg="#A6AEC0",
                 anchor="w").pack(anchor="w", pady=(self.s(6), 0))

    # ---- 模式 --------------------------------------------------------------
    def _set_mode(self, mode):
        self.mode = mode
        self._refresh_mode()

    def _refresh_mode(self):
        for p in (self.clock_panel, self.count_panel):
            p.pack_forget()
        panel = self.clock_panel if self.mode == "clock" else self.count_panel
        panel.pack(fill="x")
        on = dict(text=None, bg=BLUE, fg=WHITE, hover=BLUE_DARK)
        off = dict(text=None, bg="#F2F5FB", fg=MUTED, hover="#E8EEF9")
        self.clock_mode_btn.set_style(**(on if self.mode == "clock" else off))
        self.count_mode_btn.set_style(**(on if self.mode == "countdown" else off))

    # ---- 输入辅助 ----------------------------------------------------------
    def _set_now(self):
        """把关机时间重置为电脑当前时间。"""
        self.time_entry.delete(0, "end")
        self.time_entry.insert(0, datetime.datetime.now().strftime("%H:%M"))

    def _bump_time(self, minutes):
        try:
            h, m = parse_hhmm(self.time_entry.get())
        except ValueError:
            base = datetime.datetime.now()
            h, m = base.hour, base.minute
        total = (h * 60 + m + minutes) % (24 * 60)
        self.time_entry.delete(0, "end")
        self.time_entry.insert(0, "%02d:%02d" % (total // 60, total % 60))

    def _set_minutes(self, minutes):
        self.min_entry.delete(0, "end")
        self.min_entry.insert(0, str(minutes))

    def _selected_action(self):
        label = self.action_var.get()
        for name, key in ACTIONS:
            if name == label:
                return key
        return "shutdown"

    # ---- 定时任务 ----------------------------------------------------------
    def start(self):
        try:
            if self.mode == "clock":
                target = target_from_clock(self.time_entry.get(), self.rollover.get())
            else:
                target = target_from_countdown(self.min_entry.get())
        except ValueError as exc:
            self._set_status(str(exc), RED)
            try:
                from tkinter import messagebox
                messagebox.showwarning(APP_NAME, str(exc), parent=self.root)
            except Exception:
                pass
            return
        action = self._selected_action()
        self.gate.reset()
        self._close_confirm()
        self.engine.start(target, action)
        self._set_status("定时任务已启动 · 后台守护计时，最小化也会执行", GREEN)
        self.card.itemconfigure(self.card_target,
                                text="目标时间  %s" % target.strftime("%Y-%m-%d %H:%M:%S"))
        self.cancel_btn.set_enabled(True)
        self._write_log("定时任务启动 | 目标 %s | 动作 %s" %
                        (target.strftime("%Y-%m-%d %H:%M:%S"), ACTION_LABELS[action]))
        if self.tray_ready:
            self._tray_notify("定时任务已启动", "目标：%s" % target.strftime("%H:%M:%S"))

    def cancel(self):
        # 同时覆盖两个阶段：定时等待中 → 取消定时；10 秒确认中 → 拦下本次执行
        stopped = self.gate.cancel()
        label = ACTION_LABELS.get(self.gate.action, self.gate.action)
        was_active = self.engine.active
        self.engine.cancel()
        self._close_confirm()
        self.cancel_btn.set_enabled(False)
        self._refresh_idle()
        if stopped:
            self._set_status("已取消本次「%s」，电脑保持运行" % label, GREEN)
            self._write_log("用户取消执行 | 动作 %s | 未执行任何电源操作" % label)
            if self.tray_ready:
                self._tray_notify("已取消执行", "本次不会执行「%s」" % label)
        else:
            self._set_status("已取消定时任务" if was_active else "当前没有定时任务", MUTED)
            if was_active:
                self._write_log("定时任务已取消")

    def _refresh_idle(self):
        self.card.itemconfigure(self.card_big, text="--:--:--", fill=INK)
        self.card.itemconfigure(self.card_target, text="尚未设置定时任务")
        self.card.itemconfigure(self.card_label, text="剩余时间")
        self.cancel_btn.set_enabled(False)

    def _start_demo(self, seconds):
        """--demo N：以 N 秒倒计时演示计时链路（始终 dry run，不会真的关机）。"""
        self.dry_run = True
        self.mode = "countdown"
        self._refresh_mode()
        self.min_entry.delete(0, "end")
        self.min_entry.insert(0, str(seconds / 60.0))
        self.start()

    def _tick(self):
        """只刷新界面；真正的计时与执行在后台守护线程，窗口隐藏也不受影响。"""
        try:
            now = datetime.datetime.now()
            if self.engine.active:
                left = self.engine.remaining(now)
                self.card.itemconfigure(self.card_big, text=format_delta(left), fill=INK)
                self.card.itemconfigure(self.card_label, text="剩余时间")
                if left <= WARN_SECONDS:
                    self.card.itemconfigure(self.card_big, fill=RED)
                    self.card.itemconfigure(self.card_label, text="即将执行 · 可点「取消定时」")
                self.cancel_btn.set_enabled(True)
            # header 时钟
            try:
                self.header.itemconfigure(self.header_clock, text=now.strftime("%H:%M:%S"))
            except Exception:
                pass
        except Exception:
            safe_print(traceback.format_exc())
        finally:
            if not self._closing:
                self._tick_after_id = self.root.after(200, self._tick)

    # ---- 后台守护线程 -------------------------------------------------------
    def _start_watchdog(self):
        threading.Thread(target=self._watchdog_loop, name="shutdown-watchdog",
                         daemon=True).start()

    def _watchdog_loop(self):
        """独立于 Tk 事件循环：即使窗口最小化 / 隐藏到托盘 / 系统节流，也会到点执行。

        到点后先进入 10 秒确认倒计时。倒计时同样在本线程里走，提示窗口只负责
        展示与接收点击——弹窗没显示也不会阻止执行，取消才会。
        """
        while not self._stop_event.is_set():
            try:
                state, _left = self.engine.poll()
                if state == "fire":
                    action = self.engine.action
                    label = ACTION_LABELS.get(action, action)
                    self._write_log("到点触发 | 动作 %s | dry_run %s" % (label, self.dry_run))
                    if self.confirm_seconds > 0:
                        self.gate.begin(action)
                        self._write_log("进入 %g 秒确认倒计时 | 期间可取消" % self.confirm_seconds)
                        self._ui(lambda a=action: self._show_confirm(a))
                    else:
                        self._execute(action)
                elif state == "warn":
                    label = ACTION_LABELS.get(self.engine.action, self.engine.action)
                    self._ui(lambda l=label: self._set_status(
                        "还有不到 1 分钟，即将执行「%s」" % l, RED))
                    self._tray_notify("还有不到 1 分钟", "即将执行「%s」" % label)

                # 倒计时数字由弹窗自己在主线程刷新，这里只负责 fire / cancelled
                gstate, _gleft, gaction = self.gate.poll()
                if gstate == "fire":
                    self._execute(gaction)
                    self._ui(self._close_confirm)
                elif gstate == "cancelled":
                    self._write_log("确认倒计时已取消 | 跳过执行「%s」" %
                                    ACTION_LABELS.get(gaction, gaction))
                    self._ui(self._close_confirm)

                # 定时期间与确认倒计时期间都阻止系统睡眠（显示器仍可关闭）
                if self.engine.active or self.gate.waiting():
                    self._keep_awake()
                else:
                    self._release_awake()
            except Exception:
                self._write_log("守护线程异常 | " + traceback.format_exc())
            self._stop_event.wait(0.2)

    def _execute(self, action):
        label = ACTION_LABELS.get(action, action)
        self._write_log("开始执行「%s」| dry_run %s" % (label, self.dry_run))
        result = execute_action(action, self.dry_run)
        self._write_log("执行结果 | %s" % result)
        self._ui(lambda r=result: self._on_fired(r))

    def _ui(self, fn):
        """把界面更新调度回主线程（tkinter 不是线程安全的）。"""
        try:
            self.root.after(0, fn)
        except Exception:
            pass

    def _on_fired(self, result):
        self.card.itemconfigure(self.card_big, text="00:00:00", fill=RED)
        self.card.itemconfigure(self.card_label, text="时间到")
        self._set_status(result, RED if not self.dry_run else BLUE)
        self.cancel_btn.set_enabled(False)
        if self.tray_ready:
            self._tray_notify("时间到", result)

    # ---- 执行前 10 秒确认窗口 ----------------------------------------------
    def _show_confirm(self, action):
        """弹出置顶倒计时提示窗。只做展示，执行与否由守护线程的 ConfirmGate 决定。"""
        s = self.s
        label = ACTION_LABELS.get(action, action)
        self._confirm_label = label
        self._last_confirm_shown = None
        try:
            self._close_confirm()
            win = tk.Toplevel(self.root)   # 不用 transient：主窗口隐藏时也能独立显示
            self.confirm_win = win
            win.title("%s · %d 秒后执行「%s」" % (APP_NAME, int(self.confirm_seconds), label))
            w, h = s(420), s(272)
            sw, sh = win.winfo_screenwidth(), win.winfo_screenheight()
            win.geometry("%dx%d+%d+%d" % (w, h, max(0, (sw - w) // 2), max(0, (sh - h) // 3)))
            win.resizable(False, False)
            win.configure(bg=WHITE)
            win.attributes("-topmost", True)
            try:
                win.iconbitmap(default=sys.executable if FROZEN else resource_path("app.ico"))
            except Exception:
                pass
            # 关掉窗口不算取消，避免误关后电脑照样关机；给出明确反馈
            win.protocol("WM_DELETE_WINDOW", self._nudge_confirm)

            tk.Frame(win, bg=RED, height=s(6)).pack(fill="x")
            box = tk.Frame(win, bg=WHITE, padx=s(24), pady=s(16))
            box.pack(fill="both", expand=True)

            tk.Label(box, text="即将%s" % label, bg=WHITE, fg=INK,
                     font=("Microsoft YaHei UI", self.fpx(16), "bold"),
                     anchor="w").pack(fill="x")
            tk.Label(box, text="倒计时结束后将执行「%s」。强制结束程序会丢失未保存的工作，"
                               "请抓紧保存；不需要执行请点取消。" % label,
                     bg=WHITE, fg=MUTED, justify="left", anchor="w",
                     wraplength=s(368), font=self.F["hint"]).pack(fill="x", pady=(s(6), s(4)))

            count_row = tk.Frame(box, bg=WHITE)
            count_row.pack(fill="x", pady=(s(2), s(10)))
            self.confirm_count = tk.Label(count_row, text=str(int(self.confirm_seconds)),
                                          bg=WHITE, fg=RED,
                                          font=("Consolas", self.fpx(46), "bold"))
            self.confirm_count.pack(side="left")
            tk.Label(count_row, text="秒后自动执行", bg=WHITE, fg=MUTED,
                     font=("Microsoft YaHei UI", self.fpx(10))).pack(side="left", padx=(s(10), 0),
                                                              pady=(0, s(8)))

            btns = tk.Frame(box, bg=WHITE)
            btns.pack(fill="x")
            bw, bh = s(170), s(42)
            now_btn = RoundButton(btns, bw, bh, "立即执行", BLUE_LIGHT, BLUE,
                                  ("Microsoft YaHei UI", s(11), "bold"),
                                  command=self._confirm_now, hover="#DFE9FF", radius=s(10))
            now_btn.pack(side="left")
            cancel_btn = RoundButton(btns, bw, bh, "取消%s" % label, RED, WHITE,
                                     ("Microsoft YaHei UI", s(11), "bold"),
                                     command=self.cancel, hover="#D63C41", radius=s(10))
            cancel_btn.pack(side="right")
            self.confirm_buttons = [now_btn, cancel_btn]

            self.confirm_note = tk.Label(
                box, text="关闭窗口不会取消执行，请点击上方按钮选择",
                bg=WHITE, fg="#A6AEC0", font=self.F["hint"], anchor="w")
            self.confirm_note.pack(fill="x", pady=(s(10), 0))

            win.lift()
            win.focus_force()
            win.after(200, lambda: (win.lift(), win.focus_force()))
            try:
                win.bell()
            except Exception:
                pass

            # 主界面同步进入「确认中」状态，托盘/主界面也能取消
            self.card.itemconfigure(self.card_big, text="00:00:00", fill=RED)
            self.card.itemconfigure(self.card_label, text="确认中 · 可在提示窗口取消")
            self.card.itemconfigure(self.card_target,
                                    text="%s · %g 秒内可取消" % (label, self.confirm_seconds))
            self.cancel_btn.set_style(text="取消执行")
            self.cancel_btn.set_enabled(True)
            self._set_status("即将执行「%s」· %g 秒内可取消" % (label, self.confirm_seconds), RED)
            if self.tray_ready:
                self._tray_notify("即将%s" % label,
                                  "%g 秒后执行，可在提示窗口取消" % self.confirm_seconds)
            self._confirm_tick()
            self._write_log("确认提示窗口已弹出 | 动作 %s" % label)
        except Exception:
            self._write_log("确认提示窗口创建失败（不影响到点执行）| " + traceback.format_exc())

    def _confirm_tick(self):
        """弹窗自己的主线程刷新循环：按整秒边界唤醒，只在数字变化时改文字/标题。"""
        self._confirm_after_id = None
        if (self._closing or self.confirm_win is None or
                self.confirm_count is None or not self.gate.waiting()):
            return
        left = self.gate.remaining()
        if left <= 0:
            return
        self._update_confirm(left)
        # 下一次数字变化时刻 = 剩余时间跨过下一个整数秒；加 25ms 余量
        sec = int(math.ceil(left))
        delay = max(40, int((left - (sec - 1)) * 1000) + 25)
        try:
            self._confirm_after_id = self.root.after(delay, self._confirm_tick)
        except Exception:
            pass

    def _update_confirm(self, left):
        if self.confirm_win is None or self.confirm_count is None:
            return
        try:
            sec = max(0, int(math.ceil(float(left))))
            if sec == self._last_confirm_shown:
                return
            self._last_confirm_shown = sec
            self.confirm_count.configure(text=str(sec))
            self.confirm_win.title("%s · %d 秒后执行「%s」" %
                                   (APP_NAME, sec, self._confirm_label))
        except Exception:
            pass

    def _close_confirm(self):
        if self._confirm_after_id:
            try:
                self.root.after_cancel(self._confirm_after_id)
            except Exception:
                pass
            self._confirm_after_id = None
        win = self.confirm_win
        self.confirm_win = None
        self.confirm_count = None
        self.confirm_note = None
        self.confirm_buttons = []
        if win is not None:
            try:
                win.destroy()
            except Exception:
                pass
        try:
            self.cancel_btn.set_style(text="取消定时")
        except Exception:
            pass

    def _nudge_confirm(self):
        if self.confirm_win is None:
            return
        try:
            self.confirm_win.lift()
            self.confirm_win.focus_force()
            if self.confirm_note is not None:
                self.confirm_note.configure(
                    text="关闭窗口不会取消执行，请点「取消%s」" % self._confirm_label, fg=RED)
            self.confirm_win.bell()
        except Exception:
            pass

    def _confirm_now(self):
        if self.gate.execute_now():
            self._write_log("用户点击「立即执行」| 跳过剩余确认倒计时")
            for b in self.confirm_buttons:
                try:
                    b.set_enabled(False)
                except Exception:
                    pass
            if self.confirm_count is not None:
                self.confirm_count.configure(text="0")
            self._set_status("正在执行，请稍候", RED)

    def _keep_awake(self):
        """在守护线程内保持系统唤醒，每 30 秒重申一次。"""
        now_mono = time.monotonic()
        if self._awake_on and now_mono - self._last_awake < 30:
            return
        try:
            ctypes.windll.kernel32.SetThreadExecutionState(0x80000000 | 0x00000001)
            self._awake_on = True
            self._last_awake = now_mono
        except Exception:
            pass

    def _release_awake(self):
        if not self._awake_on:
            return
        try:
            ctypes.windll.kernel32.SetThreadExecutionState(0x80000000)
        except Exception:
            pass
        self._awake_on = False

    def _write_log(self, text):
        """写运行日志到 C 盘根目录 timer_log.log；无写权限时回退 exe 同目录。"""
        try:
            ts = datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S")
            line = "[%s] %s\n" % (ts, text)
            with self._log_lock:
                if self._log_path:
                    paths = [self._log_path]
                else:
                    paths = [os.path.join(LOG_DIR, LOG_FILE_NAME),
                             os.path.join(app_dir(), LOG_FILE_NAME)]
                for idx, path in enumerate(paths):
                    try:
                        with open(path, "a", encoding="utf-8") as f:
                            if self._log_path is None and idx > 0:
                                f.write("[%s] 日志位置 %s（C 盘根目录不可写，已回退）\n" %
                                        (ts, path))
                            f.write(line)
                        self._log_path = path
                        return
                    except OSError:
                        continue
        except Exception:
            pass

    def _set_status(self, text, color):
        try:
            bullet = "●"
            self.status.configure(text="%s  %s" % (bullet, text), fg=color)
        except Exception:
            pass

    # ---- 托盘 --------------------------------------------------------------
    def _setup_tray(self):
        try:
            import pystray
            from pystray import MenuItem as Item
            image = make_icon_image(64)
            menu = pystray.Menu(
                Item("显示主界面", lambda: self.root.after(0, self.show_window), default=True),
                Item("取消定时", lambda: self.root.after(0, self.cancel)),
                pystray.Menu.SEPARATOR,
                Item("退出程序", lambda: self.root.after(0, self.quit_app)),
            )
            self.tray = pystray.Icon("workbuddy_shutdown_timer", image, APP_NAME, menu)
            threading.Thread(target=self._tray_run, daemon=True).start()
        except Exception as exc:
            self.tray = None
            safe_print("tray unavailable:", exc)

    def _tray_run(self):
        try:
            self.tray_ready = True
            self.tray.run()
        except Exception as exc:
            safe_print("tray error:", exc)
        finally:
            self.tray_ready = False

    def _tray_notify(self, title, message):
        def go():
            try:
                if self.tray and self.tray_ready:
                    self.tray.notify(message, title)
            except Exception:
                pass
        threading.Thread(target=go, daemon=True).start()

    def show_window(self):
        try:
            self.root.deiconify()
            self.root.lift()
            self.root.focus_force()
        except Exception:
            pass

    # ---- 关闭与退出 --------------------------------------------------------
    def _on_close(self):
        if self.engine.active or self.gate.waiting():
            if self.tray_ready:
                self.root.withdraw()
                self._tray_notify("仍在后台计时", "双击托盘图标或右键可打开界面")
            else:
                self.root.iconify()
            self._set_status("已最小化 · 后台守护继续计时，到点照常执行", GREEN)
            self._write_log("窗口隐藏/最小化 | 定时任务保持运行")
        else:
            self.quit_app()

    def quit_app(self, force=False):
        # 有定时任务时先确认，避免从托盘误点退出导致定时被取消
        if (self.engine.active or self.gate.waiting()) and not force and not self._closing:
            try:
                # 用系统原生对话框：窗口隐藏到托盘时也能可靠弹出，不依赖 Tk 事件循环
                u = ctypes.windll.user32
                u.MessageBoxW.argtypes = [ctypes.c_void_p, ctypes.c_wchar_p,
                                          ctypes.c_wchar_p, ctypes.c_uint]
                u.MessageBoxW.restype = ctypes.c_int
                # MB_YESNO | MB_ICONQUESTION = 0x24；IDYES = 6
                ret = u.MessageBoxW(
                    0, "定时任务或执行确认正在进行，退出程序将取消。\n确定要退出吗？",
                    APP_NAME, 0x24)
                if ret != 6:
                    return
            except Exception:
                pass
        self._closing = True
        self.engine.cancel()
        self.gate.reset()
        self._close_confirm()
        self._stop_event.set()
        self._write_log("程序退出 | 定时任务已取消")
        try:
            if self._tick_after_id:
                self.root.after_cancel(self._tick_after_id)
        except Exception:
            pass
        try:
            if self.tray and self.tray_ready:
                self.tray.stop()
        except Exception:
            pass
        try:
            self.root.quit()
            self.root.destroy()
        except Exception:
            pass


# ----------------------------------------------------------------------------
# 入口
# ----------------------------------------------------------------------------

def main():
    argv = sys.argv[1:]
    if "--selftest" in argv:
        return run_selftest()

    dry_run = "--dryrun" in argv
    demo_seconds = 0
    confirm_seconds = CONFIRM_SECONDS
    scale_override = None            # --dpi=N 手动指定缩放，用于跨 DPI 复测 / 应急
    for a in argv:
        if a.startswith("--demo="):
            try:
                demo_seconds = max(1, float(a.split("=", 1)[1]))
            except ValueError:
                pass
        elif a.startswith("--confirm="):
            try:
                confirm_seconds = max(0.0, float(a.split("=", 1)[1]))
            except ValueError:
                pass
        elif a.startswith("--dpi="):
            try:
                scale_override = max(1.0, min(3.0, float(a.split("=", 1)[1])))
            except ValueError:
                pass
    if demo_seconds:
        dry_run = True

    enable_dpi_awareness()
    if not acquire_single_instance():
        try:
            ctypes.windll.user32.MessageBoxW(
                0, "定时关机已经在运行，请查看屏幕右下角的系统托盘。",
                APP_NAME, 0x40)
        except Exception:
            pass
        return 0

    root = tk.Tk()
    app = App(root, dry_run=dry_run, demo_seconds=demo_seconds,
              confirm_seconds=confirm_seconds, scale_override=scale_override)
    if "--minimize" in argv:
        root.after(1200, lambda: root.iconify())
    root.mainloop()
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except Exception:
        try:
            with open(os.path.join(app_dir(), "error.log"), "w", encoding="utf-8") as f:
                f.write(traceback.format_exc())
        except Exception:
            pass
        safe_print(traceback.format_exc())
        sys.exit(1)
