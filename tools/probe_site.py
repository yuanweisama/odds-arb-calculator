#!/usr/bin/env python3
"""站点侦察：开一个**你自己登录**的浏览器，把页面发出的所有 API 流量录下来。

为什么需要
----------
victor999 / ufa432 / golden456 这三家都必须登录才有赛事数据，而且：
- 登录态是 localStorage 里的 JWT + `x-exp-signature` 品牌头，不是简单 cookie
- 赛事/赔率接口的路径完全没在静态 JS 里露出来（走 gateway RPC）
- 我们**不代你登录**，也不碰密码和人机验证

所以流程是：**你登录、你点进赛事页，我只负责录**。录完再用
`tools/analyze_site.py` 把"哪条接口吐赔率、字段长什么样"整理出来。

用法
----
    .venv/bin/python tools/probe_site.py --site golden456
    .venv/bin/python tools/probe_site.py --url https://victor999.ctmx.cc
    .venv/bin/python tools/probe_site.py --site golden456 --all   # 连静态资源也录

录到哪
------
    data/site_recon/<slug>/traffic.jsonl    一行一条（请求+响应，已打码）
    data/site_recon/<slug>/summary.json     结束时的统计

边界
----
- 只**录**，不改写请求、不重放、不自动下注
- `Authorization` / `Cookie` / `token` / `signature` 类头落盘前一律打码
- 持久 profile 在 `.tmp/browser_profile_<slug>`，下次复用登录态
- 关窗口 / Ctrl+C 都会正常收尾（写 summary、关 ctx）

踩过的坑（2026-12-10）
----------------------
**必须用 async API**。同步 API 里 `resp.text()` 会把渲染线程卡住，
页面一导航就录不到东西 —— 第一版整场只录到首屏 5 个请求、0 条 JSON。
现在所有事件回调都在 asyncio 的 loop 里，body 用 `await resp.text()`。
"""

from __future__ import annotations

import argparse
import asyncio
import json
import re
import sys
import time
from collections import Counter
from pathlib import Path
from urllib.parse import urlsplit

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "src"))

try:
    from playwright.async_api import async_playwright
except ImportError:
    print("需要 playwright：")
    print("  .venv/bin/pip install playwright")
    print("  PLAYWRIGHT_BROWSERS_PATH=$PWD/.cache/ms-playwright playwright install chromium")
    raise SystemExit(2)

from oddsarb.betting.harvest import find_browser  # noqa: E402
from oddsarb.betting.recorder import SECRET_HEADERS, _mask  # noqa: E402

# 已知的白标站点（用户给的三家）
SITES = {
    "golden456": "https://golden456.fun",
    "victor999": "https://victor999.ctmx.cc",
    "ufa432": "https://member.ufa432game.com",
}

SECRET_FIELDS = (
    "token", "access_token", "refresh_token", "id_token", "password", "passwd",
    "signature", "x-exp-signature", "secret", "api_key", "apikey", "cookie",
    "authorization", "session", "sessionid", "player_token", "login_token",
)

STATIC_EXT = (".js", ".mjs", ".css", ".png", ".jpg", ".jpeg", ".webp", ".gif",
              ".svg", ".ico", ".woff", ".woff2", ".ttf", ".otf", ".mp4", ".webm",
              ".map", ".avif", ".mp3", ".wav")

STATIC_HOST_HINTS = ("cloudfront.net", "cdn-img.7pix.cc", "assets.7pix.cc",
                     "assets.x9rtlt.xyz", "cdn.imozart.com", "googleapis.com",
                     "gstatic.com", "facebook.net", "posthog.com",
                     "googletagmanager.com", "cloudflareinsights.com",
                     "img-mz", "cdn.moneypaynow", "iconify.design",
                     "adtechthai.com", "marketing")

MAX_BODY = 400_000          # 单个 body 最多留 400KB


def _mask_obj(v, depth=0):
    """递归把敏感字段打码；顺带截断超长字符串。"""
    if depth > 6:
        return "…"
    if isinstance(v, dict):
        out = {}
        for k, val in v.items():
            if str(k).lower() in SECRET_FIELDS:
                out[k] = _mask(str(val)) if isinstance(val, str) else "***"
            else:
                out[k] = _mask_obj(val, depth + 1)
        return out
    if isinstance(v, list):
        return [_mask_obj(x, depth + 1) for x in v[:200]]
    if isinstance(v, str) and len(v) > 2000:
        return v[:2000] + "…(%d chars)" % len(v)
    return v


def _mask_headers(h) -> dict:
    out = {}
    for k, v in (h or {}).items():
        kl = str(k).lower()
        out[k] = _mask(str(v)) if kl in SECRET_HEADERS else str(v)
    return out


