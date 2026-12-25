"""Pinnacle 参考盘（Arcadia **guest** 接口 / PS3838 账号接口）。

默认走 Arcadia 访客接口（免登录）：

注意区分两个域名，别搞混：

    api.pinnacle.com                         官方商业 API，要 funded account，
                                             2025-07 起对公众关闭，且按 IP 地区返回 451
    guest.api.arcadia.pinnacle.com           官网前端用的访客接口，免登录
                                             api_key 是公开固定的

我们用的是**后者**：

    GET {base_url}/0.1/sports/{sport_id}/matchups
    GET {base_url}/0.1/sports/{sport_id}/markets/straight
    Header  X-API-Key / X-Device-UUID / Origin / Referer / User-Agent

`base_url` 默认 `https://guest.api.arcadia.pinnacle.com`。从国内直连不通，
需要走代理（`proxy:` 配置项）。赔率是美式整数（-158 / +124），这里统一转十进制。

只读：没有任何下注接口。

如果面板里配置了 PS3838 账号（如 pb，login_url 指向 ps3838.com），
`PinnacleSource` 会**优先**走 PS3838 账号的 compact/events 接口：
登录后的会话 Cookie 存在 `~/.dsh/<账号>_ps3838_session.json`，有有效会话时
拿到的是账号实时赔率；没有账号、未登录或账号接口失败时，自动回退到上面
的 Arcadia guest 接口。
"""

from __future__ import annotations

import logging
import os
import time
from pathlib import Path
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
from . import ps3838 as ps
from .base import DEFAULT_KEY_FILE, SourceError, read_secret_file
from .doowhite import event_status

log = logging.getLogger("oddsarb.pinnacle")

DEFAULT_BASE_URL = "https://guest.api.arcadia.pinnacle.com"
# Origin/Referer 必须指向官网本体，不能是 guest 子域 —— 否则 Cloudflare 直接 403
DEFAULT_ORIGIN = "https://www.pinnacle.com"
# 访客接口的公开固定 key（官网前端自己就在用，不是你的账号密钥）
PUBLIC_GUEST_KEY = "CmX2KcMrXuFmNg6YFbmTxE0y9CIrOi0R"
DEFAULT_BOOK = "pinnacle"
API_KEY_ENV = "ODDSARB_PINNACLE_API_KEY"

_GAME_ALIASES = {
    "CS2": "CSGO",
    "CS:GO": "CSGO",
    "COUNTER-STRIKE": "CSGO",
    "LEAGUE OF LEGENDS": "LOL",
    "DOTA 2": "DOTA2",
    "DOTA2": "DOTA2",
    "VALORANT": "VALORANT",
    "CALL OF DUTY": "COD",
    "KING OF GLORY": "KOG",
    "HONOR OF KINGS": "KOG",
}


def american_to_decimal(price: Any) -> float:
    """美式赔率 → 十进制欧赔。

    >>> american_to_decimal(-200)
    1.5
    >>> american_to_decimal(150)
    2.5
    >>> american_to_decimal(0)
    0.0
    """
    if price is None:
        return 0.0
    try:
        p = float(price)
    except (TypeError, ValueError):
        return 0.0
    if p > 0:
        return 1.0 + p / 100.0
    if p < 0:
        return 1.0 + 100.0 / abs(p)
    return 0.0


def mk_type(period: Any, mtype: str) -> tuple[str, Optional[int]]:
    """Pinnacle 的 (period, type) → (归一化盘口类型, 第几局)。

    period == 0 表示整场，>0 表示第几局。
    """
    try:
        p = int(period or 0)
    except (TypeError, ValueError):
        p = 0
    if mtype == "moneyline":
        return (MARKET_MATCH_ML, None) if p == 0 else (MARKET_MAP_ML, p)
    if mtype == "spread":
        return (MARKET_MATCH_HANDICAP, None) if p == 0 else (MARKET_MAP_HANDICAP, p)
    if mtype == "total":
        return (MARKET_MATCH_TOTAL, None) if p == 0 else (MARKET_MAP_TOTAL, p)
    return str(mtype or ""), (p or None)


