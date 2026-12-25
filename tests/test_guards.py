"""风控 / 行情新鲜度 / 区间过滤单元测试（对齐幸运星）。"""

from __future__ import annotations

import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "src"))

from oddsarb import calc
from oddsarb.betting.guards import (
    effective_freshness_limit,
    guard_bet,
    has_balance_limits,
    synthetic_record,
)

NOW = time.mktime(time.strptime("2026-12-24 10:05:00", "%Y-%m-%d %H:%M:%S"))
DAY = "2026-12-24"


def _strat(**kw):
    s = dict(calc.DEFAULT_STRATEGY)
    s.update(kw)
    return s


def _rec(mid=1, sel="home", *, event_id="E1", match="A vs B", sandbox=True,
         ok=True, amount=50.0, ts=None, time=None):
    t = NOW - 60 if ts is None else ts
    return {
        "ts": t,
        "time": time or (DAY + " 10:00:00"),
        "kind": "order",
        "parsed_ok": ok,
        "request_body": {"market_id": mid, "selection": sel,
                         "amount": amount, "event_id": event_id,
                         "match": match},
        "detail": {"sandbox": sandbox, "market_id": mid, "selection": sel,
                   "stake": amount, "event_id": event_id, "match": match},
    }


# ---------------------------------------------------------------- 区间 / 模式


def test_freshness_limit_and_staleness():
    s = _strat()
    assert effective_freshness_limit(s) == 15.0
    assert guard_bet(s, odds=2.0, data_age=5) == ""
    assert "过期" in guard_bet(s, odds=2.0, data_age=16)
    assert "过期" in guard_bet(s, odds=2.0, data_age=-1)
    # 0 = 关闭
    off = _strat(bet_max_age_sec=0, odds_max_age_sec=0)
    assert effective_freshness_limit(off) == 0.0
    assert guard_bet(off, odds=2.0, data_age=999) == ""
    # 只有 odds_max_age_sec 时按它判断
    only_odds = {k: v for k, v in s.items() if k != "bet_max_age_sec"}
    assert guard_bet(only_odds, odds=2.0, data_age=44) == ""
    assert "过期" in guard_bet(only_odds, odds=2.0, data_age=46)


def test_soft_and_pin_odds_ranges():
    s = _strat()
    assert "低于下限" in guard_bet(s, odds=1.05)
    assert "高于上限" in guard_bet(s, odds=7.0)
    assert "锐庄赔率" in guard_bet(s, odds=2.0, pin_odds=1.1)
    assert "锐庄赔率" in guard_bet(s, odds=2.0, pin_odds=5.0)
    assert guard_bet(s, odds=2.0, pin_odds=2.5) == ""
    off = _strat(min_pin_odds=0, max_pin_odds=0)
    assert guard_bet(off, odds=2.0, pin_odds=10.0) == ""


def test_decision_mode_exclusive_and_thresholds():
    sb = _strat(min_profit_pct=1.0, max_profit_pct=10.0)
    assert guard_bet(sb, odds=2.0, kind="arb", profit_pct=5) == ""
    assert "决策模式" in guard_bet(sb, odds=2.0, kind="value", ev_pct=5)
    assert "低于下限" in guard_bet(sb, odds=2.0, kind="arb", profit_pct=0.5)
    assert "超上限" in guard_bet(sb, odds=2.0, kind="arb", profit_pct=20)

    sv = _strat(decision_mode="value", min_ev_pct=2.0)
    assert guard_bet(sv, odds=2.0, kind="value", ev_pct=3) == ""
    assert "决策模式" in guard_bet(sv, odds=2.0, kind="arb", profit_pct=3)
    assert "EV" in guard_bet(sv, odds=2.0, kind="value", ev_pct=1)


def test_balance_range():
    s = _strat(min_balance=100, max_balance=500)
    assert has_balance_limits(s)
    assert not has_balance_limits(_strat(min_balance=0, max_balance=0))
    assert "无法获取" in guard_bet(s, odds=2.0, account_balance=None)
    assert "低于下限" in guard_bet(s, odds=2.0, account_balance=50)
    assert "高于上限" in guard_bet(s, odds=2.0, account_balance=600)
    assert guard_bet(s, odds=2.0, account_balance=200) == ""


# ---------------------------------------------------------------- 记录类风控


