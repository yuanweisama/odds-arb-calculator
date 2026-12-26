"""token 失效自动重抓 + 定时检查。"""

from __future__ import annotations

import json
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "src"))

NEW_TOKEN = "N" * 260


def _wallet_server(new_token: str = NEW_TOKEN, *, always_401: bool = False):
    """本地钱包接口：旧 token 返回 401，新 token 返回 200。"""

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *args):  # noqa: D401 - 测试里静音
            return

        def _send(self, status: int, payload: dict) -> None:
            body = json.dumps(payload).encode("utf-8")
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def do_GET(self):
            if not self.path.startswith("/api/game-client/v8/wallet/"):
                self._send(404, {"msg": "not found"})
                return
            auth = self.headers.get("Authorization") or ""
            if not always_401 and auth == "Token " + new_token:
                self._send(200, {"balance": 1234.5, "currency": "THB"})
            else:
                self._send(401, {"msg": "Invalid token"})

    srv = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    return srv, "http://127.0.0.1:%d" % srv.server_address[1]


def _base_cfg(base: str, token_file: Path) -> dict:
    return {
        "local": {"host": "127.0.0.1", "port": 0, "poll_sec": 30},
        "sources": {"mode": "mock", "books": {}},
        "betting": {
            "enabled": True,
            "sandbox_port": 0,
            "sandbox_base": "http://127.0.0.1:18080",
            "timeout": 2,
            "record": False,
            "token_check_sec": 3600,
            "accounts": [{
                "name": "acc1", "token": "O" * 260,
                "sandbox": False, "enabled": True,
                "api_url": base, "book": "soft2",
                "login_url": "https://site.example/",
                "token_file": str(token_file),
            }],
        },
        "strategy": {}, "matching": {"threshold": 0.7}, "team_aliases": {},
    }


def _write_cfg(tmp_path: Path, cfg: dict) -> Path:
    p = tmp_path / "config.yaml"
    p.write_text(json.dumps(cfg), encoding="utf-8")
    return p


def _wait_for(fn, timeout: float = 10.0):
    deadline = time.time() + timeout
    last = None
    while time.time() < deadline:
        last = fn()
        if last:
            return last
        time.sleep(0.1)
    return last


def test_401_auto_refreshes_token_and_verifies_balance(tmp_path, monkeypatch):
    from fastapi.testclient import TestClient
    from oddsarb.web import app as webapp
    from oddsarb.betting import harvest

    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setattr(webapp, "CRED_FILE", tmp_path / "creds.json")
    srv, base = _wallet_server()
    tokf = tmp_path / "acc1_token"
    app = webapp.create_app(_write_cfg(tmp_path, _base_cfg(base, tokf)))
    captured: dict = {}

    old = harvest.SESSION.take_token()
    old_state = {
        "running": harvest.SESSION._running,
        "account": harvest.SESSION._account_name,
        "status": harvest.SESSION._status,
        "host": harvest.SESSION._host,
    }

    def fake_start(**kw):
        captured.update(kw)
        # 模拟无头抓取立即成功（真实流程由 harvest 线程完成）
        harvest.SESSION._running = False
        harvest.SESSION._token = NEW_TOKEN
        harvest.SESSION._host = "api.tf-api-rr3h.com"
        harvest.SESSION._public_token = "pub-new"
        harvest.SESSION._account_name = str(kw.get("account_name") or "")
        harvest.SESSION._status = "已抓到 token"
        harvest.SESSION._error = ""
        harvest.SESSION._started_at = 0.0
        harvest.SESSION._session_saved = False
        return {"ok": True}

    monkeypatch.setattr(harvest.SESSION, "start", fake_start)
    try:
        with TestClient(app) as client:
            # 启动余额刷新遇到旧 token 401 → 自动重抓 → 新 token 验证通过
            got = _wait_for(lambda: (
                lambda acc: acc if (acc and acc.get("token_status") == "ok"
                                    and (acc.get("stats") or {}).get("balance") == 1234.5)
                else None
            )(next((a for a in client.get("/api/bet/state").json()["accounts"]
                    if a["name"] == "acc1"), None)))
            assert got, "token 没有自动刷新并验证通过"
            assert got["has_token"] is True
        assert tokf.read_text(encoding="utf-8") == NEW_TOKEN
        assert captured["url"] == "https://site.example/"
        assert captured["account_name"] == "acc1"
        assert captured["profile_dir"].endswith("browser_profile_acc1")
    finally:
        harvest.SESSION.take_token()
        harvest.SESSION._running = old_state["running"]
        harvest.SESSION._account_name = old_state["account"]
        harvest.SESSION._status = old_state["status"]
        harvest.SESSION._host = old_state["host"]
        harvest.SESSION._token = old[0]
        harvest.SESSION._public_token = old[2]
        srv.shutdown()


