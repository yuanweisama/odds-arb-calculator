"""赛事与盘口匹配。

同一场比赛在两家庄家的写法经常不一样：
    "Natus Vincere" vs "NAVI"
    "Gen.G"         vs "GEN"
    "PSG.LGD"       vs "LGD"
所以要做三件事：
    1. 归一化（去噪词、去符号、统一大小写、查别名表）
    2. 模糊相似度（difflib.SequenceMatcher，比编辑距离更适合缩写）
    3. 盘口对齐（类型 + 局数 + 让分线，主客可能互换，线要取反）

这套东西的核心难点不是算法，是**别名表**。真实项目里这张表要长期维护。
"""

from __future__ import annotations

import re
from difflib import SequenceMatcher
from typing import Iterable, Optional

from .games import game_norm
from .models import Event, Market

# 队名里的噪音词，归一化时直接删掉
_NOISE = re.compile(
    r"\b(esports?|gaming|team|club|clan|gg|电子竞技|战队|俱乐部)\b",
    re.IGNORECASE,
)
# 跨项目兜底要求的最低相似度（保留常量，供诊断/测试引用）
CROSS_GAME_MIN_SCORE = 0.85
_NON_WORD = re.compile(r"[^\w\u4e00-\u9fff]+")

# 常见简称映射：归一化后的名字 → 标准名
ALIASES: dict[str, str] = {
    "natus vincere": "navi",
    "natusvincere": "navi",
    "faze clan": "faze",
    "fazeclan": "faze",
    "geng": "gen",
    "gen g": "gen",
    "psg lgd": "lgd",
    "psglgd": "lgd",
    "team spirit": "spirit",
    "team liquid": "liquid",
    "g2 esports": "g2",
    "t1": "t1",
    "skt t1": "t1",
}


def register_aliases(mapping: dict[str, str]) -> None:
    """追加别名（配置文件里读到 team_aliases 时调用）。"""
    for k, v in (mapping or {}).items():
        ALIASES[norm_key(k)] = norm_key(v)


def norm_key(name: str) -> str:
    """归一化第一遍：小写、去符号、压空格。"""
    s = (name or "").strip().lower()
    s = _NON_WORD.sub(" ", s)
    s = _NOISE.sub(" ", s)
    return " ".join(s.split())


def norm_name(name: str) -> str:
    """归一化完整流程：norm_key 之后再过一遍别名表。"""
    k = norm_key(name)
    return ALIASES.get(k, k)


def similar(a: str, b: str) -> float:
    """两个队名的相似度，0..1。

    >>> similar("NAVI", "Natus Vincere")
    1.0
    >>> similar("FaZe", "FaZe Clan")
    1.0
    """
    ka, kb = norm_name(a), norm_name(b)
    if not ka or not kb:
        return 0.0
    if ka == kb:
        return 1.0
    # 缩写当作前缀/子串处理，SequenceMatcher 对 "gen" vs "geng" 也能给 0.85+
    if ka in kb or kb in ka:
        return 0.9
    return SequenceMatcher(None, ka, kb).ratio()


def _same_game(a: Event, b: Event) -> bool:
    """两场比赛是不是同一个项目。

    用 `games.game_norm` 归一化后再比 —— 以前直接比 `a.game != b.game`，
    只要一边项目名写法不同（"LOL" vs "LoL" / "LEAGUE OF LEGENDS"），
    整场比赛就凭空消失，日志里还看不出任何痕迹。
    任意一边认不出来（空串）时放行，交给队名相似度去判断。
    """
    ga, gb = game_norm(getattr(a, "game", "")), game_norm(getattr(b, "game", ""))
    if not ga or not gb:
        return True
    return ga == gb


def match_events(
    left: Iterable[Event],
    right: Iterable[Event],
    threshold: float = 0.7,
) -> list[tuple[Event, Event]]:
    """为 left 里每场比赛找 right 里最像的一场。

    同一游戏、同一对阵（考虑主客互换），相似度超过阈值才算匹配。
    返回 [(left_event, right_event), ...]，按相似度降序。

    "同一游戏"这一步用 `_same_game()`，它对项目名做归一化 —— 这是
    "平博全都没配上"的直接原因之一：doowhite 写 `LOL`、pinnacle 写
    `LoL - LCK`，旧代码硬比较字符串，两边永远不相等。
    """
    right_pool = [e for e in right if e.markets]
    pairs: list[tuple[float, Event, Event]] = []
    for a in left:
        if not a.markets:
            continue
        best: Optional[tuple[float, Event]] = None
        for b in right_pool:
            if not _same_game(a, b):
                continue
            score = max(
                min(similar(a.home, b.home), similar(a.away, b.away)),
                min(similar(a.home, b.away), similar(a.away, b.home)),
            )
            if best is None or score > best[0]:
                best = (score, b)
        if best and best[0] >= threshold:
            pairs.append((best[0], a, best[1]))
    pairs.sort(key=lambda x: -x[0])
    return [(a, b) for _s, a, b in pairs]


def swapped(a: Event, b: Event) -> bool:
    """两场比赛的主客是否对调（用于让分线取反）。"""
    same = similar(a.home, b.home) + similar(a.away, b.away)
    cross = similar(a.home, b.away) + similar(a.away, b.home)
    return cross > same


def match_markets(
    left: Event,
    right: Event,
    reverse: Optional[bool] = None,
) -> list[tuple[Market, Market]]:
    """对齐两场比赛里同类型、同局数、同线的盘口。

    reverse=True 时把 right 的让分线取反（因为主客对调了）。
    """
    if reverse is None:
        reverse = swapped(left, right)

    index: dict[tuple, Market] = {}
    for m in right.markets:
        key = m.align_key()
        if reverse and key[2] is not None:
            key = (key[0], key[1], -key[2])
        index.setdefault(key, m)

    out: list[tuple[Market, Market]] = []
    for m in left.markets:
        hit = index.get(m.align_key())
        if hit is not None:
            out.append((m, hit))
    return out
