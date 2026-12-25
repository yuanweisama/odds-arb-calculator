"""匹配诊断 + 项目名归一化。

这几条对准的是用户反馈"为什么所有的平博都匹配不上"：

- pinnacle 整个没数据（网络/IP 封锁）→ 要明确说是网络问题，不是匹配问题
- 两家项目名写法不同（LOL vs LoL）→ 归一化后要能对上
- 项目完全不重叠（Arena of Valor / MLBB vs pinnacle）→ 要说清是覆盖面差异
- 队名差太多 → 要把"最接近的候选"列出来，方便补别名
- 盘口类型不重叠（整场胜负 vs 单局盘）→ 要说清是哪一层
"""

from __future__ import annotations

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "src"))

from oddsarb.diagnose import diagnose
from oddsarb.games import game_norm
from oddsarb.matcher import match_events
from oddsarb.models import (
    MARKET_MAP_ML,
    MARKET_MATCH_ML,
    Event,
    Market,
    Outcome,
)


def _ml(home, away, h=2.0, a=1.9):
    return Market(MARKET_MATCH_ML, outcomes=(
        Outcome("home", home, h), Outcome("away", away, a)))


def _ev(src, eid, game, home, away, markets=None):
    return Event(source=src, event_id=eid, game=game, league=game,
                 home=home, away=away,
                 markets=tuple(markets if markets is not None else [_ml(home, away)]))


# ---------------------------------------------------------------- 项目名归一化


def test_game_norm_shared_between_books():
    """两家庄家写法不同，归一化后必须一样 —— 这是"平博全都没配上"的直接原因。"""
    assert game_norm("CS2") == game_norm("Counter-Strike 2 - PGL Major") == "CSGO"
    assert game_norm("LOL") == game_norm("LoL - LCK") == "LOL"
    assert game_norm("LEAGUE OF LEGENDS") == "LOL"
    assert game_norm("DOTA 2") == game_norm("Dota 2 - EPL Masters") == "DOTA2"


def test_game_norm_league_keywords():
    """联赛名不带项目前缀时，靠关键词兜底。"""
    assert game_norm("2026 PGL Major Singapore - Playoffs") == "CSGO"
    assert game_norm("2026 ESL Challenger League Season 52: NA") == "CSGO"
    assert game_norm("DreamLeague Season 30 - Playoffs") == "DOTA2"
    assert game_norm("2027 VCT Pacific Kickoff: SEA") == "VALORANT"


def test_game_norm_unknown_stays_upper():
    assert game_norm("Some New Game") == "SOME NEW GAME"
    assert game_norm("") == ""


def test_match_events_bridges_game_spelling():
    """同一个项目、写法不同（LOL vs LoL）也要能配上。

    旧代码是 `a.game != b.game` 硬比较，这种对永远不成立。
    """
    soft = [_ev("soft", "S1", "LOL", "T1", "Gen.G")]
    sharp = [_ev("pinnacle", "P1", "LoL - LCK", "T1", "GEN")]
    pairs = match_events(soft, sharp)
    assert len(pairs) == 1
    assert pairs[0][1].event_id == "P1"


def test_match_events_still_blocks_different_games():
    """项目确实不同（CSGO vs LOL）就不能配，哪怕队名撞了。"""
    soft = [_ev("soft", "S1", "CSGO", "NAVI", "FaZe")]
    sharp = [_ev("pinnacle", "P1", "LOL", "NAVI", "FaZe")]
    assert match_events(soft, sharp) == []


# ---------------------------------------------------------------- 诊断：逐层


def test_diagnose_no_sharp_data_is_network_not_matching():
    """平博整个没数据时，headline 要说网络/代理，而不是"队名不像"。"""
    soft = [_ev("soft", "S1", "CSGO", "NAVI", "FaZe")]
    d = diagnose(soft, [], sharp_errors={
        "pinnacle": "SourceError: ConnectTimeout: timed out"})
    assert d["stage"] == "no_sharp"
    assert "完全没有数据" in d["headline"]
    assert "ConnectTimeout" in d["headline"]
    assert "代理" in d["advice"]
    assert d["pairs"] == 0


def test_diagnose_no_soft_data():
    d = diagnose([], [_ev("pinnacle", "P1", "CSGO", "A", "B")],
                 soft_errors={"soft": "AuthError: token 过期"})
    assert d["stage"] == "no_soft"
    assert "token" in d["advice"]


