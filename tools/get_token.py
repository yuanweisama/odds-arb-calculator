#!/usr/bin/env python3
"""抓 doowhite 的 auth_token（Chromium netlog 方案，Linux / Windows 通用）。

原理与参考包的 `GetToken.exe` 一致：
    用临时 profile 起 Chromium/Chrome/Edge，带
      --log-net-log=<tmp>.json --net-log-capture-mode=IncludeSensitive
    打开官网，等你在窗口里登录 + 进电竞页，然后轮询 netlog 文件，
    从请求头里正则抠出 `Authorization: Token <hex>`。

用法
----
    # 有 playwright 的 chromium（推荐，一条命令装好，不用 sudo）
    pip install playwright
    PLAYWRIGHT_BROWSERS_PATH=$PWD/.cache/ms-playwright playwright install chromium

    python tools/get_token.py                 # 弹浏览器，登录，自动写入 ~/.dsh/doowhite_token
    python tools/get_token.py --proxy-server http://127.0.0.1:7890   # 官网要代理时
    python tools/get_token.py --timeout 600   # 多给点时间
    python tools/get_token.py --netlog-file old.json   # 离线：只解析已有 netlog（不起浏览器）
    python tools/get_token.py --dump-api               # 顺便打印 API 端点（找 public-token 用）

安全
----
- 不打印完整 token（只打印长度 + 前后几位）
- netlog 里是**未脱敏**的请求头，抓完默认删除；用 --keep-netlog 才保留
- 临时 profile 默认删除；--keep-profile 才保留（下次可复用登录态）
"""

from __future__ import annotations

import argparse
import os
import re
import shutil
import subprocess
import tempfile
import time
from pathlib import Path

# ---------------------------------------------------------------- 正则（与参考实现一致）

TOKEN_RE = re.compile(r"[Aa]uthorization: Token ([0-9a-fA-F]{60,})")
URL_RE = re.compile(r'"url":"(https?://[^/"]+)/')
HEADERS_BLOCK_RE = re.compile(r'"headers":\[(.*?)\]', re.S)
AUTHORITY_RE = re.compile(r":authority: (api\.[a-z0-9.\-]+)")
ANY_TOKEN_RE = re.compile(r"Token ([0-9a-fA-F]{120,})")
API_HOST_RE = re.compile(r"(api\.(?:tf-api-[a-z0-9]+|yvqi4n)\.com)")

DEFAULT_URL = "https://doowhite-usa.com/"
DEFAULT_OUT = "~/.dsh/doowhite_token"

# 常见安装位置（Linux + Windows），find_browser 会逐个试
_CANDIDATES = [
    # Linux
    "/usr/bin/google-chrome",
    "/usr/bin/google-chrome-stable",
    "/usr/bin/chromium",
    "/usr/bin/chromium-browser",
    "/usr/bin/microsoft-edge",
    "/snap/bin/chromium",
    # Windows
    r"C:\Program Files\Google\Chrome\Application\chrome.exe",
    r"C:\Program Files (x86)\Google\Chrome\Application\chrome.exe",
    r"C:\Program Files\Microsoft\Edge\Application\msedge.exe",
]


# ---------------------------------------------------------------- 解析


def extract(text: str) -> tuple[str, str]:
    """从 netlog 文本里取 (token, api_host)。取不到 token 返回 ("", "")。

    netlog 的结构大致是：

        "request_headers":{"headers":["Authorization: Token <hex>", ...],
                           "line":"GET /api/game-client/v8/... "},
        "url":"https://api.yvqi4n.com/api/game-client/v8/..."

    所以按 token 出现的位置往后看一小段，能同时拿到「这条请求是不是
    game-client」和「哪个域名」。优先返回 game-client 那条。
    """
    best: tuple[str, str] | None = None
    for m in TOKEN_RE.finditer(text):
        window = text[m.end():m.end() + 1200]
        # 只看当前这条事件：遇到下一个 "headers":[ 就截断，避免把后面事件的
        # game-client 误算到当前 token 头上
        cut = window.find('"headers":[')
        if cut != -1:
            window = window[:cut]
        host = ""
        u = URL_RE.search(window)
        if u:
            host = u.group(1)
        else:
            a = AUTHORITY_RE.search(window) or API_HOST_RE.search(window)
            if a:
                host = a.group(1)
        if "game-client" in window:
            return m.group(1), host
        if best is None:
            best = (m.group(1), host)
    if best:
        return best

    m = ANY_TOKEN_RE.search(text)
    if m:
        h = API_HOST_RE.search(text)
        return m.group(1), (h.group(1) if h else "")
    return "", ""


