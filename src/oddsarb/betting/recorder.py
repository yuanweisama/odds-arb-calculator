"""下单请求/响应录制器：把真实反馈完整落盘，供事后分析。

为什么需要
----------
之前所有错误形态都是从反汇编里**猜**出来的。真实站点的响应字段、
错误措辞、边界条件，只有真打一次才知道。这个模块负责把每次请求
和响应**原样**记下来，包括：

- 请求：方法、URL、头（token 打码）、body
- 响应：状态码、头、原始 body（不截断）
- 上下文：账号、出口、耗时、时间戳

产物是 JSONL（一行一条），方便 `tools/analyze_bets.py` 统计。

两种用法
--------
1. **原始流量**（`BetRecord`）：请求头/体 + 响应头/体，原样留证。
2. **成交明细**（`place` 时顺手写一条 `kind=order` 的 `BetRecord`）：
   账号、盘口、选择、赔率、注额、账面（赢多少 / EV / 对冲注额 / 锁定利润）、
   出口 IP、线程、耗时、单号或失败原因。
   面板「下单记录」和 `tools/show_bets.py` 都读这一份，重启不丢。

边界
----
- 只**记录**，不做任何决策，也不重放
- token 和密码在落盘前打码
- 默认写到 `data/bet_records/`，不进 git
"""

from __future__ import annotations

import json
import os
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

# 需要打码的头（小写）
SECRET_HEADERS = ("authorization", "x-api-key", "tf-authorization", "public-token",
                  "cookie", "set-cookie")

# 落盘请求体时也要脱敏的字段名（真实账号本地模拟会附带完整账号信息）
SECRET_BODY_KEYS = frozenset({
    "token", "password", "public_token", "public-token", "authorization",
    "tf-authorization", "cookie", "set-cookie", "secret",
})


def _redact_body(value: Any) -> Any:
    """递归脱敏请求体里的 token / 密码等，保留其余真实信息。"""
    if isinstance(value, dict):
        out: dict = {}
        for k, v in value.items():
            if str(k).lower() in SECRET_BODY_KEYS:
                out[k] = "***"
            else:
                out[k] = _redact_body(v)
        return out
    if isinstance(value, list):
        return [_redact_body(v) for v in value]
    return value


def _mask(value: str, keep: int = 6) -> str:
    """保留前 keep 位和后 4 位，中间打码。短值全打码。"""
    if not value:
        return ""
    if len(value) <= keep + 4:
        return "*" * len(value)
    return value[:keep] + "…" + value[-4:]


def _clean_headers(headers: Any) -> dict[str, str]:
    out: dict[str, str] = {}
    try:
        items = headers.items() if hasattr(headers, "items") else headers
        for k, v in items:
            kl = str(k).lower()
            if kl in SECRET_HEADERS:
                out[str(k)] = _mask(str(v))
            else:
                out[str(k)] = str(v)
    except Exception:
        pass
    return out


@dataclass
class BetRecord:
    """一条完整的下单交互记录。

    `kind` 区分两种行：
      - `raw`   原始 HTTP 流量（capture_bets 用）
      - `order` 一次下单的成交明细（面板下单时自动写）
    """

    ts: float = field(default_factory=time.time)
    kind: str = "raw"
    account: str = ""
    method: str = "POST"
    url: str = ""
    request_headers: dict[str, str] = field(default_factory=dict)
    request_body: Any = None
    status: int = 0
    response_headers: dict[str, str] = field(default_factory=dict)
    response_body: Any = None
    response_text: str = ""
    latency_ms: float = 0.0
    proxy: str = ""
    thread: str = ""
    # 解析结果（由调用方填）
    parsed_ok: bool = False
    parsed_msg: str = ""
    parsed_field_errors: dict = field(default_factory=dict)
    is_json: bool = True
    error: str = ""
    # 下单明细（kind == "order" 时填）
    detail: dict = field(default_factory=dict)

    def to_dict(self) -> dict:
        return {
            "ts": round(self.ts, 3),
            "time": time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(self.ts)),
            "kind": self.kind,
            "account": self.account,
            "method": self.method,
            "url": self.url,
            "request_headers": self.request_headers,
            "request_body": self.request_body,
            "status": self.status,
            "response_headers": self.response_headers,
            "response_body": self.response_body,
            "response_text": self.response_text,
            "latency_ms": round(self.latency_ms, 1),
            "proxy": self.proxy,
            "thread": self.thread,
            "parsed_ok": self.parsed_ok,
            "parsed_msg": self.parsed_msg,
            "parsed_field_errors": self.parsed_field_errors,
            "is_json": self.is_json,
            "error": self.error,
            "detail": self.detail or {},
        }


