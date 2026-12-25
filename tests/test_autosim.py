"""自动模拟下注的选单逻辑测试（纯函数，不联网）。"""

from __future__ import annotations

from oddsarb.betting.autosim import (
    order_key_from_body,
    pick_auto_bets,
    real_today_count,
    sandbox_today_count,
    sandbox_today_orders,
)


def _opp(mid=101, selection="home", book="soft", *, should=True, odds=2.1,
         amount=50, sharp_odds=1.95):
    return {
        "id": f"{book}|arb|A vs B|ML|{selection}",
        "kind": "arb",
        "book": book,
        "match": "A vs B",
        "market_label": "ML",
        "should_bet": should,
        "profit_pct": 3.2,
        "legs": [
            {"book": book, "outcome_key": selection, "outcome_name": "A",
             "odds": odds, "stake": amount, "market_id": mid},
            {"book": "pinnacle", "outcome_key": "away", "outcome_name": "B",
             "odds": sharp_odds, "stake": 30, "market_id": 999},
        ],
    }


def _rec(mid=101, selection="home", *, ok=True, day="2026-12-24"):
    return {
        "kind": "order",
        "time": f"{day} 10:00:00",
        "parsed_ok": ok,
        "request_body": {"market_id": mid, "selection": selection},
        "detail": {"sandbox": True, "book": ""},
    }


def test_pick_auto_bets_builds_plan_from_soft_leg():
    plans = pick_auto_bets(
        [_opp(mid=201, selection="away", odds=2.0, amount=35, sharp_odds=1.9)],
        records=[], seen=[], max_today=20, today="2026-12-24",
    )
    assert len(plans) == 1
    p = plans[0]
    assert p.key == "201|away"
    assert p.market_id == 201
    assert p.selection == "away"
    assert p.odds == 2.0
    assert p.amount == 35
    assert p.hedge_odds == 1.9
    assert p.book == "soft"
    assert p.match == "A vs B"
    assert p.market_label == "ML"
    assert p.outcome_name == "A"


def test_pick_auto_bets_skips_should_bet_false_and_bad_odds():
    opps = [
        _opp(1, should=False),
        _opp(2, odds=1.0),
        _opp(3),
    ]
    plans = pick_auto_bets(opps, records=[], seen=[], max_today=0,
                           today="2026-12-24")
    assert [p.key for p in plans] == ["3|home"]


def test_pick_auto_bets_dedupes_seen_and_today_records():
    opp = _opp(101)
    # 进程内 seen
    assert not pick_auto_bets([opp], records=[], seen=["101|home"],
                              max_today=20, today="2026-12-24")
    # 当天已有同盘口记录（手工下过的也算）
    assert not pick_auto_bets([opp], records=[_rec(101, "home")],
                              seen=[], max_today=20, today="2026-12-24")
    # 昨天的记录不影响今天
    plans = pick_auto_bets([opp], records=[_rec(101, "home", day="2026-12-23")],
                           seen=[], max_today=20, today="2026-12-24")
    assert len(plans) == 1


def test_pick_auto_bets_respects_daily_limit_success_only():
    opps = [_opp(1), _opp(2), _opp(3)]
    # 今日成功 1 笔，上限 1 → 不再出计划
    assert not pick_auto_bets(opps, records=[_rec(1)],
                              seen=[], max_today=1, today="2026-12-24")
    # 今日失败 1 笔不占额度；但失败盘口本身仍去重
    recs = [_rec(1, ok=False)]
    plans = pick_auto_bets(opps, records=recs, seen=[], max_today=1,
                           today="2026-12-24")
    assert [p.key for p in plans] == ["2|home"]
    # 上限 0 = 不限
    plans = pick_auto_bets(opps, records=[_rec(1)], seen=[], max_today=0,
                           today="2026-12-24")
    assert [p.key for p in plans] == ["2|home", "3|home"]
    # 默认就是不限（max_today 不传）
    plans = pick_auto_bets(opps, records=[_rec(1)], seen=[], today="2026-12-24")
    assert [p.key for p in plans] == ["2|home", "3|home"]


