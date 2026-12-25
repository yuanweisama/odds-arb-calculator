"""从本地 JSON 文件读取行情。

这个适配器有两个用途：
  1. 离线复盘：把某个时间点的数据存成 JSON，之后反复重放
  2. 做一个「把别处抓到的数据喂进来」的口子 —— 你只要把数据整理成下面的
     格式，就不用改算法层

JSON 格式（数组，每个元素一场比赛）::

    [
      {
        "source": "soft",
        "event_id": "S2001",
        "game": "CSGO",
        "league": "PGL Major",
        "home": "Natus Vincere",
        "away": "FaZe Clan",
        "start_time": "2026-12-07T20:00:00+00:00",
        "live": true,
        "markets": [
          {
            "market_type": "match_ml",
            "name": "Match Winner",
            "line": null,
            "map_index": null,
            "outcomes": [
              {"key": "home", "name": "Natus Vincere", "odds": 1.92},
              {"key": "away", "name": "FaZe Clan", "odds": 1.95}
            ]
          }
        ]
      }
    ]

`market_type` 必须是 models.MARKET_TYPES 里的值；如果拿到的是站点原文
（比如 "ROUND HANDICAP"），这里会用 normalize_market_type 试着翻译。
"""

from __future__ import annotations

import json
from datetime import datetime
from pathlib import Path

from ..models import Event, Market, Outcome, normalize_market_type
from .base import SourceError


class FileSource:
    """从 JSON 文件读一批 Event。

    book: 只保留 `source` 字段等于这个值的比赛。
          一个文件里同时放多家庄的数据时用它切片（engine 会把同一个文件
          分别以 book="soft" / book="pinnacle" 读两次）。
          传 None 表示全要。
    """

    def __init__(self, path: str | Path, name: str | None = None,
                 book: str | None = None) -> None:
        self.path = Path(path)
        self.name = name or self.path.stem
        self.book = book

    def fetch(self) -> list[Event]:
        if not self.path.exists():
            raise SourceError("数据文件不存在: %s" % self.path)
        try:
            raw = json.loads(self.path.read_text(encoding="utf-8"))
        except json.JSONDecodeError as e:
            raise SourceError("JSON 解析失败 %s: %s" % (self.path, e)) from e
        if not isinstance(raw, list):
            raise SourceError("顶层必须是数组，收到 %s" % type(raw).__name__)
        events = [self._build(i, item) for i, item in enumerate(raw)]
        if self.book is not None:
            events = [e for e in events if e.source == self.book]
        return events

    # ------------------------------------------------------------ 内部

    def _build(self, idx: int, item: dict) -> Event:
        if not isinstance(item, dict):
            raise SourceError("第 %d 项不是对象" % idx)

        markets = []
        for m in item.get("markets") or []:
            mtype = m.get("market_type") or ""
            if mtype not in (
                "map_handicap", "map_total", "map_ml", "match_ml",
            ):
                mtype = normalize_market_type(mtype)
            if not mtype:
                continue  # 认不出来的盘口直接跳过，不阻断整场比赛
            outcomes = tuple(
                Outcome(
                    key=str(o.get("key") or "home"),
                    name=str(o.get("name") or ""),
                    odds=float(o.get("odds") or 0.0),
                )
                for o in (m.get("outcomes") or [])
                if float(o.get("odds") or 0.0) > 1.0
            )
            if len(outcomes) < 2:
                continue  # 二选一盘口才算数
            markets.append(
                Market(
                    market_type=mtype,
                    name=str(m.get("name") or mtype),
                    line=_opt_float(m.get("line")),
                    map_index=_opt_int(m.get("map_index")),
                    outcomes=outcomes,
                )
            )

        start = item.get("start_time")
        return Event(
            source=str(item.get("source") or self.name),
            event_id=str(item.get("event_id") or "ev%d" % idx),
            game=str(item.get("game") or ""),
            league=str(item.get("league") or ""),
            home=str(item.get("home") or ""),
            away=str(item.get("away") or ""),
            start_time=_parse_dt(start),
            live=bool(item.get("live")),
            markets=tuple(markets),
        )


def _opt_float(v) -> float | None:
    if v is None or v == "":
        return None
    try:
        return float(v)
    except (TypeError, ValueError):
        return None


def _opt_int(v) -> int | None:
    if v is None or v == "":
        return None
    try:
        return int(v)
    except (TypeError, ValueError):
        return None


def _parse_dt(v) -> datetime | None:
    if not v:
        return None
    try:
        return datetime.fromisoformat(str(v).replace("Z", "+00:00"))
    except ValueError:
        return None
