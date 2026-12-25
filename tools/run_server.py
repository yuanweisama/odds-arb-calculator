#!/usr/bin/env python3
"""一条命令跑起来（开发用，带依赖检查）。

用法:
    python tools/run_server.py
    python tools/run_server.py --host 0.0.0.0 --port 8800
    python tools/run_server.py --config config.yaml --dry-run

Windows: python  tools\\run_server.py
Linux  : python3 tools/run_server.py

这个脚本比 `python -m oddsarb.main` 多做的两件事：
  1. 先检查依赖，缺什么直接说清楚该怎么装，而不是甩一段 traceback
  2. 把 src/ 塞进 sys.path，所以不用 pip install -e .
"""

from __future__ import annotations

import argparse
import importlib.util
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "src"))

REQUIRED = {
    "fastapi": "fastapi",
    "uvicorn": "uvicorn[standard]",
    "pydantic": "pydantic",
    "yaml": "PyYAML",
    "httpx": "httpx[socks]",
}


def check_deps() -> list[str]:
    missing = []
    for mod, pkg in REQUIRED.items():
        if importlib.util.find_spec(mod) is None:
            missing.append(pkg)
    return missing


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="启动赔率套利计算器")
    ap.add_argument("--host", default=None)
    ap.add_argument("--port", type=int, default=None)
    ap.add_argument("--config", default=None)
    ap.add_argument("--no-browser", action="store_true")
    ap.add_argument("--dry-run", action="store_true", help="只做依赖检查，不启服务")
    a = ap.parse_args(argv)

    missing = check_deps()
    if missing:
        print("缺少依赖:", ", ".join(missing))
        print()
        print("安装:")
        print("  %s -m pip install -r requirements.txt" % sys.executable)
        print("或:")
        print("  %s -m pip install %s" % (sys.executable, " ".join(missing)))
        return 2

    print("依赖 OK，Python %d.%d.%d" % sys.version_info[:3])
    if a.dry_run:
        print("--dry-run: 不启动服务")
        return 0

    from oddsarb.main import main as run

    argv2: list[str] = []
    if a.host:
        argv2 += ["--host", a.host]
    if a.port:
        argv2 += ["--port", str(a.port)]
    if a.config:
        argv2 += ["--config", a.config]
    if a.no_browser:
        argv2 += ["--no-browser"]
    return run(argv2)


if __name__ == "__main__":
    raise SystemExit(main())
