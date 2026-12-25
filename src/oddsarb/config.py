"""配置加载 / 保存。

跨平台注意事项（Windows + Linux 都要能跑）
-------------------------------------------
- 路径一律用 pathlib，不拼字符串
- 配置文件默认放在 exe/脚本旁边（frozen 时是 exe 所在目录）
- 编码固定 utf-8，`yaml.safe_dump(allow_unicode=True)` 保证中文可读
"""

from __future__ import annotations

import os
import sys
from pathlib import Path
from typing import Any

try:
    import yaml
except ImportError:  # pragma: no cover
    yaml = None  # type: ignore


def project_root() -> Path:
    """src/oddsarb/config.py → 上两级 = 项目根。frozen 时用 exe 所在目录。"""
    if getattr(sys, "frozen", False):
        return Path(sys.executable).resolve().parent
    return Path(__file__).resolve().parent.parent.parent


DEFAULT_CONFIG: dict[str, Any] = {
    "local": {"host": "127.0.0.1", "port": 8800, "poll_sec": 5},
    # mock | file | live；live 时按 sources.books 建真实数据源
    "sources": {
        "mode": "mock",
        # 抓取侧代理（行情 / 抓 token / 侦察）：固定一条，通常指向本机 clash。
        # 和下面的 proxy_pool 是两回事，别混。
        "fetch_proxy": {"enabled": True, "value": ""},
        # 下注侧出口池：**只**给真实账号（下单/查余额）用，一账号一 IP。
        # 池子文件权限 600，不进仓库。
        "proxy_pool": {
            "enabled": False,
            "file": "~/.dsh/proxy_pool",
            "assign_accounts": True,
        },
        "books": {
            # soft = 引擎里"能下注的软庄"角色，默认用 doowhite 实时行情
            "soft": {
                "type": "doowhite",
                "enabled": True,
                "token": "",                       # 留空 → 环境变量 ODDSARB_DOOWHITE_TOKEN
                "public_token": "",                # 留空 → 环境变量 ODDSARB_DOOWHITE_PUBLIC_TOKEN
                "api_v4_url": "https://api-v4.yvqi4n.com",
                "origin": "https://gc.yvqi4n.com",
                "endpoint": "events",
                "max_pages": 10,
                "page_size": 60,
                "timeout": 15,
            },
            # pinnacle = 引擎里"真实概率基准"角色
            "pinnacle": {
                "type": "pinnacle",
                "enabled": True,
                "api_key": "",                     # 留空 → 环境变量 ODDSARB_PINNACLE_API_KEY
                "base_url": "https://guest.api.arcadia.pinnacle.com",
                "origin": "https://www.pinnacle.com",
                "proxy": "",
                "sport_id": 12,
                "device_uuid": "arb-tool-0001",
                "timeout": 15,
            },
        },
    },
    "data_file": "data/sample_odds.json",
    "strategy": {
        "decision_mode": "surebet",
        "devig_method": "power",
        "min_odds": 1.1,
        "max_odds": 6.0,
        "min_profit_pct": 1.0,
        "max_profit_pct": 200.0,
        "min_ev_pct": 1.0,
        "min_pin_odds": 1.2,
        "max_pin_odds": 4.0,
        "fixed_stake": 500.0,
        "bankroll": 1000.0,
        "low_odds_stake": 50.0,
        "max_stake": 800.0,
        "stake_tiers": [
            {"max_odds": 1.7, "fraction": 0.05},
            {"max_odds": 99.0, "fraction": 0.035},
        ],
        "bet_max_age_sec": 15.0,
        "odds_max_age_sec": 45.0,
        "bet_interval_sec": 180.0,
        "max_bets_per_match": 1,
        "bet_limit_scope": "market",
        "max_total_stake": 0.0,
        "max_total_bets": 0,
        "min_balance": 0.0,
        "max_balance": 0.0,
        "no_live_rebet": False,
    },
    "betting": {
        "enabled": False,
        "sandbox_base": "http://127.0.0.1:18080",
        "timeout": 10,
        "allow_shared_proxy": False,
        # 下单明细落盘：面板「模拟下单记录」和 tools/show_bets.py 都读它
        "record": True,
        "record_file": "data/bet_records/bets.jsonl",
        # ---- 真实下单（默认全关，三道闸缺一不可）----
        # 1) 这里必须 true
        "live_enabled": False,
        # 2) 面板上勾「真实模式」（默认关，重启回到关）
        # 3) 单注 / 每日笔数上限
        "live_max_stake": 0.0,
        "live_max_bets_per_day": 20,
        "accounts": [],
    },
    "matching": {"threshold": 0.7},
    "team_aliases": {},
}


def load_config(path: str | Path | None = None) -> tuple[dict[str, Any], Path]:
    """读配置。文件不存在时返回默认值（不写盘，由调用方决定要不要存）。"""
    p = Path(path) if path else project_root() / "config.yaml"
    cfg: dict[str, Any] = {}
    if p.exists() and yaml is not None:
        try:
            loaded = yaml.safe_load(p.read_text(encoding="utf-8"))
            if isinstance(loaded, dict):
                cfg = loaded
        except Exception:
            cfg = {}
    return merge_defaults(cfg), p


def merge_defaults(cfg: dict[str, Any]) -> dict[str, Any]:
    """把缺的键补上默认值。

    递归合并嵌套 dict（`sources.books.soft` 只写一半时不会把 pinnacle 冲掉），
    列表整体替换；用户额外加的键保留。
    """
    return _deep_merge(DEFAULT_CONFIG, cfg)


def _deep_merge(base: dict[str, Any], over: dict[str, Any]) -> dict[str, Any]:
    out = dict(base)
    for k, v in (over or {}).items():
        if isinstance(v, dict) and isinstance(out.get(k), dict):
            out[k] = _deep_merge(out[k], v)
        else:
            out[k] = v
    return out


def save_config(cfg: dict[str, Any], path: str | Path | None = None) -> Path:
    """写回 YAML。失败时抛异常（调用方负责提示）。"""
    if yaml is None:
        raise RuntimeError("未安装 PyYAML，无法保存配置")
    p = Path(path) if path else project_root() / "config.yaml"
    p.parent.mkdir(parents=True, exist_ok=True)
    text = yaml.safe_dump(cfg, allow_unicode=True, sort_keys=False)
    # 先写临时文件再替换，避免断电写坏配置
    tmp = p.with_suffix(p.suffix + ".tmp")
    tmp.write_text(text, encoding="utf-8")
    os.replace(tmp, p)
    return p
