"""通用自动抓取逻辑的纯函数测试（不启动浏览器）。"""

from __future__ import annotations


def test_playwright_proxy_splits_credentials():
    from oddsarb.betting.harvest import _playwright_proxy

    assert _playwright_proxy("") is None
    assert _playwright_proxy(None) is None
    assert _playwright_proxy("http://1.2.3.4:8000") == {
        "server": "http://1.2.3.4:8000"}
    p = _playwright_proxy("http://user:p%40ss@1.2.3.4:8000")
    assert p == {
        "server": "http://1.2.3.4:8000",
        "username": "user",
        "password": "p@ss",
    }


def test_launch_url_token_accepts_long_token_and_maps_api_host():
    from oddsarb.betting.harvest import _launch_url_token

    tok = "a" * 64
    got, host = _launch_url_token(
        "https://gc.tf-api-abc.com/v8/launch?auth=short&token=" + tok)
    assert got == tok
    assert host == "tf-api-abc.com"


def test_launch_url_token_rejects_short_game_launch_ticket():
    from oddsarb.betting.harvest import _launch_url_token

    # theone2 的 launch?token=TFG-... 只是游戏启动票据，不是 API token
    assert _launch_url_token(
        "https://gc.9wwu88.com/v8/launch?token=TFG-abc123") == ("", "")
