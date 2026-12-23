# -*- coding: utf-8 -*-
"""构建脚本：生成图标并打包成免安装的单文件 exe。

用法（在仓库根目录，已安装 requirements.txt 依赖）：
    python build.py
产物：仓库根目录下的「定时关机.exe」（单文件，约 20 MB）

版权所有 (c) 2026 YZCC.NET，按 MIT License 授权，详见 LICENSE。
"""
import os
import shutil
import subprocess
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = HERE
ICO = os.path.join(HERE, "app.ico")


def make_icon():
    from shutdown_timer import make_icon_image
    img = make_icon_image(256)
    img.save(ICO, format="ICO",
             sizes=[(16, 16), (24, 24), (32, 32), (48, 48),
                    (64, 64), (128, 128), (256, 256)])
    print("icon ->", ICO)


def build():
    make_icon()
    cmd = [
        sys.executable, "-m", "PyInstaller",
        "--noconfirm", "--clean", "--onefile", "--windowed",
        "--name", "ShutdownTimer",
        "--icon", ICO,
        "--add-data", ICO + os.pathsep + ".",
        "--collect-all", "pystray",
        "--hidden-import", "PIL.ImageDraw",
        "--hidden-import", "pystray._win32",
        os.path.join(HERE, "shutdown_timer.py"),
    ]
    print("building...")
    subprocess.check_call(cmd, cwd=HERE)
    src = os.path.join(HERE, "dist", "ShutdownTimer.exe")
    dst = os.path.join(ROOT, "定时关机.exe")
    shutil.copy2(src, dst)
    print("\nOK ->", dst, "(%.1f MB)" % (os.path.getsize(dst) / 1024.0 / 1024.0))


if __name__ == "__main__":
    build()
