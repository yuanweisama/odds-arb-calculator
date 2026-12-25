"""PS3838（平博）账号通道：解析器、会话文件、PinnacleSource 优先/回退。"""

from __future__ import annotations

import json
import sys
from pathlib import Path

import httpx
import pytest

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "src"))

from oddsarb.models import (
    MARKET_MAP_HANDICAP,
    MARKET_MAP_ML,
    MARKET_MAP_TOTAL,
    MARKET_MATCH_HANDICAP,
    MARKET_MATCH_ML,
    MARKET_MATCH_TOTAL,
)
from oddsarb.sources import PinnacleSource
from oddsarb.sources.factory import find_pinnacle_account
from oddsarb.sources.ps3838 import (
    build_compact_events,
    clean_auth_headers,
    compact_events_params,
    load_session_cookies,
    load_session_headers,
    save_session_cookies,
)

FIX = Path(__file__).resolve().parent / "fixtures"


def load(name: str):
    return json.loads((FIX / name).read_text(encoding="utf-8"))


def _event(eid="E1", home="NAVI", away="FaZe", parent=0, live=0,
           period0=None, period1=None):
    ev = [None] * 29
    ev[0] = eid
    ev[1] = home
    ev[2] = away
    ev[4] = 1730000000000
    ev[5] = True
    ev[6] = live
    ev[8] = {"0": period0}
    if period1 is not None:
        ev[8]["1"] = period1
    ev[17] = "STARTED"
    ev[28] = parent
    return ev


def _payload(events, live_events=None):
    league = [100, "CS2 - Test League", events]
    sport = [1, "Esports", [league]]
    return {"n": [sport], "l": [[1, "Esports", [[101, "CS2 - Live", live_events or []]]]]}


def _period0():
    # spreads / totals / moneyline([away, home, draw, id])
    return [
        [[1.5, -1.5, -1.5, "1.80", "2.00", True, False, 11]],
        [[0, 2.5, "1.90", "1.90", 22]],
        ["2.50", "1.50", None, 33],
        0,
        None, None, None, None, None, None, None,
        "STARTED",
    ]


def test_compact_params_include_esports_and_credentials():
    p = compact_events_params(12, now_ms=123456)
    assert p["sp"] == "12"
    assert p["mk"] == "3"
    assert p["locale"] == "en_US"
    assert p["withCredentials"] == "true"
    assert p["_"] == "123456"


def test_build_compact_events_parses_markets_and_sides():
    evs = build_compact_events(_payload([_event(period0=_period0())]))
    assert len(evs) == 1
    ev = evs[0]
    assert ev.source == "pinnacle"
    assert ev.event_id == "E1"
    assert ev.home == "NAVI" and ev.away == "FaZe"
    assert ev.game == "CSGO"
    assert ev.league == "CS2 - Test League"
    assert ev.live is False

    by_type = {m.market_type: m for m in ev.markets}
    assert set(by_type) == {MARKET_MATCH_ML, MARKET_MATCH_HANDICAP, MARKET_MATCH_TOTAL}

    ml = by_type[MARKET_MATCH_ML]
    assert ml.market_id == "33"
    assert ml.map_index is None
    odds = {o.key: o.odds for o in ml.outcomes}
    # moneyline 数组是 [客队赔率, 主队赔率] —— 不能写反
    assert odds == {"home": 1.50, "away": 2.50}
    names = {o.key: o.name for o in ml.outcomes}
    assert names == {"home": "NAVI", "away": "FaZe"}

    hdp = by_type[MARKET_MATCH_HANDICAP]
    assert hdp.market_id == "11"
    assert hdp.line == pytest.approx(-1.5)
    h = {o.key: o for o in hdp.outcomes}
    assert h["home"].odds == pytest.approx(1.80)
    assert h["away"].odds == pytest.approx(2.00)
    assert h["home"].name == "NAVI -1.5"
    assert h["away"].name == "FaZe +1.5"

    tot = by_type[MARKET_MATCH_TOTAL]
    assert tot.market_id == "22"
    assert tot.line == pytest.approx(2.5)
    t = {o.key: o for o in tot.outcomes}
    assert t["over"].odds == pytest.approx(1.90)
    assert t["under"].odds == pytest.approx(1.90)