class Recorder:
    """线程安全的 JSONL 追加写入器。

    `enabled=False` 时所有调用是空操作 —— 沙盒测试不落盘。
    """

    def __init__(self, path: str | Path | None = None, enabled: bool = True) -> None:
        self.path = Path(path) if path else Path("data/bet_records/bets.jsonl")
        self.enabled = enabled
        self._lock = threading.Lock()
        if self.enabled:
            try:
                self.path.parent.mkdir(parents=True, exist_ok=True)
            except OSError:
                self.enabled = False
        self._count = 0

    @property
    def count(self) -> int:
        return self._count

    def write(self, rec: BetRecord) -> None:
        if not self.enabled:
            return
        # 响应头里可能有 set-cookie，也要打码
        rec.response_headers = _clean_headers(rec.response_headers)
        rec.request_headers = _clean_headers(rec.request_headers)
        line = json.dumps(rec.to_dict(), ensure_ascii=False, default=str)
        with self._lock:
            try:
                with self.path.open("a", encoding="utf-8") as f:
                    f.write(line + "\n")
                self._count += 1
            except OSError:
                pass

    def tail(self, n: int = 20) -> list[dict]:
        """读最近 n 条（面板展示用）。"""
        if not self.path.exists():
            return []
        try:
            lines = self.path.read_text(encoding="utf-8").splitlines()
        except OSError:
            return []
        out = []
        for ln in lines[-n:]:
            try:
                out.append(json.loads(ln))
            except json.JSONDecodeError:
                continue
        return out

    # ------------------------------------------------------------ 下单明细

    def orders(self, limit: int = 200, *, account: str = "",
               only_failed: bool = False, only_ok: bool = False) -> list[dict]:
        """只要 `kind == "order"` 的行，按时间从新到旧。

        面板的「下单记录」、`tools/show_bets.py`、`/api/bet/records` 都走这里，
        保证三处看到的是同一份数据（都来自 JSONL，不是内存 list）。
        """
        return [r for r in reversed(self.tail(max(limit, 1) * 4))
                if r.get("kind") == "order"
                and (not account or r.get("account") == account)
                and (not only_failed or not r.get("parsed_ok"))
                and (not only_ok or bool(r.get("parsed_ok")))][:limit]

    def delete(self, ts: float) -> bool:
        """删除单条 `kind=order` 记录（按原始落盘 ts 精确匹配）。

        重写 JSONL 时用临时文件 + os.replace，避免写一半把整份记录弄坏。
        找不到返回 False；不抛异常。
        """
        if not self.enabled:
            return False
        with self._lock:
            try:
                if not self.path.exists():
                    return False
                lines = self.path.read_text(encoding="utf-8").splitlines()
            except OSError:
                return False
            kept: list[str] = []
            removed = False
            for ln in lines:
                if not ln.strip():
                    continue
                try:
                    rec = json.loads(ln)
                except json.JSONDecodeError:
                    kept.append(ln)
                    continue
                if (not removed and rec.get("kind") == "order"
                        and abs(float(rec.get("ts") or 0.0) - float(ts or 0.0)) <= 1e-6):
                    removed = True
                    continue
                kept.append(ln)
            if not removed:
                return False
            try:
                tmp = self.path.with_suffix(self.path.suffix + ".tmp")
                tmp.write_text("\n".join(kept) + ("\n" if kept else ""),
                               encoding="utf-8")
                os.replace(tmp, self.path)
            except OSError:
                return False
            self._count = max(0, self._count - 1)
            return True

    def summary(self) -> dict:
        """下单记录的小结：总笔数 / 成功 / 失败 / 已锁利润合计。"""
        rows = self.orders(limit=100000)
        ok = [r for r in rows if r.get("parsed_ok")]
        locked = 0.0
        for r in ok:
            try:
                locked += float((r.get("detail") or {}).get("hedge_profit") or 0.0)
            except (TypeError, ValueError):
                pass
        return {
            "path": str(self.path),
            "exists": self.path.exists(),
            "orders": len(rows),
            "ok": len(ok),
            "failed": len(rows) - len(ok),
            "locked_profit": round(locked, 2),
            "last_ts": rows[0]["ts"] if rows else None,
        }


def record_from_result(result: Any, *, request_body: dict | None = None,
                       url: str = "") -> BetRecord:
    """把一次 `BetResult` 转成可落盘的 `BetRecord(kind="order")`。

    只取"事后对账用得上"的字段：谁、在哪、下了什么、多少钱、什么结果、
    出口是谁。不写密码，不写完整 token（`proxy` 已经是 host:port）。
    """
    parsed = getattr(result, "parsed", None)
    body = getattr(result, "body", None)
    status = int(getattr(result, "status", 0) or 0)
    bet_id = getattr(parsed, "bet_id", None)
    return BetRecord(
        kind="order",
        account=str(getattr(result, "account", "") or ""),
        method="POST",
        url=url,
        request_body=_redact_body(request_body or {}),
        status=status,
        response_body=body if isinstance(body, dict) else {},
        latency_ms=float(getattr(result, "latency_ms", 0.0) or 0.0),
        proxy=str(getattr(result, "proxy", "") or ""),
        thread=str(getattr(result, "thread", "") or ""),
        parsed_ok=bool(getattr(result, "ok", False)),
        parsed_msg=str(getattr(result, "msg", "") or ""),
        parsed_field_errors=getattr(parsed, "field_errors", {}) or {},
        is_json=bool(getattr(parsed, "is_json", True)),
        detail={
            "bet_id": bet_id,
            "explain": (parsed.explain() if parsed is not None else
                        str(getattr(result, "msg", "") or "")),
            "stake": getattr(result, "stake", 0.0),
            "odds": getattr(result, "odds", 0.0),
            "win_return": getattr(result, "win_return", 0.0),
            "win_profit": getattr(result, "win_profit", 0.0),
            "ev": getattr(result, "ev", 0.0),
            "ev_pct": getattr(result, "ev_pct", 0.0),
            "hedge_stake": getattr(result, "hedge_stake", 0.0),
            "hedge_profit": getattr(result, "hedge_profit", 0.0),
            "hedge_margin_pct": getattr(result, "hedge_margin_pct", 0.0),
            "sandbox": True,     # 由 BettingPool._record 按账号覆盖
            "book": "",
            "real": False,
        },
    )


def host_of(url: str) -> str:
    return (urlsplit(url).hostname or "").lower()
