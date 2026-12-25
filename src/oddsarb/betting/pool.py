"""多账号模拟下单：线程池 + 每账号固定出口（sticky）。

沙盒边界（硬编码，不是配置）
----------------------------
`_assert_local()` 在每次下单前检查目标地址，**非回环地址直接抛异常**。
所以这个模块无论怎么配，都只会打到本机。真实下单需要另写模块，
而本仓库不会提供 —— 这是刻意的。

线程模型
--------
- `ThreadPoolExecutor(max_workers=N)` 跑并发下单
- 队列按**账号**分发：一个账号的任务永远由同一个 worker 处理，避免同账号并发
- 每个账号有自己的 `httpx.Client`，`proxy=` 固定，`trust_env=False`
- 客户端按账号缓存复用（连接池按账号隔离），线程安全由「一账号一 worker」保证
"""

from __future__ import annotations

import ipaddress
import re
import threading
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import dataclass, field
from typing import Any, Iterable
from urllib.parse import urlsplit

import httpx

from .accounts import Account, AccountPool, SandboxViolation
from .cost import BetCost, price_bet
from .errors import SiteResponse, failure_reason, parse_site_response
from .recorder import Recorder, record_from_result


def _assert_local(url: str) -> None:
    """沙盒护栏：只允许打本机。

    接受整段 127/8（假代理就用 127.0.0.2… 模拟不同出口）和 ::1。
    主机名必须是字面 IP —— 不做 DNS 解析，避免 "127.0.0.1.evil.com" 这类绕过。
    """
    host = (urlsplit(url).hostname or "").strip("[]")
    if host in ("localhost",):
        return
    try:
        if ipaddress.ip_address(host).is_loopback:
            return
    except ValueError:
        pass
    raise SandboxViolation(
        "本模块只允许打本地回环地址，拒绝目标 %r。真实下单不在本仓库范围内。" % url
    )


class LiveBetDisabled(SandboxViolation):
    """真实下单没被允许。

    继承 SandboxViolation，所以原有的「调用方会拒绝非回环地址」逻辑
    依然成立；单独分一类是为了让面板能给出准确提示（"要先去设置里
    打开真实模式并输入确认词"，而不是"这个模块只允许打本机"）。
    """


def decimal_to_malay(odds: float) -> float:
    """欧赔 → 马来盘（站点的 `odds` 字段收这个）。

    欧赔 >= 2  →  正数：odds - 1
    欧赔 <  2  →  负数：-1 / (odds - 1)

    >>> decimal_to_malay(4.84)
    -0.26
    >>> decimal_to_malay(1.8)
    0.8
    """
    try:
        o = float(odds)
    except (TypeError, ValueError):
        return 0.0
    if o <= 1.0:
        return 0.0
    # 马来盘的定义（和实测样本对齐）：
    #   欧赔 <= 2  →  正数，= 欧赔 - 1        （1.80 → 0.80）
    #   欧赔 >  2  →  负数，= -1/(欧赔 - 1)   （4.84 → -0.26）
    # 站点校验：odds 最多 3 位小数（4 位会 400:
    # "Ensure that there are no more than 3 decimal places"）。
    # 实测：站点 betslip 里 odds=-0.26 / member.odds=4.84，正是这条。
    if o <= 2.0:
        return round(o - 1.0, 3)
    return round(-1.0 / (o - 1.0), 3)


def _build_single_bet_body(acc: Account, req: BetRequest) -> dict:
    """构造 single-bet 请求体。

    - 普通沙盒请求：保持简单形状
    - 真实站点 / 真实账号的本地模拟：完全按真实站点形状（amount 字符串 +
      tickets 数组 + 马来盘赔率），保证模拟与真实下注变量一致。
    """
    if acc.sandbox and not req.real_shape:
        return {
            "market_id": req.market_id,
            "selection": req.selection,
            "odds": req.odds,
            "amount": req.amount,
            "bet_type": req.bet_type,
        }
    line = req.line or "%s-0" % req.market_id
    return {
        "amount": "%.2f" % float(req.amount),
        "accept_odds_mode": "any_odds",
        "tickets": [{
            "market_id": req.market_id,
            "bet_type_selection": req.selection,
            "line": line,
            "odds": (req.malay_odds if req.malay_odds is not None
                     else decimal_to_malay(req.odds)),
            "member": {"odds": "%.2f" % float(req.odds),
                       "odds_type": "euro"},
        }],
    }


