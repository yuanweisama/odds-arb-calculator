"""内部统一的数据模型。

各家博彩站的 JSON 结构千差万别，适配器（sources/*）负责把它们翻译成这里的
三个 dataclass，后面的撮合、计算、展示就只跟这三个结构打交道。

这样做的价值：加一家新站点只需要写一个适配器，算法层一行都不用改。
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime
from typing import Any, Optional

# 盘口类型归一化后的枚举值
MARKET_MAP_HANDICAP = "map_handicap"   # 单局让分
MARKET_MAP_TOTAL = "map_total"         # 单局大小
MARKET_MAP_ML = "map_ml"               # 单局胜负
MARKET_MATCH_HANDICAP = "match_handicap"  # 整场让分
MARKET_MATCH_TOTAL = "match_total"        # 整场大小
MARKET_MATCH_ML = "match_ml"           # 整场胜负

MARKET_TYPES = (
    MARKET_MAP_HANDICAP,
    MARKET_MAP_TOTAL,
    MARKET_MAP_ML,
    MARKET_MATCH_HANDICAP,
    MARKET_MATCH_TOTAL,
    MARKET_MATCH_ML,
)

MARKET_LABELS = {
    MARKET_MAP_HANDICAP: "单局让分",
    MARKET_MAP_TOTAL: "单局大小",
    MARKET_MAP_ML: "单局胜负",
    MARKET_MATCH_HANDICAP: "整场让分",
    MARKET_MATCH_TOTAL: "整场大小",
    MARKET_MATCH_ML: "整场胜负",
}

# 常见站点写法 → 归一化类型
MARKET_ALIASES = {
    "ROUND HANDICAP": MARKET_MAP_HANDICAP,
    "MAP HANDICAP": MARKET_MAP_HANDICAP,
    "HANDICAP": MARKET_MAP_HANDICAP,
    "SPREAD": MARKET_MAP_HANDICAP,
    "TOTAL": MARKET_MAP_TOTAL,
    "OVER/UNDER": MARKET_MAP_TOTAL,
    "OVER UNDER": MARKET_MAP_TOTAL,
    "TOTALS": MARKET_MAP_TOTAL,
    "WINNER": MARKET_MAP_ML,
    "MAP WINNER": MARKET_MAP_ML,
    "MONEYLINE": MARKET_MATCH_ML,
    "MATCH WINNER": MARKET_MATCH_ML,
    "MATCH HANDICAP": MARKET_MATCH_HANDICAP,
}


def normalize_market_type(raw: str) -> Optional[str]:
    """把站点原文盘口名翻译成归一化类型，认不出来返回 None。"""
    if not raw:
        return None
    key = " ".join(str(raw).upper().replace("_", " ").split())
    return MARKET_ALIASES.get(key)


@dataclass(frozen=True)
class Outcome:
    """一个可下注的选项（二选一盘口里的一边）。"""

    key: str            # "home" / "away" / "over" / "under"
    name: str           # 展示名，如 "NAVI -1.5"
    odds: float         # 欧赔

    def to_dict(self) -> dict:
        return {"key": self.key, "name": self.name, "odds": self.odds}


@dataclass(frozen=True)
class Market:
    """一个盘口。以二选一为主。"""

    market_type: str                      # MARKET_TYPES 之一
    name: str = ""                        # 原始名称，展示用
    line: Optional[float] = None          # 让分/大小的线
    map_index: Optional[int] = None       # 第几局，None 表示整场
    outcomes: tuple[Outcome, ...] = ()
    market_id: Any = None                 # 站点自己的盘口 id（下单要用）

    def align_key(self) -> tuple:
        """跨站点对齐用的键：(类型, 局数, 线)。线按 0.25 取整。"""
        line = None if self.line is None else round(float(self.line) * 4) / 4
        return (self.market_type, self.map_index or 0, line)

    def to_dict(self) -> dict:
        return {
            "market_type": self.market_type,
            "name": self.name,
            "line": self.line,
            "map_index": self.map_index,
            "market_id": self.market_id,
            "outcomes": [o.to_dict() for o in self.outcomes],
        }


@dataclass
class Event:
    """一场比赛。"""

    source: str                           # 来自哪个 bookmaker
    event_id: str
    game: str = ""                        # CSGO / LOL / DOTA2 ...
    league: str = ""
    home: str = ""
    away: str = ""
    start_time: Optional[datetime] = None
    live: bool = False          # 站点标的 in_play
    status: str = "unknown"     # upcoming / live / finished（按开始时间算）
    score: str = ""             # 比分串，如 "1:2"，没有就是空
    best_of: str = ""           # BO3 / BO5
    suspended: str = ""         # 盘口暂停原因（滚球常见）：赔率暂停 / 结算中
    markets: tuple[Market, ...] = ()

    def __post_init__(self) -> None:
        self.game = (self.game or "").upper()
        if self.markets and not isinstance(self.markets, tuple):
            self.markets = tuple(self.markets)

    @property
    def title(self) -> str:
        return "%s vs %s" % (self.home, self.away)

    @property
    def is_live(self) -> bool:
        """真的在打（开始时间已过，且不超过 8 小时）。"""
        return self.status == "live"

    def to_dict(self) -> dict:
        return {
            "source": self.source,
            "event_id": self.event_id,
            "game": self.game,
            "league": self.league,
            "home": self.home,
            "away": self.away,
            "start_time": self.start_time.isoformat() if self.start_time else None,
            "live": self.live,
            "status": self.status,
            "score": self.score,
            "best_of": self.best_of,
            "suspended": self.suspended,
            "markets": [m.to_dict() for m in self.markets],
        }


@dataclass
class Leg:
    """套利 / 价值机会里的一条腿。"""

    book: str
    outcome_key: str
    outcome_name: str
    odds: float
    stake: float = 0.0
    # 站点自己的盘口 id —— 下单要用它。以前 Opportunity 里没有这个字段，
    # 面板只能拿机会 id 当 market_id 传下去（真实站点会直接拒）。
    market_id: Any = None

    def to_dict(self) -> dict:
        return {
            "book": self.book,
            "outcome_key": self.outcome_key,
            "outcome_name": self.outcome_name,
            "odds": self.odds,
            "stake": self.stake,
            "market_id": self.market_id,
        }


@dataclass
class Opportunity:
    """一条可展示的机会。

    kind == "arb"   两边都在不同庄家下，锁利。profit_pct 是保证收益率。
    kind == "value" 只在软庄下一注，profit_pct 是 EV。
    """

    id: str
    kind: str
    game: str
    league: str
    match: str
    market_label: str
    live: bool = False
    legs: list[Leg] = field(default_factory=list)
    profit_pct: float = 0.0
    total_stake: float = 0.0
    ev_pct: float = 0.0
    kelly: float = 0.0
    reason: str = ""
    should_bet: bool = False
    updated_ts: float = 0.0
    status: str = ""
    score: str = ""
    start: str | None = None
    starts_in_min: int | None = None
    # 这属于哪一家软庄（多钝庄时用来区分：同一条机会到底是 A 家还是 B 家）
    book: str = ""
    # 软庄那边的盘口 id / 赛事 id —— 模拟和真实下单都要用
    market_id: Any = None
    event_id: str = ""
    # 锐庄反向边赔率（幸运星 min_pin_odds / max_pin_odds 区间过滤用）
    pin_opp_odds: float | None = None

    def to_dict(self) -> dict:
        return {
            "id": self.id,
            "kind": self.kind,
            "book": self.book,
            "market_id": self.market_id,
            "event_id": self.event_id,
            "pin_opp_odds": self.pin_opp_odds,
            "game": self.game,
            "league": self.league,
            "match": self.match,
            "market_label": self.market_label,
            "live": self.live,
            "legs": [l.to_dict() for l in self.legs],
            "profit_pct": round(self.profit_pct, 3),
            "total_stake": round(self.total_stake, 2),
            "ev_pct": round(self.ev_pct, 3),
            "kelly": round(self.kelly, 5),
            "reason": self.reason,
            "should_bet": self.should_bet,
            "updated_ts": self.updated_ts,
            "status": self.status,
            "score": self.score,
            "start": self.start,
            "starts_in_min": self.starts_in_min,
        }
