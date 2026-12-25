#!/usr/bin/env python3
"""分析 probe_site.py 录下来的流量：哪条接口吐赔率、字段长什么样。

    .venv/bin/python tools/analyze_site.py --site golden456
    .venv/bin/python tools/analyze_site.py --site golden456 --top 30
    .venv/bin/python tools/analyze_site.py --site golden456 --json

它回答四个问题
--------------
1. **候选数据接口**：哪些 URL 返回的是"一堆比赛/盘口/赔率"的 JSON？
   （按 JSON 里出现 event / match / odds / market / handicap 等字段打分）
2. **字段形状**：每个候选接口返回的 JSON 顶层结构 + 数组里第一条样例
3. **鉴权方式**：请求头里到底带了什么（token 在哪、brand 头叫什么）
4. **还缺什么**：如果一条候选都没有，说明还没点进赛事页，回去再录一段

这个工具**只读文件**，不联网、不打站点。
"""

from __future__ import annotations

import argparse
import json
import re
import sys
from collections import Counter, defaultdict
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "src"))

# 出现这些键说明是"赛事/盘口数据"而不是站点配置
DATA_KEYS = {
    "event": 3, "events": 3, "match": 3, "matches": 3, "fixture": 2,
    "odds": 4, "price": 2, "prices": 3, "market": 3, "markets": 3,
    "handicap": 3, "line": 1, "selection": 3, "outcome": 2,
    "team": 2, "teams": 2, "home": 2, "away": 2, "participant": 2,
    "league": 2, "tournament": 2, "sport": 1, "sport_id": 2, "sportId": 2,
    "kickoff": 2, "startTime": 2, "start_time": 2, "period": 1,
    "moneyline": 2, "spread": 2, "total": 1, "score": 1,
}
# 明显是配置/埋点/人机验证的，降权
NOISE = ("posthog", "sentry", "gtag", "analytics", "captcha", "turnstile",
         "recaptcha", "favicon", "manifest", "health", "ping")

AUTH_HEADERS = ("authorization", "x-exp-signature", "x-brand-id", "x-api-key",
                "x-white-lable-name", "cookie", "x-bo-csrf", "x-dashboard-key")


def load(site_dir: Path) -> list[dict]:
    f = site_dir / "traffic.jsonl"
    if not f.exists():
        return []
    out = []
    for ln in f.read_text(encoding="utf-8", errors="replace").splitlines():
        ln = ln.strip()
        if not ln:
            continue
        try:
            out.append(json.loads(ln))
        except json.JSONDecodeError:
            continue
    return out


def _score_json(payload) -> int:
    """给一个 JSON 打"像不像赛事数据"的分。"""
    text = json.dumps(payload, ensure_ascii=False)[:200_000]
    low = text.lower()
    if any(n in low for n in NOISE):
        return 0
    score = 0
    for k, w in DATA_KEYS.items():
        if '"%s"' % k in text:
            score += w
    # 数组长度：一堆比赛 = 更像
    arr = None
    if isinstance(payload, list):
        arr = payload
    elif isinstance(payload, dict):
        for v in payload.values():
            if isinstance(v, list) and len(v) >= 3:
                arr = v
                break
    if arr:
        score += min(len(arr), 20)
        if arr and isinstance(arr[0], dict):
            score += 2 * len(set(arr[0]) & set(DATA_KEYS))
    return score


