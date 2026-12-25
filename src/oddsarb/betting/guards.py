"""下单风控 / 行情新鲜度 / 区间过滤（纯函数，对齐幸运星）。

所有判断都只吃数字和记录列表，不碰 IO / 网络，方便单元测试。

风控项与幸运星的 ``client_engine._guards`` / ``_apply_strategy`` 对应：
  - 软庄赔率区间 min_odds / max_odds
  - 锐庄反向边赔率区间 min_pin_odds / max_pin_odds
  - 决策模式互斥 + min/max_profit_pct / min_ev_pct
  - 行情新鲜度 bet_max_age_sec / odds_max_age_sec
  - 账户余额区间 min_balance / max_balance
  - 当日总注额 max_total_stake / 总笔数 max_total_bets（只算成功单）
  - 滚球禁止重复下注 no_live_rebet
  - 同一赛事下注间隔 bet_interval_sec
  - 同一盘口/比赛最多下注次数 max_bets_per_match + bet_limit_scope
"""

from __future__ import annotations

import math
import time
from typing import Any, Iterable, Mapping

# 与 calc.DEFAULT_STRATEGY 保持一致；这里不 import calc，避免循环依赖
_DEFAULTS: dict[str, Any] = {
    "decision_mode": "surebet",
    "min_odds": 1.1,
    "max_odds": 6.0,
    "min_profit_pct": 1.0,
    "max_profit_pct": 200.0,
    "min_ev_pct": 1.0,
    "min_pin_odds": 1.2,
    "max_pin_odds": 4.0,
    "bet_max_age_sec": 15.0,
    "odds_max_age_sec": 45.0,
    "bet_interval_sec": 180.0,
    "max_bets_per_match": 1,
    "bet_limit_scope": "market",
    "max_total_stake": 0.0,
    "max_total_bets": 0,
    "min_balance": 0.0,
    "max_balance": 0.0,
    "no_live_rebet": False,
}


def _f(v: Any, default: float = 0.0) -> float:
    try:
        x = float(v)
    except (TypeError, ValueError):
        return default
    return x if math.isfinite(x) else default


def _i(v: Any, default: int = 0) -> int:
    try:
        return int(float(v))
    except (TypeError, ValueError):
        return default


def _get(strategy: Mapping[str, Any] | None, key: str) -> Any:
    if strategy and key in strategy:
        return strategy[key]
    return _DEFAULTS.get(key)


def effective_freshness_limit(strategy: Mapping[str, Any] | None) -> float:
    """行情允许的最大年龄（秒）。0 = 不限制。

    幸运星里下单前看 ``bet_max_age_sec``（缺省回退 ``odds_max_age_sec``），
    后台校验看 ``odds_max_age_sec``；本地一体化取已有配置里更严格的那个。
    两个键都没写时按幸运星默认 15 秒。
    """
    s = dict(strategy or {})
    keys = [k for k in ("bet_max_age_sec", "odds_max_age_sec") if k in s]
    if not keys:
        return float(_DEFAULTS["bet_max_age_sec"])
    limits: list[float] = []
    for k in keys:
        v = _f(s.get(k), 0.0)
        if v > 0:
            limits.append(v)
    return min(limits) if limits else 0.0


def has_balance_limits(strategy: Mapping[str, Any] | None) -> bool:
    return (_f(_get(strategy, "min_balance"), 0.0) > 0
            or _f(_get(strategy, "max_balance"), 0.0) > 0)


# ---------------------------------------------------------------- 记录解析


def _detail(r: dict) -> dict:
    d = r.get("detail")
    return d if isinstance(d, dict) else {}


def _body(r: dict) -> dict:
    b = r.get("request_body")
    return b if isinstance(b, dict) else {}


def _rec_event_id(r: dict) -> str:
    return str(_detail(r).get("event_id") or _body(r).get("event_id") or "")


def _rec_match(r: dict) -> str:
    return str(_detail(r).get("match") or _body(r).get("match") or "")


def _rec_market_id(r: dict) -> Any:
    d, b = _detail(r), _body(r)
    mid = d.get("market_id")
    if mid is None or mid == "":
        mid = b.get("market_id")
    if mid is None or mid == "":
        tickets = b.get("tickets")
        if isinstance(tickets, list) and tickets and isinstance(tickets[0], dict):
            mid = tickets[0].get("market_id")
    return mid


def _rec_selection(r: dict) -> str:
    d, b = _detail(r), _body(r)
    sel = d.get("selection") or b.get("selection")
    if not sel:
        tickets = b.get("tickets")
        if isinstance(tickets, list) and tickets and isinstance(tickets[0], dict):
            sel = tickets[0].get("bet_type_selection")
    return str(sel or "")


def _rec_ts(r: dict) -> float:
    try:
        ts = float(r.get("ts") or 0.0)
        if math.isfinite(ts) and ts > 0:
            return ts
    except (TypeError, ValueError):
        pass
    t = str(r.get("time") or "")
    try:
        return time.mktime(time.strptime(t[:19], "%Y-%m-%d %H:%M:%S"))
    except (ValueError, OverflowError):
        return 0.0


