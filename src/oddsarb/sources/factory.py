"""按配置组装数据源。

三种模式
--------
mock  造数据，开发/演示/测试用（默认）
file  读本地 JSON，离线复盘
live  真实站点：doowhite 实时行情 + pinnacle 参考盘

配置形状（config.yaml）::

    sources:
      mode: live
      books:
        soft:                       # 这个名字是 engine 认的"软庄"角色
          type: doowhite
          token: ""                 # 留空则读环境变量 ODDSARB_DOOWHITE_TOKEN
        pinnacle:                   # engine 认的"锐庄"角色
          type: pinnacle
          api_key: ""               # 留空则读环境变量 ODDSARB_PINNACLE_API_KEY
          base_url: https://你的镜像

凭证不要写进仓库：`token` / `api_key` 支持留空 + 环境变量。
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

from ..config import project_root
from .base import SHARP_BOOK, SOFT_BOOK, OddsSource
from .doowhite import DoowhiteSource
from .file_source import FileSource
from .mock import MockSource
from .pinnacle import PinnacleSource

DEFAULT_FILE = "data/sample_odds.json"

# ── 出口分两类，别混 ────────────────────────────────────────────────
#
#   抓取侧（行情 / 抓 token / 站点侦察）
#       走 `sources.fetch_proxy`：一个**固定代理**（通常是本机 clash）。
#       理由：这些是用"僵尸号"做的只读动作，站点按 IP 限频/风控，
#       固定一个干净出口就够了，不需要一账号一 IP。
#
#   下注侧（下单 / 查余额）
#       走 `sources.proxy_pool`：泰国 IP 池，**每个真实账号固定一条**。
#       理由：账号隔离靠 IP 不同，共用出口等于没隔离。
#
# 两套互不影响：抓取侧改 clash 不会动到账号，反之亦然。
FETCH_PROXY_KEY = "fetch_proxy"
PROXY_POOL_KEY = "proxy_pool"

BUILDERS = {
    "mock": lambda spec, name: MockSource(book=name, seed=int(spec.get("seed") or 20261207)),
    "doowhite": lambda spec, name: DoowhiteSource(
        token=str(spec.get("token") or ""),
        api_v4_url=str(spec.get("api_v4_url") or "https://api-v4.yvqi4n.com"),
        origin=str(spec.get("origin") or "https://gc.yvqi4n.com"),
        timeout=float(spec.get("timeout") or 15),
        max_pages=int(spec.get("max_pages") or 10),
        endpoint=str(spec.get("endpoint") or "events"),
        page_size=int(spec.get("page_size") or 20),
        # 默认重试 3 次：走 clash 时偶尔会遇到瞬时 SSL EOF / 连接被重置，
        # 之前 retries=1（只再试一次、间隔 0.4s）经常救不回来，一轮 tick 就丢数据。
        # 显式写 retries: 0 仍可关闭重试。
        retries=(int(spec["retries"]) if spec.get("retries") is not None else 3),
        proxy=spec.get("proxy") or None,
        trust_env=bool(spec.get("trust_env", False)),
        book=name,
        token_env=str(spec.get("token_env") or "ODDSARB_DOOWHITE_TOKEN"),
        token_file=spec.get("token_file") or None,
        public_token=str(spec.get("public_token") or ""),
        public_token_file=spec.get("public_token_file") or None,
    ),
    "pinnacle": lambda spec, name: PinnacleSource(
        api_key=str(spec.get("api_key") or ""),
        base_url=str(spec.get("base_url") or "https://guest.api.arcadia.pinnacle.com"),
        origin=spec.get("origin") or None,
        device_uuid=str(spec.get("device_uuid") or "arb-tool-0001"),
        sport_id=int(spec.get("sport_id") or 12),
        timeout=float(spec.get("timeout") or 15),
        proxy=spec.get("proxy") or None,
        trust_env=bool(spec.get("trust_env", False)),
        book=name,
        api_key_env=str(spec.get("api_key_env") or "ODDSARB_PINNACLE_API_KEY"),
        api_key_file=spec.get("api_key_file") or None,
        account_name=str(spec.get("_account_name") or ""),
        account_session_file=spec.get("_account_session_file") or None,
        ps3838_base_url=str(spec.get("ps3838_base_url")
                            or "https://www.ps3838.com"),
        ps3838_enabled=bool(spec.get("ps3838_enabled", True)),
    ),
}


def _is_ps3838_account(row: dict) -> bool:
    """这个账号是不是平博（PS3838）账号？"""
    if not isinstance(row, dict):
        return False
    book = str(row.get("book") or "").strip().lower()
    if book in ("pinnacle", "ps3838"):
        return True
    login = str(row.get("login_url") or "").strip()
    if login:
        try:
            from urllib.parse import urlsplit
            host = (urlsplit(login if "://" in login else "https://" + login).hostname
                    or "").lower()
        except Exception:
            host = login.lower()
        if "ps3838" in host:
            return True
    return False


def find_pinnacle_account(cfg: dict[str, Any], spec: dict[str, Any] | None = None
                          ) -> dict[str, Any] | None:
    """找配置里的平博（PS3838）账号。

    优先级：`sources.books.pinnacle.account` 显式指定 > 面板里第一个启用的
    真实 PS3838 账号。只读账号元数据，不碰密码。
    """
    spec = spec or {}
    accounts = ((cfg.get("betting") or {}).get("accounts") or [])
    wanted = str(spec.get("account") or "").strip()
    if wanted:
        for row in accounts:
            if (isinstance(row, dict) and str(row.get("name") or "") == wanted
                    and row.get("enabled") is not False):
                return row
        return None
    for row in accounts:
        if not isinstance(row, dict):
            continue
        if row.get("enabled") is False or row.get("sandbox"):
            continue
        if _is_ps3838_account(row):
            return row
    return None


def fetch_proxy(cfg: dict[str, Any]) -> str:
    """抓取侧代理（行情/抓token/侦察）。

    优先级：config 的 `sources.fetch_proxy.value` > 环境变量 `ODDSARB_FETCH_PROXY`。
    都为空 → 空串（直连）。
    """
    import os

    src_cfg = cfg.get("sources") or {}
    spec = src_cfg.get(FETCH_PROXY_KEY) or {}
    if isinstance(spec, dict):
        if not spec.get("enabled", True):
            return ""
        v = str(spec.get("value") or "").strip()
        if v:
            return v
    return (os.environ.get("ODDSARB_FETCH_PROXY") or "").strip()


def build_proxy_pool(cfg: dict[str, Any]):
    """从 config 的 sources.proxy_pool 建 ProxyPool。没配/关了 → 空池（直连）。"""
    from ..proxypool import ProxyPool

    src_cfg = cfg.get("sources") or {}
    spec = src_cfg.get(PROXY_POOL_KEY) or {}
    if not isinstance(spec, dict) or not spec.get("enabled", False):
        return ProxyPool([])
    return ProxyPool.from_file(spec.get("file") or None, enabled=True)


def _apply_fetch_proxy(books: dict[str, dict], proxy: str,
                       pool) -> None:
    """给每本书定出口。

    - 默认：抓取侧代理（clash），所有书共用一条 —— 它们是同一批只读动作
    - `use_pool: true` 的书：改从 IP 池里按名字分配（少数场景，比如要把
      某一家当成"下注用"的源）
    - 已经手写 `proxy` 的：不动
    - `direct: true`（或 `proxy: direct`）的：**强制直连**，即使 fetch_proxy
      开着也不走代理（有些站点直连可通、走 clash 反而 SSL EOF）

    以前是"池子启用就覆盖全部"，导致抓行情也走一账号一 IP，
    既浪费 IP 又把风控分散到多个出口上（反而不稳）。
    """
    pooled: list[str] = []
    for name, spec in books.items():
        raw_proxy = str(spec.get("proxy") or "").strip()
        if spec.get("direct") or raw_proxy.lower() in ("direct", "none", "off", "直连"):
            spec["proxy"] = ""
            spec["_proxy_from"] = "direct"
            continue
        if raw_proxy:
            spec["_proxy_from"] = "manual"
            continue
        if spec.get("use_pool") and pool:
            pooled.append(name)
            continue
        if proxy:
            spec["proxy"] = proxy
            spec["_proxy_from"] = "fetch"
        else:
            spec["proxy"] = ""
            spec["_proxy_from"] = "direct"
    if pooled and pool:
        assigned = pool.assign(pooled)
        for name in pooled:
            spec = books[name]
            spec["proxy"] = assigned.get(name, "")
            spec["_proxy_from"] = "pool"


def build_sources(cfg: dict[str, Any]) -> dict[str, OddsSource]:
    """按 cfg["sources"] 建数据源字典 {book_name: source}。

    mock / file 模式固定返回 soft + pinnacle 两个源（用同一个 mock / 同一个 JSON
    文件切片），保持和 engine 的两角色约定一致。
    """
    src_cfg = cfg.get("sources") or {}
    pool = build_proxy_pool(cfg)
    mode = str(src_cfg.get("mode") or "mock").lower()

    if mode == "file":
        p = _data_path(cfg.get("data_file") or DEFAULT_FILE)
        return {
            SOFT_BOOK: FileSource(p, name=SOFT_BOOK, book=SOFT_BOOK),
            SHARP_BOOK: FileSource(p, name=SHARP_BOOK, book=SHARP_BOOK),
        }

    if mode != "live":
        return {
            SOFT_BOOK: MockSource(book=SOFT_BOOK),
            SHARP_BOOK: MockSource(book=SHARP_BOOK),
        }

    books = src_cfg.get("books") or {}
    if not isinstance(books, dict) or not books:
        raise ValueError("sources.mode=live 时必须配置 sources.books（soft / pinnacle）")

    out: dict[str, OddsSource] = {}
    # 先把所有启用的书的 spec 归拢，统一分配代理，再逐个建源
    specs: dict[str, dict] = {}
    for name, raw in books.items():
        spec = dict(raw or {})
        if spec.get("enabled") is False:
            continue
        specs[name] = spec
    _apply_fetch_proxy(specs, fetch_proxy(cfg), pool)

    for name, spec in specs.items():
        kind = str(spec.get("type") or "").lower()
        if kind == "file":
            out[name] = FileSource(_data_path(spec.get("path") or cfg.get("data_file") or DEFAULT_FILE),
                                   name=name, book=spec.get("book") or name)
            continue
        builder = BUILDERS.get(kind)
        if builder is None:
            raise ValueError("未知的数据源类型 %r（book=%s），可选: %s"
                             % (kind, name, ", ".join(sorted(BUILDERS))))
        if kind == "pinnacle":
            # 面板里加了 PS3838（平博）账号就优先用账号接口；没有就保持 guest
            acc = find_pinnacle_account(cfg, spec)
            if acc is not None:
                spec["_account_name"] = str(acc.get("name") or "")
                spec["_account_session_file"] = (
                    spec.get("account_session_file")
                    or acc.get("session_file") or None)
        src = builder(spec, name)
        # 记下这本书的出口来源（面板显示用），别让它丢在临时 spec 里
        try:
            src.proxy_from = spec.get("_proxy_from", "")
        except Exception:
            pass
        out[name] = src

    if not out:
        raise ValueError("sources.books 全部被禁用，没有任何数据源")
    return out


def describe_sources(sources: dict[str, OddsSource]) -> dict[str, str]:
    """给页面/API 用的人类可读描述：{book: "doowhite" 之类}。"""
    out = {}
    for name, src in sources.items():
        out[name] = type(src).__name__.replace("Source", "").lower() or name
    return out


def _data_path(raw: Any) -> Path:
    p = Path(str(raw))
    return p if p.is_absolute() else project_root() / p