class _Tail:
    """增量读文件：只读新追加的部分，保留一点尾巴防止正则跨块。

    浏览几分钟 netlog 可能有几百 MB，不能每次整体 read()。
    """

    def __init__(self, path: Path, overlap: int = 4096) -> None:
        self.path = path
        self.offset = 0
        self.pending = ""
        self.overlap = overlap

    def read_new(self) -> str:
        try:
            size = self.path.stat().st_size
        except OSError:
            return ""
        if size <= self.offset:
            return ""
        with self.path.open("rb") as f:
            f.seek(self.offset)
            chunk = f.read().decode("utf-8", errors="ignore")
            self.offset = f.tell()
        text = self.pending + chunk
        self.pending = text[-self.overlap:]
        return text


# ---------------------------------------------------------------- 浏览器


def _playwright_chromium(root: str | None) -> str | None:
    """在 playwright 的浏览器目录里找 chromium 可执行文件。"""
    if not root:
        return None
    for pat in ("*/chrome-linux64/chrome", "*/chrome-linux/chrome",
                "*/chrome-win/chrome.exe"):
        hits = sorted(Path(root).glob(pat))
        if hits:
            return str(hits[-1])
    return None


def find_browser(explicit: str | None = None) -> str | None:
    """找 Chromium 系浏览器：显式指定 > ODDSARB_CHROME > playwright > 常见路径。"""
    if explicit:
        return explicit if Path(explicit).exists() else None
    env = os.environ.get("ODDSARB_CHROME")
    if env and Path(env).exists():
        return env

    # playwright 下载的 chromium：
    #   显式 PLAYWRIGHT_BROWSERS_PATH > 默认 ~/.cache/ms-playwright >
    #   项目上层的 .cache/ms-playwright（本仓库把缓存放在工作区里）
    roots = [os.environ.get("PLAYWRIGHT_BROWSERS_PATH"),
             str(Path.home() / ".cache" / "ms-playwright")]
    here = Path(__file__).resolve()
    for up in list(here.parents)[:4]:
        roots.append(str(up / ".cache" / "ms-playwright"))
    for root in roots:
        hit = _playwright_chromium(root)
        if hit:
            return hit

    # 装了 playwright 的话，让它自己报路径
    try:
        from playwright.sync_api import sync_playwright

        with sync_playwright() as p:
            path = p.chromium.executable_path
        if path and Path(path).exists():
            return path
    except Exception:
        pass

    for c in _CANDIDATES:
        if Path(c).exists():
            return c
    return None


def launch(browser: str, netlog: Path, profile: Path, url: str,
           proxy: str | None, extra: list[str]) -> subprocess.Popen:
    args = [
        browser,
        f"--user-data-dir={profile}",
        f"--log-net-log={netlog}",
        "--net-log-capture-mode=IncludeSensitive",
        "--no-first-run",
        "--no-default-browser-check",
        "--disable-features=Translate",
    ]
    if proxy:
        args.append(f"--proxy-server={proxy}")
    args += extra
    args.append(url)
    return subprocess.Popen(args, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)


API_URL_RE = re.compile(r'"url":"(wss?://[^"]*|https?://(?:api|ws|gc)[^"]*)"')

