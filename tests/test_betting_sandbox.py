"""多账号沙盒：账号池、sticky 出口、线程池下单、本地假代理。

全部纯本地，不联网。
"""

from __future__ import annotations

import sys
import threading
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "src"))

from oddsarb.betting import (
    Account,
    AccountPool,
    AccountPoolError,
    BetRequest,
    BettingPool,
    PoolConfig,
    SandboxViolation,
    load_accounts,
    price_bet,
)
from oddsarb.betting.pool import _assert_local
from oddsarb.betting.proxyfan import can_bind, loopback_ips, make_proxy, start_threads
from oddsarb.betting.sandbox import make_server

# ---------------------------------------------------------------- 护栏


def test_refuses_non_loopback_target():
    with pytest.raises(SandboxViolation):
        _assert_local("https://api.tf-api-76hi.com/api/game-client/v8/single-bet/")
    with pytest.raises(SandboxViolation):
        _assert_local("http://192.168.1.10:8080")


def test_refuses_dns_lookalike():
    """不做 DNS 解析，所以 127.0.0.1.evil.com 会被拒（它根本不是 IP）。"""
    with pytest.raises(SandboxViolation):
        _assert_local("http://127.0.0.1.evil.com:80")


def test_allows_loopback_range():
    for url in ("http://127.0.0.1:18080", "http://127.0.0.2:9000",
                "http://localhost:18080", "http://[::1]:18080"):
        _assert_local(url)


def test_pool_rejects_remote_api_url():
    pool = AccountPool([Account("a1", api_url="https://api.example.com", proxy="")])
    bp = BettingPool(pool)
    with pytest.raises(SandboxViolation):
        bp.place(BetRequest("a1", market_id=1))


# ---------------------------------------------------------------- 账号池


def test_duplicate_account_name_rejected():
    with pytest.raises(AccountPoolError):
        AccountPool([Account("a1"), Account("a1")])


def test_shared_proxy_rejected_by_default():
    with pytest.raises(AccountPoolError) as ei:
        AccountPool([
            Account("a1", proxy="http://127.0.0.2:1"),
            Account("a2", proxy="http://127.0.0.2:1"),
        ])
    assert "一账号一出口" in str(ei.value)


def test_shared_proxy_allowed_when_explicit():
    p = AccountPool([
        Account("a1", proxy="http://127.0.0.2:1"),
        Account("a2", proxy="http://127.0.0.2:1"),
    ], allow_shared_proxy=True)
    assert len(p) == 2


def test_enabled_filter_and_lookup():
    p = AccountPool([Account("a1"), Account("a2", enabled=False)])
    assert [a.name for a in p.enabled()] == ["a1"]
    assert p.get("a2").enabled is False
    with pytest.raises(AccountPoolError):
        p.get("nope")


def test_sticky_violations_detects_drift():
    p = AccountPool([Account("a1", proxy="http://127.0.0.2:1")])
    p.record("a1", ok=True, proxy_seen="127.0.0.2:1", thread="t")
    assert p.sticky_violations() == {}
    p.record("a1", ok=True, proxy_seen="127.0.0.3:1", thread="t")
    assert "a1" in p.sticky_violations()


# ---------------------------------------------------------------- 成本算术


def test_price_bet_math():
    c = price_bet(2.0, 50, 3)
    assert c.total_stake == 150.0
    assert c.return_if_win == 300.0
    assert c.profit_if_win == 150.0


def test_price_bet_rejects_bad_input():
    with pytest.raises(ValueError):
        price_bet(1.0, 50, 1)
    with pytest.raises(ValueError):
        price_bet(2.0, -1, 1)


# ---------------------------------------------------------------- 端到端（本地）


@pytest.fixture()
def live_sandbox():
    """起一个沙盒 + N 个假代理，跑完自动收摊。"""
    n = 3
    ips = [ip for ip in loopback_ips(n) if can_bind(ip)]
    if len(ips) < n:
        pytest.skip("本机可用回环 IP 不足（127.0.0.2… 不可绑）")

    # STATE 是模块级全局：每个 fixture 都要清，否则证据跨测试累积
    from oddsarb.betting.sandbox import STATE
    with STATE.lock:
        STATE.requests.clear()

    srv = make_server("127.0.0.1", 0)     # 端口 0 = 让系统分配，避免测试间抢端口
    threading.Thread(target=srv.serve_forever, name="sandbox-t", daemon=True).start()
    base = "http://127.0.0.1:%d" % srv.server_address[1]

    proxies = []
    for ip in ips:
        ps, url = make_proxy(ip, port=0)
        proxies.append((ps, url))
    start_threads([p for p, _ in proxies])

    try:
        yield {
            "base": base,
            "proxies": [u for _, u in proxies],
            "ips": ips,
        }
    finally:
        srv.shutdown()
        for ps, _ in proxies:
            ps.shutdown()


def _accounts(sb):
    return [
        Account(name="acc%d" % (i + 1), token="tok-%d" % (i + 1),
                proxy=sb["proxies"][i], api_url=sb["base"])
        for i in range(len(sb["proxies"]))
    ]


def _evidence(base):
    import httpx
    return httpx.get(base + "/evidence", trust_env=False, timeout=10).json()["requests"]


def test_each_account_uses_its_own_hop(live_sandbox):
    sb = live_sandbox
    accounts = _accounts(sb)
    pool = AccountPool(accounts)

    with BettingPool(pool, PoolConfig(max_workers=3)) as bp:
        results = bp._run_account_parallel(accounts, market_id=777, odds=2.1, amount=30)

    assert all(r.ok for r in results), [r.msg for r in results]
    ev = _evidence(sb["base"])
    assert len(ev) == len(accounts)

    hops = {row["token_tail"]: row["hop"] for row in ev}
    expected = {a.token[-6:]: sb["ips"][i] for i, a in enumerate(accounts)}
    assert hops == expected


def test_same_account_stays_on_same_hop(live_sandbox):
    """同一个账号下多注，出口必须始终不变（sticky）。"""
    sb = live_sandbox
    accounts = _accounts(sb)
    pool = AccountPool(accounts)

    with BettingPool(pool, PoolConfig(max_workers=3)) as bp:
        for _ in range(3):
            bp._run_account_parallel(accounts, market_id=777)

    ev = _evidence(sb["base"])
    per_token: dict[str, set[str]] = {}
    for row in ev:
        per_token.setdefault(row["token_tail"], set()).add(row["hop"])
    assert all(len(v) == 1 for v in per_token.values()), per_token
    assert pool.sticky_violations() == {}


def test_requests_are_spread_across_worker_threads(live_sandbox):
    sb = live_sandbox
    accounts = _accounts(sb)
    pool = AccountPool(accounts)
    with BettingPool(pool, PoolConfig(max_workers=3)) as bp:
        bp._run_account_parallel(accounts, market_id=1)

    threads = {row["thread"] for row in _evidence(sb["base"])}
    assert len(threads) > 1
    assert all(t.startswith("bet") for t in threads), threads


def test_disabled_account_not_bet(live_sandbox):
    sb = live_sandbox
    # Account 是 frozen 的：要禁用就换一个实例，别改字段
    accounts = [
        a if i else Account(a.name, a.token, a.proxy, a.api_url, enabled=False)
        for i, a in enumerate(_accounts(sb))
    ]
    pool = AccountPool(accounts)

    with BettingPool(pool) as bp:
        res = bp._run_account_parallel(accounts, market_id=1)
    assert len(res) == len(accounts) - 1
    assert len(_evidence(sb["base"])) == len(accounts) - 1


def test_client_reused_per_account(live_sandbox):
    """每个账号一个 httpx.Client，且跨调用复用。"""
    sb = live_sandbox
    accounts = _accounts(sb)
    with BettingPool(AccountPool(accounts), PoolConfig(max_workers=2)) as bp:
        bp._run_account_parallel(accounts, market_id=1)
        ids_first = {n: id(c) for n, c in bp._clients.items()}
        bp._run_account_parallel(accounts, market_id=2)
        ids_second = {n: id(c) for n, c in bp._clients.items()}
    assert ids_first == ids_second
    assert len(ids_first) == len(accounts)


def test_bet_payload_reaches_sandbox(live_sandbox):
    sb = live_sandbox
    acc = _accounts(sb)[0]
    import httpx
    httpx.post(sb["base"] + "/reset", trust_env=False, timeout=5)
    with BettingPool(AccountPool([acc])) as bp:
        r = bp.place(BetRequest(acc.name, market_id=4242, odds=1.95, amount=88))
    assert r.ok and r.status == 200

    row = _evidence(sb["base"])[0]
    assert row["market_id"] == 4242
    assert row["amount"] == 88
    assert row["path"].endswith("/single-bet/")


# ---------------------------------------------------------------- 配置装配


def test_load_accounts_from_config():
    pool = load_accounts({"betting": {"accounts": [
        {"name": "a1", "proxy": "http://127.0.0.2:9001"},
        {"name": "a2", "proxy": "http://127.0.0.3:9002", "enabled": False},
    ]}})
    assert len(pool) == 2
    assert pool.get("a1").api_url == "http://127.0.0.1:18080"
    assert pool.get("a2").enabled is False


def test_load_accounts_empty_is_ok():
    assert len(load_accounts({})) == 0
    assert len(load_accounts(None)) == 0


def test_load_accounts_reads_token_from_env(monkeypatch):
    monkeypatch.setenv("ODDSARB_ACC1_TOKEN", "from-env")
    pool = load_accounts({"betting": {"accounts": [{"name": "acc1", "proxy": "http://127.0.0.2:1"}]}})
    assert pool.get("acc1").token == "from-env"


def test_load_accounts_rejects_shared_proxy():
    with pytest.raises(AccountPoolError):
        load_accounts({"betting": {"accounts": [
            {"name": "a1", "proxy": "http://127.0.0.2:1"},
            {"name": "a2", "proxy": "http://127.0.0.2:1"},
        ]}})


# ---------------------------------------------------------------- 错误形态解析


def test_parse_success_with_top_level_id():
    from oddsarb.betting.errors import parse_site_response
    r = parse_site_response(200, {"id": 42})
    assert r.ok and r.bet_id == 42


def test_parse_success_with_nested_value():
    from oddsarb.betting.errors import parse_site_response
    r = parse_site_response(201, {"code": 0, "value": {"bet_id": 7}})
    assert r.ok and r.bet_id == 7


def test_parse_string_errors():
    from oddsarb.betting.errors import parse_site_response
    r = parse_site_response(400, {"errors": "Market is closed"})
    assert not r.ok
    assert r.msg == "Market is closed"
    assert r.field_errors == {}


def test_parse_field_errors():
    from oddsarb.betting.errors import parse_site_response
    r = parse_site_response(400, {"errors": {"amount": ["below minimum"]}})
    assert not r.ok
    assert r.field_errors == {"amount": ["below minimum"]}
    assert "amount" in r.msg


@pytest.mark.parametrize("key", ["message", "detail", "error", "errors"])
def test_parse_accepts_all_message_keys(key):
    from oddsarb.betting.errors import parse_site_response
    r = parse_site_response(400, {key: "boom"})
    assert r.msg == "boom"


def test_parse_non_json_html():
    from oddsarb.betting.errors import parse_site_response
    html = "<html><head><title>502 Bad Gateway</title></head></html>"
    r = parse_site_response(502, None, html)
    assert not r.ok and r.is_json is False
    assert "502 Bad Gateway" in r.msg


def test_parse_empty_body_falls_back_to_status():
    from oddsarb.betting.errors import parse_site_response
    r = parse_site_response(500, None, "")
    assert not r.ok
    assert "500" in r.msg


def test_failure_reason_matches_reference_format():
    from oddsarb.betting.errors import failure_reason, parse_site_response
    r = parse_site_response(400, {"errors": "Market is closed"})
    assert failure_reason(r) == "站点拒绝(HTTP 400): Market is closed"


# ---------------------------------------------------------------- 场景回放


@pytest.mark.parametrize("name", list(__import__("oddsarb.betting.sandbox",
                                                 fromlist=["SCENARIOS"]).SCENARIOS))
def test_every_scenario_is_parseable(live_sandbox, name):
    """每个错误场景都能被解析出非空 msg，且成功场景确实 ok。"""
    from oddsarb.betting import BetRequest
    from oddsarb.betting.sandbox import set_scenario

    sb = live_sandbox
    acc = Account("rp", token="t", proxy=sb["proxies"][0], api_url=sb["base"])
    set_scenario(name)
    try:
        with BettingPool(AccountPool([acc])) as bp:
            r = bp.place(BetRequest("rp", market_id=1, odds=2.0, amount=50))
    finally:
        set_scenario("ok")

    assert r.parsed is not None
    assert r.ok == (name == "ok")
    assert r.explain()


# ---------------------------------------------------------------- 账面算术


def test_accounting_win_only():
    from oddsarb.betting.pool import _accounting
    a = _accounting(BetRequest("a", 1, odds=2.16, amount=50))
    assert a["win_return"] == pytest.approx(108.0)
    assert a["win_profit"] == pytest.approx(58.0)
    assert a["ev"] == 0.0            # 没给 true_prob 就不算
    assert a["hedge_stake"] == 0.0


def test_accounting_expected_value():
    from oddsarb.betting.pool import _accounting
    a = _accounting(BetRequest("a", 1, odds=2.16, amount=50, true_prob=0.471))
    assert a["ev_pct"] == pytest.approx(1.736, abs=1e-3)
    assert a["ev"] == pytest.approx(0.868, abs=1e-3)


def test_accounting_hedge_lock():
    """对冲后两边回报相等，锁利 = 回报 - 总投入。"""
    from oddsarb.betting.pool import _accounting
    a = _accounting(BetRequest("a", 1, odds=2.16, amount=50, hedge_odds=1.83))
    assert a["hedge_stake"] == pytest.approx(59.02, abs=0.02)
    # 50*2.16 = 108，总投入 109.02 → 亏 1.02
    assert a["hedge_profit"] == pytest.approx(-1.02, abs=0.03)
    assert a["hedge_margin_pct"] < 0


