"""多钝庄（多家软庄）：归属、盘口 id、真实下单的三道闸。

用户要接的是「4 家钝庄 + 1 家锐庄」。原来引擎只有 soft / pinnacle 两个角色，
多接一家就得复制整个引擎。这组测试锁住三件事：

1. 同一条机会要能说出**是哪家软庄的**（`book` 字段）
2. 每条腿要带**站点自己的 market_id**（下单要用，不能拿机会 id 顶替）
3. 真实下注默认关闭，且三道闸缺一不可
"""

from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "src"))

from oddsarb.engine import Engine
from oddsarb.models import (
    MARKET_MATCH_ML,
    Event,
    Market,
    Outcome,
)


def _ev(src, eid, home, away, h=2.0, a=1.9, game="CSGO"):
    return Event(source=src, event_id=eid, game=game, home=home, away=away,
                 markets=(Market(MARKET_MATCH_ML, market_id=int(eid) * 10,
                                 outcomes=(Outcome("home", home, h),
                                           Outcome("away", away, a))),))


class _Src:
    def __init__(self, evs):
        self.evs = evs

    def fetch(self):
        return self.evs


def _engine(books, **kw):
    return Engine(
        sources={k: _Src(v) for k, v in books.items()},
        strategy={"min_odds": 1.01, "max_odds": 999, "min_profit_pct": 0.1,
                  "min_ev_pct": 0.1},
        poll_sec=30, mode="live",
        books={k: ("pinnacle" if k == "pinnacle" else "doowhite") for k in books},
        **kw,
    )


# ---------------------------------------------------------------- 多软庄归属


def test_each_soft_book_gets_its_own_opportunities():
    """两家软庄 × 同一家锐庄 → 两组机会，各自标着自己的 book。"""
    soft = [_ev("soft", "1", "A", "B", 2.20, 1.70)]
    soft2 = [_ev("soft2", "2", "A", "B", 2.25, 1.68)]
    sharp = [_ev("pinnacle", "3", "A", "B", 2.00, 1.95)]

    snap = _engine({"soft": soft, "soft2": soft2, "pinnacle": sharp}).tick()
    d = snap.to_dict()
    books = {o["book"] for o in d["opportunities"]}
    assert books == {"soft", "soft2"}, books
    # 两家都要有各自的"软庄腿"，且腿上的 book 必须是自己的名字
    for o in d["opportunities"]:
        soft_legs = [l for l in o["legs"] if l["book"] != "pinnacle"]
        assert soft_legs and soft_legs[0]["book"] == o["book"]


def test_opportunity_ids_do_not_collide_between_books():
    """同一个盘口在两家软庄都开时，机会 id 不能撞（否则前端去重会丢一条）。"""
    soft = [_ev("soft", "1", "A", "B")]
    soft2 = [_ev("soft2", "2", "A", "B")]
    sharp = [_ev("pinnacle", "3", "A", "B")]
    d = _engine({"soft": soft, "soft2": soft2, "pinnacle": sharp}).tick().to_dict()
    ids = [o["id"] for o in d["opportunities"]]
    assert len(ids) == len(set(ids)), ids


def test_soft_leg_carries_site_market_id():
    """腿上的 market_id 必须是站点盘口 id，不是机会 id。

    以前面板拿 opp.id 当 market_id 传给下单接口 —— 真实站点会直接拒。
    """
    soft = [_ev("soft", "1", "A", "B", 2.20, 1.70)]
    sharp = [_ev("pinnacle", "3", "A", "B", 2.00, 1.95)]
    d = _engine({"soft": soft, "pinnacle": sharp}).tick().to_dict()
    assert d["opportunities"], "应该有机会"
    o = d["opportunities"][0]
    soft_leg = next(l for l in o["legs"] if l["book"] == "soft")
    assert soft_leg["market_id"] == 10, soft_leg   # _ev 里 market_id = int(eid)*10
    assert o["market_id"] == 10


def test_matched_counts_sum_across_books():
    """配对数是「各家分别和平博配上」的总和，不是单家的。"""
    soft = [_ev("soft", "1", "A", "B")]
    soft2 = [_ev("soft2", "2", "A", "B")]
    sharp = [_ev("pinnacle", "3", "A", "B")]
    snap = _engine({"soft": soft, "soft2": soft2, "pinnacle": sharp}).tick()
    assert snap.matched == 2