def test_pick_auto_bets_real_mode_dedupes_separately_from_sandbox():
    """真实模式只看真实单去重；模拟单不影响真实单，失败真实单也不重复尝试。"""
    opp = _opp(101)
    sim_rec = _rec(101, "home", ok=True)
    real_rec = {
        "kind": "order",
        "time": "2026-12-24 10:00:00",
        "parsed_ok": True,
        "request_body": {"tickets": [{"market_id": 101,
                                      "bet_type_selection": "home"}]},
        "detail": {"sandbox": False, "selection": "home", "market_id": 101},
    }
    real_fail = {**real_rec, "parsed_ok": False}
    # 只有模拟记录时，真实模式仍可下真实单
    plans = pick_auto_bets([opp], records=[sim_rec], seen=[], sandbox=False,
                           today="2026-12-24")
    assert [p.key for p in plans] == ["101|home"]
    # 已有真实成功单：真实模式去重
    assert not pick_auto_bets([opp], records=[real_rec], seen=[],
                              sandbox=False, today="2026-12-24")
    # 真实失败单（如余额不足）也去重，避免每 2 秒重试
    assert not pick_auto_bets([opp], records=[real_fail], seen=[],
                              sandbox=False, today="2026-12-24")
    # 模拟模式仍只看模拟单
    assert not pick_auto_bets([opp], records=[sim_rec], seen=[],
                              sandbox=True, today="2026-12-24")
    assert pick_auto_bets([opp], records=[real_rec], seen=[],
                          sandbox=True, today="2026-12-24")
    assert real_today_count([sim_rec, real_rec], "2026-12-24") == 1
    assert real_today_count([sim_rec, real_fail], "2026-12-24") == 0


def test_order_key_from_real_shape_body():
    """真实下注 body 是 tickets 数组，也要能还原去重 key。"""
    body = {
        "amount": "35.00",
        "accept_odds_mode": "any_odds",
        "tickets": [{"market_id": 888, "bet_type_selection": "away"}],
    }
    assert order_key_from_body(body) == "888|away"
    assert order_key_from_body({"amount": "35.00"},
                               {"market_id": 999, "selection": "home"}) == "999|home"


def test_sandbox_today_helpers_ignore_real_orders():
    recs = [
        {"time": "2026-12-24 09:00:00", "parsed_ok": True,
         "request_body": {"market_id": 1, "selection": "home"},
         "detail": {"sandbox": False}},
        {"time": "2026-12-24 09:01:00", "parsed_ok": True,
         "request_body": {"market_id": 2, "selection": "away"},
         "detail": {"sandbox": True}},
    ]
    assert sandbox_today_count(recs, "2026-12-24") == 1
    rows = sandbox_today_orders(recs, "2026-12-24")
    assert len(rows) == 1
    assert order_key_from_body(rows[0]["request_body"]) == "2|away"


def test_pick_auto_bets_strategy_guards_and_batch_accounting():
    from oddsarb import calc

    today = "2026-12-24"
    import time as _time
    now = _time.mktime(_time.strptime("2026-12-24 10:05:00",
                                      "%Y-%m-%d %H:%M:%S"))
    strat = dict(
        calc.DEFAULT_STRATEGY,
        bet_interval_sec=0,
        max_bets_per_match=1,
        bet_limit_scope="match",
        max_total_bets=1,
        min_profit_pct=0.1,
    )
    # 同一批两条信号属于同一比赛：第一条通过，合成记录拦住第二条
    plans = pick_auto_bets(
        [_opp(mid=1), _opp(mid=2)], records=[], seen=[],
        today=today, strategy=strat, data_age=0, now=now,
    )
    assert [p.key for p in plans] == ["1|home"]
    # 过期行情全部拦下
    assert pick_auto_bets(
        [_opp(mid=3)], records=[], seen=[], today=today,
        strategy=strat, data_age=99, now=now,
    ) == []
    # surebet 模式下不接受 value 机会
    val = {**_opp(mid=4), "kind": "value", "ev_pct": 5.0}
    strat["max_total_bets"] = 0
    assert pick_auto_bets(
        [val], records=[], seen=[], today=today,
        strategy=strat, data_age=0, now=now,
    ) == []
    # value 模式下接受 value 机会
    strat_v = dict(strat, decision_mode="value")
    plans = pick_auto_bets(
        [val], records=[], seen=[], today=today,
        strategy=strat_v, data_age=0, now=now,
    )
    assert [p.key for p in plans] == ["4|home"]
