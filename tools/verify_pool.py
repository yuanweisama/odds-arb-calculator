#!/usr/bin/env python3
"""验证「线程池 + 每账号固定出口」是不是真的生效。

    python tools/verify_pool.py                 # 起沙盒+假代理，跑完整验证
    python tools/verify_pool.py --accounts 6    # 改并发账号数
    python tools/verify_pool.py --json          # 机器可读
    python tools/verify_pool.py --dry-run       # 只打印计划

它证明五件事
------------
1. **每个账号真的从不同出口出去** —— 沙盒记录的 `hop` 各不相同
2. **同一账号始终是同一个出口**（sticky） —— 每账号多次请求 hop 集合大小为 1
3. **真的并发了** —— 用到了多个 worker 线程，且总耗时 < 串行耗时
4. **线程池确实在复用线程** —— worker 线程数 ≤ max_workers
5. **账号之间没有串味** —— 每个 hop 只对应一个账号，反之亦然

全程本地：`127.0.0.1` 沙盒 + `127.0.0.2…` 假代理，不出网。
"""

from __future__ import annotations

import argparse
import json
import sys
import threading
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "src"))

try:
    import httpx  # noqa: F401
except ImportError:
    print("缺少 httpx，请用 .venv/bin/python 运行：")
    print("  .venv/bin/python tools/verify_pool.py")
    raise SystemExit(2)

from oddsarb.betting import Account, AccountPool, BettingPool, PoolConfig  # noqa: E402
from oddsarb.betting.proxyfan import (  # noqa: E402
    can_bind, loopback_ips, make_proxy, start_threads,
)
from oddsarb.betting.sandbox import make_server  # noqa: E402