def game_from_league(league: str) -> str:
    """从联赛名提取项目："CS2 - PGL Major" → CSGO。

    >>> game_from_league("CS2 - PGL Major")
    'CSGO'
    >>> game_from_league("LoL - LCK")
    'LOL'
    """
    # 统一走 games.norm：以前这里有一张自己的别名表，和 doowhite 那张不一致，
    # 于是 "LoL"/"Counter-Strike 2" 这类写法在一边认出来、另一边没认出来，
    # match_events 又按 game 硬过滤 → 整场比赛凭空消失（"平博全都没配上"）。
    from ..games import game_norm
    return game_norm(league)


def find_price(prices: list[dict], designation: str) -> Optional[dict]:
    """在 prices 里找指定 designation 的那条（designation 可能带尾随空格）。"""
    for p in prices:
        if str(p.get("designation") or "").strip().lower() == designation:
            return p
    return None


def parse_markets(raw: list[dict]) -> list[Market]:
    """markets/straight 的条目 → Market 列表。

    只收 `status` 为 open 或缺失的条目，且必须带 designation（home/away/over/under）。

    踩过的坑（2026-12）：
      - 有 130 条盘口 `status` 字段直接是 null，里面含 24 条**整场胜负**。
        原来要求 `status == "open"` 会把它们全丢掉，导致滚球中的比赛
        只剩单局盘、没有整场赔率，对比出来全是错的。
      - 另一批盘口用 `participantId` 而不是 `designation`（都是多选一的
        "special" 盘，比如"谁夺冠"），这种没法对齐主客，继续跳过。
    """
    out: list[Market] = []
    for m in raw or []:
        if not isinstance(m, dict):
            continue
        if m.get("status") not in (None, "open"):
            continue
        prices = m.get("prices") or []
        if not any("designation" in p for p in prices if isinstance(p, dict)):
            continue                      # 只有 participantId 的 special 盘，跳过
        mtype, map_idx = mk_type(m.get("period"), str(m.get("type") or ""))

        if m.get("type") == "moneyline":
            h = find_price(prices, "home")
            a = find_price(prices, "away")
            if not h or not a:
                continue
            outs = [
                Outcome("home", "home", american_to_decimal(h.get("price"))),
                Outcome("away", "away", american_to_decimal(a.get("price"))),
            ]
            market = Market(market_type=mtype, name="moneyline", outcomes=tuple(outs),
                            line=None, map_index=map_idx, market_id=m.get("key"))

        elif m.get("type") == "spread":
            h = find_price(prices, "home")
            a = find_price(prices, "away")
            if not h or not a:
                continue
            line = h.get("points")
            outs = [
                Outcome("home", "home %+g" % (line if line is not None else 0),
                        american_to_decimal(h.get("price"))),
                Outcome("away", "away %+g" % (-line if line is not None else 0),
                        american_to_decimal(a.get("price"))),
            ]
            market = Market(market_type=mtype, name="spread", outcomes=tuple(outs),
                            line=_opt_float(line), map_index=map_idx,
                            market_id=m.get("key"))

        elif m.get("type") == "total":
            o = find_price(prices, "over")
            u = find_price(prices, "under")
            if not o or not u:
                continue
            line = o.get("points")
            outs = [
                Outcome("over", "over %g" % (line if line is not None else 0),
                        american_to_decimal(o.get("price"))),
                Outcome("under", "under %g" % (line if line is not None else 0),
                        american_to_decimal(u.get("price"))),
            ]
            market = Market(market_type=mtype, name="total", outcomes=tuple(outs),
                            line=_opt_float(line), map_index=map_idx,
                            market_id=m.get("key"))

        else:
            continue

        if all(o.odds > 1.0 for o in market.outcomes):
            out.append(market)
    return out