def test_token_check_and_balance_shortfall_block_on_401(tmp_path, monkeypatch):
    """定时检查立即发现 401；余额预检失败必须拦截；失败后冷却期内不重复抓。"""
    from fastapi.testclient import TestClient
    from oddsarb.web import app as webapp
    from oddsarb.betting import harvest

    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setattr(webapp, "CRED_FILE", tmp_path / "creds.json")
    srv, base = _wallet_server(always_401=True)
    tokf = tmp_path / "acc1_token"
    app = webapp.create_app(_write_cfg(tmp_path, _base_cfg(base, tokf)))
    calls = {"n": 0}

    old = harvest.SESSION.take_token()
    old_state = {
        "running": harvest.SESSION._running,
        "account": harvest.SESSION._account_name,
        "status": harvest.SESSION._status,
        "token": harvest.SESSION._token,
        "host": harvest.SESSION._host,
        "public": harvest.SESSION._public_token,
    }

    def fake_fail(**kw):
        calls["n"] += 1
        harvest.SESSION._running = False
        harvest.SESSION._token = ""
        harvest.SESSION._public_token = ""
        harvest.SESSION._account_name = str(kw.get("account_name") or "")
        harvest.SESSION._status = "超时（没抓到 token）"
        harvest.SESSION._error = ""
        harvest.SESSION._started_at = 0.0
        return {"ok": True}

    monkeypatch.setattr(harvest.SESSION, "start", fake_fail)
    try:
        with TestClient(app) as client:
            # 启动刷新已经触发一次自动重抓（假抓取失败）
            rt = _wait_for(lambda: (
                lambda x: x if x.get("attempts") == 1 else None
            )(app.state.token_runtime("acc1")))
            assert rt, "启动 401 没有触发自动重抓"
            assert rt["state"] == "invalid"
            first = calls["n"]
            assert first == 1

            # 余额预检遇到 401 必须返回错误，不能当成“余额未知可以下注”
            acc = app.state.account_pool.get("acc1")
            short = app.state.balance_shortfall(acc, 10)
            assert "余额查询失败" in short and "token 失效" in short

            # 冷却期内即使定时检查再次看到 401，也不重复启动抓取
            checked = app.state.token_check_once()
            assert checked == 1
            time.sleep(0.4)
            assert calls["n"] == first
            rt2 = app.state.token_runtime("acc1")
            assert rt2["attempts"] == 1
            assert rt2["next_try"] > time.time()

            st = client.get("/api/bet/state").json()
            acc_state = next(a for a in st["accounts"] if a["name"] == "acc1")
            assert acc_state["token_status"] == "invalid"
            assert "抓取失败" in acc_state["token_msg"]
    finally:
        harvest.SESSION.take_token()
        harvest.SESSION._running = old_state["running"]
        harvest.SESSION._account_name = old_state["account"]
        harvest.SESSION._status = old_state["status"]
        harvest.SESSION._token = old_state["token"]
        harvest.SESSION._host = old_state["host"]
        harvest.SESSION._public_token = old_state["public"]
        srv.shutdown()
