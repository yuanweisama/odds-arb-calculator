#!/usr/bin/env python3
"""看模拟下单记录（落盘的那份，重启不丢）。

    .venv/bin/python tools/show_bets.py                 # 最近 20 笔
    .venv/bin/python tools/show_bets.py -n 100          # 最近 100 笔
    .venv/bin/python tools/show_bets.py --account acc1  # 只看某个账号
    .venv/bin/python tools/show_bets.py --failed        # 只看失败
    .venv/bin/python tools/show_bets.py --json          # 机器可读
    .venv/bin/python tools/show_bets.py --summary       # 只看小结
    .venv/bin/python tools/show_bets.py --real          # 只看真钱
    .venv/bin/python tools/show_bets.py --book soft2    # 只看某家软庄

记录写在 `data/bet_records/bets.jsonl`（一行一笔，`kind=order`），
由 [`betting/pool.py`](../src/oddsarb/betting/pool.py) 每次下单后追加，
面板「模拟下单记录」读的是同一份。

**token 和请求头不落盘**，所以这里打印出来的东西可以直接贴给别人看。
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "src"))

from oddsarb.betting.recorder import Recorder  # noqa: E402

DEFAULT = ROOT / "data" / "bet_records" / "bets.jsonl"


def _f(v, nd=2):
    if v is None or v == "":
        return "—"
    try:
        return ("%%.%df" % nd) % float(v)
    except (TypeError, ValueError):
        return str(v)


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="查看模拟下单记录")
    ap.add_argument("-n", "--limit", type=int, default=20, help="最多几条（默认 20）")
    ap.add_argument("--account", default="", help="只看某个账号")
    ap.add_argument("--failed", action="store_true", help="只看失败")
    ap.add_argument("--json", action="store_true", help="输出 JSON")
    ap.add_argument("--summary", action="store_true", help="只看小结")
    ap.add_argument("--real", action="store_true", help="只看真实（真钱）下注")
    ap.add_argument("--book", default="", help="只看某家软庄（soft / soft2 …）")
    ap.add_argument("--path", default=str(DEFAULT), help="JSONL 路径")
    a = ap.parse_args(argv)

    rec = Recorder(a.path, enabled=False)
    summary = rec.summary()

    if a.json:
        print(json.dumps({
            "summary": summary,
            "items": rec.orders(limit=a.limit, account=a.account,
                                only_failed=a.failed),
        }, ensure_ascii=False, indent=2))
        return 0

    print("记录文件: %s" % summary["path"])
    print("存在: %s   总笔数: %d   成功: %d   失败: %d   锁定利润合计: %s"
          % ("是" if summary["exists"] else "否", summary["orders"],
             summary["ok"], summary["failed"],
             _f(summary["locked_profit"], 2)))
    print("-" * 100)
    if a.summary:
        return 0

    rows = rec.orders(limit=max(a.limit, 50), account=a.account,
                      only_failed=a.failed)
    if a.real:
        rows = [r for r in rows if (r.get("detail") or {}).get("real")]
    if a.book:
        rows = [r for r in rows
                if (r.get("detail") or {}).get("book") == a.book]
    rows = rows[: a.limit]
    if not rows:
        print("（没有记录）")
        print("\n先下一笔：面板右栏账号上的「注」，或")
        print("  curl -X POST localhost:8800/api/bet/once -H 'Content-Type: application/json' \\")
        print("    -d '{\"account\":\"acc1\",\"market_id\":1,\"odds\":2.0,\"amount\":50}'")
        return 0

    head = ("% -19s %-10s %8s %7s %9s %8s %9s %9s  %s"
            % ("时间", "账号", "注额", "赔率", "赢时净赚", "EV%",
               "对冲注", "锁利", "结果"))
    print(head)
    print("-" * 100)

    def _fmt_time(s):
        s = str(s or "")
        return s[:19].replace("T", " ")

    for r in rows:
        d = r.get("detail") or {}
        ok = "✓ %s" % (d.get("bet_id") or "") if r.get("parsed_ok") else \
             "✗ HTTP %s %s" % (r.get("status"), (r.get("parsed_msg") or "")[:28])
        d_ = r.get("detail") or {}
        tag = "真钱" if d_.get("real") else ("模拟" if d_.get("sandbox") else "")
        bk = d_.get("book") or ""
        print("%-19s %-10s %8s %7s %9s %8s %9s %9s  %s %s%s"
              % (_fmt_time(r.get("time")), str(r.get("account") or "")[:10],
                 _f(d.get("stake"), 1), _f(d.get("odds"), 3),
                 _f(d.get("win_profit"), 1), _f(d.get("ev_pct"), 2),
                 _f(d.get("hedge_stake"), 1), _f(d.get("hedge_profit"), 1),
                 ok, ("[%s]" % bk) if bk else "", (" " + tag) if tag else ""))
        md = (r.get("request_body") or {}).get("market_id")
        if md is not None:
            src = {"manual": "手动", "auto_sim": "程序自动模拟",
                   "auto_live": "程序自动真实"}.get(str(d.get("origin") or ""), "未知")
            print("    └ 盘口 %s · 来源 %s · 出口 %s · %sms · 线程 %s"
                  % (md, src, r.get("proxy") or "直连",
                     _f(r.get("latency_ms"), 0), r.get("thread") or "—"))

    print("-" * 100)
    print("共 %d 条（按时间从新到旧）" % len(rows))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