def _rec_stake(r: dict) -> float:
    d = _detail(r)
    v = _f(d.get("stake"), 0.0)
    if v <= 0:
        v = _f(_body(r).get("amount"), 0.0)
    return v


def _day_of(r: dict) -> str:
    t = str(r.get("time") or "")
    if len(t) >= 10:
        return t[:10]
    ts = _rec_ts(r)
    if ts > 0:
        return time.strftime("%Y-%m-%d", time.localtime(ts))
    return ""


def _norm(s: Any) -> str:
    return " ".join(str(s or "").strip().lower().split())


def _has_event_key(event_id: str, match: str) -> bool:
    return bool(str(event_id or "").strip() or str(match or "").strip())


def _same_event(r: dict, event_id: str, match: str) -> bool:
    reid = _rec_event_id(r)
    cid = str(event_id or "").strip()
    if cid and reid:
        return cid == reid
    rm = _rec_match(r)
    cm = str(match or "").strip()
    if cm and rm:
        return _norm(cm) == _norm(rm)
    return False


def _same_market(r: dict, market_id: Any) -> bool:
    if market_id is None or market_id == "":
        return False
    rid = _rec_market_id(r)
    if rid is None or rid == "":
        return False
    return str(rid) == str(market_id)


def _same_sandbox(r: dict, sandbox: bool) -> bool:
    return _detail(r).get("sandbox") is bool(sandbox)


# ---------------------------------------------------------------- 主入口