def test_one_soft_book_failing_does_not_kill_others():
    """一家软庄抛异常，另一家照常出机会（不能互相带崩）。"""

    class Boom:
        def fetch(self):
            raise RuntimeError("boom")

    soft = [_ev("soft", "1", "A", "B", 2.20, 1.70)]
    sharp = [_ev("pinnacle", "3", "A", "B", 2.00, 1.95)]
    eng = Engine(
        sources={"soft": _Src(soft), "soft2": Boom(), "pinnacle": _Src(sharp)},
        strategy={"min_odds": 1.01, "max_odds": 999, "min_profit_pct": 0.1,
                  "min_ev_pct": 0.1},
        poll_sec=30, mode="live",
        books={"soft": "doowhite", "soft2": "doowhite", "pinnacle": "pinnacle"},
    )
    d = eng.tick().to_dict()
    assert "soft2" in d["book_errors"]
    assert {o["book"] for o in d["opportunities"]} == {"soft"}


def test_comparisons_carry_book_and_market_id():
    soft = [_ev("soft", "1", "A", "B", 2.20, 1.70)]
    sharp = [_ev("pinnacle", "3", "A", "B", 2.00, 1.95)]
    d = _engine({"soft": soft, "pinnacle": sharp}).tick().to_dict()
    assert d["comparisons"]
    c = d["comparisons"][0]
    assert c["book"] == "soft"
    assert c["market_id"] == 10


# ---------------------------------------------------------------- 记录里带真实/模拟


def test_record_marks_real_vs_sandbox(tmp_path):
    """落盘的每条记录都要能区分「真钱」和「沙盒」。"""
    from oddsarb.betting import Account, AccountPool, BetRequest, BettingPool, PoolConfig
    from oddsarb.betting.recorder import Recorder
    from oddsarb.betting.sandbox import make_server
    import threading

    srv = make_server("127.0.0.1", 0)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    base = "http://127.0.0.1:%d" % srv.server_address[1]
    try:
        path = tmp_path / "b.jsonl"
        acc = Account("sb1", token="t", proxy="", api_url=base, sandbox=True,
                      book="soft")
        with BettingPool(AccountPool([acc]), PoolConfig(), recorder=Recorder(path)) as bp:
            r = bp.place(BetRequest("sb1", market_id=1, amount=20))
        assert r.ok
        row = Recorder(path).orders()[0]
        assert row["detail"]["sandbox"] is True
        assert row["detail"]["real"] is False
        assert row["detail"]["book"] == "soft"
    finally:
        srv.shutdown()


def test_live_bet_cap_is_read_from_config(tmp_path, monkeypatch):
    """真实下单上限来自 config，不是写死在代码里。"""
    from fastapi.testclient import TestClient
    from oddsarb.web import app as webapp

    monkeypatch.setattr(webapp, "CRED_FILE", tmp_path / "c.json")
    cfg = {
        "local": {"host": "127.0.0.1", "port": 0, "poll_sec": 30},
        "sources": {"mode": "mock", "books": {}},
        "betting": {"enabled": True, "sandbox_port": 0,
                    "live_enabled": True, "live_max_stake": 7,
                    "live_max_bets_per_day": 3,
                    "accounts": []},
        "strategy": {}, "matching": {"threshold": 0.7}, "team_aliases": {},
    }
    p = tmp_path / "c.yaml"
    p.write_text(json.dumps(cfg), encoding="utf-8")
    with TestClient(webapp.create_app(p)) as c:
        j = c.get("/api/bet/live").json()
        assert j["max_stake"] == 7
        assert j["max_per_day"] == 3
        assert j["config_enabled"] is True
        # 没有真实账号 → 不给开
        r = c.post("/api/bet/live", json={"on": True})
        assert r.status_code == 400
        assert "真实账号" in r.json()["msg"]


# ---------------------------------------------------------------- 实时监控：锁盘/去重

