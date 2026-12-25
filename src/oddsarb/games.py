"""项目名（游戏）归一化：两家庄家写法不一样，统一成内部标准名。

为什么单独一个模块
------------------
doowhite 的 `game_name` 和 pinnacle 联赛名前缀写法完全不同：

    doowhite : "CS2" / "LEAGUE OF LEGENDS" / "ARENA OF VALOR"
    pinnacle : "Counter-Strike 2 - PGL Major" / "LoL - LCK" / "Arena of Valor - ..."

以前两边各有一张 `_GAME_ALIASES`，**内容不一致**，而且 match_events 里
`a.game != b.game` 是硬过滤 —— 只要一边没认出来（比如 pinnacle 的 "LoL"），
这场比赛就永远配不上，而且界面上看不出原因（只显示"配对 0"）。

这里把别名表合并成一张 `GAME_ALIASES`，两边都调 `game_norm()`。
认不出来的返回大写原名（保持旧行为，不会把未知项目硬塞成某个已知项目）。
"""

from __future__ import annotations

import re

# 站点写法（大写）→ 内部标准名
GAME_ALIASES: dict[str, str] = {
    # Counter-Strike
    "CS": "CSGO",
    "CS2": "CSGO",
    "CS:GO": "CSGO",
    "CSGO": "CSGO",
    "COUNTER-STRIKE": "CSGO",
    "COUNTER STRIKE": "CSGO",
    "COUNTER-STRIKE 2": "CSGO",
    "COUNTER STRIKE 2": "CSGO",
    # Dota
    "DOTA": "DOTA2",
    "DOTA 2": "DOTA2",
    "DOTA2": "DOTA2",
    "DEFENSE OF THE ANCIENTS": "DOTA2",
    # League of Legends
    "LOL": "LOL",
    "LOL: WILD RIFT": "LOL",
    "LEAGUE OF LEGENDS": "LOL",
    "LEAGUE OF LEGENDS: WILD RIFT": "LOL",
    "WILD RIFT": "LOL",
    # Valorant
    "VAL": "VALORANT",
    "VALORANT": "VALORANT",
    # Call of Duty
    "COD": "COD",
    "CALL OF DUTY": "COD",
    "CALL OF DUTY: WARZONE": "COD",
    "WARZONE": "COD",
    # Honor of Kings / King of Glory
    "KOG": "KOG",
    "KING OF GLORY": "KOG",
    "HONOR OF KINGS": "KOG",
    # 移动端 MOBA
    "MOBILE LEGEND": "MOBILE LEGEND",
    "MOBILE LEGENDS": "MOBILE LEGEND",
    "MOBILE LEGENDS: BANG BANG": "MOBILE LEGEND",
    "MLBB": "MOBILE LEGEND",
    # Arena of Valor / 传说对决
    "ARENA OF VALOR": "ARENA OF VALOR",
    "AOV": "ARENA OF VALOR",
    # 暴雪系
    "STARCRAFT": "STARCRAFT II",
    "STARCRAFT 2": "STARCRAFT II",
    "STARCRAFT II": "STARCRAFT II",
    "WARCRAFT": "WARCRAFT III",
    "WARCRAFT 3": "WARCRAFT III",
    "WARCRAFT III": "WARCRAFT III",
    "OVERWATCH": "OVERWATCH",
    "OVERWATCH 2": "OVERWATCH",
    # 其它常见电竞项目
    "R6": "RAINBOW SIX",
    "RAINBOW SIX": "RAINBOW SIX",
    "RAINBOW SIX SIEGE": "RAINBOW SIX",
    "RLC": "ROCKET LEAGUE",
    "ROCKET LEAGUE": "ROCKET LEAGUE",
    "PUBG": "PUBG",
    "PUBG MOBILE": "PUBG MOBILE",
    "FREE FIRE": "FREE FIRE",
    "APEX": "APEX LEGENDS",
    "APEX LEGENDS": "APEX LEGENDS",
    "TEKKEN": "TEKKEN",
    "TEKKEN 8": "TEKKEN",
    "STREET FIGHTER": "STREET FIGHTER",
    "STREET FIGHTER 6": "STREET FIGHTER",
    "FIFA": "FIFA",
    "EA FC": "FIFA",
    "EA SPORTS FC": "FIFA",
    "NBA 2K": "NBA 2K",
}

# 一家有、另一家从来不开的项目（用于诊断里给"对方不开这个项目"而不是"配错"）
# 这张表只用来解释原因，不参与匹配。
NEVER_SHARED_HINT = {
    "ARENA OF VALOR": "pinnacle 一般不开",
    "MOBILE LEGEND": "pinnacle 一般不开",
    "STARCRAFT II": "pinnacle 一般不开",
    "WARCRAFT III": "pinnacle 一般不开",
    "LOL": "pinnacle 只有部分联赛",
}

_SPLIT = re.compile(r"\s*[-–—:|/]\s*")

