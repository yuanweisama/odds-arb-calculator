"""引擎与数据源测试：端到端跑一遍 tick()，断言真的能出机会。"""

from __future__ import annotations

import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "src"))

import pytest

from oddsarb.engine import Engine, SHARP_BOOK, SOFT_BOOK
from oddsarb.sources import FileSource, MockSource, SourceError
from oddsarb.sources.mock import build_events


# ---------------------------------------------------------------- mock 数据


def test_mock_is_deterministic():
    a = build_events(seed=1)
    b = build_events(seed=1)
    assert [e.event_id for e in a] == [e.event_id for e in b]
    assert [m.outcomes for e in a for m in e.markets] == \
           [m.outcomes for e in b for m in e.markets]


def test_mock_has_two_books():
    evs = build_events()
    books = {e.source for e in evs}
    assert books == {SHARP_BOOK, SOFT_BOOK}


# ---------------------------------------------------------------- 引擎


def _engine(**kw):
    return Engine(
        sources={
            SOFT_BOOK: MockSource(book=SOFT_BOOK),
            SHARP_BOOK: MockSource(book=SHARP_BOOK),
        },
        strategy=kw.get("strategy"),
        poll_sec=1,
    )


def test_engine_tick_produces_opportunities():
    snap = _engine().tick()
    assert snap.last_error == ""
    assert snap.events > 0
    assert snap.matched > 0
    assert len(snap.opportunities) > 0


def test_engine_decision_mode_is_exclusive():
    """surebet 模式只出套利，value 模式只出价值；should_bet 来自策略评估。"""
    arb_snap = _engine().tick()
    assert arb_snap.opportunities
    assert {o["kind"] for o in arb_snap.opportunities} == {"arb"}
    assert all(o["should_bet"] for o in arb_snap.opportunities)

    val_snap = _engine(strategy={"decision_mode": "value"}).tick()
    assert val_snap.opportunities
    assert {o["kind"] for o in val_snap.opportunities} == {"value"}
    assert all(o["should_bet"] for o in val_snap.opportunities)
    assert all(o["ev_pct"] >= 1.0 for o in val_snap.opportunities)


def test_engine_enforces_profit_cap_and_ev_floor():
    snap = _engine(strategy={"min_profit_pct": 0.1, "max_profit_pct": 1.0}).tick()
    assert all(o["kind"] != "arb" for o in snap.opportunities)
    snap = _engine(strategy={"decision_mode": "value", "min_ev_pct": 99.0}).tick()
    assert snap.opportunities == []


def test_engine_filters_pin_odds_range():
    """锐庄反向边赔率不在 min_pin_odds / max_pin_odds 内就不出机会。"""
    snap = _engine(strategy={"min_pin_odds": 1.05, "max_pin_odds": 1.8}).tick()
    assert all(o["kind"] != "arb" for o in snap.opportunities)
    snap = _engine(strategy={"min_pin_odds": 1.05, "max_pin_odds": 1.8},
                   ).tick()
    default_snap = _engine().tick()
    assert default_snap.opportunities
    for o in default_snap.opportunities:
        assert 1.2 <= o["pin_opp_odds"] <= 4.0


def test_engine_opportunities_sorted_by_profit():
    snap = _engine().tick()
    profits = [o["profit_pct"] for o in snap.opportunities]
    assert profits == sorted(profits, reverse=True)


def test_engine_respects_min_profit_threshold():
    """把利润下限调到 50%，套利机会应该全消失。"""
    snap = _engine(strategy={"min_profit_pct": 50.0}).tick()
    assert all(o["kind"] != "arb" for o in snap.opportunities)


def test_engine_respects_odds_bounds():
    snap = _engine(strategy={"min_odds": 5.0, "max_odds": 5.01}).tick()
    for o in snap.opportunities:
        for leg in o["legs"]:
            assert 5.0 <= leg["odds"] <= 5.01


def test_engine_handles_source_error():
    class Broken:
        name = "soft"

        def fetch(self):
            raise SourceError("boom")

    eng = Engine(
        sources={
            SOFT_BOOK: Broken(),
            SHARP_BOOK: MockSource(book=SHARP_BOOK),
        },
        poll_sec=1,
    )
    snap = eng.tick()
    assert "boom" in snap.last_error
    assert snap.opportunities == []


def test_engine_snapshot_is_replaced_not_mutated():
    eng = _engine()
    first = eng.tick()
    second = eng.tick()
    assert first is not second
    assert eng.snapshot is second