def test_live_rows_do_not_duplicate_across_soft_books():
    """同一场比赛在两家软庄都实时 → 面板只留一行（以前会出现两条一模一样的）。"""
    from oddsarb.engine import _build_live_rows
    from datetime import datetime, timezone, timedelta

    past = datetime.now(timezone.utc) - timedelta(minutes=20)
    a = Event(source="soft", event_id="1", game="VALORANT", home="A", away="B",
              start_time=past, status="live",
              markets=(Market(MARKET_MATCH_ML, outcomes=(
                  Outcome("home", "A", 2.0), Outcome("away", "B", 1.8))),))
    b = Event(source="soft2", event_id="2", game="VALORANT", home="A", away="B",
              start_time=past, status="live",
              markets=(Market(MARKET_MATCH_ML, outcomes=(
                  Outcome("home", "A", 2.0), Outcome("away", "B", 1.8))),))
    rows = _build_live_rows({"soft": [a], "soft2": [b], "pinnacle": []})
    assert len(rows) == 1
    assert rows[0]["books"] == ["soft", "soft2"]


def test_live_rows_show_sharp_odds_when_soft_locked():
    """软庄锁盘（markets 为空）时，也要把平博的盘口摊出来。

    踩过的坑：`match_events` 要求两边都有盘口，锁盘那场根本配不上，
    面板只剩一句「赔率暂停」，用户会以为平博没开盘。
    """
    from oddsarb.engine import _build_live_rows
    from datetime import datetime, timezone, timedelta

    past = datetime.now(timezone.utc) - timedelta(minutes=20)
    locked = Event(source="soft", event_id="1", game="VALORANT",
                   home="ENVY", away="T1", start_time=past, status="live",
                   markets=(), suspended="赔率暂停")
    sharp = Event(source="pinnacle", event_id="9", game="VALORANT",
                  home="ENVY", away="T1", start_time=past, status="live",
                  markets=(Market("map_ml", map_index=1, outcomes=(
                      Outcome("home", "ENVY", 2.31),
                      Outcome("away", "T1", 1.65))),))
    rows = _build_live_rows({"soft": [locked], "pinnacle": [sharp]})
    assert len(rows) == 1
    row = rows[0]
    assert row["paired"] is True, "锁盘也要配上，才能显示对方赔率"
    assert row["markets"], "应该有平博的盘口"
    assert any(m["sharp"] for m in row["markets"])
    assert row["markets"][0]["sharp"][0]["name"] == "ENVY"


def test_live_note_says_map_only():
    """软庄只有整场、平博只有单局 → note 要说明是哪一层对不上。"""
    from oddsarb.engine import _build_live_rows
    from datetime import datetime, timezone, timedelta

    past = datetime.now(timezone.utc) - timedelta(minutes=20)
    soft = Event(source="soft", event_id="1", game="VALORANT", home="A", away="B",
                 start_time=past, status="live",
                 markets=(Market(MARKET_MATCH_ML, outcomes=(
                     Outcome("home", "A", 2.0), Outcome("away", "B", 1.8))),))
    sharp = Event(source="pinnacle", event_id="9", game="VALORANT",
                  home="A", away="B", start_time=past, status="live",
                  markets=(Market("map_ml", map_index=1, outcomes=(
                      Outcome("home", "A", 2.0), Outcome("away", "B", 1.8))),))
    rows = _build_live_rows({"soft": [soft], "pinnacle": [sharp]})
    notes = [m.get("note", "") for m in rows[0]["markets"]]
    assert any("单局" in n for n in notes), notes


def test_live_rows_markets_carry_pick_metadata():
    """实时监控里的软庄赔率要带 book/market_id/key，面板才能点选成下注目标。"""
    from oddsarb.engine import _build_live_rows
    from datetime import datetime, timezone, timedelta

    past = datetime.now(timezone.utc) - timedelta(minutes=20)
    soft = Event(source="soft2", event_id="1", game="VALORANT", home="A", away="B",
                 start_time=past, status="live",
                 markets=(Market(MARKET_MATCH_ML, market_id="m-1", outcomes=(
                     Outcome("home", "A", 2.0), Outcome("away", "B", 1.8))),))
    rows = _build_live_rows({"soft2": [soft], "pinnacle": []})
    assert len(rows) == 1
    m = rows[0]["markets"][0]
    assert m["book"] == "soft2"
    assert m["market_id"] == "m-1"
    assert [o["key"] for o in m["soft"]] == ["home", "away"]
    assert all("name" in o and "odds" in o for o in m["soft"])


# ---------------------------------------------------------------- 出口池