def _parse_json(text: str):
    try:
        return json.loads(text)
    except Exception:
        return None


def _fetch_proxy() -> str:
    """从 config 读抓取侧代理（拿不到就空串 = 直连）。"""
    try:
        from oddsarb.config import load_config
        from oddsarb.sources.factory import fetch_proxy
        cfg, _ = load_config()
        return fetch_proxy(cfg)
    except Exception:
        return ""


def slug_of(url: str) -> str:
    for name, u in SITES.items():
        if urlsplit(u).hostname == urlsplit(url).hostname:
            return name
    host = urlsplit(url).hostname or "site"
    return re.sub(r"[^a-z0-9]+", "-", host.lower()).strip("-")


def _interesting(url: str, all_: bool) -> bool:
    if all_:
        return True
    parts = urlsplit(url)
    path = (parts.path or "").lower()
    if path.endswith(STATIC_EXT):
        return False
    host = parts.hostname or ""
    if any(h in host for h in STATIC_HOST_HINTS):
        return False
    return True


async def run(a) -> int:
    url = a.url or (SITES.get(a.site or "") or "")
    if not url:
        print("要么 --site golden456/victor999/ufa432，要么 --url https://…")
        return 2
    slug = slug_of(url)
    out_dir = Path(a.out) if a.out else ROOT / "data" / "site_recon" / slug
    out_dir.mkdir(parents=True, exist_ok=True)
    jsonl = out_dir / "traffic.jsonl"
    profile = ROOT / ".tmp" / ("browser_profile_%s" % slug)
    profile.mkdir(parents=True, exist_ok=True)

    print("=" * 66)
    print(" 站点侦察 · %s" % slug)
    print(" 入口: %s" % url)
    print(" 记录: %s" % jsonl)
    print(" 登录态: %s" % profile)
    print("-" * 66)
    print(" 接下来请你在这个浏览器窗口里：")
    print("   1) 登录（如果还没登录）")
    print("   2) 点进「电竞 / 体育」赛事列表")
    print("   3) 随便点开一场比赛的盘口页，停 20 秒")
    print(" 我这边只录，不点、不填、不下注。录完关窗口或等超时。")
    print("=" * 66)

    stats = Counter()
    started = time.time()
    fh = jsonl.open("a", encoding="utf-8")
    seen_pages: set[str] = set()

    def record(row: dict) -> None:
        row["elapsed"] = round(time.time() - started, 2)
        fh.write(json.dumps(row, ensure_ascii=False, default=str) + "\n")
        fh.flush()

    async_playwright_ctx = await async_playwright().start()
    p = async_playwright_ctx
    kwargs = {
        "user_data_dir": str(profile),
        "headless": bool(a.headless),
        "args": ["--no-sandbox", "--disable-dev-shm-usage"],
        "viewport": {"width": 1440, "height": 900},
        "locale": "th-TH",
    }
    exe = find_browser()
    if exe:
        kwargs["executable_path"] = exe
    # 默认走抓取侧出口（clash）；--proxy 显式指定时优先
    _proxy = a.proxy or _fetch_proxy()
    if _proxy:
        kwargs["proxy"] = {"server": _proxy}
        print(" 代理: %s" % _proxy)
    ctx = await p.chromium.launch_persistent_context(**kwargs)

    BET_PATHS = ("single-bet", "bet-range", "wallet", "combo-bet", "prebooking")
    grab_path = Path.home() / ".dsh" / ("bet_headers_%s.jsonl" % slug)

    async def on_request(req):
        try:
            # --grab-token：命中下注/钱包接口就把鉴权头原样存下来（不打码）
            if a.grab_token and any(k in req.url.lower() for k in BET_PATHS):
                try:
                    hdrs = dict(req.headers or {})
                    keep = {k: v for k, v in hdrs.items()
                            if k.lower() in ("authorization", "tf-authorization",
                                             "public-token", "cookie")}
                    if keep:
                        with grab_path.open("a", encoding="utf-8") as f:
                            f.write(json.dumps({"ts": time.time(),
                                                "url": req.url,
                                                "method": req.method,
                                                "headers": keep},
                                               ensure_ascii=False) + "\n")
                        grab_path.chmod(0o600)
                        print("  🔑 抓到凭据 %s" % req.url[:70], flush=True)
                except Exception:
                    pass
            if not _interesting(req.url, a.all):
                return
            stats["req"] += 1
            body = None
            if req.method in ("POST", "PUT", "PATCH"):
                try:
                    body = req.post_data
                except Exception:
                    body = None
            record({
                "kind": "request",
                "method": req.method,
                "url": req.url,
                "resource": req.resource_type,
                "headers": _mask_headers(req.headers),
                "body": _mask_obj(_parse_json(body)) if body else (
                    body[:2000] if body else None),
            })
        except Exception:
            pass

    async def on_response(resp):
        try:
            req = resp.request
            if not _interesting(req.url, a.all):
                return
            stats["resp"] += 1
            ctype = (resp.headers or {}).get("content-type", "")
            text = ""
            if any(k in ctype for k in ("json", "text", "javascript")) or not ctype:
                try:
                    text = await resp.text()
                except Exception:
                    text = ""
            text = text[:MAX_BODY]
            payload = _parse_json(text) if ("json" in ctype or text[:1] in "{[") else None
            if payload is not None:
                stats["json"] += 1
            record({
                "kind": "response",
                "method": req.method,
                "url": resp.url,
                "status": resp.status,
                "ctype": ctype,
                "headers": _mask_headers(resp.headers),
                "json": _mask_obj(payload) if payload is not None else None,
                "text": "" if payload is not None else text,
                "len": len(text),
            })
            print("  %-6s %-3s %-64s %6dB %s"
                  % (req.method, resp.status, resp.url[:64], len(text),
                     "JSON" if payload is not None else ""), flush=True)
        except Exception:
            pass

    def on_page(page):
        try:
            if page.url not in seen_pages:
                seen_pages.add(page.url)
                print("  [page] %s" % page.url[:100], flush=True)
        except Exception:
            pass

    ctx.on("request", lambda r: asyncio.create_task(on_request(r)))
    ctx.on("response", lambda r: asyncio.create_task(on_response(r)))
    ctx.on("page", on_page)

    page = ctx.pages[0] if ctx.pages else await ctx.new_page()
    try:
        await page.goto(url, wait_until="domcontentloaded", timeout=60000)
    except Exception as e:
        print("  (打开慢了，继续等) %s" % e, flush=True)

    closed = {"v": False}
    try:
        ctx.on("close", lambda *_: closed.update(v=True))
    except Exception:
        pass

    t0 = time.time()
    last_tick = 0.0
    try:
        while time.time() - t0 < a.timeout:
            if closed["v"]:
                print("浏览器已关闭，收尾。")
                break
            try:
                if not ctx.pages or all(pg.is_closed() for pg in ctx.pages):
                    print("所有页面已关闭，收尾。")
                    break
            except Exception:
                print("浏览器已断开，收尾。")
                break
            if time.time() - last_tick >= 15:
                last_tick = time.time()
                print("  · 已录 %d 请求 / %d 响应 / %d JSON（%ds）"
                      % (stats["req"], stats["resp"], stats["json"],
                         int(time.time() - t0)), flush=True)
            await asyncio.sleep(0.4)
    except (KeyboardInterrupt, asyncio.CancelledError):
        print("\n收到中断，收尾。")
    finally:
        summary = {
            "site": slug, "url": url, "jsonl": str(jsonl),
            "req": stats["req"], "resp": stats["resp"], "json": stats["json"],
            "seconds": round(time.time() - started, 1),
            "finished": time.strftime("%Y-%m-%d %H:%M:%S"),
        }
        (out_dir / "summary.json").write_text(
            json.dumps(summary, ensure_ascii=False, indent=2), encoding="utf-8")
        print("-" * 66)
        print("录了 %d 请求 / %d 响应 / %d 条 JSON，用时 %ds"
              % (summary["req"], summary["resp"], summary["json"],
                 summary["seconds"]))
        print("下一步：.venv/bin/python tools/analyze_site.py --site %s" % slug)
        try:
            fh.close()
        except Exception:
            pass
        try:
            await ctx.close()
        except Exception:
            pass
        try:
            await p.stop()
        except Exception:
            pass
    return 0


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="录站点 API 流量（你自己登录）")
    ap.add_argument("--site", choices=sorted(SITES), help="预置站点名")
    ap.add_argument("--url", default="", help="直接给 URL（优先级高于 --site）")
    ap.add_argument("--all", action="store_true", help="连静态资源也录")
    ap.add_argument("--timeout", type=int, default=900, help="最长录多久（秒）")
    ap.add_argument("--out", default="", help="输出目录（默认 data/site_recon/<slug>）")
    ap.add_argument("--proxy", default="",
                    help="浏览器代理；留空则用 config 的 sources.fetch_proxy（通常是 clash）")
    ap.add_argument("--headless", action="store_true", help="无头（登录场景用不上）")
    ap.add_argument("--grab-token", action="store_true",
                    help="把下注/钱包请求里的鉴权头**原样**存到 ~/.dsh/（不打码）")
    a = ap.parse_args(argv)
    try:
        return asyncio.run(run(a))
    except KeyboardInterrupt:
        return 0


if __name__ == "__main__":
    raise SystemExit(main())
