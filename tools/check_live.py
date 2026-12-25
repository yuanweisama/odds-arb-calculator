#!/usr/bin/env python3
"""一条命令验证"实时数据到底能不能拿到"。

    python tools/check_live.py                       # 用 config.yaml，live 模式
    python tools/check_live.py --token <doowhite>    # 临时指定 token（不落盘）
    python tools/check_live.py --pinnacle-key <key>  # 临时指定 pinnacle api_key
    python tools/check_live.py --json                # 机器可读输出
    python tools/check_live.py --only soft           # 只测一家

做什么
------
1. 读 config.yaml（缺失就用默认值）
2. 按 sources.mode=live 建数据源
3. 逐个 fetch()，打印：比赛数 / 盘口数 / 前几条样例
4. 有失败就打印原因并以退出码 1 结束

不打印 token / api_key，也不写任何文件。
"""

from __future__ import annotations

import argparse
import json
import os
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "src"))

try:
    import httpx  # noqa: F401  (只做存在性检查)
except ImportError:
    print("缺少依赖 httpx —— 你现在用的解释器是：")
    print("  " + sys.executable)
    print()
    print("请用项目的 venv 跑（这是最常见的踩坑）：")
    print("  .venv/bin/python tools/check_live.py --only soft")
    print()
    print("或者先装依赖：")
    print("  .venv/bin/pip install -r requirements.txt")
    raise SystemExit(2)

from oddsarb.config import load_config  # noqa: E402
from oddsarb.sources import build_sources, describe_sources  # noqa: E402


def _print_book(name: str, src, events: list, limit: int) -> None:
    markets = sum(len(e.markets) for e in events)
    lives = sum(1 for e in events if e.live)
    print("  [OK] %-9s %-9s  %4d 场 / %4d 盘口 / %d 场滚球"
          % (name, describe_sources({name: src})[name], len(events), markets, lives))
    for e in events[:limit]:
        print("       - %-6s %-12s %s vs %s  %d 个盘口 %s"
              % (e.game or "?", e.league or "-", e.home, e.away, len(e.markets),
                 "live" if e.live else ""))


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="验证实时数据源")
    ap.add_argument("--config", default=None, help="配置文件路径")
    ap.add_argument("--mode", default="live", choices=["live", "mock", "file"])
    ap.add_argument("--only", default=None, help="只测某一家（soft / pinnacle）")
    ap.add_argument("--limit", type=int, default=3, help="每家的样例条数")
    ap.add_argument("--token", default=None, help="临时指定 doowhite token")
    ap.add_argument("--pinnacle-key", default=None, help="临时指定 pinnacle api_key")
    ap.add_argument("--json", action="store_true", help="输出 JSON")
    a = ap.parse_args(argv)

    if a.token:
        os.environ["ODDSARB_DOOWHITE_TOKEN"] = a.token
    if a.pinnacle_key:
        os.environ["ODDSARB_PINNACLE_API_KEY"] = a.pinnacle_key

    cfg, cfg_path = load_config(a.config)
    cfg.setdefault("sources", {})["mode"] = a.mode

    print("配置: %s" % cfg_path)
    print("模式: %s" % a.mode)
    try:
        sources = build_sources(cfg)
    except Exception as e:
        print("[FAIL] 建数据源失败: %s: %s" % (type(e).__name__, e))
        return 1

    _REF: dict = {}
    print("数据源: %s" % json.dumps(describe_sources(sources), ensure_ascii=False))
    for name, src in sources.items():
        if hasattr(src, "public_token"):
            print("  %s: token=%s public-token=%s"
                  % (name, "有" if src.token else "缺", "有" if src.public_token else "缺"))
    print("-" * 64)

    report: dict[str, dict] = {}
    failed = 0
    for name, src in sources.items():
        if a.only and name != a.only:
            continue
        try:
            events = src.fetch()
        except Exception as e:
            failed += 1
            msg = "%s: %s" % (type(e).__name__, e)
            report[name] = {"ok": False, "error": msg}
            print("  [FAIL] %-9s %s" % (name, msg))
            hint = _hint(msg)
            if hint:
                print("         → %s" % hint)
            continue
        report[name] = {
            "ok": True,
            "events": len(events),
            "markets": sum(len(e.markets) for e in events),
            "live": sum(1 for e in events if e.live),
            "sample": [
                {"game": e.game, "league": e.league, "home": e.home, "away": e.away,
                 "markets": len(e.markets)}
                for e in events[: a.limit]
            ],
        }
        _print_book(name, src, events, a.limit)
        _REF[name] = events

    print("-" * 64)

    # 两家的场次能不能对上？很多人看到"平博有数据但不显示对比"会以为是程序坏了，
    # 其实是项目不重叠 / 队名写法不同。这里顺手跑一遍诊断，把结论打出来。
    if not a.only and report.get("soft", {}).get("ok") and \
            report.get("pinnacle", {}).get("ok"):
        try:
            from oddsarb.diagnose import diagnose
            soft_evs = _REF.get("soft") or []
            sharp_evs = _REF.get("pinnacle") or []
            d = diagnose(soft_evs, sharp_evs)
            print("匹配诊断: [%s] %s" % (d["stage"], d["headline"]))
            if d.get("advice"):
                print("          → %s" % d["advice"])
            print("          两家共同项目: %s；配对 %d 场"
                  % (", ".join(d["games"]["shared"]) or "无", d["pairs"]))
        except Exception as e:
            print("匹配诊断跑不起来（不影响取数）: %s: %s" % (type(e).__name__, e))

    if a.json:
        print(json.dumps(report, ensure_ascii=False, indent=2))

    if failed:
        print("失败 %d 家。检查 token / api_key / 镜像域名 / 网络。" % failed)
        return 1
    if not report:
        print("没有匹配的数据源（--only 写错了？）")
        return 1
    print("全部数据源可用。")
    return 0


def _hint(msg: str) -> str:
    low = msg.lower()
    if "token" in low and ("过期" in msg or "无效" in msg or "401" in msg):
        return "doowhite token 约 1 天有效，重新取一个后 export ODDSARB_DOOWHITE_TOKEN=..."
    if "api_key" in low or "api key" in low:
        return "pinnacle 需要自己的 api_key + 可访问的镜像域名（base_url）"
    if "timeout" in low or "connect" in low:
        return "网络不通：这家域名可能需要代理，在 books.<name>.proxy 里填代理地址"
    return ""


if __name__ == "__main__":
    raise SystemExit(main())