# 行情接口除 Authorization 外还要两个头，其中一个 public-token 是主站下发的
PUBLIC_TOKEN_RE = re.compile(r"[Pp]ublic-[Tt]oken: ([A-Za-z0-9._\-]{8,})")
TF_AUTH_RE = re.compile(r"TF-Authorization: ([0-9a-fA-F]{64,})")


def dump_api_endpoints(text: str, limit: int = 40) -> list[str]:
    """从 netlog 里提取 API 端点（去重、去掉 query 里的敏感值），用于排查域名/路径。

    只保留 scheme+host+path，query 只留前 40 字符（可能是 auth_token，会打码）。
    """
    seen: list[str] = []
    for url in API_URL_RE.findall(text):
        base, _, query = url.partition("?")
        shown = base
        if query:
            shown += "?" + query[:40] + ("…" if len(query) > 40 else "")
        if "auth_token=" in query:
            shown = shown.split("auth_token=")[0] + "auth_token=<hidden>"
        if shown not in seen:
            seen.append(shown)
        if len(seen) >= limit:
            break
    return seen


def extract_public_token(text: str) -> str:
    """从 netlog 里抠 `public-token` 头（行情接口必需的第二个头）。

    取不到返回空串 —— 它只在页面启动时下发，没进过电竞页就抓不到。
    """
    hits = PUBLIC_TOKEN_RE.findall(text)
    if not hits:
        return ""
    # 出现次数最多的那个最可能是正式的（有些请求会带空值）
    return max(set(hits), key=hits.count)


def _mask(token: str) -> str:
    if len(token) <= 12:
        return "*" * len(token)
    return "%s…%s（%d 字符）" % (token[:8], token[-4:], len(token))


def _write_public_token(value: str) -> Path | None:
    """public-token 不是密钥，但也没必要进仓库，和 token 放一起。"""
    if not value:
        return None
    p = Path(DEFAULT_OUT).expanduser().with_name("doowhite_public_token")
    _write_secret(p, value)
    return p


