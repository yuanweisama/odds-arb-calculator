#!/usr/bin/env python3
"""网络体检：平博为什么连不上 / 该配哪个代理。

    .venv/bin/python tools/net_doctor.py            # 体检（发 3~5 个请求）
    .venv/bin/python tools/net_doctor.py --json
    .venv/bin/python tools/net_doctor.py --proxies http://127.0.0.1:7890,socks5h://127.0.0.1:1080

它按顺序回答四个问题
--------------------
1. 现在出口 IP 在哪个国家？（直连 / 走代理分别是什么）
2. pinnacle 的 guest 接口直连能不能通？（连不上就是墙/IP 封锁）
3. 本机常见的代理端口（clash 7890 等）通不通？**注意 clash 如果是 direct 模式，
   7890 等于没用** —— 这个脚本会把这件事明确说出来。
4. 最后给一条结论 + 下一步动作。

请求数量刻意压到最少（每个目标 1 次，超时 8 秒），失败不重试 ——
pinnacle 对地区/频率敏感，猛刷只会让封更久。
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "src"))

try:
    import httpx
except ImportError:
    print("缺少 httpx，请用 .venv/bin/python 运行")
    raise SystemExit(2)

from oddsarb.config import load_config  # noqa: E402

# 只读的出口 IP 查询（不记录任何东西）。用国内可直连的服务，免得体检本身失败。
IP_ECHO = "http://ip-api.com/json?fields=status,country,query"
PINNACLE = "https://guest.api.arcadia.pinnacle.com/0.1/sports/12/matchups"
PINNACLE_HEADERS = {
    "X-API-Key": "CmX2KcMrXuFmNg6YFbmTxE0y9CIrOi0R",
    "X-Device-UUID": "arb-tool-0001",
    "Origin": "https://www.pinnacle.com",
    "Referer": "https://www.pinnacle.com/",
    "Accept": "application/json",
    "User-Agent": "Mozilla/5.0",
}
TIMEOUT = 8.0

# 本机常见的代理入口。clash / verge 系列默认 7890。
COMMON_PROXIES = (
    "http://127.0.0.1:7890",
    "http://127.0.0.1:7891",
    "socks5h://127.0.0.1:7890",
    "socks5h://127.0.0.1:1080",
)


def _get(url: str, *, proxy: str = "", timeout: float = TIMEOUT,
         headers: dict | None = None) -> tuple[int, str, str]:
    """返回 (status, text, error)。status=0 表示没连上。"""
    try:
        with httpx.Client(proxy=proxy or None, timeout=timeout,
                          trust_env=False, follow_redirects=True) as c:
            r = c.get(url, headers=headers or {})
            return r.status_code, r.text[:600], ""
    except Exception as e:
        return 0, "", "%s: %s" % (type(e).__name__, str(e)[:160])


def _egress(proxy: str = "") -> dict:
    st, body, err = _get(IP_ECHO, proxy=proxy)
    if st == 200:
        try:
            d = json.loads(body)
            return {"ok": True, "ip": d.get("query"), "country": d.get("country")}
        except json.JSONDecodeError:
            pass
    return {"ok": False, "error": err or ("HTTP %d" % st)}


def _pinnacle(proxy: str = "") -> dict:
    st, body, err = _get(PINNACLE, proxy=proxy, headers=PINNACLE_HEADERS)
    out = {"ok": st == 200, "status": st, "error": err}
    if st == 200:
        try:
            arr = json.loads(body)
            out["items"] = len(arr) if isinstance(arr, list) else -1
        except json.JSONDecodeError:
            out["items"] = -1
    elif st in (451, 403, 401):
        out["hint"] = "地区封锁（HTTP %d）" % st
    return out


def _clash_mode() -> str:
    """读本机 clash 的当前模式（direct = 代理端口形同虚设）。读不到返回空串。"""
    sock = Path.home() / (".local/share/io.github.clash-verge-rev.clash-verge-rev"
                          "/verge-mihomo.sock")
    if not sock.exists():
        return ""
    try:
        import httpx as _hx
        t = _hx.HTTPTransport(uds=str(sock))
        with _hx.Client(transport=t, timeout=3) as c:
            r = c.get("http://localhost/configs")
            return str((r.json() or {}).get("mode") or "")
    except Exception:
        return ""


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="网络体检：平博为什么连不上")
    ap.add_argument("--proxies", default="", help="逗号分隔的候选代理（默认测本机常见端口）")
    ap.add_argument("--json", action="store_true")
    a = ap.parse_args(argv)

    cfg, _ = load_config()
    book = ((cfg.get("sources") or {}).get("books") or {}).get("pinnacle") or {}
    configured = str(book.get("proxy") or "")

    report: dict = {"configured_proxy": configured, "checks": {}}

    print("=" * 64)
    print("1) 出口 IP（直连）")
    direct = _egress()
    report["checks"]["egress_direct"] = direct
    if direct["ok"]:
        print("   %s  (%s)" % (direct["ip"], direct["country"]))
    else:
        print("   查不到：%s" % direct.get("error"))

    print("2) pinnacle guest 接口（直连）")
    pin_direct = _pinnacle()
    report["checks"]["pinnacle_direct"] = pin_direct
    if pin_direct["ok"]:
        print("   ✓ HTTP 200，%s 条 matchups" % pin_direct.get("items"))
    else:
        print("   ✗ %s" % (pin_direct.get("hint") or pin_direct.get("error") or
                           "HTTP %s" % pin_direct.get("status")))

    proxies = [p.strip() for p in a.proxies.split(",") if p.strip()] or list(COMMON_PROXIES)
    print("3) 通过候选代理访问 pinnacle")
    ok_proxies: list[str] = []
    for p in proxies:
        pin = _pinnacle(p)
        report["checks"]["pinnacle@" + p] = pin
        if pin["ok"]:
            eg = _egress(p)
            report["checks"]["egress@" + p] = eg
            print("   ✓ %-30s %s 条  （出口 %s %s）"
                  % (p, pin.get("items"), eg.get("ip") or "?", eg.get("country") or "?"))
            ok_proxies.append(p)
        else:
            print("   ✗ %-30s %s" % (p, (pin.get("error") or pin.get("hint")
                                        or "HTTP %s" % pin.get("status"))[:70]))

    mode = _clash_mode()
    report["clash_mode"] = mode
    if mode:
        print("   本机 clash 模式: %s" % mode)
        if mode == "direct":
            print("   ⚠ direct 模式下 7890 等于没有代理 —— 所有流量仍然直连。")
            print("     要先在 Clash Verge 里切到「规则/全局」并选一个新加坡/日本节点。")

    print("-" * 64)
    verdict = ""
    if pin_direct["ok"]:
        verdict = ("pinnacle 直连就能通。那“配不上”是匹配层的问题："
                   "看面板「匹配诊断」，或跑 tools/check_live.py 看两家的项目分布。")
    elif ok_proxies:
        verdict = ("pinnacle 直连不通，但 %s 可以。把它填进 "
                   "config.yaml → sources.books.pinnacle.proxy（面板「数据源代理」也行）。"
                   % ok_proxies[0])
    else:
        verdict = ("pinnacle 直连和候选代理都不通。这就是“所有平博都匹配不上”的根因："
                   "锐庄一条数据都没有。需要先有一个能访问 pinnacle 的出口"
                   "（泰国/新加坡/日本），再谈匹配。")
    report["verdict"] = verdict
    print("结论: " + verdict)
    print("=" * 64)

    if a.json:
        print(json.dumps(report, ensure_ascii=False, indent=2))
    return 0 if (pin_direct["ok"] or ok_proxies) else 1


if __name__ == "__main__":
    raise SystemExit(main())
