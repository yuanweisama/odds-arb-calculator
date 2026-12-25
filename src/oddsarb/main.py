"""启动入口（开发 / 直接运行）。

Linux:
    python -m oddsarb.main
    python -m oddsarb.main --host 0.0.0.0 --port 8800

Windows:
    python -m oddsarb.main

打包成 exe 后（见 tools/build_exe.py）双击即可，会用 exe 同目录的 config.yaml。
"""

from __future__ import annotations

import argparse
import sys
import threading
import time
import webbrowser
from pathlib import Path

# 允许 `python src/oddsarb/main.py` 直接跑
if __package__ in (None, ""):
    sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from oddsarb.config import load_config  # noqa: E402
from oddsarb.logs import LOG_KEEP_DAYS, setup_logging  # noqa: E402


def _open_browser(url: str, delay: float = 1.5) -> None:
    def _go() -> None:
        time.sleep(delay)
        try:
            webbrowser.open(url)
        except Exception:
            pass

    threading.Thread(target=_go, daemon=True).start()


def _already_open(url: str) -> bool:
    """面板是不是已经在浏览器里开着了。

    不能直接读浏览器标签（跨进程做不到，也别去碰 Firefox 的 profile）。
    退而求其次：本次会话里已经开过同一个 URL 就记一笔 —— 这个标记
    (.tmp/browser_opened) 在服务重启之间是保留的，所以
    `kill uvicorn → serve_loop 自动重启` 不会再多开一个标签页。
    换端口/换主机时 URL 变了，会重新开一次（这是期望的）。
    """
    try:
        from .config import project_root
        f = project_root() / ".tmp" / "browser_opened"
        if f.is_file() and f.read_text(encoding="utf-8").strip() == url:
            return True
        f.parent.mkdir(parents=True, exist_ok=True)
        f.write_text(url, encoding="utf-8")
    except OSError:
        return False
    return False


def main(argv: list[str] | None = None) -> int:
    cfg, cfg_path = load_config()
    local = cfg.get("local", {})

    ap = argparse.ArgumentParser(prog="oddsarb", description="只读赔率套利计算器")
    ap.add_argument("--host", default=local.get("host", "127.0.0.1"))
    ap.add_argument("--port", type=int, default=int(local.get("port", 8800)))
    ap.add_argument("--config", default=None, help="配置文件路径")
    ap.add_argument("--no-browser", action="store_true", help="不自动打开浏览器")
    ap.add_argument("--reload", action="store_true", help="代码热重载（开发用）")
    args = ap.parse_args(argv)

    if args.config:
        cfg, cfg_path = load_config(args.config)

    # 运行日志：终端精简输出 + 文件按天轮转（保留 3 天）
    log_path = setup_logging()
    import logging
    log = logging.getLogger("oddsarb.main")

    if not cfg_path.exists():
        print("提示: 配置文件不存在，使用默认值 ->", cfg_path)

    url = "http://%s:%d" % (
        "127.0.0.1" if args.host in ("0.0.0.0", "::") else args.host,
        args.port,
    )
    print("=" * 52)
    print("  赔率套利计算器  已启动")
    print("  访问: %s" % url)
    if args.host in ("0.0.0.0", "::"):
        print("  注意: 监听 0.0.0.0，局域网/公网可访问，请自行加防火墙")
    print("  配置: %s" % cfg_path)
    print("  日志: %s（保留 %d 天）" % (log_path, LOG_KEEP_DAYS))
    print("  Ctrl+C 停止")
    print("=" * 52)
    log.info("服务启动 port=%s 配置=%s 日志=%s", args.port, cfg_path, log_path)

    if not args.no_browser:
        # 同一个面板已经开过就不再开 —— 重启服务不该多出一个浏览器标签页
        if _already_open(url):
            print("  浏览器里已经开着这个面板，不再新开标签页")
        else:
            _open_browser(url)

    import uvicorn

    # 打包成 exe 后不能用 "模块:变量" 字符串形式 —— PyInstaller 的 importer
    # 不保证能从字符串重新导入，直接传 app 对象更稳。
    # `--reload` 必须用字符串形式（reloader 要在子进程里重新导入），
    # 所以只在开发态才走那条路。
    reload = bool(args.reload) and not getattr(sys, "frozen", False)
    if reload:
        target = "oddsarb.web.app:app"
    else:
        from oddsarb.web.app import app as target  # type: ignore[assignment]

    uvicorn.run(
        target,
        host=str(args.host),
        port=args.port,
        reload=reload,
        # 日志统一走 oddsarb.logs：不覆盖根 logger，也不要逐请求访问日志
        # （面板每 5 秒轮询 /api/state，访问日志会把终端刷满）
        log_config=None,
        log_level=None,
        access_log=False,
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
