"""造一份确定性的假行情，用于开发 / 演示 / 单元测试。

不依赖系统时间以外的随机性（固定 seed），所以同一版本跑出来的数据永远一样，
测试可以断言具体数字。

建模方式
--------
不直接编赔率，而是先给每个盘口一个「真实概率」，再按不同抽水率反推两家的赔率：

    公平赔率   = 1 / 真实概率
    带抽水赔率 = 公平赔率 / (1 + 抽水率)

这样保证：
  * 两家的 overround 都 > 1（是正常的、能开盘的盘口）
  * 锐价庄（pinnacle，抽水 2.5%）是"真实概率"的良好近似
  * 软庄（soft，抽水 6%）正常情况下比锐价庄差

再故意在三处给软庄"开错盘"，制造可以观察的机会：

  1. CSGO 单局让分：软庄把热门边抬高了 12% → 和锐庄形成**套利**
  2. DOTA2 整场胜负：软庄把冷门边抬高了 10% → 单边 **+EV**
  3. LOL 单局大小：故意让软庄两边都很差 → 什么机会都没有（对照组）
"""

from __future__ import annotations

import random
from datetime import datetime, timedelta, timezone

from ..models import (
    Event,
    Market,
    Outcome,
    MARKET_MAP_HANDICAP,
    MARKET_MAP_TOTAL,
    MARKET_MATCH_ML,
)

BOOK_SHARP = "pinnacle"
BOOK_SOFT = "soft"

SHARP_VIG = 0.025   # 锐价庄抽水
SOFT_VIG = 0.060    # 软庄抽水


def _odds_from_prob(prob: float, vig: float) -> float:
    """真实概率 + 抽水率 → 带抽水的欧赔。"""
    fair = 1.0 / prob
    return round(fair / (1.0 + vig), 2)


def _two_way(
    mtype: str,
    line: float | None,
    map_index: int | None,
    p_first: float,
    vig: float,
    n1: str,
    n2: str,
    k1: str = "home",
    k2: str = "away",
    name: str = "",
    boost_first: float = 1.0,
    boost_second: float = 1.0,
) -> Market:
    """按「第一边真实概率 p_first」生成一个二选一盘口。

    boost_* 是"开错盘"的倍数（>1 表示这家给这个边的赔率偏高）。
    """
    o1 = _odds_from_prob(p_first, vig) * boost_first
    o2 = _odds_from_prob(1.0 - p_first, vig) * boost_second
    return Market(
        market_type=mtype,
        name=name or mtype,
        line=line,
        map_index=map_index,
        outcomes=(
            Outcome(key=k1, name=n1, odds=round(o1, 2)),
            Outcome(key=k2, name=n2, odds=round(o2, 2)),
        ),
    )


