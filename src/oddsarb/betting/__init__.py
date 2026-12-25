"""多账号模拟下单（沙盒 only）。

    accounts.py  账号池 + sticky 出口绑定 + 统计
    pool.py      线程池 + 每账号一个 httpx.Client（proxy 固定）
    sandbox.py   本地假博彩站（记录每次请求的来源/线程）
    proxyfan.py  本地假代理（127.0.0.2… 每个回环 IP 一个，盖 hop 头）
    cost.py      纯算术
    recorder.py  下单明细 JSONL（面板「下单记录」的数据源）

**边界**：所有出站地址在 `pool._assert_local()` 里硬校验，非回环直接抛
`SandboxViolation`。这个包跑不出本机。
"""

from .accounts import (
    Account,
    AccountPool,
    AccountPoolError,
    AccountStats,
    SandboxViolation,
    load_accounts,
)
from .cost import BetCost, price_bet
from .errors import SiteResponse, failure_reason, parse_site_response
from .pool import BatchPlan, BetRequest, BetResult, BettingPool, PoolConfig
from .recorder import BetRecord, Recorder, record_from_result

__all__ = [
    "Account",
    "AccountPool",
    "AccountPoolError",
    "AccountStats",
    "load_accounts",
    "SandboxViolation",
    "BetCost",
    "SiteResponse",
    "parse_site_response",
    "failure_reason",
    "price_bet",
    "BatchPlan",
    "BetRequest",
    "BetResult",
    "BettingPool",
    "PoolConfig",
    "BetRecord",
    "Recorder",
    "record_from_result",
]
