"""PS3838（平博亚洲站）账号行情接口。

和 Pinnacle 的 Arcadia **guest** 接口相比，PS3838 官网前端用的是
`/sports-service/sv/compact/events`：

    GET https://www.ps3838.com/sports-service/sv/compact/events?sp=12&...
    Cookie: JSESSIONID / _sig / _apt / dp3xj ...

- 未登录也能访问（访客赔率有延迟，返回的赛事/盘口结构一样）；
- 登录后带 Cookie 请求，拿到的是账号看到的实时赔率；
- 返回的是压缩数组（字段靠下标），不是 Arcadia 的对象数组，
  所以单独放一个解析器，输出和 `pinnacle.build_events()` 相同的
  `Event` / `Market` / `Outcome`，上层引擎不用区分数据来源。

注意：账号密码、Cookie 都不写日志、不进仓库；会话只落在
`~/.dsh/<账号>_ps3838_session.json`（600）。
"""

from __future__ import annotations

import json
import os
import re
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Optional

from ..games import game_norm
from ..models import (
    MARKET_MAP_HANDICAP,
    MARKET_MAP_ML,
    MARKET_MAP_TOTAL,
    MARKET_MATCH_HANDICAP,
    MARKET_MATCH_ML,
    MARKET_MATCH_TOTAL,
    Event,
    Market,
    Outcome,
)
from .doowhite import event_status

DEFAULT_BASE_URL = "https://www.ps3838.com"
DEFAULT_REFERER = "https://www.ps3838.com/en/sports/e-sports"
DEFAULT_USER_AGENT = (
    "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/131.0 Safari/537.36"
)

# 账号会话文件：~/.dsh/<账号>_ps3838_session.json
SESSION_SUFFIX = "_ps3838_session.json"

# PS3838 登录态是 header-based：localStorage 里的 token / x-app-data / v-hucode
# 会作为请求头带上（Cookie 只是辅助）。只允许保存这些白名单头，避免把任意
# 东西写进会话文件。
AUTH_HEADER_NAMES = (
    "X-Browser-Session-Id",
    "X-Custid",
    "X-U",
    "X-SLID",
    "X-Lcu",
    "x-app-data",
    "v-hucode",
)
_AUTH_HEADER_LOWER = {h.lower(): h for h in AUTH_HEADER_NAMES}


def safe_account_name(name: str) -> str:
    return re.sub(r"[^A-Za-z0-9_.-]+", "_", str(name or "").strip()) or "default"


def session_path(account_name: str) -> Path:
    return Path.home() / ".dsh" / (safe_account_name(account_name) + SESSION_SUFFIX)


def clean_auth_headers(headers: dict[str, Any] | None) -> dict[str, str]:
    """只保留白名单里的 PS3838 登录请求头（值转字符串）。"""
    out: dict[str, str] = {}
    for k, v in (headers or {}).items():
        canon = _AUTH_HEADER_LOWER.get(str(k).strip().lower())
        if not canon or v is None:
            continue
        sv = str(v).strip()
        if sv:
            out[canon] = sv
    return out


def save_session_cookies(account_name: str, cookies: list[dict[str, Any]],
                         headers: dict[str, Any] | None = None) -> Path:
    """把浏览器里的 PS3838 会话（Cookie + 登录头）存到 ~/.dsh（600）。

    只保留发请求需要的字段；不写日志。返回落盘路径。
    """
    path = session_path(account_name)
    keep = []
    for c in cookies or []:
        if not isinstance(c, dict):
            continue
        name = str(c.get("name") or "")
        value = str(c.get("value") or "")
        domain = str(c.get("domain") or "")
        if not name or "ps3838" not in domain.lower():
            continue
        keep.append({
            "name": name,
            "value": value,
            "domain": domain,
            "path": str(c.get("path") or "/"),
        })
    data = {
        "account": str(account_name or ""),
        "saved_at": time.time(),
        "cookies": keep,
        "headers": clean_auth_headers(headers),
    }
    path.parent.mkdir(parents=True, exist_ok=True)
    try:
        path.parent.chmod(0o700)
    except OSError:
        pass
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
    try:
        tmp.chmod(0o600)
    except OSError:
        pass
    os.replace(tmp, path)
    return path


