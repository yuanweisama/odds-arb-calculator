#!/usr/bin/env python3
"""捕获真实下单流量（你自己在浏览器里操作）并落盘，供事后分析。

    # 起一个带持久 profile 的浏览器，你登录、手动下注，它负责录
    python tools/capture_bets.py
    python tools/capture_bets.py --url https://doowhite-usa.com/
    python tools/capture_bets.py --out data/bet_records/manual.jsonl

为什么不用 netlog
-----------------
netlog 只记**请求头和元数据**，不含请求体/响应体。抓 token 够用（token 在
头里），但要分析下单返回的 JSON 就必须拿到 body。所以这里用 Playwright 的
request/response 事件，它能看到完整 body。

有什么边界
----------
- **程序不代你下注**：浏览器是普通浏览器，下注由你自己点
- 只录 `/single-bet/`、`/bet-range/`、`/wallet/` 这几类请求
- token/密码落盘前打码
- 持久 profile 存在 `data/bet_records/profile/`，登录一次后续复用
"""

from __future__ import annotations

import argparse
import json
import sys
import threading
import time
from pathlib import Path
from queue import Empty, Queue

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "src"))

try:
    from playwright.sync_api import sync_playwright
except ImportError:
    print("需要 playwright：")
    print("  .venv/bin/pip install playwright")
    print("  PLAYWRIGHT_BROWSERS_PATH=$PWD/.cache/ms-playwright playwright install chromium")
    raise SystemExit(2)

from oddsarb.betting.recorder import SECRET_HEADERS, _mask  # noqa: E402

INTERESTING = ("single-bet", "bet-range", "wallet", "combo-bet", "prebooking")

DEFAULT_OUT = "data/bet_records/manual.jsonl"
DEFAULT_PROFILE = "data/bet_records/profile"


def _clean(headers: dict) -> dict:
    out = {}
    for k, v in (headers or {}).items():
        out[k] = _mask(str(v)) if k.lower() in SECRET_HEADERS else str(v)
    return out


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="捕获真实下单流量（手动操作）")
    ap.add_argument("--url", default="https://doowhite-usa.com/")
    ap.add_argument("--out", default=DEFAULT_OUT)
    ap.add_argument("--profile", default=DEFAULT_PROFILE,
                    help="持久 profile 目录（登录态留在这里）")
    ap.add_argument("--headless", action="store_true", help="无头（登录基本没法用）")
    ap.add_argument("--proxy", default=None, help="浏览器代理，如 http://127.0.0.1:7890")
    a = ap.parse_args(argv)

    out = Path(a.out)
    if not out.is_absolute():
        out = ROOT / out
    out.parent.mkdir(parents=True, exist_ok=True)
    profile = Path(a.profile)
    if not profile.is_absolute():
        profile = ROOT / profile

    queue: Queue = Queue()
    written = [0]

    def writer():
        while True:
            try:
                item = queue.get(timeout=1.0)
            except Empty:
                continue
            if item is None:
                return
            with out.open("a", encoding="utf-8") as f:
                f.write(json.dumps(item, ensure_ascii=False, default=str) + "\n")
            written[0] += 1
            kind = "✓" if item.get("status") == 200 else "✗"
            print("%s [%s] %s %s → %s  %s" % (
                kind, item["time"], item["method"], item["path"],
                item["status"], (item.get("parsed_msg") or "")[:80]))
            sys.stdout.flush()

    tw = threading.Thread(target=writer, daemon=True)
    tw.start()

    print("录制到: %s" % out)
    print("-" * 62)
    print("浏览器里：登录 → 进电竞页 → 你自己下注。")
    print("我只录 %s" % ", ".join(INTERESTING))
    print("按 Ctrl+C 结束。")
    print("-" * 62)

    pending: dict[int, dict] = {}

    with sync_playwright() as p:
        ctx = p.chromium.launch_persistent_context(
            user_data_dir=str(profile),
            headless=bool(a.headless),
            proxy={"server": a.proxy} if a.proxy else None,
            args=["--no-sandbox"],
            viewport={"width": 1440, "height": 900},
        )

        def on_request(req):
            url = req.url
            if not any(k in url for k in INTERESTING):
                return
            pending[id(req)] = {
                "ts": time.time(),
                "time": time.strftime("%H:%M:%S"),
                "method": req.method,
                "url": url,
                "path": url.split("?")[0].split("://")[-1],
                "request_headers": _clean(req.headers),
                "request_body": req.post_data,
            }

        def on_response(resp):
            rec = pending.pop(id(resp.request), None)
            if rec is None:
                return
            try:
                body_text = resp.text()
            except Exception as e:
                body_text = ""
                rec["body_error"] = "%s: %s" % (type(e).__name__, e)
            rec["status"] = resp.status
            rec["response_headers"] = _clean(resp.headers)
            rec["response_text"] = body_text[:8000]
            rec["latency_ms"] = round((time.time() - rec["ts"]) * 1000, 1)
            # 粗解析：拿最常见的几个键
            try:
                j = json.loads(body_text)
                rec["response_body"] = j
                rec["is_json"] = True
                for k in ("message", "detail", "error", "errors"):
                    if isinstance(j, dict) and j.get(k):
                        v = j[k]
                        rec["parsed_msg"] = v if isinstance(v, str) else json.dumps(
                            v, ensure_ascii=False)[:200]
                        break
                rec["parsed_ok"] = resp.status in (200, 201) and (
                    "id" in j if isinstance(j, dict) else False)
            except Exception:
                rec["response_body"] = None
                rec["is_json"] = False
            queue.put(rec)

        def on_failed(req):
            rec = pending.pop(id(req), None)
            if rec is None:
                return
            rec["status"] = 0
            rec["error"] = str(req.failure) if hasattr(req, "failure") else "failed"
            queue.put(rec)

        ctx.on("request", on_request)
        ctx.on("response", on_response)
        ctx.on("requestfailed", on_failed)

        page = ctx.pages[0] if ctx.pages else ctx.new_page()
        try:
            page.goto(a.url, wait_until="domcontentloaded", timeout=60000)
        except Exception as e:
            print("打开页面失败：%s: %s" % (type(e).__name__, e))
            print("（可能被 Cloudflare 拦，或需要代理 —— 试试 --proxy）")

        try:
            while True:
                time.sleep(0.5)
        except KeyboardInterrupt:
            print()
            print("-" * 62)
            print("录制结束，共 %d 条：%s" % (written[0], out))
            queue.put(None)
            tw.join(timeout=3)
            try:
                ctx.close()
            except Exception:
                pass
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
