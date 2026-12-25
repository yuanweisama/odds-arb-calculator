"""数据源包。

对外只暴露三件事：协议（`OddsSource`）、角色名（`SOFT_BOOK`/`SHARP_BOOK`）、
按配置建源的工厂（`build_sources`）。

实现：

    mock.py         确定性假数据（开发 / 演示 / 测试）
    file_source.py  本地 JSON（离线复盘）
    doowhite.py     实时行情 REST（token 鉴权，只读）
    pinnacle.py     参考盘 Arcadia guest 接口（api_key，只读）
"""

from .base import SHARP_BOOK, SOFT_BOOK, OddsSource, SourceError
from .doowhite import AuthError, DoowhiteSource
from .factory import build_proxy_pool, build_sources, describe_sources
from .file_source import FileSource
from .mock import MockSource, build_events
from .pinnacle import PinnacleSource

__all__ = [
    "OddsSource",
    "SourceError",
    "AuthError",
    "SOFT_BOOK",
    "SHARP_BOOK",
    "MockSource",
    "FileSource",
    "DoowhiteSource",
    "PinnacleSource",
    "build_sources",
    "build_proxy_pool",
    "describe_sources",
    "build_events",
]
