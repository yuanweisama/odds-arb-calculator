"""解析站点下单接口的响应/错误。

解析顺序是从参考实现反汇编出来的（`app.clients.yvqi4n.place_bet`）：

    success  = status_code in (200, 201) and 响应里能取到 'id'
    msg      = j['message'] or j['detail'] or j['error'] or j['errors']
               都取不到就退回 r.text[:300]
    failed   = "站点拒绝(HTTP %d): %s"

关键点是：**错误有多种形态**，不能只认一种：

    {"errors": "Market closed"}                    ← 字符串
    {"errors": {"amount": ["below minimum"]}}      ← 对象（字段 → 原因列表）
    {"detail": "Odds changed"}                     ← 另一种键名
    {"message": "..."}
    <html>...</html>                               ← 根本不是 JSON（502/403 常见）

`parse_site_response()` 把它们统一成 `SiteResponse`，字段错误单独摊平出来。
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Mapping

# 站点用过的消息键，按反汇编里的顺序
MSG_KEYS = ("message", "detail", "error", "errors")
TEXT_LIMIT = 300


@dataclass
class SiteResponse:
    """一次下单响应的归一化视图。"""

    status: int
    ok: bool
    msg: str = ""
    field_errors: dict[str, list[str]] = field(default_factory=dict)
    bet_id: Any = None
    raw: dict = field(default_factory=dict)
    is_json: bool = True

    def to_dict(self) -> dict:
        return {
            "status": self.status,
            "ok": self.ok,
            "msg": self.msg,
            "field_errors": self.field_errors,
            "bet_id": self.bet_id,
            "is_json": self.is_json,
        }

    def explain(self) -> str:
        """给人看的一句话。"""
        if self.ok:
            return "成功，单号 %s" % (self.bet_id,)
        bits = []
        if self.status == 0:
            bits.append("请求没发出去（网络/代理问题）")
        elif not self.is_json:
            bits.append("响应不是 JSON（可能被 WAF 拦了）")
        if self.field_errors:
            bits.append("字段错误: " + "; ".join(
                "%s=%s" % (k, "/".join(v)) for k, v in self.field_errors.items()))
        elif self.msg:
            bits.append(self.msg)
        return "HTTP %d —— %s" % (self.status, " | ".join(bits) or "无详细信息")


def _flatten(value: Any) -> dict[str, list[str]]:
    """把各种错误结构摊平成 {字段: [原因...]}。

    能处理：
        {"amount": ["too small"]}
        {"amount": "too small"}
        {"market_id": {"0": ["invalid"]}}
        ["a", "b"]
    """
    out: dict[str, list[str]] = {}
    if isinstance(value, Mapping):
        for k, v in value.items():
            out[str(k)] = _to_str_list(v)
    elif isinstance(value, (list, tuple)):
        out["_"] = _to_str_list(value)
    elif value not in (None, ""):
        out["_"] = [str(value)]
    return out


def _to_str_list(v: Any) -> list[str]:
    if isinstance(v, (list, tuple)):
        return [str(x) for x in v]
    if isinstance(v, Mapping):
        # 嵌套一层（如 {"amount": {"min": ["too small"]}}）
        return ["%s: %s" % (k, _to_str_list(x)) for k, x in v.items()]
    return [str(v)]


def parse_site_response(status: int, payload: Any = None, text: str = "") -> SiteResponse:
    """把 (状态码, json, 原始文本) 解析成 SiteResponse。

    >>> r = parse_site_response(400, {"errors": {"amount": ["below minimum"]}})
    >>> r.ok, r.field_errors
    (False, {'amount': ['below minimum']})
    >>> r.msg
    'below minimum'
    """
    is_json = isinstance(payload, (dict, list))
    data = payload if isinstance(payload, dict) else {}
    # 站点把单号放顶层 'id'（反汇编 line 171）；沙盒/某些镜像会包一层 'value'
    value = data.get("value") if isinstance(data.get("value"), dict) else {}
    bet_id = data.get("id") or data.get("bet_id") or value.get("bet_id")
    ok = status in (200, 201) and (bet_id is not None or data.get("code") == 0)

    if ok:
        return SiteResponse(status=status, ok=True, bet_id=bet_id,
                            raw=data, is_json=is_json)

    msg = ""
    field_errors: dict[str, list[str]] = {}
    for key in MSG_KEYS:
        v = data.get(key)
        if v in (None, "", [], {}):
            continue
        if isinstance(v, (dict, list)):
            field_errors = _flatten(v)
        msg = _to_str_list(v)[0] if not isinstance(v, dict) else "; ".join(
            "%s=%s" % (k, "/".join(vv)) for k, vv in _flatten(v).items())
        break

    if not msg and not field_errors:
        snippet = " ".join((text or "")[:TEXT_LIMIT].split())
        # HTML 错误页只留标题，别把整页塞进消息
        if snippet.startswith("<"):
            import re as _re
            m = (_re.search(r"<title>(.*?)</title>", snippet, _re.I | _re.S)
                 or _re.search(r"<h1>(.*?)</h1>", snippet, _re.I | _re.S))
            snippet = m.group(1).strip() if m else "HTML 错误页"
        msg = snippet or ("HTTP %d" % status)

    return SiteResponse(status=status, ok=False, msg=msg,
                        field_errors=field_errors, raw=data, is_json=is_json)


def failure_reason(resp: SiteResponse) -> str:
    """复刻参考实现的 `"站点拒绝(HTTP %d): %s"` 文案。"""
    return "站点拒绝(HTTP %d): %s" % (resp.status, resp.msg)
