"""实时数据源（doowhite / pinnacle）的解析与取数测试。

全程不联网：响应用 tests/fixtures 里的形状 + httpx.MockTransport 模拟。
真实端点能不能通，用 `tools/check_live.py` 验（需要真 token）。
"""

from __future__ import annotations

import json
import sys
from pathlib import Path

import httpx
import pytest

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "src"))

from oddsarb.config import DEFAULT_CONFIG, merge_defaults
from oddsarb.engine import Engine
from oddsarb.models import (
    MARKET_MAP_HANDICAP,
    MARKET_MAP_TOTAL,
    MARKET_MATCH_HANDICAP,
    MARKET_MATCH_ML,
    MARKET_MATCH_TOTAL,
)
from oddsarb.sources import (
    DoowhiteSource,
    FileSource,
    MockSource,
    PinnacleSource,
    build_sources,
    describe_sources,
)
from oddsarb.sources.doowhite import AuthError, game_norm, map_market_type, parse_dt, parse_event
from oddsarb.sources.base import SourceError
from oddsarb.sources.pinnacle import (
    american_to_decimal,
    build_events,
    game_from_league,
    mk_type,
    parse_markets,
)

FIX = Path(__file__).resolve().parent / "fixtures"


def load(name: str):
    return json.loads((FIX / name).read_text(encoding="utf-8"))


# ---------------------------------------------------------------- doowhite 解析


def test_doowhite_parse_event_basic():
    data = load("doowhite_featured.json")
    ev = parse_event(data["results"][0], book="soft")

    assert ev is not None
    assert ev.source == "soft"
    assert ev.event_id == "DW1001"
    assert ev.game == "CSGO"          # CS2 → CSGO
    assert ev.league == "PGL Major"
    assert (ev.home, ev.away) == ("NAVI", "FaZe")
    assert ev.live is True            # in_play == "true"
    assert ev.start_time is not None


def test_doowhite_parse_event_market_mapping():
    ev = parse_event(load("doowhite_featured.json")["results"][0])
    by_type = {m.market_type: m for m in ev.markets}

    # 三选一的 THREE WAY 被丢掉，剩下 3 个两选一盘口
    assert set(by_type) == {MARKET_MAP_HANDICAP, MARKET_MATCH_ML, MARKET_MAP_TOTAL}

    hdp = by_type[MARKET_MAP_HANDICAP]
    assert hdp.map_index == 1
    assert hdp.line == pytest.approx(-1.5)
    # 大小盘的线取 "over" 那条，否则不同线的大小盘会互相对齐
    assert by_type[MARKET_MAP_TOTAL].line == pytest.approx(2.5)
    assert [o.key for o in hdp.outcomes] == ["home", "away"]
    assert hdp.outcomes[0].odds == pytest.approx(2.10)
    # status != open 的 draw 被丢掉
    assert all(o.key != "draw" for m in ev.markets for o in m.outcomes)


def test_doowhite_parse_event_without_teams_is_dropped():
    data = load("doowhite_featured.json")
    assert parse_event(data["results"][2]) is None


def test_doowhite_parse_event_without_2way_markets_is_dropped():
    assert parse_event({
        "home": {"team_name": "A"}, "away": {"team_name": "B"},
        "markets": [{"market_type_name": "WINNER", "selection": [
            {"status": "open", "bet_type_selection": "home", "euro_odds": 2.0},
        ]}],
    }) is None


def test_doowhite_map_market_type():
    assert map_market_type("ROUND HANDICAP", 1) == (MARKET_MAP_HANDICAP, 1)
    assert map_market_type("MAP HANDICAP", 2) == (MARKET_MAP_HANDICAP, 2)
    assert map_market_type("HANDICAP", None) == (MARKET_MATCH_HANDICAP, None)
    assert map_market_type("WINNER", None) == (MARKET_MATCH_ML, None)
    assert map_market_type("WINNER", 1) == ("map_ml", 1)
    assert map_market_type("TOTAL", 1) == (MARKET_MAP_TOTAL, 1)
    assert map_market_type("TOTAL", None) == (MARKET_MATCH_TOTAL, None)
    assert map_market_type("OVER/UNDER", 1) == (MARKET_MAP_TOTAL, 1)
    # 认不出来的退化成原名，不会炸
    assert map_market_type("Player Props", None) == ("player_props", None)


