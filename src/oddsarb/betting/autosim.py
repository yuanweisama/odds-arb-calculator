"""自动模拟下注的选单逻辑（纯函数，无 IO / 无网络）。

只做两件事：
1. 从引擎快照的机会里，按策略给出的 ``should_bet`` 挑出"还没下过"的机会；
2. 结合当天已落盘的下单记录，做去重和每日笔数上限。

真正的下单由 ``web/app.py`` 的后台线程完成；所有启用账号（沙盒 + 真实）
都**只走本地模拟盘**，不会生成任何真实下注计划。
"""

from __future__ import annotations

import time
from dataclasses import dataclass
from typing import Any, Iterable, Mapping

from ..sources.base import SHARP_BOOK
from .guards import guard_bet, synthetic_record


@dataclass(frozen=True)
class AutoBetPlan:
    """一条准备交给沙盒账号的模拟下注计划。"""

    key: str
    book: str
    market_id: Any
    selection: str
    odds: float
    amount: float
    hedge_odds: float | None
    match: str
    market_label: str
    outcome_name: str
    kind: str
    profit_pct: float
    event_id: str = ""


def _soft_leg(opp: dict) -> dict:
    legs = opp.get("legs") or []
    return next(
        (l for l in legs
         if isinstance(l, dict) and l.get("book") != SHARP_BOOK),
        {},
    )


def _sharp_leg(opp: dict) -> dict:
    legs = opp.get("legs") or []
    return next(
        (l for l in legs
         if isinstance(l, dict) and l.get("book") == SHARP_BOOK),
        {},
    )


def order_key_from_body(body: dict | None, detail: dict | None = None) -> str:
    """从下单记录的请求体里还原去重 key（market_id|selection）。"""
    b = body or {}
    d = detail or {}
    tickets = b.get("tickets")
    t0 = tickets[0] if isinstance(tickets, list) and tickets and isinstance(
        tickets[0], dict) else {}
    mid = b.get("market_id")
    if mid is None or mid == "":
        mid = t0.get("market_id")
    if mid is None or mid == "":
        mid = d.get("market_id")
    sel = (b.get("selection") or t0.get("bet_type_selection")
           or d.get("selection") or "home")
    if mid is None or mid == "":
        return ""
    return "%s|%s" % (mid, sel)


def _today_orders(records: Iterable[dict], today: str | None,
                  *, sandbox: bool) -> list[dict]:
    day = today or time.strftime("%Y-%m-%d")
    out: list[dict] = []
    for r in records or []:
        if not isinstance(r, dict):
            continue
        if not str(r.get("time") or "").startswith(day):
            continue
        detail = r.get("detail") or {}
        if detail.get("sandbox") is not sandbox:
            continue
        out.append(r)
    return out


def _today_count(records: Iterable[dict], today: str | None,
                 *, sandbox: bool) -> int:
    return sum(1 for r in _today_orders(records, today, sandbox=sandbox)
               if r.get("parsed_ok"))


def sandbox_today_orders(records: Iterable[dict],
                         today: str | None = None) -> list[dict]:
    """今天已经下过的模拟单记录（沙盒账号 + 真实账号的模拟单都算）。"""
    return _today_orders(records, today, sandbox=True)


def real_today_orders(records: Iterable[dict],
                      today: str | None = None) -> list[dict]:
    """今天已经下过的真实单记录（detail.sandbox == False）。"""
    return _today_orders(records, today, sandbox=False)


def sandbox_today_count(records: Iterable[dict],
                        today: str | None = None) -> int:
    """今天成功的模拟笔数（失败请求不占每日额度，和真实下注一致）。"""
    return _today_count(records, today, sandbox=True)


def real_today_count(records: Iterable[dict],
                     today: str | None = None) -> int:
    """今天成功的真实笔数（失败请求不占额度）。"""
    return _today_count(records, today, sandbox=False)