def test_accounting_hedge_profitable_case():
    """真套利：1/2.20 + 1/2.10 = 0.9307 < 1 → 锁利 6.93%。"""
    from oddsarb.betting.pool import _accounting
    a = _accounting(BetRequest("a", 1, odds=2.20, amount=100, hedge_odds=2.10))
    assert a["hedge_margin_pct"] == pytest.approx(6.93, abs=0.05)
    # 对冲注额 = 100*2.20/2.10 = 104.76；回报 220 - 总投入 204.76 = 15.24
    assert a["hedge_stake"] == pytest.approx(104.76, abs=0.02)
    assert a["hedge_profit"] == pytest.approx(15.24, abs=0.03)
    assert a["hedge_profit"] > 0


def test_accounting_zero_amount():
    from oddsarb.betting.pool import _accounting
    a = _accounting(BetRequest("a", 1, odds=2.0, amount=0))
    assert a["win_profit"] == 0.0 and a["hedge_stake"] == 0.0


def test_assert_local_blocks_real_proxy():
    """真实代理地址必须被拦 —— 这是沙盒的边界，不是配置能改的。"""
    with pytest.raises(SandboxViolation):
        _assert_local("http://203.0.113.10:8080")
    with pytest.raises(SandboxViolation):
        _assert_local("https://api.tf-api-76hi.com")


def test_assert_local_allows_local_clash():
    """本机 Clash 这种回环代理是允许的（它自己再出网，不归我们管）。"""
    _assert_local("http://127.0.0.1:7890")


# ---------------------------------------------------------------- 账号凭据 / 余额


def test_account_password_never_leaks():
    a = Account("acc1", token="t", username="user1", password="secret123",
                login_url="https://site.example/")
    d = a.to_dict()
    assert "password" not in d
    assert d["has_password"] is True
    assert d["username"] == "user1"
    assert d["has_token"] is True
    assert d["login_url"] == "https://site.example/"


def test_load_accounts_reads_username_password(tmp_path):
    pool = load_accounts({"betting": {"accounts": [
        {"name": "a1", "proxy": "http://127.0.0.2:1",
         "username": "u1", "password": "p1"},
    ]}})
    acc = pool.get("a1")
    assert acc.username == "u1" and acc.password == "p1"


def test_sandbox_wallet_differs_per_token(live_sandbox):
    """不同 token 查到不同余额 —— 证明真的按账号在查。"""
    import httpx
    base = live_sandbox["base"]
    out = {}
    for tok in ("tok-x", "tok-y"):
        r = httpx.get(base + "/api/game-client/v8/wallet/",
                      headers={"Authorization": "Token " + tok},
                      trust_env=False, timeout=5)
        out[tok] = r.json()["balance"]
    assert out["tok-x"] != out["tok-y"]


def test_sandbox_wallet_requires_token(live_sandbox):
    import httpx
    r = httpx.get(live_sandbox["base"] + "/api/game-client/v8/wallet/",
                  trust_env=False, timeout=5)
    assert r.status_code == 401


# ---------------------------------------------------------------- 抓 token（净取逻辑）


def test_harvest_extract_prefers_game_client():
    from oddsarb.betting.harvest import extract, extract_public_token
    tok_b = "0002" + "cd" * 80
    tok_a = "0002" + "ab" * 60
    text = ('"headers":["Authorization: Token %s"],"url":"https://api.x.com/api/v8/events/"'
            '"headers":["public-token: pt-abc12345","Authorization: Token %s"],'
            '"url":"https://api.x.com/api/game-client/v8/bet/"' % (tok_b, tok_a))
    token, host = extract(text)
    assert token == tok_a
    assert "api.x.com" in host
    assert extract_public_token(text) == "pt-abc12345"


def test_harvest_extract_empty():
    from oddsarb.betting.harvest import extract
    assert extract("nothing") == ("", "")


def test_harvest_session_starts_idle():
    from oddsarb.betting.harvest import HarvestSession
    st = HarvestSession().state()
    assert st["running"] is False
    assert st["has_token"] is False


def test_harvest_take_token_clears():
    from oddsarb.betting.harvest import HarvestSession
    s = HarvestSession()
    s._token = "abc"
    assert s.take_token()[0] == "abc"
    assert s.take_token()[0] == ""


def test_harvest_reports_missing_browser_in_status(monkeypatch):
    """没有浏览器时，状态里要明确说"没找到浏览器"，不能假装在跑。"""
    import time as _t
    from oddsarb.betting import harvest
    monkeypatch.setattr(harvest, "find_browser", lambda *a: None)
    # 强制走 netlog 分支（playwright 不可用时的回退）
    monkeypatch.setattr(harvest.HarvestSession, "_run_playwright",
                        lambda self, *a, **k: False)
    s = harvest.HarvestSession()
    r = s.start(timeout=2)
    assert r["ok"] is True              # 任务已启动
    for _ in range(40):
        _t.sleep(0.1)
        if not s.state()["running"]:
            break
    st = s.state()
    assert st["running"] is False
    assert "没找到浏览器" in st["status"] or "没找到" in st["status"]


# ---------------------------------------------------------------- 录制 / 分析


def test_recorder_masks_secrets(tmp_path):
    from oddsarb.betting.recorder import BetRecord, Recorder
    r = Recorder(tmp_path / "b.jsonl")
    rec = BetRecord(
        account="acc1",
        request_headers={"Authorization": "Token 0002" + "ab" * 100,
                         "Accept": "application/json"},
        response_headers={"Set-Cookie": "sess=abcdef123456"},
        status=200, response_body={"id": 1},
    )
    r.write(rec)
    line = (tmp_path / "b.jsonl").read_text(encoding="utf-8")
    assert "abababab" not in line, "token 必须打码"
    assert "abcdef123456" not in line, "cookie 必须打码"
    assert "application/json" in line, "普通头保留"
    assert r.count == 1


def test_recorder_disabled_is_noop(tmp_path):
    from oddsarb.betting.recorder import BetRecord, Recorder
    r = Recorder(tmp_path / "x.jsonl", enabled=False)
    r.write(BetRecord(status=200))
    assert not (tmp_path / "x.jsonl").exists()
    assert r.count == 0


def test_recorder_tail(tmp_path):
    from oddsarb.betting.recorder import BetRecord, Recorder
    r = Recorder(tmp_path / "t.jsonl")
    for i in range(5):
        r.write(BetRecord(account="a%d" % i, status=200))
    tail = r.tail(3)
    assert len(tail) == 3
    assert tail[-1]["account"] == "a4"


def test_recorder_survives_bad_json_line(tmp_path):
    from oddsarb.betting.recorder import Recorder
    p = tmp_path / "bad.jsonl"
    p.write_text('{"a":1}\nnot json\n{"b":2}\n', encoding="utf-8")
    assert len(Recorder(p).tail(10)) == 2


# ---------------------------------------------------------------- HAR 解析


def test_analyze_har_extracts_bets(tmp_path):
    import json as _json
    import sys as _sys
    _sys.path.insert(0, str(ROOT / "tools"))
    import analyze_bets

    har = {"log": {"entries": [
        {"startedDateTime": "2026-12-08T14:00:01.000Z", "time": 820,
         "request": {"method": "POST",
                     "url": "https://api.x.com/api/game-client/v8/single-bet/",
                     "headers": [], "postData": {"text": '{"amount":50}'}},
         "response": {"status": 200, "content": {"text": '{"id":1}'}}},
        # 不关心的端点
        {"startedDateTime": "2026-12-08T14:00:02.000Z", "time": 10,
         "request": {"method": "GET", "url": "https://api.x.com/api/v8/events/",
                     "headers": []},
         "response": {"status": 200, "content": {"text": "{}"}}},
        {"startedDateTime": "2026-12-08T14:00:03.000Z", "time": 300,
         "request": {"method": "POST",
                     "url": "https://api.x.com/api/game-client/v8/single-bet/",
                     "headers": [], "postData": {"text": '{"amount":1}'}},
         "response": {"status": 400,
                      "content": {"text": '{"errors":"Market is closed"}'}}},
    ]}}
    p = tmp_path / "x.har"
    p.write_text(_json.dumps(har), encoding="utf-8")

    rows = analyze_bets.load(p)
    assert len(rows) == 2                 # 只留 single-bet
    assert rows[0]["parsed_ok"] is True
    assert rows[1]["parsed_msg"] == "Market is closed"
    assert rows[1]["status"] == 400


def test_analyze_load_detects_format(tmp_path):
    import sys as _sys
    _sys.path.insert(0, str(ROOT / "tools"))
    import analyze_bets

    jl = tmp_path / "x.jsonl"
    jl.write_text('{"status":200,"path":"a"}\n', encoding="utf-8")
    assert analyze_bets.load(jl)[0]["status"] == 200

    bad = tmp_path / "x.har"
    bad.write_text('{"log":{"entries":[]}}', encoding="utf-8")
    assert analyze_bets.load(bad) == []


# ---------------------------------------------------------------- 抓取僵死 / 凭据持久化


def test_harvest_force_reset():
    from oddsarb.betting.harvest import HarvestSession
    s = HarvestSession()
    s._running = True
    s._status = "请在浏览器里完成登录"
    s.force_reset()
    st = s.state()
    assert st["running"] is False
    assert "复位" in st["status"]


# ---------------------------------------------------------------- 账号归属自动识别

_BOOKS_CFG = {
    "soft": {"type": "doowhite",
             "api_v4_url": "https://api-v4.yvqi4n.com",
             "origin": "https://gc.yvqi4n.com"},
    "soft2": {"type": "doowhite",
              "token_file": "~/.dsh/victor999_token",
              "public_token_file": "~/.dsh/golden456_public_token",
              "api_v4_url": "https://api-v4.tf-api-rr3h.com",
              "origin": "https://gc.tf-api-6oad.com"},
    "pinnacle": {"type": "pinnacle"},
}


def test_infer_account_book_from_harvest_host():
    from oddsarb.web.app import _infer_account_book
    cfg = {"sources": {"books": _BOOKS_CFG}, "betting": {"accounts": []}}
    row = {"login_url": "https://unknown.example/"}
    assert _infer_account_book(cfg, row, host="api.tf-api-rr3h.com") == "soft2"
    assert _infer_account_book(cfg, row, host="api.tf-api-6oad.com") == "soft2"
    # 后端轮换域名同前缀也认同一家
    assert _infer_account_book(cfg, row, host="api.tf-api-76hi.com") == "soft2"
    assert _infer_account_book(cfg, row, host="api.yvqi4n.com") == "soft"
    assert _infer_account_book(cfg, row, host="api.other.example") == ""
    assert _infer_account_book(cfg, row, host="pinnacle.com") == ""


def test_infer_account_book_uses_token_file_and_same_login_site():
    from oddsarb.web.app import _infer_account_book
    cfg = {
        "sources": {"books": _BOOKS_CFG},
        "betting": {"accounts": [
            {"name": "old", "book": "soft2",
             "login_url": "https://victor999.ctmx.cc/"},
        ]},
    }
    # token 文件是某家软庄复用的凭证文件
    row = {"token_file": "~/.dsh/victor999_token"}
    assert _infer_account_book(cfg, row) == "soft2"
    # 同登录站已有账号的归属直接继承
    row = {"login_url": "https://victor999.ctmx.cc/"}
    assert _infer_account_book(cfg, row) == "soft2"
    # 全新站点且只有历史默认 api_url 时不能乱猜
    row = {"api_url": "https://api.yvqi4n.com",
           "login_url": "https://new-site.example/"}
    assert _infer_account_book(cfg, row, include_api=False) == ""
    assert _infer_account_book(cfg, row, include_api=True) == "soft"


def test_account_add_and_harvest_set_book_automatically(tmp_path, monkeypatch):
    """新账号：同站继承 / 抓 token 后按真实 API host 自动确认归属。"""
    import json as _json
    import yaml
    from fastapi.testclient import TestClient
    from oddsarb.web import app as webapp
    from oddsarb.betting import harvest

    monkeypatch.setenv("HOME", str(tmp_path))
    cfg = {
        "local": {"host": "127.0.0.1", "port": 0, "poll_sec": 30},
        "sources": {"mode": "mock", "books": _BOOKS_CFG},
        "betting": {"enabled": True, "sandbox_port": 0,
                    "sandbox_base": "http://127.0.0.1:18080",
                    "max_workers": 1, "record": False, "accounts": [
                        {"name": "golden", "token": "t0", "sandbox": False,
                         "enabled": True, "book": "soft2",
                         "login_url": "https://golden456.fun/",
                         "api_url": "https://api.tf-api-rr3h.com"},
                    ]},
        "strategy": {}, "matching": {"threshold": 0.7}, "team_aliases": {},
    }
    p = tmp_path / "c.yaml"
    p.write_text(_json.dumps(cfg), encoding="utf-8")
    with TestClient(webapp.create_app(p)) as client:
        # 同站新号：继承登录站已有账号的 book 与 api_url
        r = client.post("/api/bet/account/add", json={
            "name": "golden2", "username": "u2", "token": "t1",
            "sandbox": False, "enabled": True,
            "login_url": "https://golden456.fun/", "auto_harvest": False})
        assert r.status_code == 200, r.text
        acc = next(a for a in r.json()["state"]["accounts"]
                   if a["name"] == "golden2")
        assert acc["book"] == "soft2"
        assert acc["api_url"] == "https://api.tf-api-rr3h.com"

        # 全新站点：先不瞎猜（保留历史默认 api_url，book 留空）
        r2 = client.post("/api/bet/account/add", json={
            "name": "ufa", "username": "u3", "token": "t2",
            "sandbox": False, "enabled": True,
            "login_url": "https://member.ufa432game.com/",
            "auto_harvest": False})
        assert r2.status_code == 200, r2.text
        acc2 = next(a for a in r2.json()["state"]["accounts"]
                    if a["name"] == "ufa")
        assert acc2["book"] == ""
        assert acc2["api_url"] == "https://api.yvqi4n.com"

        # 抓 token 拿到真实 API host 后：自动补归属 + 校正 api_url
        monkeypatch.setattr(
            harvest.SESSION, "take_token",
            lambda: ("x" * 260, "api.tf-api-76hi.com", "pub-token"))
        ra = client.post("/api/bet/harvest/apply", json={"name": "ufa"})
        assert ra.status_code == 200, ra.text
        assert ra.json()["ok"] is True
        acc3 = next(a for a in client.get("/api/bet/state").json()["accounts"]
                    if a["name"] == "ufa")
        assert acc3["book"] == "soft2"
        assert acc3["api_url"] == "https://api.tf-api-rr3h.com"
        saved = yaml.safe_load(p.read_text(encoding="utf-8"))
        row = next(x for x in saved["betting"]["accounts"]
                   if x["name"] == "ufa")
        assert row["book"] == "soft2"
        assert row["api_url"] == "https://api.tf-api-rr3h.com"