def test_doowhite_game_and_time():
    assert game_norm("CS:GO") == "CSGO"
    assert game_norm("League of Legends") == "LOL"
    assert game_norm("DOTA 2") == "DOTA2"
    assert game_norm("Some New Game") == "SOME NEW GAME"
    assert parse_dt("") is None
    assert parse_dt("not-a-date") is None
    assert parse_dt("2026-12-08T10:00:00+00").isoformat() == "2026-12-08T10:00:00+00:00"


# ---------------------------------------------------------------- doowhite 取数


def test_doowhite_fetch_paginates_and_sends_token():
    data = load("doowhite_featured.json")
    calls: list[int] = []

    def handler(request: httpx.Request) -> httpx.Response:
        assert request.headers.get("authorization") == "Token test-token"
        page = int(request.url.params.get("page", "1"))
        calls.append(page)
        if page == 1:
            return httpx.Response(200, json={"results": [data["results"][0]], "next": "page2"})
        return httpx.Response(200, json={"results": [data["results"][1]], "next": None})

    src = DoowhiteSource(token="test-token", transport=httpx.MockTransport(handler), max_pages=5)
    events = src.fetch()

    assert calls == [1, 2]
    assert [e.event_id for e in events] == ["DW1001", "DW1002"]
    assert src.last_data_ts > 0


def test_doowhite_fetch_stops_at_max_pages():
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"results": [], "next": "always"})

    src = DoowhiteSource(token="t", transport=httpx.MockTransport(handler), max_pages=3)
    assert src.fetch() == []


def test_doowhite_401_without_public_token_explains_why():
    """没配 public-token 时，401 要明确指向它，而不是笼统说 token 过期。"""

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(401, json={"msg": "Invalid Authorization Token"})

    src = DoowhiteSource(token="t", public_token="", trust_env=False,
                         public_token_file="/nonexistent",
                         transport=httpx.MockTransport(handler))
    with pytest.raises(AuthError) as ei:
        src.fetch()
    assert "public-token" in str(ei.value)


def test_doowhite_401_raises_auth_error_without_leaking_token():
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(401, json={"msg": "Invalid Authorization Token"})

    src = DoowhiteSource(token="secret-token-xyz", public_token="pt-123",
                         transport=httpx.MockTransport(handler))
    with pytest.raises(AuthError) as ei:
        src.fetch()
    msg = str(ei.value)
    assert "过期" in msg or "无效" in msg
    assert "secret-token-xyz" not in msg
    assert "pt-123" not in msg


def test_doowhite_missing_token(monkeypatch, tmp_path):
    monkeypatch.delenv("ODDSARB_DOOWHITE_TOKEN", raising=False)
    src = DoowhiteSource(token="", token_env="ODDSARB_DOOWHITE_TOKEN",
                         token_file=str(tmp_path / "nope"), trust_env=False)
    with pytest.raises(AuthError):
        src.fetch()


def test_doowhite_server_error_becomes_source_error():
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(500, text="boom")

    src = DoowhiteSource(token="t", transport=httpx.MockTransport(handler), retries=0)
    with pytest.raises(SourceError) as ei:
        src.fetch()
    assert not isinstance(ei.value, AuthError)


# ---------------------------------------------------------------- pinnacle


@pytest.mark.parametrize("price,expected", [
    (-200, 1.5),
    (-150, 1.0 + 100.0 / 150),
    (150, 2.5),
    (100, 2.0),
    (0, 0.0),
    (None, 0.0),
])
def test_american_to_decimal(price, expected):
    assert american_to_decimal(price) == pytest.approx(expected)


def test_mk_type():
    assert mk_type(0, "moneyline") == (MARKET_MATCH_ML, None)
    assert mk_type(1, "moneyline") == ("map_ml", 1)
    assert mk_type(0, "spread") == (MARKET_MATCH_HANDICAP, None)
    assert mk_type(2, "spread") == (MARKET_MAP_HANDICAP, 2)
    assert mk_type(0, "total") == (MARKET_MATCH_TOTAL, None)
    assert mk_type(1, "total") == (MARKET_MAP_TOTAL, 1)
    assert mk_type(3, "custom") == ("custom", 3)


def test_game_from_league():
    assert game_from_league("CS2 - PGL Major") == "CSGO"
    assert game_from_league("League of Legends - LCK") == "LOL"
    assert game_from_league("DOTA 2 - ESL One") == "DOTA2"
    assert game_from_league("") == ""


