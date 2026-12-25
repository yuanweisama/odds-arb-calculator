"""查真实账号的投注记录 / 结算结果（只读）。

站点接口（doowhite 系，走行情域 `api-v4.*`）：

- 未结算 / 当前注单::

    GET /api/v8/transactions/?transaction_type=current&timing=all&page=1&page_size=20

- 已结算历史（必须带 from_date / to_date，格式 YYYY-MM-DD）::

    GET /api/v8/transactions/?transaction_type=history&from_date=...&to_date=...

返回的 `results` 每项是一张注单（`ticket_num`、`amount`、`member_odds`、
`earnings`、`result_status`、`tickets[]`）。`result_status` 实测有
`pending` / `loss`；赢 / 走水 / 半赢半输按常见值一并兼容。

这里只做查询和归一化，不改任何注单，也不打印 token。
"""

from __future__ import annotations

import datetime as _dt
import json
import os
import threading
import time
from pathlib import Path
from typing import Any

import httpx

from ..sources.doowhite import tf_auth

_PENDING = {"pending", "open", "unsettled", "waiting"}
_WIN = {"win", "won", "winning"}
_LOSS = {"loss", "lose", "lost", "losing"}
_VOID = {"void", "cancelled", "canceled", "refund", "refunded", "push", "draw"}
_HALF_WIN = {"half_win", "halfwin", "half-won", "half_won"}
_HALF_LOSS = {"half_loss", "halfloss", "half-lost", "half_lost"}
_CASHOUT = {"cash_out", "cashout", "cashed_out"}


def _f(v: Any) -> float:
    try:
        return float(v)
    except (TypeError, ValueError):
        return 0.0


def _net_profit(status: str, amount: float, odds: float,
                earnings: float | None = None) -> float | None:
    """按结算状态算净盈亏（正=赚，负=亏，0=走水）。未结算返回 None。"""
    st = (status or "").strip().lower()
    if st in _PENDING or not st:
        return None
    if st in _WIN:
        if odds > 1:
            return round(amount * (odds - 1.0), 2)
        return round((earnings or 0.0), 2)
    if st in _LOSS:
        return round(-amount, 2)
    if st in _VOID:
        return 0.0
    if st in _HALF_WIN:
        return round(amount * (odds - 1.0) / 2.0, 2) if odds > 1 else 0.0
    if st in _HALF_LOSS:
        return round(-amount / 2.0, 2)
    if st in _CASHOUT:
        return round(earnings or 0.0, 2)
    return None


def normalize_ticket(raw: dict[str, Any]) -> dict[str, Any]:
    """把站点的一张注单压成面板要用的字段。"""
    amount = _f(raw.get("amount"))
    odds = _f(raw.get("member_odds") or raw.get("euro_odds"))
    status = str(raw.get("result_status") or "").strip().lower()
    earnings_raw = raw.get("earnings")
    earnings = _f(earnings_raw) if earnings_raw not in (None, "") else None
    legs = raw.get("tickets") or []
    leg = legs[0] if legs and isinstance(legs[0], dict) else {}
    net = _net_profit(status, amount, odds, earnings)
    return {
        "ticket_num": str(raw.get("ticket_num") or ""),
        "result_status": status or "pending",
        "settled": net is not None,
        "net_profit": net,
        "amount": amount,
        "member_odds": odds,
        "earnings": earnings,
        "currency": str(raw.get("currency") or "THB"),
        "event_name": str(leg.get("event_name") or ""),
        "selection": str((leg.get("selection") or {}).get("name") or "")
        if isinstance(leg.get("selection"), dict) else "",
        "market": str(leg.get("game_market_name") or ""),
        "handicap": str(leg.get("handicap") or ""),
        "result_value": str(leg.get("result_value") or ""),
        "event_date": str(leg.get("event_date") or ""),
        "date_created": str(raw.get("date_created") or ""),
    }


def _headers(acc) -> dict[str, str]:
    tok = acc.token
    api = (acc.api_url or "").rstrip("/")
    host = api.split("://", 1)[-1]
    origin = "https://gc." + host.replace("api.", "", 1)
    h = {
        "Authorization": "Token " + tok,
        "accept": "application/json, text/plain, */*",
        "accept-language": "th",
        "origin": origin,
        "referer": origin + "/",
        "user-agent": ("Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
                       "(KHTML, like Gecko) Chrome/159.0.0.0 Safari/537.36"),
    }
    sig = tf_auth(tok)
    if sig:
        h["TF-Authorization"] = sig
    if getattr(acc, "public_token", ""):
        h["public-token"] = acc.public_token
    return h