def test_diagnose_no_overlap_game_explains_coverage():
    """软庄全是 MLBB、平博全是 CS，要说"项目不重叠"而不是 bug。"""
    soft = [_ev("soft", "S1", "MOBILE LEGEND", "A", "B"),
            _ev("soft", "S2", "ARENA OF VALOR", "C", "D")]
    sharp = [_ev("pinnacle", "P1", "CSGO", "E", "F")]
    d = diagnose(soft, sharp)
    assert d["stage"] == "no_overlap_game"
    assert "没有一个共同项目" in d["headline"]
    assert set(d["games"]["soft_only"]) == {"MOBILE LEGEND", "ARENA OF VALOR"}
    assert d["games"]["sharp_only"] == ["CSGO"]
    # 提示里要说明"平博一般不开这个项目"
    assert d["games"]["soft_only_hint"]["MOBILE LEGEND"]


def test_diagnose_no_team_match_lists_near_candidates():
    """同项目但队名差太多：要把"最接近的一对"列出来。"""
    soft = [_ev("soft", "S1", "CSGO", "Natus Vincere", "FaZe Clan")]
    sharp = [_ev("pinnacle", "P1", "CSGO", "NaVi", "FaZe")]
    # 归一化后 navi/faze 一致 → 应该配上，不触发 no_team_match
    assert diagnose(soft, sharp)["stage"] == "ok"

    soft2 = [_ev("soft", "S2", "CSGO", "Alpha Squad", "Beta Crew")]
    sharp2 = [_ev("pinnacle", "P2", "CSGO", "Gamma Five", "Delta Six")]
    d = diagnose(soft2, sharp2, threshold=0.7, near_threshold=0.3)
    assert d["stage"] == "no_team_match"
    assert "补别名表" in d["advice"]
    assert d["near"], "应该给出'差一点'的候选"


def test_diagnose_no_market_overlap():
    """队名配上了，但一边只有整场胜负、一边只有单局胜负。"""
    soft = [_ev("soft", "S1", "CSGO", "NAVI", "FaZe",
                [_ml("NAVI", "FaZe")])]
    map_ml = Market(MARKET_MAP_ML, map_index=1, outcomes=(
        Outcome("home", "NAVI", 1.8), Outcome("away", "FaZe", 2.0)))
    sharp = [_ev("pinnacle", "P1", "CSGO", "NAVI", "FaZe", [map_ml])]
    d = diagnose(soft, sharp)
    assert d["pairs"] == 1
    assert d["stage"] == "no_market_overlap"
    assert d["market_overlap"]["paired_without_common_market"] == 1
    assert d["market_overlap"]["samples"][0]["match"] == "NAVI vs FaZe"


def test_diagnose_ok_when_everything_lines_up():
    soft = [_ev("soft", "S1", "CSGO", "NAVI", "FaZe")]
    sharp = [_ev("pinnacle", "P1", "CSGO", "NAVI", "FaZe")]
    d = diagnose(soft, sharp)
    assert d["stage"] == "ok"
    assert d["pairs"] == 1
    assert d["market_overlap"]["paired_with_common_market"] == 1


def test_diagnose_is_json_serializable():
    import json
    soft = [_ev("soft", "S1", "CSGO", "NAVI", "FaZe")]
    sharp = [_ev("pinnacle", "P1", "LOL", "T1", "GEN")]
    json.dumps(diagnose(soft, sharp), ensure_ascii=False)


def test_engine_snapshot_carries_diagnosis():
    """快照里必须带诊断 —— 面板「匹配诊断」块读的就是它。"""
    from oddsarb.engine import Engine

    class Src:
        def __init__(self, evs):
            self.evs = evs

        def fetch(self):
            return self.evs

    eng = Engine({"soft": Src([_ev("soft", "S1", "CSGO", "A", "B")]),
                  "pinnacle": Src([])}, poll_sec=30, mode="live")
    d = eng.tick().to_dict()
    assert d["diagnosis"]["stage"] == "no_sharp"


def test_engine_uses_configured_threshold():
    """matching.threshold 以前是死键；现在真的传给匹配器。"""
    from oddsarb.engine import Engine

    class Src:
        def __init__(self, evs):
            self.evs = evs

        def fetch(self):
            return self.evs

    soft = [_ev("soft", "S1", "CSGO", "NAVI", "FaZe")]
    sharp = [_ev("pinnacle", "P1", "CSGO", "NAVIU", "FaZEU")]
    src = {"soft": Src(soft), "pinnacle": Src(sharp)}
    loose = Engine(src, poll_sec=30, mode="live", match_threshold=0.5).tick()
    strict = Engine(src, poll_sec=30, mode="live", match_threshold=0.99).tick()
    assert loose.matched >= 1
    assert strict.matched == 0
