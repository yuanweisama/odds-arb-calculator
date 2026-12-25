"""赔率套利 / 价值投注核心算法。

本模块所有函数都是纯函数：只吃数字，只吐数字，不碰任何 IO。
这样单元测试可以直接断言，也方便以后换语言重写。

术语速查
--------
欧赔(欧式/十进制赔率) : 下 100 赢回 100*odds，含本金。2.0 = 翻倍。
隐含概率              : 1/odds。两边加起来 >1 的那部分就是庄家抽水。
去水(devig)           : 把带抽水的隐含概率还原成"真实概率"。
套利(arbitrage)       : 同一个盘口在两家拿到 1/a + 1/b < 1，两边都下必赚。
价值投注(value)       : 某家赔率高于真实概率对应的公平赔率，长期 +EV。
"""

from __future__ import annotations

from dataclasses import dataclass, asdict
from typing import Any, Mapping, Sequence

EPS = 1e-9


# ---------------------------------------------------------------- 基础换算


def implied_prob(odds: float) -> float:
    """欧赔 → 隐含概率。

    >>> round(implied_prob(2.0), 4)
    0.5
    """
    if odds is None or odds <= 1.0:
        raise ValueError("赔率必须 > 1.0，收到 %r" % (odds,))
    return 1.0 / odds


def overround(odds_list: Sequence[float]) -> float:
    """盘口水位（overround / vig）。1.05 表示庄家抽 5%。

    >>> round(overround([1.90, 1.90]), 4)
    1.0526
    """
    return sum(implied_prob(o) for o in odds_list)


# ---------------------------------------------------------------- 去水


def devig_proportional(odds_list: Sequence[float]) -> list[float]:
    """按比例去水：每个隐含概率除以总和。

    最简单、最常用，但会低估冷门、高估热门。
    """
    q = [implied_prob(o) for o in odds_list]
    total = sum(q)
    if abs(total - 1.0) < EPS:
        return q
    return [x / total for x in q]


def devig_power(
    odds_list: Sequence[float],
    lo: float = 0.01,
    hi: float = 50.0,
    iters: int = 200,
) -> list[float]:
    """幂方法去水：求指数 k 使 sum(q_i ** k) == 1。

    q_i = 1/odds_i。因为 q_i < 1，k 越大 sum 越小，所以对 k 单调，
    可以二分。这比比例法更贴近平博这类低抽水庄家的真实概率。
    """
    q = [implied_prob(o) for o in odds_list]
    if abs(sum(q) - 1.0) < EPS:
        return q

    def g(k: float) -> float:
        return sum(x ** k for x in q) - 1.0

    for _ in range(iters):
        mid = (lo + hi) / 2.0
        if g(mid) > 0:
            lo = mid
        else:
            hi = mid
    k = (lo + hi) / 2.0
    probs = [x ** k for x in q]
    total = sum(probs)
    return [p / total for p in probs] if total > 0 else probs


def devig(odds_list: Sequence[float], method: str = "power") -> list[float]:
    """去水入口。method: "power" | "proportional"。"""
    if method == "proportional":
        return devig_proportional(odds_list)
    if method == "power":
        return devig_power(odds_list)
    raise ValueError("未知的 devig 方法: %r" % (method,))


def fair_odds(prob: float) -> float:
    """真实概率 → 公平赔率。"""
    if prob is None or prob <= 0:
        return float("inf")
    return 1.0 / prob


# ---------------------------------------------------------------- 套利


def arb_margin(odds_a: float, odds_b: float) -> float:
    """两边赔率给出的锁利空间。

    返回小数，0.01 表示 1%。
    > 0 才是真套利（两边都下，无论谁赢都赚）。

    >>> round(arb_margin(2.10, 2.05), 4)
    0.0360
    """
    if odds_a <= 1.0 or odds_b <= 1.0:
        return -1.0
    return 1.0 - (1.0 / odds_a + 1.0 / odds_b)


def arb_stakes(odds_list: Sequence[float], total: float) -> list[float]:
    """总预算 total 按赔率分配到各边的注额，使得各边回报相等。

    用隐含概率反比分配即可：注额_i ∝ 1/odds_i。
    """
    if not odds_list:
        return []
    q = [implied_prob(o) for o in odds_list]
    s = sum(q)
    if s <= 0:
        return [0.0 for _ in odds_list]
    return [total * x / s for x in q]


def hedge_stake(stake: float, this_odds: float, other_odds: float) -> float:
    """已知一边注额，求另一边要下多少才能让两边回报相等。

    回报相等条件：stake * this_odds == other * other_odds
    ⇒ other = stake * this_odds / other_odds

    >>> round(hedge_stake(100, 2.13, 1.94), 2)
    109.79
    """
    if other_odds <= 0:
        return 0.0
    return stake * this_odds / other_odds


# ---------------------------------------------------------------- EV / 凯利


def ev_pct(odds: float, true_prob: float) -> float:
    """期望收益率，百分数。EV% = (真实概率 * 赔率 - 1) * 100。

    >>> round(ev_pct(2.10, 0.5), 4)
    5.0
    """
    return (true_prob * odds - 1.0) * 100.0


def kelly_fraction(odds: float, true_prob: float) -> float:
    """凯利最优下注比例 f* = (p*odds - 1) / (odds - 1)，负数截到 0。

    >>> round(kelly_fraction(2.10, 0.5), 6)
    0.045455
    """
    b = odds - 1.0
    if b <= 0:
        return 0.0
    f = (true_prob * odds - 1.0) / b
    return max(0.0, f)