OK = "[OK]"
BAD = "[!!]"


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="验证多账号 sticky 出口 + 线程池")
    ap.add_argument("--accounts", type=int, default=4, help="账号数（默认 4）")
    ap.add_argument("--bets", type=int, default=3, help="每账号下注次数（默认 3）")
    ap.add_argument("--workers", type=int, default=4, help="线程池大小（默认 4）")
    ap.add_argument("--json", action="store_true")
    ap.add_argument("--dry-run", action="store_true")
    a = ap.parse_args(argv)

    n = max(1, a.accounts)
    ips = loopback_ips(n)
    usable = [ip for ip in ips if can_bind(ip)]
    if len(usable) < n:
        print("%s 这台机器只有 %d 个可用回环 IP（要 %d 个）"
              % (BAD, len(usable), n))
        print("  可用: %s" % (usable or "无"))
        print("  提示: Linux 默认整段 127/8 都在 lo 上；不够就把 --accounts 调小")
        return 2

    print("沙盒: 127.0.0.1:18080")
    print("假代理: %s" % ", ".join(usable))
    print("账号 %d 个 · 每账号 %d 注 · 线程池 %d" % (n, a.bets, a.workers))
    print("-" * 62)

    if a.dry_run:
        for i, ip in enumerate(usable):
            print("  账号 acc%d → %s" % (i + 1, ip))
        print("--dry-run: 不启动")
        return 0

    # ---- 起沙盒 + 假代理
    srv = make_server("127.0.0.1", 18080)
    threading.Thread(target=srv.serve_forever, name="sandbox", daemon=True).start()

    proxies = []
    for ip in usable:
        ps, url = make_proxy(ip, port=0)
        proxies.append((ps, url))
    start_threads([p for p, _ in proxies])

    accounts = [
        Account(name="acc%d" % (i + 1), token="sandbox-token-%d" % (i + 1),
                proxy=proxies[i][1], api_url="http://127.0.0.1:18080",
                note="出口 %s" % usable[i])
        for i in range(n)
    ]
    pool = AccountPool(accounts)

    # ---- 并发下单
    t0 = time.perf_counter()
    with BettingPool(pool, PoolConfig(max_workers=a.workers)) as bp:
        results = []
        for _ in range(a.bets):
            results.extend(bp._run_account_parallel(accounts, market_id=9001))
    elapsed = time.perf_counter() - t0

    # ---- 取证据
    evidence = httpx.get("http://127.0.0.1:18080/evidence",
                         trust_env=False, timeout=10).json()["requests"]

    srv.shutdown()
    for ps, _ in proxies:
        ps.shutdown()
    from oddsarb.betting.proxyfan import close_all
    close_all()

    # ---- 断言
    checks: list[tuple[str, bool, str]] = []

    per_account_hops: dict[str, set[str]] = {}
    for row in evidence:
        per_account_hops.setdefault(row["token_tail"], set()).add(row["hop"])
    token_to_acc = {acc.token[-6:]: acc.name for acc in accounts}

    # 1. 每账号出口唯一（sticky）
    sticky_ok = all(len(h) == 1 for h in per_account_hops.values())
    detail = "; ".join("%s→%s" % (token_to_acc.get(k, k), sorted(v))
                       for k, v in sorted(per_account_hops.items()))
    checks.append(("每账号固定一个出口 (sticky)", sticky_ok, detail))

    # 2. 不同账号出口互不相同
    hops = [next(iter(v)) for v in per_account_hops.values() if len(v) == 1]
    distinct_ok = len(set(hops)) == len(hops) and len(hops) == n
    checks.append(("账号之间出口互不相同", distinct_ok,
                   "%d 个账号 / %d 个出口" % (len(hops), len(set(hops)))))

    # 3. 请求总数对得上
    total_ok = len(evidence) == n * a.bets
    checks.append(("请求数 = 账号 × 注数", total_ok,
                   "期望 %d，实到 %d" % (n * a.bets, len(evidence))))

    # 4. 真的并发了：客户端 worker 线程不止一个
    threads_seen = sorted({r["thread"] for r in evidence
                           if r.get("thread") and r["thread"] != "?"})
    conc_ok = len(threads_seen) > 1
    from oddsarb.betting.sandbox import BET_DELAY_SEC
    serial = n * a.bets * BET_DELAY_SEC
    checks.append(("多个 worker 线程并行", conc_ok,
                   "%d 个客户端线程: %s"
                   % (len(threads_seen), ", ".join(threads_seen[:6]) or "无")))

    # 5. 线程复用（线程数 ≤ workers）
    reuse_ok = len(threads_seen) <= a.workers
    checks.append(("线程池复用（线程数 ≤ workers）", reuse_ok,
                   "%d ≤ %d" % (len(threads_seen), a.workers)))

    # 6. 比串行快：并发收益至少要吃掉 30%
    faster = elapsed < serial * 0.7
    checks.append(("总耗时明显低于串行", faster,
                   "并发 %.2fs vs 串行 %.2fs (收益 %.0f%%)"
                   % (elapsed, serial, max(0.0, (1 - elapsed / serial)) * 100)))

    # 7. 统计口径一致
    vio = pool.sticky_violations()
    checks.append(("AccountPool 未记录到出口漂移", not vio, json.dumps(vio)))

    if a.json:
        print(json.dumps({
            "checks": [{"name": c[0], "ok": c[1], "detail": c[2]} for c in checks],
            "elapsed_sec": round(elapsed, 3),
            "evidence": evidence,
            "stats": pool.snapshot(),
        }, ensure_ascii=False, indent=2))
    else:
        for name, ok, detail in checks:
            print("%s %-34s %s" % (OK if ok else BAD, name, detail))
        print("-" * 62)
        print("每账号证据：")
        for row in evidence[:12]:
            print("  %-6s hop=%-11s peer=%-10s client-thread=%-8s amount=%s"
                  % (token_to_acc.get(row["token_tail"], "?"), row["hop"] or "-",
                     row["peer"], row["thread"], row["amount"]))
        if len(evidence) > 12:
            print("  …共 %d 条" % len(evidence))

    failed = [c for c in checks if not c[1]]
    print("-" * 62)
    if failed:
        print("%s 失败 %d 项" % (BAD, len(failed)))
        return 1
    print("%s 全部通过：线程池生效，每账号出口固定且互不相同" % OK)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