def _write_secret(path: Path, value: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    try:
        path.parent.chmod(0o700)
    except OSError:
        pass
    path.write_text(value + "\n", encoding="utf-8")
    try:
        path.chmod(0o600)
    except OSError:
        pass


# ---------------------------------------------------------------- 主流程


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="抓 doowhite auth_token（netlog 方案）")
    ap.add_argument("--out", default=DEFAULT_OUT, help="写入文件（默认 ~/.dsh/doowhite_token）")
    ap.add_argument("--url", default=DEFAULT_URL, help="登录入口（默认官网）")
    ap.add_argument("--timeout", type=int, default=300, help="最多等多少秒（默认 300）")
    ap.add_argument("--chrome", default=None, help="指定 Chromium/Chrome/Edge 可执行文件")
    ap.add_argument("--proxy-server", default=None, help="给浏览器挂代理，如 http://127.0.0.1:7890")
    ap.add_argument("--netlog-file", default=None, help="离线模式：只解析已有的 netlog")
    ap.add_argument("--keep-netlog", action="store_true", help="抓完保留 netlog（含敏感头）")
    ap.add_argument("--keep-profile", action="store_true", help="保留临时浏览器 profile")
    ap.add_argument("--dump-api", action="store_true",
                    help="抓完后列出 netlog 里出现的 API 端点（域名+路径，不含 token）")
    ap.add_argument("--no-write", action="store_true", help="只打印，不写文件")
    ap.add_argument("--no-launch", action="store_true", help="只准备，不启动浏览器（调试）")
    a = ap.parse_args(argv)

    # ---- 离线解析
    if a.netlog_file:
        p = Path(a.netlog_file)
        if not p.is_file():
            print("netlog 文件不存在: %s" % p)
            return 2
        raw = p.read_text(encoding="utf-8", errors="ignore")
        if a.dump_api:
            print("netlog 里出现的 API 端点：")
            for line in dump_api_endpoints(raw):
                print("  " + line)
            print()
        token, host = extract(raw)
        public_token = extract_public_token(raw)
        if not token:
            print("没解析到 token（文件里没有 Authorization: Token …）")
            return 1
        return _finish(token, host, a, public_token)

    browser = find_browser(a.chrome)
    if not browser:
        print("没找到 Chromium/Chrome/Edge。三种办法：")
        print("  1. 装 playwright 的 chromium（不用 sudo）:")
        print("     pip install playwright")
        print("     PLAYWRIGHT_BROWSERS_PATH=$PWD/.cache/ms-playwright playwright install chromium")
        print("  2. 用系统的 chrome/chromium，然后 --chrome /path/to/chrome")
        print("  3. 手动 F12 抄 token，写进 %s" % Path(DEFAULT_OUT).expanduser())
        return 2

    tmp_root = Path(tempfile.mkdtemp(prefix="dw_harvest_"))
    profile = tmp_root / "profile"
    netlog = tmp_root / "netlog.json"
    print("浏览器: %s" % browser)
    print("临时目录: %s" % tmp_root)
    print("入口: %s" % a.url)
    if a.proxy_server:
        print("代理: %s" % a.proxy_server)
    print("-" * 60)
    print("在弹出的窗口里：登录你的 doowhite 号 → 点进 电竞/อีสปอร์ต 页面")
    print("最多等 %d 秒…" % a.timeout)

    if a.no_launch:
        print("--no-launch: 不启动浏览器")
        shutil.rmtree(tmp_root, ignore_errors=True)
        return 0

    proc = launch(browser, netlog, profile, a.url, a.proxy_server, [])
    tail = _Tail(netlog)
    token = host = ""
    try:
        t0 = time.time()
        last_note = 0.0
        while time.time() - t0 < a.timeout:
            if proc.poll() is not None:
                print("浏览器已退出（没等到 token）")
                break
            token, host = extract(tail.read_new())
            if token:
                break
            now = time.time()
            if now - last_note >= 15:
                last_note = now
                size = netlog.stat().st_size if netlog.exists() else 0
                print("  …已等 %ds，netlog %d KB" % (int(now - t0), size // 1024))
            time.sleep(2)
    finally:
        try:
            proc.terminate()
            proc.wait(timeout=5)
        except Exception:
            try:
                proc.kill()
            except Exception:
                pass

    if not token:
        print("没抓到（确认已登录自己的号并进了电竞页），可加大 --timeout 重试")
        if not a.keep_profile:
            shutil.rmtree(tmp_root, ignore_errors=True)
        else:
            print("profile 保留在: %s" % profile)
        return 1

    netlog_text = netlog.read_text(encoding="utf-8", errors="ignore") if netlog.exists() else ""
    public_token = extract_public_token(netlog_text) if netlog_text else ""
    rc = _finish(token, host, a, public_token)

    if a.dump_api and netlog_text:
        print("\nnetlog 里出现的 API 端点：")
        for line in dump_api_endpoints(netlog_text):
            print("  " + line)

    if not a.keep_netlog:
        netlog.unlink(missing_ok=True)
    if not a.keep_profile:
        shutil.rmtree(tmp_root, ignore_errors=True)
    else:
        print("profile 保留在: %s" % profile)
    return rc


def _finish(token: str, host: str, a, public_token: str = "") -> int:
    print("-" * 60)
    print("✓ 抓到 token: %s" % _mask(token))
    if host:
        print("  接口域名: %s" % host)
    if public_token:
        print("✓ 抓到 public-token: %s" % _mask(public_token))
    else:
        print("  未抓到 public-token（行情接口还需要它；登录后一定要进电竞页）")
    if a.no_write:
        print("--no-write: 未写文件")
        return 0
    out = Path(a.out).expanduser()
    _write_secret(out, token)
    print("  已写入: %s（权限 600）" % out)

    pt_path = _write_public_token(public_token)
    if pt_path:
        print("  已写入: %s（权限 600）" % pt_path)

    print("  下一步: 把 config.yaml 的 sources.mode 改成 live，再跑")
    print("          python tools/check_live.py --only soft")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