# ---------------------------------------------------------------- 注额分档


def tiered_stake(odds: float, strat: Mapping[str, Any]) -> float:
    """按策略配置算一注多少钱。

    优先级（对齐幸运星）：
      1. fixed_stake > 0   → 固定额度（再受 max_stake 封顶）
      2. 否则按 bankroll * fraction，fraction 由 stake_tiers 按赔率命中
      3. low_odds_stake > 0 → 低赔率保底额度
      4. max_stake > 0      → 最终封顶
    """
    fixed = _f(strat.get("fixed_stake"))
    max_stake = _f(strat.get("max_stake"))
    low_odds_stake = _f(strat.get("low_odds_stake"))
    if fixed > 0:
        stake = min(fixed, max_stake) if max_stake > 0 else fixed
    else:
        bankroll = _f(strat.get("bankroll"))
        tiers = strat.get("stake_tiers") or []
        frac = 0.0
        for tier in sorted(tiers, key=lambda t: _f(t.get("max_odds"))):
            if odds <= _f(tier.get("max_odds")):
                frac = _f(tier.get("fraction"))
                break
        stake = bankroll * frac
    if low_odds_stake > 0:
        stake = max(stake, low_odds_stake)
    if max_stake > 0:
        stake = min(stake, max_stake)
    return round(stake, 2)


def _f(v: Any, default: float = 0.0) -> float:
    try:
        return float(v)
    except (TypeError, ValueError):
        return default


# ---------------------------------------------------------------- 评估


@dataclass
class Evaluation:
    """对「在某家下某一注」的评估结果。"""

    outcome_key: str = ""
    outcome_name: str = ""
    book_odds: float = 0.0          # 实际要下的那家赔率
    ref_odds: float = 0.0           # 参考庄家，同一边
    ref_opp_odds: float = 0.0       # 参考庄家，反向边
    true_prob: float = 0.0
    fair_odds: float = float("inf")
    margin_pct: float = 0.0         # 对冲锁利空间，%
    ev_pct: float = 0.0
    kelly: float = 0.0
    stake: float = 0.0
    should_bet: bool = False
    reason: str = ""

    def to_dict(self) -> dict:
        d = asdict(self)
        if d["fair_odds"] == float("inf"):
            d["fair_odds"] = None
        return d


def evaluate(
    book_odds: float,
    ref_odds: float,
    ref_opp_odds: float,
    strat: Mapping[str, Any],
    outcome_key: str = "",
    outcome_name: str = "",
) -> Evaluation:
    """评估「在 book 下 outcome 这一边」值不值得下、下多少。"""
    method = strat.get("devig_method", "power")
    probs = devig([ref_odds, ref_opp_odds], method)
    true_prob = probs[0]

    margin = arb_margin(book_odds, ref_opp_odds) * 100.0
    ev = ev_pct(book_odds, true_prob)
    kelly = kelly_fraction(book_odds, true_prob)
    stake = tiered_stake(book_odds, strat)
    should, reason = decide(book_odds, margin, ev, strat)

    return Evaluation(
        outcome_key=outcome_key,
        outcome_name=outcome_name,
        book_odds=book_odds,
        ref_odds=ref_odds,
        ref_opp_odds=ref_opp_odds,
        true_prob=true_prob,
        fair_odds=fair_odds(true_prob),
        margin_pct=margin,
        ev_pct=ev,
        kelly=kelly,
        stake=stake,
        should_bet=should,
        reason=reason,
    )


def decide(
    odds: float,
    margin_pct: float,
    ev_value: float,
    strat: Mapping[str, Any],
) -> tuple[bool, str]:
    """赔率 / 利润 / EV 三重过滤，返回 (是否下单, 原因)。"""
    min_odds = _f(strat.get("min_odds"), 1.0)
    max_odds = _f(strat.get("max_odds"), 999.0)
    if odds < min_odds:
        return False, "赔率 %.2f 低于下限 %s" % (odds, min_odds)
    if odds > max_odds:
        return False, "赔率 %.2f 高于上限 %s" % (odds, max_odds)

    mode = strat.get("decision_mode", "surebet")
    if mode == "value":
        min_ev = _f(strat.get("min_ev_pct"), 1.0)
        if ev_value < min_ev:
            return False, "EV %.2f%% 低于下限 %s%%" % (ev_value, min_ev)
        return True, "价值 EV %.2f%%" % ev_value

    lo = _f(strat.get("min_profit_pct"), 0.5)
    hi = _f(strat.get("max_profit_pct"), 200.0)
    if margin_pct < lo:
        return False, "利润 %.2f%% 低于下限 %s%%" % (margin_pct, lo)
    if margin_pct > hi:
        return False, "利润 %.2f%% 超上限 %s%%(疑似错盘)" % (margin_pct, hi)
    return True, "对冲锁利 %.2f%%" % margin_pct


DEFAULT_STRATEGY: dict[str, Any] = {
    "decision_mode": "surebet",
    "devig_method": "power",
    "min_odds": 1.1,
    "max_odds": 6.0,
    "min_profit_pct": 1.0,
    "max_profit_pct": 200.0,
    "min_ev_pct": 1.0,
    "min_pin_odds": 1.2,
    "max_pin_odds": 4.0,
    "fixed_stake": 500.0,
    "bankroll": 1000.0,
    "low_odds_stake": 50.0,
    "max_stake": 800.0,
    "stake_tiers": [
        {"max_odds": 1.7, "fraction": 0.05},
        {"max_odds": 99.0, "fraction": 0.035},
    ],
    # 风控（对齐幸运星）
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