def test_creds_file_roundtrip(tmp_path, monkeypatch):
    import sys as _sys
    _sys.path.insert(0, str(ROOT / "src"))
    from oddsarb.web import app as webapp

    monkeypatch.setattr(webapp, "CRED_FILE", tmp_path / "creds.json")
    webapp._save_creds({"a1": {"username": "u1", "password": "p1"}})
    got = webapp._load_creds()
    assert got == {"a1": {"username": "u1", "password": "p1"}}
    mode = (tmp_path / "creds.json").stat().st_mode & 0o777
    assert mode == 0o600, "凭据文件必须是 600"


def test_creds_missing_returns_empty(tmp_path, monkeypatch):
    from oddsarb.web import app as webapp
    monkeypatch.setattr(webapp, "CRED_FILE", tmp_path / "nope.json")
    assert webapp._load_creds() == {}


def test_state_and_proxy_pool_show_passwords_plaintext(tmp_path, monkeypatch):
    """本地面板要求：账号密码 / 出口代理密码都明文返回。"""
    import json as _json
    from fastapi.testclient import TestClient
    from oddsarb.web import app as webapp

    cred_file = tmp_path / "creds.json"
    cred_file.write_text(_json.dumps(
        {"real1": {"username": "u1", "password": "secret-login"}}),
        encoding="utf-8")
    monkeypatch.setattr(webapp, "CRED_FILE", cred_file)
    pool_file = tmp_path / "pool"
    pool_file.write_text("1.2.3.4:8000:pooluser:poolpass\n", encoding="utf-8")
    cfg = {
        "local": {"host": "127.0.0.1", "port": 0, "poll_sec": 30},
        "sources": {"mode": "mock", "books": {},
                    "proxy_pool": {"enabled": True, "file": str(pool_file)}},
        "betting": {"enabled": True, "sandbox_port": 0,
                    "record": False,
                    "accounts": [{
                        "name": "real1",
                        "proxy": "http://puser:ppass@185.182.131.90:8000",
                        "token": "t1", "sandbox": False, "enabled": True,
                        "api_url": "",
                    }]},
        "strategy": {}, "matching": {"threshold": 0.7}, "team_aliases": {},
    }
    p = tmp_path / "c.yaml"
    p.write_text(_json.dumps(cfg), encoding="utf-8")
    with TestClient(webapp.create_app(p)) as c:
        st = c.get("/api/bet/state").json()
        acc = st["accounts"][0]
        assert acc["saved_password"] == "secret-login"
        assert acc["proxy"] == "http://puser:ppass@185.182.131.90:8000"
        pl = c.get("/api/proxy/pool").json()
        assert pl["proxies"] == ["http://pooluser:poolpass@1.2.3.4:8000"]
        # 自动模拟默认关闭；每日上限默认不限（0），可由面板设置并持久化返回
        assert st["auto_sim"]["enabled"] is False
        assert st["auto_sim"]["max_per_day"] == 0
        # 自动模拟账号包含所有启用账号（真实账号也在内）
        assert st["auto_sim"]["accounts"] == ["real1"]
        assert st["auto_sim"]["real_accounts"] == ["real1"]
        lv = c.get("/api/bet/live").json()
        assert lv["auto_real"]["on"] is False
        assert lv["auto_real"]["accounts"] == ["real1"]
        r = c.post("/api/bet/config", json={"auto_sim_max_bets_per_day": 7})
        assert r.status_code == 200, r.text
        j = r.json()
        assert j["ok"] and j["saved"]
        assert j["auto_sim"]["max_per_day"] == 7
        assert c.get("/api/bet/state").json()["auto_sim"]["max_per_day"] == 7


# ---------------------------------------------------------------- 账号 upsert


def test_account_add_is_upsert(tmp_path, monkeypatch):
    """已存在的账号名再提交 → 更新而不是报错（否则用户被卡住）。"""
    import json as _json
    from fastapi.testclient import TestClient
    from oddsarb.web import app as webapp

    cfg = {
        "local": {"host": "127.0.0.1", "port": 0, "poll_sec": 30},
        "sources": {"mode": "mock", "books": {}},
        "betting": {"enabled": True, "sandbox_port": 0,
                    "sandbox_base": "http://127.0.0.1:18080",
                    "max_workers": 2, "accounts": [
                        {"name": "a1", "proxy": "http://127.0.0.2:19101",
                         "token": "t1", "sandbox": True},
                    ]},
        "strategy": {}, "matching": {"threshold": 0.7}, "team_aliases": {},
    }
    p = tmp_path / "c.yaml"
    p.write_text(_json.dumps(cfg), encoding="utf-8")
    app = webapp.create_app(p)
    with TestClient(app) as client:
        r = client.post("/api/bet/account/add",
                        json={"name": "a1", "password": "new", "sandbox": True,
                              "auto_harvest": False})
        assert r.status_code == 200, r.text
        assert r.json()["updated"] is True
        # 名字还在，只更新了密码
        names = [a["name"] for a in r.json()["state"]["accounts"]]
        assert names.count("a1") == 1


# ---------------------------------------------------------------- 浏览器窗口不留残余


def test_profile_dir_is_fixed_not_temp():
    """抓 token 用固定 profile（复用登录态），不是每次 mkdtemp。"""
    from oddsarb.betting.harvest import PROFILE_DIR
    assert PROFILE_DIR.name == "browser_profile"
    assert ".tmp" in PROFILE_DIR.parts
    # 不能落在系统临时目录
    assert not str(PROFILE_DIR).startswith("/tmp/")


def test_cancel_closes_browser_context():
    """cancel() 要真的把 playwright 的 ctx 关掉，不然窗口留在桌面上。"""
    from oddsarb.betting.harvest import HarvestSession

    closed = {"v": False}

    class FakeCtx:
        def close(self):
            closed["v"] = True

    s = HarvestSession()
    s._ctx = FakeCtx()
    s.cancel()
    assert closed["v"] is True
    assert s._ctx is None


def test_kill_stray_browsers_ignores_unrelated_processes():
    """清理函数只认自己的 profile 路径，不能误杀用户浏览器。"""
    from oddsarb.betting import harvest
    # 没有匹配进程时返回 0，且不抛
    assert isinstance(harvest.kill_stray_browsers(), int)


# ---------------------------------------------------------------- 下单记录落盘

def test_place_writes_order_record_to_jsonl(live_sandbox, tmp_path):
    """每次下单都要在 JSONL 里留一条 kind=order —— 面板「下单记录」读它。

    踩过的坑：`recorder.py` 存在但**没有调用方**，面板下单只写内存 list，
    服务一重启就全空，等于"模拟下注没有记录"。
    """
    from oddsarb.betting.recorder import Recorder

    sb = live_sandbox
    acc = _accounts(sb)[0]
    path = tmp_path / "bets.jsonl"
    rec = Recorder(path)

    with BettingPool(AccountPool([acc]), recorder=rec) as bp:
        r = bp.place(BetRequest(acc.name, market_id=4242, odds=1.95, amount=88,
                                true_prob=0.55, hedge_odds=2.05,
                                origin="auto_sim"))
    assert r.ok

    rows = rec.orders()
    assert len(rows) == 1
    row = rows[0]
    assert row["kind"] == "order"
    assert row["account"] == acc.name
    assert row["parsed_ok"] is True
    d = row["detail"]
    # 账面必须齐全：注额、赔率、赢时净赚、EV、对冲注额
    assert d["stake"] == 88
    assert d["odds"] == 1.95
    assert d["win_profit"] == round(88 * 0.95, 2)
    assert d["ev_pct"] != 0
    assert d["hedge_stake"] > 0
    assert d["bet_id"], "成功下单必须记下单号"
    assert d["origin"] == "auto_sim"
    # 请求体也要留证（能还原"下的是哪个盘口"）
    assert row["request_body"]["market_id"] == 4242
    assert row["proxy"], "必须记出口"


def test_place_records_match_and_selection_in_detail(live_sandbox, tmp_path):
    """下单记录要能看出是哪场比赛 / 盘口 / 选项。"""
    from oddsarb.betting.recorder import Recorder

    sb = live_sandbox
    acc = _accounts(sb)[0]
    path = tmp_path / "match.jsonl"
    rec = Recorder(path)
    with BettingPool(AccountPool([acc]), recorder=rec) as bp:
        r = bp.place(BetRequest(
            acc.name, market_id=777, selection="away", odds=1.85, amount=40,
            match="Froglings vs Kalmychata", market_label="整场胜负",
            outcome_name="Kalmychata"))
    assert r.ok
    d = rec.orders()[0]["detail"]
    assert d["match"] == "Froglings vs Kalmychata"
    assert d["market_label"] == "整场胜负"
    assert d["outcome_name"] == "Kalmychata"
    assert d["selection"] == "away"
    assert d["market_id"] == 777


def test_paper_sim_account_routes_real_account_to_local_sandbox(live_sandbox, tmp_path):
    """真实账号自动模拟必须用本地替身：不碰真实站点，但请求要带齐真实信息。"""
    from oddsarb.betting.recorder import Recorder
    from oddsarb.web.app import _paper_sim_account

    sb = live_sandbox
    port = int(sb["base"].rsplit(":", 1)[1])
    # token 用合法 base64，确保 TF-Authorization 也会生成（和真实账号一致）
    tok = "dG9rLXJlYWwtcmVhbA=="
    real = Account(
        name="victor999", token=tok, public_token="pub-real",
        username="realuser", password="pw-real", login_url="https://site.example/",
        proxy="http://u:p@1.2.3.4:8000",
        api_url="https://api.example.invalid", sandbox=False,
        book="soft2", enabled=True, note="real note")
    sim = _paper_sim_account(real, port)
    assert sim.sandbox is True
    assert sim.proxy == ""
    assert sim.api_url == sb["base"]
    assert sim.name == "victor999" and sim.book == "soft2"
    # 真实账号信息全部保留（只有实际网络出口改成直连本地）
    assert sim.token == tok
    assert sim.public_token == "pub-real"
    assert sim.username == "realuser"
    assert sim.password == "pw-real"
    assert sim.login_url == "https://site.example/"
    assert sim.note == "real note"

    path = tmp_path / "paper.jsonl"
    rec = Recorder(path)
    with BettingPool(AccountPool([sim]), PoolConfig(live_enabled=False),
                     recorder=rec) as bp:
        r = bp.place(BetRequest(
            sim.name, market_id=888, selection="away", odds=1.8, amount=35,
            match="Team A vs Team B", market_label="ML", outcome_name="Team B",
            real_shape=True, source_proxy=real.proxy))
    assert r.ok
    assert r.proxy == "1.2.3.4:8000"   # 记录保留真实账号出口信息
    row = rec.orders()[0]
    assert row["account"] == "victor999"
    assert row["detail"]["sandbox"] is True
    assert row["detail"]["real"] is False
    assert row["detail"]["match"] == "Team A vs Team B"
    # 本地模拟请求体和真实下注完全同形：amount 字符串 + tickets 数组
    rb = row["request_body"]
    assert rb["amount"] == "35.00"
    assert rb["accept_odds_mode"] == "any_odds"
    assert rb["tickets"][0]["market_id"] == 888
    assert rb["tickets"][0]["bet_type_selection"] == "away"
    assert rb["tickets"][0]["member"]["odds"] == "1.80"
    # 落盘不能出现明文 token/密码
    raw = path.read_text(encoding="utf-8")
    assert tok not in raw and "pw-real" not in raw
    # 真实 token / public-token / 签名头 / X-Unique 都随本地模拟请求发了出去
    ev = _evidence(sb["base"])
    bets = [q for q in ev if q.get("path", "").endswith("/single-bet/")]
    assert bets
    last = bets[-1]
    assert last.get("token_tail") == tok[-6:]
    assert last.get("has_public_token") is True
    assert last.get("has_tf_auth") is True
    assert last.get("has_unique") is True


def test_record_rejected_logs_insufficient_balance_order(tmp_path):
    """余额不足没发请求，也要在下单记录里出现失败单和原因。"""
    from oddsarb.betting.recorder import Recorder

    acc = Account("real1", token="t", api_url="https://api.example.invalid",
                  proxy="", sandbox=False, book="soft2")
    rec = Recorder(tmp_path / "rej.jsonl")
    with BettingPool(AccountPool([acc]), PoolConfig(live_enabled=True),
                     recorder=rec) as bp:
        r = bp.record_rejected(BetRequest(
            "real1", market_id=321, selection="away", odds=1.8, amount=35,
            match="A vs B", market_label="ML", outcome_name="B"),
            "余额不足：当前余额 0.00 THB，需要 35.00")
    assert r.ok is False
    row = rec.orders()[0]
    assert row["parsed_ok"] is False
    assert "余额不足" in row["parsed_msg"]
    assert row["detail"]["match"] == "A vs B"
    assert row["detail"]["sandbox"] is False
    assert row["detail"]["real"] is True
    assert row["request_body"]["amount"] == "35.00"
    assert row["request_body"]["tickets"][0]["market_id"] == 321