def test_engine_set_strategy_recomputes():
    eng = _engine()
    eng.tick()
    before = len(eng.snapshot.opportunities)
    eng.set_strategy({"min_profit_pct": 99.0, "min_ev_pct": 99.0})
    after = len(eng.snapshot.opportunities)
    assert after < before
    assert eng.strategy["min_profit_pct"] == 99.0


# ---------------------------------------------------------------- 文件数据源


def test_file_source_roundtrip(tmp_path: Path):
    events = build_events(seed=7)
    payload = [e.to_dict() for e in events]
    p = tmp_path / "odds.json"
    p.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")

    src = FileSource(p, name="soft")
    loaded = src.fetch()
    assert len(loaded) == len(events)
    assert loaded[0].home == events[0].home
    assert loaded[0].markets[0].market_type == events[0].markets[0].market_type


def test_file_source_missing_file(tmp_path: Path):
    with pytest.raises(SourceError):
        FileSource(tmp_path / "nope.json").fetch()


def test_file_source_bad_json(tmp_path: Path):
    p = tmp_path / "bad.json"
    p.write_text("{not json", encoding="utf-8")
    with pytest.raises(SourceError):
        FileSource(p).fetch()


def test_file_source_skips_unknown_market_type(tmp_path: Path):
    p = tmp_path / "x.json"
    p.write_text(json.dumps([{
        "source": "soft", "event_id": "E1", "game": "CSGO",
        "home": "A", "away": "B",
        "markets": [
            {"market_type": "WHO KNOWS", "outcomes": [
                {"key": "home", "name": "A", "odds": 2.0},
                {"key": "away", "name": "B", "odds": 2.0}]},
        ],
    }]), encoding="utf-8")
    evs = FileSource(p).fetch()
    assert len(evs) == 1
    assert evs[0].markets == ()   # 认不出的盘口被丢掉，但比赛还在


def test_file_source_accepts_vendor_market_names(tmp_path: Path):
    """站点原文 "ROUND HANDICAP" 应该被翻译成 map_handicap。"""
    p = tmp_path / "x.json"
    p.write_text(json.dumps([{
        "source": "soft", "event_id": "E1", "game": "CSGO",
        "home": "A", "away": "B",
        "markets": [{
            "market_type": "ROUND HANDICAP", "line": -1.5, "map_index": 1,
            "outcomes": [
                {"key": "home", "name": "A -1.5", "odds": 2.0},
                {"key": "away", "name": "B +1.5", "odds": 1.8}],
        }],
    }]), encoding="utf-8")
    evs = FileSource(p).fetch()
    assert evs[0].markets[0].market_type == "map_handicap"


# ---------------------------------------------------------------- 实时赛事监控


def test_live_rows_only_contains_live_events():
    """live_rows 里只能有 status == live 的赛事。"""
    from oddsarb.models import Event, Market, Outcome, MARKET_MATCH_ML
    from oddsarb.engine import _build_live_rows

    def ev(eid, home, away, live):
        return Event(source="soft", event_id=eid, game="CSGO", home=home, away=away,
                     status="live" if live else "upcoming",
                     markets=(Market(MARKET_MATCH_ML, outcomes=(
                         Outcome("home", home, 2.0), Outcome("away", away, 2.0))),))

    soft = [ev("L1", "A", "B", True), ev("U1", "C", "D", False)]
    rows = _build_live_rows({"soft": soft})
    assert len(rows) == 1
    assert rows[0]["match"] == "A vs B"


def test_rows_carry_absolute_start_time():
    """实时行、对比行、机会行都要带 ISO 开赛时间，供 UI 显示本地时间。"""
    from datetime import datetime, timedelta, timezone
    from oddsarb.models import Event, Market, Outcome, MARKET_MATCH_ML
    from oddsarb.engine import _build_live_rows, _build_comparisons, Engine

    soft_t = datetime(2026, 12, 24, 10, 10, tzinfo=timezone.utc)
    sharp_t = datetime(2026, 12, 24, 10, 20, tzinfo=timezone.utc)

    def mk(src, eid, home, away, t, h=2.2, a=1.7):
        return Event(source=src, event_id=eid, game="DOTA2", home=home, away=away,
                     start_time=t, status="live",
                     markets=(Market(MARKET_MATCH_ML, market_id=int(eid) * 10,
                                     outcomes=(Outcome("home", home, h),
                                               Outcome("away", away, a))),))

    soft = mk("soft", "1", "A", "B", soft_t)
    sharp = mk("pinnacle", "2", "A", "B", sharp_t, 2.0, 1.9)

    rows = _build_live_rows({"soft": [soft], "pinnacle": [sharp]})
    assert rows[0]["start"] == soft_t.isoformat()
    assert rows[0]["sharp_start"] == sharp_t.isoformat()

    cmps = _build_comparisons([soft], [sharp])
    assert cmps[0]["start"] == soft_t.isoformat()
    assert cmps[0]["sharp_start"] == sharp_t.isoformat()

    class Src:
        def __init__(self, evs): self.evs = evs
        def fetch(self): return self.evs

    eng = Engine({"soft": Src([soft]), "pinnacle": Src([sharp])},
                 strategy={"min_odds": 1.01, "max_odds": 999,
                           "min_profit_pct": 0.1, "min_ev_pct": 0.1},
                 poll_sec=30, mode="live",
                 books={"soft": "doowhite", "pinnacle": "pinnacle"})
    opps = eng.tick().to_dict()["opportunities"]
    assert opps[0]["start"] == soft_t.isoformat()