def _shape(payload, depth=2) -> dict:
    def t(v, d):
        if d <= 0:
            return type(v).__name__
        if isinstance(v, dict):
            return {k: t(x, d - 1) for k, x in list(v.items())[:18]}
        if isinstance(v, list):
            return [t(v[0], d - 1)] if v else []
        return type(v).__name__
    return t(payload, depth)


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="分析录下来的站点流量")
    ap.add_argument("--site", required=True)
    ap.add_argument("--dir", default="", help="site_recon 目录（默认 data/site_recon）")
    ap.add_argument("--top", type=int, default=15, help="列几个候选接口")
    ap.add_argument("--json", action="store_true")
    a = ap.parse_args(argv)

    base = Path(a.dir) if a.dir else ROOT / "data" / "site_recon"
    site_dir = base / a.site
    rows = load(site_dir)
    if not rows:
        print("没有录到流量：%s" % (site_dir / "traffic.jsonl"))
        print("先跑： .venv/bin/python tools/probe_site.py --site %s" % a.site)
        return 2

    print("记录: %s" % (site_dir / "traffic.jsonl"))
    print("共 %d 条（请求 + 响应）" % len(rows))

    # ---- 1) 按 URL（去掉 query）聚合 ----
    per_url: dict[str, dict] = defaultdict(lambda: {
        "hits": 0, "json": 0, "best": None, "best_score": 0, "status": set(),
        "methods": set(), "auth": set(),
    })
    hosts = Counter()
    for r in rows:
        if r.get("kind") != "response":
            continue
        url = str(r.get("url") or "")
        key = url.split("?")[0]
        d = per_url[key]
        d["hits"] += 1
        d["status"].add(r.get("status"))
        d["methods"].add(r.get("method"))
        for h in (r.get("headers") or {}):
            if h.lower() in AUTH_HEADERS:
                d["auth"].add(h.lower())
        hosts[url.split("://")[-1].split("/")[0]] += 1
        payload = r.get("json")
        if payload is None:
            continue
        d["json"] += 1
        sc = _score_json(payload)
        if sc > d["best_score"]:
            d["best_score"] = sc
            d["best"] = payload

    cands = sorted(
        ((k, v) for k, v in per_url.items() if v["json"] and v["best_score"] > 0),
        key=lambda kv: -kv[1]["best_score"],
    )

    print("\n=== 1) 候选数据接口（按“像赛事数据”打分）===")
    if not cands:
        print("  没有候选接口。可能还没点进「赛事/盘口」页，或者数据是 WebSocket 推的。")
        print("  建议：重新录一次，进去后点开一场比赛，停 30 秒再关。")
    for k, v in cands[: a.top]:
        auth = ",".join(sorted(v["auth"])) or "（无鉴权头）"
        print("  %3d 分  %-6s %-58s  x%-3d [%s]  鉴权: %s"
              % (v["best_score"], "/".join(sorted(v["methods"])), k[:58],
                 v["hits"], ",".join(str(s) for s in sorted(v["status"])), auth))

    print("\n=== 2) 字段形状（前 3 个候选）===")
    for k, v in cands[:3]:
        print("\n  %s   （%d 分）" % (k, v["best_score"]))
        print("  " + json.dumps(_shape(v["best"]), ensure_ascii=False)[:900])

    print("\n=== 3) 域名分布 ===")
    for h, n in hosts.most_common(12):
        print("  %5d  %s" % (n, h))

    print("\n=== 4) 请求头里出现过的鉴权字段 ===")
    auths = Counter()
    for r in rows:
        if r.get("kind") != "request":
            continue
        for h in (r.get("headers") or {}):
            if h.lower() in AUTH_HEADERS:
                auths[h.lower()] += 1
    if auths:
        for h, n in auths.most_common():
            print("  %5d  %s" % (n, h))
    else:
        print("  （没看到）—— 可能请求还没走 API，或者 headers 被浏览器隐藏")

    if a.json:
        out = {
            "site": a.site,
            "rows": len(rows),
            "candidates": [
                {"url": k, "score": v["best_score"], "hits": v["hits"],
                 "methods": sorted(v["methods"]),
                 "status": sorted(v["status"]),
                 "auth_headers": sorted(v["auth"]),
                 "shape": _shape(v["best"])}
                for k, v in cands[: a.top]
            ],
            "hosts": dict(hosts),
            "auth_headers": dict(auths),
        }
        print("\n" + json.dumps(out, ensure_ascii=False, indent=2)[:8000])
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
