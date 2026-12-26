"""FastAPI 面板 + JSON 接口 + WebSocket 推送。

对外接口
--------
GET  /                单文件 HTML 面板
GET  /api/state       当前快照（WS 断了也能靠它恢复）
GET  /api/strategy    当前策略参数
POST /api/strategy    改参数（立即重算）
POST /api/refresh     手动触发一次抓取
WS   /ws              服务端主动推送快照
GET  /healthz         存活探针（给 systemd / docker 用）

跨平台
------
不依赖任何 Windows 专有模块。uvicorn 在 Windows 用 asyncio 事件循环，
在 Linux 用 uvloop（如果装了，没装就回退 asyncio），行为一致。
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import re
import shutil
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from contextlib import asynccontextmanager
from dataclasses import replace
from pathlib import Path
from typing import Any

import httpx
from fastapi import FastAPI, WebSocket, WebSocketDisconnect
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse, Response
from pydantic import BaseModel

from .. import __version__, calc
from ..config import load_config, project_root, save_config
from ..engine import Engine
from ..betting import (
    Account,
    AccountPool,
    AccountPoolError,
    BettingPool,
    PoolConfig,
    SandboxViolation,
    load_accounts,
)
from ..betting.pool import _proxy_identity
from ..betting.sandbox import SCENARIOS, current_scenario, make_server, set_scenario
from ..betting.autosim import pick_auto_bets, sandbox_today_count
from ..betting.guards import guard_bet, has_balance_limits
from ..sources import build_sources, build_proxy_pool, describe_sources
from ..sources.base import SHARP_BOOK

log = logging.getLogger("oddsarb.app")

def _is_loopback(host: str) -> bool:
    import ipaddress
    if host == "localhost":
        return True
    try:
        return ipaddress.ip_address(host.strip("[]")).is_loopback
    except ValueError:
        return False


def _paper_sim_account(acc: Account, sandbox_port: int) -> Account:
    """真实账号在自动模拟里的替身：只打本地沙盒，绝不发真实站点。

    保留真账号的全部信息（token / public_token / 用户名 / 密码 / 站点 /
    book 等），本地模拟请求会原样带上；只有实际网络目标改成 127.0.0.1
    的模拟盘，因此绝不访问真实站点、不花真钱。
    """
    if acc.sandbox:
        return acc
    return Account(
        name=acc.name, token=acc.token, proxy="",
        api_url="http://127.0.0.1:%d" % sandbox_port,
        enabled=acc.enabled, note=acc.note, username=acc.username,
        password=acc.password, sandbox=True, book=acc.book,
        public_token=acc.public_token, login_url=acc.login_url,
    )


STATIC_DIR = Path(__file__).resolve().parent / "static"
INDEX_HTML = STATIC_DIR / "index.html"
COMMON_CSS = STATIC_DIR / "common.css"


class StrategyIn(BaseModel):
    data: dict[str, Any]


class BetIn(BaseModel):
    """一次模拟下注。定义在模块级 —— 放进 create_app() 里会因为
    `from __future__ import annotations` 变成前向引用，FastAPI 解析不到，
    会把参数当成 query 而不是 body。"""

    account: str = ""
    market_id: int | str = 1
    odds: float = 2.0
    amount: float = 50.0
    selection: str = "home"
    # 可选：由锐庄去水得到的真实概率 → 能算预期收益
    true_prob: float | None = None
    # 可选：对冲腿赔率 → 能算锁定利润
    hedge_odds: float | None = None
    # 这条机会属于哪一家软庄（多钝庄时必须传，决定用哪家的账号）
    book: str = ""
    # 展示用：比赛 / 盘口 / 选项，落盘到下单记录
    match: str = ""
    market_label: str = ""
    outcome_name: str = ""
    event_id: str = ""
    # 图表/机会上的锐庄反向边赔率，用于 min_pin_odds / max_pin_odds 过滤
    pin_opp_odds: float | None = None
    # 这场比赛是否正在进行（滚球风控用；和「真实模式」的 live 不是一回事）
    match_live: bool = False
    # 真实下注：必须显式 true，且还要过 PoolConfig.live_enabled + 后台确认开关
    live: bool = False


class ScenarioIn(BaseModel):
    name: str = "ok"


# 账号密码单独存一个文件（600），不进 config.yaml、不进 git
CRED_FILE = Path.home() / ".dsh" / "doowhite_accounts.json"


def _load_creds() -> dict[str, dict]:
    try:
        if CRED_FILE.is_file():
            data = json.loads(CRED_FILE.read_text(encoding="utf-8"))
            return data if isinstance(data, dict) else {}
    except Exception:
        pass
    return {}


def _save_creds(data: dict[str, dict]) -> None:
    try:
        CRED_FILE.parent.mkdir(parents=True, exist_ok=True)
        CRED_FILE.parent.chmod(0o700)
        tmp = CRED_FILE.with_suffix(".tmp")
        tmp.write_text(json.dumps(data, ensure_ascii=False, indent=1), encoding="utf-8")
        tmp.chmod(0o600)
        os.replace(tmp, CRED_FILE)
    except OSError:
        pass


class AccountIn(BaseModel):
    """新增账号。

    只要 name + password（或 token）就能加，其它全默认：
      - proxy 自动分配回环出口（沙盒）或留空直连（真实）
      - api_url 真实账号默认 https://api.yvqi4n.com
      - 有 password 时自动起浏览器抓 token（下一步 即可查余额）
    """

    name: str = ""
    old_name: str = ""          # 修改账号时传原名（支持改名）
    password: str = ""          # 只用于自动登录抓 token，不落盘
    username: str = ""          # 留空 = 用 name 当登录名
    token: str = ""             # 已有的直接填，跳过登录
    proxy: str = ""
    note: str = ""
    enabled: bool | None = None   # 不传：新增默认启用，修改沿用原状态
    sandbox: bool = True
    api_url: str = ""           # 真实账号默认 https://api.yvqi4n.com
    login_url: str = ""         # 抓 token 时打开的登录站（如 https://victor999.ctmx.cc/）
    book: str = ""              # 属于哪家软庄（sources.books 的 key，如 soft2）
    public_token: str = ""      # 主站下发的 public-token（真实下注也要）
    auto_harvest: bool = True   # 有 password 且没 token 时自动抓


class AccountDelIn(BaseModel):
    name: str = ""


class AccountToggleIn(BaseModel):
    name: str = ""
    enabled: bool = True


class RecordDelIn(BaseModel):
    """删除单条下单记录（按落盘时间戳 ts）。"""

    ts: float = 0.0


class LiveIn(BaseModel):
    """真实下单开关。"""

    on: bool = False


class BetConfigIn(BaseModel):
    """运行时调整每日真实下注笔数 / 自动模拟 / 超时（线程数由程序自动决定）。"""

    timeout: float | None = None
    live_max_bets_per_day: int | None = None
    auto_sim_enabled: bool | None = None
    auto_sim_max_bets_per_day: int | None = None


class ProxyIn(BaseModel):
    """数据源代理设置（行情侧，和下单账号的出口无关）。"""

    enabled: bool = False
    proxy: str = ""


class ProxyPoolFileIn(BaseModel):
    """面板直接编辑下注账号出口 IP 池文件（明文，一行一条）。"""

    text: str = ""


class HarvestIn(BaseModel):
    """抓 token 的参数。定义在模块级 —— 放进 create_app() 会因
    `from __future__ import annotations` 变成前向引用，FastAPI 认不出 body，
    报 "Field required: query.body"。"""

    url: str = ""
    account: str = ""           # 传账号名 → 用该账号的 login_url / 独立 profile
    chrome: str = ""
    timeout: int = 300
    proxy: str = ""


def _harvest_profile_dir(name: str) -> str:
    """每个白标账号用独立 profile（`.tmp/browser_profile_<账号>`），
    避免把 A 家的登录态带进 B 家。默认共享 profile 不动。"""
    import re as _re
    from ..betting.harvest import PROFILE_DIR
    safe = _re.sub(r"[^A-Za-z0-9_.-]", "_", name or "") or "default"
    return str(PROFILE_DIR.parent / ("browser_profile_%s" % safe))


# 新建真实账号时历史上默认填的 api_url；抓到真实 token host 后要自动改掉
LEGACY_DEFAULT_API_URL = "https://api.yvqi4n.com"


def _url_domain(value: str) -> str:
    """取 URL/host 的注册域级别后缀（api.tf-api-rr3h.com → tf-api-rr3h.com）。"""
    from urllib.parse import urlsplit
    s = str(value or "").strip().lower()
    if not s:
        return ""
    if "://" not in s:
        s = "//" + s
    try:
        host = (urlsplit(s).hostname or "").strip(".")
    except Exception:
        return ""
    if not host:
        return ""
    parts = [p for p in host.split(".") if p]
    if len(parts) <= 2:
        return ".".join(parts)
    return ".".join(parts[-2:])


def _norm_path(value: str) -> str:
    try:
        return str(Path(str(value)).expanduser().resolve(strict=False))
    except Exception:
        return str(Path(str(value)).expanduser())


def _cluster_prefix(domain: str) -> str:
    """同一后端的轮换域名前缀：tf-api-rr3h.com / tf-api-76hi.com → tf-api。"""
    d = str(domain or "").lower()
    if not d or "." not in d:
        return ""
    first = d.split(".", 1)[0]
    if "-" not in first:
        return ""
    return first.rsplit("-", 1)[0]


def _infer_account_book(cfg: dict, row: dict, host: str = "",
                        *, include_api: bool = False) -> str:
    """按账号相关信息自动推断属于哪家软庄（sources.books 的 key）。

    优先级：抓到的 token host > token/public-token 文件路径 >
    同登录站的已有账号 > 显式 api_url（仅 include_api=True）。
    只匹配 doowhite 类型的软庄，不匹配 pinnacle 这类锐庄。
    """
    books = ((cfg.get("sources") or {}).get("books") or {})
    soft_books: list[tuple[str, dict, set[str]]] = []
    for name, spec in books.items():
        if not isinstance(spec, dict):
            continue
        if str(spec.get("type") or "") != "doowhite":
            continue
        domains: set[str] = set()
        for key in ("api_v4_url", "origin"):
            d = _url_domain(str(spec.get(key) or ""))
            if d:
                domains.add(d)
        soft_books.append((str(name), spec, domains))
    if not soft_books:
        return ""

    def _match_domain(value: str) -> str:
        dom = _url_domain(value)
        if not dom:
            return ""
        hits = [name for name, _spec, domains in soft_books if dom in domains]
        if len(set(hits)) == 1:
            return hits[0]
        if hits:
            return ""
        # tf-api 这类后端会在多个轮换域名间跳（rr3h/6oad/76hi…）：
        # 同前缀簇视为同一家软庄，避免换个子域就认不出归属。
        prefix = _cluster_prefix(dom)
        if prefix:
            hits = [name for name, _spec, domains in soft_books
                    if any(_cluster_prefix(d) == prefix for d in domains)]
            if len(set(hits)) == 1:
                return hits[0]
        return ""

    # 1) 浏览器实际抓到的 API host（最可靠）
    if host:
        got = _match_domain(host)
        if got:
            return got

    # 2) 账号指向的 token / public-token 文件与哪家软庄共用
    for key in ("token_file", "public_token_file"):
        val = str(row.get(key) or "").strip()
        if not val:
            continue
        target = _norm_path(val)
        hits: set[str] = set()
        for name, spec, _domains in soft_books:
            for sk in ("token_file", "public_token_file"):
                sv = str(spec.get(sk) or "").strip()
                if sv and _norm_path(sv) == target:
                    hits.add(name)
        if len(hits) == 1:
            return next(iter(hits))

    # 3) 同登录站的已有账号（给同一家站新增第二个号时自动继承）
    login_dom = _url_domain(str(row.get("login_url") or ""))
    if login_dom:
        hits = set()
        for r in ((cfg.get("betting") or {}).get("accounts") or []):
            if not isinstance(r, dict) or r is row:
                continue
            b = str(r.get("book") or "").strip()
            if not b:
                continue
            if _url_domain(str(r.get("login_url") or "")) == login_dom:
                hits.add(b)
        if len(hits) == 1:
            return next(iter(hits))

    # 4) 调用方显式填了 api_url 时，按 api_url 域名匹配
    if include_api and row.get("api_url"):
        got = _match_domain(str(row.get("api_url") or ""))
        if got:
            return got
    return ""


def _strip_runtime_fields(cfg: dict) -> None:
    """把只该在内存里存在的字段从配置里剔除。

    `api_url` 由运行时决定（沙盒端口可能退到临时端口），写进配置文件后
    下次启动就是死地址，所有下单都会 Connection refused。
    """
    for row in ((cfg.get("betting") or {}).get("accounts") or []):
        if isinstance(row, dict) and row.get("sandbox", True):
            # 只剥沙盒账号 —— 它们的 api_url 是运行时临时端口
            # 真实账号的 api_url 是用户填的，必须保留
            row.pop("api_url", None)


def create_app(config_path: str | Path | None = None) -> FastAPI:
    cfg, cfg_path = load_config(config_path)
    sources = build_sources(cfg)
    mode = str((cfg.get("sources") or {}).get("mode") or "mock").lower()
    engine = Engine(
        sources=sources,
        strategy=cfg.get("strategy") or {},
        poll_sec=int(cfg.get("local", {}).get("poll_sec") or 5),
        mode=mode,
        books=describe_sources(sources),
        # 这两个以前是配置里的死键（读了不用）。现在真的传给匹配器：
        # 阈值控"多像才算同一场"，team_aliases 补"两家写法不一样"的队名。
        match_threshold=float((cfg.get("matching") or {}).get("threshold") or 0.7),
        team_aliases=cfg.get("team_aliases") or {},
    )

    def _ensure_hop(acc: Any) -> None:
        """确保这个账号的 proxy 真的有监听；端口冲突就退临时端口并把账号改指过去。"""
        from urllib.parse import urlsplit
        from ..betting.proxyfan import make_proxy
        if not getattr(acc, "proxy", ""):
            return
        u = urlsplit(acc.proxy)
        host, port = u.hostname or "127.0.0.1", u.port or 0
        if not _is_loopback(host):
            return                    # 非回环一律不代起（沙盒边界）
        try:
            ps, real_url = make_proxy(host, port)
        except OSError:
            try:
                ps, real_url = make_proxy(host, 0)
            except OSError:
                return
            if account_pool is not None:
                account_pool.replace_account(
                    acc.name,
                    Account(acc.name, acc.token, real_url, acc.api_url,
                            acc.enabled, acc.note))
        proxy_srvs.append(ps)
        import threading
        threading.Thread(target=ps.serve_forever,
                         name="betproxy-%s" % (ps.server_address,),
                         daemon=True).start()

    # ---- 模拟下单沙盒（只绑 127.0.0.1，随 app 起停）
    bet_cfg = cfg.get("betting") or {}
    # 启动时给历史遗留的空 book 账号补一次归属（只按登录站/token 文件等
    # 可靠线索；抓 token 拿到真实 API host 后 harvest_apply 会再补强）
    try:
        _book_backfilled = False
        for _row in (bet_cfg.get("accounts") or []):
            if (isinstance(_row, dict) and not str(_row.get("book") or "").strip()
                    and not bool(_row.get("sandbox", True))):
                _inf = _infer_account_book(cfg, _row, include_api=False)
                if _inf:
                    _row["book"] = _inf
                    _book_backfilled = True
        if _book_backfilled:
            save_config(cfg, cfg_path)
    except Exception:
        pass
    sandbox_on = bool(bet_cfg.get("enabled", False))
    sandbox_srv = None
    proxy_srvs: list[Any] = []
    sandbox_port = int(bet_cfg.get("sandbox_port") or 18080)
    account_pool = None
    bet_pool: BettingPool | None = None
    auto_pool: BettingPool | None = None
    auto_accounts_fp: tuple = ()
    auto_live_pool: BettingPool | None = None
    auto_live_fp: tuple = ()
    auto_stop = threading.Event()
    bet_log: list[dict] = []
    # 最近一次代理池健康检查结果（明文 URL 为 key；本地面板展示用）
    proxy_health_cache: dict[str, dict] = {}
    # 查余额失败日志去重：同一账号同一错误 5 分钟内只打一次
    _bal_err_log: dict[str, tuple[str, float]] = {}
    _bal_lock = threading.Lock()

    # ---- token 健康状态 + 自动重抓队列 --------------------------------
    # 真实账号的 token 可能几小时就失效。401 时标记 invalid 并排队自动
    # 重抓（无头登录优先，失败自动落到远程浏览器）；另有一个定时检查
    # 线程每 token_check_sec 秒验证一次，避免等到下注时才发现失效。
    _token_lock = threading.RLock()
    _token_cv = threading.Condition(_token_lock)
    _token_runtime: dict[str, dict[str, Any]] = {}
    _auto_queue: list[str] = []
    _auto_pending: set[str] = set()
    _auto_running: set[str] = set()
    # 用户取消/手动抓取后暂停自动重抓一段时间，避免自动队列立刻抢走
    # HarvestSession 单例、把用户手动点抓 token 顶成 busy
    _auto_pause_until = 0.0

    def _token_auto_max_attempts() -> int:
        v = bet_cfg.get("token_auto_max_attempts")
        return 3 if v is None else max(1, int(v))

    def _token_auto_pause_interval() -> int:
        v = bet_cfg.get("token_auto_pause_sec")
        return 600 if v is None else max(0, int(v))

    def _pause_auto_refresh() -> None:
        nonlocal _auto_pause_until
        sec = _token_auto_pause_interval()
        with _token_cv:
            _auto_pause_until = max(_auto_pause_until, time.time() + sec)
            _auto_queue.clear()
            _auto_pending.clear()
            _token_cv.notify_all()
        if sec:
            log.info("自动重抓已暂停 %d 秒（手动抓取优先）", sec)

    def _token_auto_paused() -> bool:
        with _token_cv:
            return time.time() < _auto_pause_until

    def _token_auto_canceled(name: str) -> None:
        """用户手动取消自动重抓：不计失败次数，暂停结束后再允许自动重试。"""
        now = time.time()
        with _token_cv:
            st = _token_runtime.get(name)
            if st is None or st.get("state") == "ok":
                return
            st["state"] = "invalid"
            st["msg"] = "已手动取消自动重抓，请手动点抓token"
            st["checked_at"] = now
            st["attempts"] = max(0, int(st.get("attempts") or 1) - 1)
            st["next_try"] = now + _token_auto_pause_interval()

    def _token_check_interval() -> int:
        v = bet_cfg.get("token_check_sec")
        return 300 if v is None else max(30, int(v))

    def _token_runtime_snapshot(name: str) -> dict[str, Any]:
        with _token_lock:
            st = _token_runtime.get(name)
            return dict(st) if st else {}

    def _token_status_for(name: str) -> str:
        with _token_lock:
            st = _token_runtime.get(name) or {}
            return str(st.get("state") or "")

    def _token_msg_for(name: str) -> str:
        with _token_lock:
            st = _token_runtime.get(name) or {}
            return str(st.get("msg") or "")

    def _token_blocked(name: str) -> bool:
        with _token_lock:
            st = _token_runtime.get(name) or {}
            return st.get("state") in ("invalid", "refreshing")

    def _mark_token_ok(name: str) -> None:
        now = time.time()
        recovered = False
        with _token_cv:
            prev = _token_runtime.get(name)
            if prev and prev.get("state") != "ok":
                recovered = True
            _token_runtime[name] = {
                "state": "ok", "msg": "", "checked_at": now,
                "since": 0.0, "attempts": 0, "last_attempt": 0.0,
                "next_try": 0.0,
            }
            # 已经恢复有效，队列里残留的同名任务不再需要
            if name in _auto_pending:
                _auto_pending.discard(name)
                _auto_queue[:] = [x for x in _auto_queue if x != name]
        if recovered:
            log.info("token 已恢复有效 账号=%s", name)

    def _mark_token_invalid(name: str, reason: str = "token 失效（401）") -> None:
        """标记真实账号 token 失效，并在满足冷却/次数条件时排队重抓。"""
        if account_pool is None:
            return
        try:
            acc = account_pool.get(name)
        except AccountPoolError:
            return
        if acc.sandbox or not acc.enabled or name in _ps3838_names():
            return
        now = time.time()
        log_msg = ""
        wake = False
        with _token_cv:
            paused = now < _auto_pause_until
            st = _token_runtime.get(name)
            if st is None or st.get("state") == "ok":
                st = {
                    "state": "invalid",
                    "msg": reason + ("（自动重抓已暂停）" if paused else ""),
                    "checked_at": now,
                    "since": now, "attempts": 0, "last_attempt": 0.0,
                    "next_try": 0.0,
                }
                _token_runtime[name] = st
                log_msg = ("token 失效 账号=%s: %s（自动重抓已暂停，"
                           "请手动点抓token）" % (name, reason)
                           if paused else
                           "token 失效 账号=%s: %s（将自动重抓）"
                           % (name, reason))
            else:
                # invalid / refreshing：不重复计一次失败；已经重抓失败过时
                # 保留失败原因（含下次重试时间），别被后续 401 覆盖掉。
                st["checked_at"] = now
                if not int(st.get("attempts") or 0):
                    st["msg"] = reason + ("（自动重抓已暂停）" if paused else "")
            max_attempts = _token_auto_max_attempts()
            if (not paused
                    and st.get("state") == "invalid"
                    and name not in _auto_pending
                    and name not in _auto_running
                    and int(st.get("attempts") or 0) < max_attempts
                    and now >= float(st.get("next_try") or 0.0)):
                _auto_pending.add(name)
                _auto_queue.append(name)
                wake = True
            if wake:
                _token_cv.notify_all()
        if log_msg:
            log.warning(log_msg)

    def _is_token_failure(status: Any, msg: Any) -> bool:
        """站点响应是否明确表示 token 失效（401 / Invalid token）。"""
        try:
            if int(status or 0) == 401:
                return True
        except (TypeError, ValueError):
            pass
        low = str(msg or "").lower()
        return any(k in low for k in (
            "invalid token", "token 失效", "token expired",
            "unauthorized", "invalid authorization"))

    def _token_auto_failed(name: str, msg: str) -> None:
        """一次自动重抓失败：记录冷却时间，连续失败到上限后等用户手动。"""
        now = time.time()
        delay = 0
        attempts = 0
        with _token_cv:
            st = _token_runtime.get(name)
            if st is None or st.get("state") == "ok":
                return
            st["state"] = "invalid"
            st["msg"] = msg
            st["checked_at"] = now
            attempts = int(st.get("attempts") or 1)
            max_attempts = _token_auto_max_attempts()
            if attempts >= max_attempts:
                st["next_try"] = 0.0
            else:
                delay = min(1800, 300 * (2 ** max(0, attempts - 1)))
                st["next_try"] = now + delay
        if delay:
            log.warning("token 自动重抓失败 账号=%s: %s（%d 分钟后重试）",
                        name, msg, max(1, delay // 60))
        else:
            log.warning("token 自动重抓失败 账号=%s: %s（已连续失败 %d 次，"
                        "请手动点抓token）", name, msg, attempts)

    # 下单明细落盘：面板「下单记录」读的是这份 JSONL，重启不丢。
    # 路径可用 betting.record_file 覆盖；默认 data/bet_records/bets.jsonl。
    from ..betting.recorder import Recorder
    rec_path = str(bet_cfg.get("record_file") or "data/bet_records/bets.jsonl")
    rec_enabled = bool(bet_cfg.get("record", True))
    if not Path(rec_path).is_absolute():
        rec_path = str(project_root() / rec_path)
    bet_recorder = Recorder(rec_path, enabled=rec_enabled and sandbox_on)

    # 已结算注单结果落盘缓存：查询成功一次后永久保留，后续直接复用展示。
    # 默认与下单记录同目录的 settlements.json，可用 betting.settlement_file 覆盖。
    from ..betting.transactions import SettlementCache
    settle_path = bet_cfg.get("settlement_file")
    if settle_path:
        settle_path = Path(str(settle_path)).expanduser()
        if not settle_path.is_absolute():
            settle_path = project_root() / settle_path
    else:
        settle_path = bet_recorder.path.with_name("settlements.json")
    settlement_cache = SettlementCache(settle_path)
    # 已打过日志的待结算注单（避免每次刷新都重复打）
    seen_pending_tickets: set[str] = set()

    # 真实下单的运行时开关：默认关；面板勾选后把状态写入
    # betting.live_switch_on，重启时满足安全条件会恢复。
    live_switch: dict[str, Any] = {"on": False, "at": 0.0, "by": ""}

    def _live_max_day() -> int:
        """每日真实下注笔数上限；0 = 不限。由用户在面板里设定。"""
        v = bet_cfg.get("live_max_bets_per_day")
        return 20 if v is None else max(0, int(v))

    def _live_max_stake() -> float:
        """单注上限；0 = 不限（手动下注，不做金额封顶）。"""
        v = bet_cfg.get("live_max_stake")
        return 0.0 if v is None else max(0.0, float(v))

    def _auto_max_day() -> int:
        """每日自动模拟下注成功笔数上限；0 = 不限。"""
        v = bet_cfg.get("auto_sim_max_bets_per_day")
        return 0 if v is None else max(0, int(v))

    def _ps3838_names() -> set[str]:
        """面板里配的平博（PS3838）账号名：只做行情源，不参与下注/余额。"""
        from ..sources.factory import _is_ps3838_account
        return {str(r.get("name") or "")
                for r in (bet_cfg.get("accounts") or [])
                if isinstance(r, dict) and _is_ps3838_account(r)}

    def _has_ps3838_session(name: str) -> bool:
        from ..sources import ps3838 as _ps
        return bool(_ps.load_session(_ps.session_path(name)).get("headers"))

    def _live_real_accounts() -> list[Any]:
        """可参与真实下注的账号：启用、真实、非平博行情号。"""
        ps_names = _ps3838_names()
        return [a for a in (account_pool.all() if account_pool else [])
                if a.enabled and not a.sandbox and a.name not in ps_names]

    def _persist_live_switch(on: bool) -> bool:
        bet_cfg["live_switch_on"] = bool(on)
        try:
            _strip_runtime_fields(cfg)
            save_config(cfg, cfg_path)
            return True
        except Exception as e:
            log.warning("保存真实模式开关失败: %s", e)
            return False

    def _restore_live_switch() -> None:
        """重启后恢复面板勾选的真实模式（需 config 允许且有真实账号）。"""
        if not bool(bet_cfg.get("live_switch_on", False)):
            return
        if not bool(bet_cfg.get("live_enabled", False)):
            log.warning("上次真实模式为开启，但 config.yaml 的 live_enabled "
                        "不是 true，保持关闭")
            return
        real = _live_real_accounts()
        if not real:
            log.warning("上次真实模式为开启，但没有可用的真实账号，保持关闭")
            return
        live_switch.update(on=True, at=time.time(), by="重启恢复")
        log.warning("真实下注开关: 已恢复上次开启状态（账号=%s）",
                    ",".join(a.name for a in real))

    def _auto_state() -> dict:
        recs = bet_recorder.orders(limit=2000)
        ps_names = _ps3838_names()
        enabled = [a for a in (account_pool.all() if account_pool else [])
                   if a.enabled and a.name not in ps_names]
        return {
            "enabled": bool(bet_cfg.get("auto_sim_enabled", False)),
            "max_per_day": _auto_max_day(),
            "today": sandbox_today_count(recs),
            # 所有启用账号都会参与模拟（真实账号只走本地模拟盘，不花真钱）
            "accounts": [a.name for a in enabled],
            "sandbox_accounts": [a.name for a in enabled if a.sandbox],
            "real_accounts": [a.name for a in enabled if not a.sandbox],
        }

    def _opp_soft_book(opp: dict) -> str:
        for leg in (opp.get("legs") or []):
            if not isinstance(leg, dict):
                continue
            b = str(leg.get("book") or "")
            if b and b != SHARP_BOOK:
                return b
        return str(opp.get("book") or "")

    def _auto_sim_loop() -> None:
        """后台自动模拟：每个启用账号（沙盒 + 真实）都只打本地模拟盘。

        真实账号会被替换成「本地沙盒替身」下单，再同步统计回原账号；
        永远不会向真实站点发请求，也不动真钱。
        """
        nonlocal auto_pool, auto_accounts_fp
        from ..betting import BetRequest
        seen_by_account: dict[str, set[str]] = {}
        logged_rej: set[str] = set()
        day = ""
        limit_logged = ""
        while not auto_stop.wait(2.0):
            if not sandbox_on or account_pool is None:
                continue
            if not bool(bet_cfg.get("auto_sim_enabled", False)):
                continue
            try:
                today = time.strftime("%Y-%m-%d")
                if today != day:
                    seen_by_account.clear()
                    logged_rej.clear()
                    day = today
                opps = engine.snapshot.opportunities or []
                if not opps:
                    continue
                ps_names = _ps3838_names()
                accounts = [a for a in account_pool.all()
                            if a.enabled and a.name not in ps_names]
                if not accounts:
                    continue
                recs = bet_recorder.orders(limit=2000)
                limit = _auto_max_day()
                remaining: int | None = None
                if limit > 0:
                    remaining = max(0, limit - sandbox_today_count(recs, today))
                    if remaining <= 0:
                        if limit_logged != today:
                            log.info("自动模拟已达今日上限 %d 笔，今日不再下单",
                                     limit)
                            limit_logged = today
                        continue
                recs_by_acc: dict[str, list[dict]] = {}
                for r in recs:
                    recs_by_acc.setdefault(str(r.get("account") or ""), []).append(r)

                fp = tuple(
                    (a.name, a.token, a.proxy, a.api_url, a.enabled, a.sandbox,
                     a.book, a.username, a.public_token, a.login_url)
                    for a in accounts
                )
                if auto_pool is None or fp != auto_accounts_fp:
                    if auto_pool is not None:
                        try:
                            auto_pool.close()
                        except Exception:
                            pass
                    paper = [_paper_sim_account(a, sandbox_port)
                             for a in accounts]
                    auto_pool = BettingPool(
                        AccountPool(paper, allow_shared_proxy=True),
                        PoolConfig(
                            max_workers=1,
                            timeout=float(bet_cfg.get("timeout") or 10),
                            live_enabled=False,
                        ),
                        recorder=bet_recorder)
                    auto_accounts_fp = fp

                for acc in accounts:
                    if remaining == 0:
                        break
                    if _token_blocked(acc.name):
                        continue
                    acc_opps = opps
                    if acc.book:
                        acc_opps = [o for o in opps
                                    if _opp_soft_book(o) == acc.book]
                    if not acc_opps:
                        continue
                    acc_seen = seen_by_account.setdefault(acc.name, set())
                    acc_recs = recs_by_acc.get(acc.name, [])
                    strat = engine.strategy
                    bal_for_guard = (_account_balance_value(acc)
                                     if has_balance_limits(strat) else None)
                    rej: list[dict] = []
                    plans = pick_auto_bets(
                        acc_opps,
                        records=acc_recs,
                        seen=acc_seen,
                        max_today=0,
                        today=today,
                        strategy=strat,
                        all_records=acc_recs,
                        data_age=_snapshot_data_age(),
                        account_balance=bal_for_guard,
                        rejections=rej,
                    )
                    for rj in rej:
                        reason = str(rj.get("reason") or "")
                        norm = re.sub(r"[0-9]+(?:\.[0-9]+)?", "#", reason)
                        rk = "%s|%s|%s" % (
                            acc.name, rj.get("key") or rj.get("id") or "", norm)
                        if rk in logged_rej:
                            continue
                        logged_rej.add(rk)
                        log.info(
                            "自动模拟未下单 %s: %s | %s | %s @ %s | 收益 %.2f%%",
                            acc.name, reason, rj.get("match") or "-",
                            rj.get("outcome_name") or rj.get("selection") or "-",
                            rj.get("odds"),
                            float(rj.get("profit_pct") or 0.0))
                    for plan in plans:
                        if remaining == 0:
                            break
                        req = BetRequest(
                            account=acc.name,
                            market_id=plan.market_id,
                            odds=plan.odds,
                            amount=plan.amount,
                            selection=plan.selection,
                            hedge_odds=plan.hedge_odds,
                            match=plan.match,
                            market_label=plan.market_label,
                            outcome_name=plan.outcome_name,
                            event_id=plan.event_id,
                            # 本地模拟请求与真实下注用同一套 body/头，保证变量；
                            # 真实账号的日志仍保留其原出口信息。
                            real_shape=True,
                            source_proxy=acc.proxy if not acc.sandbox else "",
                            origin="auto_sim",
                        )
                        # 和真实自动下注保持一致：先查余额，不足/查询失败时不发模拟请求，
                        # 但也写一条失败记录到下单记录里。
                        shortfall = ""
                        try:
                            shortfall = _balance_shortfall(acc, plan.amount)
                        except Exception as e:
                            shortfall = "余额查询异常：%s: %s" % (
                                type(e).__name__, e)
                        if shortfall:
                            log.warning("自动模拟跳过 %s: %s | %s | %s @ %.2f",
                                        acc.name, shortfall, plan.match,
                                        plan.outcome_name, plan.odds)
                            try:
                                auto_pool.record_rejected(req, shortfall)
                            except Exception:
                                pass
                            if _token_blocked(acc.name):
                                break
                            acc_seen.add(plan.key)
                            continue
                        try:
                            res = auto_pool.place(req)
                            account_pool.record(
                                acc.name, ok=res.ok,
                                proxy_seen=_proxy_identity(acc.proxy),
                                thread=res.thread)
                            bet_id = res.parsed.bet_id if res.parsed else None
                            if res.ok:
                                log.info("自动模拟 %s: %s | %s @ %.2f 注 %.2f 单号 %s",
                                         acc.name, plan.match, plan.outcome_name,
                                         plan.odds, plan.amount, bet_id)
                            else:
                                log.warning(
                                    "自动模拟失败 %s: %s | %s @ %.2f 注 %.2f | HTTP %s %s",
                                    acc.name, plan.match, plan.outcome_name,
                                    plan.odds, plan.amount, res.status,
                                    (res.msg or "")[:200])
                        except Exception:
                            log.exception("自动模拟下单异常 %s: %s",
                                          acc.name, plan.match)
                        acc_seen.add(plan.key)
                        if remaining is not None:
                            remaining -= 1
            except Exception:
                log.exception("自动模拟循环异常")

    def _auto_live_loop() -> None:
        """真实模式（面板勾选）打开后：真实账号对满足策略的赛事真实下注。

        默认关闭；不勾选真实模式时这里什么都不做。每笔（含余额不足失败）
        都写入下单记录；同一账号同一 market_id|selection 当天只尝试一次。
        """
        nonlocal auto_live_pool, auto_live_fp
        from ..betting import BetRequest
        seen_by_account: dict[str, set[str]] = {}
        logged_rej: set[str] = set()
        day = ""
        while not auto_stop.wait(2.0):
            if not sandbox_on or account_pool is None:
                continue
            if not live_switch["on"] or not bool(bet_cfg.get("live_enabled", False)):
                continue
            try:
                today = time.strftime("%Y-%m-%d")
                if today != day:
                    seen_by_account.clear()
                    logged_rej.clear()
                    day = today
                opps = engine.snapshot.opportunities or []
                if not opps:
                    continue
                ps_names = _ps3838_names()
                accounts = [a for a in account_pool.all()
                            if a.enabled and not a.sandbox
                            and a.name not in ps_names]
                if not accounts:
                    continue
                recs = bet_recorder.orders(limit=2000)
                recs_by_acc: dict[str, list[dict]] = {}
                for r in recs:
                    recs_by_acc.setdefault(str(r.get("account") or ""), []).append(r)

                fp = (
                    bool(live_switch["on"]),
                    _live_max_day(), _live_max_stake(),
                    float(bet_cfg.get("timeout") or 10),
                    tuple(
                        (a.name, a.token, a.proxy, a.api_url, a.enabled,
                         a.sandbox, a.book, a.username, a.public_token,
                         a.login_url)
                        for a in accounts
                    ),
                )
                if auto_live_pool is None or fp != auto_live_fp:
                    if auto_live_pool is not None:
                        try:
                            auto_live_pool.close()
                        except Exception:
                            pass
                    auto_live_pool = BettingPool(
                        account_pool,
                        PoolConfig(
                            # 0 = 按本批账号数自动并发；同账号仍由 place_all 串行
                            max_workers=0,
                            timeout=float(bet_cfg.get("timeout") or 10),
                            live_enabled=True,
                            live_max_stake=_live_max_stake(),
                            live_max_bets_per_day=_live_max_day(),
                        ),
                        recorder=bet_recorder)
                    auto_live_fp = fp

                strat = engine.strategy
                need_bal_guard = has_balance_limits(strat)
                contexts: list[dict[str, Any]] = []
                for acc in accounts:
                    if not live_switch["on"]:
                        break
                    # token 已失效 / 正在自动重抓：本轮完全跳过，避免拿着
                    # 失效 token 反复发真实下单请求；刷新成功后下一轮重试。
                    if _token_blocked(acc.name):
                        continue
                    acc_opps = opps
                    if acc.book:
                        acc_opps = [o for o in opps
                                    if _opp_soft_book(o) == acc.book]
                    if not acc_opps:
                        continue
                    contexts.append({
                        "acc": acc,
                        "opps": acc_opps,
                        "seen": seen_by_account.setdefault(acc.name, set()),
                        "recs": recs_by_acc.get(acc.name, []),
                    })
                if not contexts:
                    continue

                # 先并发查一遍余额（需要余额门槛的策略在选单前就要用；
                # 其余账号等选单后有 plan 再查，避免空转查余额）
                balances: dict[str, dict] = {}
                if need_bal_guard:
                    balances.update(_query_balances_parallel(
                        [c["acc"] for c in contexts]))

                planned: list[dict[str, Any]] = []
                for ctx in contexts:
                    acc = ctx["acc"]
                    bal_for_guard = None
                    if need_bal_guard:
                        b = balances.get(acc.name) or {}
                        if b.get("ok") and b.get("balance") is not None:
                            try:
                                bal_for_guard = float(b.get("balance"))
                            except (TypeError, ValueError):
                                bal_for_guard = None
                    rej: list[dict] = []
                    plans = pick_auto_bets(
                        ctx["opps"],
                        records=ctx["recs"],
                        seen=ctx["seen"],
                        max_today=0,
                        today=today,
                        sandbox=False,
                        strategy=strat,
                        all_records=ctx["recs"],
                        data_age=_snapshot_data_age(),
                        account_balance=bal_for_guard,
                        rejections=rej,
                    )
                    for rj in rej:
                        reason = str(rj.get("reason") or "")
                        norm = re.sub(r"[0-9]+(?:\.[0-9]+)?", "#", reason)
                        rk = "%s|%s|%s" % (
                            acc.name, rj.get("key") or rj.get("id") or "", norm)
                        if rk in logged_rej:
                            continue
                        logged_rej.add(rk)
                        log.info(
                            "真实自动下注未下单 %s: %s | %s | %s @ %s | 收益 %.2f%%",
                            acc.name, reason, rj.get("match") or "-",
                            rj.get("outcome_name") or rj.get("selection") or "-",
                            rj.get("odds"),
                            float(rj.get("profit_pct") or 0.0))
                    for plan in plans:
                        planned.append({"acc": acc, "plan": plan,
                                        "seen": ctx["seen"]})
                if not planned:
                    continue

                # 每个账号每轮只查一次余额；多个账号并发查
                missing_bal: list[Account] = []
                missing_names: set[str] = set()
                for item in planned:
                    name = item["acc"].name
                    if name in balances or name in missing_names:
                        continue
                    missing_names.add(name)
                    missing_bal.append(item["acc"])
                if missing_bal:
                    balances.update(_query_balances_parallel(missing_bal))

                req_meta: list[dict[str, Any]] = []
                blocked_in_round: set[str] = set()
                for item in planned:
                    if not live_switch["on"]:
                        break
                    acc = item["acc"]
                    plan = item["plan"]
                    seen = item["seen"]
                    if acc.name in blocked_in_round:
                        continue
                    req = BetRequest(
                        account=acc.name,
                        market_id=plan.market_id,
                        odds=plan.odds,
                        amount=plan.amount,
                        selection=plan.selection,
                        hedge_odds=plan.hedge_odds,
                        match=plan.match,
                        market_label=plan.market_label,
                        outcome_name=plan.outcome_name,
                        event_id=plan.event_id,
                        origin="auto_live",
                    )
                    # 余额预检：不足/查询失败时也记一条失败单，不静默跳过
                    shortfall = ""
                    try:
                        shortfall = _shortfall_from_balance(
                            balances.get(acc.name) or {}, plan.amount)
                    except Exception as e:
                        shortfall = "余额查询异常：%s: %s" % (
                            type(e).__name__, e)
                    if shortfall:
                        log.warning("真实自动下注跳过 %s: %s | %s | %s @ %.2f",
                                    acc.name, shortfall, plan.match,
                                    plan.outcome_name, plan.odds)
                        try:
                            auto_live_pool.record_rejected(req, shortfall)
                        except Exception:
                            pass
                        if _token_blocked(acc.name):
                            # token 失效：不记 seen，刷新成功后同一机会还能再试
                            blocked_in_round.add(acc.name)
                        else:
                            seen.add(plan.key)
                        continue
                    req_meta.append({"acc": acc, "plan": plan,
                                     "seen": seen, "req": req})
                if not req_meta or not live_switch["on"]:
                    continue

                # 每日真实笔数上限：并发前先按剩余名额截断，避免多线程同时
                # 读到同一个旧计数而超额。
                limit = _live_max_day()
                if limit > 0:
                    today_real = 0
                    for r in recs:
                        if not r.get("parsed_ok"):
                            continue
                        if not str(r.get("time", "")).startswith(today):
                            continue
                        if (r.get("detail") or {}).get("sandbox") is False:
                            today_real += 1
                    remaining = max(0, limit - today_real)
                    if len(req_meta) > remaining:
                        overflow = req_meta[remaining:]
                        req_meta = req_meta[:remaining]
                        for m in overflow:
                            log.warning(
                                "真实自动下注跳过 %s: 今天真实下注已达 %d 笔上限",
                                m["acc"].name, limit)
                            try:
                                auto_live_pool.record_rejected(
                                    m["req"],
                                    "今天真实下注已达 %d 笔上限" % limit)
                            except Exception:
                                pass
                            m["seen"].add(m["plan"].key)
                    if not req_meta:
                        continue

                reqs = [m["req"] for m in req_meta]
                pending_by_acc: dict[str, list[dict[str, Any]]] = {}
                for m in req_meta:
                    pending_by_acc.setdefault(m["acc"].name, []).append(m)

                try:
                    results = auto_live_pool.place_all(reqs)
                except Exception as e:
                    log.exception("真实自动下注批量异常")
                    for m in req_meta:
                        try:
                            auto_live_pool.record_rejected(
                                m["req"], "%s: %s" % (type(e).__name__, e))
                        except Exception:
                            pass
                        if not _token_blocked(m["acc"].name):
                            m["seen"].add(m["plan"].key)
                    continue

                # place_all 按账号分组并发；同一账号内结果顺序与提交一致
                results_by_acc: dict[str, list[Any]] = {}
                for res in results:
                    results_by_acc.setdefault(res.account, []).append(res)
                for acc_name, metas in pending_by_acc.items():
                    res_list = results_by_acc.get(acc_name) or []
                    for meta, res in zip(metas, res_list):
                        acc = meta["acc"]
                        plan = meta["plan"]
                        seen = meta["seen"]
                        bet_id = res.parsed.bet_id if res.parsed else None
                        if res.ok:
                            log.info("真实自动下注 %s: %s | %s @ %.2f 注 %.2f 单号 %s",
                                     acc.name, plan.match, plan.outcome_name,
                                     plan.odds, plan.amount, bet_id)
                        else:
                            log.warning(
                                "真实自动下注失败 %s: %s | %s @ %.2f 注 %.2f | HTTP %s %s",
                                acc.name, plan.match, plan.outcome_name,
                                plan.odds, plan.amount, res.status,
                                (res.msg or "")[:200])
                            if _is_token_failure(res.status, res.msg):
                                _mark_token_invalid(
                                    acc.name,
                                    "下注返回 401: %s" % (res.msg or "")[:100])
                                # token 失效：不记 seen，刷新成功后同一机会还能再试
                                continue
                        seen.add(plan.key)
            except Exception:
                log.exception("真实自动下注循环异常")

    if sandbox_on:
        try:
            sandbox_srv = make_server("127.0.0.1", sandbox_port)
        except OSError as e:
            import logging
            logging.getLogger("oddsarb.web").warning(
                "端口 %s 被占用（%s），改用临时端口", sandbox_port, e)
            try:
                sandbox_srv = make_server("127.0.0.1", 0)
            except OSError:
                sandbox_on = False
                sandbox_srv = None
        if sandbox_srv is not None:
            sandbox_port = sandbox_srv.server_address[1]
        if sandbox_srv is not None:
            # 账号的 api_url **一律**指向运行时真实的沙盒端口。
            # 不能读配置里存的值 —— 沙盒端口冲突时会退到临时端口，
            # 写回配置的临时端口下次启动就是死的，下单全部 Connection refused。
            for acc in (bet_cfg.get("accounts") or []):
                if isinstance(acc, dict) and acc.get("sandbox", True):
                    acc["api_url"] = "http://127.0.0.1:%d" % sandbox_port
            try:
                account_pool = load_accounts(cfg)
            except AccountPoolError:
                account_pool = None
            # 把每个账号的 proxy 变成真的监听（回环上的假代理），否则下单全是
            # Connection refused。端口用配置里写的那个。
            for acc in (account_pool.all() if account_pool else []):
                _ensure_hop(acc)

    if sandbox_on and account_pool is not None:
        _restore_live_switch()

    def _log_balance_error(name: str, msg: str) -> None:
        now = time.time()
        with _bal_lock:
            prev = _bal_err_log.get(name)
            if prev and prev[0] == msg and now - prev[1] < 300:
                _bal_err_log[name] = (msg, now)
                return
            _bal_err_log[name] = (msg, now)
        log.warning("查余额失败 %s: %s", name, msg)

    def _query_balance(acc: Account) -> dict:
        """查一个账号的余额并写回运行期统计（启动刷新和面板按钮共用）。"""
        if not acc.token:
            _log_balance_error(acc.name, "账号没有 token —— 先抓 token 才能查余额")
            return {"ok": False, "name": acc.name,
                    "msg": "账号 %s 没有 token —— 先抓 token 才能查余额" % acc.name,
                    "balance": None}
        base = acc.api_url or ""
        if not base:
            _log_balance_error(acc.name, "账号没有 api_url")
            return {"ok": False, "name": acc.name,
                    "msg": "账号 %s 没有 api_url" % acc.name, "balance": None}
        is_local = base.startswith(("http://127.", "http://localhost",
                                    "http://[::1]"))
        note = "沙盒" if (acc.sandbox or is_local) else "真实站点"
        last_err: Exception | None = None
        r = None
        for attempt in range(2):
            try:
                with httpx.Client(base_url=base, proxy=acc.proxy or None,
                                  timeout=15, trust_env=False) as c:
                    r = c.get("/api/game-client/v8/wallet/",
                              headers={"Authorization": "Token " + acc.token})
                break
            except (httpx.TimeoutException, httpx.TransportError) as e:
                last_err = e
                if attempt == 0:
                    time.sleep(0.5)
                    continue
            except Exception as e:
                last_err = e
                break
        if r is None:
            assert last_err is not None
            _log_balance_error(
                acc.name, "%s: %s" % (type(last_err).__name__, last_err))
            return {"ok": False, "name": acc.name,
                    "msg": "%s: %s" % (type(last_err).__name__, last_err),
                    "balance": None}
        if r.status_code == 401:
            _log_balance_error(acc.name, "token 失效（401）")
            _mark_token_invalid(acc.name, "token 失效（401）")
            return {"ok": False, "name": acc.name, "msg": "token 失效（401）",
                    "balance": None}
        if r.status_code != 200:
            _log_balance_error(
                acc.name, "HTTP %d: %s" % (r.status_code, r.text[:100]))
            return {"ok": False, "name": acc.name,
                    "msg": "HTTP %d: %s" % (r.status_code, r.text[:100]),
                    "balance": None}
        try:
            data = r.json()
        except Exception as e:
            _log_balance_error(acc.name, "%s: %s" % (type(e).__name__, e))
            return {"ok": False, "name": acc.name,
                    "msg": "%s: %s" % (type(e).__name__, e), "balance": None}
        with _bal_lock:
            recovered = _bal_err_log.pop(acc.name, None) is not None
        if not acc.sandbox and acc.name not in _ps3838_names():
            _mark_token_ok(acc.name)
        if recovered:
            log.info("余额查询恢复 %s: %s %s", acc.name,
                     data.get("balance"), data.get("currency") or "")
        bal = {"ok": True, "name": acc.name,
               "balance": data.get("balance"),
               "currency": data.get("currency"),
               "source": note, "api_url": base}
        if account_pool is not None:
            st = account_pool.stats(acc.name)
            st.balance = data.get("balance")
            st.currency = data.get("currency") or ""
        return bal

    def _shortfall_from_balance(bal: dict, amount: float) -> str:
        """根据已查到的余额判断是否不足/查询失败；返回空串表示可下注。"""
        if not bal.get("ok"):
            return "余额查询失败：%s" % (bal.get("msg") or "未知")
        have: float | None = None
        if bal.get("balance") is not None:
            try:
                have = float(bal.get("balance"))
            except (TypeError, ValueError):
                have = None
        if have is not None and have + 1e-9 < float(amount):
            return "余额不足：当前余额 %.2f %s，需要 %.2f" % (
                have, str(bal.get("currency") or "").strip(), float(amount))
        return ""

    def _balance_shortfall(acc: Account, amount: float) -> str:
        """查真实/沙盒余额；余额不足或查询失败时返回提示文案，否则返回空串。

        以前查询失败（含 401 token 失效）返回空串会被当成「余额未知可以
        继续下注」，导致失效 token 仍被真实自动下注请求。现在失败一律拦截。
        """
        bal: dict = {}
        try:
            bal = _query_balance(acc)
        except Exception as e:
            bal = {"ok": False, "msg": "%s: %s" % (type(e).__name__, e)}
        return _shortfall_from_balance(bal, amount)

    def _query_balances_parallel(accounts: list[Account]) -> dict[str, dict]:
        """并发查多个账号余额；每个账号仍各自独立 HTTP 请求。"""
        if not accounts:
            return {}
        if len(accounts) == 1:
            acc = accounts[0]
            try:
                return {acc.name: _query_balance(acc)}
            except Exception as e:
                return {acc.name: {"ok": False, "name": acc.name,
                                   "msg": "%s: %s" % (type(e).__name__, e),
                                   "balance": None}}
        out: dict[str, dict] = {}
        with ThreadPoolExecutor(max_workers=len(accounts),
                                thread_name_prefix="balchk") as ex:
            futs = {ex.submit(_query_balance, acc): acc for acc in accounts}
            for fut, acc in futs.items():
                try:
                    out[acc.name] = fut.result()
                except Exception as e:
                    out[acc.name] = {
                        "ok": False, "name": acc.name,
                        "msg": "%s: %s" % (type(e).__name__, e),
                        "balance": None,
                    }
        return out

    def _snapshot_data_age() -> float | None:
        """当前行情快照距今多少秒；还没拿到第一轮数据时返回 None（不拦）。"""
        try:
            ts = float(getattr(engine.snapshot, "updated_ts", 0.0) or 0.0)
        except (TypeError, ValueError):
            ts = 0.0
        if ts <= 0:
            return None
        return max(0.0, time.time() - ts)

    def _account_balance_value(acc: Account) -> float | None:
        """查账户余额，返回浮点数；查询失败返回 None（风控据此拒绝）。"""
        try:
            bal = _query_balance(acc)
        except Exception:
            return None
        if not bal.get("ok") or bal.get("balance") is None:
            return None
        try:
            return float(bal.get("balance"))
        except (TypeError, ValueError):
            return None

    def _manual_guard(acc: Account, body: BetIn) -> str:
        """手动下注前的统一风控（和自动下注共用 guards.guard_bet）。"""
        recs = bet_recorder.orders(limit=2000)
        acc_recs = [r for r in recs if str(r.get("account") or "") == acc.name]
        strat = engine.strategy
        bal = (_account_balance_value(acc)
               if has_balance_limits(strat) else None)
        return guard_bet(
            strat,
            odds=body.odds,
            pin_odds=body.pin_opp_odds,
            amount=body.amount,
            data_age=_snapshot_data_age(),
            live=bool(body.match_live),
            account_balance=bal,
            records=acc_recs,
            all_records=acc_recs,
            market_id=body.market_id,
            selection=body.selection,
            match=body.match,
            market_label=body.market_label,
            event_id=body.event_id,
            sandbox=bool(acc.sandbox),
        )

    def _refresh_balances_on_startup() -> None:
        """启动后在后台把所有可查账号的余额刷一遍，避免账号卡片一直灰着。"""
        if account_pool is None:
            return
        # 让沙盒 / 假代理线程先真正开始监听
        time.sleep(0.4)
        ps_names = _ps3838_names()
        for acc in account_pool.all():
            if acc.name in ps_names:
                continue          # 平博账号只用于行情，不查余额
            if acc.enabled and acc.token and acc.api_url:
                try:
                    bal = _query_balance(acc)
                    if bal.get("ok"):
                        log.info("启动余额 %s: %s %s", acc.name,
                                 bal.get("balance"), bal.get("currency") or "")
                except Exception:
                    log.exception("启动余额刷新异常 %s", acc.name)
            elif acc.enabled:
                log.warning("账号 %s 未配置 token 或 api_url，跳过余额查询", acc.name)

    # ------------------------------------------------------------ token 定时检查 / 自动重抓

    def _harvest_params(acct_name: str, url: str = "",
                        proxy: str = "") -> dict[str, Any]:
        """构造抓 token 参数：手动「抓token」和自动重抓共用同一套逻辑。"""
        from ..sources.factory import fetch_proxy
        login_url = ""
        profile_dir = None
        username = password = ""
        if acct_name:
            rows = bet_cfg.get("accounts") or []
            row = next((r for r in rows
                        if isinstance(r, dict) and r.get("name") == acct_name), None)
            if row:
                login_url = str(row.get("login_url") or "").strip()
                if login_url:
                    profile_dir = _harvest_profile_dir(acct_name)
            # 保存过的账号密码用来自动填表（只在内存里传给抓取会话）
            cred = _load_creds().get(acct_name) or {}
            username = str(cred.get("username") or "")
            password = str(cred.get("password") or "")
        target_url = url or login_url or "https://doowhite-usa.com/"
        pxy = proxy or fetch_proxy(cfg) or ""
        # 抓取侧没配全局代理时，真实账号退回它自己的固定出口：
        # 有些白标（如 theone2）会对机房 IP 做地区限制，直连抓不到 token。
        if not pxy and acct_name and account_pool is not None:
            try:
                acc = account_pool.get(acct_name)
                if acc is not None and not acc.sandbox and acc.proxy:
                    pxy = acc.proxy
            except Exception:
                pass
        return {
            "url": target_url, "login_url": login_url,
            "profile_dir": profile_dir,
            "username": username, "password": password,
            "proxy": pxy,
        }

    def _apply_harvest_token(name: str, token: str, host: str,
                             public_token: str,
                             *, mark_ok: bool = True) -> tuple[bool, dict[str, Any]]:
        """把抓到的 token 写盘并更新账号；手动 apply 和自动重抓共用。

        token 优先写 ~/.dsh 下的独立文件（600），不写进 config。
        返回 (ok, payload)；失败时 payload 带 msg。
        """
        if account_pool is None:
            return False, {"ok": False, "msg": "模拟下单未启用"}
        name = (name or "").strip()
        rows = bet_cfg.get("accounts") or []
        row = next((r for r in rows
                    if isinstance(r, dict) and r.get("name") == name), None)
        if row is None:
            return False, {"ok": False, "msg": "没有这个账号: %s" % name}
        is_sandbox = bool(row.get("sandbox", True))
        safe_name = re.sub(r"[^A-Za-z0-9_.-]+", "_", name) or "account"
        token_file = str(row.get("token_file") or "").strip()
        if not token_file and not is_sandbox:
            token_file = "~/.dsh/%s_token" % safe_name
            row["token_file"] = token_file
        if token_file:
            try:
                tf = Path(token_file).expanduser()
                tf.parent.mkdir(parents=True, exist_ok=True)
                tf.write_text(token, encoding="utf-8")
                tf.chmod(0o600)
                row["token"] = ""
            except OSError:
                row["token"] = token
        else:
            row["token"] = token
        # public-token 抓到了就一起更新（同样优先写文件）
        if public_token:
            pt_file = str(row.get("public_token_file") or "").strip()
            if not pt_file and not is_sandbox:
                pt_file = "~/.dsh/%s_public_token" % safe_name
                row["public_token_file"] = pt_file
            if pt_file:
                try:
                    pf = Path(pt_file).expanduser()
                    pf.parent.mkdir(parents=True, exist_ok=True)
                    pf.write_text(public_token, encoding="utf-8")
                    pf.chmod(0o600)
                    row["public_token"] = ""
                except OSError:
                    row["public_token"] = public_token
            else:
                row["public_token"] = public_token
        old = None
        try:
            old = account_pool.get(name)
        except AccountPoolError:
            pass

        # 自动确认归属：刚抓到的 token host（api.tf-api-rr3h.com 等）能直接
        # 匹配 sources.books 里的软庄域名（如 soft2 的 api-v4 / origin 域）。
        inferred_book = _infer_account_book(cfg, row, host=host)
        row_book = str(row.get("book") or "").strip()
        if not row_book and inferred_book:
            row_book = inferred_book
        if not row_book and old and old.book:
            row_book = old.book
        if row_book:
            row["book"] = row_book

        # 新建真实账号历史默认 api_url=https://api.yvqi4n.com 并不一定对；
        # 抓到真实 host 后，若当前还是这个默认值/空值就改成该软庄的稳定 API 域。
        row_api = str(row.get("api_url") or "")
        api_val = (old.api_url if old and old.api_url else row_api)
        if host and (not api_val or api_val.rstrip("/") == LEGACY_DEFAULT_API_URL):
            new_api = ""
            spec = (((cfg.get("sources") or {}).get("books") or {})
                    .get(row_book) or {})
            vu = str(spec.get("api_v4_url") or "").strip()
            if vu:
                from urllib.parse import urlsplit
                try:
                    h = urlsplit(vu).hostname or ""
                except Exception:
                    h = ""
                if h.startswith("api-v4."):
                    h = "api." + h[len("api-v4."):]
                elif h.startswith("gc."):
                    h = "api." + h[len("gc."):]
                if h:
                    new_api = "https://" + h
            if not new_api:
                new_api = "https://" + host.split("/")[0]
            row["api_url"] = new_api
            api_val = new_api

        new_pub = public_token or (old.public_token if old else
                                   str(row.get("public_token") or ""))
        acc = Account(
            name=name, token=token,
            proxy=old.proxy if old else row.get("proxy", ""),
            api_url=api_val,
            enabled=old.enabled if old else row.get("enabled", True),
            note=old.note if old else row.get("note", ""),
            username=old.username if old else row.get("username", ""),
            password=old.password if old else "",
            sandbox=old.sandbox if old else bool(row.get("sandbox", True)),
            # book / public_token 必须保留：之前重建时丢了，
            # soft2 的真实账号抓完 token 就变成没有归属、没有 public-token
            book=row_book,
            public_token=new_pub,
            # 登录站也要保留，否则抓完 token 面板上的「网站」会变空
            login_url=(old.login_url if old and old.login_url
                       else str(row.get("login_url") or "")),
        )
        if old is None:
            account_pool.add_account(acc)
        else:
            account_pool.replace_account(name, acc)
        log.info("应用 token: 账号=%s host=%s len=%d", name, host, len(token))
        app.state.account_pool = account_pool
        if bet_pool is not None:
            bet_pool.accounts = account_pool

        try:
            _strip_runtime_fields(cfg)
            save_config(cfg, cfg_path)
        except Exception:
            pass
        if mark_ok:
            _mark_token_ok(name)
        return True, {"ok": True, "account": name, "token_len": len(token),
                      "host": host, "state": _bet_state()}

    def _auto_refresh_apply(name: str, token: str, host: str,
                            public_token: str) -> None:
        ok, res = _apply_harvest_token(name, token, host, public_token,
                                       mark_ok=False)
        if not ok:
            _token_auto_failed(name, "应用新 token 失败: %s"
                               % (res.get("msg") or "未知"))
            return
        log.info("token 自动重抓成功 账号=%s，正在验证…", name)
        acc = None
        if account_pool is not None:
            try:
                acc = account_pool.get(name)
            except AccountPoolError:
                acc = None
        if acc is None:
            _token_auto_failed(name, "应用后找不到账号")
            return
        try:
            bal = _query_balance(acc)
        except Exception as e:
            _token_auto_failed(name, "验证异常: %s: %s" % (type(e).__name__, e))
            return
        if bal.get("ok"):
            # _query_balance 成功时已经 _mark_token_ok
            log.info("token 自动刷新验证通过 账号=%s 余额=%s %s",
                     name, bal.get("balance"), bal.get("currency") or "")
            return
        _token_auto_failed(name, "新 token 验证失败: %s"
                           % (bal.get("msg") or "未知"))

    def _auto_refresh_one(name: str) -> None:
        from ..betting.harvest import SESSION
        with _token_cv:
            st = _token_runtime.get(name)
            if not st or st.get("state") != "invalid":
                return
            if int(st.get("attempts") or 0) >= _token_auto_max_attempts():
                return
            if time.time() < float(st.get("next_try") or 0.0):
                return
            if time.time() < _auto_pause_until:
                return
        # HarvestSession 是单例：等当前任务（手动或别的账号）结束
        while not auto_stop.is_set():
            if _token_auto_paused():
                return
            if not SESSION.state().get("running"):
                break
            auto_stop.wait(2.0)
        if auto_stop.is_set() or _token_auto_paused():
            return

        # 如果刚才结束的是同一账号的手动抓取，给面板 3 秒应用 token 的宽限
        s = SESSION.state()
        if (s.get("has_token") and not s.get("running")
                and str(s.get("account") or "") == name):
            auto_stop.wait(3.0)
            if _token_status_for(name) == "ok":
                return
            token, host, pub = SESSION.take_token()
            if token:
                _auto_refresh_apply(name, token, host, pub)
                return

        params = _harvest_params(name)
        if not params["login_url"] and not (params["username"] and params["password"]):
            _token_auto_failed(name, "缺少登录站和账号密码，无法自动重抓")
            return
        if account_pool is None:
            return
        try:
            acc_now = account_pool.get(name)
        except AccountPoolError:
            return
        if acc_now.sandbox or not acc_now.enabled or name in _ps3838_names():
            return
        row = next((r for r in (bet_cfg.get("accounts") or [])
                    if isinstance(r, dict) and r.get("name") == name), None)
        if row is None:
            return

        with _token_cv:
            st = _token_runtime.get(name)
            if not st or st.get("state") != "invalid":
                return
            if int(st.get("attempts") or 0) >= _token_auto_max_attempts():
                return
            if time.time() < float(st.get("next_try") or 0.0):
                return
            if time.time() < _auto_pause_until:
                return
            st["state"] = "refreshing"
            st["attempts"] = int(st.get("attempts") or 0) + 1
            st["last_attempt"] = time.time()
            st["msg"] = "正在自动重抓 token…"
            # 与手动 harvest_start 共用 _token_cv：手动接口先暂停并检查
            # 状态，避免自动队列在手动点击后抢走单例
            try:
                r = SESSION.start(
                    url=params["url"], timeout=300,
                    proxy=params["proxy"] or None,
                    username=params["username"], password=params["password"],
                    profile_dir=params["profile_dir"], account_name=name,
                    auto=True)
            except Exception as e:
                r = {"ok": False, "msg": "%s: %s" % (type(e).__name__, e)}
        if not r.get("ok"):
            with _token_cv:
                st = _token_runtime.get(name)
                if st and st.get("state") == "refreshing":
                    st["state"] = "invalid"
                    st["attempts"] = max(0, int(st.get("attempts") or 1) - 1)
                    st["next_try"] = time.time() + 30
                    st["msg"] = "抓取启动失败: %s" % (r.get("msg") or "未知")
            log.warning("token 自动重抓启动失败 账号=%s: %s",
                        name, r.get("msg"))
            return
        log.info("token 自动重抓开始 账号=%s url=%s", name, params["url"])

        while not auto_stop.is_set():
            if not SESSION.state().get("running"):
                break
            auto_stop.wait(1.0)
        if auto_stop.is_set():
            try:
                SESSION.cancel()
            except Exception:
                pass
            with _token_cv:
                st = _token_runtime.get(name)
                if st and st.get("state") == "refreshing":
                    st["state"] = "invalid"
                    st["next_try"] = time.time() + 60
                    st["msg"] = "服务停止，取消自动重抓"
            return
        s = SESSION.state()
        if s.get("status") == "已取消":
            _token_auto_canceled(name)
            return
        if s.get("has_token"):
            token, host, pub = SESSION.take_token()
            if token:
                _auto_refresh_apply(name, token, host, pub)
                return
        _token_auto_failed(name, "抓取失败: %s"
                           % (s.get("status") or s.get("error") or "未知"))

    def _auto_refresh_loop() -> None:
        while not auto_stop.is_set():
            with _token_cv:
                while not auto_stop.is_set():
                    if time.time() < _auto_pause_until:
                        _token_cv.wait(min(1.0, max(0.05, _auto_pause_until - time.time())))
                        continue
                    if _auto_queue:
                        break
                    _token_cv.wait(1.0)
                if auto_stop.is_set():
                    break
                if time.time() < _auto_pause_until or not _auto_queue:
                    continue
                name = _auto_queue.pop(0)
                _auto_pending.discard(name)
                if name in _auto_running:
                    continue
                _auto_running.add(name)
            try:
                _auto_refresh_one(name)
            except Exception:
                log.exception("token 自动刷新异常 账号=%s", name)
                _token_auto_failed(name, "自动刷新内部异常")
            finally:
                with _token_cv:
                    _auto_running.discard(name)

    def _check_tokens_once() -> int:
        """检查所有启用真实账号的 token；401 会触发自动重抓。"""
        if account_pool is None:
            return 0
        ps_names = _ps3838_names()
        checked = 0
        for acc in account_pool.all():
            if (not acc.enabled or acc.sandbox or acc.name in ps_names
                    or not acc.token or not acc.api_url):
                continue
            checked += 1
            try:
                bal = _query_balance(acc)
                if bal.get("ok"):
                    _mark_token_ok(acc.name)
            except Exception:
                log.exception("token 定时检查异常 %s", acc.name)
        return checked

    def _token_check_loop() -> None:
        interval = _token_check_interval()
        while not auto_stop.wait(interval):
            try:
                _check_tokens_once()
            except Exception:
                log.exception("token 定时检查异常")

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        engine.start(asyncio.get_running_loop())
        _enabled = ([a for a in account_pool.all() if a.enabled]
                    if account_pool is not None else [])
        log.info(
            "服务就绪 mode=%s 数据源=%s 轮询=%ss 账号=%s 自动模拟=%s 真实下注=%s",
            mode, describe_sources(sources),
            int(cfg.get("local", {}).get("poll_sec") or 5),
            ",".join("%s(%s)" % (a.name, "沙盒" if a.sandbox else "真实")
                     for a in _enabled) or "无",
            "开" if bet_cfg.get("auto_sim_enabled") else "关",
            "开" if (bet_cfg.get("live_enabled") and live_switch["on"]) else "关",
        )
        if sandbox_srv is not None:
            import threading
            threading.Thread(target=sandbox_srv.serve_forever,
                             name="betsandbox", daemon=True).start()
            for ps in proxy_srvs:
                threading.Thread(target=ps.serve_forever,
                                 name="betproxy-%s" % (ps.server_address,),
                                 daemon=True).start()
        import threading
        # 启动时探测一次代理池：绑定到失效出口（407/超时等）的账号自动改绑可用出口
        if account_pool is not None and _proxy_health_validation():
            try:
                _revalidate_pool_bindings()
            except Exception:
                log.exception("启动出口池校验异常")
        if sandbox_on:
            # 先起 token 重抓队列，再起启动余额刷新 —— 刷新遇到 401 时
            # 会直接入队，不会丢。
            threading.Thread(target=_auto_refresh_loop,
                             name="token-refresh", daemon=True).start()
            threading.Thread(target=_token_check_loop,
                             name="token-check", daemon=True).start()
        threading.Thread(target=_refresh_balances_on_startup,
                         name="balance-init", daemon=True).start()
        if sandbox_on:
            threading.Thread(target=_auto_sim_loop,
                             name="auto-sim", daemon=True).start()
            threading.Thread(target=_auto_live_loop,
                             name="auto-live", daemon=True).start()
        try:
            yield
        finally:
            log.info("服务停止")
            auto_stop.set()
            with _token_cv:
                _token_cv.notify_all()
            engine.stop()
            if bet_pool is not None:
                bet_pool.close()
            if auto_pool is not None:
                auto_pool.close()
            if auto_live_pool is not None:
                auto_live_pool.close()
            if sandbox_srv is not None:
                sandbox_srv.shutdown()
            for ps in proxy_srvs:
                try:
                    ps.shutdown()
                except Exception:
                    pass

    app = FastAPI(title="赔率套利计算器", version=__version__, lifespan=lifespan)
    app.state.engine = engine
    app.state.sources = sources
    app.state.cfg = cfg
    app.state.cfg_path = cfg_path
    app.state.account_pool = account_pool
    app.state.bet_log = bet_log
    app.state.sandbox_on = sandbox_on
    app.state.sandbox_port = sandbox_port
    app.state.bet_pool = bet_pool
    # 给测试/诊断脚本用：立即检查一次 token、查看余额预检结果
    app.state.token_check_once = _check_tokens_once
    app.state.token_runtime = _token_runtime_snapshot
    app.state.balance_shortfall = _balance_shortfall

    # ------------------------------------------------------------ 页面

    _NO_CACHE = {"Cache-Control": "no-store, max-age=0"}

    @app.get("/", response_class=HTMLResponse)
    def index() -> HTMLResponse:
        if INDEX_HTML.exists():
            return HTMLResponse(INDEX_HTML.read_text(encoding="utf-8"),
                                headers=_NO_CACHE)
        return HTMLResponse("<h1>面板文件缺失</h1><p>%s</p>" % INDEX_HTML,
                            headers=_NO_CACHE)

    @app.get("/settings", response_class=HTMLResponse)
    def settings_page() -> HTMLResponse:
        # 设置中心现在是同一份页面里的视图切换；直接访问 /settings 也打开设置视图
        if INDEX_HTML.exists():
            return HTMLResponse(INDEX_HTML.read_text(encoding="utf-8"),
                                headers=_NO_CACHE)
        return HTMLResponse("<h1>面板文件缺失</h1><p>%s</p>" % INDEX_HTML,
                            headers=_NO_CACHE)

    @app.get("/static/common.css")
    def common_css() -> Response:
        if COMMON_CSS.exists():
            return Response(COMMON_CSS.read_text(encoding="utf-8"),
                            media_type="text/css", headers=_NO_CACHE)
        return Response("", media_type="text/css", status_code=404)

    @app.get("/novnc/{path:path}")
    def novnc_assets(path: str = "") -> Response:
        """按需提供 noVNC 静态文件（仅抓 token 的远程浏览器用）。"""
        from ..betting.remote_view import novnc_dir
        base = novnc_dir()
        if base is None:
            return Response("noVNC 未安装", status_code=404,
                            media_type="text/plain; charset=utf-8")
        rel = (path or "vnc.html").lstrip("/")
        try:
            base_res = base.resolve()
            target = (base / rel).resolve()
            if target != base_res and base_res not in target.parents:
                return Response("not found", status_code=404)
            if target.is_dir():
                target = target / "index.html"
            if not target.is_file():
                return Response("not found", status_code=404)
        except OSError:
            return Response("not found", status_code=404)
        return FileResponse(str(target), headers=_NO_CACHE)

    @app.get("/healthz")
    def healthz() -> dict:
        return {"ok": True, "version": __version__}

    # ------------------------------------------------------------ JSON

    @app.get("/api/state")
    def state() -> dict:
        d = engine.snapshot.to_dict()
        d["version"] = __version__
        return d

    @app.get("/api/strategy")
    def get_strategy() -> dict:
        return {"strategy": engine.strategy, "defaults": calc.DEFAULT_STRATEGY}

    @app.post("/api/strategy")
    def set_strategy(body: StrategyIn) -> JSONResponse:
        bad = _validate_strategy(body.data)
        if bad:
            return JSONResponse({"ok": False, "msg": bad}, status_code=400)
        engine.set_strategy(body.data)
        log.info("策略更新: %s", body.data)
        cfg["strategy"] = engine.strategy
        try:
            _strip_runtime_fields(cfg)
            save_config(cfg, cfg_path)
            saved = True
        except Exception as e:
            saved = False
            return JSONResponse(
                {"ok": True, "saved": False, "msg": "已生效但写盘失败: %s" % e}
            )
        return JSONResponse({"ok": True, "saved": saved, "strategy": engine.strategy})

    def _proxy_state() -> dict:
        books = (cfg.get("sources") or {}).get("books") or {}
        rows = {}
        for name, spec in books.items():
            if isinstance(spec, dict):
                rows[name] = str(spec.get("proxy") or "")
        # 以 pinnacle 的为准（它是必须走对地区的那个）；否则看全局抓取代理
        from ..sources.factory import fetch_proxy
        cur = rows.get("pinnacle") or rows.get("soft") or fetch_proxy(cfg)
        return {"enabled": bool(cur), "proxy": cur, "books": rows}

    def _pool_config_enabled() -> bool:
        spec = ((cfg.get("sources") or {}).get("proxy_pool") or {})
        return bool(spec.get("enabled", False))

    def _pool_file_path() -> Path:
        src_cfg = cfg.get("sources") or {}
        spec = src_cfg.get("proxy_pool") or {}
        return Path(str(spec.get("file") or "~/.dsh/proxy_pool")).expanduser()

    def _pool_file_text() -> str:
        try:
            return _pool_file_path().read_text(encoding="utf-8")
        except OSError:
            return ""

    def _bindings_file_path() -> Path:
        from ..proxypool import bindings_path_for
        src_cfg = cfg.get("sources") or {}
        spec = src_cfg.get("proxy_pool") or {}
        explicit = str(spec.get("bindings_file") or "").strip()
        if explicit:
            return Path(explicit).expanduser()
        return bindings_path_for(_pool_file_path())

    def _proxy_health_validation() -> bool:
        """默认 live 模式联网验代理；proxy_pool.health_check 可显式覆盖。"""
        spec = ((cfg.get("sources") or {}).get("proxy_pool") or {})
        if "health_check" in spec:
            return bool(spec.get("health_check"))
        mode = str((cfg.get("sources") or {}).get("mode") or "").lower()
        return mode != "mock"

    def _effective_pool(path: Path | None = None, *, validate: bool | None = None):
        """读池子并按健康检查筛出可用出口（全挂时保持原池，fail-open）。"""
        from ..proxypool import ProxyPool
        p = path if path is not None else _pool_file_path()
        pool = ProxyPool.from_file(p, enabled=True)
        if not pool:
            return pool
        if validate is None:
            validate = _proxy_health_validation()
        if not validate:
            return pool
        rows = pool.health_check(timeout=6.0)
        now = time.time()
        proxy_health_cache.clear()
        for r in rows:
            proxy_health_cache[str(r.get("proxy") or "")] = {
                "ok": bool(r.get("ok")),
                "error": str(r.get("error") or ""),
                "ip": str(r.get("ip") or ""),
                "country": str(r.get("country") or ""),
                "checked_at": now,
            }
        good = [str(r.get("proxy") or "") for r in rows
                if r.get("ok") and r.get("proxy")]
        if len(good) < len(pool):
            from urllib.parse import urlsplit
            bad = []
            for r in rows:
                if r.get("ok"):
                    continue
                try:
                    parts = urlsplit(str(r.get("proxy") or ""))
                    label = "%s:%s" % (parts.hostname or "?", parts.port or "?")
                except Exception:
                    label = "?"
                bad.append("%s(%s)" % (label, r.get("error") or "失败"))
            log.warning("出口池健康检查: 可用 %d/%d，失效: %s",
                        len(good), len(pool), ", ".join(bad))
        else:
            log.info("出口池健康检查: 可用 %d/%d", len(good), len(pool))
        if good and len(good) < len(pool):
            return ProxyPool(good, enabled=True)
        return pool

    def _bind_blank_real_accounts(pool, *, apply_changes: bool = True
                                  ) -> tuple[list[dict], str]:
        """把 proxy 留空的真实账号绑定到池内出口；返回 (变更列表, 警告)。"""
        from ..proxypool import load_bindings, save_bindings
        if not pool:
            return [], ""
        rows = bet_cfg.get("accounts") or []
        blanks = [
            str(r.get("name") or "") for r in rows
            if isinstance(r, dict) and bool(r.get("enabled", True))
            and not bool(r.get("sandbox", True))
            and not str(r.get("proxy") or "").strip()
        ]
        reserved = {
            str(r.get("proxy") or "") for r in rows
            if isinstance(r, dict) and bool(r.get("enabled", True))
            and not bool(r.get("sandbox", True))
            and str(r.get("proxy") or "").strip()
        }
        bind_path = _bindings_file_path()
        bindings = load_bindings(bind_path)
        assigned, updated = pool.assign_bound(
            blanks, exclude=reserved, bindings=bindings)
        warn = ""
        if updated != bindings:
            try:
                save_bindings(bind_path, updated)
            except OSError as e:
                warn = "账号绑定表写入失败: %s" % e
        applied: list[dict] = []
        if apply_changes and account_pool is not None and not warn:
            for name in blanks:
                new_proxy = assigned.get(name, "")
                try:
                    acc = account_pool.get(name)
                except Exception:
                    continue
                if acc.proxy != new_proxy:
                    account_pool.replace_account(
                        name, replace(acc, proxy=new_proxy))
                    applied.append({"account": name, "proxy": new_proxy})
        return applied, warn

    def _revalidate_pool_bindings() -> list[dict]:
        """重新探测池子，把绑定了失效出口的账号换到可用出口并落盘。"""
        nonlocal bet_pool, auto_pool, auto_live_pool
        nonlocal auto_accounts_fp, auto_live_fp
        if not _pool_config_enabled():
            return []
        pool = _effective_pool(_pool_file_path())
        if not pool:
            return []
        applied, warn = _bind_blank_real_accounts(pool)
        if warn:
            log.warning("出口池绑定异常: %s", warn)
        if not applied:
            return applied
        log.info("出口池绑定账号: %s",
                 ",".join(str(a.get("account") or "") for a in applied))
        for p in (bet_pool, auto_pool, auto_live_pool):
            if p is not None:
                try:
                    p.close()
                except Exception:
                    pass
        bet_pool = None
        auto_pool = None
        auto_live_pool = None
        auto_accounts_fp = ()
        auto_live_fp = ()
        app.state.bet_pool = None
        app.state.account_pool = account_pool
        return applied

    @app.get("/api/proxy/pool")
    def get_proxy_pool() -> dict:
        """出口池状态（本地面板按用户要求明文回显密码）+ 每个数据源分到哪条。"""
        from ..proxypool import load_bindings, proxy_key
        pool = build_proxy_pool(cfg)
        src_cfg = cfg.get("sources") or {}
        spec = src_cfg.get("proxy_pool") or {}
        rows = {}
        for name, src in (engine.sources or {}).items():
            rows[name] = str(getattr(src, "proxy", "") or "") or "直连"
        from ..sources.factory import fetch_proxy
        bind_path = _bindings_file_path()
        stored_bind = load_bindings(bind_path)
        manual_names = {
            str(r.get("name") or "") for r in (bet_cfg.get("accounts") or [])
            if isinstance(r, dict) and str(r.get("proxy") or "").strip()
        }
        bind_rows = []
        if account_pool is not None:
            for a in account_pool.all():
                if a.sandbox or not a.enabled:
                    continue
                key = proxy_key(a.proxy)
                manual = a.name in manual_names
                bind_rows.append({
                    "account": a.name,
                    "proxy": a.proxy,
                    "exit": key,
                    "manual": manual,
                    "bound": (not manual) and stored_bind.get(a.name) == key,
                })
        return {
            "enabled": bool(pool),
            "file": str(spec.get("file") or "~/.dsh/proxy_pool"),
            "count": len(pool),
            "proxies": pool.all(),
            # 面板编辑框直接用这份明文（只绑定 127.0.0.1）
            "text": _pool_file_text(),
            "assign_accounts": bool(spec.get("assign_accounts", True)),
            "bindings_file": str(bind_path),
            "bindings": bind_rows,
            "binding_count": len(stored_bind),
            "health": {k: dict(v) for k, v in proxy_health_cache.items()},
            "healthy_count": sum(1 for v in proxy_health_cache.values()
                                 if v.get("ok")),
            # 抓取侧（行情/抓token/侦察）走哪条：通常是本机 clash
            "fetch_proxy": fetch_proxy(cfg) or "直连",
            "sources": rows,
            # 每本书的出口来源：fetch / pool / manual / direct
            "source_from": {
                name: str(getattr(src, "proxy_from", "") or "")
                for name, src in (engine.sources or {}).items()
            },
        }

    @app.post("/api/proxy/pool")
    def save_proxy_pool(body: ProxyPoolFileIn) -> JSONResponse:
        """面板直接保存出口 IP 池文件，并热更新「proxy 留空」的真实账号出口。"""
        nonlocal account_pool, bet_pool, auto_pool, auto_live_pool
        nonlocal auto_accounts_fp, auto_live_fp
        from ..proxypool import ProxyPool, normalize

        from urllib.parse import urlsplit

        lines: list[str] = []
        seen: set[str] = set()
        bad: list[int] = []
        for idx, raw_line in enumerate((body.text or "").splitlines(), 1):
            s = raw_line.strip()
            if not s or s.startswith("#"):
                continue
            u = normalize(s)
            ok_url = False
            if u:
                try:
                    parts = urlsplit(u)
                    ok_url = bool(parts.hostname
                                  and parts.port is not None
                                  and parts.scheme in (
                                      "http", "https", "socks4", "socks5",
                                      "socks5h"))
                except ValueError:
                    ok_url = False
            if not ok_url:
                bad.append(idx)
                continue
            if u not in seen:
                seen.add(u)
                lines.append(u)
        if bad:
            return JSONResponse(
                {"ok": False,
                 "msg": "第 %s 行格式不对（应为 http://用户:密码@IP:端口 或 IP:端口:用户:密码）"
                        % ", ".join(str(i) for i in bad[:5])},
                status_code=400)
        if not lines:
            return JSONResponse({"ok": False, "msg": "至少填一条出口 IP"},
                                status_code=400)

        path = _pool_file_path()
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            # 覆盖前留一份 600 权限备份
            if path.exists():
                try:
                    bak = path.with_name(path.name + ".bak")
                    shutil.copy2(path, bak)
                    os.chmod(bak, 0o600)
                except OSError:
                    pass
            tmp = path.with_name(path.name + ".tmp")
            tmp.write_text("\n".join(lines) + "\n", encoding="utf-8")
            try:
                os.chmod(tmp, 0o600)
            except OSError:
                pass
            os.replace(tmp, path)
            try:
                os.chmod(path, 0o600)
            except OSError:
                pass
        except OSError as e:
            return JSONResponse({"ok": False, "msg": "写出口 IP 池失败: %s" % e},
                                status_code=400)

        # 热更新：只重派 config 里 proxy 为空且启用的真实账号（沙盒/手写 proxy 不动）
        applied: list[dict] = []
        try:
            # live 模式先并发测一遍新池子，只把账号绑到真正可用的出口
            pool = _effective_pool(path)
            applied, warn = _bind_blank_real_accounts(pool)
            if warn:
                res = get_proxy_pool()
                res.update({
                    "ok": True, "saved": True, "applied": [],
                    "msg": "池文件已保存，但%s" % warn,
                })
                return JSONResponse(res)
            if applied and account_pool is not None:
                for p in (bet_pool, auto_pool, auto_live_pool):
                    if p is not None:
                        try:
                            p.close()
                        except Exception:
                            pass
                bet_pool = None
                auto_pool = None
                auto_live_pool = None
                auto_accounts_fp = ()
                auto_live_fp = ()
                app.state.bet_pool = None
                app.state.account_pool = account_pool
        except Exception as e:
            res = get_proxy_pool()
            res.update({
                "ok": True, "saved": True, "applied": applied,
                "msg": "文件已保存，但热更新账号出口失败: %s" % e,
            })
            return JSONResponse(res)

        res = get_proxy_pool()
        res.update({"ok": True, "saved": True, "applied": applied})
        log.info("出口池已更新: %d 条出口，改绑账号 %d 个",
                 len(res.get("proxies") or []), len(applied))
        return JSONResponse(res)

    @app.get("/api/proxy/pool/health")
    def get_proxy_pool_health() -> dict:
        """逐条测池子（每条约一次请求，慢）。本地面板明文返回。"""
        pool = build_proxy_pool(cfg)
        if not pool:
            return {"ok": False, "msg": "出口池未启用", "rows": []}
        return {"ok": True, "rows": pool.health_check()}

    @app.get("/api/proxy")
    def get_proxy() -> dict:
        return _proxy_state()

    @app.post("/api/proxy")
    def set_proxy(body: ProxyIn) -> JSONResponse:
        """改数据源代理并立即重建数据源（不用重启）。"""
        p = (body.proxy or "").strip()
        if body.enabled and not p:
            return JSONResponse({"ok": False, "msg": "启用代理时必须填地址"},
                                status_code=400)
        if p and not (p.startswith("http://") or p.startswith("socks5://")
                      or p.startswith("socks5h://")):
            return JSONResponse({"ok": False, "msg": "代理格式应为 http://ip:port"},
                                status_code=400)
        use = p if body.enabled else ""

        src_cfg = cfg.get("sources") or {}
        # 面板开关同时控制全局抓取代理；否则关掉手动代理后，
        # fetch_proxy 仍会把 pinnacle 拉回代理，看起来像"关不掉"。
        fetch_spec = src_cfg.setdefault("fetch_proxy", {})
        if isinstance(fetch_spec, dict):
            fetch_spec["enabled"] = bool(body.enabled)
            if p:
                fetch_spec["value"] = p
        books = src_cfg.setdefault("books", {})
        for spec in books.values():
            if not isinstance(spec, dict):
                continue
            raw = str(spec.get("proxy") or "").strip()
            if spec.get("direct") or raw.lower() in ("direct", "none", "off", "直连"):
                # 标记了直连的书（比如 soft/soft2）不跟随全局代理
                continue
            spec["proxy"] = use

        # 重建数据源（关闭旧的）
        try:
            for src in (engine.sources or {}).values():
                close = getattr(src, "close", None)
                if callable(close):
                    try:
                        close()
                    except Exception:
                        pass
            new_sources = build_sources(cfg)
            engine.sources = new_sources
            engine.books = describe_sources(new_sources)
            app.state.sources = new_sources
        except Exception as e:
            return JSONResponse({"ok": False, "msg": "重建数据源失败: %s: %s"
                                 % (type(e).__name__, e)}, status_code=400)

        try:
            save_config(cfg, cfg_path)
            saved = True
        except Exception:
            saved = False

        # 立刻跑一次，让人马上看到代理是否通
        try:
            engine.tick()
        except Exception:
            pass
        st = _proxy_state()
        st.update({"ok": True, "saved": saved})
        log.info("抓取代理已更新: enabled=%s saved=%s", bool(body.enabled), saved)
        return JSONResponse(st)

    @app.post("/api/refresh")
    def refresh() -> dict:
        snap = engine.tick()
        log.info("手动刷新: 赛事 %d 匹配 %d 机会 %d 错误=%s",
                 snap.events, snap.matched, len(snap.opportunities),
                 snap.last_error or "无")
        return {"ok": True, "count": len(snap.opportunities)}

    # ------------------------------------------------------------ 模拟下单（沙盒）

    def _best_pair_for(opp: dict) -> dict:
        """从一条机会里抠出「下注边赔率 + 真实概率 + 对冲赔率」。

        多钝庄之后软庄腿的名字是 `soft` / `soft2` / `golden456` …
        （除 `pinnacle` 外的任意一条），不能再硬编码 "soft"。
        """
        legs = opp.get("legs") or []
        soft_leg = next((l for l in legs if l.get("book") != SHARP_BOOK), None)
        sharp_leg = next((l for l in legs if l.get("book") == SHARP_BOOK), None)
        out = {}
        if soft_leg:
            # 用真正的盘口 id（站点要的那个），不是机会 id
            out["market_id"] = (soft_leg.get("market_id")
                                or opp.get("market_id")
                                or opp.get("id", ""))
            out["odds"] = soft_leg.get("odds")
            out["book"] = soft_leg.get("book")
        if sharp_leg:
            out["hedge_odds"] = sharp_leg.get("odds")
        return out

    def _bet_state() -> dict:
        creds = _load_creds()
        # 记录以 JSONL 为准（重启不丢）。内存 bet_log 只保留本次运行的最新几条，
        # 两边合并后按时间排序 —— 老版本只有内存 list，一重启就全空。
        disk = bet_recorder.orders(limit=50)
        return {
            "enabled": sandbox_on,
            "port": sandbox_port if sandbox_on else None,
            "scenario": current_scenario(),
            "timeout": float(bet_cfg.get("timeout") or 10),
            "scenarios": list(SCENARIOS),
            "accounts": [
                {**a.to_dict(),
                 # 本地面板按用户要求：出口和登录密码都明文回显
                 "proxy": a.proxy,
                 "has_saved_password": bool((creds.get(a.name) or {}).get("password")),
                 "saved_password": str((creds.get(a.name) or {}).get("password") or ""),
                 "ps3838": a.name in _ps3838_names(),
                 "has_session": (_has_ps3838_session(a.name)
                                 if a.name in _ps3838_names() else False),
                 "token_status": _token_status_for(a.name),
                 "token_msg": _token_msg_for(a.name),
                 "stats": (account_pool.stats(a.name).to_dict()
                           if account_pool else {})}
                for a in (account_pool.all() if account_pool else [])
            ],
            "sticky_violations": account_pool.sticky_violations() if account_pool else {},
            # 面板「下单记录」表格用它：字段名保持老样子（ts/account/ok/status/
            # explain…），另外多了 detail（账面明细）和 bet_id。
            "log": [_order_row(r) for r in disk] or bet_log[-50:],
            "records": bet_recorder.summary(),
            # 真实下单开关（默认关）+ 上限，面板据此决定要不要显示「真实下注」按钮
            "live": {
                "config_enabled": bool(bet_cfg.get("live_enabled", False)),
                "switch_on": bool(live_switch["on"]),
                "max_stake": _live_max_stake(),
                "max_per_day": _live_max_day(),
            },
            # 自动模拟下注：所有启用账号（含真实账号）都只走本地模拟盘
            "auto_sim": _auto_state(),
        }

    def _lookup_opp_meta(market_id: Any) -> tuple[str, str, str]:
        """旧记录缺比赛信息时，用当前快照里同 market_id 的机会补齐展示。"""
        if market_id is None or market_id == "":
            return "", "", ""
        for o in (engine.snapshot.opportunities or []):
            if not isinstance(o, dict):
                continue
            legs = o.get("legs") or []
            soft = next((l for l in legs if isinstance(l, dict)
                         and l.get("book") != SHARP_BOOK), {})
            omid = soft.get("market_id", o.get("market_id"))
            if str(omid) == str(market_id):
                return (str(o.get("match") or ""),
                        str(o.get("market_label") or ""),
                        str(soft.get("outcome_name") or ""))
        return "", "", ""

    def _order_row(rec: dict) -> dict:
        """JSONL 的一行 → 面板表格的旧字段形状。"""
        d = rec.get("detail") or {}
        body = rec.get("request_body") or {}
        tickets = body.get("tickets")
        t0 = (tickets[0] if isinstance(tickets, list) and tickets
              and isinstance(tickets[0], dict) else {})
        mid = body.get("market_id")
        if mid is None or mid == "":
            mid = t0.get("market_id")
        if mid is None or mid == "":
            mid = d.get("market_id")
        match = str(d.get("match") or "")
        market_label = str(d.get("market_label") or "")
        outcome_name = str(d.get("outcome_name") or "")
        if mid not in (None, "") and (not match or not market_label
                                      or not outcome_name):
            lm, ll, lo = _lookup_opp_meta(mid)
            match = match or lm
            market_label = market_label or ll
            outcome_name = outcome_name or lo
        selection = str(d.get("selection") or body.get("selection")
                        or t0.get("bet_type_selection") or "")
        if not outcome_name and selection:
            outcome_name = selection
        return {
            # 原始落盘时间戳（删除单条记录要用）；展示仍用 time 字段
            "ts": rec.get("ts"),
            "time": rec.get("time"),
            "account": rec.get("account"),
            "market_id": mid,
            "event_id": d.get("event_id") or body.get("event_id") or "",
            "match": match,
            "market_label": market_label,
            "outcome_name": outcome_name,
            "selection": selection,
            "book": d.get("book") or "",
            "origin": d.get("origin") or "",
            "simulated": bool(d.get("sandbox", True)),
            "real": bool(d.get("real", not d.get("sandbox", True))),
            "amount": d.get("stake"),
            "ok": bool(rec.get("parsed_ok")),
            "status": rec.get("status"),
            "msg": rec.get("parsed_msg"),
            "explain": d.get("explain") or rec.get("parsed_msg"),
            "bet_id": d.get("bet_id"),
            "proxy": rec.get("proxy"),
            "thread": rec.get("thread"),
            "latency_ms": rec.get("latency_ms"),
            "stake": d.get("stake"),
            "odds": d.get("odds"),
            "win_profit": d.get("win_profit"),
            "ev": d.get("ev"),
            "ev_pct": d.get("ev_pct"),
            "hedge_stake": d.get("hedge_stake"),
            "hedge_profit": d.get("hedge_profit"),
            "hedge_margin_pct": d.get("hedge_margin_pct"),
        }

    @app.get("/api/bet/live")
    def bet_live_state() -> dict:
        """真实下单开关状态（勾选状态会写入 config，重启后恢复）。"""
        return {
            "ok": True,
            "config_enabled": bool(bet_cfg.get("live_enabled", False)),
            "switch_on": bool(live_switch["on"]),
            "persisted": bool(bet_cfg.get("live_switch_on", False)),
            "since": live_switch["at"],
            "max_stake": _live_max_stake(),
            "max_per_day": _live_max_day(),
            "real_accounts": [
                a.to_dict() for a in (account_pool.all() if account_pool else [])
                if not a.sandbox and a.name not in _ps3838_names()
            ],
            "auto_real": {
                "on": bool(live_switch["on"]
                           and bet_cfg.get("live_enabled", False)),
                "accounts": [
                    a.name for a in (account_pool.all() if account_pool else [])
                    if a.enabled and not a.sandbox
                    and a.name not in _ps3838_names()
                ],
            },
        }

    @app.post("/api/bet/live")
    def bet_live_toggle(body: LiveIn) -> JSONResponse:
        """打开/关闭真实模式。打开要两样同时满足：
        config 的 live_enabled、至少一个真实账号。

        打开之后后台线程会自动用真实账号对满足策略的赛事真实下注；
        关闭立即停止。开关状态写入 config，重启后按相同条件恢复。
        """
        nonlocal bet_pool, auto_live_pool, auto_live_fp
        want = bool(body.on)
        if not want:
            live_switch.update(on=False, at=0.0, by="")
            if bet_pool is not None:
                bet_pool.close()
                bet_pool = None
            if auto_live_pool is not None:
                try:
                    auto_live_pool.close()
                except Exception:
                    pass
                auto_live_pool = None
            auto_live_fp = ()
            app.state.bet_pool = None
            saved = _persist_live_switch(False)
            log.info("真实下注开关: 关闭（已写入配置=%s）", saved)
            return JSONResponse({"ok": True, "switch_on": False,
                                 "saved": saved})
        if not bool(bet_cfg.get("live_enabled", False)):
            log.warning("真实下注开关打开失败: config.yaml 的 live_enabled 不是 true")
            return JSONResponse(
                {"ok": False, "msg": "config.yaml → betting.live_enabled 不是 true"},
                status_code=400)
        real = _live_real_accounts()
        if not real:
            log.warning("真实下注开关打开失败: 没有可用的真实账号")
            return JSONResponse(
                {"ok": False, "msg": "没有可用的真实账号（都已停用或只用于行情）"},
                status_code=400)
        live_switch.update(on=True, at=time.time(), by="面板")
        saved = _persist_live_switch(True)
        log.warning("真实下注开关: 打开（账号=%s 单注上限=%.2f 每日上限=%d 已写入配置=%s）",
                    ",".join(a.name for a in real), _live_max_stake(),
                    _live_max_day(), saved)
        if bet_pool is not None:
            bet_pool.close()
            bet_pool = None
        app.state.bet_pool = None
        return JSONResponse({"ok": True, "switch_on": True,
                             "saved": saved,
                             "max_stake": _live_max_stake(),
                             "max_per_day": _live_max_day()})

    @app.get("/api/bet/state")
    def bet_state() -> dict:
        return _bet_state()

    @app.get("/api/bet/records")
    def bet_records(limit: int = 100, account: str = "",
                    only_failed: bool = False, only_ok: bool = False) -> dict:
        """下单记录（从 JSONL 读，重启不丢）。

        查询参数：
          limit        最多返回多少条（默认 100，上限 2000）
          account      只看某个账号
          only_failed  只看失败的
          only_ok      只看成功的
        """
        limit = max(1, min(int(limit or 100), 2000))
        items = [_order_row(r) for r in bet_recorder.orders(
            limit=limit, account=account, only_failed=only_failed,
            only_ok=only_ok)]
        return {"ok": True, "count": len(items), "items": items,
                "summary": bet_recorder.summary()}

    @app.post("/api/bet/records/delete")
    def bet_record_delete(body: RecordDelIn) -> JSONResponse:
        """删除单条下单记录（从 JSONL 里移除对应那一行）。"""
        removed = bet_recorder.delete(float(body.ts or 0.0))
        if not removed:
            return JSONResponse({"ok": False, "msg": "记录不存在或已删除"},
                                status_code=404)
        log.info("删除下单记录 ts=%s", body.ts)
        # 内存副本里如果有同 ts 的也一并移除（虽然新版记录以 JSONL 为准）
        bet_log[:] = [r for r in bet_log
                      if abs(float(r.get("ts") or 0.0) - float(body.ts or 0.0)) > 1e-6]
        return {"ok": True, "summary": bet_recorder.summary()}

    @app.get("/api/bet/settlements")
    def bet_settlements(days: int = 30, cache_only: bool = False) -> dict:
        """查真实账号的注单结算结果（只读），按单号返回。

        同时查「当前注单」和最近 `days` 天的「已结算历史」，按 ticket_num 合并。
        某个账号 token 失效只影响它自己，其它账号照常返回。
        查询成功且已结算的结果会落盘；后续查询失败/超过窗口时直接用缓存展示。
        `cache_only=1` 只返回已保留的结算结果，供页面打开时立即展示。
        """
        from ..betting.transactions import fetch_tickets

        if cache_only:
            return {"ok": True, "tickets": settlement_cache.all(),
                    "accounts": {}, "cached": True}
        cached = settlement_cache.all()
        if account_pool is None:
            return {"ok": False, "msg": "模拟下单未启用", "tickets": cached,
                    "accounts": {}}
        days = max(1, min(365, int(days or 30)))
        ps_names = _ps3838_names()
        # 平博（PS3838）只做行情源，没有 doowhite 那套 token/注单接口
        accs = [a for a in account_pool.all()
                if a.enabled and not a.sandbox and a.name not in ps_names]

        def _work(acc):
            try:
                return acc.name, fetch_tickets(acc, days=days), ""
            except Exception as e:
                err = "%s: %s" % (type(e).__name__, str(e)[:160])
                # 代理失效（407/连接失败）→ 重新探测池子、把该账号改绑可用出口后重试一次
                kind = type(e).__name__.lower()
                looks_proxy = ("proxy" in kind or "proxy" in str(e).lower()
                               or "407" in str(e))
                if looks_proxy and _pool_config_enabled():
                    try:
                        applied = _revalidate_pool_bindings()
                        if applied and account_pool is not None:
                            new_acc = account_pool.get(acc.name)
                            return acc.name, fetch_tickets(new_acc, days=days), ""
                    except Exception as e2:
                        err = "%s: %s" % (type(e2).__name__, str(e2)[:160])
                return acc.name, {}, err

        fresh: dict[str, dict] = {}
        accounts: dict[str, dict] = {}
        any_success = False
        # 顺序查：真实账号可能共用同一个出口 IP，并发请求容易被站点判成
        # 异常流量而偶发 401；账号数量很少，串行多花一两秒更稳。
        for acc in accs:
            name, rows, err = _work(acc)
            accounts[name] = {"ok": not err, "msg": err,
                              "count": len(rows)}
            if not err:
                fresh.update(rows)
                any_success = True
        # 只有查询成功才把已结算结果写入缓存；全部失败时仍返回旧缓存。
        stored = settlement_cache.update(fresh) if any_success else cached
        tickets = dict(stored)
        for k, v in fresh.items():
            old = stored.get(k)
            # 已结算缓存不让异常的 pending 结果回退
            if old and old.get("settled") and not v.get("settled"):
                continue
            tickets[k] = v
        for k, v in tickets.items():
            if v.get("settled"):
                if cached.get(k) != v:
                    log.info(
                        "注单结算 %s: %s | %s | 状态=%s 净盈亏=%+.2f %s | 赔率 %s 金额 %s",
                        k, v.get("event_name") or "-", v.get("selection") or "-",
                        v.get("result_status"),
                        float(v.get("net_profit") or 0.0),
                        v.get("currency") or "", v.get("member_odds"),
                        v.get("amount"))
            elif k not in seen_pending_tickets:
                seen_pending_tickets.add(k)
                log.info("待结算注单 %s: %s | %s | 赔率 %s 金额 %s 开赛 %s",
                         k, v.get("event_name") or "-",
                         v.get("selection") or "-", v.get("member_odds"),
                         v.get("amount"), v.get("event_date") or "-")
        for name, info in accounts.items():
            if info.get("ok"):
                log.info("结算查询 %s: %d 张", name, info.get("count", 0))
            else:
                log.warning("结算查询失败 %s: %s", name, info.get("msg"))
        return {"ok": True, "tickets": tickets, "accounts": accounts}

    @app.post("/api/bet/once")
    def bet_once(body: BetIn) -> JSONResponse:
        nonlocal bet_pool
        if not sandbox_on or account_pool is None:
            return JSONResponse(
                {"ok": False, "msg": "下单未启用（config.yaml 里 betting.enabled 设为 true）"},
                status_code=400)

        # ---- 真实下注前置检查（在发请求之前就把不合法挡掉）----
        if body.live:
            if not bool(bet_cfg.get("live_enabled", False)):
                return JSONResponse(
                    {"ok": False, "msg": "config.yaml → betting.live_enabled 不是 true，"
                                         "真实下注未启用"}, status_code=400)
            if not live_switch["on"]:
                return JSONResponse(
                    {"ok": False, "msg": "面板上的「真实模式」开关没打开"}, status_code=400)
        try:
            # 真实模式开关变了要重建 pool（PoolConfig 里的 live_enabled 是构造时读的）
            if bet_pool is not None and \
                    bet_pool.cfg.live_enabled != (bool(bet_cfg.get("live_enabled", False))
                                                  and live_switch["on"]):
                bet_pool.close()
                bet_pool = None
            if bet_pool is None:
                bet_pool = BettingPool(
                    account_pool,
                    PoolConfig(
                        timeout=float(bet_cfg.get("timeout") or 10),
                        live_enabled=bool(bet_cfg.get("live_enabled", False))
                        and live_switch["on"],
                        live_max_stake=_live_max_stake(),
                        live_max_bets_per_day=_live_max_day(),
                    ),
                    recorder=bet_recorder)
                app.state.bet_pool = bet_pool
            from ..betting import BetRequest
            # 没指定账号时，按 body.book 挑对应那家软庄的第一个启用账号
            acct = (body.account or "").strip()
            ps_names = _ps3838_names()
            if acct and acct in ps_names:
                return JSONResponse(
                    {"ok": False, "msg": "平博账号只用于行情，不能下注"},
                    status_code=400)
            if not acct:
                pool_accs = [a for a in account_pool.for_book(body.book)
                             if a.name not in ps_names]
                if body.live:
                    pool_accs = [a for a in pool_accs if not a.sandbox]
                if not pool_accs:
                    return JSONResponse(
                        {"ok": False, "msg": "没有可用于 %s 的账号"
                                             % (body.book or "这家软庄")},
                        status_code=400)
                acct = pool_accs[0].name
            acc_obj = account_pool.get(acct)
            if not acc_obj.enabled:
                return JSONResponse(
                    {"ok": False, "msg": "账号 %s 已停用" % acct},
                    status_code=400)
            bad = _manual_guard(acc_obj, body)
            if bad:
                log.warning("手动下单被拦截 %s: %s", acct, bad)
                return JSONResponse(
                    {"ok": False, "msg": "风控拦截：%s" % bad}, status_code=400)
            r = bet_pool.place(BetRequest(
                account=acct, market_id=body.market_id,
                odds=body.odds, amount=body.amount, selection=body.selection,
                true_prob=body.true_prob, hedge_odds=body.hedge_odds,
                match=body.match, market_label=body.market_label,
                outcome_name=body.outcome_name, event_id=body.event_id,
                origin="manual"))
        except SandboxViolation as e:
            log.warning("手动下单被拒: %s", e)
            return JSONResponse({"ok": False, "msg": str(e)}, status_code=400)
        except AccountPoolError as e:
            log.warning("手动下单失败: %s", e)
            return JSONResponse({"ok": False, "msg": str(e)}, status_code=400)

        row = {
            "ts": time.strftime("%H:%M:%S"),
            "account": r.account,
            "market_id": body.market_id,
            "match": body.match,
            "market_label": body.market_label,
            "outcome_name": body.outcome_name,
            "selection": body.selection,
            "amount": body.amount,
            "ok": r.ok,
            "status": r.status,
            "msg": r.msg,
            "explain": r.explain(),
            "proxy": r.proxy,
            "thread": r.thread,
            "latency_ms": r.latency_ms,
            "stake": r.stake,
            "odds": r.odds,
            "win_profit": r.win_profit,
            "ev": r.ev,
            "ev_pct": r.ev_pct,
            "hedge_stake": r.hedge_stake,
            "hedge_profit": r.hedge_profit,
            "hedge_margin_pct": r.hedge_margin_pct,
            "origin": "manual",
        }
        bet_log.append(row)
        if r.ok:
            log.info("手动下单%s %s: %s | %s @ %.2f 注 %.2f 单号 %s",
                     "（真实）" if body.live else "", acct, body.match,
                     body.outcome_name or body.selection, body.odds,
                     body.amount, r.parsed.bet_id if r.parsed else None)
        else:
            log.warning("手动下单失败%s %s: %s | %s @ %.2f 注 %.2f | HTTP %s %s",
                        "（真实）" if body.live else "", acct, body.match,
                        body.outcome_name or body.selection, body.odds,
                        body.amount, r.status, (r.msg or "")[:200])
            if _is_token_failure(r.status, r.msg):
                _mark_token_invalid(acct, "手动下单返回 401: %s"
                                    % (r.msg or "")[:100])
        return JSONResponse({"ok": True, "result": row, "state": _bet_state()})

    @app.post("/api/bet/broadcast")
    def bet_broadcast(body: BetIn) -> JSONResponse:
        """同一盘口，池里每个账号各下一注（并发）。"""
        nonlocal bet_pool
        if not sandbox_on or account_pool is None:
            return JSONResponse({"ok": False, "msg": "模拟下单未启用"}, status_code=400)
        if bet_pool is None:
            bet_pool = BettingPool(
                account_pool,
                PoolConfig(
                    timeout=float(bet_cfg.get("timeout") or 10),
                    live_enabled=bool(bet_cfg.get("live_enabled", False))
                    and live_switch["on"],
                    live_max_stake=_live_max_stake(),
                    live_max_bets_per_day=_live_max_day(),
                ),
                recorder=bet_recorder)
        try:
            from ..betting import BetRequest
            recs = bet_recorder.orders(limit=2000)
            strat = engine.strategy
            data_age = _snapshot_data_age()
            reqs = []
            skipped: list[str] = []
            ps_names = _ps3838_names()
            for a in account_pool.enabled():
                if a.name in ps_names:
                    skipped.append("%s: 平博账号只用于行情，跳过下注" % a.name)
                    continue
                req = BetRequest(
                    account=a.name, market_id=body.market_id,
                    odds=body.odds, amount=body.amount,
                    selection=body.selection,
                    true_prob=body.true_prob, hedge_odds=body.hedge_odds,
                    match=body.match, market_label=body.market_label,
                    outcome_name=body.outcome_name, event_id=body.event_id,
                    origin="manual")
                acc_recs = [r for r in recs
                            if str(r.get("account") or "") == a.name]
                bal = (_account_balance_value(a)
                       if has_balance_limits(strat) else None)
                bad = guard_bet(
                    strat, odds=body.odds, pin_odds=body.pin_opp_odds,
                    amount=body.amount, data_age=data_age,
                    live=bool(body.match_live), account_balance=bal,
                    records=acc_recs, all_records=acc_recs,
                    market_id=body.market_id, selection=body.selection,
                    match=body.match, market_label=body.market_label,
                    event_id=body.event_id, sandbox=bool(a.sandbox))
                if bad:
                    skipped.append("%s: 风控跳过（%s）" % (a.name, bad))
                    continue
                reqs.append(req)
            results = bet_pool.place_all(reqs)
        except SandboxViolation as e:
            log.warning("批量下单被拒: %s", e)
            return JSONResponse({"ok": False, "msg": str(e)}, status_code=400)

        ok_n = sum(1 for r in results if r.ok)
        log.info("批量下单 %s: 成功 %d / 共 %d，跳过 %d",
                 body.match or body.market_id, ok_n, len(results), len(skipped))
        for msg in skipped:
            log.warning("批量下单跳过 %s: %s", body.match or body.market_id, msg)
        for r in results:
            if not r.ok:
                log.warning("批量下单失败 %s/%s: HTTP %s %s",
                            r.account, body.match or body.market_id,
                            r.status, (r.msg or "")[:200])
                if _is_token_failure(r.status, r.msg):
                    _mark_token_invalid(r.account, "批量下单返回 401: %s"
                                        % (r.msg or "")[:100])

        for r in results:
            bet_log.append({
                "ts": time.strftime("%H:%M:%S"), "account": r.account,
                "market_id": body.market_id, "match": body.match,
                "market_label": body.market_label,
                "outcome_name": body.outcome_name,
                "selection": body.selection, "amount": body.amount,
                "ok": r.ok, "status": r.status, "msg": r.msg,
                "explain": r.explain(), "proxy": r.proxy, "thread": r.thread,
                "latency_ms": r.latency_ms,
                "stake": r.stake, "odds": r.odds, "win_profit": r.win_profit,
                "ev": r.ev, "ev_pct": r.ev_pct,
                "hedge_stake": r.hedge_stake, "hedge_profit": r.hedge_profit,
                "hedge_margin_pct": r.hedge_margin_pct,
                "origin": "manual",
            })
        return JSONResponse({
            "ok": True,
            "results": [x.explain() for x in results] + skipped,
            "state": _bet_state(),
        })

    @app.post("/api/bet/scenario")
    def bet_scenario(body: ScenarioIn) -> JSONResponse:
        if not sandbox_on:
            return JSONResponse({"ok": False, "msg": "模拟下单未启用"}, status_code=400)
        try:
            set_scenario(body.name)
        except ValueError as e:
            return JSONResponse({"ok": False, "msg": str(e)}, status_code=400)
        log.info("沙盒场景切换: %s", current_scenario())
        return JSONResponse({"ok": True, "scenario": current_scenario()})

    @app.post("/api/bet/account/add")
    def bet_account_add(body: AccountIn) -> JSONResponse:
        nonlocal account_pool
        if not sandbox_on:
            return JSONResponse({"ok": False, "msg": "模拟下单未启用"}, status_code=400)
        name = (body.name or "").strip()
        if not name:
            return JSONResponse({"ok": False, "msg": "账号名不能为空"}, status_code=400)

        rows = bet_cfg.setdefault("accounts", [])
        old_name = (body.old_name or "").strip()
        # 修改账号：按 old_name 找原记录（允许改账号名）；新增/覆盖：按 name 找
        if old_name:
            existing = next((r for r in rows
                             if isinstance(r, dict) and r.get("name") == old_name), None)
            if existing is None:
                return JSONResponse({"ok": False,
                                     "msg": "要修改的账号不存在: %s" % old_name},
                                    status_code=400)
            if name != old_name and any(
                    isinstance(r, dict) and r.get("name") == name for r in rows):
                return JSONResponse({"ok": False, "msg": "账号名已存在: %s" % name},
                                    status_code=400)
        else:
            existing = next((r for r in rows
                             if isinstance(r, dict) and r.get("name") == name), None)
        is_update = existing is not None
        if body.enabled is not None:
            enabled_val = bool(body.enabled)
        elif existing is not None:
            enabled_val = bool(existing.get("enabled", True))
        else:
            enabled_val = True
        if is_update and old_name:
            # 修改时类型沿用原值，防止前端漏传把真实号改成沙盒
            body.sandbox = bool(existing.get("sandbox", body.sandbox))

        # 真实账号默认 api_url（下注域）—— 只给新账号设，修改时不能覆盖原 api_url；
        # 同登录站已有账号时优先继承它的 api_url，否则用历史默认值（抓 token 后再校正）
        _api_was_explicit = bool(body.api_url)
        if not body.sandbox and not body.api_url and not is_update:
            _ldom = _url_domain(body.login_url or "")
            _same_api = ""
            if _ldom:
                for _r in rows:
                    if (isinstance(_r, dict) and _r.get("api_url")
                            and _url_domain(str(_r.get("login_url") or "")) == _ldom):
                        _same_api = str(_r.get("api_url") or "")
                        break
            if _same_api:
                body.api_url = _same_api
                _api_was_explicit = True
            else:
                body.api_url = LEGACY_DEFAULT_API_URL
                _api_was_explicit = False

        # 没给 proxy 就自动挑一个「IP 和端口都没被占」的回环地址。
        # 只比完整 URL 不够 —— 127.0.0.2:19002 和 127.0.0.2:19001 是同一个 IP，
        # 对外看像同一个出口，容易误判成"两个账号共用一个 IP"。
        proxy = (body.proxy or "").strip()
        if not proxy and is_update:
            proxy = str(existing.get("proxy") or "")
        if not proxy and body.sandbox and not is_update:
            # 只有沙盒账号才自动分配回环出口；真实账号留空 = 直连
            from urllib.parse import urlsplit as _us
            used_urls = {str(r.get("proxy") or "") for r in rows if isinstance(r, dict)}
            used_hosts = {(_us(u).hostname or "") for u in used_urls if u}
            for i in range(2, 250):
                host = "127.0.0.%d" % i
                if host in used_hosts:
                    continue
                cand = "http://%s:%d" % (host, 19000 + i)
                if cand not in used_urls:
                    proxy = cand
                    break
            if not proxy:
                return JSONResponse({"ok": False, "msg": "回环地址用完了"}, status_code=400)

        # 不写 api_url —— 它由运行时决定（沙盒端口可能变）
        row = {"name": name, "proxy": proxy,
               "note": body.note or (str(existing.get("note") or "")
                                     if is_update else ""),
               "token": body.token or "", "enabled": enabled_val,
               "username": body.username or "", "sandbox": body.sandbox}
        if body.api_url:
            row["api_url"] = body.api_url
        login_url = (body.login_url or "").strip()
        if login_url:
            if not login_url.lower().startswith(("http://", "https://")):
                login_url = "https://" + login_url
            row["login_url"] = login_url
        if body.book:
            row["book"] = body.book
        if body.public_token:
            row["public_token"] = body.public_token
        # 同一个 proxy 不能给两个账号（sticky 隔离）。
        # 空 proxy = 直连，不参与判重；修改自己时跳过自己。
        if proxy and any(isinstance(r, dict) and r.get("proxy") == proxy
                         and r is not existing for r in rows):
            return JSONResponse({"ok": False, "msg": "出口 %s 已被别的账号占用" % proxy},
                                status_code=400)

        if is_update:
            # 保留原有 token（用户没重填就不清）
            if not row["token"]:
                row["token"] = str(existing.get("token") or "")
            # 其它账号属性（凭证文件 / 归属 / 登录站 / public-token /
            # 用户名 / api_url）也保留：改密码只改密码，不能把号改坏
            for k in ("token_file", "public_token_file", "login_url",
                      "book", "public_token", "api_url", "username"):
                if not row.get(k) and existing.get(k):
                    row[k] = existing.get(k)
            if not row["token"] and body.sandbox:
                row["token"] = "sandbox-%s" % name
            existing.clear()
            existing.update(row)
            row = existing
        else:
            if not row["username"]:
                row["username"] = name
            if not row["token"] and body.sandbox and sandbox_on:
                row["token"] = "sandbox-%s" % name
            rows.append(row)

        # 新账号/历史上没填归属的账号：能推断就直接补上（显式填的 book 优先）
        if not str(row.get("book") or "").strip():
            _inferred = _infer_account_book(
                cfg, row, include_api=bool(_api_was_explicit))
            if _inferred:
                row["book"] = _inferred

        # 真实账号且 config 里 proxy 留空：由程序从代理池自动分配并长期绑定。
        # 密码只在池文件里，config 的 proxy 保持空串；绑定表只记 host:port。
        if not body.sandbox:
            from ..proxypool import load_bindings, save_bindings
            src_spec = (cfg.get("sources") or {}).get("proxy_pool") or {}
            bind_path = _bindings_file_path()
            before_bind = load_bindings(bind_path)
            stored = dict(before_bind)
            if old_name and old_name != name and old_name in stored:
                stored[name] = stored.pop(old_name)
            if str(row.get("proxy") or "").strip():
                stored.pop(name, None)
            elif (bool(src_spec.get("enabled", False))
                  and bool(src_spec.get("assign_accounts", True))):
                pool_obj = _effective_pool(_pool_file_path())
                if pool_obj:
                    names = [str(r.get("name") or "") for r in rows
                             if isinstance(r, dict)
                             and bool(r.get("enabled", True))
                             and not bool(r.get("sandbox", True))
                             and not str(r.get("proxy") or "").strip()]
                    reserved = {
                        str(r.get("proxy") or "") for r in rows
                        if isinstance(r, dict)
                        and bool(r.get("enabled", True))
                        and not bool(r.get("sandbox", True))
                        and str(r.get("proxy") or "").strip()
                    }
                    assigned, stored = pool_obj.assign_bound(
                        names, exclude=reserved, bindings=stored)
                    if enabled_val:
                        proxy = assigned.get(name, "")
                    # 其它账号如果因出口失效一起改绑了，也同步到运行时账号池
                    if account_pool is not None:
                        for other_name, new_proxy in assigned.items():
                            if other_name == name:
                                continue
                            try:
                                other = account_pool.get(other_name)
                            except Exception:
                                continue
                            if other.proxy != new_proxy:
                                account_pool.replace_account(
                                    other_name,
                                    replace(other, proxy=new_proxy))
            if stored != before_bind:
                try:
                    save_bindings(bind_path, stored)
                except OSError:
                    pass

        # 保存用户名密码到独立凭据文件（600），供下次自动登录复用。
        # 改名时把旧名字下的凭据一起迁移。
        creds = _load_creds()
        creds_changed = False
        if is_update and old_name and old_name != name and old_name in creds:
            creds[name] = creds.pop(old_name)
            creds_changed = True
        if not body.sandbox:
            if body.password:
                creds[name] = {"username": str(row.get("username") or name),
                               "password": body.password}
                creds_changed = True
            elif body.username and isinstance(creds.get(name), dict):
                if creds[name].get("username") != body.username:
                    creds[name]["username"] = body.username
                    creds_changed = True
        if creds_changed:
            _save_creds(creds)

        # 改名时把默认路径的 token 文件一起改名（自定义路径不动）
        if is_update and old_name and old_name != name:
            for k, suffix in (("token_file", "_token"),
                              ("public_token_file", "_public_token")):
                p = str(row.get(k) or "")
                if not p:
                    continue
                try:
                    src = Path(p).expanduser()
                    default_src = Path.home() / ".dsh" / (old_name + suffix)
                    dst = Path.home() / ".dsh" / (name + suffix)
                    if src == default_src and src.exists() and not dst.exists():
                        os.replace(src, dst)
                        row[k] = "~/.dsh/%s%s" % (name, suffix)
                except OSError:
                    pass

        # 沙盒账号的 api_url 由运行时注入；真实账号用它自己给的
        base_url = (("http://127.0.0.1:%d" % sandbox_port) if body.sandbox
                    else str(body.api_url or row.get("api_url") or ""))
        # token / public-token 可能只存在凭证文件里（config 的 token 是空串）。
        # 修改账号重建 Account 时必须把文件里的读回来，否则保存一次就丢了 token。
        from ..sources.base import read_secret_file
        token = str(row.get("token") or "")
        if not token and row.get("token_file"):
            try:
                token = read_secret_file(str(row["token_file"]))
            except Exception:
                token = ""
        public_token = str(row.get("public_token") or "")
        if not public_token and row.get("public_token_file"):
            try:
                public_token = read_secret_file(str(row["public_token_file"]))
            except Exception:
                public_token = ""
        acc = Account(
            name=name, token=token, proxy=proxy, api_url=base_url,
            enabled=enabled_val, note=str(row.get("note") or ""),
            username=str(row.get("username") or body.username),
            password="", sandbox=body.sandbox,
            book=str(row.get("book") or ""),
            public_token=public_token,
            login_url=str(row.get("login_url") or ""),
        )
        if account_pool is None:
            account_pool = load_accounts(cfg)
        elif is_update:
            if old_name and old_name != name and any(
                    a.name == old_name for a in account_pool.all()):
                account_pool.remove_account(old_name)
                account_pool.add_account(acc)
            elif any(a.name == name for a in account_pool.all()):
                account_pool.replace_account(name, acc)
            else:
                account_pool.add_account(acc)
        else:
            account_pool.add_account(acc)
        app.state.account_pool = account_pool
        if body.sandbox:
            _ensure_hop(acc)
        if bet_pool is not None:
            bet_pool.accounts = account_pool

        try:
            _strip_runtime_fields(cfg)
            save_config(cfg, cfg_path)
            saved = True
        except Exception as e:
            saved = False
            return JSONResponse({"ok": True, "saved": False,
                                 "msg": "已生效但写盘失败: %s" % e,
                                 "state": _bet_state()})
        # 没 token 但有密码 → 自动起浏览器抓 token（一步到底）
        harvest_started = False
        if (not token and body.password and body.auto_harvest):
            from ..betting.harvest import SESSION
            cred = _load_creds().get(name) or {}
            login_url = str(row.get("login_url") or "").strip()
            r = SESSION.start(
                # 必须打开网站首页（登录页），不是 api 域名
                url=login_url or "https://doowhite-usa.com/",
                username=body.username or cred.get("username") or name,
                password=body.password or cred.get("password", ""),
                timeout=300,
                profile_dir=_harvest_profile_dir(name) if login_url else None,
                account_name=name,
            )
            harvest_started = bool(r.get("ok"))

        log.info("账号%s: %s%s（%s, enabled=%s, book=%s）",
                 "更新" if is_update else "新增", name,
                 (" ← " + old_name) if (old_name and old_name != name) else "",
                 "沙盒" if acc.sandbox else "真实", acc.enabled, acc.book)
        return JSONResponse({"ok": True, "saved": saved, "updated": is_update,
                             "account": acc.to_dict(),
                             "harvest_started": harvest_started,
                             "state": _bet_state()})

    @app.post("/api/bet/account/toggle")
    def bet_account_toggle(body: AccountToggleIn) -> JSONResponse:
        """手动启用/停用账号。停用后自动真实下注和手动下注都不会用它。"""
        nonlocal account_pool
        if not sandbox_on:
            return JSONResponse({"ok": False, "msg": "模拟下单未启用"}, status_code=400)
        name = (body.name or "").strip()
        rows = bet_cfg.get("accounts") or []
        row = next((r for r in rows
                    if isinstance(r, dict) and r.get("name") == name), None)
        if row is None:
            return JSONResponse({"ok": False, "msg": "没有这个账号: %s" % name},
                                status_code=400)
        want = bool(body.enabled)
        if want:
            proxy = str(row.get("proxy") or "").strip()
            if proxy and any(
                    isinstance(r, dict) and r.get("name") != name
                    and bool(r.get("enabled", True))
                    and str(r.get("proxy") or "").strip() == proxy
                    for r in rows):
                return JSONResponse(
                    {"ok": False, "msg": "出口 %s 已被别的账号占用，无法启用" % proxy},
                    status_code=400)
        row["enabled"] = want
        if account_pool is not None and any(
                a.name == name for a in account_pool.all()):
            old = account_pool.get(name)
            account_pool.replace_account(name, replace(old, enabled=want))
        app.state.account_pool = account_pool
        if bet_pool is not None:
            bet_pool.accounts = account_pool
        try:
            _strip_runtime_fields(cfg)
            save_config(cfg, cfg_path)
        except Exception as e:
            return JSONResponse({"ok": False, "msg": "写盘失败: %s" % e,
                                 "state": _bet_state()}, status_code=500)
        log.info("账号%s: %s", "启用" if want else "停用", name)
        return JSONResponse({"ok": True, "enabled": want, "name": name,
                             "state": _bet_state()})

    @app.post("/api/bet/account/del")
    def bet_account_del(body: AccountDelIn) -> JSONResponse:
        if not sandbox_on:
            return JSONResponse({"ok": False, "msg": "模拟下单未启用"}, status_code=400)
        name = (body.name or "").strip()
        rows = bet_cfg.get("accounts") or []
        before = len(rows)
        bet_cfg["accounts"] = [r for r in rows
                               if not (isinstance(r, dict) and r.get("name") == name)]
        if len(bet_cfg["accounts"]) == before:
            return JSONResponse({"ok": False, "msg": "没有这个账号: %s" % name},
                                status_code=400)
        if account_pool is not None:
            account_pool.remove_account(name)
        app.state.account_pool = account_pool
        if bet_pool is not None:
            bet_pool.accounts = account_pool
        # 删账号时清掉它的出口绑定，避免残留占用
        try:
            from ..proxypool import load_bindings, save_bindings
            bind_path = _bindings_file_path()
            stored = load_bindings(bind_path)
            if name in stored:
                stored.pop(name, None)
                save_bindings(bind_path, stored)
        except OSError:
            pass
        try:
            _strip_runtime_fields(cfg)
            save_config(cfg, cfg_path)
        except Exception:
            pass
        log.info("账号删除: %s", name)
        return JSONResponse({"ok": True, "state": _bet_state()})

    @app.post("/api/bet/config")
    def bet_config(body: BetConfigIn) -> JSONResponse:
        """改每日真实下注笔数 / 自动模拟 / 超时并立即生效。

        并发线程数不需要配置：程序按本次涉及的账号数自动决定。
        """
        nonlocal bet_pool
        if not sandbox_on:
            return JSONResponse({"ok": False, "msg": "模拟下单未启用"}, status_code=400)
        if body.timeout is not None:
            t = float(body.timeout)
            if t <= 0 or t > 120:
                return JSONResponse({"ok": False, "msg": "timeout 要在 0~120 秒之间"},
                                    status_code=400)
            bet_cfg["timeout"] = t
        if body.live_max_bets_per_day is not None:
            n = int(body.live_max_bets_per_day)
            if n < 0 or n > 100000:
                return JSONResponse(
                    {"ok": False, "msg": "每日笔数要在 0~100000 之间（0=不限）"},
                    status_code=400)
            bet_cfg["live_max_bets_per_day"] = n
        if body.auto_sim_enabled is not None:
            bet_cfg["auto_sim_enabled"] = bool(body.auto_sim_enabled)
        if body.auto_sim_max_bets_per_day is not None:
            n = int(body.auto_sim_max_bets_per_day)
            if n < 0 or n > 100000:
                return JSONResponse(
                    {"ok": False, "msg": "每日模拟笔数要在 0~100000 之间（0=不限）"},
                    status_code=400)
            bet_cfg["auto_sim_max_bets_per_day"] = n
        # 重建 pool，让新参数生效（旧 pool 关掉）
        if bet_pool is not None:
            try:
                bet_pool.close()
            except Exception:
                pass
            bet_pool = None
        app.state.bet_pool = None
        try:
            _strip_runtime_fields(cfg)
            save_config(cfg, cfg_path)
            saved = True
        except Exception:
            saved = False
        log.info("下单配置更新: timeout=%s live_max_bets_per_day=%s "
                 "auto_sim_enabled=%s auto_sim_max_bets_per_day=%s",
                 bet_cfg.get("timeout"), _live_max_day(),
                 bool(bet_cfg.get("auto_sim_enabled", False)), _auto_max_day())
        return JSONResponse({"ok": True, "saved": saved, "betting": {
            "timeout": float(bet_cfg.get("timeout") or 10),
            "live_max_bets_per_day": _live_max_day(),
            "auto_sim_enabled": bool(bet_cfg.get("auto_sim_enabled", False)),
            "auto_sim_max_bets_per_day": _auto_max_day(),
        }, "auto_sim": _auto_state()})

    @app.post("/api/bet/harvest/start")
    def harvest_start(body: HarvestIn | None = None) -> JSONResponse:
        """起一个后台浏览器让用户登录，自动抓 token。

        **不接收账号密码** —— 登录由用户在浏览器窗口里自己完成，
        包括过人机验证。本接口只负责把 netlog 里的 token 捞出来。
        """
        from ..betting.harvest import SESSION, _is_ps3838
        body = body or HarvestIn()
        acct_name = (body.account or "").strip()
        params = _harvest_params(acct_name, url=body.url, proxy=body.proxy)
        target_url = params["url"]
        timeout = max(30, int(body.timeout))
        if _is_ps3838(target_url):
            # 平博登录要等验证码/OTP，给足时间，别在登录中途被超时复位
            timeout = max(timeout, 600)
        # 手动抓取优先：先暂停并清空自动重抓队列；如果当前跑的是自动
        # 重抓，取消它并等线程退出，再启动手动任务。手动任务仍保持单例。
        _pause_auto_refresh()
        st = SESSION.state()
        if st.get("running"):
            if st.get("auto"):
                log.info("手动抓取优先，取消正在进行的自动重抓 账号=%s",
                         st.get("account") or "-")
                SESSION.cancel()
                if SESSION.state().get("running"):
                    SESSION.force_reset()
            else:
                msg = "已经有一个抓取任务在跑"
                log.warning("抓取 token 启动失败 账号=%s: %s",
                            acct_name or "-", msg)
                return JSONResponse({"ok": False, "msg": msg}, status_code=400)
        r = SESSION.start(url=target_url,
                          chrome=body.chrome or None,
                          timeout=timeout,
                          proxy=params["proxy"] or None,
                          username=params["username"],
                          password=params["password"],
                          profile_dir=params["profile_dir"],
                          account_name=acct_name)
        if not r.get("ok"):
            log.warning("抓取 token 启动失败 账号=%s: %s",
                        acct_name or "-", r.get("msg"))
            return JSONResponse({"ok": False, "msg": r.get("msg")}, status_code=400)
        log.info("抓取 token 开始 账号=%s url=%s",
                 acct_name or "-", target_url)
        return JSONResponse({"ok": True, "browser": r.get("browser"),
                             "url": target_url,
                             "state": SESSION.state()})

    @app.websocket("/api/bet/harvest/ws/{token}")
    async def harvest_view_ws(sock: WebSocket, token: str) -> None:
        """把 noVNC 的 WebSocket 转发到本机 websockify。

        token 只在本轮抓取期间有效；远程显示组件只监听 127.0.0.1，
        公网只能通过这个带 token 的代理路径访问。
        """
        from ..betting.harvest import SESSION
        port = SESSION.remote_view_ws_port(token)
        if not port:
            await sock.close(code=1008)
            return
        try:
            import websockets
        except ImportError:
            await sock.close(code=1011)
            return
        await sock.accept()
        try:
            upstream = await websockets.connect(
                "ws://127.0.0.1:%d/websockify" % port, max_size=None)
        except Exception as e:
            log.warning("远程浏览器 WS 连接失败: %s", e)
            try:
                await sock.close(code=1011)
            except Exception:
                pass
            return

        async def client_to_upstream() -> None:
            while True:
                msg = await sock.receive()
                if msg.get("type") == "websocket.disconnect":
                    break
                data = msg.get("bytes")
                if data is None:
                    data = msg.get("text")
                if data is None:
                    continue
                await upstream.send(data)

        async def upstream_to_client() -> None:
            async for data in upstream:
                if isinstance(data, bytes):
                    await sock.send_bytes(data)
                else:
                    await sock.send_text(data)

        tasks = [asyncio.create_task(client_to_upstream()),
                 asyncio.create_task(upstream_to_client())]
        try:
            await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
        except WebSocketDisconnect:
            pass
        except Exception:
            pass
        finally:
            for t in tasks:
                t.cancel()
            try:
                await upstream.close()
            except Exception:
                pass
            try:
                await sock.close()
            except Exception:
                pass

    @app.get("/api/bet/harvest/state")
    def harvest_state() -> dict:
        from ..betting.harvest import SESSION
        st = SESSION.state()
        # 僵死检测：running 但耗时远超上限（浏览器窗口已关，线程卡住）
        limit = int(bet_cfg.get("harvest_timeout") or 330)
        acct = str(st.get("account") or "")
        if acct:
            from ..sources.factory import _is_ps3838_account
            row = next((r for r in (bet_cfg.get("accounts") or [])
                        if isinstance(r, dict) and r.get("name") == acct), None)
            if row and _is_ps3838_account(row):
                limit = max(limit, 660)
        if st.get("running") and (st.get("elapsed") or 0) > limit:
            SESSION.force_reset()
            st = SESSION.state()
            st["status"] = "超时已复位（浏览器可能已关闭）"
        return {"ok": True, "state": st}

    @app.post("/api/bet/harvest/reset")
    def harvest_reset() -> dict:
        from ..betting.harvest import SESSION, kill_stray_browsers
        _pause_auto_refresh()
        SESSION.take_token()          # 丢掉残留 token
        out = SESSION.force_reset()
        out["killed_browsers"] = kill_stray_browsers()
        log.info("抓取任务已复位（清理浏览器 %s 个）", out["killed_browsers"])
        return out

    @app.post("/api/bet/harvest/cancel")
    def harvest_cancel() -> dict:
        from ..betting.harvest import SESSION
        _pause_auto_refresh()
        log.info("抓取任务取消")
        out = SESSION.cancel()
        if SESSION.state().get("running"):
            SESSION.force_reset()
        return out

    @app.post("/api/bet/harvest/apply")
    def harvest_apply(body: AccountDelIn) -> JSONResponse:
        """把抓到的 token 应用到指定账号，并立即查一次余额。"""
        from ..betting.harvest import SESSION
        if account_pool is None:
            return JSONResponse({"ok": False, "msg": "模拟下单未启用"}, status_code=400)
        token, host, public_token = SESSION.take_token()
        if not token:
            st = SESSION.state()
            if st.get("session_saved"):
                # PS3838（平博）：登录会话已落盘，不需要 token
                log.info("平博登录会话已保存（账号=%s），行情将自动使用账号数据",
                         st.get("account") or body.name)
                return JSONResponse({"ok": True,
                                     "msg": "平博登录会话已保存，行情会自动使用账号数据"})
            log.warning("应用 token 失败: 还没抓到 token")
            return JSONResponse({"ok": False, "msg": "还没抓到 token"}, status_code=400)

        name = (body.name or "").strip()
        ok, res = _apply_harvest_token(name, token, host, public_token,
                                       mark_ok=True)
        if not ok:
            return JSONResponse(res, status_code=400)
        return JSONResponse(res)

    @app.post("/api/bet/balance")
    def bet_balance(body: AccountDelIn) -> JSONResponse:
        """查某个账号的余额（沙盒打本地 /wallet/，真实账号打真实站点）。"""
        if account_pool is None:
            return JSONResponse({"ok": False, "msg": "模拟下单未启用"}, status_code=400)
        name = (body.name or "").strip()
        try:
            acc = account_pool.get(name)
        except AccountPoolError:
            return JSONResponse({"ok": False, "msg": "没有这个账号: %s" % name},
                                status_code=400)
        if not acc.token:
            return JSONResponse({"ok": False,
                                 "msg": "账号 %s 没有 token —— 先抓 token 才能查余额" % name,
                                 "balance": None}, status_code=400)
        if not (acc.api_url or ""):
            return JSONResponse({"ok": False, "msg": "账号 %s 没有 api_url" % name},
                                status_code=400)
        bal = _query_balance(acc)
        if bal.get("ok"):
            log.info("余额查询 %s: %s %s", acc.name,
                     bal.get("balance"), bal.get("currency") or "")
        return JSONResponse(bal, status_code=200)

    @app.post("/api/bet/clear")
    def bet_clear(all: int = 0) -> dict:
        """清空下单记录（表格里那个「清空」按钮）。

        `all=0`（默认）只清本次运行的内存副本，JSONL 原件保留；
        `all=1` 把 JSONL 也归档掉 —— 先改名成 `bets.jsonl.<时间戳>.bak`，
        不直接删，免得把要分析的真实反馈一起弄丢。
        """
        bet_log.clear()
        archived = ""
        log.info("清空下单记录: all=%s", int(all or 0))
        if int(all or 0):
            try:
                if bet_recorder.path.exists():
                    stamp = time.strftime("%Y%m%d-%H%M%S")
                    dst = bet_recorder.path.with_suffix(
                        bet_recorder.path.suffix + ".%s.bak" % stamp)
                    os.replace(bet_recorder.path, dst)
                    archived = str(dst)
            except OSError:
                pass
        return {"ok": True, "archived": archived,
                "summary": bet_recorder.summary()}

    # ------------------------------------------------------------ WS

    @app.websocket("/ws")
    async def ws(sock: WebSocket) -> None:
        await sock.accept()
        q = engine.subscribe()
        try:
            # 连上先给一帧当前状态，页面不用等下一轮
            await sock.send_json(
                {"type": "snapshot", "data": engine.snapshot.to_dict()}
            )
            while True:
                snap = await q.get()
                await sock.send_json({"type": "snapshot", "data": snap})
        except WebSocketDisconnect:
            pass
        except Exception:
            pass
        finally:
            engine.unsubscribe(q)

    return app


def _validate_strategy(data: dict[str, Any]) -> str | None:
    """只做最基本的范围校验，防止把界面填出负数导致后面除零。"""
    if not isinstance(data, dict):
        return "data 必须是对象"
    for k in ("min_odds", "max_odds"):
        if k in data:
            try:
                v = float(data[k])
            except (TypeError, ValueError):
                return "%s 必须是数字" % k
            if v <= 1.0:
                return "%s 必须 > 1.0" % k
    nonneg = (
        "min_profit_pct", "max_profit_pct", "min_ev_pct",
        "min_pin_odds", "max_pin_odds",
        "fixed_stake", "bankroll", "low_odds_stake", "max_stake",
        "bet_max_age_sec", "odds_max_age_sec", "bet_interval_sec",
        "max_bets_per_match", "max_total_stake", "max_total_bets",
        "min_balance", "max_balance",
    )
    for k in nonneg:
        if k not in data:
            continue
        try:
            v = float(data[k])
        except (TypeError, ValueError):
            return "%s 必须是数字" % k
        if v < 0:
            return "%s 不能为负" % k
    if "bet_limit_scope" in data and data["bet_limit_scope"] not in ("market", "match"):
        return "bet_limit_scope 只能是 market / match"
    if "no_live_rebet" in data and not isinstance(data["no_live_rebet"], bool):
        return "no_live_rebet 必须是布尔值"
    if "decision_mode" in data and data["decision_mode"] not in ("surebet", "value"):
        return "decision_mode 只能是 surebet / value"
    if "devig_method" in data and data["devig_method"] not in ("power", "proportional"):
        return "devig_method 只能是 power / proportional"
    return None


# uvicorn 用字符串 "oddsarb.web.app:app" 启动，所以这里必须有一个模块级实例。
# 注意：import 本模块就会创建一次（含沙盒端口绑定）。
# 需要另建实例时（测试），直接调用 create_app(path)，别再依赖这个对象。
app = create_app()