def test_proxy_pool_parse_and_sticky(tmp_path):
    """冒号格式能解析；同一个名字永远分到同一条（sticky）。"""
    from oddsarb.proxypool import ProxyPool, normalize

    f = tmp_path / "pool"
    f.write_text("1.2.3.4:8000:user:pw\nhttp://u2:p2@5.6.7.8:9000\n", encoding="utf-8")
    pool = ProxyPool.from_file(f)
    assert len(pool) == 2
    assert normalize("1.2.3.4:8000:user:pw") == "http://user:pw@1.2.3.4:8000"
    a = pool.for_key("soft")
    assert a == pool.for_key("soft"), "同一个名字必须稳定"
    assert a in pool.proxies


def test_proxy_pool_masks_password(tmp_path):
    """面板/日志里不能出现明文密码。"""
    from oddsarb.proxypool import ProxyPool, mask

    m = mask("http://user:supersecret@1.2.3.4:8000")
    assert "supersecret" not in m
    assert "1.2.3.4:8000" in m
    f = tmp_path / "pool"
    f.write_text("1.2.3.4:8000:user:supersecret\n", encoding="utf-8")
    summary = ProxyPool.from_file(f).summary()
    assert "supersecret" not in json.dumps(summary)
    assert "***" in json.dumps(summary)


def test_proxy_pool_empty_means_direct():
    """池子空/未启用 → 直连（空串），不能抛异常。"""
    from oddsarb.proxypool import ProxyPool

    assert ProxyPool([]).for_key("soft") == ""
    assert ProxyPool(["http://x:y@1.1.1.1:1"], enabled=False).for_key("a") == ""


def test_pool_applies_to_sources_when_enabled(tmp_path):
    """`use_pool: true` 的书才从 IP 池分；其余走抓取侧代理。

    2026-12-12 语义变化：抓取（僵尸号只读）统一走 clash，
    IP 池只给下注侧。所以池子不再是"启用就覆盖全部"。
    """
    from oddsarb.sources import build_sources

    f = tmp_path / "pool"
    f.write_text("1.2.3.4:8000:u:p\n5.6.7.8:8000:u:p\n", encoding="utf-8")
    cfg = {
        "sources": {
            "mode": "live",
            "fetch_proxy": {"enabled": True, "value": "http://127.0.0.1:7890"},
            "proxy_pool": {"enabled": True, "file": str(f)},
            "books": {
                "soft": {"type": "doowhite", "api_v4_url": "https://a.example",
                         "use_pool": True},
                "pinnacle": {"type": "pinnacle", "base_url": "https://b.example"},
            },
        },
    }
    srcs = build_sources(cfg)
    assert srcs["soft"].proxy.startswith("http://u:p@"), "use_pool 的走池子"
    assert srcs["pinnacle"].proxy == "http://127.0.0.1:7890", "其余走 clash"


def test_pool_off_keeps_manual_proxy(tmp_path):
    """池子没开 → 手写 proxy 原样保留。"""
    from oddsarb.sources import build_sources

    cfg = {
        "sources": {
            "mode": "live",
            "proxy_pool": {"enabled": False, "file": str(tmp_path / "none")},
            "books": {
                "pinnacle": {"type": "pinnacle",
                             "base_url": "https://b.example",
                             "proxy": "http://127.0.0.1:7890"},
            },
        },
    }
    assert build_sources(cfg)["pinnacle"].proxy == "http://127.0.0.1:7890"


def test_real_accounts_get_pool_ip_but_sandbox_does_not(tmp_path, monkeypatch):
    """真实账号从池子分 IP；沙盒账号必须保持 127.0.0.x 假代理。"""
    from oddsarb.betting import load_accounts

    f = tmp_path / "pool"
    f.write_text("1.2.3.4:8000:u:p\n5.6.7.8:8000:u:p\n", encoding="utf-8")
    cfg = {
        "sources": {"proxy_pool": {"enabled": True, "file": str(f),
                                   "assign_accounts": True}},
        "betting": {"accounts": [
            {"name": "sb1", "sandbox": True, "proxy": "http://127.0.0.2:19001"},
            {"name": "real1", "sandbox": False, "book": "soft"},
            {"name": "real2", "sandbox": False, "book": "soft2"},
            {"name": "manual", "sandbox": False, "proxy": "http://9.9.9.9:1"},
        ]},
    }
    pool = load_accounts(cfg)
    assert pool.get("sb1").proxy == "http://127.0.0.2:19001", "沙盒不能被改"
    assert pool.get("real1").proxy.startswith("http://u:p@")
    assert pool.get("real2").proxy.startswith("http://u:p@")
    # 手写的不覆盖
    assert pool.get("manual").proxy == "http://9.9.9.9:1"
    # 两个真实账号都分到了（池子 2 条，正好各一条）
    assert pool.get("real1").proxy != pool.get("real2").proxy