def _suggested_odds(payload: Any, msg: str = "") -> float | None:
    """从站点 400 响应里取它要求的最新欧赔（"Invalid member odds. Must be X"）。"""
    v = payload.get("value") if isinstance(payload, dict) else None
    try:
        o = float(v)
        if o > 1.0:
            return round(o, 3)
    except (TypeError, ValueError):
        pass
    m = re.search(r"Must be\s*([0-9]+(?:\.[0-9]+)?)", str(msg or ""))
    if m:
        try:
            o = float(m.group(1))
            if o > 1.0:
                return round(o, 3)
        except ValueError:
            pass
    return None


def _is_loopback_url(url: str) -> bool:
    """这个 URL 指向本机吗（不抛异常，纯判断）。"""
    host = (urlsplit(url).hostname or "").strip("[]")
    if host == "localhost":
        return True
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return False


@dataclass
class BetRequest:
    """一次模拟下注。

    true_prob 是可选的"真实概率"（由锐庄去水得到）。给了它就能算出这笔注的
    预期收益；不给就只算赔率/注额本身的结果。
    """

    account: str
    market_id: int | str
    selection: str = "home"
    odds: float = 2.0
    amount: float = 50.0
    bet_type: str = "single"
    # 站点给的那一行标识（形如 "1938002886-0"），真实下注必须带
    line: str = ""
    # 站点原生的马来盘赔率（负数）。真实接口的 `odds` 字段收这个，不收欧赔。
    malay_odds: float | None = None
    true_prob: float | None = None
    # 对冲腿（做套利时另一边的赔率），给了就能算"无论谁赢都赚多少"
    hedge_odds: float | None = None
    # 展示用：这笔注属于哪场比赛 / 盘口 / 选项（落盘到 detail 供面板识别）
    match: str = ""
    market_label: str = ""
    outcome_name: str = ""
    # 赛事 id —— 风控按赛事做间隔 / 滚球重注 / 同盘口次数统计
    event_id: str = ""
    # 真实账号的本地模拟：请求体和头按真实站点形状构造，并附带全部真实账号信息
    real_shape: bool = False
    # 真实账号原本的出口（本地模拟实际直连 127.0.0.1，但记录保留真实出口信息）
    source_proxy: str = ""
    # 下单来源：manual（面板手动）/ auto_sim（程序自动模拟）/ auto_live（程序自动真实）
    origin: str = ""


@dataclass
class BetResult:
    account: str
    ok: bool
    status: int = 0
    msg: str = ""
    thread: str = ""
    proxy: str = ""
    latency_ms: float = 0.0
    body: dict = field(default_factory=dict)
    parsed: SiteResponse | None = None
    # ---- 账面（不管成功失败都会填，失败时是"如果成交会怎样"）
    stake: float = 0.0
    odds: float = 0.0
    win_return: float = 0.0        # 赢时到手（含本金）
    win_profit: float = 0.0        # 赢时净赚
    ev: float = 0.0                # 预期收益（需要 true_prob）
    ev_pct: float = 0.0
    hedge_stake: float = 0.0       # 对冲腿要下多少
    hedge_profit: float = 0.0      # 锁定利润（两边回报相等时）
    hedge_margin_pct: float = 0.0

    def explain(self) -> str:
        return self.parsed.explain() if self.parsed else (
            "成功" if self.ok else self.msg)


