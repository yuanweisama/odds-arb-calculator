"""PyInstaller 打包入口。

不要直接把这个文件当主程序用 —— 它只是给 PyInstaller 一个明确的入口，
避免打包时把 uvicorn 的动态 import 搞丢。

    pyinstaller --onefile --name oddsarb src/oddsarb/launcher.py

说明
----
uvicorn / fastapi 大量使用运行时动态导入，PyInstaller 静态分析抓不全，
所以这里显式地把关键子模块 import 一遍（见 _preload），让打包器能看见。
这在 Windows 和 Linux 上都需要。
"""

from __future__ import annotations

import os
import sys


def _preload() -> None:
    """显式导入那些 PyInstaller 静态分析看不到的模块。

    pyflakes 会报这些 import 未使用 —— 是故意的，不要删。
    它们的作用是在打包时被分析器看见，从而被收进产物里。
    """
    import uvicorn  # noqa: F401
    import uvicorn.loops.auto  # noqa: F401
    import uvicorn.loops.asyncio  # noqa: F401
    import uvicorn.protocols.http.auto  # noqa: F401
    import uvicorn.protocols.http.h11_impl  # noqa: F401
    import uvicorn.protocols.websockets.auto  # noqa: F401
    import uvicorn.protocols.websockets.websockets_impl  # noqa: F401
    import uvicorn.lifespan.on  # noqa: F401
    import anyio._backends._asyncio  # noqa: F401
    import fastapi  # noqa: F401
    import starlette.routing  # noqa: F401
    import starlette.middleware.errors  # noqa: F401
    import pydantic  # noqa: F401
    try:
        import websockets  # noqa: F401
    except ImportError:
        pass


def main() -> int:
    # 打包后 sys.path 里没有源码目录，把 _internal 加进去
    if getattr(sys, "frozen", False):
        base = os.path.dirname(sys.executable)
        internal = os.path.join(base, "_internal")
        for p in (base, internal):
            if os.path.isdir(p) and p not in sys.path:
                sys.path.insert(0, p)

    _preload()

    from oddsarb.main import main as run

    return run(sys.argv[1:])


if __name__ == "__main__":
    raise SystemExit(main())