def test_pool_assign_avoids_manual_exits(tmp_path):
    """自动分配避开手写 proxy 已占用的出口（按 host:port 比，不重复撞车）。"""
    from oddsarb.proxypool import ProxyPool

    pool = ProxyPool([
        "http://u1:p1@1.2.3.4:8000",
        "http://u2:p2@5.6.7.8:8000",
        "http://u3:p3@9.9.9.9:8000",
    ])
    got = pool.assign(["real1", "real2"],
                      exclude=["http://someone:xx@1.2.3.4:8000"])
    assert got["real1"].endswith("@5.6.7.8:8000")
    assert got["real2"].endswith("@9.9.9.9:8000")
    # 池子只剩被排除的一条时退回到整池，不能分空
    only = ProxyPool(["http://u1:p1@1.2.3.4:8000"])
    assert only.assign(["real1"], exclude=["http://u:p@1.2.3.4:8000"])[
        "real1"].endswith("@1.2.3.4:8000")


def test_real_account_does_not_share_manual_proxy_ip(tmp_path):
    """手写 proxy 的真实账号先占位，留空的真实账号分到另一条出口。"""
    from oddsarb.betting import load_accounts

    f = tmp_path / "pool"
    f.write_text("1.2.3.4:8000:u:p\n5.6.7.8:8000:u:p\n", encoding="utf-8")
    cfg = {
        "sources": {"proxy_pool": {"enabled": True, "file": str(f),
                                   "assign_accounts": True}},
        "betting": {"accounts": [
            {"name": "manual", "sandbox": False, "enabled": True,
             "proxy": "http://u:p@1.2.3.4:8000"},
            {"name": "auto1", "sandbox": False, "enabled": True},
            {"name": "auto2", "sandbox": False, "enabled": True},
        ]},
    }
    pool = load_accounts(cfg)
    manual = pool.get("manual").proxy
    assert "1.2.3.4:8000" in manual
    # 两个自动账号都不能撞手写出口；池子不够时才会复用
    for name in ("auto1", "auto2"):
        assert "5.6.7.8:8000" in pool.get(name).proxy, name


def test_account_ip_binding_is_sticky_across_restart_and_pool_reorder(tmp_path):
    """账号→出口长期绑定：重启、调换池子顺序、新增账号都不让老账号换 IP。"""
    from oddsarb.betting import load_accounts
    from oddsarb.proxypool import bindings_path_for, load_bindings

    f = tmp_path / "pool"
    f.write_text("1.2.3.4:8000:u:p\n5.6.7.8:8000:u:p\n9.9.9.9:8000:u:p\n",
                 encoding="utf-8")
    cfg = {
        "sources": {"proxy_pool": {"enabled": True, "file": str(f),
                                   "assign_accounts": True}},
        "betting": {"accounts": [
            {"name": "zeta", "sandbox": False, "enabled": True},
            {"name": "alpha", "sandbox": False, "enabled": True},
        ]},
    }
    p1 = load_accounts(cfg)
    alpha1, zeta1 = p1.get("alpha").proxy, p1.get("zeta").proxy
    assert "1.2.3.4:8000" in alpha1
    assert "5.6.7.8:8000" in zeta1

    # 改池子顺序 + 新增一个按名字排最前的账号（重启等价于重新 load_accounts）
    f.write_text("9.9.9.9:8000:u:p\n5.6.7.8:8000:u:p\n1.2.3.4:8000:u:p\n",
                 encoding="utf-8")
    cfg["betting"]["accounts"] = [
        {"name": "aaa", "sandbox": False, "enabled": True},
        {"name": "zeta", "sandbox": False, "enabled": True},
        {"name": "alpha", "sandbox": False, "enabled": True},
    ]
    p2 = load_accounts(cfg)
    assert p2.get("alpha").proxy == alpha1, "老账号必须继续用原来绑定的 IP"
    assert p2.get("zeta").proxy == zeta1, "老账号必须继续用原来绑定的 IP"
    assert "9.9.9.9:8000" in p2.get("aaa").proxy, "新账号拿池里没被占用的出口"

    bind_path = bindings_path_for(f)
    bind = load_bindings(bind_path)
    assert bind["alpha"] == "1.2.3.4:8000"
    assert bind["zeta"] == "5.6.7.8:8000"
    assert bind["aaa"] == "9.9.9.9:8000"
    raw = bind_path.read_text(encoding="utf-8")
    assert "u:p" not in raw and "u@p" not in raw, "绑定表不能存密码"


