"""远程浏览器（虚拟显示 + noVNC 代理）的纯逻辑测试。"""

from __future__ import annotations

import shutil

from oddsarb.betting import remote_view
from oddsarb.betting.remote_view import RemoteDisplay


def test_snapshot_builds_tokenized_proxy_url():
    rd = RemoteDisplay()
    rd._ready = True
    rd._token = "view-token"
    rd._ws_port = 12345
    snap = rd.snapshot()
    assert snap["ready"] is True
    assert "api/bet/harvest/ws/view-token" in snap["url"]
    assert "autoconnect=true" in snap["url"]
    assert rd.ws_port_for("view-token") == 12345
    assert rd.ws_port_for("wrong") == 0


def test_start_reports_missing_components(monkeypatch):
    monkeypatch.setattr(shutil, "which", lambda _name: None)
    monkeypatch.setattr(remote_view, "novnc_dir", lambda: None)
    rd = RemoteDisplay()
    assert rd.start() is False
    assert "缺少" in rd.error
    assert rd.snapshot()["ready"] is False
