#!/usr/bin/env python3
"""把站点「下单接口」的各种错误形态逐个演给你看。

    python tools/replay_errors.py                 # 跑全部场景
    python tools/replay_errors.py --only market_closed
    python tools/replay_errors.py --list          # 只列场景名
    python tools/replay_errors.py --json          # 机器可读

每个场景：切场景 → 发一次模拟下单 → 用 parse_site_response() 解析 →
打印「原始响应 / 解析结果 / 客户端该怎么处理」。

全程本地沙盒（127.0.0.1），不下真注、不联网。

为什么要这个
------------
站点返回的错误有 5 种形态，客户端只认一种就会被另一种打懵：

    {"errors": "Market is closed"}              字符串
    {"errors": {"amount": ["below minimum"]}}   对象 → 字段 → 原因列表
    {"detail": "Odds have changed"}             换个键名
    {"message": "..."}                          再换一个
    <html>502 Bad Gateway</html>                根本不是 JSON

这些结构是从参考实现 `place_bet` 的反汇编里逐条对出来的。
"""

from __future__ import annotations

import argparse
import json
import sys
import threading
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "src"))

try:
    import httpx  # noqa: F401
except ImportError:
    print("缺少 httpx，请用 .venv/bin/python 运行：")
    print("  .venv/bin/python tools/replay_errors.py")
    raise SystemExit(2)

from oddsarb.betting import Account, AccountPool, BetRequest, BettingPool  # noqa: E402
from oddsarb.betting.sandbox import SCENARIOS, make_server  # noqa: E402

# 场景 → (教学说明, 客户端建议动作)
NOTES: dict[str, tuple[str, str]] = {
    "ok": ("正常成交", "取单号存库，标记已下注"),
    "below_minimum": ("字段级错误：注额低于站点下限",
                      "读 field_errors['amount']，把注额提到 min_amount 以上再试"),
    "market_closed": ("字符串错误：盘口暂停/关闭",
                      "不要重试同一 market_id，换盘口或等 status 变 open"),
    "odds_changed": ("409 冲突：赔率已变",
                     "重新拉一次赔率，超过可接受滑点就放弃"),
    "unauthorized": ("401：token 或 public-token 失效",
                     "别重试，触发重新抓 token"),
    "insufficient": ("业务错误：余额不足",
                     "降注额或换账号，**不要**当成网络错误重试"),
    "duplicate": ("重复提交（幂等键没生效）",
                  "检查 X-UNIQUE 是否每个请求唯一；收到这个**绝对不要**重试"),
    "invalid_market": ("字段级错误：market_id 不存在或已下架",
                       "从行情里剔除这个 market_id"),
    "server_error": ("502 + HTML 错误页（被 WAF 或网关拦）",
                     "按错误页处理，退避重试；别把 HTML 当 JSON 解析"),
}


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="逐个演示下单接口的错误形态")
    ap.add_argument("--only", default=None, help="只跑一个场景")
    ap.add_argument("--list", action="store_true", help="列出场景名")
    ap.add_argument("--json", action="store_true", help="机器可读输出")
    a = ap.parse_args(argv)

    names = list(SCENARIOS)
    if a.only:
        if a.only not in SCENARIOS:
            print("未知场景 %r，可选: %s" % (a.only, ", ".join(names)))
            return 2
        names = [a.only]
    elif a.list:
        for n in names:
            print("%-16s %s" % (n, NOTES.get(n, ("",))[0]))
        return 0

    srv = make_server("127.0.0.1", 0)
    base = "http://127.0.0.1:%d" % srv.server_address[1]
    threading.Thread(target=srv.serve_forever, name="sandbox", daemon=True).start()

    results = []
    try:
        acc = Account(name="replay", token="sandbox-rp", api_url=base)
        with BettingPool(AccountPool([acc])) as bp:
            for name in names:
                httpx.post(base + "/api/scenario/",
                           json={"name": name}, trust_env=False, timeout=5)
                r = bp.place(BetRequest("replay", market_id=1929430003,
                                        odds=1.43, amount=50))
                why, todo = NOTES.get(name, ("", ""))
                results.append({
                    "scenario": name, "why": why, "action": todo,
                    "status": r.status, "ok": r.ok,
                    "explain": r.explain(),
                    "field_errors": (r.parsed.field_errors if r.parsed else {}),
                    "is_json": (r.parsed.is_json if r.parsed else None),
                })
                if not a.json:
                    print("=" * 66)
                    print("场景   %s" % name)
                    print("含义   %s" % why)
                    print("响应   HTTP %s%s" % (r.status,
                          "" if (r.parsed and r.parsed.is_json) else "（非 JSON）"))
                    print("解析   %s" % r.explain())
                    if r.parsed and r.parsed.field_errors:
                        print("字段   %s" % json.dumps(r.parsed.field_errors,
                                                       ensure_ascii=False))
                    print("建议   %s" % todo)
    finally:
        srv.shutdown()

    if a.json:
        print(json.dumps(results, ensure_ascii=False, indent=2))

    if not a.json:
        print("=" * 66)
        print("全部 %d 个场景跑完。这些都是站点真实会返回的形态，"
              "客户端要能逐个区分。" % len(results))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