def pick_auto_bets(
    opportunities: Iterable[dict],
    *,
    records: Iterable[dict],
    seen: Iterable[str],
    max_today: int = 0,
    today: str | None = None,
    sandbox: bool = True,
    strategy: Mapping[str, Any] | None = None,
    all_records: Iterable[dict] | None = None,
    data_age: float | None = None,
    account_balance: float | None = None,
    live: bool | None = None,
    now: float | None = None,
    rejections: list[dict] | None = None,
) -> list[AutoBetPlan]:
    """挑出应该自动模拟/真实下注的机会。

    - 只收 ``should_bet`` 的机会（策略阈值已经在引擎里算过）
    - 同一个 ``market_id|selection`` 当天只下一次（包括手工下过的）
    - ``max_today == 0`` 表示不限；否则今天成功笔数达到上限就不再出计划
    - ``sandbox=True`` 只看模拟记录去重；``sandbox=False`` 只看真实记录去重
    - 传了 ``strategy`` 时再走一遍 ``guards.guard_bet``（决策模式/区间/新鲜度/
      余额/总注额/间隔/同盘口次数/滚球重注）；同一批里被接受的机会会写进
      临时的内存记录，所以同一次 tick 里多条信号不会绕过间隔和次数上限。
    - 传了 ``rejections`` 列表时，把被跳过的机会和原因追加进去（只用于日志/分析，
      不影响选单结果）。
    """
    day = today or time.strftime("%Y-%m-%d")
    now_ts = time.time() if now is None else float(now)
    recs = list(records or [])
    working = list(recs)
    if all_records is None:
        working_all = working
    else:
        working_all = [r for r in all_records if isinstance(r, dict)]
    done_today = _today_orders(recs, day, sandbox=sandbox)
    used_keys = set(seen or ())
    for r in done_today:
        k = order_key_from_body(r.get("request_body"), r.get("detail"))
        if k:
            used_keys.add(k)

    def _reject(opp: dict, reason: str, *, key: str = "",
                market_id: Any = None, selection: str = "",
                odds: float | None = None) -> None:
        if rejections is None:
            return
        soft = _soft_leg(opp)
        mid = market_id if market_id not in (None, "") else (
            soft.get("market_id") or opp.get("market_id"))
        sel = selection or str(soft.get("outcome_key") or "home")
        try:
            pct = float(opp.get("profit_pct") or opp.get("ev_pct") or 0.0)
        except (TypeError, ValueError):
            pct = 0.0
        rejections.append({
            "id": str(opp.get("id") or ""),
            "book": str(opp.get("book") or soft.get("book") or ""),
            "match": str(opp.get("match") or ""),
            "market_label": str(opp.get("market_label") or ""),
            "outcome_name": str(soft.get("outcome_name") or sel),
            "selection": sel,
            "market_id": mid,
            "odds": odds if odds is not None else soft.get("odds"),
            "profit_pct": pct,
            "key": key or "%s|%s" % (mid, sel),
            "reason": reason,
        })

    remaining: int | None = None
    if max_today and int(max_today) > 0:
        remaining = max(0, int(max_today)
                        - _today_count(recs, day, sandbox=sandbox))
        if remaining <= 0:
            if rejections is not None:
                rejections.append({
                    "id": "", "book": "", "match": "", "market_label": "",
                    "outcome_name": "", "selection": "", "market_id": None,
                    "odds": None, "profit_pct": 0.0, "key": "",
                    "reason": "达到今日自动下注上限 %d 笔" % int(max_today),
                })
            return []

    # 引擎快照已经按收益从高到低排序；这里再兜底一次，避免调用方乱序
    ranked = sorted(
        (o for o in (opportunities or []) if isinstance(o, dict)),
        key=lambda o: -float(o.get("profit_pct") or o.get("ev_pct") or 0.0),
    )
    plans: list[AutoBetPlan] = []
    for opp in ranked:
        if not opp.get("should_bet"):
            _reject(opp, "策略未给出下注信号（should_bet=false）")
            continue
        kind = str(opp.get("kind") or "")
        profit_pct = float(opp.get("profit_pct") or opp.get("ev_pct") or 0.0)
        ev_pct = float(opp.get("ev_pct") or opp.get("profit_pct") or 0.0)
        if strategy is not None:
            mode = str((strategy or {}).get("decision_mode") or "surebet").lower()
            expected = "value" if mode == "value" else "arb"
            if kind and kind != expected:
                _reject(opp, "当前决策模式为 %s，不接受 %s 机会" % (mode, kind))
                continue
        soft = _soft_leg(opp)
        sharp = _sharp_leg(opp)
        if not soft:
            _reject(opp, "机会缺少软庄腿")
            continue
        market_id = soft.get("market_id")
        if market_id is None or market_id == "":
            market_id = opp.get("market_id")
        if market_id is None or market_id == "":
            _reject(opp, "机会缺少 market_id")
            continue
        selection = str(soft.get("outcome_key") or "home")
        key = "%s|%s" % (market_id, selection)
        if key in used_keys:
            _reject(opp, "今日已下过/已处理", key=key,
                    market_id=market_id, selection=selection)
            continue
        try:
            odds = float(soft.get("odds") or 0.0)
            amount = float(soft.get("stake") or 0.0)
        except (TypeError, ValueError):
            _reject(opp, "赔率/注额不是数字", key=key,
                    market_id=market_id, selection=selection)
            continue
        if odds <= 1.0:
            _reject(opp, "赔率不合法", key=key, market_id=market_id,
                    selection=selection, odds=odds)
            continue
        if amount <= 0 and strategy is None:
            amount = 50.0
        hedge_odds: float | None = None
        try:
            if sharp.get("odds") is not None:
                h = float(sharp.get("odds"))
                if h > 1.0:
                    hedge_odds = h
        except (TypeError, ValueError):
            hedge_odds = None
        match = str(opp.get("match") or "")
        market_label = str(opp.get("market_label") or "")
        outcome_name = str(soft.get("outcome_name") or selection)
        event_id = str(opp.get("event_id") or "")
        pin_odds = opp.get("pin_opp_odds")
        if pin_odds is None:
            pin_odds = hedge_odds
        amount = round(amount, 2)
        if strategy is not None:
            reason = guard_bet(
                strategy,
                odds=odds,
                pin_odds=pin_odds,
                amount=amount,
                data_age=data_age,
                live=bool(opp.get("live")) if live is None else bool(live),
                account_balance=account_balance,
                records=working,
                all_records=working_all,
                market_id=market_id,
                selection=selection,
                match=match,
                market_label=market_label,
                event_id=event_id,
                kind=kind,
                profit_pct=profit_pct,
                ev_pct=ev_pct,
                sandbox=sandbox,
                today=day,
                now=now_ts,
            )
            if reason:
                _reject(opp, reason, key=key, market_id=market_id,
                        selection=selection, odds=odds)
                continue
        plans.append(AutoBetPlan(
            key=key,
            book=str(soft.get("book") or opp.get("book") or ""),
            market_id=market_id,
            selection=selection,
            odds=odds,
            amount=amount,
            hedge_odds=hedge_odds,
            match=match,
            market_label=market_label,
            outcome_name=outcome_name,
            kind=kind,
            profit_pct=profit_pct,
            event_id=event_id,
        ))
        used_keys.add(key)
        if strategy is not None:
            synthetic = synthetic_record(
                market_id=market_id, selection=selection, match=match,
                event_id=event_id, amount=amount, sandbox=sandbox,
                ts=now_ts, ok=True, outcome_name=outcome_name,
                market_label=market_label)
            working.append(synthetic)
            if working_all is not working:
                working_all.append(synthetic)
        if remaining is not None:
            remaining -= 1
            if remaining <= 0:
                break
    return plans