def test_account_ip_rebinds_only_when_bound_ip_removed(tmp_path):
    """从池里删掉某个绑定的 IP 时，只有该账号换到池内剩下没被占用的有效 IP。"""
    from oddsarb.betting import load_accounts
    from oddsarb.proxypool import bindings_path_for, load_bindings

    f = tmp_path / "pool"
    f.write_text("1.2.3.4:8000:u:p\n5.6.7.8:8000:u:p\n9.9.9.9:8000:u:p\n",
                 encoding="utf-8")
    cfg = {
        "sources": {"proxy_pool": {"enabled": True, "file": str(f),
                                   "assign_accounts": True}},
        "betting": {"accounts": [
            {"name": "alpha", "sandbox": False, "enabled": True},
            {"name": "zeta", "sandbox": False, "enabled": True},
        ]},
    }
    p1 = load_accounts(cfg)
    assert "1.2.3.4:8000" in p1.get("alpha").proxy
    assert "5.6.7.8:8000" in p1.get("zeta").proxy

    f.write_text("5.6.7.8:8000:u:p\n9.9.9.9:8000:u:p\n", encoding="utf-8")
    p2 = load_accounts(cfg)
    assert "5.6.7.8:8000" in p2.get("zeta").proxy, "没被删的绑定不动"
    assert "9.9.9.9:8000" in p2.get("alpha").proxy, "失效出口改绑池内空余有效出口"
    bind = load_bindings(bindings_path_for(f))
    assert bind == {"alpha": "9.9.9.9:8000", "zeta": "5.6.7.8:8000"}


def test_disabled_account_does_not_consume_pool_slot(tmp_path):
    """停用的真实账号不占池子名额：启用的账号要拿到第一条（可用）代理。"""
    from oddsarb.betting import load_accounts

    f = tmp_path / "pool"
    f.write_text("1.2.3.4:8000:u:p\n5.6.7.8:8000:u:p\n", encoding="utf-8")
    cfg = {
        "sources": {"proxy_pool": {"enabled": True, "file": str(f),
                                   "assign_accounts": True}},
        "betting": {"accounts": [
            # 名字排在最前但已停用 —— 以前会把 pool[0] 占掉，把启用号挤到 pool[1]
            {"name": "aa-disabled", "sandbox": False, "enabled": False},
            {"name": "zz-real", "sandbox": False, "enabled": True},
        ]},
    }
    pool = load_accounts(cfg)
    assert pool.get("aa-disabled").proxy == ""
    assert pool.get("zz-real").proxy == "http://u:p@1.2.3.4:8000"


# ---------------------------------------------------------------- 抓取侧 / 下注侧分离

def test_fetch_proxy_applies_to_sources(tmp_path):
    """抓取侧走 clash：所有行情源统一一条出口，不是一源一 IP。"""
    from oddsarb.sources import build_sources

    f = tmp_path / "pool"
    f.write_text("1.2.3.4:8000:u:p\n5.6.7.8:8000:u:p\n", encoding="utf-8")
    cfg = {
        "sources": {
            "mode": "live",
            "fetch_proxy": {"enabled": True, "value": "http://127.0.0.1:7890"},
            "proxy_pool": {"enabled": True, "file": str(f)},
            "books": {
                "soft": {"type": "doowhite", "api_v4_url": "https://a.example"},
                "soft2": {"type": "doowhite", "api_v4_url": "https://b.example"},
                "pinnacle": {"type": "pinnacle", "base_url": "https://c.example"},
            },
        },
    }
    srcs = build_sources(cfg)
    for name in ("soft", "soft2", "pinnacle"):
        assert srcs[name].proxy == "http://127.0.0.1:7890", name