def test_paper_sim_rejected_insufficient_marked_simulated(tmp_path):
    """真实账号的本地模拟余额不足：也落下单记录，标清是模拟失败和真实出口。"""
    from oddsarb.betting.recorder import Recorder
    from oddsarb.web.app import _paper_sim_account

    real = Account(
        "victor999", token="t", proxy="http://u:p@1.2.3.4:8000",
        api_url="https://api.example.invalid", sandbox=False,
        book="soft2", enabled=True)
    sim = _paper_sim_account(real, 18080)
    rec = Recorder(tmp_path / "paper_rej.jsonl")
    with BettingPool(AccountPool([sim]), PoolConfig(live_enabled=False),
                     recorder=rec) as bp:
        r = bp.record_rejected(
            BetRequest("victor999", market_id=321, selection="away", odds=1.8,
                       amount=35, match="A vs B", market_label="ML",
                       outcome_name="B", real_shape=True,
                       source_proxy=real.proxy),
            "余额不足：当前余额 0.00 THB，需要 35.00")
    assert r.ok is False
    row = rec.orders()[0]
    assert row["parsed_ok"] is False
    assert "余额不足" in row["parsed_msg"]
    assert row["proxy"] == "1.2.3.4:8000"
    d = row["detail"]
    assert d["sandbox"] is True and d["real"] is False
    assert d["book"] == "soft2"
    assert d["match"] == "A vs B"
    # 失败记录同样保留真实下注形状的请求体
    rb = row["request_body"]
    assert rb["amount"] == "35.00"
    assert rb["tickets"][0]["market_id"] == 321


def test_insufficient_balance_site_response_is_recorded(tmp_path):
    """真实站点返回余额不足时，同样落盘为失败下单记录。"""
    import json as _json
    from oddsarb.betting.recorder import Recorder

    acc = Account("real1", token="t", api_url="https://api.example.invalid",
                  proxy="", sandbox=False, book="soft2")
    rec = Recorder(tmp_path / "ins.jsonl")
    bp = BettingPool(AccountPool([acc]),
                     PoolConfig(live_enabled=True, live_max_stake=100),
                     recorder=rec)

    class FakeResp:
        status_code = 400
        text = _json.dumps({"errors": {"amount": ["Insufficient balance"]}})
        def json(self):
            return {"errors": {"amount": ["Insufficient balance"]}}

    class FakeClient:
        def post(self, path, json=None, headers=None):
            return FakeResp()

    bp._clients[acc.name] = FakeClient()
    r = bp.place(BetRequest(
        "real1", market_id=321, selection="away", odds=1.8, amount=35,
        match="A vs B", market_label="ML", outcome_name="B"))
    assert r.ok is False
    row = rec.orders()[0]
    assert row["parsed_ok"] is False
    assert "Insufficient balance" in row["parsed_msg"]
    assert row["detail"]["match"] == "A vs B"
    assert row["detail"]["sandbox"] is False
    assert row["detail"]["real"] is True
    assert row["request_body"]["tickets"][0]["market_id"] == 321


def test_order_record_survives_restart(live_sandbox, tmp_path):
    """换一个新的 Recorder 实例还能读到旧记录 —— 等价于"重启不丢"。"""
    from oddsarb.betting.recorder import Recorder

    sb = live_sandbox
    acc = _accounts(sb)[0]
    path = tmp_path / "bets.jsonl"
    with BettingPool(AccountPool([acc]), recorder=Recorder(path)) as bp:
        bp.place(BetRequest(acc.name, market_id=1, amount=50))

    again = Recorder(path)
    assert len(again.orders()) == 1
    s = again.summary()
    assert s["orders"] == 1 and s["ok"] == 1 and s["failed"] == 0


def test_order_record_masks_token(live_sandbox, tmp_path):
    """落盘前 token 必须打码/不落盘（不能把明文写进 data/）。"""
    from oddsarb.betting.recorder import Recorder

    sb = live_sandbox
    acc = _accounts(sb)[0]
    path = tmp_path / "bets.jsonl"
    with BettingPool(AccountPool([acc]), recorder=Recorder(path)) as bp:
        bp.place(BetRequest(acc.name, market_id=1, amount=50))

    raw = path.read_text(encoding="utf-8")
    assert acc.token not in raw, "明文 token 不能落盘"
    # 下单明细只留"业务字段"，不写请求头 —— 头里就有 Authorization
    assert "Authorization" not in raw
    row = Recorder(path).orders()[0]
    assert row["request_body"]["amount"] == 50


def test_failed_order_still_recorded(live_sandbox, tmp_path):
    """失败也要记（错误反馈才是要分析的东西）。"""
    from oddsarb.betting.recorder import Recorder
    from oddsarb.betting.sandbox import set_scenario

    sb = live_sandbox
    acc = _accounts(sb)[0]
    path = tmp_path / "bets.jsonl"
    set_scenario("market_closed")
    try:
        with BettingPool(AccountPool([acc]), recorder=Recorder(path)) as bp:
            r = bp.place(BetRequest(acc.name, market_id=9, amount=50))
        assert not r.ok
        rows = Recorder(path).orders(only_failed=True)
        assert len(rows) == 1
        assert rows[0]["status"] == 400
        assert "closed" in (rows[0]["parsed_msg"] or "").lower()
    finally:
        set_scenario("ok")


# ---------------------------------------------------------------- 面板接口：下单记录

def _app_with_records(tmp_path, monkeypatch, name="rec.yaml", strategy=None):
    """起一个带沙盒的 app，并把记录文件指到 tmp_path。"""
    import json as _json
    from fastapi.testclient import TestClient
    from oddsarb.web import app as webapp

    monkeypatch.setattr(webapp, "CRED_FILE", tmp_path / "creds.json")
    cfg = {
        "local": {"host": "127.0.0.1", "port": 0, "poll_sec": 30},
        "sources": {"mode": "mock", "books": {}},
        "betting": {"enabled": True, "sandbox_port": 0,
                    "sandbox_base": "http://127.0.0.1:18080",
                    "record": True, "record_file": str(tmp_path / "bets.jsonl"),
                    "max_workers": 2,
                    "accounts": [{"name": "a1", "proxy": "http://127.0.0.2:19111",
                                  "token": "t1", "sandbox": True}]},
        "strategy": dict(strategy or {}), "matching": {"threshold": 0.7},
        "team_aliases": {},
    }
    p = tmp_path / name
    p.write_text(_json.dumps(cfg), encoding="utf-8")
    return TestClient(webapp.create_app(p))


def test_broadcast_skips_ps3838_account(tmp_path, monkeypatch):
    """批量下单不能把平博（PS3838）账号带进去，它只做行情源。"""
    import json as _json
    from fastapi.testclient import TestClient
    from oddsarb.web import app as webapp

    monkeypatch.setattr(webapp, "CRED_FILE", tmp_path / "creds.json")
    rec = tmp_path / "bcast.jsonl"
    cfg = {
        "local": {"host": "127.0.0.1", "port": 0, "poll_sec": 30},
        "sources": {"mode": "mock", "books": {}},
        "betting": {
            "enabled": True, "sandbox_port": 0,
            "sandbox_base": "http://127.0.0.1:18080",
            "record": True, "record_file": str(rec),
            "max_workers": 2,
            "accounts": [
                {"name": "a1", "proxy": "http://127.0.0.2:19131",
                 "token": "t1", "sandbox": True},
                {"name": "pb", "proxy": "http://127.0.0.2:19132",
                 "token": "t2", "sandbox": True,
                 "login_url": "https://www.ps3838.com/"},
            ],
        },
        "strategy": {}, "matching": {"threshold": 0.7}, "team_aliases": {},
    }
    p = tmp_path / "bcast.yaml"
    p.write_text(_json.dumps(cfg), encoding="utf-8")
    with TestClient(webapp.create_app(p)) as c:
        r = c.post("/api/bet/broadcast", json={
            "market_id": 777, "odds": 2.0, "amount": 50,
            "true_prob": 0.55, "hedge_odds": 2.0})
        assert r.status_code == 200, r.text
        accounts = [row["account"] for row in
                    c.get("/api/bet/records?limit=20").json()["items"]]
        assert "a1" in accounts
        assert "pb" not in accounts


def test_bet_once_writes_record_and_api_reads_it(tmp_path, monkeypatch):
    """面板下一注 → /api/bet/records 立刻能读到（不是只存在内存里）。"""
    with _app_with_records(tmp_path, monkeypatch) as c:
        r = c.post("/api/bet/once", json={
            "account": "a1", "market_id": 555, "odds": 2.0,
            "amount": 50, "true_prob": 0.55, "hedge_odds": 2.0})
        assert r.status_code == 200, r.text
        assert r.json()["ok"] is True

        j = c.get("/api/bet/records?limit=10").json()
        assert j["count"] == 1
        row = j["items"][0]
        assert row["account"] == "a1"
        assert row["market_id"] == 555
        assert row["stake"] == 50
        assert row["ok"] is True
        assert row["origin"] == "manual"
        assert j["summary"]["orders"] == 1


def test_records_endpoint_filters(tmp_path, monkeypatch):
    """only_failed / account 过滤要真的生效。"""
    from oddsarb.betting.sandbox import set_scenario
    with _app_with_records(tmp_path, monkeypatch, "rec2.yaml") as c:
        c.post("/api/bet/once", json={"account": "a1", "market_id": 1, "amount": 40})
        set_scenario("market_closed")
        try:
            c.post("/api/bet/once", json={"account": "a1", "market_id": 2, "amount": 40})
        finally:
            set_scenario("ok")

        assert c.get("/api/bet/records").json()["count"] == 2
        assert c.get("/api/bet/records?only_failed=true").json()["count"] == 1
        assert c.get("/api/bet/records?account=nobody").json()["count"] == 0


def test_records_survive_app_restart(tmp_path, monkeypatch):
    """换一个新 app（等价于重启服务）后记录还在 —— 这是"有没有记录"的关键。"""
    with _app_with_records(tmp_path, monkeypatch, "rec3.yaml") as c:
        c.post("/api/bet/once", json={"account": "a1", "market_id": 7, "amount": 30})
        assert c.get("/api/bet/records").json()["count"] == 1

    # 同一个配置文件、同一个记录文件，重新 create_app
    with _app_with_records(tmp_path, monkeypatch, "rec3.yaml") as c2:
        j = c2.get("/api/bet/records").json()
        assert j["count"] == 1, "重启后记录不能丢"
        assert j["items"][0]["market_id"] == 7


def test_clear_archives_instead_of_deleting(tmp_path, monkeypatch):
    """清空 = 归档成 .bak，不能把要分析的真实反馈直接删掉。"""
    with _app_with_records(tmp_path, monkeypatch, "rec4.yaml") as c:
        c.post("/api/bet/once", json={"account": "a1", "market_id": 9, "amount": 30})
        j = c.post("/api/bet/clear?all=1").json()
        assert j["ok"] is True
        assert j["archived"].endswith(".bak")
        assert Path(j["archived"]).exists()
        assert c.get("/api/bet/records").json()["count"] == 0


def test_manual_bet_guard_interval_and_event_id_recorded(tmp_path, monkeypatch):
    """手动下注也要过风控：同赛事间隔内第二次被 400 拦下，并记录 event_id。"""
    strategy = {"bet_interval_sec": 180, "max_bets_per_match": 1,
                "bet_limit_scope": "market"}
    with _app_with_records(tmp_path, monkeypatch, "guard.yaml",
                           strategy=strategy) as c:
        payload = {
            "account": "a1", "market_id": 555, "odds": 2.0, "amount": 50,
            "selection": "home", "match": "A vs B", "event_id": "E1",
        }
        r = c.post("/api/bet/once", json=payload)
        assert r.status_code == 200, r.text
        assert r.json()["ok"] is True

        r2 = c.post("/api/bet/once", json=payload)
        assert r2.status_code == 400
        assert "风控拦截" in r2.json()["msg"]
        assert c.get("/api/bet/records").json()["count"] == 1
        assert c.get("/api/bet/records").json()["items"][0]["event_id"] == "E1"


def test_strategy_api_accepts_new_risk_fields(tmp_path, monkeypatch):
    with _app_with_records(tmp_path, monkeypatch, "strat.yaml") as c:
        r = c.post("/api/strategy", json={"data": {
            "min_pin_odds": 1.3, "low_odds_stake": 0,
            "bet_interval_sec": 60, "max_bets_per_match": 2,
            "bet_limit_scope": "match", "no_live_rebet": True,
            "bet_max_age_sec": 10, "max_total_stake": 1500,
        }})
        assert r.status_code == 200, r.text
        assert r.json()["ok"] is True
        j = c.get("/api/strategy").json()["strategy"]
        assert j["min_pin_odds"] == 1.3
        assert j["low_odds_stake"] == 0
        assert j["bet_interval_sec"] == 60
        assert j["max_bets_per_match"] == 2
        assert j["bet_limit_scope"] == "match"
        assert j["no_live_rebet"] is True
        assert j["bet_max_age_sec"] == 10
        assert j["max_total_stake"] == 1500
        # 非法值不能写进去
        assert c.post("/api/strategy", json={
            "data": {"bet_limit_scope": "nope"}}).status_code == 400
        assert c.post("/api/strategy", json={
            "data": {"no_live_rebet": "yes"}}).status_code == 400
        assert c.post("/api/strategy", json={
            "data": {"bet_interval_sec": -5}}).status_code == 400


