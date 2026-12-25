"""匹配诊断：为什么"平博全都没配上"？

以前面板只显示一个数字（`配对 0`），下面什么原因都没有。用户看到的就是
"平博匹配不上"，但到底是

    A. 平博根本没拉到数据（网络/代理/IP 封锁）
    B. 拉到了，但项目和软庄完全不重叠（数据源本身的覆盖面差异）
    C. 项目重叠，但队名写法差太多（缺别名 → 归一化后相似度不够）
    D. 队名配上了，但盘口类型/局数/让分线对不上（比如只有整场胜负 vs 只有单局盘）

这四种的判断方法和该改的地方完全不同。`diagnose()` 把一轮快照跑一遍，
逐层给出数量、样例和"下一步该做什么"，面板上直接显示成诊断表。

设计约束
--------
- **只读**：不修改任何 Event，也不触发额外网络请求（网络问题只能看
  `book_errors`，它由 engine 抓取失败时填好了）。
- 纯函数：输入两家的 Event 列表 + 参数，输出可 JSON 序列化的 dict，
  方便测试直接断言。
"""

from __future__ import annotations

from collections import Counter
from typing import Any, Iterable, Optional

from .games import NEVER_SHARED_HINT, game_norm
from .matcher import match_events, similar

# 一次诊断最多带多少个样例，避免快照包太大
SAMPLE_LIMIT = 5
# 候选对里"最接近但没过阈值"的取多少个
NEAR_LIMIT = 30


def _has_markets(e: Any) -> bool:
    return bool(getattr(e, "markets", ()))


def _games_of(events: Iterable[Any]) -> Counter:
    c: Counter = Counter()
    for e in events:
        if getattr(e, "game", ""):
            c[str(e.game)] += 1
    return c


def _best_candidate(a: Any, pool: list[Any]) -> tuple[float, Optional[Any]]:
    """同一项目里，a 和 pool 中某场比赛最高的队名相似度。"""
    best_s, best_e = 0.0, None
    for b in pool:
        if a.game and b.game and a.game != b.game:
            continue
        s = max(
            min(similar(a.home, b.home), similar(a.away, b.away)),
            min(similar(a.home, b.away), similar(a.away, b.home)),
        )
        if s > best_s:
            best_s, best_e = s, b
    return best_s, best_e


def _fmt_event(e: Any) -> dict:
    return {
        "game": getattr(e, "game", ""),
        "league": getattr(e, "league", ""),
        "home": getattr(e, "home", ""),
        "away": getattr(e, "away", ""),
        "markets": len(getattr(e, "markets", ()) or ()),
        "status": getattr(e, "status", ""),
    }


