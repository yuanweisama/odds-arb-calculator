"""匹配层测试：队名归一化、缩写、盘口对齐、主客互换。"""

from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "src"))

import pytest

from oddsarb import matcher
from oddsarb.models import (
    Event,
    Market,
    Outcome,
    MARKET_MAP_HANDICAP,
    MARKET_MATCH_ML,
)


def _market(mtype, line, outcomes, map_index=None):
    return Market(
        market_type=mtype,
        line=line,
        map_index=map_index,
        outcomes=tuple(Outcome(k, n, o) for k, n, o in outcomes),
    )


def _event(src, eid, home, away, markets, game="CSGO"):
    return Event(
        source=src, event_id=eid, game=game,
        home=home, away=away, markets=tuple(markets),
    )


# ---------------------------------------------------------------- 归一化


def test_norm_key_strips_noise():
    assert matcher.norm_key("FaZe Clan") == "faze"
    assert matcher.norm_key("Team Spirit") == "spirit"
    assert matcher.norm_key("  G2   Esports  ") == "g2"


def test_norm_name_applies_aliases():
    assert matcher.norm_name("Natus Vincere") == "navi"
    assert matcher.norm_name("PSG.LGD") == "lgd"
    assert matcher.norm_name("Gen.G") == "gen"


def test_register_aliases():
    matcher.register_aliases({"Team Falcons": "falcons"})
    assert matcher.norm_name("Team Falcons") == "falcons"


# ---------------------------------------------------------------- 相似度


@pytest.mark.parametrize("a,b,expected", [
    ("NAVI", "Natus Vincere", 1.0),
    ("FaZe", "FaZe Clan", 1.0),
    ("GEN", "Gen.G", 1.0),
    ("PSG.LGD", "LGD", 1.0),
])
def test_similar_known_pairs(a, b, expected):
    assert matcher.similar(a, b) == pytest.approx(expected)


def test_similar_unrelated_is_low():
    assert matcher.similar("NAVI", "T1") < 0.5


def test_similar_handles_empty():
    assert matcher.similar("", "NAVI") == 0.0


# ---------------------------------------------------------------- 赛事匹配


def test_match_events_pairs_by_team():
    sharp = [_event("pinnacle", "P1", "NAVI", "FaZe", [
        _market(MARKET_MATCH_ML, None, [("home", "NAVI", 1.9), ("away", "FaZe", 1.9)])
    ])]
    soft = [_event("soft", "S1", "Natus Vincere", "FaZe Clan", [
        _market(MARKET_MATCH_ML, None, [("home", "Natus Vincere", 2.0),
                                        ("away", "FaZe Clan", 1.8)])
    ])]
    pairs = matcher.match_events(soft, sharp)
    assert len(pairs) == 1
    assert pairs[0][1].event_id == "P1"


def test_match_events_respects_threshold():
    sharp = [_event("pinnacle", "P1", "NAVI", "FaZe", [
        _market(MARKET_MATCH_ML, None, [("home", "a", 1.9), ("away", "b", 1.9)])
    ])]
    soft = [_event("soft", "S1", "Completely Different", "Another Team", [
        _market(MARKET_MATCH_ML, None, [("home", "a", 2.0), ("away", "b", 1.8)])
    ])]
    assert matcher.match_events(soft, sharp, threshold=0.7) == []


def test_match_events_skips_events_without_markets():
    sharp = [_event("pinnacle", "P1", "NAVI", "FaZe", [])]
    soft = [_event("soft", "S1", "NAVI", "FaZe", [
        _market(MARKET_MATCH_ML, None, [("home", "a", 2.0), ("away", "b", 1.8)])
    ])]
    assert matcher.match_events(soft, sharp) == []


def test_match_events_respects_game():
    sharp = [_event("pinnacle", "P1", "NAVI", "FaZe", [
        _market(MARKET_MATCH_ML, None, [("home", "a", 1.9), ("away", "b", 1.9)])
    ], game="LOL")]
    soft = [_event("soft", "S1", "NAVI", "FaZe", [
        _market(MARKET_MATCH_ML, None, [("home", "a", 2.0), ("away", "b", 1.8)])
    ], game="CSGO")]
    assert matcher.match_events(soft, sharp) == []


# ---------------------------------------------------------------- 盘口对齐


def test_match_markets_same_line():
    a = _event("soft", "S1", "NAVI", "FaZe", [
        _market(MARKET_MAP_HANDICAP, -1.5,
                [("home", "NAVI -1.5", 2.1), ("away", "FaZe +1.5", 1.8)], map_index=1)
    ])
    b = _event("pinnacle", "P1", "NAVI", "FaZe", [
        _market(MARKET_MAP_HANDICAP, -1.5,
                [("home", "NAVI -1.5", 1.95), ("away", "FaZe +1.5", 1.95)], map_index=1)
    ])
    pairs = matcher.match_markets(a, b)
    assert len(pairs) == 1


def test_match_markets_different_line_no_match():
    a = _event("soft", "S1", "NAVI", "FaZe", [
        _market(MARKET_MAP_HANDICAP, -1.5,
                [("home", "x", 2.1), ("away", "y", 1.8)], map_index=1)
    ])
    b = _event("pinnacle", "P1", "NAVI", "FaZe", [
        _market(MARKET_MAP_HANDICAP, -2.5,
                [("home", "x", 1.95), ("away", "y", 1.95)], map_index=1)
    ])
    assert matcher.match_markets(a, b) == []


def test_swapped_detection():
    a = _event("soft", "S1", "NAVI", "FaZe", [])
    b = _event("pinnacle", "P1", "FaZe", "NAVI", [])
    assert matcher.swapped(a, b) is True

    c = _event("pinnacle", "P2", "NAVI", "FaZe", [])
    assert matcher.swapped(a, c) is False


def test_match_markets_reverses_line_when_swapped():
    """主客对调时，软庄的 -1.5 应该对齐锐庄的 +1.5。"""
    soft = _event("soft", "S1", "NAVI", "FaZe", [
        _market(MARKET_MAP_HANDICAP, -1.5,
                [("home", "NAVI -1.5", 2.1), ("away", "FaZe +1.5", 1.8)], map_index=1)
    ])
    sharp = _event("pinnacle", "P1", "FaZe", "NAVI", [
        _market(MARKET_MAP_HANDICAP, 1.5,
                [("home", "FaZe +1.5", 1.9), ("away", "NAVI -1.5", 1.9)], map_index=1)
    ])
    pairs = matcher.match_markets(soft, sharp, reverse=True)
    assert len(pairs) == 1