def test_daily_totals_count_success_only():
    s = _strat(bet_interval_sec=0, max_bets_per_match=0,
               max_total_bets=2, max_total_stake=100)
    r1 = _rec(1, amount=60, ok=True)
    failed = _rec(2, amount=100, ok=False)
    # 60 + 40 == 100，正好压在总注额上限上；失败单不占总额度
    assert guard_bet(s, odds=2.0, amount=40, records=[r1, failed],
                     now=NOW, today=DAY) == ""
    assert "总注额" in guard_bet(s, odds=2.0, amount=50, records=[r1],
                               now=NOW, today=DAY)
    # 两笔成功单 → 达到总笔数上限
    r2 = _rec(2, amount=10, ok=True)
    assert "总下注" in guard_bet(s, odds=2.0, amount=10, records=[r1, r2],
                               now=NOW, today=DAY)
    # 昨天的成功单不算今天额度
    old = _rec(1, amount=60, ok=True, time="2026-12-23 10:00:00",
               ts=NOW - 86400)
    assert guard_bet(s, odds=2.0, amount=50, records=[old],
                     now=NOW, today=DAY) == ""


def test_no_live_rebet_blocks_only_live_and_isolated_by_sandbox():
    s = _strat(no_live_rebet=True, bet_interval_sec=0, max_bets_per_match=0)
    old = _rec(9, event_id="E1", match="A vs B",
               time="2026-12-23 10:00:00", ts=NOW - 86400)
    assert "滚球" in guard_bet(
        s, odds=2.0, live=True, event_id="E1", match="A vs B",
        records=[], all_records=[old], now=NOW, today=DAY)
    # 非滚球允许重复
    assert guard_bet(
        s, odds=2.0, live=False, event_id="E1", match="A vs B",
        records=[], all_records=[old], now=NOW, today=DAY) == ""
    # 模拟单不拦真实单，反之亦然
    real_old = _rec(9, event_id="E1", match="A vs B", sandbox=False,
                    time="2026-12-23 10:00:00", ts=NOW - 86400)
    assert guard_bet(
        s, odds=2.0, live=True, event_id="E1", match="A vs B",
        records=[], all_records=[real_old], sandbox=True,
        now=NOW, today=DAY) == ""


def test_interval_and_max_bets_scope():
    s = _strat(bet_interval_sec=180, max_bets_per_match=1,
               bet_limit_scope="market")
    r = _rec(1, event_id="E1", match="A vs B", ts=NOW - 60)
    assert "间隔" in guard_bet(
        s, odds=2.0, amount=20, records=[r], event_id="E1",
        match="A vs B", market_id=2, now=NOW, today=DAY)

    no_interval = _strat(bet_interval_sec=0, max_bets_per_match=1,
                         bet_limit_scope="market")
    # scope=market：同一比赛不同盘口允许，同盘口拦截
    assert guard_bet(
        no_interval, odds=2.0, amount=20, records=[r], event_id="E1",
        match="A vs B", market_id=2, now=NOW, today=DAY) == ""
    assert "该盘口" in guard_bet(
        no_interval, odds=2.0, amount=20, records=[r], event_id="E1",
        match="A vs B", market_id=1, now=NOW, today=DAY)
    # scope=match：同一比赛换盘口也拦截
    by_match = _strat(bet_interval_sec=0, max_bets_per_match=1,
                      bet_limit_scope="match")
    assert "该比赛" in guard_bet(
        by_match, odds=2.0, amount=20, records=[r], event_id="E1",
        match="A vs B", market_id=2, now=NOW, today=DAY)
    # 不同赛事不受影响
    assert guard_bet(
        by_match, odds=2.0, amount=20, records=[r], event_id="E2",
        match="C vs D", market_id=2, now=NOW, today=DAY) == ""


def test_old_record_without_event_id_falls_back_to_match_name():
    r = _rec(1, event_id="", match="A vs B", ts=NOW - 60)
    s = _strat(bet_interval_sec=180, max_bets_per_match=0)
    assert "间隔" in guard_bet(
        s, odds=2.0, records=[r], event_id="E1", match="A vs B",
        now=NOW, today=DAY)
    assert guard_bet(
        s, odds=2.0, records=[r], event_id="E1", match="C vs D",
        now=NOW, today=DAY) == ""


def test_synthetic_record_counts_immediately():
    s = _strat(bet_interval_sec=180, max_bets_per_match=0)
    synth = synthetic_record(
        market_id=1, selection="home", match="A vs B", event_id="E1",
        amount=50, sandbox=True, ts=NOW)
    assert "间隔" in guard_bet(
        s, odds=2.0, amount=10, records=[synth], event_id="E1",
        match="A vs B", market_id=2, now=NOW + 30, today=DAY)