def build_events(seed: int = 20261207, now: datetime | None = None) -> list[Event]:
    """构造一批比赛，返回 [sharp..., soft...]。

    两家用同一份对阵，但队名写法故意不同，用来考验 matcher。
    """
    rng = random.Random(seed)
    now = now or datetime.now(timezone.utc)

    fixtures = [
        {
            "game": "CSGO",
            "league": "PGL Major",
            "sharp": ("P1001", "NAVI", "FaZe"),
            "soft": ("S2001", "Natus Vincere", "FaZe Clan"),
            "live": True,
            # 这一场：软庄让分盘开错 → 套利
            "soft_handicap_boost": (1.12, 1.0),
            "note": "让分盘软庄抬高热门边",
        },
        {
            "game": "LOL",
            "league": "LCK",
            "sharp": ("P1002", "T1", "GEN"),
            "soft": ("S2002", "T1", "Gen.G"),
            "live": False,
            # 这一场：什么都不埋，作为对照
            "soft_handicap_boost": (1.0, 1.0),
            "note": "正常盘，无机会",
        },
        {
            "game": "DOTA2",
            "league": "ESL One",
            "sharp": ("P1003", "Team Spirit", "LGD"),
            "soft": ("S2003", "Spirit", "PSG.LGD"),
            "live": False,
            # 这一场：一边倒的对阵，软庄给冷门边过高赔 → 单边 +EV（不构成套利，
            # 因为热门边赔率太低，两边加起来仍然 >= 1）
            "p_ml": 0.68,
            "soft_ml_boost": (1.0, 1.13),
            "soft_handicap_boost": (1.0, 1.0),
            "note": "胜负盘软庄客队高赔",
        },
    ]

    sharp_events: list[Event] = []
    soft_events: list[Event] = []

    for i, f in enumerate(fixtures):
        start = now + timedelta(hours=2 + i)
        sid, sh, sa = f["sharp"]
        oid, oh, oa = f["soft"]

        # 每场比赛各自的"真实概率"骨架
        p_ml = f.get("p_ml") or round(0.52 + rng.uniform(-0.10, 0.10), 3)
        p_hdp = f.get("p_hdp") or round(0.45 + rng.uniform(-0.08, 0.08), 3)
        p_total = f.get("p_total") or round(0.50 + rng.uniform(-0.04, 0.04), 3)

        # ---------------- 锐价庄：低抽水，当"真实概率"基准 ----------------
        sharp_events.append(
            Event(
                source=BOOK_SHARP,
                event_id=sid,
                game=f["game"],
                league=f["league"],
                home=sh,
                away=sa,
                start_time=start,
                live=f["live"],
                markets=(
                    _two_way(MARKET_MATCH_ML, None, None, p_ml, SHARP_VIG,
                             sh, sa, name="Match Winner"),
                    _two_way(MARKET_MAP_HANDICAP, -1.5, 1, p_hdp, SHARP_VIG,
                             "%s -1.5" % sh, "%s +1.5" % sa,
                             name="Map 1 Handicap"),
                    _two_way(MARKET_MAP_TOTAL, 2.5, 1, p_total, SHARP_VIG,
                             "Over 2.5", "Under 2.5",
                             k1="over", k2="under", name="Map 1 Total"),
                ),
            )
        )

        # ---------------- 软庄：高抽水 + 可选的开错盘 ----------------
        hdp_boost = f.get("soft_handicap_boost", (1.0, 1.0))
        ml_boost = f.get("soft_ml_boost", (1.0, 1.0))

        soft_events.append(
            Event(
                source=BOOK_SOFT,
                event_id=oid,
                game=f["game"],
                league=f["league"],
                home=oh,
                away=oa,
                start_time=start,
                live=f["live"],
                markets=(
                    _two_way(MARKET_MATCH_ML, None, None, p_ml, SOFT_VIG,
                             oh, oa,
                             name="Match Winner",
                             boost_first=ml_boost[0], boost_second=ml_boost[1]),
                    _two_way(MARKET_MAP_HANDICAP, -1.5, 1, p_hdp, SOFT_VIG,
                             "%s -1.5" % oh, "%s +1.5" % oa,
                             name="Map 1 Handicap",
                             boost_first=hdp_boost[0], boost_second=hdp_boost[1]),
                    _two_way(MARKET_MAP_TOTAL, 2.5, 1, p_total, SOFT_VIG,
                             "Over 2.5", "Under 2.5",
                             k1="over", k2="under", name="Map 1 Total"),
                ),
            )
        )

    return sharp_events + soft_events


class MockSource:
    """每次 fetch 都返回同一份假数据。

    book: 只返回某一家的比赛（"soft" / "pinnacle"）；None 表示全要。
          engine 会分别建两个 MockSource 冒充两家庄，book 用来切片。
    """

    name = "mock"

    def __init__(self, seed: int = 20261207, book: str | None = None) -> None:
        self.seed = seed
        self.book = book

    def fetch(self):
        events = build_events(seed=self.seed)
        if self.book is not None:
            events = [e for e in events if e.source == self.book]
        return events