def _child_period0(matchups: list[dict], by_matchup: dict[Any, list[dict]]) -> dict[Any, list[dict]]:
    """把"子 matchup 里的整场盘口"归到父级。

    Pinnacle 滚球时会把整场胜负搬到一条 **child matchup** 上（`parent` 指向
    主对阵，`isLive=true`），父级只剩单局盘。不合并的话，滚球中的比赛
    就没有 `match_ml`，对比表里看着像"平博没抓对"。

    返回 {父 id: [盘口, ...]}。
    """
    by_id = {str(mu.get("id")): mu for mu in matchups
             if isinstance(mu, dict)}
    out: dict[Any, list[dict]] = {}
    for mu in matchups:
        if not isinstance(mu, dict) or mu.get("type") != "matchup":
            continue
        parent = mu.get("parent")
        if not parent:
            continue
        pid = (parent or {}).get("id")
        if pid is None or str(pid) not in by_id:
            continue
        # 只搬整场盘口；子级自己的单局盘和父级重复，不要
        extra = [m for m in by_matchup.get(mu.get("id"), [])
                 if isinstance(m, dict) and int(m.get("period") or 0) == 0]
        if extra:
            out.setdefault(pid, []).extend(extra)
            # 子树有盘口说明这场是滚球中，标记一下
            by_id[str(pid)]["__live_child"] = True
    return out


def build_events(matchups: list[dict], markets: list[dict], book: str = DEFAULT_BOOK) -> list[Event]:
    """matchups + markets → Event 列表。"""
    by_matchup: dict[Any, list[dict]] = {}
    for m in markets or []:
        if isinstance(m, dict):
            by_matchup.setdefault(m.get("matchupId"), []).append(m)
    inherited = _child_period0(matchups or [], by_matchup)

    events: list[Event] = []
    for mu in matchups or []:
        if not isinstance(mu, dict) or mu.get("type") != "matchup" or mu.get("parent"):
            continue
        parts = mu.get("participants") or []
        home = next((p.get("name") for p in parts
                     if isinstance(p, dict) and p.get("alignment") == "home"), None)
        away = next((p.get("name") for p in parts
                     if isinstance(p, dict) and p.get("alignment") == "away"), None)
        if not home or not away:
            continue

        league = str((mu.get("league") or {}).get("name") or "")
        raw_mks = list(by_matchup.get(mu.get("id"), []))
        raw_mks.extend(inherited.get(mu.get("id"), []))
        mks = parse_markets(raw_mks)
        if not mks:
            continue

        # 盘口里的 "home"/"away" 换成真实队名，页面上更可读（对齐用的是顺序，不是名字）
        fixed: list[Market] = []
        for mk in mks:
            outs = []
            for o in mk.outcomes:
                name = o.name
                if name == "home":
                    name = str(home)
                elif name == "away":
                    name = str(away)
                elif name.startswith("home "):
                    name = str(home) + name[4:]
                elif name.startswith("away "):
                    name = str(away) + name[4:]
                outs.append(Outcome(o.key, name, o.odds))
            fixed.append(Market(market_type=mk.market_type, name=mk.name, line=mk.line,
                                map_index=mk.map_index, outcomes=tuple(outs),
                                market_id=mk.market_id))

        start = _parse_iso(mu.get("startTime"))
        events.append(
            Event(
                source=book,
                event_id=str(mu.get("id") or ""),
                game=game_from_league(league),
                league=league,
                home=str(home),
                away=str(away),
                start_time=start,
                live=bool(mu.get("isLive", False)),
                status=event_status(start),
                markets=tuple(fixed),
            )
        )
    return events


def _parse_iso(v: Any) -> Any:
    if not v:
        return None
    try:
        from datetime import datetime, timezone
        t = datetime.fromisoformat(str(v).replace("Z", "+00:00"))
        return t if t.tzinfo else t.replace(tzinfo=timezone.utc)
    except Exception:
        return None


def _opt_float(v: Any) -> Optional[float]:
    if v is None or v == "":
        return None
    try:
        return float(v)
    except (TypeError, ValueError):
        return None