# ---------------------------------------------------------------- 真实下单的三道闸

def test_live_disabled_by_default_blocks_remote(monkeypatch):
    """config 没开 live_enabled 时，真实账号一律拒绝（不是静默放行）。

    两道都在：`place()` 的 `_live_guard` 先返回失败结果（不发请求），
    `_client_for()` 再兜一层（万一有人绕开 place 直接要 client）。
    """
    from oddsarb.betting.pool import LiveBetDisabled

    acc = Account("real", token="t", api_url="https://api.example.com",
                  proxy="", sandbox=False)
    bp = BettingPool(AccountPool([acc]), PoolConfig(live_enabled=False))
    r = bp.place(BetRequest("real", market_id=1, amount=10))
    assert not r.ok
    assert "真实下单未启用" in r.msg
    # 兜底层：直接建 client 也要拦住
    with pytest.raises(LiveBetDisabled):
        bp._client_for(acc)


def test_live_max_stake_is_enforced():
    """单注超过上限直接拒，连请求都不发。"""
    acc = Account("real", token="t", api_url="https://api.example.com",
                  proxy="", sandbox=False)
    bp = BettingPool(AccountPool([acc]),
                     PoolConfig(live_enabled=True, live_max_stake=50))
    # 不发请求：_live_guard 在 _client_for 之前就返回了
    r = bp.place(BetRequest("real", market_id=1, amount=999))
    assert not r.ok
    assert "上限" in r.msg


def test_live_zero_amount_rejected():
    acc = Account("real", token="t", api_url="https://api.example.com",
                  proxy="", sandbox=False)
    bp = BettingPool(AccountPool([acc]), PoolConfig(live_enabled=True))
    r = bp.place(BetRequest("real", market_id=1, amount=0))
    assert not r.ok


def test_sandbox_still_blocked_by_assert_local():
    """沙盒账号配了非回环 api_url，必须继续被拦（老护栏不能因为真实模式被拆掉）。"""
    acc = Account("sb", token="t", api_url="https://api.example.com",
                  proxy="", sandbox=True)
    bp = BettingPool(AccountPool([acc]), PoolConfig(live_enabled=True))
    with pytest.raises(SandboxViolation):
        bp.place(BetRequest("sb", market_id=1, amount=10))


def test_account_for_book_filter():
    """多钝庄：按 book 挑账号。"""
    pool = AccountPool([
        Account("a1", book="soft", proxy=""),
        Account("a2", book="golden456", proxy=""),
        Account("a3", book="soft", proxy=""),
    ], allow_shared_proxy=True)
    assert [a.name for a in pool.for_book("soft")] == ["a1", "a3"]
    assert [a.name for a in pool.for_book("golden456")] == ["a2"]
    # 没有该家账号时退回全部启用账号（兼容旧配置）
    assert len(pool.for_book("nope")) == 3


def test_live_toggle_needs_config(tmp_path, monkeypatch):
    """真实模式开关：config 没开 → 拒绝；关掉永远允许。"""
    import json as _json
    from fastapi.testclient import TestClient
    from oddsarb.web import app as webapp

    monkeypatch.setattr(webapp, "CRED_FILE", tmp_path / "creds.json")
    cfg = {
        "local": {"host": "127.0.0.1", "port": 0, "poll_sec": 30},
        "sources": {"mode": "mock", "books": {}},
        "betting": {"enabled": True, "sandbox_port": 0, "live_enabled": False,
                    "record": True, "record_file": str(tmp_path / "b.jsonl"),
                    "accounts": [{"name": "sb", "proxy": "http://127.0.0.2:19121",
                                  "token": "t", "sandbox": True}]},
        "strategy": {}, "matching": {"threshold": 0.7}, "team_aliases": {},
    }
    p = tmp_path / "lv.yaml"
    p.write_text(_json.dumps(cfg), encoding="utf-8")
    with TestClient(webapp.create_app(p)) as c:
        j = c.get("/api/bet/live").json()
        assert j["config_enabled"] is False and j["switch_on"] is False
        # config 没开 → 拒绝（不再需要确认词）
        r = c.post("/api/bet/live", json={"on": True})
        assert r.status_code == 400
        assert "live_enabled" in r.json()["msg"]
        # 关掉永远是允许的
        assert c.post("/api/bet/live", json={"on": False}).json()["switch_on"] is False


def test_live_switch_persists_across_restart(tmp_path, monkeypatch):
    """面板勾选真实模式后写入 config，重启自动恢复；关闭后重启保持关闭。"""
    import json as _json
    import yaml
    from fastapi.testclient import TestClient
    from oddsarb.web import app as webapp

    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setattr(webapp, "CRED_FILE", tmp_path / "creds.json")
    cfg = {
        "local": {"host": "127.0.0.1", "port": 0, "poll_sec": 30},
        "sources": {"mode": "mock", "books": {}},
        "betting": {
            "enabled": True, "sandbox_port": 0, "live_enabled": True,
            "record": False, "record_file": str(tmp_path / "b.jsonl"),
            "accounts": [{
                "name": "golden", "token": "t0", "sandbox": False,
                "enabled": True, "book": "soft2",
                "api_url": "https://api.tf-api-rr3h.com",
            }],
        },
        "strategy": {}, "matching": {"threshold": 0.7}, "team_aliases": {},
    }
    p = tmp_path / "live_persist.yaml"
    p.write_text(_json.dumps(cfg), encoding="utf-8")

    with TestClient(webapp.create_app(p)) as c:
        assert c.get("/api/bet/live").json()["switch_on"] is False
        r = c.post("/api/bet/live", json={"on": True})
        assert r.status_code == 200, r.text
        assert r.json()["saved"] is True
    saved = yaml.safe_load(p.read_text(encoding="utf-8"))
    assert saved["betting"]["live_switch_on"] is True

    # 重启后恢复开启，自动真实下注账号也在
    with TestClient(webapp.create_app(p)) as c:
        lv = c.get("/api/bet/live").json()
        assert lv["switch_on"] is True
        assert lv["persisted"] is True
        assert lv["auto_real"]["on"] is True
        assert lv["auto_real"]["accounts"] == ["golden"]
        r = c.post("/api/bet/live", json={"on": False})
        assert r.status_code == 200, r.text
        assert r.json()["saved"] is True
    saved = yaml.safe_load(p.read_text(encoding="utf-8"))
    assert saved["betting"]["live_switch_on"] is False

    # 关闭后重启保持关闭
    with TestClient(webapp.create_app(p)) as c:
        assert c.get("/api/bet/live").json()["switch_on"] is False

    # config 禁止真实下注时，即使配置里残留 live_switch_on 也不能恢复
    cfg["betting"]["live_enabled"] = False
    cfg["betting"]["live_switch_on"] = True
    p2 = tmp_path / "live_blocked.yaml"
    p2.write_text(_json.dumps(cfg), encoding="utf-8")
    with TestClient(webapp.create_app(p2)) as c:
        lv = c.get("/api/bet/live").json()
        assert lv["switch_on"] is False
        assert lv["config_enabled"] is False


def test_real_bet_without_live_switch_is_rejected(tmp_path, monkeypatch):
    """/api/bet/once 带 live=true 但面板开关没开 → 400，且不落任何记录。"""
    import json as _json
    from fastapi.testclient import TestClient
    from oddsarb.web import app as webapp

    monkeypatch.setattr(webapp, "CRED_FILE", tmp_path / "creds.json")
    rec = tmp_path / "b2.jsonl"
    cfg = {
        "local": {"host": "127.0.0.1", "port": 0, "poll_sec": 30},
        "sources": {"mode": "mock", "books": {}},
        "betting": {"enabled": True, "sandbox_port": 0, "live_enabled": True,
                    "record": True, "record_file": str(rec),
                    "accounts": [{"name": "sb", "proxy": "http://127.0.0.2:19122",
                                  "token": "t", "sandbox": True}]},
        "strategy": {}, "matching": {"threshold": 0.7}, "team_aliases": {},
    }
    p = tmp_path / "lv2.yaml"
    p.write_text(_json.dumps(cfg), encoding="utf-8")
    with TestClient(webapp.create_app(p)) as c:
        r = c.post("/api/bet/once", json={"market_id": 1, "amount": 10,
                                          "live": True})
        assert r.status_code == 400
        assert "开关" in r.json()["msg"]
        assert not rec.exists() or not rec.read_text().strip()
def test_real_bet_body_matches_site_contract(live_sandbox):
    """真实账号的请求体必须是站点要的形状（沙盒的简单形状会被真实站 400）。

    实测样本：
      {"amount":"50.00","accept_odds_mode":"any_odds",
       "tickets":[{"market_id":1938002886,"bet_type_selection":"away",
                   "line":"1938002886-0","odds":-0.26,
                   "member":{"odds":"4.84","odds_type":"euro"}}]}
    另需 header `X-Unique`（毫秒时间戳）做幂等。
    """
    from oddsarb.betting.pool import BettingPool, PoolConfig
    from oddsarb.betting import Account, AccountPool, BetRequest
    import httpx

    sb = live_sandbox
    acc = Account("real1", token="t"*260, proxy=sb["proxies"][0],
                  api_url=sb["base"], sandbox=False,
                  public_token="ptok")
    bp = BettingPool(AccountPool([acc]),
                     PoolConfig(live_enabled=True, live_max_stake=100))
    # 拦下真实请求，只看它发出去的 body/headers
    seen = {}

    class FakeResp:
        status_code = 201
        text = '{"id":"X1"}'
        def json(self):
            return {"id": "X1"}

    class FakeClient:
        def post(self, path, json=None, headers=None):
            seen["path"] = path
            seen["body"] = json
            seen["headers"] = headers or {}
            return FakeResp()

    bp._clients[acc.name] = FakeClient()      # 复用缓存，跳过 _client_for
    r = bp.place(BetRequest("real1", market_id=1938002886, selection="away",
                            odds=4.84, amount=50, line="1938002886-0"))
    assert r.ok

    assert seen["path"] == "/api/game-client/v8/single-bet/"
    b = seen["body"]
    assert b["amount"] == "50.00", "amount 是字符串"
    assert b["accept_odds_mode"] == "any_odds"
    t = b["tickets"][0]
    assert t["market_id"] == 1938002886
    assert t["bet_type_selection"] == "away"
    assert t["line"] == "1938002886-0"
    assert round(t["odds"], 2) == -0.26, "odds 是马来盘"
    assert t["member"] == {"odds": "4.84", "odds_type": "euro"}
    # 幂等键 + 三个鉴权头
    h = {k.lower(): v for k, v in seen["headers"].items()}
    assert h.get("x-unique", "").isdigit()
    assert h["authorization"].startswith("Token ")
    assert h["tf-authorization"]
    assert h["public-token"] == "ptok"


def test_sandbox_still_uses_simple_body(live_sandbox):
    """沙盒站仍用原来的简单形状（别把沙盒搞坏）。"""
    from oddsarb.betting import Account, AccountPool, BetRequest, BettingPool
    from oddsarb.betting.pool import PoolConfig

    sb = live_sandbox
    acc = Account("sb1", token="t", proxy=sb["proxies"][0],
                  api_url=sb["base"], sandbox=True)
    with BettingPool(AccountPool([acc]), PoolConfig()) as bp:
        r = bp.place(BetRequest("sb1", market_id=42, odds=2.0, amount=50))
    assert r.ok
    # 沙盒 /evidence 里记的是简单字段
    import httpx
    ev = httpx.get(sb["base"] + "/evidence", trust_env=False, timeout=10).json()["requests"]
    assert ev[-1]["market_id"] == 42


# ---------------------------------------------------------------- 抓取按账号走对站点


def test_harvest_start_uses_account_login_url(tmp_path, monkeypatch):
    """victor999 的「抓」要打开它自己的登录站和独立 profile，不是 doowhite。"""
    import json as _json
    from fastapi.testclient import TestClient
    from oddsarb.web import app as webapp
    from oddsarb.betting import harvest

    tokf = tmp_path / "victor999_token"
    tokf.write_text("x" * 260, encoding="utf-8")
    cfg = {
        "local": {"host": "127.0.0.1", "port": 0, "poll_sec": 30},
        "sources": {"mode": "mock", "books": {}},
        "betting": {"enabled": True, "sandbox_port": 0,
                    "sandbox_base": "http://127.0.0.1:18080",
                    "max_workers": 2, "accounts": [
                        {"name": "victor999", "sandbox": False,
                         "login_url": "https://victor999.ctmx.cc/",
                         "api_url": "https://api.tf-api-6oad.com",
                         "token_file": str(tokf), "book": "soft2"},
                    ]},
        "strategy": {}, "matching": {"threshold": 0.7}, "team_aliases": {},
    }
    p = tmp_path / "c.yaml"
    p.write_text(_json.dumps(cfg), encoding="utf-8")
    app = webapp.create_app(p)
    captured = {}

    def fake_start(**kw):
        captured.update(kw)
        return {"ok": True, "autofill": False}

    monkeypatch.setattr(harvest.SESSION, "start", fake_start)
    with TestClient(app) as client:
        r = client.post("/api/bet/harvest/start", json={"account": "victor999"})
        assert r.status_code == 200, r.text
        assert r.json()["url"] == "https://victor999.ctmx.cc/"
    assert captured["url"] == "https://victor999.ctmx.cc/"
    assert captured["profile_dir"].endswith("browser_profile_victor999")