def test_build_compact_events_map_period_and_live_block():
    map_period = _period0()
    map_period[3] = 1
    evs = build_compact_events(_payload(
        [_event("E1", period0=_period0(), period1=map_period)],
        live_events=[_event("L1", live=1, period0=_period0())],
    ))
    by_id = {e.event_id: e for e in evs}
    assert set(by_id) == {"E1", "L1"}
    assert by_id["L1"].live is True

    e1 = by_id["E1"]
    map_types = {m.market_type for m in e1.markets if m.map_index == 1}
    assert map_types == {MARKET_MAP_ML, MARKET_MAP_HANDICAP, MARKET_MAP_TOTAL}
    assert all(m.map_index == 1 for m in e1.markets if m.market_type in map_types)


def test_build_compact_events_skips_children_and_empty():
    evs = build_compact_events(_payload([
        _event("P1", period0=_period0()),
        _event("C1", parent=123, period0=_period0()),
        _event("P1", period0=_period0()),          # 重复 id
        _event("E2", period0=[None, None, None]),  # 没盘口
    ]))
    assert [e.event_id for e in evs] == ["P1"]
    assert build_compact_events(None) == []
    assert build_compact_events({"n": "bad"}) == []


def test_session_cookies_roundtrip_and_permissions(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    path = save_session_cookies("pb", [
        {"name": "JSESSIONID", "value": "v1", "domain": ".ps3838.com", "path": "/"},
        {"name": "other", "value": "x", "domain": ".example.com", "path": "/"},
        {"name": "", "value": "y", "domain": ".ps3838.com"},
    ])
    assert path == tmp_path / ".dsh" / "pb_ps3838_session.json"
    assert oct(path.stat().st_mode & 0o777) == "0o600"
    got = load_session_cookies("pb")
    assert got == [{"name": "JSESSIONID", "value": "v1",
                    "domain": ".ps3838.com", "path": "/"}]
    assert load_session_cookies("nobody") == []
    path.write_text("not json", encoding="utf-8")
    assert load_session_cookies(path) == []


def test_session_headers_roundtrip_and_whitelist(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    headers = clean_auth_headers({
        "X-Custid": "id=U&hash=H",
        "X-U": "u-token",
        "x-app-data": "lang=zh_CN;dp3xj=abc",
        "Authorization": "should-drop",
        "Cookie": "should-drop",
        "X-SLID": "",
    })
    assert set(headers) == {"X-Custid", "X-U", "x-app-data"}
    path = save_session_cookies("pb", [], headers)
    assert load_session_headers("pb") == headers
    assert load_session_headers("nobody") == {}


def _ps_payload():
    return _payload([_event("PS1", period0=_period0())])


def test_pinnacle_without_session_uses_guest_not_ps3838(tmp_path):
    seen: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request.url.path)
        if request.url.path.endswith("/matchups"):
            return httpx.Response(200, json=load("pinnacle_matchups.json"))
        if request.url.path.endswith("/markets/straight"):
            return httpx.Response(200, json=load("pinnacle_markets.json"))
        raise AssertionError("unexpected " + request.url.path)

    src = PinnacleSource(
        api_key="k", account_name="pb",
        account_session_file=str(tmp_path / "missing.json"),
        transport=httpx.MockTransport(handler),
    )
    guest = src.fetch()
    assert len(guest) == 2
    assert not any("compact/events" in p for p in seen)
    assert any(p.endswith("/matchups") for p in seen)
    assert src._account_mode == "guest"


def test_pinnacle_expired_session_skips_ps3838_and_uses_guest(tmp_path):
    seen: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request.url.path)
        if request.url.path.endswith("/data.nocache-v2"):
            return httpx.Response(200, json={
                "status": "UNAUTHENTICATED", "userData": {"auth": False}})
        if "compact/events" in request.url.path:
            raise AssertionError("expired session should not request compact events")
        if request.url.path.endswith("/matchups"):
            return httpx.Response(200, json=load("pinnacle_matchups.json"))
        if request.url.path.endswith("/markets/straight"):
            return httpx.Response(200, json=load("pinnacle_markets.json"))
        raise AssertionError("unexpected " + request.url.path)

    path = tmp_path / "pb_session.json"
    path.write_text(json.dumps({
        "account": "pb", "saved_at": 1, "cookies": [],
        "headers": {"X-U": "expired-token"},
    }), encoding="utf-8")
    src = PinnacleSource(
        api_key="k", account_name="pb",
        account_session_file=str(path),
        transport=httpx.MockTransport(handler),
    )
    guest = src.fetch()
    assert len(guest) == 2
    assert not any("compact/events" in p for p in seen)
    assert src._account_mode == "session_expired"
    assert src._ps3838_authed is False