class PinnacleSource:
    """Pinnacle 参考盘。每次 fetch() 拉一轮 matchups + straight markets。"""

    name = "pinnacle"

    def __init__(
        self,
        api_key: str = "",
        *,
        base_url: str = DEFAULT_BASE_URL,
        device_uuid: str = "arb-tool-0001",
        sport_id: int = 12,
        origin: str | None = None,
        user_agent: str = "Mozilla/5.0",
        timeout: float = 15.0,
        trust_env: bool = False,
        proxy: str | None = None,
        transport: httpx.BaseTransport | None = None,
        book: str = DEFAULT_BOOK,
        api_key_env: str = API_KEY_ENV,
        api_key_file: str | None = None,
        extra_headers: dict[str, str] | None = None,
        account_name: str = "",
        account_session_file: str | None = None,
        ps3838_base_url: str = ps.DEFAULT_BASE_URL,
        ps3838_enabled: bool = True,
    ) -> None:
        self.book = book
        self.name = book
        # 优先级：显式 api_key > 环境变量 > 文件（默认 ~/.dsh/pinnacle_api_key）
        self.api_key = (api_key or "").strip()
        if not self.api_key:
            self.api_key = (os.environ.get(api_key_env) or "").strip()
        if not self.api_key:
            self.api_key = read_secret_file(api_key_file or DEFAULT_KEY_FILE)
        if not self.api_key:
            # 访客接口用公开 key 就够了，不需要自己的账号
            self.api_key = PUBLIC_GUEST_KEY
        self.sport_id = int(sport_id)
        self.base_url = base_url.rstrip("/")
        self.last_data_ts = 0.0

        ref = (origin or DEFAULT_ORIGIN).rstrip("/")
        headers = {
            "X-API-Key": self.api_key,
            "X-Device-UUID": device_uuid,
            "Origin": ref,
            "Referer": ref + "/",
            "User-Agent": user_agent,
            "Accept": "application/json",
        }
        headers.update(extra_headers or {})
        # 记住实际用的出口，面板「出口池」和排障都要看
        self.proxy = proxy or ""
        self._client = httpx.Client(
            base_url=self.base_url,
            headers=headers,
            timeout=timeout,
            proxy=proxy,
            transport=transport,
            follow_redirects=True,
            trust_env=trust_env,
        )

        # ── PS3838 账号通道（可选，优先）─────────────────────────────
        self.account_name = str(account_name or "").strip()
        self.ps3838_enabled = bool(ps3838_enabled)
        self.ps3838_base_url = (ps3838_base_url or ps.DEFAULT_BASE_URL).rstrip("/")
        if account_session_file:
            self.account_session_file: Path | None = Path(
                account_session_file).expanduser()
        elif self.account_name:
            self.account_session_file = ps.session_path(self.account_name)
        else:
            self.account_session_file = None
        self._ps3838_timeout = timeout
        self._ps3838_proxy = proxy
        self._ps3838_transport = transport
        self._ps3838_trust_env = trust_env
        self._ps3838_client: httpx.Client | None = None
        self._session_cookies: list[dict] = []
        self._session_headers: dict[str, str] = {}
        self._session_loaded_mtime = 0.0
        self._session_checked_at = 0.0
        self._session_ok = False
        self._ps3838_authed = False
        self._account_mode = ""
        self._ps3838_last_error = ""

    @property
    def has_key(self) -> bool:
        return bool(self.api_key)

    def close(self) -> None:
        for c in (self._client, self._ps3838_client):
            if c is None:
                continue
            try:
                c.close()
            except Exception:
                pass
        self._ps3838_client = None

    # -------------------------------------------------- PS3838 账号通道

    def _get_ps3838_client(self) -> httpx.Client:
        if self._ps3838_client is None:
            headers = {
                "User-Agent": ps.DEFAULT_USER_AGENT,
                "Accept": "application/json, text/plain, */*",
                "Referer": ps.DEFAULT_REFERER,
                "Origin": self.ps3838_base_url,
            }
            self._ps3838_client = httpx.Client(
                base_url=self.ps3838_base_url,
                headers=headers,
                timeout=self._ps3838_timeout,
                proxy=self._ps3838_proxy or None,
                transport=self._ps3838_transport,
                follow_redirects=True,
                trust_env=self._ps3838_trust_env,
            )
        return self._ps3838_client

    @staticmethod
    def _cookie_jar(cookies: list[dict]) -> httpx.Cookies:
        jar = httpx.Cookies()
        for c in cookies or []:
            try:
                jar.set(str(c.get("name") or ""),
                        str(c.get("value") or ""),
                        domain=str(c.get("domain") or "www.ps3838.com"),
                        path=str(c.get("path") or "/"))
            except Exception:
                continue
        return jar

    def _refresh_session(self) -> tuple[list[dict], dict[str, str]]:
        """会话文件变了就重读（harvest 登录成功后写入，无需重启服务）。"""
        m = ps.session_mtime(self.account_session_file)
        if m != self._session_loaded_mtime:
            data = ps.load_session(self.account_session_file) if m else {}
            self._session_cookies = data.get("cookies") or []
            self._session_headers = data.get("headers") or {}
            self._session_loaded_mtime = m
            self._session_checked_at = 0.0
            self._session_ok = False
        return self._session_cookies, self._session_headers

    def _session_valid(self, cookies: list[dict],
                       headers: dict[str, str] | None = None) -> bool:
        headers = headers or {}
        if not cookies and not headers:
            return False
        now = time.time()
        if self._session_checked_at and now - self._session_checked_at < 60:
            return self._session_ok
        self._session_checked_at = now
        self._session_ok = False
        try:
            kwargs: dict[str, Any] = {
                "params": {"locale": "en_US", "_": str(int(now * 1000)),
                           "withCredentials": "true"},
            }
            if cookies:
                kwargs["cookies"] = self._cookie_jar(cookies)
            if headers:
                kwargs["headers"] = headers
            r = self._get_ps3838_client().get(
                "/member-service/v2/data.nocache-v2", **kwargs)
            if r.status_code == 200:
                data = r.json()
                ud = data.get("userData") if isinstance(data, dict) else {}
                status = str(data.get("status") or "").upper() if isinstance(data, dict) else ""
                self._session_ok = (bool(ud.get("auth")) if isinstance(ud, dict) else False) or (
                    status not in ("", "UNAUTHENTICATED"))
        except Exception:
            self._session_ok = False
        return self._session_ok

    def _fetch_ps3838(self) -> list[Event]:
        cookies, headers = self._refresh_session()
        if not (cookies or headers):
            raise SourceError("没有可用的 PS3838 登录会话")
        if not self._session_valid(cookies, headers):
            raise SourceError("PS3838 登录会话已失效")
        client = self._get_ps3838_client()
        params = ps.compact_events_params(self.sport_id)

        def _get() -> httpx.Response:
            kwargs: dict[str, Any] = {"params": params}
            if cookies:
                kwargs["cookies"] = self._cookie_jar(cookies)
            if headers:
                kwargs["headers"] = headers
            return client.get("/sports-service/sv/compact/events", **kwargs)

        try:
            r = _get()
        except httpx.TransportError:
            # 代理偶发 SSL EOF / 连接重置：原地重试一次，别立刻掉到 guest
            time.sleep(0.4)
            r = _get()
        if r.status_code in (401, 403):
            # 会话在检查之后过期了：标记失效，下轮重新判断并回退 guest
            self._session_ok = False
            self._session_checked_at = time.time()
            raise SourceError("PS3838 登录会话已失效（HTTP %d）" % r.status_code)
        if r.status_code == 451:
            raise SourceError("PS3838 按 IP 地区拒绝（HTTP 451）")
        if r.status_code == 406:
            raise SourceError("PS3838 拒绝访问（HTTP %d）: %s"
                              % (r.status_code, (r.text or "")[:80]))
        if r.status_code >= 400:
            raise SourceError("PS3838 拉取失败 HTTP %d" % r.status_code)
        payload = r.json()
        events = ps.build_compact_events(payload, book=self.book)
        if not events:
            raise SourceError("PS3838 返回空赛事")
        self._ps3838_authed = True
        return events

    def _note_ps3838_ok(self) -> None:
        mode = "ps3838_account"
        if mode == self._account_mode:
            return
        log.info("平博数据源: 使用账号 %s 的 PS3838 接口（已登录）",
                 self.account_name)
        self._account_mode = mode

    def _note_ps3838_fallback(self, err: Exception) -> None:
        msg = "%s: %s" % (type(err).__name__, err)
        self._ps3838_last_error = msg
        if self._account_mode != "fallback":
            log.warning("平博账号 %s 抓取失败，改用 guest 接口: %s",
                        self.account_name, msg)
        self._account_mode = "fallback"

    def _note_ps3838_guest(self, expired: bool) -> None:
        mode = "session_expired" if expired else "guest"
        if mode == self._account_mode:
            return
        self._ps3838_authed = False
        if expired:
            self._ps3838_last_error = "session expired"
            log.info("平博账号 %s 登录会话已失效，暂用 guest 接口",
                     self.account_name)
        else:
            log.info("平博账号 %s 尚未登录，使用 guest 接口",
                     self.account_name)
        self._account_mode = mode

    def fetch(self) -> list[Event]:
        # 有账号（PS3838）且登录会话有效时走账号通道；
        # 没账号 / 未登录 / 会话失效 / 抓取失败都回退到原来的 guest 接口。
        if self.account_name and self.ps3838_enabled:
            cookies, headers = self._refresh_session()
            if cookies or headers:
                if self._session_valid(cookies, headers):
                    try:
                        events = self._fetch_ps3838()
                        self.last_data_ts = time.time()
                        self._note_ps3838_ok()
                        return events
                    except Exception as e:
                        self._note_ps3838_fallback(e)
                else:
                    self._note_ps3838_guest(expired=True)
            else:
                self._note_ps3838_guest(expired=False)
        events = self._fetch_guest()
        self.last_data_ts = time.time()
        return events

    def _fetch_guest(self) -> list[Event]:
        matchups = self._get("/0.1/sports/%d/matchups" % self.sport_id)
        markets = self._get("/0.1/sports/%d/markets/straight" % self.sport_id)
        return build_events(_as_list(matchups, "matchups"),
                            _as_list(markets, "markets"),
                            book=self.book)

    def _get(self, path: str, retries: int = 2) -> Any:
        """拉一个端点。

        只有**偶发**错误才重试（走代理时常见的 SSL EOF / 读超时）。
        连接超时（ConnectTimeout）不重试 —— 那是"网络根本不通"，
        重试只会让一轮 tick 卡 100 多秒，把轮询周期彻底拖死，
        用户还以为是程序卡住了。

        retries 从 4 降到 2：一次 tick 里两个端点，最坏 3 次 × 2 端点。
        """
        last: Exception | None = None
        for attempt in range(retries + 1):
            try:
                return self._get_once(path)
            except SourceError:
                raise                      # 401/403/451 不重试
            except Exception as e:
                last = e
                if not _retryable(e) or attempt >= retries:
                    break
                import time as _t
                _t.sleep(1.0 * (attempt + 1))
        raise SourceError("pinnacle 拉取失败 %s: %s: %s"
                          % (path, type(last).__name__, last))

    def _get_once(self, path: str) -> Any:
        try:
            r = self._client.get(path)
            if r.status_code == 451:
                raise SourceError(
                    "pinnacle 按 IP 地区拒绝（HTTP 451）。这个接口要从允许的地区访问，"
                    "在 sources.books.pinnacle.proxy 里配一个可用的代理"
                )
            if r.status_code in (401, 403):
                raise SourceError(
                    "pinnacle 拒绝访问（HTTP %d）：检查代理是否可用 / "
                    "base_url 是否为 guest.api.arcadia.pinnacle.com" % r.status_code
                )
            r.raise_for_status()
            return r.json()
        except SourceError:
            raise
        except (httpx.HTTPStatusError, httpx.RequestError, ValueError) as e:
            raise SourceError("pinnacle 拉取失败 %s: %s: %s"
                              % (path, type(e).__name__, e))


def _retryable(e: Exception) -> bool:
    """这个异常值不值得重试。

    连接超时 = 网络不通（DNS/墙/代理没开），再试也是白等；
    读超时 / SSL EOF / 连接被重置 = 偶发，值得再来一次。
    """
    if isinstance(e, httpx.ConnectTimeout):
        return False
    if isinstance(e, httpx.TimeoutException):
        return True
    if isinstance(e, (httpx.ReadError, httpx.RemoteProtocolError,
                      httpx.ConnectError, httpx.HTTPError)):
        # ConnectError 可能是瞬断，但连续两次都失败会很快放弃
        return True
    return False


def _as_list(payload: Any, key: str) -> list[dict]:
    """Arcadia 正常返回数组；个别镜像会包一层 {"matchups": [...]}。"""
    if isinstance(payload, list):
        return payload
    if isinstance(payload, dict):
        v = payload.get(key)
        if isinstance(v, list):
            return v
    raise SourceError("pinnacle 返回格式异常：期望数组，收到 %s" % type(payload).__name__)