def load_session(path_or_name: str | Path | None) -> dict[str, Any]:
    """读会话文件，返回 {"cookies": [...], "headers": {...}}。

    入参可以是账号名或路径；不存在/损坏返回空结构。
    """
    empty = {"cookies": [], "headers": {}}
    if not path_or_name:
        return empty
    p = Path(str(path_or_name)).expanduser()
    if not p.exists() and not str(p).endswith(SESSION_SUFFIX):
        p = session_path(str(path_or_name))
    try:
        data = json.loads(p.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return empty
    if not isinstance(data, dict):
        return empty
    cookies = data.get("cookies")
    out_c = [c for c in cookies if isinstance(c, dict) and c.get("name")] \
        if isinstance(cookies, list) else []
    headers = clean_auth_headers(data.get("headers"))
    return {"cookies": out_c, "headers": headers}


def load_session_cookies(path_or_name: str | Path | None) -> list[dict[str, Any]]:
    return load_session(path_or_name)["cookies"]


def load_session_headers(path_or_name: str | Path | None) -> dict[str, str]:
    return load_session(path_or_name)["headers"]


def session_mtime(path: str | Path | None) -> float:
    if not path:
        return 0.0
    p = Path(str(path)).expanduser()
    try:
        return p.stat().st_mtime
    except OSError:
        return 0.0


def compact_events_params(sport_id: int = 12, now_ms: int | None = None) -> dict[str, str]:
    """PS3838 官网 compact/events 的查询参数（照抄前端请求）。"""
    return {
        "btg": "1",
        "c": "",
        "cl": "3",
        "d": "",
        "ec": "",
        "ev": "",
        "g": "",
        "hle": "false",
        "ic": "false",
        "ice": "false",
        "inl": "false",
        "l": "3",
        "lang": "",
        "lg": "",
        "lv": "0",
        "me": "0",
        "me01": "",
        # mk=3 = ALL（0 仅 Early、1 Today、2 Live）；只取 0 会漏掉今天和滚球
        "mk": "3",
        "more": "false",
        "o": "1",
        "ot": "1",
        "pa": "0",
        "pimo": "",
        "pn": "-1",
        "pv": "1",
        "ru": "",
        "sp": str(int(sport_id)),
        "tm": "0",
        "v": "0",
        "locale": "en_US",
        "_": str(int(now_ms if now_ms is not None else time.time() * 1000)),
        "withCredentials": "true",
    }


# ---------------------------------------------------------------- 解析
#
# 压缩数组字段表（从前端 bundle 里核对过）：
#   event: 0 id, 1 homeName, 2 awayName, 4 time(ms), 5 running, 6 live,
#          8 periods{period: periodArray}, 17 eventStatus, 28 parentId
#   periodArray: 0 spreads[], 1 totals[], 2 moneyline, 3 periodNumber,
#                11 status
#   spread line: 0 awaySpread, 1 homeSpread, 2 handicap, 3 homeOdds,
#                4 awayOdds, 5 homeFav, 6 awayFav, 7 id
#   total line:  0 handicap, 1 points, 2 overOdds, 3 underOdds, 4 id
#   moneyline:   0 awayOdds, 1 homeOdds, 2 drawOdds, 3 id  ← 客队在前！


def _num(v: Any) -> Optional[float]:
    if v is None or v == "":
        return None
    try:
        return float(v)
    except (TypeError, ValueError):
        return None


def _dec(v: Any) -> float:
    """PS3838 给的是十进制字符串（"2.020"），转 float；无效返回 0。"""
    f = _num(v)
    if f is None or f <= 1.0:
        return 0.0
    return f


def _parse_iso_ms(v: Any) -> Optional[datetime]:
    ms = _num(v)
    if ms is None or ms <= 0:
        return None
    try:
        return datetime.fromtimestamp(ms / 1000.0, tz=timezone.utc)
    except (OverflowError, OSError, ValueError):
        return None


def _market_types(period_num: int) -> tuple[str, str, str]:
    if period_num > 0:
        return MARKET_MAP_ML, MARKET_MAP_HANDICAP, MARKET_MAP_TOTAL
    return MARKET_MATCH_ML, MARKET_MATCH_HANDICAP, MARKET_MATCH_TOTAL


def _parse_period(period: Any, period_num: int, home: str, away: str,
                  event_id: str) -> list[Market]:
    if not isinstance(period, list) or len(period) < 3:
        return []
    spreads = period[0] if isinstance(period[0], list) else []
    totals = period[1] if isinstance(period[1], list) else []
    ml = period[2] if isinstance(period[2], list) else None

    mt_ml, mt_hdp, mt_tot = _market_types(period_num)
    map_idx = period_num if period_num > 0 else None
    out: list[Market] = []

    # 胜负：数组顺序是 [客队赔率, 主队赔率, 平局赔率, id]
    if ml and len(ml) >= 2:
        away_odds = _dec(ml[0])
        home_odds = _dec(ml[1])
        if home_odds > 1.0 and away_odds > 1.0:
            mid = ml[3] if len(ml) > 3 and ml[3] not in (None, "") else None
            out.append(Market(
                market_type=mt_ml,
                name="moneyline",
                outcomes=(
                    Outcome("home", str(home), home_odds),
                    Outcome("away", str(away), away_odds),
                ),
                line=None,
                map_index=map_idx,
                market_id=str(mid) if mid is not None else None,
            ))

    # 让分：[awaySpread, homeSpread, handicap, homeOdds, awayOdds, ..., id]
    for row in spreads:
        if not isinstance(row, list) or len(row) < 5:
            continue
        away_line = _num(row[0])
        home_line = _num(row[1])
        home_odds = _dec(row[3])
        away_odds = _dec(row[4])
        if home_line is None or home_odds <= 1.0 or away_odds <= 1.0:
            continue
        if away_line is None:
            away_line = -home_line
        mid = row[7] if len(row) > 7 and row[7] not in (None, "") else None
        out.append(Market(
            market_type=mt_hdp,
            name="spread",
            outcomes=(
                Outcome("home", "%s %+g" % (home, home_line), home_odds),
                Outcome("away", "%s %+g" % (away, away_line), away_odds),
            ),
            line=home_line,
            map_index=map_idx,
            market_id=str(mid) if mid is not None else None,
        ))

    # 大小：[handicap, points, overOdds, underOdds, id]
    for row in totals:
        if not isinstance(row, list) or len(row) < 4:
            continue
        line = _num(row[1])
        over_odds = _dec(row[2])
        under_odds = _dec(row[3])
        if line is None or over_odds <= 1.0 or under_odds <= 1.0:
            continue
        mid = row[4] if len(row) > 4 and row[4] not in (None, "") else None
        out.append(Market(
            market_type=mt_tot,
            name="total",
            outcomes=(
                Outcome("over", "over %g" % line, over_odds),
                Outcome("under", "under %g" % line, under_odds),
            ),
            line=line,
            map_index=map_idx,
            market_id=str(mid) if mid is not None else None,
        ))

    return out


def build_compact_events(payload: Any, book: str = "pinnacle") -> list[Event]:
    """PS3838 compact/events 响应 → Event 列表。"""
    if not isinstance(payload, dict):
        return []

    blocks: list[Any] = []
    # n = 赛前/常规，l = 滚球；两个结构一致，都解析
    for key in ("n", "l"):
        block = payload.get(key)
        if isinstance(block, list):
            blocks.extend(block)

    events: list[Event] = []
    seen: set[str] = set()
    for sport in blocks:
        if not isinstance(sport, list) or len(sport) < 3:
            continue
        leagues = sport[2] if isinstance(sport[2], list) else []
        for league in leagues:
            if not isinstance(league, list) or len(league) < 3:
                continue
            league_name = str(league[1] or "")
            for ev in (league[2] if isinstance(league[2], list) else []):
                if not isinstance(ev, list) or len(ev) < 9:
                    continue
                eid = str(ev[0] if ev[0] is not None else "")
                if not eid or eid in seen:
                    continue
                # 子赛事（parentId 非 0）先跳过，避免同一场重复；父级事件里
                # 已经带整场盘口（compact 接口的 periods["0"]）。
                parent = ev[28] if len(ev) > 28 else 0
                if parent not in (None, 0, "0"):
                    continue
                home = str(ev[1] or "")
                away = str(ev[2] or "")
                if not home or not away:
                    continue
                start = _parse_iso_ms(ev[4])
                periods = ev[8] if isinstance(ev[8], dict) else {}

                markets: list[Market] = []
                for pkey, pval in periods.items():
                    try:
                        pnum = int(pkey)
                    except (TypeError, ValueError):
                        continue
                    markets.extend(_parse_period(pval, pnum, home, away, eid))
                if not markets:
                    continue

                seen.add(eid)
                events.append(Event(
                    source=book,
                    event_id=eid,
                    game=game_norm(league_name),
                    league=league_name,
                    home=home,
                    away=away,
                    start_time=start,
                    live=bool(ev[6]) if len(ev) > 6 else False,
                    status=event_status(start),
                    markets=tuple(markets),
                ))
    return events

