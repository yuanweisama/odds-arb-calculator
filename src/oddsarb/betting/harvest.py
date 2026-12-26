"""浏览器抓 token：两种模式，优先 Playwright。

模式 A（默认，Playwright）—— 能自动填表
    起持久 profile 的 Chromium，监听 response/request 事件直接拿
    `Authorization: Token <hex>`，顺便可以**自动填账号密码**。

模式 B（回退，裸 Chromium + netlog）—— 不能填表
    没有 playwright 时用，靠 `--log-net-log` + 扫文件。

边界
----
- **账号密码只在内存里**：不写配置、不落盘、日志里打码
- **不绕人机验证**：Cloudflare Turnstile 必须用户自己过
- token 不打印：只回长度和前后几位
"""

from __future__ import annotations

import logging
import os
import re
import shutil
import subprocess
import tempfile
import threading
import time
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, unquote, urlsplit

from ..sources.ps3838 import DEFAULT_BASE_URL as PS3838_BASE_URL
from ..sources.ps3838 import clean_auth_headers, save_session_cookies

log = logging.getLogger("oddsarb.harvest")

# ---------------------------------------------------------------- 正则（模式 B 用）

TOKEN_RE = re.compile(r"[Aa]uthorization: Token ([0-9a-fA-F]{60,})")
URL_RE = re.compile(r'"url":"(wss?://[^"]*|https?://(?:api|ws|gc)[^"]*)"')
AUTHORITY_RE = re.compile(r":authority: (api\.[a-z0-9.\-]+)")
ANY_TOKEN_RE = re.compile(r"Token ([0-9a-fA-F]{120,})")
API_HOST_RE = re.compile(r"(api\.(?:tf-api-[a-z0-9]+|yvqi4n)\.com)")
PUBLIC_TOKEN_RE = re.compile(r"[Pp]ublic-[Tt]oken: ([A-Za-z0-9._\-]{8,})")

DEFAULT_URL = "https://doowhite-usa.com/"

# 抓 token 用的浏览器 profile（固定路径 = 复用登录态）
PROFILE_DIR = Path(__file__).resolve().parents[3] / ".tmp" / "browser_profile"

# 登录表单的常见选择器（按优先级）
USER_SELECTORS = (
    'input[name="username"]', 'input[name="user"]', 'input[name="login"]',
    'input[name="account"]', 'input[id*="username" i]', 'input[id*="user" i]',
    'input[type="text"]', 'input[type="tel"]', 'input:not([type])',
)
PASS_SELECTORS = (
    'input[name="password"]', 'input[type="password"]',
    'input[id*="pass" i]',
)
SUBMIT_SELECTORS = (
    'button:has-text("เข้าสู่ระบบ")', 'button:has-text("登录")',
    'button:has-text("登入")', 'button:has-text("Login")',
    'button:has-text("Sign in")',
    'button[type="submit"]', 'input[type="submit"]',
)

_CANDIDATES = [
    "/usr/bin/google-chrome",
    "/usr/bin/google-chrome-stable",
    "/usr/bin/chromium",
    "/usr/bin/chromium-browser",
    "/usr/bin/microsoft-edge",
    "/snap/bin/chromium",
    r"C:\Program Files\Google\Chrome\Application\chrome.exe",
    r"C:\Program Files (x86)\Google\Chrome\Application\chrome.exe",
    r"C:\Program Files\Microsoft\Edge\Application\msedge.exe",
]


def extract(text: str) -> tuple[str, str]:
    """从 netlog 文本里取 (token, api_host)。"""
    best: tuple[str, str] | None = None
    for m in TOKEN_RE.finditer(text):
        window = text[m.end():m.end() + 1200]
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


def extract_public_token(text: str) -> str:
    hits = PUBLIC_TOKEN_RE.findall(text)
    if not hits:
        return ""
    return max(set(hits), key=hits.count)


class _Tail:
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


def _playwright_chromium(root: str | None) -> str | None:
    if not root:
        return None
    for pat in ("*/chrome-linux64/chrome", "*/chrome-linux/chrome",
                "*/chrome-win/chrome.exe"):
        hits = sorted(Path(root).glob(pat))
        if hits:
            return str(hits[-1])
    return None


def find_browser(explicit: str | None = None) -> str | None:
    if explicit:
        return explicit if Path(explicit).exists() else None
    env = os.environ.get("ODDSARB_CHROME")
    if env and Path(env).exists():
        return env

    roots = [os.environ.get("PLAYWRIGHT_BROWSERS_PATH"),
             str(Path.home() / ".cache" / "ms-playwright")]
    here = Path(__file__).resolve()
    for up in list(here.parents)[:7]:
        roots.append(str(up / ".cache" / "ms-playwright"))
    for root in roots:
        hit = _playwright_chromium(root)
        if hit:
            return hit

    for c in _CANDIDATES:
        if Path(c).exists():
            return c
    return None


def _mask(v: str) -> str:
    return (v[:6] + "…" + v[-4:]) if len(v) > 12 else "*" * len(v)


def _is_ps3838(url: str) -> bool:
    """抓取目标是不是 PS3838（平博）站点。"""
    try:
        from urllib.parse import urlsplit
        host = (urlsplit(url if "://" in (url or "") else "https://" + (url or ""))
                .hostname or "").lower()
    except Exception:
        host = (url or "").lower()
    return "ps3838" in host


def _playwright_proxy(proxy: str | None) -> dict[str, str] | None:
    """把 ``http://user:pass@host:port`` 拆成 Playwright 需要的字段。

    Playwright 的 ``proxy.server`` 不接受内嵌账号密码；必须把
    username/password 单独传，否则 Chromium 会连不上代理。
    """
    if not proxy:
        return None
    raw = str(proxy).strip()
    if not raw:
        return None
    if "://" not in raw:
        raw = "http://" + raw
    try:
        u = urlsplit(raw)
    except Exception:
        return {"server": str(proxy)}
    if u.username is None and u.password is None:
        return {"server": str(proxy)}
    host = u.hostname or ""
    if not host:
        return {"server": str(proxy)}
    server = "%s://%s" % (u.scheme or "http", host)
    if u.port:
        server += ":%d" % u.port
    out: dict[str, str] = {"server": server}
    if u.username is not None:
        out["username"] = unquote(u.username)
    if u.password is not None:
        out["password"] = unquote(u.password)
    return out


