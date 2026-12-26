"""抓 token 取消/手动优先，以及 VNC 白屏自动刷新。"""

from __future__ import annotations

import json
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent


def _wait_for(fn, timeout: float = 10.0):
    deadline = time.time() + timeout
    last = None
    while time.time() < deadline:
        last = fn()
        if last:
            return last
        time.sleep(0.05)
    return last


def test_cancel_waits_for_thread_and_allows_immediate_restart(monkeypatch):
    from oddsarb.betting.harvest import HarvestSession

    s = HarvestSession()
    started = threading.Event()

    def fake_run(url, chrome, timeout, proxy, username, password,
                 auto_submit, profile_dir=None, account_name="", gen=0):
        s._tls.gen = gen
        started.set()
        try:
            while not s._cancel.is_set():
                time.sleep(0.02)
            s._set(status="已取消")
        finally:
            with s._lock:
                if getattr(s._tls, "gen", None) == s._gen:
                    s._running = False
                    s._started_at = 0.0
                    s._thread = None

    monkeypatch.setattr(s, "_run", fake_run)
    assert s.start(auto=True)["ok"]
    assert started.wait(2)

    t0 = time.time()
    res = s.cancel()
    assert res["ok"] and res["stopped"]
    assert time.time() - t0 < 2
    assert s.state()["running"] is False

    # 取消返回后立刻再点抓取，不应再报“已经有一个抓取任务在跑”
    assert s.start(account_name="next")["ok"]
    assert s.state()["running"] is True
    assert s.state()["account"] == "next"
    assert s.cancel()["stopped"]


def test_wait_page_ready_reloads_blank_page_once():
    from oddsarb.betting.harvest import HarvestSession

    class FakePage:
        def __init__(self, blank: bool) -> None:
            self.blank = blank
            self.reloads = 0

        def evaluate(self, js: str):
            return self.blank

        def wait_for_timeout(self, ms: int):
            return None

        def reload(self, **kw):
            self.reloads += 1
            self.blank = False

    s = HarvestSession()
    blank = FakePage(True)
    s._wait_page_ready(blank, wait=0.01)
    assert blank.reloads == 1

    ok = FakePage(False)
    s._wait_page_ready(ok, wait=0.01)
    assert ok.reloads == 0


def _wallet_401_server():
    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *args):
            return

        def do_GET(self):
            body = json.dumps({"msg": "Invalid token"}).encode("utf-8")
            self.send_response(401)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

    srv = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    return srv, "http://127.0.0.1:%d" % srv.server_address[1]


def test_manual_start_preempts_auto_and_cancel_pauses_auto_queue(
        tmp_path, monkeypatch):
    from fastapi.testclient import TestClient
    from oddsarb.web import app as webapp
    from oddsarb.betting import harvest

    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setattr(webapp, "CRED_FILE", tmp_path / "creds.json")
    srv, base = _wallet_401_server()
    cfg = {
        "local": {"host": "127.0.0.1", "port": 0, "poll_sec": 30},
        "sources": {"mode": "mock", "books": {}},
        "betting": {
            "enabled": True,
            "sandbox_port": 0,
            "sandbox_base": "http://127.0.0.1:18080",
            "timeout": 2,
            "record": False,
            "token_check_sec": 3600,
            "accounts": [
                {
                    "name": name, "token": "O" * 260,
                    "sandbox": False, "enabled": True,
                    "api_url": base, "book": "soft2",
                    "login_url": "https://site.example/",
                    "token_file": str(tmp_path / ("%s_token" % name)),
                }
                for name in ("acc1", "acc2")
            ],
        },
        "strategy": {}, "matching": {"threshold": 0.7}, "team_aliases": {},
    }
    cfg_path = tmp_path / "config.yaml"
    cfg_path.write_text(json.dumps(cfg), encoding="utf-8")
    app = webapp.create_app(cfg_path)

    session = harvest.SESSION
    old = session.take_token()
    old_state = {
        "running": session._running,
        "account": session._account_name,
        "status": session._status,
        "host": session._host,
        "token": session._token,
        "public": session._public_token,
        "auto": session._auto,
    }
    old_run = session._run
    calls: list[str] = []

    def fake_run(url, chrome, timeout, proxy, username, password,
                 auto_submit, profile_dir=None, account_name="", gen=0):
        session._tls.gen = gen
        calls.append(account_name)
        try:
            while not session._cancel.is_set():
                time.sleep(0.02)
            session._set(status="已取消")
        finally:
            with session._lock:
                if getattr(session._tls, "gen", None) == session._gen:
                    session._running = False
                    session._started_at = 0.0
                    session._thread = None

    monkeypatch.setattr(session, "_run", fake_run)
    try:
        with TestClient(app) as client:
            # 两个账号都 401，自动队列开始抓第一个
            auto = _wait_for(lambda: (
                session.state() if (session.state().get("running")
                                    and session.state().get("auto")) else None))
            assert auto, "自动重抓没有启动"
            assert auto["account"] == "acc1"

            # 用户手动点抓取 acc2：应抢占自动任务，而不是报 busy
            r = client.post("/api/bet/harvest/start", json={"account": "acc2"})
            assert r.status_code == 200, r.text
            assert r.json()["ok"] is True
            st = session.state()
            assert st["running"] is True
            assert st["account"] == "acc2"
            assert st["auto"] is False

            # 取消后自动队列不能立刻抢跑
            r = client.post("/api/bet/harvest/cancel")
            assert r.status_code == 200
            assert session.state()["running"] is False
            time.sleep(0.6)
            assert session.state()["running"] is False
            assert calls == ["acc1", "acc2"]
    finally:
        try:
            session.cancel()
        except Exception:
            pass
        monkeypatch.setattr(session, "_run", old_run)
        session.take_token()
        session._running = old_state["running"]
        session._account_name = old_state["account"]
        session._status = old_state["status"]
        session._host = old_state["host"]
        session._token = old_state["token"]
        session._public_token = old_state["public"]
        session._auto = old_state["auto"]
        srv.shutdown()