def test_harvest_apply_keeps_book_and_public_token(tmp_path):
    """应用抓到的 token：保留 book/public_token，token 写 token_file 不写 config。"""
    import json as _json
    from fastapi.testclient import TestClient
    from oddsarb.web import app as webapp
    from oddsarb.betting import harvest

    tokf = tmp_path / "victor999_token"
    pubf = tmp_path / "victor999_public_token"
    cfg = {
        "local": {"host": "127.0.0.1", "port": 0, "poll_sec": 30},
        "sources": {"mode": "mock", "books": {}},
        "betting": {"enabled": True, "sandbox_port": 0,
                    "sandbox_base": "http://127.0.0.1:18080",
                    "max_workers": 2, "accounts": [
                        {"name": "victor999", "sandbox": False,
                         "token_file": str(tokf),
                         "public_token_file": str(pubf),
                         "login_url": "https://victor999.ctmx.cc/",
                         "api_url": "https://api.tf-api-6oad.com",
                         "book": "soft2", "enabled": True},
                    ]},
        "strategy": {}, "matching": {"threshold": 0.7}, "team_aliases": {},
    }
    p = tmp_path / "c.yaml"
    p.write_text(_json.dumps(cfg), encoding="utf-8")
    app = webapp.create_app(p)
    old = harvest.SESSION.take_token()
    harvest.SESSION._token = "T" * 260
    harvest.SESSION._host = "api.tf-api-6oad.com"
    harvest.SESSION._public_token = "p" * 32
    try:
        with TestClient(app) as client:
            r = client.post("/api/bet/harvest/apply", json={"name": "victor999"})
            assert r.status_code == 200, r.text
            assert r.json()["ok"] is True
        assert tokf.read_text(encoding="utf-8") == "T" * 260
        assert pubf.read_text(encoding="utf-8") == "p" * 32
        acc = app.state.account_pool.get("victor999")
        assert acc.book == "soft2", "book 不能被重建丢掉"
        assert acc.public_token == "p" * 32
        assert acc.login_url == "https://victor999.ctmx.cc/"
        import yaml as _yaml
        saved = _yaml.safe_load(p.read_text(encoding="utf-8"))
        row = saved["betting"]["accounts"][0]
        assert row.get("token", "") == "", "token 不应写进 config"
    finally:
        harvest.SESSION._token = old[0]
        harvest.SESSION._host = old[1]
        harvest.SESSION._public_token = old[2]


def test_harvest_apply_auto_assigns_token_file_for_real_account(tmp_path, monkeypatch):
    """没配 token_file 的真实账号也要把 token 落到 ~/.dsh，重启后能读回来。"""
    import json as _json
    from fastapi.testclient import TestClient
    from oddsarb.web import app as webapp
    from oddsarb.betting import harvest
    from oddsarb.betting.accounts import load_accounts
    import yaml as _yaml

    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setattr(webapp, "CRED_FILE", tmp_path / "creds.json")
    cfg = {
        "local": {"host": "127.0.0.1", "port": 0, "poll_sec": 30},
        "sources": {"mode": "mock", "books": {}},
        "betting": {"enabled": True, "sandbox_port": 0,
                    "sandbox_base": "http://127.0.0.1:18080",
                    "max_workers": 2, "accounts": [
                        {"name": "golden456", "sandbox": False,
                         "api_url": "https://api.tf-api-rr3h.com",
                         "book": "soft2", "enabled": True},
                    ]},
        "strategy": {}, "matching": {"threshold": 0.7}, "team_aliases": {},
    }
    p = tmp_path / "c.yaml"
    p.write_text(_json.dumps(cfg), encoding="utf-8")
    app = webapp.create_app(p)
    old = harvest.SESSION.take_token()
    harvest.SESSION._token = "G" * 260
    harvest.SESSION._host = "api.tf-api-rr3h.com"
    harvest.SESSION._public_token = "q" * 32
    try:
        with TestClient(app) as client:
            r = client.post("/api/bet/harvest/apply", json={"name": "golden456"})
            assert r.status_code == 200, r.text
            assert r.json()["ok"] is True
        tokf = tmp_path / ".dsh" / "golden456_token"
        pubf = tmp_path / ".dsh" / "golden456_public_token"
        assert tokf.read_text(encoding="utf-8") == "G" * 260
        assert pubf.read_text(encoding="utf-8") == "q" * 32
        saved = _yaml.safe_load(p.read_text(encoding="utf-8"))
        row = saved["betting"]["accounts"][0]
        assert row["token_file"] == "~/.dsh/golden456_token"
        assert row["public_token_file"] == "~/.dsh/golden456_public_token"
        assert row.get("token", "") == ""
        # 模拟重启：重新从配置加载，token 必须还在
        pool = load_accounts(saved)
        assert pool.get("golden456").token == "G" * 260
        assert pool.get("golden456").public_token == "q" * 32
    finally:
        harvest.SESSION._token = old[0]
        harvest.SESSION._host = old[1]
        harvest.SESSION._public_token = old[2]


def test_real_bet_retries_with_site_suggested_odds(live_sandbox):
    """行情快照慢一拍时，站点 400 "Invalid member odds. Must be 2.37"：
    自动用站点给的赔率重试一次，最终按新赔率成交。"""
    import json as _json
    from oddsarb.betting.pool import BettingPool, PoolConfig
    from oddsarb.betting import Account, AccountPool, BetRequest

    sb = live_sandbox
    acc = Account("real1", token="t" * 260, proxy=sb["proxies"][0],
                  api_url=sb["base"], sandbox=False, public_token="ptok")
    bp = BettingPool(AccountPool([acc]),
                     PoolConfig(live_enabled=True, live_max_stake=100))
    calls = []

    class FakeResp:
        def __init__(self, status, data):
            self.status_code = status
            self._data = data
            self.text = _json.dumps(data)
        def json(self):
            return self._data

    class FakeClient:
        def post(self, path, json=None, headers=None):
            calls.append(_json.loads(_json.dumps(json)))
            if len(calls) == 1:
                return FakeResp(400, {"code": 16, "msg": "Invalid member odds. Must be",
                                      "value": 2.37, "ref_code": 9})
            return FakeResp(201, {"id": "X2"})

    bp._clients[acc.name] = FakeClient()
    r = bp.place(BetRequest("real1", market_id=1938002886, selection="home",
                            odds=2.38, amount=50, line="1938002886-0"))
    assert r.ok, r.msg
    assert len(calls) == 2
    assert calls[0]["tickets"][0]["member"]["odds"] == "2.38"
    assert calls[1]["tickets"][0]["member"]["odds"] == "2.37"
    assert calls[1]["tickets"][0]["odds"] == -0.73
    assert r.odds == 2.37


def test_real_bet_retries_multiple_times_while_live_odds_move(live_sandbox):
    """滚球赔率连续变化：每次按站点给的赔率重试，直到成交。"""
    import json as _json
    from oddsarb.betting.pool import BettingPool, PoolConfig
    from oddsarb.betting import Account, AccountPool, BetRequest

    sb = live_sandbox
    acc = Account("real1", token="t" * 260, proxy=sb["proxies"][0],
                  api_url=sb["base"], sandbox=False, public_token="ptok")
    bp = BettingPool(AccountPool([acc]),
                     PoolConfig(live_enabled=True, live_max_stake=100))
    calls = []

    class FakeResp:
        def __init__(self, status, data):
            self.status_code = status
            self._data = data
            self.text = _json.dumps(data)
        def json(self):
            return self._data

    class FakeClient:
        def post(self, path, json=None, headers=None):
            calls.append(_json.loads(_json.dumps(json)))
            if len(calls) == 1:
                return FakeResp(400, {"code": 16, "value": 2.36})
            if len(calls) == 2:
                return FakeResp(400, {"code": 16, "value": 2.35})
            return FakeResp(201, {"id": "X3"})

    bp._clients[acc.name] = FakeClient()
    r = bp.place(BetRequest("real1", market_id=1938002886, selection="home",
                            odds=2.37, amount=50, line="1938002886-0"))
    assert r.ok, r.msg
    assert [c["tickets"][0]["member"]["odds"] for c in calls] == ["2.37", "2.36", "2.35"]
    assert r.odds == 2.35


def test_live_daily_limit_counts_successful_real_orders(tmp_path):
    """每日笔数按 detail 里的真实成交统计；失败和沙盒不占额度；0=不限。"""
    import time as _time
    from oddsarb.betting.pool import BettingPool, PoolConfig
    from oddsarb.betting.recorder import BetRecord, Recorder
    from oddsarb.betting import Account, AccountPool, BetRequest

    rec = Recorder(tmp_path / "day.jsonl")
    now = _time.time()
    rec.write(BetRecord(ts=now, kind="order", parsed_ok=True,
                        detail={"sandbox": False}))
    rec.write(BetRecord(ts=now, kind="order", parsed_ok=False,
                        detail={"sandbox": False}))
    rec.write(BetRecord(ts=now, kind="order", parsed_ok=True,
                        detail={"sandbox": True}))
    acc = Account("real", token="t", api_url="https://api.example.com",
                  proxy="", sandbox=False)
    req = BetRequest("real", market_id=1, amount=999)

    bp = BettingPool(AccountPool([acc]),
                     PoolConfig(live_enabled=True, live_max_bets_per_day=1),
                     recorder=rec)
    assert bp._live_today() == 1
    assert "已达" in bp._live_guard(req)

    bp2 = BettingPool(AccountPool([acc]),
                      PoolConfig(live_enabled=True, live_max_bets_per_day=2),
                      recorder=rec)
    assert bp2._live_guard(req) == ""

    # 0 = 不限；单注上限默认 0 = 不限
    bp3 = BettingPool(AccountPool([acc]),
                      PoolConfig(live_enabled=True, live_max_bets_per_day=0,
                                 live_max_stake=0),
                      recorder=rec)
    assert bp3._live_guard(req) == ""


def test_live_daily_limit_is_saved_from_panel(tmp_path, monkeypatch):
    """面板改每日笔数：写入 config 并立即生效，0 能保存成不限。"""
    import json as _json
    from fastapi.testclient import TestClient
    from oddsarb.web import app as webapp

    monkeypatch.setattr(webapp, "CRED_FILE", tmp_path / "creds.json")
    cfg = {
        "local": {"host": "127.0.0.1", "port": 0, "poll_sec": 30},
        "sources": {"mode": "mock", "books": {}},
        "betting": {"enabled": True, "sandbox_port": 0,
                    "live_enabled": True, "live_max_bets_per_day": 20,
                    "accounts": []},
        "strategy": {}, "matching": {"threshold": 0.7}, "team_aliases": {},
    }
    p = tmp_path / "day.yaml"
    p.write_text(_json.dumps(cfg), encoding="utf-8")
    with TestClient(webapp.create_app(p)) as c:
        j = c.post("/api/bet/config", json={"live_max_bets_per_day": 0}).json()
        assert j["ok"] is True and j["saved"] is True
        assert j["betting"]["live_max_bets_per_day"] == 0
        assert c.get("/api/bet/live").json()["max_per_day"] == 0
        import yaml as _yaml
        assert _yaml.safe_load(p.read_text(encoding="utf-8"))["betting"][
            "live_max_bets_per_day"] == 0
        # 负数被拒
        r = c.post("/api/bet/config", json={"live_max_bets_per_day": -1})
        assert r.status_code == 400
        j2 = c.post("/api/bet/config", json={"live_max_bets_per_day": 5}).json()
        assert j2["betting"]["live_max_bets_per_day"] == 5


def test_transactions_normalize_settlement_profit():
    """站点注单归一化：待结算 / 赢 / 输 / 走水都能算出净盈亏。"""
    from oddsarb.betting.transactions import normalize_ticket

    pend = normalize_ticket({
        "ticket_num": "T1", "amount": "50.00", "member_odds": 2.38,
        "earnings": "119.00", "result_status": "pending",
        "tickets": [{"event_name": "A vs B"}],
    })
    assert pend["settled"] is False and pend["net_profit"] is None
    assert pend["event_name"] == "A vs B"

    win = normalize_ticket({
        "ticket_num": "T2", "amount": "50.00", "member_odds": 2.38,
        "earnings": "119.00", "result_status": "win",
    })
    assert win["settled"] is True and win["net_profit"] == 69.0

    loss = normalize_ticket({
        "ticket_num": "T3", "amount": "50.00", "member_odds": 4.84,
        "earnings": "-50.00", "result_status": "loss",
        "tickets": [{"result_value": "13:8"}],
    })
    assert loss["settled"] is True and loss["net_profit"] == -50.0
    assert loss["result_value"] == "13:8"

    void = normalize_ticket({
        "ticket_num": "T4", "amount": "50.00", "member_odds": 2.0,
        "result_status": "void",
    })
    assert void["net_profit"] == 0.0


def test_settlements_endpoint_merges_accounts(tmp_path, monkeypatch):
    """结算接口按账号并发查，某个账号失败不影响其它账号。"""
    import json as _json
    from fastapi.testclient import TestClient
    from oddsarb.web import app as webapp
    from oddsarb.betting import transactions as tx

    monkeypatch.setattr(webapp, "CRED_FILE", tmp_path / "creds.json")
    cfg = {
        "local": {"host": "127.0.0.1", "port": 0, "poll_sec": 30},
        "sources": {"mode": "mock", "books": {}},
        "betting": {"enabled": True, "sandbox_port": 0, "live_enabled": True,
                    "record": True, "record_file": str(tmp_path / "s.jsonl"),
                    "accounts": [
                        {"name": "good", "token": "t1", "sandbox": False,
                         "enabled": True, "api_url": "https://api.example.com"},
                        {"name": "bad", "token": "t2", "sandbox": False,
                         "enabled": True, "api_url": "https://api.example.com"},
                    ]},
        "strategy": {}, "matching": {"threshold": 0.7}, "team_aliases": {},
    }
    p = tmp_path / "settle.yaml"
    p.write_text(_json.dumps(cfg), encoding="utf-8")

    def fake_fetch(acc, days=30, timeout=15.0):
        if acc.name == "bad":
            raise PermissionError("token 失效或无权限（HTTP 401）")
        return {"T1": {"ticket_num": "T1", "settled": True, "net_profit": 69.0}}

    monkeypatch.setattr(tx, "fetch_tickets", fake_fetch)
    with TestClient(webapp.create_app(p)) as c:
        j = c.get("/api/bet/settlements").json()
        assert j["ok"] is True
        assert j["tickets"]["T1"]["net_profit"] == 69.0
        assert j["accounts"]["good"]["ok"] is True
        assert j["accounts"]["bad"]["ok"] is False
        assert "401" in j["accounts"]["bad"]["msg"]


