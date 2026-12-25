"""赔率数据源。

设计要点
--------
每个数据源只做一件事：`fetch() -> list[Event]`。
上层（engine）不关心数据从哪来，只关心拿到的是一批规范化的 Event。

内置实现
--------
MockSource   : 造出来的假数据，用来开发 / 演示 / 跑测试
FileSource   : 从本地 JSON 文件读（离线复盘、或把别处抓到的数据喂进来）

要接真实站点，照 FileSource 的样子写一个新类即可。注意：真实场景下要先确认
目标站点的服务条款和当地法律，本仓库只提供只读的只读计算，不做任何自动下注。
"""

from __future__ import annotations

from pathlib import Path
from typing import Protocol, runtime_checkable

from ..models import Event

# 引擎认的两个角色名。数据源字典的 key 必须对上，engine 才找得到"软庄/锐庄"。
SOFT_BOOK = "soft"        # 实际能下的那家（会拿来和锐庄的反向边做套利）
SHARP_BOOK = "pinnacle"   # 当"真实概率"基准的那家


@runtime_checkable
class OddsSource(Protocol):
    """数据源协议。任何有 name 属性和 fetch() 方法的对象都算。"""

    name: str

    def fetch(self) -> list[Event]:
        ...


class SourceError(RuntimeError):
    """数据源取数失败。engine 会捕获并记进 last_error，不会让轮询线程挂掉。"""


# 默认的凭证文件位置（仓库外，权限建议 600）。优先级：显式参数 > 环境变量 > 文件。
DEFAULT_TOKEN_FILE = "~/.dsh/doowhite_token"
DEFAULT_KEY_FILE = "~/.dsh/pinnacle_api_key"


def read_secret_file(path: str | None) -> str:
    """从一行文本里读密钥；文件不存在/读不了就返回空串（不报错、不打印内容）。"""
    if not path:
        return ""
    try:
        p = Path(str(path)).expanduser()
        if p.is_file():
            return p.read_text(encoding="utf-8").strip()
    except OSError:
        pass
    return ""
