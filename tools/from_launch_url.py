#!/usr/bin/env python3
"""从平博系（tf-api-*）游戏客户端地址里直接提取 token，不用开浏览器。

背景
----
`gc.tf-api-XXXX.com/v8/events` 这个页面本身拿不到任何数据 —— 它是个空 SPA，
没登录态时显示 "FORBIDDEN / You are not authorized to view this page"。
真正的 token 在**投注站跳转过来的 URL 里**：

    https://gc.tf-api-6oad.com/v8/launch?auth=xxx&token=abc123...&game_launch_token=...

SPA 会把 `token` 塞进 vuex 的 `settings.token`，之后所有 API 调用都带
`Authorization: Token <token>`。所以**那个 URL 里的 token 就是接口 token**。

用法
----
    # 1. 直接传 URL（加引号，URL 里有 &）
    python tools/from_launch_url.py 'https://gc.tf-api-6oad.com/v8/launch?auth=..&token=..'

    # 2. 从浏览器 F12 复制，或从剪贴板读
    python tools/from_launch_url.py --clipboard

    # 3. 只测试不写盘
    python tools/from_launch_url.py '<url>' --no-write

它会：
  1. 从 URL 抠出 token / auth / game_launch_token
  2. 推出后端域名（gc.tf-api-6oad.com → api-v4.tf-api-6oad.com）
  3. 用它打一次 events 接口，报告能不能用
  4. 能用的写进 ~/.dsh/doowhite_token，并打印要改的 config 项
"""

from __future__ import annotations

import argparse
import json
import re
import sys
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from oddsarb.sources.doowhite import tf_auth          # noqa: E402

TOKEN_FILE = Path.home() / ".dsh" / "doowhite_token"

# 这些参数名里可能装着 token（不同白标叫法不一样）
TOKEN_KEYS = ("token", "game_launch_token", "auth", "access_token", "jwt")


def extract_from_url(url: str) -> dict:
    """从地址里抠参数。"""
    q = parse_qs(urlsplit(url).query)
    out: dict[str, str] = {"url": url}
    for k in TOKEN_KEYS:
        v = (q.get(k) or [""])[0]
        if v:
            out[k] = v
    # 主机名
    host = urlsplit(url).hostname or ""
    out["host"] = host
    # gc.tf-api-6oad.com → tf-api-6oad.com → api-v4.tf-api-6oad.com
    m = re.match(r"^(?:gc|api|api-v4|ws|api-m)\.(.+)$", host)
    out["base"] = m.group(1) if m else host
    return out


def candidate_token(info: dict) -> str:
    """挑一个最像 token 的（最长的那个）。"""
    vals = [(k, info[k]) for k in TOKEN_KEYS if info.get(k)]
    if not vals:
        return ""
    vals.sort(key=lambda kv: -len(kv[1]))
    return vals[0][1]


def probe(base: str, token: str) -> tuple[bool, str]:
    """用 token 打一次 events 接口，返回 (能不能用, 说明)。"""
    import httpx

    headers = {
        "Authorization": "Token " + token,
        "TF-Authorization": tf_auth(token),
        "Origin": "https://gc." + base,
        "Accept": "application/json",
    }
    urls = [
        "https://api." + base + "/api/game-client/v8/events/",
        "https://api-v4." + base + "/api/v8/events/",
    ]
    last = ""
    with httpx.Client(trust_env=False, timeout=15) as c:
        for u in urls:
            try:
                r = c.get(u, params={"lang": "en", "page": 1, "page_size": 3},
                          headers=headers)
            except Exception as e:
                last = "%s: %s: %s" % (u, type(e).__name__, e)
                continue
            if r.status_code == 200:
                try:
                    n = len(r.json().get("results") or [])
                except Exception:
                    n = 0
                return True, "%s → 200（%d 条）" % (u, n)
            snippet = (r.text or "")[:80].replace("\n", " ")
            last = "%s → HTTP %d %s" % (u, r.status_code, snippet)
            if r.status_code == 401:
                return False, last + "（token 不对或已过期）"
            if r.status_code == 403:
                continue          # 这个域被封，换下一个
    return False, last or "两个域名都试过，都不通"


def main() -> int:
    ap = argparse.ArgumentParser(description="从游戏客户端地址里取 token")
    ap.add_argument("url", nargs="?", help="gc.tf-api-xxxx.com/v8/launch?... 完整地址")
    ap.add_argument("--clipboard", action="store_true", help="从剪贴板读")
    ap.add_argument("--no-write", action="store_true", help="只测试，不写盘")
    a = ap.parse_args()

    url = (a.url or "").strip()
    if a.clipboard or not url:
        try:
            import subprocess
            for cmd in (["wl-paste", "-n"], ["xclip", "-o", "-selection", "clipboard"],
                        ["xsel", "-b"]):
                try:
                    out = subprocess.run(cmd, capture_output=True, text=True,
                                         timeout=3).stdout.strip()
                    if out.startswith("http"):
                        url = out
                        break
                except Exception:
                    continue
        except Exception:
            pass
    if not url:
        print("没拿到地址。把浏览器地址栏那串完整 URL 作为参数传进来：", file=sys.stderr)
        print("  python tools/from_launch_url.py 'https://gc.tf-api-6oad.com/v8/launch?...'",
              file=sys.stderr)
        return 2

    info = extract_from_url(url)
    print("地址解析：")
    print("  主机   :", info["host"] or "(无)")
    print("  后端域 :", info["base"] or "(无)")
    for k in TOKEN_KEYS:
        if info.get(k):
            v = info[k]
            print("  %-18s %d 字符  %s…%s" % (k, len(v), v[:8], v[-4:]))

    tok = candidate_token(info)
    if not tok:
        print("\n地址里没有 token 参数。可能复制的是 /v8/events 而不是 /v8/launch。", file=sys.stderr)
        print("请在投注站里点「进入游戏」，然后复制跳转后地址栏里的那一串。",
              file=sys.stderr)
        return 2

    ok, msg = probe(info["base"], tok)
    print("\n测试结果：", "✓ 可用" if ok else "✗ 不可用")
    print("  ", msg)

    if not ok:
        return 1

    if a.no_write:
        print("\n(--no-write，没写盘)")
        return 0

    TOKEN_FILE.parent.mkdir(parents=True, exist_ok=True)
    tmp = TOKEN_FILE.with_suffix(".tmp")
    tmp.write_text(tok, encoding="utf-8")
    tmp.chmod(0o600)
    tmp.replace(TOKEN_FILE)
    print("\n已写入:", TOKEN_FILE)
    print("\nconfig.yaml 里改成：")
    print("  sources:")
    print("    books:")
    print("      soft:")
    print("        api_v4_url: https://api-v4.%s" % info["base"])
    print("        origin: https://gc.%s" % info["base"])
    print("\n改完 kill 一下服务，窗口里会自动重启：")
    print("  kill $(ss -ltnp | grep ':8800' | grep -oE 'pid=[0-9]+' | cut -d= -f2)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
