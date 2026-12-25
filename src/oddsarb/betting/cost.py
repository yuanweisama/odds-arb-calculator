"""模拟下注的成本/回报计算（纯函数，无 IO）。

只算数学，不产生任何真实交易。
"""

from __future__ import annotations

from dataclasses import dataclass


@dataclass(frozen=True)
class BetCost:
    """一次多账号模拟下注的账面。"""

    odds: float
    stake_per_account: float
    accounts: int

    @property
    def total_stake(self) -> float:
        return round(self.stake_per_account * self.accounts, 2)

    @property
    def return_if_win(self) -> float:
        return round(self.stake_per_account * self.odds * self.accounts, 2)

    @property
    def profit_if_win(self) -> float:
        return round(self.return_if_win - self.total_stake, 2)


def price_bet(odds: float, stake: float, accounts: int) -> BetCost:
    """按赔率/单注/账号数算出总投入和赢时回报。

    >>> c = price_bet(2.0, 50, 3)
    >>> c.total_stake, c.return_if_win
    (150.0, 300.0)
    """
    if odds <= 1.0:
        raise ValueError("赔率必须 > 1.0")
    if stake < 0:
        raise ValueError("注额不能为负")
    if accounts < 0:
        raise ValueError("账号数不能为负")
    return BetCost(odds=float(odds), stake_per_account=float(stake), accounts=int(accounts))
