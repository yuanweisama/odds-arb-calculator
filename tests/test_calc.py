"""算法层单元测试。纯函数，不碰 IO，跑得飞快。"""

from __future__ import annotations

import math
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "src"))

import pytest

from oddsarb import calc


# ---------------------------------------------------------------- 基础换算


def test_implied_prob():
    assert calc.implied_prob(2.0) == pytest.approx(0.5)
    assert calc.implied_prob(4.0) == pytest.approx(0.25)


def test_implied_prob_rejects_invalid():
    with pytest.raises(ValueError):
        calc.implied_prob(1.0)
    with pytest.raises(ValueError):
        calc.implied_prob(0.5)


def test_overround():
    # 两边 1.90 的盘，抽水约 5.26%
    assert calc.overround([1.90, 1.90]) == pytest.approx(1.0526, abs=1e-4)
    # 公平盘水位正好 1.0
    assert calc.overround([2.0, 2.0]) == pytest.approx(1.0)


# ---------------------------------------------------------------- 去水


def test_devig_proportional_sums_to_one():
    probs = calc.devig_proportional([1.90, 2.00])
    assert sum(probs) == pytest.approx(1.0)
    assert probs[0] > probs[1]  # 赔率低的概率高


def test_devig_power_sums_to_one():
    probs = calc.devig_power([1.90, 2.00])
    assert sum(probs) == pytest.approx(1.0, abs=1e-6)


def test_devig_power_reshapes_vs_proportional():
    """幂方法会把冷门概率压得比比例法更低（这是它的特点）。"""
    odds = [1.30, 4.20]
    prop = calc.devig_proportional(odds)
    power = calc.devig_power(odds)
    assert power[0] > prop[0]      # 热门被抬高
    assert power[1] < prop[1]      # 冷门被压低


def test_devig_fair_odds_passthrough():
    """本来就是公平盘时，去水不该改变结果。"""
    odds = [2.0, 2.0]
    assert calc.devig_power(odds) == pytest.approx([0.5, 0.5])
    assert calc.devig_proportional(odds) == pytest.approx([0.5, 0.5])


def test_devig_unknown_method():
    with pytest.raises(ValueError):
        calc.devig([2.0, 2.0], method="nope")


def test_fair_odds():
    assert calc.fair_odds(0.5) == pytest.approx(2.0)
    assert math.isinf(calc.fair_odds(0))


# ---------------------------------------------------------------- 套利


def test_arb_margin_positive_means_arbitrage():
    # 2.10 / 2.05：1/2.10 + 1/2.05 = 0.9640 < 1 → 锁利 3.6%
    assert calc.arb_margin(2.10, 2.05) == pytest.approx(0.0360, abs=1e-4)


def test_arb_margin_negative_on_normal_book():
    # 1.90 / 1.90：抽水 5.26% → 负的
    assert calc.arb_margin(1.90, 1.90) < 0


def test_arb_stakes_equalize_return():
    """按 arb_stakes 分注后，任一边赢的回报都应该一样。"""
    odds = [2.10, 2.05]
    total = 1000.0
    stakes = calc.arb_stakes(odds, total)
    assert sum(stakes) == pytest.approx(total)
    returns = [s * o for s, o in zip(stakes, odds)]
    assert returns[0] == pytest.approx(returns[1], rel=1e-9)
    # 且都大于总投入 → 真套利
    assert returns[0] > total


def test_hedge_stake_equalizes_return():
    """已知一边注额，反算另一边 —— 两边回报必须相等。"""
    stake, this_odds, other_odds = 100.0, 2.13, 1.94
    other = calc.hedge_stake(stake, this_odds, other_odds)
    assert stake * this_odds == pytest.approx(other * other_odds, rel=1e-9)


def test_hedge_stake_zero_when_odds_invalid():
    assert calc.hedge_stake(100, 2.0, 0) == 0.0


# ---------------------------------------------------------------- EV / 凯利


def test_ev_pct():
    # 真实概率 50%，赔率 2.10 → EV = 5%
    assert calc.ev_pct(2.10, 0.5) == pytest.approx(5.0)
    # 公平盘 EV = 0
    assert calc.ev_pct(2.0, 0.5) == pytest.approx(0.0)