def diagnose(
    soft: Iterable[Any],
    sharp: Iterable[Any],
    *,
    soft_errors: Optional[dict] = None,
    sharp_errors: Optional[dict] = None,
    threshold: float = 0.7,
    near_threshold: float = 0.55,
    sample_limit: int = SAMPLE_LIMIT,
) -> dict:
    """跑一层层诊断，返回可 JSON 化的结果。

    返回字段
    --------
    stage       最卡的那一层：`no_sharp` / `no_soft` / `no_overlap_game` /
                `no_team_match` / `no_market_overlap` / `ok`
    headline    一句话结论（面板顶部直接显示）
    advice      下一步该做什么（人是真该改代码，还是数据源就这么点）
    soft / sharp  两家的基本计数（events / with_markets / games / errors）
    games       两边项目分布 + 交集 / 只有一边有的
    pairs       配上的场次数
    near        "差一点"的候选（相似度在 near_threshold..threshold 之间）
    market_overlap  配上的场次里盘口类型对不上的计数
    """
    soft = list(soft or [])
    sharp = list(sharp or [])
    soft_errors = dict(soft_errors or {})
    sharp_errors = dict(sharp_errors or {})

    soft_g = _games_of(soft)
    sharp_g = _games_of(sharp)
    shared = sorted(set(soft_g) & set(sharp_g))
    soft_only = sorted(set(soft_g) - set(sharp_g))
    sharp_only = sorted(set(sharp_g) - set(soft_g))

    pairs = match_events(soft, sharp, threshold=threshold) if (soft and sharp) else []

    # ---- 配上的场次：盘口有没有重叠 ----
    market_pairs = 0
    market_none = 0
    market_by_type: Counter = Counter()
    market_samples: list[dict] = []
    for se, pe in pairs:
        keys_a = {(m.market_type, m.map_index or 0) for m in se.markets}
        keys_b = {(m.market_type, m.map_index or 0) for m in pe.markets}
        common = keys_a & keys_b
        if common:
            market_pairs += 1
            for k in common:
                market_by_type[k[0]] += 1
        else:
            market_none += 1
            if len(market_samples) < sample_limit:
                market_samples.append({
                    "match": se.title,
                    "soft_markets": sorted({m.market_type for m in se.markets}),
                    "sharp_markets": sorted({m.market_type for m in pe.markets}),
                })

    # ---- 没配上的：找"最接近"的候选，给用户看差在哪 ----
    matched_ids = {id(se) for se, _ in pairs}
    sharp_pool = [e for e in sharp if _has_markets(e)]
    near: list[dict] = []
    for se in soft:
        if id(se) in matched_ids or not _has_markets(se):
            continue
        score, cand = _best_candidate(se, sharp_pool)
        if cand is None or score < near_threshold:
            continue
        near.append({
            "soft": se.title,
            "sharp": cand.title,
            "score": round(score, 3),
            "game": se.game,
            "soft_names": [se.home, se.away],
            "sharp_names": [cand.home, cand.away],
        })
    near.sort(key=lambda r: -r["score"])
    near = near[:NEAR_LIMIT]

    # ---- 定级 ----
    stage = "ok"
    headline = ""
    advice = ""

    if sharp_errors and not sharp:
        stage = "no_sharp"
        msg = "; ".join("%s=%s" % (k, v) for k, v in sharp_errors.items())
        headline = "锐庄（pinnacle）完全没有数据：%s" % (msg or "未知错误")
        advice = (
            "这不是队名匹配问题，是锐庄整条链路断了。pinnacle 的 guest 接口"
            "对 IP 地区敏感：没有海外出口时直连就是 ConnectTimeout，"
            "用国内/被墙 IP 打过去还可能 451。"
            "先跑 tools/net_doctor.py 看出口 IP 和平博通不通；"
            "拿到能用的代理后填 sources.books.pinnacle.proxy（面板「数据源代理」也行），"
            "再跑 tools/check_live.py --only pinnacle 确认。"
        )
    elif not sharp:
        stage = "no_sharp"
        headline = "锐庄（pinnacle）没有任何赛事数据"
        advice = "检查 sources.books.pinnacle 是否 enabled，以及网络是否可达。"
    elif soft_errors and not soft:
        stage = "no_soft"
        headline = "软庄（doowhite）没有数据：%s" % "; ".join(
            "%s=%s" % kv for kv in soft_errors.items())
        advice = "token 大概率过期了，用 tools/from_launch_url.py 换一个。"
    elif not soft:
        stage = "no_soft"
        headline = "软庄（doowhite）没有任何赛事数据"
        advice = "检查 sources.books.soft 是否 enabled、token 是否有效。"
    elif not shared:
        stage = "no_overlap_game"
        headline = "两家没有一个共同项目，所以一场都配不上"
        advice = ("这是数据源覆盖面差异，不是 bug。软庄独有：%s；锐庄独有：%s。"
                  % (", ".join(soft_only) or "无", ", ".join(sharp_only) or "无"))
    elif not pairs:
        stage = "no_team_match"
        what = ("最接近的一对也只有 %.2f（阈值 %.2f）：%s ↔ %s"
                % (near[0]["score"], threshold, near[0]["soft"], near[0]["sharp"])
                if near else "同项目里没有任何一场队名接近的候选")
        headline = "有共同项目（%s），但没有一场队名相似度过阈值。%s" % (
            ", ".join(shared), what)
        advice = (
            "补别名表：config.yaml 的 team_aliases 里加 "
            "\"软庄写法\": \"锐庄写法\"，或者调低 matching.threshold。"
            "面板上「差一点」那张表就是候选清单。"
        )
    elif market_none and not market_pairs:
        stage = "no_market_overlap"
        headline = "配上了 %d 场，但盘口类型/局数/让分线一条都对不上" % len(pairs)
        advice = (
            "典型的「软庄只有整场胜负、平博只有单局盘」。"
            "在 sources 侧补平博的 team_total / 单局盘解析，或接受只能看单边。"
        )

    return {
        "stage": stage,
        "headline": headline,
        "advice": advice,
        "threshold": threshold,
        "soft": {
            "events": len(soft),
            "with_markets": sum(1 for e in soft if _has_markets(e)),
            "games": dict(soft_g.most_common()),
            "errors": soft_errors,
            "sample": [_fmt_event(e) for e in soft[:sample_limit]],
        },
        "sharp": {
            "events": len(sharp),
            "with_markets": sum(1 for e in sharp if _has_markets(e)),
            "games": dict(sharp_g.most_common()),
            "errors": sharp_errors,
            "sample": [_fmt_event(e) for e in sharp[:sample_limit]],
        },
        "games": {
            "soft": dict(soft_g.most_common()),
            "sharp": dict(sharp_g.most_common()),
            "shared": shared,
            "soft_only": soft_only,
            "sharp_only": sharp_only,
            "soft_only_hint": {g: NEVER_SHARED_HINT.get(game_norm(g), "")
                               for g in soft_only},
        },
        "pairs": len(pairs),
        "market_overlap": {
            "paired_with_common_market": market_pairs,
            "paired_without_common_market": market_none,
            "by_type": dict(market_by_type),
            "samples": market_samples,
        },
        "near": near,
        "pair_samples": [
            {"soft": se.title, "sharp": pe.title,
             "soft_event": se.event_id, "sharp_event": pe.event_id}
            for se, pe in pairs[:sample_limit]
        ],
    }
