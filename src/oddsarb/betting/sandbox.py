"""本地沙盒：一个假装是博彩站的 HTTP 服务，用来验证多账号 + 出口绑定。

它做三件事
----------
1. `/api/game-client/v8/single-bet/` 接收模拟下注，记录**请求从哪里来**
2. `/api/game-client/v8/wallet/` 返回假余额
3. `/evidence` 把收到的每一次请求的「账号 / 来源 IP / 线程」吐出来给验证脚本比对

"来源 IP"怎么判断
-----------------
绕过代理直连时，服务端看到的 `client_address` 就是真实来源。走代理时，
我们让沙盒**信任一个本地代理头**（`X-Sandbox-Proxy-Hop`），由 `proxyfan.py`
里的每个"代理"加上自己的标识 —— 这样测试能区分「账号 A 走了 127.0.0.2」
和「账号 A 走了 127.0.0.3」。
"""

from __future__ import annotations

import json
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any


# 可切换的错误场景：验证脚本用它逐个打真实的错误形态
SCENARIOS: dict[str, dict] = {
    "ok":              {"status": 200, "body": {"code": 0, "msg": "ok"}},
    "below_minimum":   {"status": 400, "body": {"errors": {"amount": ["Amount is below minimum 50"]}}},
    "market_closed":   {"status": 400, "body": {"errors": "Market is closed"}},
    "odds_changed":    {"status": 409, "body": {"detail": "Odds have changed, please refresh"}},
    "unauthorized":    {"status": 401, "body": {"errors": "Authentication credentials were not provided."}},
    "insufficient":    {"status": 400, "body": {"errors": {"amount": ["Insufficient balance"]}}},
    "duplicate":       {"status": 400, "body": {"errors": "Duplicate bet detected"}},
    "invalid_market":  {"status": 400, "body": {"errors": {"market_id": ["Invalid market id"]}}},
    "server_error":    {"status": 502, "body": None,
                        "html": "<html><body><h1>502 Bad Gateway</h1></body></html>"},
}

_active = {"name": "ok"}


def set_scenario(name: str) -> None:
    if name not in SCENARIOS:
        raise ValueError("未知场景 %r，可选: %s" % (name, ", ".join(SCENARIOS)))
    _active["name"] = name


def current_scenario() -> str:
    return _active["name"]


class _State:
    def __init__(self) -> None:
        self.lock = threading.Lock()
        self.requests: list[dict[str, Any]] = []
        self.balances: dict[str, float] = {}

    def add(self, row: dict[str, Any]) -> None:
        with self.lock:
            self.requests.append(row)

    def evidence(self) -> list[dict[str, Any]]:
        with self.lock:
            return list(self.requests)


STATE = _State()
BET_DELAY_SEC = 0.05   # 每单人工延迟；验证脚本按它算串行下限


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, *a):  # 别刷屏
        pass

    # ------------------------------------------------------------ 路由

    def do_GET(self) -> None:
        if self.path.startswith("/evidence"):
            self._json(200, {"requests": STATE.evidence()})
            return
        if self.path.startswith("/api/game-client/v8/wallet/"):
            token = (self.headers.get("Authorization") or "").replace("Token ", "")
            self._record(path=self.path, token=token, body={})
            if not token:
                self._json(401, {"code": 1,
                                 "msg": "Authentication credentials were not provided."})
                return
            # 每个 token 给一个确定的假余额（300 + token 尾数），方便区分账号
            with STATE.lock:
                if token not in STATE.balances:
                    tail = sum(ord(c) for c in token) % 700
                    STATE.balances[token] = 300.0 + tail
                bal = STATE.balances[token]
            self._json(200, {"currency": "THB", "balance": bal})
            return
        self._json(404, {"errors": "Not found."})

    def do_POST(self) -> None:
        length = int(self.headers.get("Content-Length") or 0)
        raw = self.rfile.read(length) if length else b"{}"
        try:
            body = json.loads(raw or b"{}")
        except json.JSONDecodeError:
            body = {"_raw": raw.decode("utf-8", "replace")}

        if self.path.startswith("/api/game-client/v8/single-bet/"):
            token = (self.headers.get("Authorization") or "").replace("Token ", "")
            self._record(path=self.path, token=token, body=body)
            # 落一点人工延迟，让线程池的并发看得见
            time.sleep(BET_DELAY_SEC)
            sc = SCENARIOS[_active["name"]]
            if sc.get("html"):
                self._html(sc["status"], sc["html"])
            else:
                body = dict(sc["body"] or {})
                if sc["status"] in (200, 201):
                    # 成功时给个像样的单号，方便客户端验证取值
                    body.setdefault("value", {})["bet_id"] = int(time.time() * 1000) % 10 ** 9
                self._json(sc["status"], body)
            return
        if self.path.startswith("/api/scenario/"):
            set_scenario(str(body.get("name") or "ok"))
            self._json(200, {"ok": True, "scenario": current_scenario()})
            return
        if self.path.startswith("/reset"):
            with STATE.lock:
                STATE.requests.clear()
                STATE.balances.clear()
            self._json(200, {"ok": True})
            return
        self._json(404, {"errors": "Not found."})

    # ------------------------------------------------------------ 内部

    def _record(self, *, path: str, token: str, body: dict) -> None:
        peer = self.client_address[0] if self.client_address else ""
        hop = self.headers.get("X-Sandbox-Proxy-Hop") or ""
        tickets = body.get("tickets")
        t0 = (tickets[0] if isinstance(tickets, list) and tickets
              and isinstance(tickets[0], dict) else {})
        market_id = body.get("market_id")
        if market_id is None:
            market_id = t0.get("market_id")
        selection = body.get("selection") or t0.get("bet_type_selection") or ""
        STATE.add({
            "ts": round(time.time(), 3),
            "path": path,
            "token_tail": token[-6:] if token else "",
            "peer": peer,
            "hop": hop,
            # 关键：这个请求"看起来"从哪来
            "origin": hop or peer,
            # 客户端 worker 线程（由客户端主动上报）与服务端线程分开记，
            # 否则"线程池验证"测的其实是沙盒自己的线程，毫无意义
            "thread": self.headers.get("X-Sandbox-Client-Thread") or "?",
            "server_thread": threading.current_thread().name,
            "amount": body.get("amount"),
            "market_id": market_id,
            "selection": selection,
            # 只记有没有带真实请求头，不记内容
            "has_public_token": bool(self.headers.get("public-token")),
            "has_tf_auth": bool(self.headers.get("TF-Authorization")),
            "has_unique": bool(self.headers.get("X-Unique")),
        })

    def _html(self, code: int, html: str) -> None:
        data = html.encode()
        self.send_response(code)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def _json(self, code: int, payload: dict) -> None:
        data = json.dumps(payload, ensure_ascii=False).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)


def make_server(host: str = "127.0.0.1", port: int = 18080) -> ThreadingHTTPServer:
    srv = ThreadingHTTPServer((host, port), Handler)
    srv.daemon_threads = True
    return srv