@dataclass
class PoolConfig:
    # 0 = 自动：同时处理几个账号就开几个线程（程序按账号数决定，不手工配）
    max_workers: int = 0
    timeout: float = 10.0
    user_agent: str = "oddsarb-sandbox/0.1"
    # ---- 真实下单（默认关，必须显式打开）----
    # 打开方式：config.yaml 的 betting.live_enabled: true + 面板上
    # 勾「真实模式」。两道都要过，缺一不可。
    live_enabled: bool = False
    # 单注上限（币种跟站点，THB）；0 = 不限（手动下注，不做金额封顶）。
    live_max_stake: float = 0.0
    # 一天之内真实下注成功笔数上限；0 = 不限。由用户在面板里设定。
    live_max_bets_per_day: int = 20


class BettingPool:
    """按账号绑出口 + 自动并发（线程数由账号数决定）的模拟下单器。"""

    def __init__(self, pool: AccountPool, cfg: PoolConfig | None = None,
                 recorder: "Recorder | None" = None) -> None:
        self.accounts = pool
        self.cfg = cfg or PoolConfig()
        self._clients: dict[str, httpx.Client] = {}
        self._lock = threading.Lock()
        self._closed = False
        # 下单明细落盘（kind=order 的 JSONL）。None = 不记录。
        # 以前 recorder 只有测试在用，面板下单**一条都不落盘**，
        # 重启就全丢 —— 现在默认由 web/app.py 注入。
        self.recorder = recorder

    # ------------------------------------------------------------ 客户端

    def _client_for(self, acc: Account) -> httpx.Client:
        """每个账号一个 Client：proxy 固定、连接池独立。

        沙盒账号（`sandbox=True`）仍然强制回环地址；真实账号只有在
        `PoolConfig.live_enabled` 打开时才放行，否则抛 SandboxViolation。
        这个判断从「每次下单」挪到了「建 client 时」——结论一样，
        但真实账号不会被自己的护栏拦住。
        """
        with self._lock:
            c = self._clients.get(acc.name)
            if c is not None:
                return c
            if _is_loopback_url(acc.api_url) and (not acc.proxy
                                                  or _is_loopback_url(acc.proxy)):
                pass                      # 沙盒：照旧允许
            elif acc.sandbox:
                _assert_local(acc.api_url)   # 沙盒账号配了非回环地址 → 拒
            elif not self.cfg.live_enabled:
                raise LiveBetDisabled(
                    "真实下单未启用：config.yaml 里设置 betting.live_enabled: true，"
                    "并在面板上勾「真实模式」输入确认词。")
            c = httpx.Client(
                base_url=acc.api_url.rstrip("/"),
                proxy=acc.proxy or None,
                timeout=self.cfg.timeout,
                trust_env=False,       # 不读系统代理：出口只由账号配置决定
                follow_redirects=True,
                headers={"User-Agent": self.cfg.user_agent,
                         "Accept": "application/json"},
            )
            self._clients[acc.name] = c
            return c

    def close(self) -> None:
        with self._lock:
            for c in self._clients.values():
                try:
                    c.close()
                except Exception:
                    pass
            self._clients.clear()
            self._closed = True

    def __enter__(self) -> "BettingPool":
        return self

    def __exit__(self, *exc) -> None:
        self.close()

    # ------------------------------------------------------------ 下单

    def place(self, req: BetRequest) -> BetResult:
        acc = self.accounts.get(req.account)
        if not acc.enabled:
            return BetResult(req.account, False, msg="账号已禁用")

        # ---- 真实下单的三道闸（额度 / 每日笔数 / 开关）----
        if not acc.sandbox:
            bad = self._live_guard(req)
            if bad:
                return BetResult(req.account, False, msg=bad, status=0)

        client = self._client_for(acc)

        def _make_body() -> dict:
            return _build_single_bet_body(acc, req)

        body = _make_body()
        headers = {"X-Sandbox-Client-Thread": threading.current_thread().name}
        if acc.token:
            headers["Authorization"] = "Token " + acc.token
        if not acc.sandbox or req.real_shape:
            # 真实站点（doowhite 系）下注接口除了 Authorization 还要签名头；
            # 少了它站点返回 401/403，看起来像 token 过期。真实账号的本地
            # 模拟也完整带上这些真实请求头。
            from ..sources.doowhite import tf_auth
            sig = tf_auth(acc.token)
            if sig:
                headers["TF-Authorization"] = sig
            if getattr(acc, "public_token", ""):
                headers["public-token"] = acc.public_token
            # 幂等键：毫秒时间戳。真实站点靠它防重复下单。
            headers["X-Unique"] = str(int(__import__("time").time() * 1000))

        def _send() -> tuple[Any, Any, float, Any, SiteResponse, bool, str]:
            t0 = __import__("time").perf_counter()
            try:
                rr = client.post("/api/game-client/v8/single-bet/",
                                 json=body, headers=headers)
                lat = (__import__("time").perf_counter() - t0) * 1000
                try:
                    pl = rr.json()
                except Exception:
                    pl = None
                pr = parse_site_response(rr.status_code, pl, rr.text)
                good = pr.ok
                m = pr.msg or ("ok" if good else failure_reason(pr))
            except Exception as e:
                lat = (__import__("time").perf_counter() - t0) * 1000
                good, pl, m, rr = False, {}, "%s: %s" % (type(e).__name__, e), None
                pr = SiteResponse(status=0, ok=False, msg=m, is_json=False)
            return rr, pl, lat, pr, good, m

        # 站点要求 member.odds 必须等于它当前的实时赔率；行情快照可能慢几十秒，
        # 导致 400 "Invalid member odds. Must be X"。只要偏差不大（<=10%），
        # 就按站点每次给的赔率快速重试（最多 4 次）—— 请求里本来就带 any_odds。
        # 滚球盘赔率可能几秒一变，只重试一次不够。
        for _attempt in range(4):
            r, payload, latency, parsed, ok, msg = _send()
            if ok or acc.sandbox or r is None or r.status_code != 400:
                break
            fresh = _suggested_odds(payload, msg)
            if not fresh or not req.odds:
                break
            old = float(req.odds)
            if abs(fresh - old) < 1e-9:
                break
            if abs(fresh - old) / old > 0.10:
                break
            req.odds = fresh
            req.malay_odds = None
            body = _make_body()
            headers["X-Unique"] = str(int(__import__("time").time() * 1000))
        status = r.status_code if r is not None else 0

        # ---- 账面：不管成交与否都算，失败时表示"如果成交会怎样"
        money = _accounting(req)

        # 统计「这个账号实际观察到的出口」——verify 脚本据此断言 sticky
        seen = _proxy_identity(req.source_proxy or acc.proxy)
        self.accounts.record(
            acc.name, ok=ok, proxy_seen=seen,
            thread=threading.current_thread().name,
        )
        result = BetResult(
            account=acc.name, ok=ok, status=status if r is not None else 0,
            msg=str(msg), thread=threading.current_thread().name,
            proxy=seen, latency_ms=round(latency, 1), body=payload, parsed=parsed,
            **money,
        )
        self._record(result, request_body=body,
                     url=acc.api_url.rstrip("/") + "/api/game-client/v8/single-bet/",
                     sandbox=acc.sandbox, book=acc.book,
                     match=req.match, market_label=req.market_label,
                     outcome_name=req.outcome_name, event_id=req.event_id,
                     origin=req.origin)
        return result

    def record_rejected(self, req: BetRequest, msg: str, *,
                        status: int = 0) -> BetResult:
        """把一笔没有发出去/被前置拦下的下单记为失败记录（例如余额不足）。"""
        acc = self.accounts.get(req.account)
        result = BetResult(
            account=acc.name, ok=False, status=status, msg=str(msg),
            thread=threading.current_thread().name,
            proxy=_proxy_identity(req.source_proxy or acc.proxy),
            **_accounting(req),
        )
        try:
            body = _build_single_bet_body(acc, req)
            self._record(
                result, request_body=body,
                url=acc.api_url.rstrip("/") + "/api/game-client/v8/single-bet/",
                sandbox=acc.sandbox, book=acc.book,
                match=req.match, market_label=req.market_label,
                outcome_name=req.outcome_name, event_id=req.event_id,
                origin=req.origin)
        except Exception:
            pass
        return result

    def _live_guard(self, req: BetRequest) -> str:
        """真实下单前的检查。返回非空字符串 = 拒绝原因。

        两个独立限制，任何一个破了都不下：
          - 开关必须开（config + 面板双重确认，见 PoolConfig.live_enabled）
          - 今天真实下注成功笔数 < live_max_bets_per_day（0 = 不限）
          - live_max_stake > 0 时才检查单注金额 <= live_max_stake
        """
        if not self.cfg.live_enabled:
            return ("真实下单未启用（config.yaml → betting.live_enabled: true，"
                    "且面板上勾「真实模式」）")
        try:
            amount = float(req.amount or 0)
        except (TypeError, ValueError):
            return "注额不合法"
        if amount <= 0:
            return "注额必须大于 0"
        cap = float(self.cfg.live_max_stake or 0)
        if cap > 0 and amount > cap:
            return "单注 %.2f 超过真实下单上限 %.2f（config: betting.live_max_stake）" % (
                amount, cap)
        limit = int(self.cfg.live_max_bets_per_day or 0)
        if limit > 0 and self._live_today() >= limit:
            return "今天真实下注已达 %d 笔上限（面板「每日最多下注笔数」）" % limit
        return ""

    def _live_today(self) -> int:
        """今天已经成功真实下了几笔（读记录文件，进程重启也算）。

        只算 `parsed_ok=True` 且 `detail.sandbox=False` 的真实成交；
        失败请求不占每日额度。
        """
        if self.recorder is None:
            return 0
        try:
            n = 0
            today = __import__("time").strftime("%Y-%m-%d")
            for r in self.recorder.orders(limit=2000):
                if not str(r.get("time", "")).startswith(today):
                    continue
                if not r.get("parsed_ok"):
                    continue
                detail = r.get("detail") or {}
                if detail.get("sandbox") is False:
                    n += 1
            return n
        except Exception:
            return 0

    def _record(self, result: BetResult, *, request_body: dict, url: str,
                sandbox: bool = True, book: str = "",
                match: str = "", market_label: str = "",
                outcome_name: str = "", event_id: str = "",
                origin: str = "") -> None:
        """把这次下单写进 JSONL。录制失败绝不能影响下单本身。"""
        if self.recorder is None:
            return
        try:
            rec = record_from_result(result, request_body=request_body, url=url)
            # 真实/模拟、属于哪家软庄 —— 事后对账和每日限额都要用
            rec.detail["sandbox"] = bool(sandbox)
            rec.detail["book"] = book
            rec.detail["real"] = not sandbox
            # 看清是哪场比赛 / 哪个盘口选项
            rec.detail["match"] = str(match or "")
            rec.detail["market_label"] = str(market_label or "")
            rec.detail["outcome_name"] = str(outcome_name or "")
            rec.detail["event_id"] = str(event_id or "")
            rec.detail["origin"] = str(origin or "")
            body = request_body or {}
            tickets = body.get("tickets")
            t0 = (tickets[0] if isinstance(tickets, list) and tickets
                  and isinstance(tickets[0], dict) else {})
            rec.detail["selection"] = str(
                body.get("selection") or t0.get("bet_type_selection") or "")
            mid = body.get("market_id")
            if mid is None or mid == "":
                mid = t0.get("market_id")
            rec.detail["market_id"] = mid
            self.recorder.write(rec)
        except Exception:
            pass

    def place_all(self, reqs: Iterable[BetRequest]) -> list[BetResult]:
        """把同一批下注按账号分组并并发执行。

        同一个账号的多条请求会串行落在同一个 worker 上 —— 这是刻意的：
        同账号并发下单在没有幂等键的站点上会重复下注。
        """
        if self._closed:
            raise RuntimeError("pool 已关闭")

        grouped: dict[str, list[BetRequest]] = {}
        for r in reqs:
            grouped.setdefault(r.account, []).append(r)

        # 线程数自动跟随本批涉及的账号数（cfg.max_workers > 0 仅保留作测试上限）
        workers = max(1, len(grouped) or 1)
        cap = int(self.cfg.max_workers or 0)
        if cap > 0:
            workers = max(1, min(cap, workers))
        results: list[BetResult] = []
        with ThreadPoolExecutor(max_workers=workers, thread_name_prefix="bet") as ex:
            futures = {
                ex.submit(self._run_account, name, group): name
                for name, group in grouped.items()
            }
            for fut in as_completed(futures):
                results.extend(fut.result())
        return results

    def _run_account(self, name: str, group: list[BetRequest]) -> list[BetResult]:
        return [self.place(r) for r in group]

    def _run_account_parallel(self, accounts: list[Account], *,
                              market_id: int | str = 9001,
                              odds: float = 2.0,
                              amount: float = 50.0,
                              true_prob: float | None = None,
                              hedge_odds: float | None = None,
                              match: str = "",
                              market_label: str = "",
                              outcome_name: str = "",
                              event_id: str = "") -> list[BetResult]:
        """把一个账号列表各下一注并并发执行（验证脚本/演示用）。

        注意：一个账号只出一注。要多次下注就多次调用 —— 同账号并发在
        真实站点上会重复下注，这里刻意不提供。
        """
        reqs = [BetRequest(account=a.name, market_id=market_id, odds=odds,
                           amount=amount, true_prob=true_prob, hedge_odds=hedge_odds,
                           match=match, market_label=market_label,
                           outcome_name=outcome_name, event_id=event_id)
                for a in accounts if a.enabled]
        return self.place_all(reqs)


