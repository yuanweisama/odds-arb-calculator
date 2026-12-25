#!/usr/bin/env python3
"""刷新 golden456.fun（7pix 白标 → doowhite 后端 rr3h）的行情 token。

    .venv/bin/python tools/golden456_token.py              # 刷新并写盘
    .venv/bin/python tools/golden456_token.py --no-write   # 只测不写
    .venv/bin/python tools/golden456_token.py --json

原理（2026-12-11 实测跑通）
--------------------------
golden456 的电竞是 doowhite 白标，赛事接口就是标准三头：

    GET https://api-v4.tf-api-rr3h.com/api/v8/events
        Authorization:    Token <260 字符>
        TF-Authorization: <HMAC 签名>
        public-token:     <32 字符>

取 token 只要一步（**不需要重新登录**，只要 partner 侧的登录态还在）：

    POST https://api.tf-api-rr3h.com/api/game-client/v8/game-launch/
      {"token": <public-token>, "partner_member_token": <partner JWT>,
       "device_id": ..., "device_fp": ...}
    → {"token": "<260 字符行情 token>", ...}

`partner_member_token` 和 `public-token` 都从浏览器 profile 的 localStorage /
录制到的 launch URL 里来，脚本会自动找；找不到就提示你去 `probe_site.py`
再点一次电竞入口。

产物
----
    ~/.dsh/golden456_token          260 字符，一行
    ~/.dsh/golden456_public_token   32 字符
（都不进仓库、不打印全文，只报长度和前后几位）
"""

from __future__ import annotations

import argparse
import glob
import json
import os
import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "src"))

import httpx  # noqa: E402

from oddsarb.sources.doowhite import tf_auth  # noqa: E402
from oddsarb.sources.factory import fetch_proxy  # noqa: E402

API_HOST = "https://api.tf-api-rr3h.com"
API_V4 = "https://api-v4.tf-api-rr3h.com"
GC = "https://gc.tf-api-6oad.com"

TOKEN_FILE = Path.home() / ".dsh" / "golden456_token"
PUBLIC_FILE = Path.home() / ".dsh" / "golden456_public_token"

PROFILE_DIR = ROOT / ".tmp" / "browser_profile_golden456"

# golden456 的 public-token（就是 launch.html 的 auth 参数）。
# 它由主站从页面下发、在浏览器地址栏可见，不是账号密钥；换品牌/换号会变，
# 所以优先从录制里读，读不到才用这个已知值。
KNOWN_PUBLIC_TOKEN = "e7fb19e6f6a54f038014cf56ab1f1131"

# 从仓库里找最近一次录制到的 launch URL（里面有 public-token 和 partner_member_token）
RECON_GLOB = str(ROOT / "data" / "site_recon" / "*" / "traffic.jsonl")


def mask(v: str, keep: int = 8) -> str:
    if not v:
        return ""
    return (v[:keep] + "…" + v[-4:]) if len(v) > keep + 4 else "*" * len(v)


def find_in_profile(pattern: str) -> list[str]:
    """在浏览器 profile 的 localStorage leveldb 里按正则捞字符串。"""
    hits: list[str] = []
    if not PROFILE_DIR.exists():
        return hits
    for f in glob.glob(str(PROFILE_DIR / "Default" / "Local Storage" / "leveldb" / "*")):
        try:
            data = Path(f).read_bytes()
        except OSError:
            continue
        txt = data.decode("utf-8", "ignore")
        hits.extend(m.group(0) for m in re.finditer(pattern, txt))
    return hits


def public_token_from_recon() -> str:
    """从录制文件里的 launch URL 抠 public-token（32 位 hex）。"""
    for f in sorted(glob.glob(RECON_GLOB)):
        try:
            for ln in Path(f).read_text(encoding="utf-8", errors="replace").splitlines():
                if "launch.html" not in ln:
                    continue
                m = re.search(r"[?&]auth=([0-9a-f]{16,64})", ln)
                if m:
                    return m.group(1)
        except OSError:
            continue
    return ""


def partner_token_from_profile() -> str:
    """partner JWT（sub = 我们的 golden456 账号）。

    leveldb 里的值会被分片压缩，直接扫文件经常只捞到半截（实测就是这样：
    只找到 56 字符的前缀）。所以主路径是**开一次无头浏览器读 localStorage**，
    扫文件只当兜底。
    """
    # 主路径：无头 Chromium 读 localStorage.token
    try:
        import asyncio

        async def _grab() -> str:
            from playwright.async_api import async_playwright
            from oddsarb.betting.harvest import find_browser

            async with async_playwright() as p:
                kw = {"user_data_dir": str(PROFILE_DIR), "headless": True,
                      "args": ["--no-sandbox"], "locale": "th-TH"}
                exe = find_browser()
                if exe:
                    kw["executable_path"] = exe
                ctx = await p.chromium.launch_persistent_context(**kw)
                try:
                    page = ctx.pages[0] if ctx.pages else await ctx.new_page()
                    await page.goto("https://golden456.fun/",
                                    wait_until="domcontentloaded", timeout=60000)
                    # headless 下恢复登录态要几秒，最多等 20 秒
                    for _ in range(20):
                        await page.wait_for_timeout(1000)
                        t = await page.evaluate(
                            "() => localStorage.getItem('token') || ''")
                        if t and t.count(".") == 2:
                            return t
                    return ""
                finally:
                    try:
                        await ctx.close()
                    except Exception:
                        pass

        jwt = asyncio.run(_grab())
        if jwt:
            return jwt
    except Exception:
        pass

    # 兜底：扫 leveldb（可能只有前缀，能用就用）
    for cand in find_in_profile(
            r"eyJhbGciOiJIUzI1NiIsInR5cCI6IkpXVCJ9\.[A-Za-z0-9_.-]{60,}"):
        if cand.count(".") == 2:
            return cand
    return ""


