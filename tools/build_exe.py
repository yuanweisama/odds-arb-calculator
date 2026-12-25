#!/usr/bin/env python3
"""跨平台打包脚本（Windows / Linux 通用）。

    python tools/build_exe.py --dry-run      # 只打印将要做什么
    python tools/build_exe.py                # 打包当前平台

产物:
    build/dist/oddsarb(.exe)

说明
----
- PyInstaller 不能交叉编译：在 Windows 上产出 .exe，在 Linux 上产出 ELF。
  要两套就分别在两个系统上各跑一次（或各用一次 CI）。
- fastapi / uvicorn 有大量运行时动态导入，靠 src/oddsarb/launcher.py 里的
  _preload() 显式导入兜底，所以入口必须用 launcher.py，不能用 main.py。
- `--add-data` 的分隔符两个平台不同（Windows 是 `;`，POSIX 是 `:`），
  这里用 os.pathsep 自动处理。
"""

from __future__ import annotations

import argparse
import os
import shutil
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
NAME = "oddsarb"


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="打包成单文件可执行程序")
    ap.add_argument("--clean", action="store_true", help="先删 build/dist")
    ap.add_argument("--dry-run", action="store_true", help="只打印命令")
    ap.add_argument("--onedir", action="store_true", help="打成目录而不是单文件")
    a = ap.parse_args(argv)

    try:
        import PyInstaller  # noqa: F401
    except ImportError:
        print("缺少 PyInstaller。安装:")
        print("  %s -m pip install pyinstaller" % sys.executable)
        return 2

    if a.clean:
        for d in ("build/build", "build/dist", "build/%s.spec" % NAME):
            p = ROOT / d
            if p.is_dir():
                print("删除目录", p)
                if not a.dry_run:
                    shutil.rmtree(p)
            elif p.exists():
                print("删除文件", p)
                if not a.dry_run:
                    p.unlink()

    sep = os.pathsep
    static = ROOT / "src" / "oddsarb" / "web" / "static"

    # 需要排除的重包。不排除会有两个后果：
    #   1. 产物从 15 MB 膨胀到 200 MB+
    #   2. 如果构建环境里同时装了 PyQt5 和 PySide6，PyInstaller 会直接报错
    #      （"attempt to collect multiple Qt bindings packages"）
    # 这个项目一个都用不到。
    EXCLUDES = [
        "PyQt5", "PyQt6", "PySide2", "PySide6", "shiboken2", "shiboken6",
        "tkinter", "_tkinter", "Tkinter",
        "matplotlib", "scipy", "pandas", "IPython", "jupyter", "notebook",
        "nbformat", "jsonschema", "zmq", "nacl", "black", "yapf", "blib2to3",
        "cryptography", "bcrypt", "paramiko", "sqlalchemy",
        "pytest", "pyflakes",
        "numpy", "PIL",
    ]
    # 注意：**不要**排除 setuptools / pkg_resources / jaraco。
    # PyInstaller 自己的运行时钩子 pyi_rth_pkgres.py 依赖 pkg_resources，
    # 而 pkg_resources 又会 import jaraco.text —— 排掉会得到
    #   ModuleNotFoundError: No module named 'jaraco.text'
    # 启动直接失败。这是实测踩过的坑。

    cmd = [
        sys.executable, "-m", "PyInstaller",
        "--noconfirm",
        "--name", NAME,
        "--paths", str(ROOT / "src"),
        "--add-data", "%s%soddsarb/web/static" % (static, sep),
        "--hidden-import", "uvicorn.logging",
        "--hidden-import", "uvicorn.loops",
        "--hidden-import", "uvicorn.loops.auto",
        "--hidden-import", "uvicorn.protocols",
        "--hidden-import", "uvicorn.protocols.http",
        "--hidden-import", "uvicorn.protocols.http.auto",
        "--hidden-import", "uvicorn.protocols.http.h11_impl",
        "--hidden-import", "uvicorn.protocols.websockets",
        "--hidden-import", "uvicorn.protocols.websockets.auto",
        "--hidden-import", "uvicorn.protocols.websockets.websockets_impl",
        "--hidden-import", "uvicorn.lifespan",
        "--hidden-import", "uvicorn.lifespan.on",
        "--hidden-import", "websockets",
        "--hidden-import", "anyio._backends._asyncio",
        "--collect-submodules", "uvicorn",
        "--distpath", str(ROOT / "build" / "dist"),
        "--workpath", str(ROOT / "build" / "work"),
        "--specpath", str(ROOT / "build"),
    ]
    for mod in EXCLUDES:
        cmd += ["--exclude-module", mod]
    cmd.append("--onedir" if a.onedir else "--onefile")
    cmd.append(str(ROOT / "src" / "oddsarb" / "launcher.py"))

    print("平台:", sys.platform)
    print("产物:", ROOT / "build" / "dist" / (NAME + (".exe" if os.name == "nt" else "")))
    print("命令:")
    print("  " + " ".join(('"%s"' % c if " " in c else c) for c in cmd))

    if a.dry_run:
        print("\n--dry-run: 未执行")
        return 0

    r = subprocess.run(cmd, cwd=str(ROOT))
    if r.returncode != 0:
        print("打包失败，退出码", r.returncode)
        return r.returncode
    print("打包完成")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