def test_pinnacle_parse_markets():
    mks = parse_markets(load("pinnacle_markets.json"))
    assert [m.market_type for m in mks] == [
        MARKET_MATCH_ML, MARKET_MAP_HANDICAP, MARKET_MAP_TOTAL, "map_ml",
    ]
    ml, spread, total, map_ml = mks
    assert ml.outcomes[0].odds == pytest.approx(1.0 + 100.0 / 150)
    assert ml.outcomes[1].odds == pytest.approx(2.3)
    assert spread.line == pytest.approx(-1.5)
    assert spread.map_index == 1
    assert total.line == pytest.approx(2.5)
    assert [o.key for o in total.outcomes] == ["over", "under"]


def test_pinnacle_closed_markets_skipped():
    raw = [{"matchupId": 1, "type": "moneyline", "period": 0, "status": "closed",
            "prices": [{"designation": "home", "price": -110},
                       {"designation": "away", "price": -110}]}]
    assert parse_markets(raw) == []


def test_pinnacle_build_events_replaces_placeholder_names():
    evs = build_events(load("pinnacle_matchups.json"), load("pinnacle_markets.json"))
    assert [e.event_id for e in evs] == ["9001", "9002"]

    first = evs[0]
    assert first.source == "pinnacle"
    assert first.game == "CSGO"
    assert (first.home, first.away) == ("Natus Vincere", "FaZe Clan")
    assert first.live is False
    # 占位名 home/away 换成队名，页面上直接可读
    spread = next(m for m in first.markets if m.market_type == MARKET_MAP_HANDICAP)
    assert spread.outcomes[0].name.startswith("Natus Vincere")
    ml = next(m for m in first.markets if m.market_type == MARKET_MATCH_ML)
    assert ml.outcomes[0].name == "Natus Vincere"
    assert ml.outcomes[1].name == "FaZe Clan"

    second = evs[1]
    assert second.game == "LOL"
    assert second.live is True
    # 9002 只有一条 closed moneyline + 一条 open 单局 moneyline
    assert [m.market_type for m in second.markets] == ["map_ml"]


def test_pinnacle_fetch_uses_key_and_both_endpoints():
    seen: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        assert request.headers.get("x-api-key") == "test-key"
        seen.append(request.url.path)
        if request.url.path.endswith("/matchups"):
            return httpx.Response(200, json=load("pinnacle_matchups.json"))
        return httpx.Response(200, json=load("pinnacle_markets.json"))

    src = PinnacleSource(api_key="test-key", transport=httpx.MockTransport(handler))
    events = src.fetch()

    assert len(seen) == 2
    assert seen[0].endswith("/0.1/sports/12/matchups")
    assert seen[1].endswith("/0.1/sports/12/markets/straight")
    assert len(events) == 2


def test_pinnacle_falls_back_to_public_guest_key(monkeypatch, tmp_path):
    """没配自己的 api_key 时，自动用访客接口的公开 key（不需要账号）。"""
    monkeypatch.delenv("ODDSARB_PINNACLE_API_KEY", raising=False)
    src = PinnacleSource(api_key="", api_key_env="ODDSARB_PINNACLE_API_KEY",
                         api_key_file=str(tmp_path / "nope"), trust_env=False)
    assert src.api_key == "CmX2KcMrXuFmNg6YFbmTxE0y9CIrOi0R"
    assert src.has_key is True


def test_pinnacle_dict_wrapped_payload_tolerated():
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/matchups"):
            return httpx.Response(200, json={"matchups": load("pinnacle_matchups.json")})
        return httpx.Response(200, json={"markets": load("pinnacle_markets.json")})

    src = PinnacleSource(api_key="k", transport=httpx.MockTransport(handler))
    assert len(src.fetch()) == 2


# ---------------------------------------------------------------- 工厂 / 配置


def test_factory_mock_mode():
    srcs = build_sources({"sources": {"mode": "mock"}})
    assert set(srcs) == {"soft", "pinnacle"}
    assert all(isinstance(s, MockSource) for s in srcs.values())


def test_factory_file_mode():
    srcs = build_sources({
        "sources": {"mode": "file"},
        "data_file": "data/sample_odds.json",
    })
    assert set(srcs) == {"soft", "pinnacle"}
    assert all(isinstance(s, FileSource) for s in srcs.values())