def _proxy() -> str | None:
    """抓取侧出口（clash）。拿不到就直连。"""
    try:
        from oddsarb.config import load_config
        cfg, _ = load_config()
        return fetch_proxy(cfg) or None
    except Exception:
        return None


def get_token(public_token: str, partner_token: str,
              timeout: float = 20) -> tuple[str, dict]:
    """打 game-launch 换行情 token。返回 (token, 原始响应)。"""
    body = {
        "token": public_token,
        "partner_member_token": partner_token,
        "device_id": "54bf7258-cb41-4489-a9df-c89c3b40ebfa",
        "device_fp": "619a82b3f4217fced393ed3a53f55f6d2e478a869483670f827a32297efa2ff1",
    }
    with httpx.Client(timeout=timeout, trust_env=False, follow_redirects=True,
                      proxy=_proxy()) as c:
        r = c.post(API_HOST + "/api/game-client/v8/game-launch/", json=body,
                   headers={"Content-Type": "application/json",
                            "Origin": GC, "Referer": GC + "/",
                            "Accept": "application/json",
                            "User-Agent": "Mozilla/5.0"})
    try:
        data = r.json()
    except ValueError:
        data = {"_text": r.text[:300], "_status": r.status_code}
    return str(data.get("token") or ""), data


def verify(token: str, public_token: str, timeout: float = 20) -> tuple[bool, str]:
    """用 token 打一次 events，确认真的能用。"""
    headers = {
        "Authorization": "Token " + token,
        "TF-Authorization": tf_auth(token),
        "public-token": public_token,
        "Origin": GC, "Referer": GC + "/", "Accept": "application/json",
        "User-Agent": "Mozilla/5.0",
    }
    try:
        with httpx.Client(base_url=API_V4, timeout=timeout, trust_env=False,
                          headers=headers, proxy=_proxy()) as c:
            r = c.get("/api/v8/events",
                      params={"lang": "en", "timezone": "Asia/Bangkok",
                              "page": 1, "page_size": 60})
        if r.status_code != 200:
            return False, "HTTP %d: %s" % (r.status_code, r.text[:120])
        j = r.json()
        return True, "%d 场赛事" % len(j.get("results") or [])
    except Exception as e:
        return False, "%s: %s" % (type(e).__name__, e)


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="刷新 golden456 行情 token")
    ap.add_argument("--public-token", default="", help="手动指定 public-token")
    ap.add_argument("--partner-token", default="", help="手动指定 partner JWT")
    ap.add_argument("--no-write", action="store_true", help="只测不写盘")
    ap.add_argument("--json", action="store_true")
    a = ap.parse_args(argv)

    pub = (a.public_token or public_token_from_recon()
           or KNOWN_PUBLIC_TOKEN).strip()
    partner = (a.partner_token or partner_token_from_profile()).strip()

    print("public-token : %s" % (mask(pub) if pub else "（没找到）"))
    print("partner JWT  : %s" % (mask(partner) if partner else "（没找到）"))
    if not pub or not partner:
        print()
        print("缺凭证。先跑一次录制，并在浏览器里点开「电竞」入口：")
        print("  .venv/bin/python tools/probe_site.py --site golden456 --timeout 300")
        print("（登录态在 %s，不用重新登录）" % PROFILE_DIR)
        return 2

    token, raw = get_token(pub, partner)
    if not token:
        print("game-launch 没返回 token：%s" % json.dumps(raw, ensure_ascii=False)[:300])
        print("多半是 partner 侧的登录态过期了 —— 用 probe_site.py 重新点一次入口。")
        return 1
    print("拿到的 token : %s（%d 字符）" % (mask(token), len(token)))

    ok, detail = verify(token, pub)
    print("验证 events  : %s %s" % ("✓" if ok else "✗", detail))
    if not ok:
        return 1

    if not a.no_write:
        TOKEN_FILE.parent.mkdir(parents=True, exist_ok=True)
        TOKEN_FILE.write_text(token, encoding="utf-8")
        TOKEN_FILE.chmod(0o600)
        PUBLIC_FILE.write_text(pub, encoding="utf-8")
        PUBLIC_FILE.chmod(0o600)
        print("已写入: %s / %s" % (TOKEN_FILE, PUBLIC_FILE))
        print()
        print("config.yaml 里这一家指向它们（已经配好，不用再改）：")
        print("  sources.books.soft2:")
        print("    token_file: ~/.dsh/golden456_token")
        print("    public_token_file: ~/.dsh/golden456_public_token")
    else:
        print("--no-write: 没有写盘")

    if a.json:
        print(json.dumps({"ok": True, "token_len": len(token),
                          "public_token_len": len(pub), "verify": detail},
                         ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
