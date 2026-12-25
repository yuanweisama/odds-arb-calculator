"""doowhite（yvqi4n 后端）实时行情源。

接口来自参考实现的反汇编（`s/幸運超星星1/analysis/disasm/app.clients.yvqi4n.asm.txt`），
这里只保留**只读的行情**部分，下单/钱包接口一概不实现。

行情
----
    GET {api_v4}/api/v8/events/featured
        ?lang=en&timezone=Asia/Shanghai&page=N&page_size=20
    Header  Authorization:      Token <auth_token>
            TF-Authorization:   <HMAC 签名，见 tf_auth()>
            public-token:       <主站下发>
    响应    {"results": [event, ...], "next": ...}

三个头缺一不可（从站点 SPA 的 app.js 逆出来的）。

分页到 `next` 为空为止。token 有效期约一天，失效后接口返回 401，
本模块会抛 `AuthError`，engine 会把它显示在页面的数据源错误里。

字段映射（只取两选一盘口）
--------------------------
    event.home.team_name / away.team_name      队名
    event.game_name                            项目（CS2/CS:GO→CSGO）
    event.competition_name                     联赛
    event.start_datetime_utc                   开赛时间
    event.in_play                              "true"/"1"/"v:true" → live
    market.market_type_name + market.map_num   盘口类型 + 第几局
    market.selection[]                         status=="open" 且 euro_odds>1 才收
    selection.handicap                         bet_type_selection=="home" 那条的让分线

注意：token 是凭证，**不要**写进仓库。用环境变量 `ODDSARB_DOOWHITE_TOKEN`
或 `config.yaml` 里 `sources.books.soft.token`（该文件已在 .gitignore 之外，
建议只用环境变量）。
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import os
import time
from datetime import datetime, timezone
from typing import Any, Optional

import httpx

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
from .base import DEFAULT_TOKEN_FILE, SourceError, read_secret_file

DEFAULT_API_V4 = "https://api-v4.yvqi4n.com"
DEFAULT_ORIGIN = "https://gc.yvqi4n.com"
DEFAULT_BOOK = "doowhite"
TOKEN_ENV = "ODDSARB_DOOWHITE_TOKEN"
PUBLIC_TOKEN_ENV = "ODDSARB_DOOWHITE_PUBLIC_TOKEN"
DEFAULT_PUBLIC_TOKEN_FILE = "~/.dsh/doowhite_public_token"

# 项目名归一化：站点写法 → 内部统一的 game。
# 真正的表在 `oddsarb.games`（两家共用一张，避免各写各的对不上）。
_GAME_ALIASES = {
    "CS:GO": "CSGO",
    "CS2": "CSGO",
    "COUNTER-STRIKE": "CSGO",
    "LEAGUE OF LEGENDS": "LOL",
    "DOTA 2": "DOTA2",
    "VALORANT": "VALORANT",
    "KING OF GLORY": "KOG",
    "HONOR OF KINGS": "KOG",
    "CALL OF DUTY": "COD",
}


class AuthError(SourceError):
    """token 缺失 / 过期 / 无权限。单独分出来，方便上层给出"去重抓 token"的提示。"""


def game_norm(name: Any) -> str:
    """站点项目名 → 内部统一 game。认不出来就原样大写。

    实际逻辑在 `oddsarb.games.game_norm`（和 pinnacle 共用一张别名表），
    这里保留同名函数是为了兼容旧测试和外部调用。
    """
    from ..games import game_norm as _norm
    return _norm(name)


def map_market_type(market_type_name: Any, map_num: Any) -> tuple[str, Optional[int]]:
    """站点盘口名 + 局号 → (归一化类型, 第几局)。

    返回的类型一定在 models.MARKET_TYPES 里；认不出来的名字会退化成
    "原名小写+下划线"，这类盘口不会和别家对齐，但也不会炸。

    >>> map_market_type("ROUND HANDICAP", 1)
    ('map_handicap', 1)
    >>> map_market_type("WINNER", None)
    ('match_ml', None)
    """
    mtn = str(market_type_name or "").upper()
    mi: Optional[int] = None
    if map_num not in (None, "", "null"):
        try:
            mi = int(map_num)
        except (TypeError, ValueError):
            mi = None

    if "ROUND HANDICAP" in mtn:
        return MARKET_MAP_HANDICAP, mi
    if "MAP HANDICAP" in mtn or "HANDICAP" in mtn:
        return (MARKET_MAP_HANDICAP, mi) if mi else (MARKET_MATCH_HANDICAP, None)
    if "WINNER" in mtn:
        return (MARKET_MATCH_ML, None) if mi is None else (MARKET_MAP_ML, mi)
    if "TOTAL" in mtn or "OVER/UNDER" in mtn or "OVER UNDER" in mtn:
        return (MARKET_MAP_TOTAL, mi) if mi else (MARKET_MATCH_TOTAL, None)
    return mtn.lower().replace(" ", "_"), mi


def tf_auth(token: str, now: float | None = None) -> str:
    """生成 `TF-Authorization` 头。

    token 先按 base64 解码当 HMAC key，对「10 秒时间窗」做 HMAC-SHA1，
    再按 HOTP 风格截断成 6 位数字，最后 SHA-512 成 128 位 hex。

    算法来自站点 `app.js` 模块 26752 的签名函数。token 不是合法 base64
    或长度不对时返回空串（调用方会跳过这个头）。
    """
    if not token:
        return ""
    try:
        key = base64.b64decode(token, validate=False)
    except Exception:
        return ""
    if not key:
        return ""

    ts = int(now if now is not None else time.time())
    r = ts // 10
    buf = bytearray(8)
    buf[4] = (r >> 24) & 0xFF
    buf[5] = (r >> 16) & 0xFF
    buf[6] = (r >> 8) & 0xFF
    buf[7] = r & 0xFF

    dig = hmac.new(key, bytes(buf), hashlib.sha1).digest()
    c = 0x0F & dig[-1]
    num = ((0x7F & dig[c]) << 24) | (dig[c + 1] << 16) | (dig[c + 2] << 8) | dig[c + 3]
    return hashlib.sha512(str(num % 1000000).zfill(6).encode()).hexdigest()


def event_status(start: Optional[datetime], now: Optional[datetime] = None,
                 max_hours: float = 8.0) -> str:
    """按开始时间判定比赛状态。

    - `upcoming`：还没开始
    - `live`：已开始 且 不超过 max_hours（电竞单场很少超过 8 小时）
    - `finished`：开始太久了，基本已结束

    比站点的 `in_play` 可靠 —— 实测 doowhite 的 `in_play` 对 **两天后** 的
    比赛也返回 `'true'`，直接拿来判断会把所有比赛都当滚球。
    """
    if start is None:
        return "unknown"
    now = now or datetime.now(timezone.utc)
    if start.tzinfo is None:
        start = start.replace(tzinfo=timezone.utc)
    delta = (start - now).total_seconds() / 3600.0
    if delta > 0:
        return "upcoming"
    if delta > -max_hours:
        return "live"
    return "finished"


def parse_dt(value: Any) -> Optional[datetime]:
    """ISO 时间串 → datetime。站点给的是 "...Z" 或 "+00"，统一成 +00:00。"""
    if not value:
        return None
    try:
        return datetime.fromisoformat(str(value).replace("+00", "+00:00").replace("Z", "+00:00"))
    except Exception:
        return None


def _dig(data: Any, path: str, default: Any = None) -> Any:
    """按点号路径取嵌套值，如 "home.team_name"。取不到返回 default。"""
    cur = data
    for part in str(path).split("."):
        if isinstance(cur, dict):
            cur = cur.get(part)
        elif isinstance(cur, list):
            try:
                cur = cur[int(part)]
            except (ValueError, IndexError):
                return default
        else:
            return default
        if cur is None:
            return default
    return cur


def parse_event(ev: dict, book: str = DEFAULT_BOOK) -> Optional[Event]:
    """把 events/featured 里的一场比赛解析成 Event。没有可用盘口时返回 None。"""
    if not isinstance(ev, dict):
        return None
    home = _dig(ev, "home.team_name")
    away = _dig(ev, "away.team_name")
    if not home or not away:
        return None

    markets: list[Market] = []
    for mk in ev.get("markets") or []:
        if not isinstance(mk, dict):
            continue
        mtype, mi = map_market_type(mk.get("market_type_name"), mk.get("map_num"))
        line_val: Optional[float] = None
        outs: list[Outcome] = []

        for s in mk.get("selection") or []:
            if not isinstance(s, dict) or s.get("status") != "open":
                continue
            try:
                euro = float(s.get("euro_odds") or 0)
            except (TypeError, ValueError):
                continue
            if euro <= 1.0:
                continue

            # 让分线取 "home" 那条（大小盘取 "over" 那条），且只取一次，
            # 避免同一盘口两条 selection 给出不同符号
            hc = s.get("handicap")
            sel = s.get("bet_type_selection")
            if line_val is None and hc not in (None, "") and sel in ("home", "over"):
                try:
                    line_val = float(hc)
                except (TypeError, ValueError):
                    pass

            key = str(s.get("bet_type_selection") or s.get("name") or "")
            name = str(s.get("bet_type_selection_name") or s.get("name") or "")
            outs.append(Outcome(key=key, name=name, odds=euro))

        if len(outs) != 2:
            continue  # 只对齐两选一

        markets.append(
            Market(
                market_type=mtype,
                name=str(mk.get("market_type_name") or mtype),
                line=line_val,
                map_index=mi,
                outcomes=tuple(outs),
                market_id=mk.get("market_id"),
            )
        )

    live = str(ev.get("in_play")).lower() in ("true", "1", "v:true")
    start = parse_dt(ev.get("start_datetime_utc"))
    status = event_status(start)

    # 滚球中赔率经常被临时锁住：selection.status 是 "pause"（刚发生击杀，
    # 盘口暂停）或 "resulting"（本局正在结算）。这两种情况下整场一个
    # open 的 selection 都没有，早先直接 return None 把比赛丢了，
    # 结果就是"明明在打，界面上看不到"。
    # 所以：正在打的一律保留，把暂停原因带上；未开赛的没盘口才丢。
    suspended = ""
    if not markets:
        if status != "live":
            return None
        sts = {str(s.get("status")).lower()
               for mk in ev.get("markets") or []
               for s in mk.get("selection") or []}
        suspended = ("结算中" if "resulting" in sts else
                     "赔率暂停" if "pause" in sts else
                     "暂无可下注盘口")

    return Event(
        source=book,
        event_id=str(ev.get("event_id") or ""),
        game=game_norm(ev.get("game_name")),
        league=str(ev.get("competition_name") or ""),
        home=str(home),
        away=str(away),
        start_time=start,
        live=live,
        status=status,
        score=str(ev.get("match_scoreline") or ""),
        best_of=str(ev.get("best_of") or ""),
        markets=tuple(markets),
        suspended=suspended,
    )


class DoowhiteSource:
    """doowhite 实时行情。每次 fetch() 拉一轮 featured 列表（可翻页）。"""

    name = "doowhite"

    def __init__(
        self,
        token: str = "",
        *,
        api_v4_url: str = DEFAULT_API_V4,
        origin: str = DEFAULT_ORIGIN,
        user_agent: str = "Mozilla/5.0",
        timeout: float = 15.0,
        max_pages: int = 10,
        endpoint: str = "events",
        page_size: int = 20,
        retries: int = 1,
        trust_env: bool = False,
        proxy: str | None = None,
        transport: httpx.BaseTransport | None = None,
        book: str = DEFAULT_BOOK,
        token_env: str = TOKEN_ENV,
        token_file: str | None = None,
        public_token: str = "",
        public_token_env: str = PUBLIC_TOKEN_ENV,
        public_token_file: str | None = None,
    ) -> None:
        self.book = book
        self.name = book
        # 优先级：显式 token > 环境变量 > 文件（默认 ~/.dsh/doowhite_token）
        self.token = (token or "").strip()
        if not self.token:
            self.token = (os.environ.get(token_env) or "").strip()
        if not self.token:
            self.token = read_secret_file(token_file or DEFAULT_TOKEN_FILE)

        # 第二个头：主站下发的 public-token
        self.public_token = (public_token or "").strip()
        if not self.public_token:
            self.public_token = (os.environ.get(public_token_env) or "").strip()
        if not self.public_token:
            self.public_token = read_secret_file(public_token_file or DEFAULT_PUBLIC_TOKEN_FILE)
        self.api_v4_url = api_v4_url.rstrip("/")
        self.max_pages = max(1, int(max_pages))
        # featured 只有首页精选（实测 10 场），events/ 是全量（48 场且有 9 场在打）
        self.endpoint = "/api/v8/" + str(endpoint or "events").strip("/")
        self.page_size = max(1, int(page_size))
        self.retries = max(0, int(retries))
        self.last_data_ts = 0.0

        headers = {
            "Origin": origin,
            "Referer": origin + "/",
            "User-Agent": user_agent,
            "Accept": "application/json",
        }
        # 记住实际用的出口，面板「出口池」和排障都要看
        self.proxy = proxy or ""
        self._client = httpx.Client(
            base_url=self.api_v4_url,
            headers=headers,
            timeout=timeout,
            proxy=proxy,
            transport=transport,
            follow_redirects=True,
            trust_env=trust_env,
        )

    # ------------------------------------------------------------ 状态

    @property
    def has_token(self) -> bool:
        return bool(self.token)

    def close(self) -> None:
        try:
            self._client.close()
        except Exception:
            pass

    # ------------------------------------------------------------ 取数

    def fetch(self) -> list[Event]:
        if not self.has_token:
            raise AuthError(
                "缺少 doowhite token：设置环境变量 %s，"
                "或写入 %s，或填 config.yaml 里 sources.books.soft.token"
                % (TOKEN_ENV, DEFAULT_TOKEN_FILE)
            )

        events: list[Event] = []
        seen: set[str] = set()
        for page in range(1, self.max_pages + 1):
            data = self._get_page(page)
            for raw in data.get("results") or []:
                ev = parse_event(raw, book=self.book)
                if ev is None:
                    continue
                if ev.event_id and ev.event_id in seen:
                    continue
                seen.add(ev.event_id)
                events.append(ev)
            if not data.get("next"):
                break

        self.last_data_ts = time.time()
        return events

    def wallet(self, timeout: float | None = None) -> dict:
        """查余额。走的是**下注域**（api.xxx），不是行情域。

        返回 `{"currency": "THB", "balance": 300.0}`。
        token 失效会抛 AuthError —— 这个接口对 token 的校验比行情域更严。
        """
        if not self.has_token:
            raise AuthError("这个账号没有 token，查不了余额")
        # 从 api_v4_url 推出下注域：api-v4.x → api.x
        host = self.api_v4_url.split("://", 1)[-1]
        bet_host = "https://" + host.replace("api-v4.", "api.", 1)
        try:
            r = self._client.get(
                bet_host.rstrip("/") + "/api/game-client/v8/wallet/",
                headers={"Authorization": "Token " + self.token},
                timeout=timeout or 10.0,
            )
        except Exception as e:
            raise SourceError("查余额失败: %s: %s" % (type(e).__name__, e))
        if r.status_code in (401, 403):
            raise AuthError("token 失效（HTTP %d），需要重新抓取" % r.status_code)
        if r.status_code != 200:
            raise SourceError("查余额失败 HTTP %d: %s" % (r.status_code, r.text[:120]))
        try:
            data = r.json()
        except ValueError:
            raise SourceError("查余额返回的不是 JSON")
        if not isinstance(data, dict):
            raise SourceError("查余额返回格式异常")
        return data

    def _get_page(self, page: int) -> dict:
        params = {
            "lang": "en",
            "timezone": "Asia/Shanghai",
            "page": page,
            "page_size": self.page_size,
        }
        last_err: Exception | None = None
        for attempt in range(self.retries + 1):
            try:
                headers = {"Authorization": "Token " + self.token}
                sig = tf_auth(self.token)
                if sig:
                    headers["TF-Authorization"] = sig
                if self.public_token:
                    headers["public-token"] = self.public_token
                r = self._client.get(
                    self.endpoint,
                    params=params,
                    headers=headers,
                )
                if r.status_code in (401, 403):
                    if not self.public_token:
                        raise AuthError(
                            "doowhite 行情接口需要 public-token（HTTP %d）。"
                            "它由主站下发，抓 token 时进电竞页才会出现；"
                            "重新跑 tools/get_token.py 即可一并抓到。" % r.status_code
                        )
                    raise AuthError(
                        "doowhite 认证失败（HTTP %d）：token 或 public-token 无效/过期。"
                        "两者都约 1 天有效，重新跑 tools/get_token.py" % r.status_code
                    )
                r.raise_for_status()
                data = r.json()
                if not isinstance(data, dict):
                    raise SourceError("doowhite 返回格式异常，应为对象")
                return data
            except AuthError:
                raise
            except (httpx.HTTPStatusError, httpx.RequestError, ValueError) as e:
                last_err = e
                if attempt < self.retries:
                    time.sleep(0.4 * (attempt + 1))
        raise SourceError("doowhite 拉取失败: %s: %s" % (type(last_err).__name__, last_err))