def test_settlements_cache_retains_successful_results(tmp_path, monkeypatch):
    """查询成功的已结算结果落盘保留；后续失败、重查或重启仍直接复用。"""
    import json as _json
    from fastapi.testclient import TestClient
    from oddsarb.web import app as webapp
    from oddsarb.betting import transactions as tx

    monkeypatch.setattr(webapp, "CRED_FILE", tmp_path / "creds.json")
    cfg = {
        "local": {"host": "127.0.0.1", "port": 0, "poll_sec": 30},
        "sources": {"mode": "mock", "books": {}},
        "betting": {"enabled": True, "sandbox_port": 0, "live_enabled": True,
                    "record": True, "record_file": str(tmp_path / "s.jsonl"),
                    "accounts": [
                        {"name": "good", "token": "t1", "sandbox": False,
                         "enabled": True, "api_url": "https://api.example.com"},
                    ]},
        "strategy": {}, "matching": {"threshold": 0.7}, "team_aliases": {},
    }
    p = tmp_path / "settle_cache.yaml"
    p.write_text(_json.dumps(cfg), encoding="utf-8")
    mode = {"v": "settled"}
    calls = {"n": 0}

    def fake_fetch(acc, days=30, timeout=15.0):
        calls["n"] += 1
        if mode["v"] == "fail":
            raise PermissionError("token 失效或无权限（HTTP 401）")
        if mode["v"] == "pending_downgrade":
            return {"T1": {"ticket_num": "T1", "settled": False,
                           "net_profit": None, "result_status": "pending"}}
        return {
            "T1": {"ticket_num": "T1", "settled": True,
                   "net_profit": 69.0, "result_status": "win"},
            "P1": {"ticket_num": "P1", "settled": False,
                   "net_profit": None, "result_status": "pending"},
        }

    monkeypatch.setattr(tx, "fetch_tickets", fake_fetch)
    cache_file = tmp_path / "settlements.json"
    with TestClient(webapp.create_app(p)) as c:
        j = c.get("/api/bet/settlements").json()
        assert j["tickets"]["T1"]["settled"] is True
        assert j["tickets"]["P1"]["settled"] is False
        # 只持久化已结算结果，pending 不落盘
        assert cache_file.exists()
        saved = _json.loads(cache_file.read_text(encoding="utf-8"))
        assert "T1" in saved["tickets"] and "P1" not in saved["tickets"]

        # 后续查询失败：仍返回之前保留的 T1
        mode["v"] = "fail"
        j_fail = c.get("/api/bet/settlements").json()
        assert j_fail["accounts"]["good"]["ok"] is False
        assert j_fail["tickets"]["T1"]["net_profit"] == 69.0

        # 异常 pending 不回退已结算缓存
        mode["v"] = "pending_downgrade"
        j_down = c.get("/api/bet/settlements").json()
        assert j_down["tickets"]["T1"]["settled"] is True
        assert j_down["tickets"]["T1"]["net_profit"] == 69.0

        # cache_only 不触发站点查询，立即返回保留结果
        mode["v"] = "fail"
        n_before = calls["n"]
        j_cache = c.get("/api/bet/settlements?cache_only=1").json()
        assert calls["n"] == n_before
        assert j_cache["cached"] is True
        assert j_cache["accounts"] == {}
        assert j_cache["tickets"]["T1"]["net_profit"] == 69.0

    # 重启后仍从磁盘读取缓存
    with TestClient(webapp.create_app(p)) as c2:
        mode["v"] = "fail"
        j2 = c2.get("/api/bet/settlements?cache_only=1").json()
        assert j2["tickets"]["T1"]["net_profit"] == 69.0


def test_settings_page_is_separate(tmp_path, monkeypatch):
    """设置中心单独一页：主页面不再包含设置卡片，/settings 能打开，公共 CSS 可访问。"""
    import json as _json
    from fastapi.testclient import TestClient
    from oddsarb.web import app as webapp

    monkeypatch.setattr(webapp, "CRED_FILE", tmp_path / "creds.json")
    cfg = {
        "local": {"host": "127.0.0.1", "port": 0, "poll_sec": 30},
        "sources": {"mode": "mock", "books": {}},
        "betting": {"enabled": True, "sandbox_port": 0, "accounts": []},
        "strategy": {}, "matching": {"threshold": 0.7}, "team_aliases": {},
    }
    p = tmp_path / "ui.yaml"
    p.write_text(_json.dumps(cfg), encoding="utf-8")
    with TestClient(webapp.create_app(p)) as c:
        main = c.get("/").text
        # 设置中心是同一页里的视图切换，不是跳转
        assert 'id="view_main"' in main
        assert 'id="view_settings"' in main
        assert "showSettings" in main
        assert "location.href='/settings'" not in main
        r = c.get("/settings")
        assert r.status_code == 200
        for eid in ("view_main", "view_settings", "param_sec", "proxy_sec",
                    "params", "pool_text"):
            assert f'id="{eid}"' in r.text
        # 线程数由程序自动决定，面板不再提供手工线程池配置
        assert 'id="bet_workers"' not in r.text
        assert "saveWorkers" not in r.text
        # 调试 / 场景已删除
        assert 'id="adv_sec"' not in r.text
        assert 'id="bet_scn"' not in r.text
        assert "no-store" in r.headers.get("cache-control", "")
        css = c.get("/static/common.css")
        assert css.status_code == 200
        assert "text/css" in css.headers.get("content-type", "")
        assert ".grid2" in css.text


def test_proxy_health_rebinds_invalid_exit_on_startup(tmp_path, monkeypatch):
    """健康检查发现绑定出口 407/失效时，启动阶段自动改绑到池内可用出口。"""
    import json as _json
    from fastapi.testclient import TestClient
    from oddsarb.proxypool import ProxyPool, bindings_path_for, load_bindings
    from oddsarb.web import app as webapp

    monkeypatch.setattr(webapp, "CRED_FILE", tmp_path / "creds.json")
    pool_file = tmp_path / "proxy_pool"
    pool_file.write_text("1.2.3.4:8000:u1:p1\n5.6.7.8:8000:u2:p2\n",
                         encoding="utf-8")
    good = "http://u1:p1@1.2.3.4:8000"
    bad = "http://u2:p2@5.6.7.8:8000"

    def fake_health(self, timeout=8.0):
        return [
            {"proxy": good, "ok": True, "ip": "1.2.3.4",
             "country": "Thailand", "error": ""},
            {"proxy": bad, "ok": False, "ip": "", "country": "",
             "error": "ProxyError: 407 Proxy Authentication Required"},
        ]

    monkeypatch.setattr(ProxyPool, "health_check", fake_health)
    cfg = {
        "local": {"host": "127.0.0.1", "port": 0, "poll_sec": 30},
        "sources": {"mode": "mock", "books": {},
                    "proxy_pool": {"enabled": True, "file": str(pool_file),
                                   "assign_accounts": True,
                                   "health_check": True}},
        "betting": {"enabled": True, "sandbox_port": 0, "record": False,
                    "record_file": str(tmp_path / "b.jsonl"),
                    "accounts": [
                        {"name": "manual", "sandbox": False, "enabled": True,
                         "api_url": "https://api.example.com",
                         "proxy": good},
                        {"name": "auto1", "sandbox": False, "enabled": True,
                         "api_url": "https://api.example.com"},
                    ]},
        "strategy": {}, "matching": {"threshold": 0.7}, "team_aliases": {},
    }
    p = tmp_path / "health.yaml"
    p.write_text(_json.dumps(cfg), encoding="utf-8")

    with TestClient(webapp.create_app(p)) as c:
        st = c.get("/api/bet/state").json()
        by_name = {a["name"]: a for a in st["accounts"]}
        # 初始绑定到了坏出口；启动健康检查后自动改绑唯一可用出口（和手写号共用）
        assert "1.2.3.4:8000" in by_name["auto1"]["proxy"]
        assert by_name["manual"]["proxy"] == good
        bind = load_bindings(bindings_path_for(pool_file))
        assert bind["auto1"] == "1.2.3.4:8000"
        pl = c.get("/api/proxy/pool").json()
        assert pl["healthy_count"] == 1
        assert pl["health"][bad]["ok"] is False
        assert "407" in pl["health"][bad]["error"]
        b = {x["account"]: x for x in pl["bindings"]}
        assert b["auto1"]["bound"] is True


def test_proxy_pool_ui_get_and_save_hot_apply(tmp_path, monkeypatch):
    """面板直接读取/保存出口 IP 池（明文回显），保存后热更新留空代理的真实账号。"""
    import json as _json
    import os
    import stat
    from fastapi.testclient import TestClient
    from oddsarb.web import app as webapp

    monkeypatch.setattr(webapp, "CRED_FILE", tmp_path / "creds.json")
    pool_file = tmp_path / "proxy_pool"
    pool_file.write_text("1.2.3.4:8000:u1:p1\n5.6.7.8:8000:u2:p2\n",
                         encoding="utf-8")
    cfg = {
        "local": {"host": "127.0.0.1", "port": 0, "poll_sec": 30},
        "sources": {"mode": "mock", "books": {},
                    "proxy_pool": {"enabled": True, "file": str(pool_file),
                                   "assign_accounts": True}},
        "betting": {"enabled": True, "sandbox_port": 0, "record": False,
                    "record_file": str(tmp_path / "b.jsonl"),
                    "accounts": [
                        {"name": "manual", "sandbox": False, "enabled": True,
                         "token": "tm", "api_url": "https://api.example.com",
                         "proxy": "http://u1:p1@1.2.3.4:8000"},
                        {"name": "auto1", "sandbox": False, "enabled": True,
                         "token": "ta", "api_url": "https://api.example.com"},
                        {"name": "sb1", "sandbox": True, "enabled": True,
                         "token": "ts", "proxy": "http://127.0.0.2:19111"},
                    ]},
        "strategy": {}, "matching": {"threshold": 0.7}, "team_aliases": {},
    }
    p = tmp_path / "poolui.yaml"
    p.write_text(_json.dumps(cfg), encoding="utf-8")

    with TestClient(webapp.create_app(p)) as c:
        got = c.get("/api/proxy/pool").json()
        assert got["count"] == 2
        assert "1.2.3.4:8000:u1:p1" in got["text"]
        assert "5.6.7.8:8000" in got["proxies"][1]

        # 初始分配：auto1 避开 manual 占用的 1.2.3.4，拿到另一条
        st = c.get("/api/bet/state").json()
        by_name = {a["name"]: a for a in st["accounts"]}
        sb_before = by_name["sb1"]["proxy"]
        assert "5.6.7.8:8000" in by_name["auto1"]["proxy"]
        assert sb_before.startswith("http://127.0.0.2:")
        # 面板能看出程序给每个真实账号绑定的出口
        b0 = {x["account"]: x for x in got["bindings"]}
        assert b0["auto1"]["bound"] is True and b0["auto1"]["manual"] is False
        assert "5.6.7.8:8000" in b0["auto1"]["exit"]
        assert b0["manual"]["manual"] is True
        # 绑定表只存 host:port，不含代理密码
        bind_file = pool_file.with_name(pool_file.name + ".bindings.json")
        assert bind_file.exists()
        bind_text = bind_file.read_text(encoding="utf-8")
        assert "5.6.7.8:8000" in bind_text and "u2" not in bind_text and "p2" not in bind_text

        # 非法行 & 空内容都拒绝，文件不能被改
        bad = c.post("/api/proxy/pool", json={"text": "not-a-proxy\n"})
        assert bad.status_code == 400 and bad.json()["ok"] is False
        empty = c.post("/api/proxy/pool", json={"text": "# only comment\n"})
        assert empty.status_code == 400
        assert "u1:p1" in pool_file.read_text(encoding="utf-8")

        # 保存新池：仍含与 manual 撞车的 1.2.3.4，auto1 应分到 10.0.0.2
        r = c.post("/api/proxy/pool", json={
            "text": "1.2.3.4:8000:u1:p1\n10.0.0.2:8000:newuser:newpass\n"})
        assert r.status_code == 200, r.text
        j = r.json()
        assert j["ok"] and j["saved"] and j["count"] == 2
        assert [x["account"] for x in j["applied"]] == ["auto1"]
        assert "10.0.0.2:8000" in j["applied"][0]["proxy"]
        # 明文回显新内容，权限 600，旧文件有备份
        assert "newpass" in c.get("/api/proxy/pool").json()["text"]
        assert stat.S_IMODE(os.stat(pool_file).st_mode) == 0o600
        assert pool_file.with_name("proxy_pool.bak").exists()

        # 账号池热更新：manual 不动、sandbox 不动、auto1 已换到新 IP
        st = c.get("/api/bet/state").json()
        by_name = {a["name"]: a for a in st["accounts"]}
        assert "1.2.3.4:8000" in by_name["manual"]["proxy"]
        assert "10.0.0.2:8000" in by_name["auto1"]["proxy"]
        assert by_name["sb1"]["proxy"] == sb_before
        b1 = {x["account"]: x for x in c.get("/api/proxy/pool").json()["bindings"]}
        assert b1["auto1"]["bound"] is True
        assert "10.0.0.2:8000" in b1["auto1"]["exit"]

        # 页面里能看到入口与编辑器（没有手工线程池配置）
        html = c.get("/settings").text
        assert 'id="pool_text"' in html
        assert "保存 IP 池并应用" in html
        assert 'id="bet_workers"' not in html