def test_factory_live_mode_builds_configured_books():
    cfg = merge_defaults({"sources": {"mode": "live", "books": {
        "soft": {"type": "mock"},
        "pinnacle": {"type": "mock"},
    }}})
    srcs = build_sources(cfg)
    assert set(srcs) == {"soft", "pinnacle"}
    assert describe_sources(srcs) == {"soft": "mock", "pinnacle": "mock"}


def test_factory_live_mode_unknown_type_raises():
    with pytest.raises(ValueError):
        build_sources({"sources": {"mode": "live", "books": {"soft": {"type": "nope"}}}})


def test_factory_live_mode_skips_disabled_books():
    cfg = merge_defaults({"sources": {"mode": "live", "books": {
        "soft": {"type": "mock"},
        "pinnacle": {"type": "mock", "enabled": False},
    }}})
    assert set(build_sources(cfg)) == {"soft"}


def test_deep_merge_keeps_sibling_books():
    cfg = merge_defaults({"sources": {"books": {"soft": {"token": "t"}}}})
    assert cfg["sources"]["books"]["soft"]["token"] == "t"
    assert cfg["sources"]["books"]["soft"]["type"] == "doowhite"
    # 只改 soft 不会把 pinnacle 冲掉
    assert cfg["sources"]["books"]["pinnacle"]["type"] == "pinnacle"
    # 默认配置本身不被污染
    assert DEFAULT_CONFIG["sources"]["books"]["soft"]["token"] == ""


# ---------------------------------------------------------------- 快照 → 前端


def test_snapshot_carries_mode_and_books():
    class Src:
        name = "x"

        def fetch(self):
            return []

    eng = Engine({"soft": Src(), "pinnacle": Src()}, mode="live",
                 books={"soft": "doowhite", "pinnacle": "pinnacle"})
    d = eng.tick().to_dict()

    assert d["mode"] == "live"
    assert d["mock"] is False
    assert d["books"] == {"soft": "doowhite", "pinnacle": "pinnacle"}
    assert d["strategy"]["decision_mode"] == "surebet"
    # 必须能直接 JSON 序列化（WS 要发它）
    json.dumps(d)


def test_snapshot_data_age_is_time_since_last_fetch():
    class Src:
        name = "x"

        def fetch(self):
            return []

    eng = Engine({"soft": Src(), "pinnacle": Src()}, poll_sec=60)
    first = eng.tick()
    assert first.data_age == -1.0          # 第一轮没有"上一轮"
    second = eng.tick()
    assert second.data_age >= 0.0


def test_doowhite_tolerates_garbage_items():
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"results": [
            "not-a-dict",
            {"home": {"team_name": "A"}, "away": {"team_name": "B"},
             "markets": ["nope", {"market_type_name": "WINNER", "selection": [
                 "bad", {"status": "open", "bet_type_selection": "home", "euro_odds": 2.0},
                 {"status": "open", "bet_type_selection": "away", "euro_odds": 1.9}]}]},
        ], "next": None})

    src = DoowhiteSource(token="t", transport=httpx.MockTransport(handler))
    events = src.fetch()
    assert len(events) == 1
    assert len(events[0].markets) == 1


def test_pinnacle_tolerates_garbage_items():
    raw = ["nope", {"matchupId": 1, "type": "moneyline", "period": 0, "status": "open",
                    "prices": [{"designation": "home", "price": -110},
                               {"designation": "away", "price": -110}]}]
    assert len(parse_markets(raw)) == 1


# ---------------------------------------------------------------- 凭证来源优先级


def test_doowhite_token_precedence(tmp_path, monkeypatch):
    f = tmp_path / "tok"
    f.write_text("file-token\n", encoding="utf-8")

    assert DoowhiteSource(token="explicit", token_file=str(f),
                          trust_env=False).token == "explicit"

    monkeypatch.setenv("ODDSARB_DOOWHITE_TOKEN", "env-token")
    assert DoowhiteSource(token_file=str(f), trust_env=False).token == "env-token"

    monkeypatch.delenv("ODDSARB_DOOWHITE_TOKEN")
    assert DoowhiteSource(token_file=str(f), trust_env=False).token == "file-token"

    # 文件不存在就是空串，不抛异常
    assert DoowhiteSource(token_file=str(tmp_path / "missing"), trust_env=False).token == ""