def test_pinnacle_ps3838_451_falls_back_to_guest(tmp_path):
    seen: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request.url.path)
        if request.url.path.endswith("/data.nocache-v2"):
            return httpx.Response(200, json={
                "status": "CONVERTED", "userData": {"auth": True}})
        if "compact/events" in request.url.path:
            return httpx.Response(451)
        if request.url.path.endswith("/matchups"):
            return httpx.Response(200, json=load("pinnacle_matchups.json"))
        if request.url.path.endswith("/markets/straight"):
            return httpx.Response(200, json=load("pinnacle_markets.json"))
        raise AssertionError("unexpected " + request.url.path)

    path = tmp_path / "pb_session.json"
    path.write_text(json.dumps({
        "account": "pb", "saved_at": 1, "cookies": [],
        "headers": {"X-U": "valid-token"},
    }), encoding="utf-8")
    src = PinnacleSource(
        api_key="k", account_name="pb",
        account_session_file=str(path),
        transport=httpx.MockTransport(handler),
    )
    guest = src.fetch()
    assert len(guest) == 2
    assert any(p.endswith("/matchups") for p in seen)
    assert src._account_mode == "fallback"


def test_pinnacle_uses_ps3838_auth_headers(tmp_path):
    seen: dict[str, str] = {}

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/data.nocache-v2"):
            seen.update({k.lower(): v for k, v in request.headers.items()})
            return httpx.Response(200, json={
                "status": "CONVERTED", "userData": {"auth": True}})
        if "compact/events" in request.url.path:
            seen.update({k.lower(): v for k, v in request.headers.items()})
            return httpx.Response(200, json=_ps_payload())
        raise AssertionError("unexpected " + request.url.path)

    path = tmp_path / "pb_session.json"
    path.write_text(json.dumps({
        "account": "pb", "saved_at": 1, "cookies": [],
        "headers": {"X-Custid": "id=U&hash=H", "X-U": "u-token",
                    "x-app-data": "lang=zh_CN", "v-hucode": "abc"},
    }), encoding="utf-8")
    src = PinnacleSource(
        api_key="k", account_name="pb",
        account_session_file=str(path),
        transport=httpx.MockTransport(handler),
    )
    events = src.fetch()
    assert [e.event_id for e in events] == ["PS1"]
    assert src._account_mode == "ps3838_account"
    assert src._ps3838_authed is True
    assert seen["x-custid"] == "id=U&hash=H"
    assert seen["x-u"] == "u-token"
    assert seen["x-app-data"] == "lang=zh_CN"
    assert seen["v-hucode"] == "abc"


def test_pinnacle_without_account_uses_guest_only():
    seen: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request.url.path)
        if request.url.path.endswith("/matchups"):
            return httpx.Response(200, json=load("pinnacle_matchups.json"))
        return httpx.Response(200, json=load("pinnacle_markets.json"))

    src = PinnacleSource(api_key="k", transport=httpx.MockTransport(handler))
    assert len(src.fetch()) == 2
    assert all("compact/events" not in p for p in seen)


def test_find_pinnacle_account_auto_detects_ps3838():
    cfg = {"betting": {"accounts": [
        {"name": "golden456", "login_url": "https://doowhite-usa.com/", "enabled": True},
        {"name": "sb", "login_url": "https://www.ps3838.com/", "sandbox": True, "enabled": True},
        {"name": "pb", "login_url": "https://www.ps3838.com/", "enabled": True},
    ]}}
    acc = find_pinnacle_account(cfg, {})
    assert acc and acc["name"] == "pb"
    assert find_pinnacle_account(cfg, {"account": "golden456"})["name"] == "golden456"
    assert find_pinnacle_account({"betting": {"accounts": []}}, {}) is None
    assert find_pinnacle_account(cfg, {"account": "nope"}) is None