def guard_bet(
    strategy: Mapping[str, Any] | None,
    *,
    odds: float,
    pin_odds: float | None = None,
    amount: float | None = None,
    data_age: float | None = None,
    live: bool = False,
    account_balance: float | None = None,
    records: Iterable[dict] = (),
    all_records: Iterable[dict] | None = None,
    market_id: Any = None,
    selection: str = "",
    match: str = "",
    market_label: str = "",
    event_id: str = "",
    kind: str = "",
    profit_pct: float | None = None,
    ev_pct: float | None = None,
    sandbox: bool = True,
    today: str | None = None,
    now: float | None = None,
) -> str:
    """检查一笔准备下的注。返回空串 = 允许；非空 = 拒绝原因。"""
    strat = strategy if isinstance(strategy, Mapping) else {}
    now_ts = time.time() if now is None else float(now)
    day = today or time.strftime("%Y-%m-%d", time.localtime(now_ts))

    # ---- 注额 / 赔率合法性 ----
    if amount is not None:
        amt = _f(amount, 0.0)
        if not math.isfinite(float(amount)) or amt <= 0:
            return "注额必须大于 0"
    try:
        o = float(odds)
    except (TypeError, ValueError):
        return "赔率不合法"
    if not math.isfinite(o) or o <= 1.0:
        return "赔率不合法"
    min_odds = _f(_get(strat, "min_odds"), 1.0)
    max_odds = _f(_get(strat, "max_odds"), 999.0)
    if min_odds > 0 and o < min_odds:
        return "软庄赔率 %.2f 低于下限 %s" % (o, min_odds)
    if max_odds > 0 and o > max_odds:
        return "软庄赔率 %.2f 高于上限 %s" % (o, max_odds)

    # ---- 锐庄反向边赔率区间 ----
    if pin_odds is not None:
        try:
            po = float(pin_odds)
        except (TypeError, ValueError):
            return "锐庄赔率不合法"
        if not math.isfinite(po) or po <= 1.0:
            return "锐庄赔率不合法"
        min_pin = _f(_get(strat, "min_pin_odds"), 0.0)
        max_pin = _f(_get(strat, "max_pin_odds"), 0.0)
        if min_pin > 0 and po < min_pin:
            return "锐庄赔率 %.2f 低于下限 %s" % (po, min_pin)
        if max_pin > 0 and po > max_pin:
            return "锐庄赔率 %.2f 高于上限 %s" % (po, max_pin)

    # ---- 决策模式 + 利润 / EV 区间 ----
    mode = str(_get(strat, "decision_mode") or "surebet").lower()
    if kind:
        expected = "value" if mode == "value" else "arb"
        if kind != expected:
            return "当前决策模式为 %s，不接受 %s 机会" % (mode, kind)
        if mode == "value":
            v = ev_pct if ev_pct is not None else profit_pct
            v = _f(v, 0.0)
            min_ev = _f(_get(strat, "min_ev_pct"), 1.0)
            if v < min_ev:
                return "EV %.2f%% 低于下限 %s%%" % (v, min_ev)
        else:
            p = profit_pct if profit_pct is not None else ev_pct
            p = _f(p, 0.0)
            lo = _f(_get(strat, "min_profit_pct"), 1.0)
            hi = _f(_get(strat, "max_profit_pct"), 200.0)
            if p < lo:
                return "利润 %.2f%% 低于下限 %s%%" % (p, lo)
            if p > hi:
                return "利润 %.2f%% 超上限 %s%%(疑似错盘)" % (p, hi)

    # ---- 行情新鲜度 ----
    if data_age is not None:
        limit = effective_freshness_limit(strat)
        if limit > 0:
            try:
                age = float(data_age)
            except (TypeError, ValueError):
                age = limit + 1.0
            if not math.isfinite(age) or age < 0 or age > limit:
                return "行情已过期（%.1f 秒 > %.0f 秒）" % (
                    age if math.isfinite(age) else -1.0, limit)

    # ---- 账户余额区间 ----
    if has_balance_limits(strat):
        if account_balance is None:
            return "无法获取账户余额（已配置余额区间）"
        bal = _f(account_balance, float("nan"))
        if math.isnan(bal):
            return "账户余额不合法"
        min_b = _f(_get(strat, "min_balance"), 0.0)
        max_b = _f(_get(strat, "max_balance"), 0.0)
        if min_b > 0 and bal < min_b:
            return "账户余额 %.2f 低于下限 %.2f" % (bal, min_b)
        if max_b > 0 and bal > max_b:
            return "账户余额 %.2f 高于上限 %.2f" % (bal, max_b)

    # ---- 记录视图（按 sandbox 隔离；即时/次数只看今天）----
    rec_list = [r for r in (records or []) if isinstance(r, dict)]
    all_list = ([r for r in (all_records or []) if isinstance(r, dict)]
                if all_records is not None else rec_list)
    mine_today = [r for r in rec_list
                  if _same_sandbox(r, sandbox) and _day_of(r) == day]
    ok_today = [r for r in mine_today if r.get("parsed_ok")]
    mine_all = [r for r in all_list if _same_sandbox(r, sandbox)]

    # ---- 当日总笔数 / 总注额（只算成功单）----
    max_bets = _i(_get(strat, "max_total_bets"), 0)
    if max_bets > 0 and len(ok_today) >= max_bets:
        return "今日总下注已达 %d 笔上限" % max_bets
    max_total_stake = _f(_get(strat, "max_total_stake"), 0.0)
    if max_total_stake > 0:
        spent = sum(_rec_stake(r) for r in ok_today)
        if amount is not None and spent + _f(amount, 0.0) > max_total_stake + 1e-9:
            return "今日总注额 %.2f + %.2f 超过上限 %.2f" % (
                spent, _f(amount, 0.0), max_total_stake)
        if amount is None and spent >= max_total_stake:
            return "今日总注额 %.2f 已达上限 %.2f" % (spent, max_total_stake)

    # ---- 滚球禁止重复下注 ----
    if live and bool(_get(strat, "no_live_rebet")) and _has_event_key(event_id, match):
        if any(_same_event(r, event_id, match) for r in mine_all):
            return "滚球禁止重复下注（该赛事已下过）"

    # ---- 同一赛事下注间隔 ----
    interval = _f(_get(strat, "bet_interval_sec"), 0.0)
    if interval > 0 and _has_event_key(event_id, match):
        same_ev = [r for r in mine_today
                   if _same_event(r, event_id, match)]
        if same_ev:
            last = max(_rec_ts(r) for r in same_ev)
            elapsed = now_ts - last
            if last > 0 and elapsed < interval:
                remain = max(1, int(math.ceil(interval - elapsed)))
                return "该赛事下注间隔未到（还剩 %d 秒）" % remain

    # ---- 同一盘口 / 比赛最多下注次数 ----
    cap = _i(_get(strat, "max_bets_per_match"), 0)
    if cap > 0 and _has_event_key(event_id, match):
        scope = str(_get(strat, "bet_limit_scope") or "market").lower()
        if scope == "match":
            rows = [r for r in mine_today if _same_event(r, event_id, match)]
            unit = "该比赛"
        else:
            rows = [r for r in mine_today
                    if _same_event(r, event_id, match)
                    and _same_market(r, market_id)]
            unit = "该盘口"
        if len(rows) >= cap:
            return "%s今日下注已达 %d 笔上限" % (unit, cap)

    return ""


def synthetic_record(
    *,
    market_id: Any,
    selection: str = "",
    match: str = "",
    event_id: str = "",
    amount: float = 0.0,
    sandbox: bool = True,
    ts: float | None = None,
    ok: bool = True,
    outcome_name: str = "",
    market_label: str = "",
) -> dict:
    """构造一条内存里的成交记录，用于同一批多信号之间的连续风控计数。"""
    t = time.time() if ts is None else float(ts)
    return {
        "ts": t,
        "time": time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(t)),
        "kind": "order",
        "parsed_ok": bool(ok),
        "request_body": {
            "market_id": market_id,
            "selection": selection,
            "amount": amount,
            "event_id": event_id,
            "match": match,
        },
        "detail": {
            "sandbox": bool(sandbox),
            "market_id": market_id,
            "selection": selection,
            "stake": amount,
            "event_id": event_id,
            "match": match,
            "outcome_name": outcome_name,
            "market_label": market_label,
        },
    }
