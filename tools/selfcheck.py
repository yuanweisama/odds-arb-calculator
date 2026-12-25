#!/usr/bin/env python3
"""自检脚本：一条命令验证"能不能跑起来"。

    python tools/selfcheck.py
    python tools/selfcheck.py --build          # 顺带检查打包工具链
    python tools/selfcheck.py --dry-run        # 只报告，不启动服务

检查项：
  1. Python 版本
  2. 依赖是否齐全
  3. 单元测试是否全绿
  4. 引擎能不能算出机会（纯内存，0.1 秒）
  5. 能不能起服务、/healthz + /api/state 通不通、页面能不能返回
  6. （可选）PyInstaller 在不在

跨平台：Windows / Linux 都适用，退出码 0 = 全过。
"""

from __future__ import annotations

import argparse
import importlib.util
import json
import subprocess
import sys
import threading
import time
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "src"))

OK = "\033[32m✓\033[0m" if sys.stdout.isatty() else "[OK]"
BAD = "\033[31m✗\033[0m" if sys.stdout.isatty() else "[FAIL]"

_fails: list[str] = []


def check(name: str, fn) -> bool:
    try:
        detail = fn()
        print("%s %s%s" % (OK, name, (" — " + detail) if detail else ""))
        return True
    except Exception as e:
        print("%s %s — %s: %s" % (BAD, name, type(e).__name__, e))
        _fails.append(name)
        return False


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="项目自检")
    ap.add_argument("--dry-run", action="store_true", help="不起服务")
    ap.add_argument("--build", action="store_true", help="检查 PyInstaller")
    ap.add_argument("--port", type=int, default=8877)
    a = ap.parse_args(argv)

    print("项目根:", ROOT)
    print("-" * 56)

    check("Python 版本 >= 3.10", lambda: sys.version.split()[0]
          if sys.version_info >= (3, 10)
          else (_ for _ in ()).throw(RuntimeError("需要 3.10+")))

    def deps():
        need = {"fastapi": "fastapi", "uvicorn": "uvicorn", "yaml": "PyYAML",
                "httpx": "httpx[socks]"}
        miss = [p for m, p in need.items() if importlib.util.find_spec(m) is None]
        if miss:
            raise RuntimeError("缺 " + ", ".join(miss))
        return "fastapi / uvicorn / PyYAML"

    check("依赖已安装", deps)

    def unit():
        r = subprocess.run(
            [sys.executable, "-m", "pytest", "tests", "-q", "--no-header"],
            cwd=str(ROOT), capture_output=True, text=True,
        )
        if r.returncode != 0:
            raise RuntimeError((r.stdout or r.stderr).strip().splitlines()[-1])
        return (r.stdout or "").strip().splitlines()[-1]

    check("单元测试", unit)

    def engine():
        from oddsarb.engine import Engine
        from oddsarb.sources import MockSource

        eng = Engine({
            "soft": MockSource(book="soft"),
            "pinnacle": MockSource(book="pinnacle"),
        })
        snap = eng.tick()
        if snap.last_error:
            raise RuntimeError(snap.last_error)
        if not snap.opportunities:
            raise RuntimeError("没算出任何机会")
        return "%d 场比赛 → %d 条机会" % (snap.matched, len(snap.opportunities))

    check("引擎能算出机会", engine)

    if a.dry_run:
        print("-" * 56)
        print("--dry-run: 跳过服务检查")
    else:
        _check_server(a.port)

    if a.build:
        check("PyInstaller",
              lambda: "已安装" if importlib.util.find_spec("PyInstaller") else
              (_ for _ in ()).throw(RuntimeError(
                  "未安装，打包前请 pip install pyinstaller")))

    print("-" * 56)
    if _fails:
        print("失败 %d 项: %s" % (len(_fails), ", ".join(_fails)))
        return 1
    print("全部通过")
    return 0


def _check_server(port: int) -> None:
    """起一个真服务，打几个接口，然后关掉。"""
    import uvicorn

    from oddsarb.web.app import create_app

    # selfcheck 必须可复现：强制用 mock，别被用户的 config.yaml（可能已切 live）影响
    import tempfile, yaml
    cfg_src = ROOT / "config.yaml"
    cfg = yaml.safe_load(cfg_src.read_text(encoding="utf-8")) if cfg_src.exists() else {}
    cfg.setdefault("sources", {})["mode"] = "mock"
    tmp_cfg = Path(tempfile.mkdtemp()) / "selfcheck.yaml"
    tmp_cfg.write_text(yaml.safe_dump(cfg, allow_unicode=True), encoding="utf-8")
    app = create_app(tmp_cfg)
    config = uvicorn.Config(app, host="127.0.0.1", port=port, log_level="error")
    server = uvicorn.Server(config)
    t = threading.Thread(target=server.run, daemon=True)
    t.start()

    base = "http://127.0.0.1:%d" % port
    try:
        for _ in range(60):
            try:
                urllib.request.urlopen(base + "/healthz", timeout=1).read()
                break
            except Exception:
                time.sleep(0.15)
        else:
            raise RuntimeError("服务 9 秒内没起来")

        def health():
            d = json.loads(urllib.request.urlopen(base + "/healthz", timeout=3).read())
            if not d.get("ok"):
                raise RuntimeError(str(d))
            return "v" + d.get("version", "?")

        check("服务 /healthz", health)

        def state():
            d = json.loads(urllib.request.urlopen(base + "/api/state", timeout=5).read())
            if "opportunities" not in d:
                raise RuntimeError("响应缺 opportunities")
            return "%d 条机会" % len(d["opportunities"])

        check("服务 /api/state", state)

        def page():
            body = urllib.request.urlopen(base + "/", timeout=5).read().decode("utf-8")
            if "赔率套利" not in body:
                raise RuntimeError("页面内容不对")
            return "%d 字节" % len(body)

        check("服务 /", page)
    finally:
        server.should_exit = True
        t.join(timeout=5)


if __name__ == "__main__":
    raise SystemExit(main())
