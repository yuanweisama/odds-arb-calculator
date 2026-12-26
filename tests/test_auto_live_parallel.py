"""真实自动下注：多账号并发下单。"""

from __future__ import annotations

import json
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "src"))


def _opp(mid=101, selection="home", book="soft2", *, odds=2.1, amount=50,
         sharp_odds=1.95):
    return {
        "id": f"{book}|arb|A vs B|ML|{selection}",
        "kind": "arb",
        "book": book,
        "match": "A vs B",
        "market_label": "ML",
        "should_bet": True,
        "profit_pct": 3.2,
        "legs": [
            {"book": book, "outcome_key": selection, "outcome_name": "A",
             "odds": odds, "stake": amount, "market_id": mid},
            {"book": "pinnacle", "outcome_key": "away", "outcome_name": "B",
             "odds": sharp_odds, "stake": 30, "market_id": 999},
        ],
    }


def _bet_server(delay: float = 0.7):
    lock = threading.Lock()
    state = {"active": 0, "max_active": 0, "posts": 0, "starts": [], "ends": []}

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *args):
            return

        def _send(self, status: int, payload: dict) -> None:
            body = json.dumps(payload).encode("utf-8")
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def do_GET(self):
            if self.path.startswith("/api/game-client/v8/wallet/"):
                self._send(200, {"balance": 100000, "currency": "THB"})
            else:
                self._send(404, {"msg": "not found"})

        def do_POST(self):
            if not self.path.startswith("/api/game-client/v8/single-bet/"):
                self._send(404, {"msg": "not found"})
                return
            # 读完请求体再模拟站点处理耗时
            length = int(self.headers.get("Content-Length") or 0)
            if length:
                self.rfile.read(length)
            with lock:
                state["active"] += 1
                state["posts"] += 1
                state["max_active"] = max(state["max_active"], state["active"])
                state["starts"].append(time.monotonic())
                n = state["posts"]
            time.sleep(delay)
            with lock:
                state["active"] -= 1
                state["ends"].append(time.monotonic())
            self._send(200, {"id": "BET-%d" % n})

    srv = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    return srv, "http://127.0.0.1:%d" % srv.server_address[1], state, lock


def _wait_for(fn, timeout: float = 10.0):
    deadline = time.time() + timeout
    while time.time() < deadline:
        val = fn()
        if val:
            return val
        time.sleep(0.1)
    return None


def test_auto_live_places_multiple_accounts_in_parallel(tmp_path, monkeypatch):
    from fastapi.testclient import TestClient
    from oddsarb.web import app as webapp

    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setattr(webapp, "CRED_FILE", tmp_path / "creds.json")
    srv, base, state, lock = _bet_server(delay=0.7)
    cfg = {
        "local": {"host": "127.0.0.1", "port": 0, "poll_sec": 30},
        "sources": {"mode": "mock", "books": {}},
        "betting": {
            "enabled": True,
            "sandbox_port": 0,
            "timeout": 5,
            "record": False,
            "live_enabled": True,
            "live_max_stake": 0,
            "live_max_bets_per_day": 0,
            "accounts": [
                {"name": "a1", "token": "t1", "sandbox": False,
                 "enabled": True, "api_url": base, "book": "soft2",
                 "login_url": "https://a1.example/"},
                {"name": "a2", "token": "t2", "sandbox": False,
                 "enabled": True, "api_url": base, "book": "soft2",
                 "login_url": "https://a2.example/"},
            ],
        },
        "strategy": {}, "matching": {"threshold": 0.7}, "team_aliases": {},
    }
    p = tmp_path / "c.yaml"
    p.write_text(json.dumps(cfg), encoding="utf-8")
    app = webapp.create_app(p)
    # 不让引擎轮询覆盖我们手工注入的机会
    monkeypatch.setattr(app.state.engine, "start", lambda *a, **k: None)
    app.state.engine.snapshot.opportunities = [_opp()]
    app.state.engine.snapshot.updated_ts = time.time()
    try:
        with TestClient(app) as client:
            r = client.post("/api/bet/live", json={"on": True})
            assert r.status_code == 200, r.text
            assert r.json()["ok"] is True
            got = _wait_for(lambda: state["posts"] >= 2, timeout=8)
            assert got, "自动真实下注没有发出两笔请求"
            # 两个账号应当同时在飞，而不是串行
            with lock:
                assert state["max_active"] >= 2, state
                span = max(state["starts"]) - min(state["starts"])
            assert span < 0.5, "两笔真实下注开始时间相差 %.2fs，仍是串行" % span
            # 关掉真实模式，避免后台循环继续跑
            client.post("/api/bet/live", json={"on": False})
    finally:
        srv.shutdown()
