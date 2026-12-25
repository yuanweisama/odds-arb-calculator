#!/usr/bin/env python3
"""礼貌地探测站点是否解封 / 凭证是否还有效。

    python tools/probe_once.py                # 发 2 个请求，间隔 3 秒，然后退出
    python tools/probe_once.py --requests 1   # 只发 1 个
    python tools/probe_once.py --dry-run      # 只打印要发什么，不发

设计原则
--------
**一次运行只发极少量请求，绝不循环重试。** 被封的时候猛刷只会让封更久。
每个请求之间强制 sleep，失败就报告、不重试。

它回答两个独立问题：
1. 站点解封了吗？       看 HTTP 403 / Cloudflare 挑战页
2. 凭证还有效吗？       看 200 / 401

三个探测点（按代价从低到高）：
    wallet   1 个请求   —— 只验 token，不碰行情，最轻
    featured 1 个请求   —— 验完整认证链（含 TF-Authorization 签名）
    ws       1 次连接   —— 验 WebSocket 能不能连上
"""

from __future__ import annotations

import argparse
import json
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "src"))

try:
    import httpx
except ImportError:
    print("缺少 httpx，请用 .venv/bin/python 运行：")
    print("  .venv/bin/python tools/probe_once.py")
    raise SystemExit(2)

from oddsarb.config import load_config  # noqa: E402
from oddsarb.sources.doowhite import PUBLIC_TOKEN_ENV, TOKEN_ENV, tf_auth  # noqa: E402
from oddsarb.sources.base import DEFAULT_TOKEN_FILE, read_secret_file  # noqa: E402
import os  # noqa: E402


def _endpoints() -> tuple[str, str]:
    """从 config.yaml 取当前配置的域名（别写死 —— 白标域名会变）。

    wallet 走 primary（`api.*`），featured 走 secondary（`api-v4.*`）。
    """
    cfg, _ = load_config()
    book = ((cfg.get("sources") or {}).get("books") or {}).get("soft") or {}
    secondary = str(book.get("api_v4_url") or "https://api-v4.yvqi4n.com").rstrip("/")
    primary = str(book.get("api_url") or "").rstrip("/")
    if not primary:
        # 没配就从 secondary 推：api-v4.x → api.x
        host = secondary.split("://", 1)[-1]
        primary = "https://" + (host.replace("api-v4.", "api.", 1))
    return primary, secondary


def _classify(status: int, body: str) -> str:
    low = body.lower()
    if status == 200:
        return "OK"
    if status in (401, 403):
        if "cloudflare" in low or "just a moment" in low or "you have been blocked" in low:
            return "BLOCKED(Cloudflare)"
        if "invalid authorization token" in low or "credentials were not provided" in low:
            return "AUTH_FAILED"
        return "DENIED(%d)" % status
    if status == 429:
        return "RATE_LIMITED"
    if status >= 500:
        return "SERVER_ERROR"
    return "HTTP_%d" % status


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="礼貌探测（一次只发 1-2 个请求）")
    ap.add_argument("--requests", type=int, default=2, choices=[1, 2],
                    help="最多发几个请求（默认 2）")
    ap.add_argument("--gap", type=float, default=3.0, help="请求间隔秒数（默认 3）")
    ap.add_argument("--timeout", type=float, default=20.0)
    ap.add_argument("--dry-run", action="store_true", help="只打印要发什么")
    ap.add_argument("--json", action="store_true")
    a = ap.parse_args(argv)

    token = read_secret_file(DEFAULT_TOKEN_FILE) or (os.environ.get(TOKEN_ENV) or "")
    public_token = (os.environ.get(PUBLIC_TOKEN_ENV) or "").strip()

    if not token:
        print("没有 token，先跑 tools/get_token.py")
        return 2

    primary, secondary = _endpoints()
    sig = tf_auth(token)
    plan = [
        ("wallet", primary + "/api/game-client/v8/wallet/",
         {"Authorization": "Token " + token}),
        ("featured", secondary + "/api/v8/events/featured?lang=en&page=1&page_size=1",
         ({"Authorization": "Token " + token, "TF-Authorization": sig}
          | ({"public-token": public_token} if public_token else {}))),
    ][: a.requests]

    print("只发 %d 个请求，间隔 %.0fs。失败就报，不重试。" % (len(plan), a.gap))
    print("-" * 58)
    for name, url, headers in plan:
        print("将请求 %-9s %s" % (name, url.split("?")[0]))
        print("  头: %s" % ", ".join(sorted(headers)))
    if a.dry_run:
        print("-" * 58)
        print("--dry-run: 没有发任何请求")
        return 0

    results = []
    for i, (name, url, headers) in enumerate(plan):
        if i:
            time.sleep(a.gap)
        t0 = time.perf_counter()
        try:
            with httpx.Client(timeout=a.timeout, trust_env=False,
                              follow_redirects=False) as c:
                r = c.get(url, headers=headers)
            body = r.text[:400]
            verdict = _classify(r.status_code, body)
            ms = (time.perf_counter() - t0) * 1000
            print("%-9s HTTP %-3d %-20s %.0f ms" % (name, r.status_code, verdict, ms))
            if verdict != "OK":
                print("          %s" % " ".join(body.split())[:140])
            results.append({"probe": name, "status": r.status_code,
                            "verdict": verdict, "ms": round(ms)})
        except Exception as e:
            print("%-9s 连接失败 %s: %s" % (name, type(e).__name__, str(e)[:90]))
            results.append({"probe": name, "status": 0,
                            "verdict": "NETWORK_ERROR",
                            "error": "%s: %s" % (type(e).__name__, e)})

    print("-" * 58)
    verdicts = {r["verdict"] for r in results}
    if any(v.startswith("BLOCKED") for v in verdicts):
        print("结论: 还在被封。别刷，等几小时再看。")
    elif "OK" in verdicts and "AUTH_FAILED" not in verdicts:
        print("结论: 通了，token 有效。可以跑 check_live.py 了。")
    elif "AUTH_FAILED" in verdicts:
        print("结论: 站点没封，但凭证过期 —— 重新跑 tools/get_token.py。")
    elif "NETWORK_ERROR" in verdicts:
        print("结论: 网络问题（可能需要代理），不是封禁。")

    if a.json:
        print(json.dumps(results, ensure_ascii=False, indent=2))
    return 0 if "OK" in verdicts else 1


if __name__ == "__main__":
    raise SystemExit(main())