def test_kelly_fraction():
    assert calc.kelly_fraction(2.10, 0.5) == pytest.approx(0.0454545, abs=1e-6)
    # 没有优势时不下注
    assert calc.kelly_fraction(1.80, 0.5) == 0.0


def test_kelly_never_negative():
    assert calc.kelly_fraction(1.10, 0.01) == 0.0


# ---------------------------------------------------------------- 注额


def test_tiered_stake_fixed():
    strat = {"fixed_stake": 500, "max_stake": 300}
    # 固定额度被 max_stake 封顶
    assert calc.tiered_stake(2.0, strat) == 300


def test_tiered_stake_fraction_by_tier():
    strat = {
        "fixed_stake": 0,
        "bankroll": 1000,
        "max_stake": 0,
        "stake_tiers": [
            {"max_odds": 1.7, "fraction": 0.05},
            {"max_odds": 99.0, "fraction": 0.035},
        ],
    }
    assert calc.tiered_stake(1.50, strat) == pytest.approx(50.0)   # 1/20
    assert calc.tiered_stake(2.50, strat) == pytest.approx(35.0)   # 1/35


def test_tiered_stake_zero_when_no_match():
    strat = {"fixed_stake": 0, "bankroll": 1000, "stake_tiers": []}
    assert calc.tiered_stake(2.0, strat) == 0


def test_tiered_stake_low_odds_floor_and_defaults():
    strat = {
        "fixed_stake": 0,
        "bankroll": 1000,
        "low_odds_stake": 50,
        "max_stake": 800,
        "stake_tiers": [
            {"max_odds": 1.7, "fraction": 0.01},
            {"max_odds": 99.0, "fraction": 0.035},
        ],
    }
    # 资金比例算出来 10，被 low_odds_stake 抬到 50
    assert calc.tiered_stake(1.50, strat) == 50
    # ceiling still applies after floor
    strat["low_odds_stake"] = 900
    assert calc.tiered_stake(1.50, strat) == 800
    # 幸运星同款默认：固定 500，封顶 800
    assert calc.tiered_stake(2.0, calc.DEFAULT_STRATEGY) == 500


# ---------------------------------------------------------------- 决策


def test_decide_odds_bounds():
    strat = dict(calc.DEFAULT_STRATEGY, min_odds=1.5, max_odds=5.0)
    ok, why = calc.decide(1.2, 10.0, 10.0, strat)
    assert not ok and "下限" in why
    ok, why = calc.decide(8.0, 10.0, 10.0, strat)
    assert not ok and "上限" in why


def test_decide_surebet_mode_uses_margin():
    strat = dict(calc.DEFAULT_STRATEGY, decision_mode="surebet",
                 min_profit_pct=1.0, max_profit_pct=50.0)
    ok, _ = calc.decide(2.0, 2.0, 0.0, strat)
    assert ok
    ok, why = calc.decide(2.0, 0.5, 0.0, strat)
    assert not ok and "下限" in why
    ok, why = calc.decide(2.0, 99.0, 0.0, strat)
    assert not ok and "上限" in why


def test_decide_value_mode_uses_ev():
    strat = dict(calc.DEFAULT_STRATEGY, decision_mode="value", min_ev_pct=2.0)
    ok, _ = calc.decide(2.0, 0.0, 3.0, strat)
    assert ok
    ok, why = calc.decide(2.0, 0.0, 1.0, strat)
    assert not ok and "EV" in why


# ---------------------------------------------------------------- 综合


def test_evaluate_full_pipeline():
    """走一遍完整评估：去水 → 真实概率 → EV → 凯利 → 注额 → 决策。"""
    strat = dict(calc.DEFAULT_STRATEGY)
    ev = calc.evaluate(
        book_odds=2.10, ref_odds=1.95, ref_opp_odds=1.95, strat=strat
    )
    assert 0 < ev.true_prob < 1
    assert ev.true_prob == pytest.approx(0.5, abs=0.02)
    assert ev.ev_pct > 0
    assert ev.margin_pct > 0
    assert ev.stake > 0


def test_evaluate_no_edge_no_stake_signal():
    """软庄赔率比锐庄还低时，EV 应该是负的。"""
    strat = dict(calc.DEFAULT_STRATEGY, decision_mode="value", min_ev_pct=1.0)
    ev = calc.evaluate(1.70, 1.95, 1.95, strat)
    assert ev.ev_pct < 0
    assert not ev.should_bet