def _v4_base(api_url: str) -> str:
    base = (api_url or "").rstrip("/")
    if "://api." in base:
        return base.replace("://api.", "://api-v4.", 1)
    if "://api-v4." in base:
        return base
    return base


def _get_pages(client: httpx.Client, base: str, params: dict[str, Any],
               headers: dict[str, str], max_pages: int = 5) -> list[dict]:
    out: list[dict] = []
    page = 1
    while page <= max_pages:
        q = dict(params)
        q["page"] = page
        r = client.get(base + "/api/v8/transactions/", params=q, headers=headers)
        if r.status_code in (401, 403):
            raise PermissionError("token 失效或无权限（HTTP %d）" % r.status_code)
        if r.status_code != 200:
            raise RuntimeError("HTTP %d: %s" % (r.status_code, r.text[:120]))
        data = r.json() if r.text[:1] in ("{", "[") else {}
        rows = data.get("results") if isinstance(data, dict) else data
        if not isinstance(rows, list):
            break
        out.extend(x for x in rows if isinstance(x, dict))
        if not (isinstance(data, dict) and data.get("next")):
            break
        page += 1
    return out


class SettlementCache:
    """查询成功的已结算注单结果，按 ticket_num 落盘保留。

    只有 `settled=True` 的结果才缓存；待结算注单仍以站点实时查询为准，
    避免过期的 pending 缓存一直影响面板展示和结算调度。
    后续站点查询失败、超过历史查询窗口时，直接复用这里保留的结果。
    """

    def __init__(self, path: str | Path) -> None:
        self.path = Path(path)
        self._lock = threading.Lock()
        self._tickets: dict[str, dict] = {}
        self._tickets = self._load()

    def _load(self) -> dict[str, dict]:
        try:
            data = json.loads(self.path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return {}
        rows = data.get("tickets") if isinstance(data, dict) else None
        if not isinstance(rows, dict):
            return {}
        return {str(k): dict(v) for k, v in rows.items()
                if k and isinstance(v, dict) and v.get("settled")}

    def _save_locked(self) -> None:
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            payload = {
                "version": 1,
                "updated_at": time.strftime("%Y-%m-%d %H:%M:%S"),
                "tickets": self._tickets,
            }
            tmp = self.path.with_name(self.path.name + ".tmp")
            tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=2),
                           encoding="utf-8")
            try:
                os.chmod(tmp, 0o600)
            except OSError:
                pass
            os.replace(tmp, self.path)
        except OSError:
            # 落盘失败不影响本次查询展示，内存里仍保留
            pass

    def all(self) -> dict[str, dict]:
        with self._lock:
            return {k: dict(v) for k, v in self._tickets.items()}

    def update(self, rows: dict[str, dict]) -> dict[str, dict]:
        """合并一次成功查询的注单：只收已结算结果，变化时原子落盘。"""
        settled: dict[str, dict] = {}
        for k, v in (rows or {}).items():
            if not k or not isinstance(v, dict) or not v.get("settled"):
                continue
            settled[str(k)] = dict(v)
        with self._lock:
            changed = False
            for k, v in settled.items():
                if self._tickets.get(k) != v:
                    self._tickets[k] = v
                    changed = True
            if changed:
                self._save_locked()
            return {k: dict(v) for k, v in self._tickets.items()}


def fetch_tickets(acc, *, days: int = 30, timeout: float = 15.0) -> dict[str, dict]:
    """查一个真实账号的当前 + 已结算注单，返回 {ticket_num: 归一化记录}。

    任何网络/权限错误抛异常，由调用方决定怎么提示。
    """
    if not getattr(acc, "token", ""):
        raise RuntimeError("账号没有 token")
    base = _v4_base(acc.api_url or "")
    if not base:
        raise RuntimeError("账号没有 api_url")
    headers = _headers(acc)
    today = _dt.date.today()
    start = today - _dt.timedelta(days=max(1, int(days)))
    common = {"timing": "all", "page_size": 100, "timezone": "Asia/Bangkok",
              "lang": "th"}
    out: dict[str, dict] = {}
    with httpx.Client(proxy=acc.proxy or None, timeout=timeout,
                      trust_env=False) as c:
        for params in (
            dict(common, transaction_type="current"),
            dict(common, transaction_type="history",
                 from_date=start.isoformat(), to_date=today.isoformat()),
        ):
            for raw in _get_pages(c, base, params, headers):
                row = normalize_ticket(raw)
                if row["ticket_num"]:
                    out[row["ticket_num"]] = row
    return out