def test_live_rows_fill_markets_when_pair_has_no_overlap():
    """配对了但盘口类型对不上时，仍要显示软庄自己的赔率（不能空白）。"""
    from oddsarb.models import Event, Market, Outcome, MARKET_MATCH_ML
    from oddsarb.engine import _build_live_rows

    soft = [Event(source="soft", event_id="L1", game="CSGO", home="A", away="B",
                  status="live",
                  markets=(Market(MARKET_MATCH_ML, outcomes=(
                      Outcome("home", "A", 1.8), Outcome("away", "B", 2.0))),))]
    # pinnacle 只有别的盘口类型 → 对不上
    sharps = [Event(source="pinnacle", event_id="P1", game="CSGO", home="A", away="B",
                    status="live",
                    markets=(Market("map_handicap", line=-1.5, map_index=1, outcomes=(
                        Outcome("home", "A", 1.9), Outcome("away", "B", 1.9))),))]
    rows = _build_live_rows({"soft": soft, "pinnacle": sharps})
    assert len(rows) == 1
    assert rows[0]["paired"] is True
    assert len(rows[0]["markets"]) == 1          # 退化成单边，但有内容
    assert rows[0]["markets"][0]["sharp"] == []


# ---------------------------------------------------------------- 未配对原因


def test_live_note_distinguishes_reasons():
    from oddsarb.engine import _live_note
    from oddsarb.models import Event

    dota = Event(source="soft", event_id="1", game="DOTA2")

    # 锐庄整个项目没开
    assert _live_note(None, dota, {"CSGO", "VALORANT"}) == "对手盘不开此项目"
    # 锐庄开了这个项目，但没这场
    assert _live_note(None, dota, {"DOTA2", "CSGO"}) == "对手盘无此赛事"
    # 配上了，但盘口对不上
    assert _live_note(Event(source="pinnacle", event_id="2"), dota, {"DOTA2"}) == "无同类型盘口"
    # 锐庄完全没有数据
    assert _live_note(None, dota, set()) == "对手盘无数据"


# ---------------------------------------------------------------- 主客对调


def test_swapped_event_arb_uses_opposite_teams():
    """主客对调时，套利两条腿必须是**不同的队**。

    踩过的坑：_scan_pair / _build_comparisons / _build_live_rows 三处都写了
    `s_outs[::-1]; p_outs[::-1]` —— 两边都反转等于没反转，算出的是
    「同一支队在两家各下一注」的假套利。
    """
    from oddsarb.models import Event, Market, Outcome, MARKET_MATCH_ML
    from oddsarb.engine import Engine

    def mk(src, home, away, h, a):
        return Event(source=src, event_id=src, game="CSGO", home=home, away=away,
                     markets=(Market(MARKET_MATCH_ML, outcomes=(
                         Outcome("home", home, h), Outcome("away", away, a))),))

    soft = mk("soft", "A", "B", 2.00, 2.00)
    sharp = mk("pinnacle", "B", "A", 3.00, 1.50)      # 主客对调

    class Src:
        def __init__(self, evs): self.evs = evs
        def fetch(self): return self.evs

    eng = Engine({"soft": Src([soft]), "pinnacle": Src([sharp])},
                 strategy={"min_odds": 1.01, "max_odds": 999, "min_profit_pct": 0.1},
                 poll_sec=30, mode="live",
                 books={"soft": "doowhite", "pinnacle": "pinnacle"})
    opps = eng.tick().to_dict()["opportunities"]
    assert opps, "这个场景应该有套利机会"
    legs = opps[0]["legs"]
    names = {l["outcome_name"] for l in legs}
    assert len(names) == 2, "两条腿必须是不同的队，实际: %s" % names
    assert names == {"A", "B"}