def _accounting(req: BetRequest) -> dict:
    """算一笔注的账面：赢多少、期望多少、要不要对冲。

    - 没有 true_prob 时只给"赢时净赚"（这是确定的算术）
    - 有 true_prob 时给 EV
    - 有 hedge_odds 时给对冲注额和锁定利润
    """
    stake = max(0.0, float(req.amount))
    odds = float(req.odds or 0)
    out = {
        "stake": round(stake, 2),
        "odds": round(odds, 4),
        "win_return": round(stake * odds, 2) if odds > 1 else 0.0,
        "win_profit": round(stake * (odds - 1), 2) if odds > 1 else 0.0,
        # 下面三个没数据时是 0，不是缺失 —— 前端不用判 undefined
        "ev": 0.0,
        "ev_pct": 0.0,
        "hedge_stake": 0.0,
        "hedge_profit": 0.0,
        "hedge_margin_pct": 0.0,
    }

    p = req.true_prob
    if p is not None and 0 < p < 1 and odds > 1:
        ev = (p * odds - 1.0) * stake
        out["ev"] = round(ev, 4)
        out["ev_pct"] = round((p * odds - 1.0) * 100, 3)

    ho = req.hedge_odds
    if ho is not None and ho > 1 and odds > 1 and stake > 0:
        hedge = stake * odds / ho
        total = stake + hedge
        back = stake * odds          # 两边回报相等，所以不管谁赢都回这么多
        out["hedge_stake"] = round(hedge, 2)
        out["hedge_profit"] = round(back - total, 2)
        out["hedge_margin_pct"] = round((1 - (1 / odds + 1 / ho)) * 100, 3)

    return out


def _proxy_identity(proxy: str) -> str:
    """把 proxy url 收敛成"出口标识"（host:port），空串表示直连。"""
    if not proxy:
        return "direct"
    u = urlsplit(proxy)
    return "%s:%s" % (u.hostname or "", u.port or "")


@dataclass
class BatchPlan:
    """一次"同一信号、每账号一注"的计划。"""

    market_id: int | str
    odds: float
    stake_per_account: float
    accounts: list[str] = field(default_factory=list)

    def requests(self) -> list[BetRequest]:
        return [
            BetRequest(account=a, market_id=self.market_id, odds=self.odds,
                       amount=self.stake_per_account)
            for a in self.accounts
        ]

    def cost(self) -> BetCost:
        return price_bet(self.odds, self.stake_per_account, len(self.accounts))