def test_pinnacle_key_precedence(tmp_path, monkeypatch):
    f = tmp_path / "key"
    f.write_text("file-key\n", encoding="utf-8")

    assert PinnacleSource(api_key="explicit", api_key_file=str(f),
                          trust_env=False).api_key == "explicit"

    monkeypatch.setenv("ODDSARB_PINNACLE_API_KEY", "env-key")
    assert PinnacleSource(api_key_file=str(f), trust_env=False).api_key == "env-key"

    monkeypatch.delenv("ODDSARB_PINNACLE_API_KEY")
    assert PinnacleSource(api_key_file=str(f), trust_env=False).api_key == "file-key"


# ---------------------------------------------------------------- TF-Authorization 签名


def test_tf_auth_shape():
    from oddsarb.sources.doowhite import tf_auth
    tok = "0002" + "ab" * 128
    sig = tf_auth(tok, now=1796653000)
    assert len(sig) == 128
    assert all(c in "0123456789abcdef" for c in sig)


def test_tf_auth_is_stable_within_10s_window():
    from oddsarb.sources.doowhite import tf_auth
    tok = "0002" + "ab" * 128
    assert tf_auth(tok, 1796653000) == tf_auth(tok, 1796653009)
    assert tf_auth(tok, 1796653000) != tf_auth(tok, 1796653010)


def test_tf_auth_changes_with_token():
    from oddsarb.sources.doowhite import tf_auth
    a = tf_auth("0002" + "ab" * 128, now=1796653000)
    b = tf_auth("0002" + "cd" * 128, now=1796653000)
    assert a != b


def test_tf_auth_empty_on_bad_token():
    from oddsarb.sources.doowhite import tf_auth
    assert tf_auth("") == ""
    assert tf_auth("!!!not base64!!!") == ""


def test_public_token_precedence(tmp_path, monkeypatch):
    f = tmp_path / "pt"
    f.write_text("file-pt\n", encoding="utf-8")
    monkeypatch.delenv("ODDSARB_DOOWHITE_PUBLIC_TOKEN", raising=False)

    assert DoowhiteSource(public_token="explicit", public_token_file=str(f),
                          trust_env=False).public_token == "explicit"

    monkeypatch.setenv("ODDSARB_DOOWHITE_PUBLIC_TOKEN", "env-pt")
    assert DoowhiteSource(public_token_file=str(f), trust_env=False).public_token == "env-pt"

    monkeypatch.delenv("ODDSARB_DOOWHITE_PUBLIC_TOKEN")
    assert DoowhiteSource(public_token_file=str(f), trust_env=False).public_token == "file-pt"


def test_request_carries_three_headers():
    seen = {}

    def handler(request: httpx.Request) -> httpx.Response:
        seen.update(request.headers)
        return httpx.Response(200, json={"results": [], "next": None})

    src = DoowhiteSource(token="0002" + "ab" * 128, public_token="pt-abc",
                         trust_env=False, transport=httpx.MockTransport(handler))
    src.fetch()

    assert seen.get("authorization", "").startswith("Token 0002")
    assert seen.get("public-token") == "pt-abc"
    assert len(seen.get("tf-authorization", "")) == 128


# ---------------------------------------------------------------- 探测脚本的分类逻辑


def test_probe_classify_ok():
    import sys as _sys
    _sys.path.insert(0, str(ROOT / "tools"))
    import probe_once
    assert probe_once._classify(200, '{"ok":true}') == "OK"


def test_probe_classify_cloudflare_block():
    import sys as _sys
    _sys.path.insert(0, str(ROOT / "tools"))
    import probe_once
    assert "BLOCKED" in probe_once._classify(403, "Sorry, you have been blocked")
    assert "BLOCKED" in probe_once._classify(403, "<title>Just a moment...</title>")


def test_probe_classify_auth_failed():
    import sys as _sys
    _sys.path.insert(0, str(ROOT / "tools"))
    import probe_once
    assert probe_once._classify(401, '{"msg":"Invalid Authorization Token"}') == "AUTH_FAILED"


def test_probe_classify_rate_limited_and_5xx():
    import sys as _sys
    _sys.path.insert(0, str(ROOT / "tools"))
    import probe_once
    assert probe_once._classify(429, "") == "RATE_LIMITED"
    assert probe_once._classify(502, "") == "SERVER_ERROR"


# ---------------------------------------------------------------- 实时状态判定