def _launch_url_token(url: str) -> tuple[str, str]:
    """从 /v8/launch 地址里提取足够长的 token（只作兜底）。

    很多白标的 launch 地址带 ``token=...``；短 token（如 TFG-xxx）
    往往只是游戏启动票据，不是 API token，所以只接受 >=60 字符的值。
    """
    try:
        sp = urlsplit(url or "")
    except Exception:
        return "", ""
    if "launch" not in (sp.path or "").lower() and "launch" not in (sp.hostname or "").lower():
        return "", ""
    q = parse_qs(sp.query)
    for key in ("token", "game_launch_token", "access_token", "jwt", "auth"):
        val = (q.get(key) or [""])[0].strip()
        if len(val) >= 60:
            host = sp.hostname or ""
            if host.startswith(("gc.", "api-v4.", "api.", "ws.", "api-m.")):
                host = host.split(".", 1)[1]
            return val, host
    return "", ""


# ---------------------------------------------------------------- 会话


class HarvestSession:
    """一次抓取。同一时刻只允许一个。

    账号密码**只在本对象内存里活到抓取结束**，不写任何文件。
    """

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._running = False
        self._status = "未开始"
        self._token = ""
        self._host = ""
        self._public_token = ""
        self._error = ""
        self._started_at = 0.0
        self._proc: Any = None
        self._cancel = threading.Event()
        self._mode = ""
        self._autofilled = False
        self._ctx: Any = None
        self._account_name = ""
        self._session_saved = False
        self._remote: Any = None
        self._auto = False
        self._thread: threading.Thread | None = None
        # 代次：force_reset / 新任务开始后，旧线程的 _set / finally 不能
        # 覆盖新任务的状态（否则刚取消完点抓取又被旧线程写成 running=False）
        self._gen = 0
        self._tls = threading.local()

    # -------------------------------------------------- 状态

    def state(self) -> dict[str, Any]:
        with self._lock:
            return {
                "running": self._running,
                "status": self._status,
                "mode": self._mode,
                "autofilled": self._autofilled,
                "account": self._account_name,
                "auto": self._auto,
                "session_saved": self._session_saved,
                "has_token": bool(self._token),
                "token_len": len(self._token),
                "token_hint": _mask(self._token) if self._token else "",
                "host": self._host,
                "has_public_token": bool(self._public_token),
                "error": self._error,
                "elapsed": round(time.time() - self._started_at, 1) if self._started_at else 0,
                "remote_view": self._remote_snapshot(),
            }

    def _remote_snapshot(self) -> dict[str, Any]:
        r = self._remote
        if r is None:
            return {"ready": False, "url": "", "error": ""}
        try:
            return r.snapshot()
        except Exception:
            return {"ready": False, "url": "", "error": ""}

    def remote_view_ws_port(self, token: str) -> int:
        """校验 noVNC 的 WebSocket 路径 token，返回本机 websockify 端口。"""
        r = self._remote
        if r is None:
            return 0
        try:
            return int(r.ws_port_for(token) or 0)
        except Exception:
            return 0

    def stop_remote_view(self) -> None:
        r = self._remote
        self._remote = None
        if r is not None:
            try:
                r.stop()
            except Exception:
                log.exception("关闭远程浏览器失败")

    def _set(self, **kw) -> None:
        mygen = getattr(self._tls, "gen", None)
        with self._lock:
            if mygen is not None and mygen != self._gen:
                return
            old_status = self._status
            for k, v in kw.items():
                setattr(self, "_" + k, v)
            status = self._status
            got_token = bool(kw.get("token"))
            host = self._host
            tok_len = len(self._token)
            err = self._error
        if status != old_status:
            if err:
                log.warning("抓取状态: %s（%s）", status, err)
            else:
                log.info("抓取状态: %s", status)
        if got_token:
            log.info("抓取到 token: host=%s len=%d", host, tok_len)

    # -------------------------------------------------- 启动

    def start(self, url: str = DEFAULT_URL, chrome: str | None = None,
              timeout: int = 300, proxy: str | None = None,
              username: str = "", password: str = "",
              auto_submit: bool = True,
              profile_dir: str | None = None,
              account_name: str = "",
              auto: bool = False) -> dict[str, Any]:
        with self._lock:
            if self._running:
                return {"ok": False, "msg": "已经有一个抓取任务在跑"}
            self._running = True
            self._status = "正在启动…"
            self._token = ""
            self._host = ""
            self._public_token = ""
            self._error = ""
            self._started_at = time.time()
            self._cancel.clear()
            self._autofilled = False
            self._account_name = str(account_name or "")
            self._auto = bool(auto)
            self._session_saved = False
            self._gen += 1
            gen = self._gen

        t = threading.Thread(
            target=self._run,
            name="harvest",
            args=(url, chrome, timeout, proxy, username, password, auto_submit,
                  profile_dir, self._account_name, gen),
            daemon=True,
        )
        self._thread = t
        t.start()
        return {"ok": True, "autofill": bool(username)}

    def _set_ctx(self, ctx: Any) -> None:
        mygen = getattr(self._tls, "gen", None)
        with self._lock:
            if mygen is None or mygen == self._gen:
                self._ctx = ctx

    def _clear_ctx(self) -> None:
        mygen = getattr(self._tls, "gen", None)
        with self._lock:
            if mygen is None or mygen == self._gen:
                self._ctx = None

    def _is_running(self) -> bool:
        with self._lock:
            return self._running

    # -------------------------------------------------- 主流程

    def _run(self, url: str, chrome: str | None, timeout: int,
             proxy: str | None, username: str, password: str,
             auto_submit: bool, profile_dir: str | None = None,
             account_name: str = "", gen: int = 0) -> None:
        self._tls.gen = gen
        try:
            # 有账号密码（或已有浏览器登录态 profile）时，先无头自动登录
            # 并自动点进电竞抓 token；失败再退回可见浏览器，让用户手动处理
            # 验证码/站点改版。
            pb = _is_ps3838(url)
            has_profile = bool(profile_dir and Path(profile_dir).exists())
            if (username and password) or has_profile:
                if self._run_auto(url, chrome, proxy, username, password,
                                  profile_dir, timeout, account_name):
                    return
                if self._cancel.is_set():
                    self._set(status="已取消")
                    return
            ok = self._run_playwright(url, chrome, timeout, proxy,
                                      username, password, auto_submit,
                                      profile_dir, account_name)
            # PS3838 靠 Cookie 会话，netlog 抓不到；失败就结束
            if not ok and not pb and not self._cancel.is_set():
                self._run_netlog(url, chrome, timeout, proxy)
        except Exception as e:
            log.exception("抓取异常: %s: %s", type(e).__name__, e)
            self._set(status="出错", error="%s: %s" % (type(e).__name__, e))
        finally:
            with self._lock:
                mine = getattr(self._tls, "gen", None) == self._gen
                if mine:
                    self._running = False
                    self._started_at = 0.0
                    self._thread = None
            if mine:
                self.stop_remote_view()

    # -------------------------------------------------- 自动抓 token

    @staticmethod
    def _visible_inputs_js() -> str:
        return """() => {
          const all=[...document.querySelectorAll('input')];
          const vis=e=>{const r=e.getBoundingClientRect(); const st=getComputedStyle(e);
            return r.width>0&&r.height>0&&st.visibility!=='hidden'&&st.display!=='none'};
          let pw=-1;
          for (let i=0;i<all.length;i++){
            if (vis(all[i]) && (all[i].type||'').toLowerCase()==='password') pw=i;
          }
          if (pw<0) return {user:-1, pass:-1};
          for (let i=pw-1;i>=0;i--){
            const e=all[i]; if (!vis(e)) continue;
            const t=(e.type||'text').toLowerCase();
            if (!['text','tel','number','email',''].includes(t)) continue;
            const ph=(e.placeholder||'').toLowerCase();
            const id=(e.id||'').toLowerCase();
            if (ph.includes('ค้นหา')||ph.includes('search')||id.includes('search')) continue;
            if (e.readOnly) continue;
            return {user:i, pass:pw};
          }
          return {user:-1, pass:pw};
        }"""

    def _click_visible(self, page: Any, selectors: tuple[str, ...],
                       *, last: bool = False, timeout: int = 2500) -> bool:
        """点第一个（或最后一个）可见的匹配元素。"""
        for sel in selectors:
            try:
                loc = page.locator(sel)
                n = loc.count()
            except Exception:
                continue
            if not n:
                continue
            order = range(n - 1, -1, -1) if last else range(n)
            for i in order:
                try:
                    el = loc.nth(i)
                    if el.is_visible():
                        # 有些卡片在页面下方/轮播边缘：先滚进视口再点
                        try:
                            el.scroll_into_view_if_needed(timeout=min(timeout, 1500))
                        except Exception:
                            pass
                        el.click(timeout=timeout, force=True)
                        return True
                except Exception:
                    continue
        return False

    def _wait_click(self, page: Any, selectors: tuple[str, ...],
                    *, max_wait: float = 8.0, last: bool = False) -> bool:
        """等某个元素出现后点击（站点 SPA 渲染有延迟）。"""
        t0 = time.time()
        while time.time() - t0 < max_wait:
            if self._cancel.is_set():
                return False
            if self._click_visible(page, selectors, last=last):
                return True
            try:
                page.wait_for_timeout(400)
            except Exception:
                return False
        return False

    @staticmethod
    def _page_is_blank(page: Any) -> bool:
        """页面是否还是空白（没有任何可见文字/媒体/表单元素）。"""
        js = """() => {
          try {
            const b = document.body;
            if (!b) return true;
            if ((b.innerText || '').trim().length > 0) return false;
            return !b.querySelector('img,canvas,svg,video,iframe,input,button,a');
          } catch (e) { return false; }
        }"""
        try:
            return bool(page.evaluate(js))
        except Exception:
            return False

    def _wait_page_ready(self, page: Any, wait: float = 5.0) -> None:
        """Xvfb/远程浏览器首屏偶尔白屏，手动刷新即可恢复。

        先等一会儿看是否渲染出内容；仍然空白就自动刷新一次，并等加载完成。
        """
        deadline = time.time() + wait
        while time.time() < deadline:
            if self._cancel.is_set():
                return
            if not self._page_is_blank(page):
                return
            try:
                page.wait_for_timeout(400)
            except Exception:
                return
        if self._cancel.is_set() or not self._page_is_blank(page):
            return
        log.info("页面首屏空白，自动刷新一次")
        try:
            page.reload(wait_until="domcontentloaded", timeout=60000)
            page.wait_for_timeout(1500)
        except Exception:
            pass

    def _close_popups(self, page: Any) -> None:
        """关掉站点首页/体育页的促销弹窗。"""
        # 部分白标（如 ufa432）登录后会弹全屏促销层，关闭按钮点不动且会
        # 拦截后面的供应商/游戏卡片点击。纯展示浮层直接移除，不绕验证码。
        try:
            page.evaluate("""() => {
              const sels = '.popup-promote-warpper, .popup-promote-open, #memberPopup, .member-popup-content';
              document.querySelectorAll(sels).forEach(e => {
                const modal = e.closest ? e.closest('.modal') : null;
                (modal || e).remove();
              });
              document.querySelectorAll('.modal-backdrop').forEach(e => e.remove());
              document.body.classList.remove('modal-open');
              document.body.style.overflow = '';
            }""")
        except Exception:
            pass
        for _ in range(4):
            if not self._click_visible(
                    page,
                    ('button:has-text("ปิด")', 'button:has-text("关闭")',
                     'button:has-text("Close")', 'button:has-text("×")',
                     '#memberPopup .btn-close',
                     '.modal.show .btn-close',
                     '.modal.show [data-bs-dismiss="modal"]'),
                    last=True, timeout=1500):
                break
            try:
                page.wait_for_timeout(500)
            except Exception:
                break

    def _do_login(self, page: Any, username: str, password: str,
                  auto_submit: bool = True) -> bool:
        """自动找登录框（必要时先点开登录弹层）并填账号密码。"""
        login_triggers = (
            'button:has-text("เข้าสู่ระบบ")', 'button:has-text("登录")',
            'button:has-text("登入")', 'button:has-text("Login")',
            'button:has-text("Sign in")',
        )
        # 登录框可能直接在页面上，也可能要点「登录」按钮才弹出
        idx = {"user": -1, "pass": -1}
        for _ in range(12):
            if self._cancel.is_set():
                return False
            try:
                idx = page.evaluate(self._visible_inputs_js())
            except Exception:
                idx = {"user": -1, "pass": -1}
            if idx.get("user", -1) >= 0 and idx.get("pass", -1) >= 0:
                break
            clicked = self._click_visible(page, login_triggers)
            if clicked:
                # 有些站点的登录弹层动画/加载要 2~3 秒；期间不要重复点
                # 触发按钮（会点成收起弹层）。
                for _ in range(10):
                    if self._cancel.is_set():
                        return False
                    try:
                        page.wait_for_timeout(500)
                        idx = page.evaluate(self._visible_inputs_js())
                    except Exception:
                        idx = {"user": -1, "pass": -1}
                        break
                    if idx.get("user", -1) >= 0 and idx.get("pass", -1) >= 0:
                        break
                if idx.get("user", -1) >= 0 and idx.get("pass", -1) >= 0:
                    break
            else:
                try:
                    page.wait_for_timeout(500)
                except Exception:
                    pass
        if idx.get("user", -1) < 0 or idx.get("pass", -1) < 0:
            return False
        if self._cancel.is_set():
            return False
        try:
            inputs = page.locator('input')
            inputs.nth(idx["user"]).fill(username, timeout=5000)
            inputs.nth(idx["pass"]).fill(password, timeout=5000)
        except Exception:
            return False
        if not auto_submit:
            return True
        if not self._click_visible(page, SUBMIT_SELECTORS, last=True,
                                   timeout=3000):
            try:
                page.keyboard.press('Enter')
            except Exception:
                pass
        # 等登录请求完成（登录弹层里的密码框消失）再继续导航
        deadline = time.time() + 8
        while time.time() < deadline:
            if self._cancel.is_set():
                return False
            try:
                page.wait_for_timeout(500)
                cur = page.evaluate(self._visible_inputs_js())
            except Exception:
                break
            if cur.get("pass", -1) < 0:
                break
        if self._cancel.is_set():
            return False
        try:
            page.wait_for_timeout(1200)
        except Exception:
            pass
        return not self._cancel.is_set()

    def _auto_navigate_for_token(self, page: Any, hit: dict[str, str],
                                 max_wait: float = 45.0) -> bool:
        """7pix 白标站：首页 → 体育 → TFE/电竞供应商 → 进入游戏。

        不同白标的入口 DOM 不一样：
          - victor999：供应商图 alt=tfe，父层 div.provider-card-wrapper
          - golden456：供应商芯片 span.provider-chip，图 alt=TF-Esport
          - ufa432：首页已有 button.thumbnail-provider-wrapepr（TFE Sport），
            点完出现 img[alt=tfe-esport] 的 E-Sport 游戏卡
        途中会触发 api.* 的 Token 头，被 on_request 抓到（包括新开的标签页）。
        """
        t0 = time.time()
        if hit.get("token"):
            return True
        if self._cancel.is_set():
            return False
        self._close_popups(page)
        # 1) 体育入口
        if not self._wait_click(page, (
                'button:has-text("กีฬา")', 'button:has-text("体育")',
                'button:has-text("運動")', 'a[href*="sport" i]',
                'button:has-text("电竞")',
                'button:has-text("อีสปอร์ต")'), max_wait=5):
            if self._cancel.is_set():
                return False
            try:
                u = urlsplit(page.url or "")
                base = "%s://%s" % (u.scheme, u.netloc)
                candidates = [base + "/?activeCat=sport"]
                if "/member" in (u.path or ""):
                    candidates.insert(0, base + "/member#/games/sport")
                for cand in candidates:
                    if self._cancel.is_set():
                        return False
                    page.goto(cand, wait_until="domcontentloaded", timeout=30000)
                    try:
                        page.wait_for_timeout(1500)
                    except Exception:
                        pass
                    if "sport" in (page.url or "").lower():
                        break
            except Exception:
                pass
        if self._cancel.is_set():
            return False
        try:
            page.wait_for_timeout(2500)
        except Exception:
            pass
        if self._cancel.is_set():
            return False
        self._close_popups(page)

        # TFE 供应商入口（包装元素可点；只点 img 在部分站不触发事件）
        tfe_wrapper_selectors = (
            'div.provider-card-wrapper:has(img[alt*="tfe" i])',
            'span.provider-chip:has(img[alt*="TF-Esport" i])',
            'span.provider-chip:has(img[alt*="tfe" i])',
            '[class*="provider-chip"]:has(img[alt*="TF-Esport" i])',
            '[class*="provider-chip"]:has(img[alt*="tfe" i])',
            'button.thumbnail-provider-wrapepr:has-text("TFE Sport")',
            'button:has-text("TFE Sport")',
            'button:has-text("TFE")',
            # theone2 / gm88 模板：供应商卡片文字是 TFGaming
            'div.game-item:has-text("TFGaming")',
            'div.game-item:has-text("TF Gaming")',
            'div.game-item:has-text("TFG")',
            '[class*="game-item"]:has-text("TFGaming")',
            '[class*="game-item"]:has-text("TF Gaming")',
            '[class*="provider"]:has-text("TFGaming")',
            '[class*="provider"]:has-text("TF Gaming")',
            '[class*="provider"]:has-text("TF-Esport")',
            'a:has-text("TFGaming")',
            'button:has-text("TFGaming")',
        )
        tfe_all_selectors = tfe_wrapper_selectors + (
            '[class*="provider"]:has(img[alt*="TF-Esport" i])',
            '[class*="provider"]:has(img[alt*="tfe" i])',
            'img[alt*="TF-Esport" i]',
            'img[alt*="tfe" i]',
            'img[alt*="TFGaming" i]',
            'img[src*="/SPORT/tfg" i]',
            'img[src*="/sport/tfg" i]',
        )
        # 2) 有的站（ufa432）首页直接能点 TFE Sport；没有就先进 Goatsport
        clicked_tfe = self._wait_click(page, tfe_wrapper_selectors, max_wait=2)
        if not clicked_tfe:
            if self._cancel.is_set():
                return False
            if self._wait_click(page, (
                    'button.thumbnail-provider-wrapepr:has-text("Goatsport")',
                    'img[src*="goatsport" i]',
                    'img[alt*="Goatsport" i]',
                    'button:has-text("Goatsport")'), max_wait=8):
                try:
                    page.wait_for_timeout(3500)
                except Exception:
                    pass
                if self._cancel.is_set():
                    return False
                self._close_popups(page)
            # 3) 进了 Goatsport 后出现 TFE / TF-Esport 供应商芯片
            clicked_tfe = self._wait_click(page, tfe_all_selectors, max_wait=8)
        if clicked_tfe:
            try:
                page.wait_for_timeout(3000)
            except Exception:
                pass
            if self._cancel.is_set():
                return False
            self._close_popups(page)

        # 4) 电竞游戏卡片（优先 TFE 专属卡片，避免误点成 Goatsport）
        if self._wait_click(page, (
                'div.thumbnail-game-wrapepr:has(img[alt*="tfe-esport" i])',
                '.game-card--mozart',
                'div.game-card-wrapper:has(img[src*="/games/"])',
                '.game-card',
                'img[src*="/games/"]',
                # theone2 / gm88 模板：供应商页下是「เล่น / Play」按钮
                'div.game-item.game-list button.btn-action-game-sub',
                'button.btn-action-game-sub',
                '.card-game-sub-item button',
                'div.game-item.game-list',
                'button:has-text("เล่น")',
                'button:has-text("Play")',
                'button:has-text("进入")',
                'button:has-text("開始")'), max_wait=8):
            try:
                page.wait_for_timeout(1200)
            except Exception:
                pass

        # 5) 可能弹「进入 / 选择屏幕大小」弹层；一路点过去并等 token。
        #    不要点泛化的 "เข้าสู่"（会误点成 "เข้าสู่ระบบ" 登录按钮）。
        while time.time() - t0 < max_wait:
            if hit.get("token"):
                return True
            if self._cancel.is_set():
                return False
            self._click_visible(page, (
                'button:text-is("เข้าสู่")',
                'button:has-text("เข้าสู่เกม")',
                'button:has-text("เข้าสู่ E-SPORTS")',
                'button:has-text("เข้าสู่ E-Sport")',
                '[class*="cursor-pointer"]:has-text("มุมมองขนาดใหญ่")',
                'text=มุมมองขนาดใหญ่'), last=False, timeout=1200)
            try:
                page.wait_for_timeout(600)
            except Exception:
                break
        return bool(hit.get("token"))

    @staticmethod
    def _read_ps3838_headers(page: Any) -> dict[str, str]:
        """从页面 localStorage 读 PS3838 的 header-based 登录凭据。

        token 是 JSON 对象（X-Custid / X-U / ...），x-app-data 要转成
        `k=v;k=v`，v-hucode 直接带上。读不到返回 {}。
        """
        js = """() => {
          const out = {};
          try {
            const tok = localStorage.getItem('token');
            if (tok) {
              const o = JSON.parse(tok);
              if (o && typeof o === 'object') {
                for (const k of Object.keys(o)) {
                  if (o[k] !== null && o[k] !== undefined && String(o[k]) !== '')
                    out[k] = String(o[k]);
                }
              }
            }
            const xapp = localStorage.getItem('x-app-data');
            if (xapp) {
              const o = JSON.parse(xapp);
              if (o && typeof o === 'object') {
                const parts = [];
                for (const [k, v] of Object.entries(o)) {
                  if (k && v !== null && v !== undefined && String(v) !== '')
                    parts.push(k + '=' + v);
                }
                if (parts.length) out['x-app-data'] = parts.join(';');
              }
            }
            const hu = localStorage.getItem('v-hucode');
            if (hu) out['v-hucode'] = hu;
          } catch (e) {}
          return out;
        }"""
        try:
            raw = page.evaluate(js)
        except Exception:
            return {}
        return clean_auth_headers(raw if isinstance(raw, dict) else {})

    def _check_ps3838_auth(self, ctx: Any, url: str,
                           page: Any = None) -> dict[str, str]:
        """检查 PS3838 是否已登录。已登录返回登录头（dict），否则 {}。"""
        headers: dict[str, str] = {}
        pages = [page] if page is not None else list(getattr(ctx, "pages", []) or [])
        for pg in pages:
            try:
                if pg.is_closed():
                    continue
            except Exception:
                continue
            headers = self._read_ps3838_headers(pg)
            if headers:
                break
        try:
            req_headers = {"Accept": "application/json, text/plain, */*",
                           "Referer": url}
            if headers:
                req_headers.update(headers)
            r = ctx.request.get(
                PS3838_BASE_URL + "/member-service/v2/data.nocache-v2"
                "?locale=en_US&withCredentials=true",
                headers=req_headers,
                timeout=10000,
            )
            if r.status != 200:
                return {}
            data = r.json()
            if not isinstance(data, dict):
                return {}
            ud = data.get("userData")
            if isinstance(ud, dict) and ud.get("auth"):
                return headers
            status = str(data.get("status") or "").upper()
            if status and status != "UNAUTHENTICATED":
                return headers
            return {}
        except Exception:
            return {}

    def _save_ps3838_session(self, ctx: Any,
                             headers: dict[str, str] | None = None) -> bool:
        """登录成功后把 PS3838 Cookie + 登录头存到 ~/.dsh（600），不打印内容。"""
        try:
            cookies = ctx.cookies()
        except Exception:
            cookies = []
        try:
            save_session_cookies(self._account_name or "pinnacle",
                                 cookies, clean_auth_headers(headers))
        except OSError as e:
            log.warning("保存平博登录会话失败: %s", e)
            return False
        self._session_saved = True
        log.info("平博登录会话已保存: 账号=%s（cookie %d 条，登录头 %d 个）",
                 self._account_name or "pinnacle", len(cookies or []),
                 len(clean_auth_headers(headers)))
        return True

    def _run_auto(self, url: str, chrome: str | None, proxy: str | None,
                  username: str, password: str, profile_dir: str | None,
                  timeout: int, account_name: str = "") -> bool:
        """无头自动登录 + 自动进入电竞抓 token。成功返回 True。"""
        try:
            from playwright.sync_api import sync_playwright
        except ImportError:
            return False
        user_data_dir = (str(Path(profile_dir).expanduser()) if profile_dir
                         else str(PROFILE_DIR / "profile"))
        Path(user_data_dir).mkdir(parents=True, exist_ok=True)
        self._set(mode="playwright", status="第1步：无头浏览器自动抓取 token…")
        try:
            with sync_playwright() as p:
                kwargs: dict[str, Any] = {
                    "user_data_dir": user_data_dir,
                    "headless": True,
                    "args": ["--no-sandbox", "--disable-dev-shm-usage"],
                    "viewport": {"width": 1440, "height": 900},
                }
                if proxy:
                    pxy = _playwright_proxy(proxy)
                    if pxy:
                        kwargs["proxy"] = pxy
                exe = chrome or find_browser()
                if exe:
                    kwargs["executable_path"] = exe
                ctx = p.chromium.launch_persistent_context(**kwargs)
                self._set_ctx(ctx)
                hit: dict[str, str] = {}

                def on_request(req):
                    try:
                        hdrs = {str(k).lower(): v
                                for k, v in (req.headers or {}).items()}
                    except Exception:
                        return
                    pub = str(hdrs.get("public-token") or "")
                    if pub and not hit.get("public"):
                        hit["public"] = pub
                    auth = str(hdrs.get("authorization") or "")
                    if auth.lower().startswith("token "):
                        tok = auth[6:].strip()
                        if len(tok) >= 60:
                            if "game-client" in req.url or not hit.get("token"):
                                hit["token"] = tok
                                hit["host"] = req.url.split("://")[-1].split("/")[0]
                            if pub:
                                hit["public"] = pub
                    elif not hit.get("token"):
                        # 有些白标把 API token 放在 /v8/launch?... 里，
                        # 页面本身还没发起带 Authorization 的请求时也能兜底。
                        tok2, host2 = _launch_url_token(req.url)
                        if tok2:
                            hit["token"] = tok2
                            hit["host"] = host2 or req.url.split("://")[-1].split("/")[0]
                            if pub:
                                hit["public"] = pub

                ctx.on("request", on_request)
                page = ctx.pages[0] if ctx.pages else ctx.new_page()
                try:
                    page.goto(url, wait_until="domcontentloaded",
                              timeout=60000)
                except Exception:
                    pass
                if self._cancel.is_set():
                    try:
                        ctx.close()
                    except Exception:
                        pass
                    self._clear_ctx()
                    return False
                if _is_ps3838(url):
                    # PS3838：无头尝试登录；有 OTP/验证码时通常过不去，
                    # 失败后交给可见浏览器让用户完成。
                    if username and password and not self._cancel.is_set():
                        self._set(status="第1步：正在自动填写账号密码…")
                        self._do_login(page, username, password,
                                       auto_submit=True)
                    self._set(status="第1步：正在检查平博登录状态…")
                    ok = False
                    t0 = time.time()
                    while time.time() - t0 < min(max(10, timeout), 20):
                        if self._cancel.is_set():
                            break
                        hdrs = self._check_ps3838_auth(ctx, url, page)
                        if hdrs:
                            ok = self._save_ps3838_session(ctx, hdrs)
                            break
                        try:
                            page.wait_for_timeout(1000)
                        except Exception:
                            break
                    if self._cancel.is_set():
                        ok = False
                    elif ok:
                        self._set(status="已抓到平博登录会话（第1步）")
                    else:
                        self._set(status="第1步未抓到，进入第2步：启动浏览器自动抓取…")
                    try:
                        ctx.close()
                    except Exception:
                        pass
                    self._clear_ctx()
                    return ok
                if not hit.get("token") and not self._cancel.is_set():
                    if username and password and not self._cancel.is_set():
                        self._set(status="第1步：正在自动填写账号密码…")
                        self._do_login(page, username, password,
                                       auto_submit=True)
                    if not self._cancel.is_set():
                        self._set(status="第1步：正在自动打开电竞入口…")
                        self._auto_navigate_for_token(
                            page, hit, max_wait=min(max(30, timeout), 90))
                ok = bool(hit.get("token")) and not self._cancel.is_set()
                if ok:
                    self._set(token=hit["token"], host=hit.get("host", ""),
                              public_token=hit.get("public", ""),
                              status="已抓到 token（第1步）")
                elif not self._cancel.is_set():
                    self._set(status="第1步未抓到，进入第2步：启动浏览器自动抓取…")
                try:
                    ctx.close()
                except Exception:
                    pass
                self._clear_ctx()
                return ok
        except Exception as e:
            if self._cancel.is_set():
                try:
                    if self._ctx:
                        self._ctx.close()
                except Exception:
                    pass
                self._clear_ctx()
                return False
            self._set(status="第1步出错，进入第2步：启动浏览器自动抓取…",
                      error="%s: %s" % (type(e).__name__, e))
            try:
                if self._ctx:
                    self._ctx.close()
            except Exception:
                pass
            self._clear_ctx()
            return False

    # -------------------------------------------------- 模式 A：Playwright

    def _run_playwright(self, url: str, chrome: str | None, timeout: int,
                        proxy: str | None, username: str, password: str,
                        auto_submit: bool,
                        profile_dir: str | None = None,
                        account_name: str = "") -> bool:
        try:
            from playwright.sync_api import sync_playwright
        except ImportError:
            return False

        # 固定 profile（不是每次新建）：cookie / 登录态能留着，
        # 下次抓 token 不用重新登录。用完不删。
        # 不同白标的账号传各自的 profile_dir（`.tmp/browser_profile_<账号>`），
        # 避免把 A 家的登录态带进 B 家；没传就沿用老的共享目录。
        user_data_dir = (str(Path(profile_dir).expanduser()) if profile_dir
                         else str(PROFILE_DIR / "profile"))
        Path(user_data_dir).mkdir(parents=True, exist_ok=True)
        self._set(mode="playwright", status="第2步：正在打开浏览器自动抓取…")
        remote: Any = None
        try:
            with sync_playwright() as p:
                kwargs: dict[str, Any] = {
                    "user_data_dir": user_data_dir,
                    "headless": False,
                    "args": ["--no-sandbox", "--disable-dev-shm-usage"],
                    "viewport": {"width": 1440, "height": 900},
                }
                # 服务器没有本地 DISPLAY：按需起 Xvfb + x11vnc + websockify，
                # 把可见浏览器画面通过面板里的 noVNC 嵌进网页。
                if not os.environ.get("DISPLAY"):
                    from .remote_view import RemoteDisplay
                    remote = RemoteDisplay()
                    if not remote.start():
                        self._set(
                            status="远程浏览器启动失败",
                            error=remote.error or "缺少 Xvfb/x11vnc/websockify/noVNC",
                        )
                        return False
                    self._remote = remote
                    env = os.environ.copy()
                    env["DISPLAY"] = remote.display
                    kwargs["env"] = env
                    # Xvfb 下 GPU 合成偶尔导致首屏白屏（手动刷新才显示），
                    # 关掉 GPU 合成改走软件渲染。
                    kwargs["args"].append("--disable-gpu")
                    self._set(mode="remote",
                              status="第2步：正在打开远程浏览器自动抓取…")
                if proxy:
                    pxy = _playwright_proxy(proxy)
                    if pxy:
                        kwargs["proxy"] = pxy
                # 显式传可执行文件路径 —— 服务进程不一定有
                # PLAYWRIGHT_BROWSERS_PATH，playwright 默认会去找 ~/.cache 下的
                exe = chrome or find_browser()
                if exe:
                    kwargs["executable_path"] = exe
                ctx = p.chromium.launch_persistent_context(**kwargs)
                # 存起来，cancel() 时先关浏览器再退出循环，不然窗口会留在桌面上
                self._set_ctx(ctx)

                hit: dict[str, str] = {}

                def on_request(req):
                    try:
                        hdrs = {str(k).lower(): v
                                for k, v in (req.headers or {}).items()}
                    except Exception:
                        return
                    pub = str(hdrs.get("public-token") or "")
                    if pub and not hit.get("public"):
                        hit["public"] = pub
                    auth = str(hdrs.get("authorization") or "")
                    if auth.lower().startswith("token "):
                        tok = auth[6:].strip()
                        if len(tok) >= 60:
                            if "game-client" in req.url or not hit.get("token"):
                                hit["token"] = tok
                                hit["host"] = req.url.split("://")[-1].split("/")[0]
                                if pub:
                                    hit["public"] = pub
                            return
                    if not hit.get("token"):
                        tok2, host2 = _launch_url_token(req.url)
                        if tok2:
                            hit["token"] = tok2
                            hit["host"] = host2 or req.url.split("://")[-1].split("/")[0]
                            if pub:
                                hit["public"] = pub

                ctx.on("request", on_request)

                # 用户关窗口时 ctx.pages 可能还是非空的（残留引用），
                # 所以额外挂 close 事件 + 逐页 is_closed 检查
                closed_flag = {"v": False}

                def on_close(*_a):
                    closed_flag["v"] = True

                try:
                    ctx.on("close", on_close)
                except Exception:
                    pass

                page = ctx.pages[0] if ctx.pages else ctx.new_page()
                try:
                    page.goto(url, wait_until="domcontentloaded", timeout=60000)
                except Exception:
                    pass
                # 首屏白屏时自动刷新一次（Xvfb 下偶发，手动刷新即可恢复）
                self._wait_page_ready(page)

                pb = _is_ps3838(url)
                authed = {"v": False}
                if username and not self._cancel.is_set():
                    self._set(status="第2步：正在自动填写账号密码…")
                    filled = self._do_login(page, username, password,
                                            auto_submit=auto_submit)
                    if not self._cancel.is_set():
                        self._set(autofilled=filled,
                                  status=("第2步：已自动填好账号密码，正在检查登录状态…"
                                          if pb and filled else
                                          "第2步：已自动填好账号密码，正在尝试自动进入电竞…"
                                          if filled else
                                          "第2步：没找到登录框，尝试用已有登录态自动抓取…"
                                          if not pb else
                                          "第2步：没找到登录框，准备转手动登录…"))
                if self._cancel.is_set():
                    self._set(status="已取消")
                elif pb:
                    # 已有登录态（profile 里留着 localStorage/cookie）也算成功
                    hdrs0 = self._check_ps3838_auth(ctx, url, page)
                    if hdrs0:
                        authed["v"] = self._save_ps3838_session(ctx, hdrs0)
                    self._set(status=("已抓到平博登录会话（第2步）" if authed["v"]
                                      else "第3步：请在远程浏览器里手动完成平博登录（含验证码）…"))
                else:
                    # 第2步：浏览器已打开，先自动点进电竞抓 token
                    if not hit.get("token") and not self._cancel.is_set():
                        self._auto_navigate_for_token(page, hit, max_wait=30)
                    if self._cancel.is_set():
                        self._set(status="已取消")
                    elif hit.get("token"):
                        self._set(token=hit["token"], host=hit.get("host", ""),
                                  public_token=hit.get("public", ""),
                                  status="已抓到 token（第2步）")
                    else:
                        # 第3步：浏览器保留给用户远程手动完成登录/验证码
                        self._set(status="第3步：请在远程浏览器里手动完成登录/人机验证…")

                t0 = time.time()
                last_auth = time.time()
                while time.time() - t0 < timeout:
                    if self._cancel.is_set():
                        self._set(status="已取消")
                        break
                    if pb:
                        if authed["v"]:
                            break
                    elif hit.get("token"):
                        self._set(token=hit["token"], host=hit.get("host", ""),
                                  public_token=hit.get("public", ""),
                                  status="已抓到 token")
                        break
                    try:
                        if closed_flag["v"]:
                            self._set(status=("浏览器已关闭（没等到登录）" if pb
                                              else "浏览器已关闭（没等到 token）"))
                            break
                        pages = [pg for pg in ctx.pages if not pg.is_closed()]
                        if not pages:
                            self._set(status=("浏览器已关闭（没等到登录）" if pb
                                              else "浏览器已关闭（没等到 token）"))
                            break
                        # 关键：sync API 的事件只在调用 Playwright 时派发。
                        # 光 time.sleep 不会处理 close 事件，is_closed() 也读不到
                        # 新状态 → 用户手动关窗口后会一直"抓取中"直到超时。
                        # wait_for_timeout 会真正跑一轮事件循环，窗口关掉时抛异常。
                        pages[0].wait_for_timeout(500)
                        if pb and time.time() - last_auth >= 1.5:
                            last_auth = time.time()
                            hdrs = self._check_ps3838_auth(ctx, url, pages[0])
                            if hdrs and self._save_ps3838_session(ctx, hdrs):
                                authed["v"] = True
                                self._set(status="已抓到平博登录会话")
                                break
                    except Exception:
                        # 窗口被关 / CDP 断开都会抛异常 —— 当作窗口已关
                        if self._cancel.is_set():
                            self._set(status="已取消")
                        elif pb:
                            if not authed["v"]:
                                self._set(status="浏览器已关闭（没等到登录）")
                        elif not hit.get("token"):
                            self._set(status="浏览器已关闭（没等到 token）")
                        break

                if pb:
                    if not authed["v"] and not self._cancel.is_set():
                        if "超时" not in self._status and "关闭" not in self._status:
                            self._set(status="超时（没抓到登录会话）")
                elif not hit.get("token") and not self._cancel.is_set():
                    if "超时" not in self._status and "关闭" not in self._status:
                        self._set(status="超时（没抓到 token）")
                try:
                    ctx.close()
                except Exception:
                    pass
                self._clear_ctx()
            return True
        finally:
            # profile 是固定目录，不删 —— 删了下次又得重新登录
            if remote is not None:
                try:
                    remote.stop()
                except Exception:
                    pass
                if getattr(self, "_remote", None) is remote:
                    self._remote = None

    def _autofill(self, page: Any, username: str, password: str,
                  auto_submit: bool) -> bool:
        """兼容旧接口：直接走新的登录框识别/填写逻辑。"""
        return self._do_login(page, username, password, auto_submit)

    # -------------------------------------------------- 模式 B：netlog

    def _run_netlog(self, url: str, chrome: str | None,
                    timeout: int, proxy: str | None) -> None:
        if self._cancel.is_set():
            return
        browser = chrome or find_browser()
        if not browser:
            self._set(status="没找到浏览器",
                      error="装 playwright 的 chromium，或用 chrome 参数指定")
            return

        tmp = Path(tempfile.mkdtemp(prefix="dw_netlog_"))
        netlog = tmp / "netlog.json"
        proc = None
        self._set(mode="netlog", status="正在打开浏览器…")
        try:
            args = [
                browser,
                f"--user-data-dir={tmp}/profile",
                f"--log-net-log={netlog}",
                "--net-log-capture-mode=IncludeSensitive",
                "--no-first-run", "--no-default-browser-check",
                "--disable-features=Translate",
            ]
            if proxy:
                args.append(f"--proxy-server={proxy}")
            args.append(url)
            proc = subprocess.Popen(args, stdout=subprocess.DEVNULL,
                                    stderr=subprocess.DEVNULL)
            self._proc = proc
            self._set(status="浏览器已打开，请在里面登录（含人机验证）")

            tail = _Tail(netlog)
            t0 = time.time()
            while time.time() - t0 < timeout:
                if self._cancel.is_set():
                    self._set(status="已取消")
                    break
                if proc.poll() is not None:
                    self._set(status="浏览器已关闭（没等到 token）")
                    break
                token, host = extract(tail.read_new())
                if token:
                    pt = ""
                    try:
                        pt = extract_public_token(
                            netlog.read_text(encoding="utf-8", errors="ignore"))
                    except OSError:
                        pass
                    self._set(token=token, host=host, public_token=pt,
                              status="已抓到 token")
                    break
                self._set(elapsed=round(time.time() - t0, 1))
                time.sleep(2)
            else:
                self._set(status="超时（没抓到 token）")
        finally:
            if proc is not None:
                try:
                    proc.terminate()
                    proc.wait(timeout=5)
                except Exception:
                    try:
                        proc.kill()
                    except Exception:
                        pass
            with self._lock:
                if getattr(self._tls, "gen", None) == self._gen:
                    self._proc = None
            shutil.rmtree(tmp, ignore_errors=True)

    # -------------------------------------------------- 其它

    def force_reset(self) -> dict[str, Any]:
        """硬复位：用户关掉窗口/卡住时用，清掉 running 状态。"""
        self._cancel.set()
        with self._lock:
            self._gen += 1
            self._running = False
            self._started_at = 0.0
            self._thread = None
            ctx = self._ctx
            self._ctx = None
            proc = self._proc
            self._proc = None
        if ctx is not None:
            try:
                ctx.close()
            except Exception:
                pass
        if proc is not None:
            try:
                proc.terminate()
            except Exception:
                pass
        self.stop_remote_view()
        self._set(status="已复位")
        return {"ok": True}

    def cancel(self) -> dict[str, Any]:
        self._cancel.set()
        # 先关浏览器窗口（playwright 的 ctx），不然窗口会一直开着
        ctx = getattr(self, "_ctx", None)
        if ctx is not None:
            try:
                ctx.close()
            except Exception:
                pass
            self._clear_ctx()
        proc = self._proc
        if proc is not None:
            try:
                proc.terminate()
            except Exception:
                pass
        self.stop_remote_view()
        # 等抓取线程真正退出：否则界面提示已取消，下一次抓取却还报 busy
        t = self._thread
        if t is not None and t is not threading.current_thread():
            t.join(10.0)
        if not self._is_running():
            return {"ok": True, "stopped": True}
        # 线程还卡在不可中断的调用里：强制复位；旧线程后续的状态写入
        # 会被代次拦掉，不会覆盖下一次抓取
        self.force_reset()
        self._set(status="已取消")
        return {"ok": True, "stopped": True}

    def take_token(self) -> tuple[str, str, str]:
        with self._lock:
            out = (self._token, self._host, self._public_token)
            self._token = ""
            self._public_token = ""
            return out


def kill_stray_browsers() -> int:
    """杀掉上次没关干净的抓取浏览器（按临时 profile 前缀认）。

    只认命令行里带**我们这个固定 profile 路径**的 chromium，不会误杀
    用户自己的浏览器。返回杀掉的数量。
    """
    killed = 0
    try:
        out = subprocess.run(["pgrep", "-af", "chrome-linux64/chrome"],
                             capture_output=True, text=True, timeout=5).stdout
    except Exception:
        return 0
    for line in out.splitlines():
        if str(PROFILE_DIR) not in line and "dw_netlog_" not in line:
            continue
        pid = line.split()[0]
        try:
            pid_i = int(pid)
        except ValueError:
            continue
        if pid_i == os.getpid():
            continue
        try:
            os.kill(pid_i, 15)
            killed += 1
        except OSError:
            pass
    return killed


SESSION = HarvestSession()