def test_fetch_proxy_disabled_falls_back_to_pool_or_direct(tmp_path):
    """fetch_proxy 关掉 + 池子开着 → 源回到「按名字分池子 IP」。"""
    from oddsarb.sources import build_sources

    f = tmp_path / "pool"
    f.write_text("1.2.3.4:8000:u:p\n5.6.7.8:8000:u:p\n", encoding="utf-8")
    cfg = {
        "sources": {
            "mode": "live",
            "fetch_proxy": {"enabled": False, "value": "http://127.0.0.1:7890"},
            "proxy_pool": {"enabled": True, "file": str(f)},
            "books": {
                "soft": {"type": "doowhite", "api_v4_url": "https://a.example",
                         "use_pool": True},
                "pinnacle": {"type": "pinnacle", "base_url": "https://c.example"},
            },
        },
    }
    srcs = build_sources(cfg)
    assert srcs["soft"].proxy.startswith("http://u:p@"), "use_pool 的源走池子"
    assert srcs["pinnacle"].proxy == "", "其余直连"


def test_manual_proxy_wins_over_fetch_proxy(tmp_path):
    """源上手写了 proxy → 抓取侧代理不覆盖它。"""
    from oddsarb.sources import build_sources

    cfg = {
        "sources": {
            "mode": "live",
            "fetch_proxy": {"enabled": True, "value": "http://127.0.0.1:7890"},
            "books": {"pinnacle": {"type": "pinnacle", "base_url": "https://c.example",
                                   "proxy": "http://9.9.9.9:1"}},
        },
    }
    assert build_sources(cfg)["pinnacle"].proxy == "http://9.9.9.9:1"


def test_direct_book_bypasses_fetch_proxy(tmp_path):
    """direct: true 的书强制直连，即使 fetch_proxy 开着也不走代理。"""
    from oddsarb.sources import build_sources

    cfg = {
        "sources": {
            "mode": "live",
            "fetch_proxy": {"enabled": True, "value": "http://127.0.0.1:7890"},
            "books": {
                "soft": {"type": "doowhite", "api_v4_url": "https://a.example",
                         "direct": True},
                "soft2": {"type": "doowhite", "api_v4_url": "https://b.example",
                          "proxy": "direct"},
                "pinnacle": {"type": "pinnacle", "base_url": "https://c.example"},
            },
        },
    }
    srcs = build_sources(cfg)
    assert srcs["soft"].proxy == "" and srcs["soft"].proxy_from == "direct"
    assert srcs["soft2"].proxy == "" and srcs["soft2"].proxy_from == "direct"
    assert srcs["pinnacle"].proxy == "http://127.0.0.1:7890"


def test_real_accounts_still_use_pool_not_clash(tmp_path):
    """下注侧（真实账号）仍然从 IP 池分，不受 fetch_proxy 影响。"""
    from oddsarb.betting import load_accounts

    f = tmp_path / "pool"
    f.write_text("1.2.3.4:8000:u:p\n5.6.7.8:8000:u:p\n", encoding="utf-8")
    cfg = {
        "sources": {
            "fetch_proxy": {"enabled": True, "value": "http://127.0.0.1:7890"},
            "proxy_pool": {"enabled": True, "file": str(f), "assign_accounts": True},
        },
        "betting": {"accounts": [
            {"name": "real1", "sandbox": False},
            {"name": "sb1", "sandbox": True, "proxy": "http://127.0.0.2:19001"},
        ]},
    }
    pool = load_accounts(cfg)
    assert "185." not in pool.get("real1").proxy and "7890" not in pool.get("real1").proxy
    assert pool.get("real1").proxy.startswith("http://u:p@"), "真实账号走 IP 池"
    assert pool.get("sb1").proxy == "http://127.0.0.2:19001", "沙盒不动"


# ---------------------------------------------------------------- 真实下注契约

def test_decimal_to_malay_matches_recorded_sample():
    """欧赔 → 马来盘：对照浏览器录到的真实样本（odds=-0.26 ↔ member.odds=4.84）。"""
    from oddsarb.betting.pool import decimal_to_malay

    assert round(decimal_to_malay(4.84), 2) == -0.26
    assert decimal_to_malay(1.80) == 0.80
    assert decimal_to_malay(2.00) == 1.00
    assert decimal_to_malay(1.50) == 0.50
    assert decimal_to_malay(1.0) == 0.0      # 非法赔率不炸
    # 站点要求 odds 最多 3 位小数；以前 2.38 → -0.7246 被 400 拒
    for dec in (2.38, 1.29, 3.33, 4.84, 2.01):
        malay = decimal_to_malay(dec)
        assert len(f"{malay:.10f}".rstrip("0").split(".")[-1]) <= 3, (dec, malay)