def test_event_status_by_start_time():
    from datetime import datetime, timedelta, timezone
    from oddsarb.sources.doowhite import event_status
    now = datetime(2026, 12, 8, 12, 0, tzinfo=timezone.utc)

    assert event_status(now + timedelta(hours=2), now) == "upcoming"
    assert event_status(now - timedelta(minutes=1), now) == "live"
    assert event_status(now - timedelta(hours=3), now) == "live"
    assert event_status(now - timedelta(hours=20), now) == "finished"
    assert event_status(None, now) == "unknown"


def test_in_play_is_unreliable_but_we_dont_trust_it():
    """站点对三天后的比赛也返回 in_play=true —— 所以我们用开始时间算。"""
    from datetime import datetime, timedelta, timezone
    from oddsarb.sources.doowhite import event_status
    now = datetime(2026, 12, 8, 12, 0, tzinfo=timezone.utc)
    three_days = now + timedelta(days=3)
    # 即使原始数据说 in_play=true，status 仍然是 upcoming
    assert event_status(three_days, now) == "upcoming"


def test_parse_event_sets_status_and_score():
    data = load("doowhite_featured.json")
    ev = parse_event(data["results"][0])
    assert ev.status in ("live", "upcoming", "finished")
    assert ev.best_of == "" or isinstance(ev.best_of, str)


# ---------------------------------------------------------------- 代理配置


def test_proxy_state_and_toggle(tmp_path):
    """代理开关能改配置、能重建数据源。"""
    from fastapi.testclient import TestClient
    from oddsarb.web import app as webapp

    cfg_path = tmp_path / "c.yaml"
    cfg_path.write_text(
        "sources:\n"
        "  mode: mock\n"
        "  books:\n"
        "    soft: {type: doowhite, proxy: ''}\n"
        "    pinnacle: {type: pinnacle, proxy: ''}\n"
        "betting: {enabled: false}\n", encoding="utf-8")
    app = webapp.create_app(cfg_path)
    with TestClient(app) as c:
        j = c.get("/api/proxy").json()
        assert j["enabled"] is False and j["proxy"] == ""

        r = c.post("/api/proxy", json={"enabled": True, "proxy": "http://127.0.0.1:7890"})
        assert r.status_code == 200
        j = r.json()
        assert j["enabled"] is True
        assert j["books"]["pinnacle"] == "http://127.0.0.1:7890"

        r = c.post("/api/proxy", json={"enabled": False, "proxy": ""})
        assert r.json()["books"]["pinnacle"] == ""


def test_proxy_rejects_bad_input(tmp_path):
    from fastapi.testclient import TestClient
    from oddsarb.web import app as webapp

    cfg_path = tmp_path / "c.yaml"
    cfg_path.write_text("sources: {mode: mock, books: {}}\n", encoding="utf-8")
    app = webapp.create_app(cfg_path)
    with TestClient(app) as c:
        # 启用但没填地址
        assert c.post("/api/proxy", json={"enabled": True, "proxy": ""}).status_code == 400
        # 格式不对
        assert c.post("/api/proxy",
                      json={"enabled": True, "proxy": "7890"}).status_code == 400


# ---------------------------------------------------------------- pinnacle 滚球盘口


def test_market_with_null_status_is_kept():
    """status 缺失（null）的盘口不能丢 —— 滚球整场胜负就在这批里。"""
    from oddsarb.sources.pinnacle import parse_markets
    raw = [{
        "key": "s;0;m", "matchupId": 1, "period": 0, "type": "moneyline",
        "status": None,
        "prices": [{"designation": "home", "price": -175},
                   {"designation": "away", "price": 147}],
    }]
    mks = parse_markets(raw)
    assert len(mks) == 1
    assert mks[0].market_type == "match_ml"
    assert mks[0].outcomes[0].odds > 1.0


def test_market_with_only_participant_id_is_skipped():
    """只有 participantId 的 special 盘（谁夺冠这类）没法对齐主客，跳过。"""
    from oddsarb.sources.pinnacle import parse_markets
    raw = [{
        "key": "s;0;m", "matchupId": 1, "period": 0, "type": "moneyline",
        "status": None,
        "prices": [{"participantId": 11, "price": 1700},
                   {"participantId": 12, "price": -120}],
    }]
    assert parse_markets(raw) == []


