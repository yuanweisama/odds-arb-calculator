"""运行日志：终端精简输出 + 文件按天轮转（保留 3 天）。

- 日志目录：`<项目根>/logs/oddsarb.log`
- 每天午夜轮转，保留今天 + 前 2 天（共 3 天）；启动时也会清掉超过 3 天的旧文件
- 终端只打有用的：启动摘要、抓取失败/恢复、机会出现、心跳、下单结果、token 事件
- uvicorn 的逐请求访问日志（面板每 5 秒轮询 `/api/state`）在 main.py 里关掉
"""

from __future__ import annotations

import logging
import time
from logging.handlers import TimedRotatingFileHandler
from pathlib import Path

LOG_KEEP_DAYS = 3
LOG_BASENAME = "oddsarb.log"

_CONSOLE_FMT = "%(asctime)s %(levelname)-5s %(message)s"
_FILE_FMT = "%(asctime)s %(levelname)-5s [%(name)s] %(message)s"


def log_dir() -> Path:
    from .config import project_root
    return project_root() / "logs"


def log_file() -> Path:
    return log_dir() / LOG_BASENAME


def prune_old_logs(directory: Path | None = None,
                   keep_days: int = LOG_KEEP_DAYS,
                   now: float | None = None) -> list[Path]:
    """删除超过 keep_days 天的轮转日志（按 mtime 判断）。"""
    directory = Path(directory) if directory is not None else log_dir()
    cutoff = (time.time() if now is None else float(now)) - keep_days * 86400
    removed: list[Path] = []
    if not directory.is_dir():
        return removed
    for p in directory.glob(LOG_BASENAME + "*"):
        try:
            if p.is_file() and p.stat().st_mtime < cutoff:
                p.unlink()
                removed.append(p)
        except OSError:
            pass
    return removed


def setup_logging(level: int = logging.INFO,
                  keep_days: int = LOG_KEEP_DAYS) -> Path:
    """配置根日志：终端 + 按天轮转文件。可重复调用（会替换自己的 handler）。"""
    directory = log_dir()
    directory.mkdir(parents=True, exist_ok=True)
    prune_old_logs(directory, keep_days)
    path = log_file()

    root = logging.getLogger()
    for h in list(root.handlers):
        if getattr(h, "_oddsarb_handler", False):
            root.removeHandler(h)
            try:
                h.close()
            except Exception:
                pass

    root.setLevel(level)

    console = logging.StreamHandler()
    console.setLevel(level)
    console.setFormatter(logging.Formatter(_CONSOLE_FMT, datefmt="%H:%M:%S"))
    console._oddsarb_handler = True

    # 保留今天 + 前 keep_days-1 天（共 keep_days 天）
    fileh = TimedRotatingFileHandler(
        path, when="midnight", interval=1,
        backupCount=max(0, int(keep_days) - 1),
        encoding="utf-8", delay=False,
    )
    fileh.suffix = "%Y-%m-%d"
    fileh.setLevel(level)
    fileh.setFormatter(logging.Formatter(_FILE_FMT, datefmt="%Y-%m-%d %H:%M:%S"))
    fileh._oddsarb_handler = True

    root.addHandler(console)
    root.addHandler(fileh)

    # 第三方库的噪声压掉；uvicorn 的逐请求访问日志由 main.py 的 access_log=False 关掉
    for name in ("httpx", "httpcore", "asyncio", "websockets", "uvicorn.access"):
        logging.getLogger(name).setLevel(logging.WARNING)
    return path