def test_records_filter_only_ok_and_failed(tmp_path):
    """下单记录支持只看成功 / 只看失败。"""
    from oddsarb.betting.recorder import BetRecord, Recorder

    rec = Recorder(tmp_path / "f.jsonl")
    rec.write(BetRecord(kind="order", parsed_ok=True, account="a"))
    rec.write(BetRecord(kind="order", parsed_ok=False, account="a"))
    rec.write(BetRecord(kind="order", parsed_ok=True, account="a"))
    assert len(rec.orders(only_ok=True)) == 2
    assert len(rec.orders(only_failed=True)) == 1
    assert len(rec.orders()) == 3
    assert all(r["parsed_ok"] for r in rec.orders(only_ok=True))


def test_account_edit_can_rename_and_change_password(tmp_path, monkeypatch):
    """修改账号：可改账号名 / 登录用户名 / 密码，原 api_url/book 不能丢。"""
    import json as _json
    from fastapi.testclient import TestClient
    from oddsarb.web import app as webapp

    monkeypatch.setattr(webapp, "CRED_FILE", tmp_path / "creds.json")
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: tmp_path))
    cfg = {
        "local": {"host": "127.0.0.1", "port": 0, "poll_sec": 30},
        "sources": {"mode": "mock", "books": {}},
        "betting": {"enabled": True, "sandbox_port": 0, "accounts": [
            {"name": "old1", "token": "tok", "sandbox": False, "enabled": True,
             "api_url": "https://api.keep.example", "book": "soft2",
             "username": "login_old", "login_url": "https://site.example/"},
        ]},
        "strategy": {}, "matching": {"threshold": 0.7}, "team_aliases": {},
    }
    p = tmp_path / "acct.yaml"
    p.write_text(_json.dumps(cfg), encoding="utf-8")
    with TestClient(webapp.create_app(p)) as c:
        j = c.post("/api/bet/account/add", json={
            "old_name": "old1", "name": "new1", "username": "login_new",
            "password": "pw-new", "sandbox": False, "auto_harvest": False,
            "login_url": "new-site.example/login",
        }).json()
        assert j["ok"] is True, j
        names = [a["name"] for a in j["state"]["accounts"]]
        assert "new1" in names and "old1" not in names
        acc = next(a for a in j["state"]["accounts"] if a["name"] == "new1")
        assert acc["username"] == "login_new"
        assert acc["api_url"] == "https://api.keep.example"
        assert acc["login_url"] == "https://new-site.example/login"
        assert acc["book"] == "soft2"
        assert acc["saved_password"] == "pw-new"
        # 写盘后 config 里也是新名字，旧属性保留/新网站生效
        import yaml as _yaml
        saved = _yaml.safe_load(p.read_text(encoding="utf-8"))
        row = saved["betting"]["accounts"][0]
        assert row["name"] == "new1"
        assert row["api_url"] == "https://api.keep.example"
        assert row["username"] == "login_new"
        assert row["login_url"] == "https://new-site.example/login"
        # 凭据迁到新名字
        creds = _json.loads((tmp_path / "creds.json").read_text(encoding="utf-8"))
        assert "old1" not in creds
        assert creds["new1"] == {"username": "login_new", "password": "pw-new"}
        # 只改密码（留空用户名）也要保留原用户名
        j2 = c.post("/api/bet/account/add", json={
            "old_name": "new1", "name": "new1", "password": "pw2",
            "sandbox": False, "auto_harvest": False,
        }).json()
        assert j2["ok"] is True, j2
        acc2 = next(a for a in j2["state"]["accounts"] if a["name"] == "new1")
        assert acc2["username"] == "login_new"
        assert acc2["api_url"] == "https://api.keep.example"
        assert acc2["login_url"] == "https://new-site.example/login"
        assert acc2["saved_password"] == "pw2"
        creds2 = _json.loads((tmp_path / "creds.json").read_text(encoding="utf-8"))
        assert creds2["new1"]["password"] == "pw2"


def test_account_edit_keeps_token_file_token(tmp_path, monkeypatch):
    """改账号信息重建 Account 时，不能把只存在 token_file 里的 token 弄丢。"""
    import json as _json
    from fastapi.testclient import TestClient
    from oddsarb.web import app as webapp

    monkeypatch.setattr(webapp, "CRED_FILE", tmp_path / "creds.json")
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: tmp_path))
    tok_file = tmp_path / "tokfile"
    tok_file.write_text("token-from-file", encoding="utf-8")
    cfg = {
        "local": {"host": "127.0.0.1", "port": 0, "poll_sec": 30},
        "sources": {"mode": "mock", "books": {}},
        "betting": {"enabled": True, "sandbox_port": 0, "accounts": [
            {"name": "acc", "token": "", "token_file": str(tok_file),
             "sandbox": False, "enabled": True,
             "api_url": "https://api.keep.example", "book": "soft2",
             "username": "acc", "login_url": "https://old.example/"},
        ]},
        "strategy": {}, "matching": {"threshold": 0.7}, "team_aliases": {},
    }
    p = tmp_path / "acct.yaml"
    p.write_text(_json.dumps(cfg), encoding="utf-8")
    from oddsarb.betting import harvest
    called = {"n": 0}
    monkeypatch.setattr(harvest.SESSION, "start",
                        lambda **kw: (called.__setitem__("n", called["n"] + 1)
                                      or {"ok": True})
                        )
    with TestClient(webapp.create_app(p)) as c:
        before = c.get("/api/bet/state").json()["accounts"]
        assert next(a for a in before if a["name"] == "acc")["has_token"] is True
        j = c.post("/api/bet/account/add", json={
            "old_name": "acc", "name": "acc", "username": "acc",
            "login_url": "https://new.example/", "sandbox": False,
            "password": "p", "auto_harvest": True,
        }).json()
        assert j["ok"] is True, j
        acc = next(a for a in j["state"]["accounts"] if a["name"] == "acc")
        assert acc["has_token"] is True
        assert acc["login_url"] == "https://new.example/"
        assert acc["saved_password"] == "p"
        # 已有 token_file 的号改资料时不应重复启动抓 token
        assert called["n"] == 0


def test_recorder_delete_single_order(tmp_path):
    """单条删除：只删指定 ts 的 order，其它记录保持不动。"""
    import json as _json
    from oddsarb.betting.recorder import Recorder

    path = tmp_path / "bets.jsonl"
    rows = [
        {"kind": "order", "ts": 100.5, "account": "a", "parsed_ok": True},
        {"kind": "order", "ts": 200.5, "account": "b", "parsed_ok": False},
        {"kind": "raw", "ts": 300.5, "account": "c"},
    ]
    path.write_text("\n".join(_json.dumps(r) for r in rows) + "\n", encoding="utf-8")
    rec = Recorder(path)
    assert rec.delete(200.5) is True
    left = [ _json.loads(l) for l in path.read_text(encoding="utf-8").splitlines() ]
    assert [r["ts"] for r in left] == [100.5, 300.5]
    assert rec.delete(999.0) is False
    assert rec.delete(100.5) is True
    assert [ _json.loads(l)["ts"] for l in path.read_text(encoding="utf-8").splitlines() ] == [300.5]


def test_delete_record_endpoint(tmp_path, monkeypatch):
    """面板删除按钮走后端接口，删除后 records 里不再出现。"""
    import json as _json
    from fastapi.testclient import TestClient
    from oddsarb.web import app as webapp

    monkeypatch.setattr(webapp, "CRED_FILE", tmp_path / "creds.json")
    rec_file = tmp_path / "bets.jsonl"
    rec_file.write_text(
        _json.dumps({"kind": "order", "ts": 11.5, "time": "2026-12-23 10:00:00",
                     "account": "acc1", "parsed_ok": True,
                     "detail": {"bet_id": "B1", "explain": "ok", "stake": 10,
                                "odds": 2.0}}) + "\n" +
        _json.dumps({"kind": "order", "ts": 22.5, "time": "2026-12-23 10:00:05",
                     "account": "acc1", "parsed_ok": False,
                     "detail": {"bet_id": None, "explain": "bad", "stake": 10,
                                "odds": 2.0}}) + "\n",
        encoding="utf-8")
    cfg = {
        "local": {"host": "127.0.0.1", "port": 0, "poll_sec": 30},
        "sources": {"mode": "mock", "books": {}},
        "betting": {"enabled": True, "sandbox_port": 0, "record": True,
                    "record_file": str(rec_file), "accounts": []},
        "strategy": {}, "matching": {"threshold": 0.7}, "team_aliases": {},
    }
    p = tmp_path / "del.yaml"
    p.write_text(_json.dumps(cfg), encoding="utf-8")
    with TestClient(webapp.create_app(p)) as c:
        before = c.get("/api/bet/records").json()
        assert before["count"] == 2
        assert all(isinstance(x["ts"], (int, float)) for x in before["items"])
        r = c.post("/api/bet/records/delete", json={"ts": 11.5})
        assert r.status_code == 200 and r.json()["ok"] is True
        after = c.get("/api/bet/records").json()
        assert after["count"] == 1
        assert after["items"][0]["ts"] == 22.5
        assert c.post("/api/bet/records/delete", json={"ts": 999}).status_code == 404


def test_startup_refreshes_balances(tmp_path, monkeypatch, live_sandbox):
    """程序启动时自动查一遍余额，账号统计里直接有 balance（卡片不再灰）。"""
    import json as _json, time
    from fastapi.testclient import TestClient
    from oddsarb.web import app as webapp

    monkeypatch.setattr(webapp, "CRED_FILE", tmp_path / "creds.json")
    cfg = {
        "local": {"host": "127.0.0.1", "port": 0, "poll_sec": 30},
        "sources": {"mode": "mock", "books": {}},
        "betting": {"enabled": True, "sandbox_port": 0, "record": False,
                    "record_file": str(tmp_path / "b.jsonl"),
                    "accounts": [
                        {"name": "auto1", "token": "tok-x", "sandbox": False,
                         "enabled": True, "api_url": live_sandbox["base"]},
                    ]},
        "strategy": {}, "matching": {"threshold": 0.7}, "team_aliases": {},
    }
    p = tmp_path / "bal.yaml"
    p.write_text(_json.dumps(cfg), encoding="utf-8")
    with TestClient(webapp.create_app(p)) as c:
        got = None
        for _ in range(30):
            st = c.get("/api/bet/state").json()
            bal = ((st.get("accounts") or [{}])[0].get("stats") or {}).get("balance")
            if bal is not None:
                got = bal
                break
            time.sleep(0.1)
        assert got is not None


def test_account_toggle_disabled_excluded_from_auto_real(tmp_path, monkeypatch):
    """手动停用账号：真实模式即使开着，自动真实下注也不会用它。"""
    import json as _json
    import yaml
    from fastapi.testclient import TestClient
    from oddsarb.web import app as webapp

    monkeypatch.setenv("HOME", str(tmp_path))
    cfg = {
        "local": {"host": "127.0.0.1", "port": 0, "poll_sec": 30},
        "sources": {"mode": "mock", "books": _BOOKS_CFG},
        "betting": {"enabled": True, "live_enabled": True,
                    "sandbox_port": 0, "record": False,
                    "record_file": str(tmp_path / "b.jsonl"),
                    "accounts": [
                        {"name": "golden", "token": "t0", "sandbox": False,
                         "enabled": True, "book": "soft2",
                         "api_url": "https://api.tf-api-rr3h.com"},
                    ]},
        "strategy": {}, "matching": {"threshold": 0.7}, "team_aliases": {},
    }
    p = tmp_path / "c.yaml"
    p.write_text(_json.dumps(cfg), encoding="utf-8")
    with TestClient(webapp.create_app(p)) as c:
        # 打开真实模式：有启用账号时成功
        r = c.post("/api/bet/live", json={"on": True})
        assert r.status_code == 200, r.text
        lv = c.get("/api/bet/live").json()
        assert lv["switch_on"] is True
        assert lv["auto_real"]["accounts"] == ["golden"]

        # 停用账号：开关还开着，但自动真实下注账号列表为空
        r = c.post("/api/bet/account/toggle",
                   json={"name": "golden", "enabled": False})
        assert r.status_code == 200, r.text
        acc = next(a for a in r.json()["state"]["accounts"]
                   if a["name"] == "golden")
        assert acc["enabled"] is False
        lv = c.get("/api/bet/live").json()
        assert lv["switch_on"] is True
        assert lv["auto_real"]["accounts"] == []
        saved = yaml.safe_load(p.read_text(encoding="utf-8"))
        row = next(x for x in saved["betting"]["accounts"]
                   if x["name"] == "golden")
        assert row["enabled"] is False

        # 修改账号（不传 enabled）不能把停用状态改回启用
        r = c.post("/api/bet/account/add", json={
            "name": "golden", "old_name": "golden", "username": "u",
            "sandbox": False, "auto_harvest": False})
        assert r.status_code == 200, r.text
        acc = next(a for a in r.json()["state"]["accounts"]
                   if a["name"] == "golden")
        assert acc["enabled"] is False

        # 手动下注被拒绝
        rb = c.post("/api/bet/once", json={
            "account": "golden", "market_id": 1, "odds": 2.0,
            "amount": 10, "selection": "home"})
        assert rb.status_code == 400
        assert "停用" in rb.json()["msg"]

        # 重新启用
        r = c.post("/api/bet/account/toggle",
                   json={"name": "golden", "enabled": True})
        assert r.status_code == 200, r.text
        assert c.get("/api/bet/live").json()["auto_real"]["accounts"] == ["golden"]
        c.post("/api/bet/live", json={"on": False})