# 联赛名里不写项目前缀时（"ESL Pro League" / "DreamLeague Season 30"），
# 用关键词兜底。顺序有讲究：更具体的放前面。
_KEYWORDS: tuple[tuple[str, str], ...] = (
    ("COUNTER-STRIKE", "CSGO"),
    ("COUNTER STRIKE", "CSGO"),
    ("CS2", "CSGO"),
    ("CSGO", "CSGO"),
    ("CS:GO", "CSGO"),
    ("DOTA", "DOTA2"),
    ("LEAGUE OF LEGENDS", "LOL"),
    ("WILD RIFT", "LOL"),
    ("VALORANT", "VALORANT"),
    ("CALL OF DUTY", "COD"),
    ("WARZONE", "COD"),
    ("HONOR OF KINGS", "KOG"),
    ("KING OF GLORY", "KOG"),
    ("MOBILE LEGEND", "MOBILE LEGEND"),
    ("ARENA OF VALOR", "ARENA OF VALOR"),
    ("STARCRAFT", "STARCRAFT II"),
    ("WARCRAFT", "WARCRAFT III"),
    ("OVERWATCH", "OVERWATCH"),
    ("RAINBOW SIX", "RAINBOW SIX"),
    ("ROCKET LEAGUE", "ROCKET LEAGUE"),
    ("APEX", "APEX LEGENDS"),
    ("TEKKEN", "TEKKEN"),
    ("STREET FIGHTER", "STREET FIGHTER"),
    # 联赛名兜底（doowhite 的 competition_name 常常只写联赛、不带项目）
    ("PGL MAJOR", "CSGO"),
    ("ESL PRO LEAGUE", "CSGO"),
    ("ESL CHALLENGER", "CSGO"),
    ("BLAST", "CSGO"),
    ("IEM", "CSGO"),
    ("FACEIT", "CSGO"),
    ("DREAMLEAGUE", "DOTA2"),
    ("DREAM LEAGUE", "DOTA2"),
    ("ESL ONE", "DOTA2"),
    ("THE INTERNATIONAL", "DOTA2"),
    ("VCT", "VALORANT"),
    ("CHAMPIONS TOUR", "VALORANT"),
    ("LCK", "LOL"),
    ("LPL", "LOL"),
    ("LEC", "LOL"),
    ("MSI", "LOL"),
    ("MLBB", "MOBILE LEGEND"),
    ("AIC", "ARENA OF VALOR"),
)


def raw_key(name: object) -> str:
    """去掉首尾空白、压内部空格、转大写。不做别名。"""
    return " ".join(str(name or "").strip().upper().split())


def game_norm(name: object) -> str:
    """站点项目名 / 联赛名 → 内部标准 game。

    既吃 "CS2" 也吃 "CS2 - PGL Major"（只取第一段），也吃
    "2026 ESL Challenger League Season 52"（按关键词兜底）。

    >>> game_norm("CS2")
    'CSGO'
    >>> game_norm("League of Legends - LCK")
    'LOL'
    >>> game_norm("Some New Game")
    'SOME NEW GAME'
    """
    k = raw_key(name)
    if not k:
        return ""
    hit = _alias_lookup(k)
    if hit:
        return hit
    # 联赛名："CS2 - PGL Major" → 只看第一段。
    # 注意 "Counter-Strike 2 - PGL Major" 这种**项目名自己带横线**的情况：
    # 按 "-" 切开会得到 "COUNTER"，所以要先试前两段拼起来（"COUNTER-STRIKE 2"）。
    parts = _SPLIT.split(k)
    for n in (2, 3):
        if len(parts) >= n:
            hit = _alias_lookup(_rejoin(parts[:n]))
            if hit:
                return hit
    head = parts[0].strip() if parts else k
    if head and head != k:
        hit = _alias_lookup(head)
        if hit:
            return hit
    # 关键词兜底（联赛名里没写项目前缀时，如 "2026 ESL Challenger League ..."）
    for kw, game in _KEYWORDS:
        if kw in k:
            return game
    # 实在认不出来：保留旧行为 —— 短名字返回第一段，长名字返回整串
    if head and head != k and len(head) <= 24:
        return head
    return k


def _rejoin(parts: list[str]) -> str:
    """"COUNTER", "STRIKE 2" → "COUNTER-STRIKE 2"（也生成空格版本一起试）。"""
    if not parts:
        return ""
    joined = parts[0]
    for p in parts[1:]:
        joined += "-" + p
    return joined


def _alias_lookup(text: str) -> str | None:
    """按几种常见的连接写法查一遍别名表。"""
    if text in GAME_ALIASES:
        return GAME_ALIASES[text]
    alt = text.replace("-", " ")
    alt = " ".join(alt.split())
    if alt in GAME_ALIASES:
        return GAME_ALIASES[alt]
    alt2 = text.replace("-", "")
    if alt2 in GAME_ALIASES:
        return GAME_ALIASES[alt2]
    return None


def game_aliases_equivalent(a: object, b: object) -> bool:
    """两个 game 名是不是同一个项目（都经过 game_norm 之后比较）。"""
    ga, gb = game_norm(a), game_norm(b)
    return bool(ga) and ga == gb