def test_child_matchup_period0_markets_merge_into_parent():
    """滚球时整场盘口搬到 child matchup，父级只剩单局盘 —— 必须并回去。"""
    from oddsarb.sources.pinnacle import build_events

    parent = {
        "id": 100, "type": "matchup", "parent": None, "isLive": False,
        "startTime": "2026-12-09T11:10:40Z",
        "league": {"name": "Dota 2 - DreamLeague"},
        "participants": [{"name": "1W", "alignment": "home"},
                         {"name": "Xtreme", "alignment": "away"}],
    }
    child = {
        "id": 101, "type": "matchup", "parent": {"id": 100}, "isLive": True,
        "startTime": "2026-12-09T11:10:00Z",
        "league": {"name": "Dota 2 - DreamLeague"},
        "participants": parent["participants"],
    }
    markets = [
        {"key": "s;2;m", "matchupId": 100, "period": 2, "type": "moneyline",
         "status": "open",
         "prices": [{"designation": "home", "price": -187},
                    {"designation": "away", "price": 157}]},
        {"key": "s;0;m", "matchupId": 101, "period": 0, "type": "moneyline",
         "status": "open",
         "prices": [{"designation": "home", "price": -759},
                    {"designation": "away", "price": 469}]},
    ]
    evs = build_events([parent, child], markets)
    assert len(evs) == 1                       # 子级不单独成场
    types = {m.market_type for m in evs[0].markets}
    assert "match_ml" in types                 # 整场赔率到位了
    assert "map_ml" in types


def test_live_event_kept_when_all_odds_suspended():
    """滚球时赔率被 pause/resulting 锁住，比赛不能因此被丢掉。"""
    from oddsarb.sources.doowhite import parse_event
    from datetime import datetime, timedelta, timezone

    past = (datetime.now(timezone.utc) - timedelta(minutes=30))
    ev = {
        "event_id": "1", "game_name": "DOTA2",
        "home": {"team_name": "A"}, "away": {"team_name": "B"},
        "start_datetime_utc": past.strftime("%Y-%m-%d %H:%M:%S+00"),
        "match_scoreline": "0:1",
        "markets": [{"market_type_name": "WINNER", "market_id": 1,
                     "selection": [
                         {"status": "pause", "euro_odds": 2.0, "bet_type_selection": "home"},
                         {"status": "pause", "euro_odds": 1.8, "bet_type_selection": "away"}]}],
    }
    parsed = parse_event(ev)
    assert parsed is not None            # 比赛保留
    assert parsed.status == "live"
    assert parsed.suspended == "赔率暂停"
    assert parsed.markets == ()          # 但确实没有可下注盘口


def test_upcoming_event_without_markets_still_dropped():
    """未开赛且没盘口的，继续丢（避免列表被空比赛占满）。"""
    from oddsarb.sources.doowhite import parse_event
    from datetime import datetime, timedelta, timezone

    future = (datetime.now(timezone.utc) + timedelta(hours=5))
    ev = {
        "event_id": "2", "game_name": "DOTA2",
        "home": {"team_name": "C"}, "away": {"team_name": "D"},
        "start_datetime_utc": future.strftime("%Y-%m-%d %H:%M:%S+00"),
        "markets": [],
    }
    assert parse_event(ev) is None


def test_doowhite_retries_transient_ssl_eof(monkeypatch):
    """瞬时 SSL EOF（走代理偶发）要能自动重试成功，不能整轮丢数据。"""
    import time as _t

    calls = {"n": 0}

    def handler(request: httpx.Request) -> httpx.Response:
        calls["n"] += 1
        if calls["n"] == 1:
            raise httpx.ConnectError("[SSL: UNEXPECTED_EOF_WHILE_READING]")
        return httpx.Response(200, json={"results": [], "next": None})

    monkeypatch.setattr(_t, "sleep", lambda *_a, **_k: None)
    src = DoowhiteSource(token="t", transport=httpx.MockTransport(handler),
                         retries=3, max_pages=1)
    assert src.fetch() == []
    assert calls["n"] == 2


def test_factory_doowhite_default_retries():
    from oddsarb.sources.factory import BUILDERS
    src = BUILDERS["doowhite"]({"api_v4_url": "https://x.example", "token": "t"}, "soft")
    assert src.retries == 3
    src0 = BUILDERS["doowhite"]({"api_v4_url": "https://x.example", "token": "t",
                                 "retries": 0}, "soft")
    assert src0.retries == 0
