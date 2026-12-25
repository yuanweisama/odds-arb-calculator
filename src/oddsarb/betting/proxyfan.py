"""本地"假代理"：在回环上模拟一组不同出口。

为什么要这个
------------
要验证「每个账号固定走一个 IP」，就得让请求真的经过不同的中间跳。
真实代理要外网、要凭据、还可能违法。这里用 `127.0.0.2`…`127.0.0.9`
这一整段回环地址（Linux 默认整段 127/8 都在 lo 上）每个起一个小小的
HTTP 代理，行为就是「转发 + 盖一个 X-Sandbox-Proxy-Hop 头」。

于是：
    账号A → http://127.0.0.2:PORT → 沙盒，沙盒看到 hop=127.0.0.2
    账号B → http://127.0.0.3:PORT → 沙盒，沙盒看到 hop=127.0.0.3

出口不同、可观测、完全本地、零成本。
"""

from __future__ import annotations

import json
import socket
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import httpx

# 每个 hop 用一条常连接客户端：每次请求新建 Client 的开销会盖住并发收益
_SHARED: dict[str, httpx.Client] = {}


def _client_for_hop(hop: str) -> httpx.Client:
    c = _SHARED.get(hop)
    if c is None:
        c = httpx.Client(timeout=10.0, trust_env=False)
        _SHARED[hop] = c
    return c


def close_all() -> None:
    for c in list(_SHARED.values()):
        try:
            c.close()
        except Exception:
            pass
    _SHARED.clear()


class _ProxyHandler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    hop: str = ""

    def log_message(self, *a):
        pass

    def do_GET(self):
        self._forward("GET")

    def do_POST(self):
        self._forward("POST")

    def _forward(self, method: str) -> None:
        # 绝对 URI 形式（http://host:port/path）或普通路径都支持
        target = self.path
        if not target.startswith("http://"):
            host = self.headers.get("Host") or "127.0.0.1"
            target = "http://%s%s" % (host, target)

        length = int(self.headers.get("Content-Length") or 0)
        body = self.rfile.read(length) if length else None

        headers = {k: v for k, v in self.headers.items()
                   if k.lower() not in ("host", "content-length", "connection",
                                       "x-sandbox-proxy-hop")}
        headers["X-Sandbox-Proxy-Hop"] = self.hop

        try:
            r = _client_for_hop(self.hop).request(
                method, target, headers=headers, content=body)
            payload = r.content
            self.send_response(r.status_code)
            for k, v in r.headers.items():
                if k.lower() in ("content-length", "connection", "transfer-encoding"):
                    continue
                self.send_header(k, v)
            self.send_header("Content-Length", str(len(payload)))
            self.end_headers()
            self.wfile.write(payload)
        except Exception as e:
            data = json.dumps({"errors": "proxy hop failed: %s: %s"
                               % (type(e).__name__, e)}).encode()
            self.send_response(502)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)


def _handler_for(hop: str):
    return type("ProxyHandler_" + hop.replace(".", "_"), (_ProxyHandler,), {"hop": hop})


def make_proxy(hop_ip: str, port: int = 0) -> tuple[ThreadingHTTPServer, str]:
    """在 hop_ip:port 上起一个转发代理，返回 (server, proxy_url)。

    端口传 0 表示让系统分配，返回的 url 里带实际端口。
    """
    srv = ThreadingHTTPServer((hop_ip, port), _handler_for(hop_ip))
    srv.daemon_threads = True
    host, real_port = srv.server_address[0], srv.server_address[1]
    return srv, "http://%s:%d" % (host, real_port)


def start_threads(servers: list[ThreadingHTTPServer]) -> list[threading.Thread]:
    out = []
    for s in servers:
        t = threading.Thread(target=s.serve_forever, name="proxy-%s" % (s.server_address,),
                             daemon=True)
        t.start()
        out.append(t)
    return out


def loopback_ips(count: int) -> list[str]:
    """拿 count 个不同的回环 IP（127.0.0.2 起，避开 127.0.0.1）。"""
    return ["127.0.0.%d" % (i + 2) for i in range(count)]


def can_bind(ip: str) -> bool:
    """检查能否在该回环地址上监听（某些系统 127/8 不整段可用）。"""
    s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    try:
        s.bind((ip, 0))
        return True
    except OSError:
        return False
    finally:
        s.close()
