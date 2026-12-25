"""抓 token 工具（tools/get_token.py）的纯逻辑测试：不启动浏览器、不联网。"""

from __future__ import annotations

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "tools"))

import get_token  # noqa: E402

TOK_A = "0002" + "ab" * 60
TOK_B = "0002" + "cd" * 80


def _event(token: str, path: str, host: str = "api.yvqi4n.com") -> str:
    return ('{"params":{"request_headers":{"headers":["accept: application/json",'
            '"Authorization: Token %s"],"line":"GET %s HTTP/1.1"},'
            '"url":"https://%s%s"}}' % (token, path, host, path))


def test_extract_prefers_game_client():
    text = _event(TOK_B, "/api/v8/events/featured") + _event(TOK_A, "/api/game-client/v8/single-bet/")
    token, host = get_token.extract(text)
    assert token == TOK_A
    assert host == "https://api.yvqi4n.com"


def test_extract_falls_back_to_first_when_no_game_client():
    text = _event(TOK_B, "/api/v8/events/featured")
    token, host = get_token.extract(text)
    assert token == TOK_B
    assert "api.yvqi4n.com" in host


def test_extract_falls_back_to_any_token():
    """没有 "Authorization: " 前缀时，退回宽松的 Token <120+ hex>。"""
    text = 'noise "Token %s" more noise' % ("0002" + "ef" * 70)
    token, _host = get_token.extract(text)
    assert token.startswith("0002")


def test_extract_nothing():
    assert get_token.extract("nothing here") == ("", "")


def test_extract_does_not_cross_into_next_event():
    """当前 token 后面紧跟的下一条事件里的 game-client 不能算到它头上。"""
    text = _event(TOK_B, "/api/v8/events/featured") + _event(TOK_A, "/api/game-client/v8/x")
    cut = text.find('"headers":[')
    assert cut > 0
    token, _ = get_token.extract(text[:cut] + "]}")
    assert token != TOK_A


def test_tail_reads_only_new_bytes(tmp_path: Path):
    p = tmp_path / "netlog.json"
    p.write_text("aaaa", encoding="utf-8")
    tail = get_token._Tail(p, overlap=2)
    assert tail.read_new() == "aaaa"
    assert tail.read_new() == ""            # 没有新内容

    with p.open("a", encoding="utf-8") as f:
        f.write("bbbb")
    assert tail.read_new().endswith("bbbb")
    assert tail.read_new() == ""


def test_mask_never_prints_full_token():
    masked = get_token._mask(TOK_A)
    assert TOK_A not in masked
    assert str(len(TOK_A)) in masked


def test_write_secret_is_0600(tmp_path: Path):
    out = tmp_path / "sub" / "token"
    get_token._write_secret(out, TOK_A)
    assert out.read_text(encoding="utf-8").strip() == TOK_A
    assert (out.stat().st_mode & 0o777) == 0o600


def test_find_browser_explicit_missing():
    assert get_token.find_browser("/nonexistent/chrome") is None


def test_dump_api_endpoints_hides_token():
    text = ('"url":"https://api-v4.tf-api-76hi.com/api/v8/events/featured?lang=en&page=1" '
            '"url":"wss://ws.tf-api-76hi.com/ws/game-client/v8/events/?auth_token=%s&combo=false" '
            '"url":"https://cdn.example.com/x.js"' % TOK_A)
    out = get_token.dump_api_endpoints(text)
    assert any("api-v4.tf-api-76hi.com/api/v8/events/featured" in u for u in out)
    assert any(u.startswith("wss://ws.tf-api-76hi.com/ws/game-client") for u in out)
    assert not any(TOK_A in u for u in out), "token 不能出现在输出里"
    assert not any("cdn.example.com" in u for u in out), "只关心 api/ws/gc 域名"


def test_dump_api_endpoints_dedupes():
    text = '"url":"https://api.x.com/a" ' * 5
    assert get_token.dump_api_endpoints(text) == ["https://api.x.com/a"]
