"""核心引擎：轮询数据源 → 撮合 → 算机会 → 广播。

线程模型（这是最容易做错的部分，单独说明）
------------------------------------------
- 一个 **后台线程** 跑轮询循环（`_loop`），每 poll_sec 秒抓一次并重算。
- 一个 **asyncio 队列** 把新结果推给 WebSocket 客户端。
  跨线程投递必须用 `loop.call_soon_threadsafe`，**不能直接 await**
  —— 这也是为什么 engine 要持有 `loop` 的引用。
- 结果本身存在 `self.snapshot` 里，HTTP 的 /api/state 直接读它，
  这样即使 WS 断了，页面刷新也能立刻拿到数据（不用等下一轮）。

这套结构跟原程序是一个思路，但代码是重写的：原程序用 `threading.Lock` +
全局可变状态，这里改成「不可变快照 + 原子替换」，读的一方永远拿到一致的数据。
"""

from __future__ import annotations

import asyncio
import logging
import threading
import time
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any, Callable

from . import calc
from .diagnose import diagnose
from .matcher import match_events, match_markets, swapped
from .models import (
    MARKET_LABELS,
    Event,
    Leg,
    Opportunity,
)
from .sources.base import SHARP_BOOK, SOFT_BOOK, OddsSource

log = logging.getLogger("oddsarb.engine")


@dataclass
class Snapshot:
    """一次轮询的完整结果。整体替换，不做局部修改。"""

    updated: str = ""
    updated_ts: float = 0.0
    data_age: float = -1.0
    last_error: str = ""
    events: int = 0
    matched: int = 0
    opportunities: list[dict] = field(default_factory=list)
    book_errors: dict[str, str] = field(default_factory=dict)
    # 下面三个是"面板需要的元信息"，过去只在 /api/state 里补，导致 WS 帧缺字段
    mode: str = "mock"
    books: dict[str, str] = field(default_factory=dict)
    strategy: dict[str, Any] = field(default_factory=dict)
    # 真实拉到的盘口预览：即使没有对手盘（算不出机会），也要能看见行情
    markets: list[dict] = field(default_factory=list)
    # 前端按这个判断"多久算旧"，别写死阈值
    poll_sec: int = 5
    # 两家逐盘口并排对比（不受阈值过滤 —— 就是为了看清差多少）
    comparisons: list[dict] = field(default_factory=list)
    # 全部事件（含被预览截断的那些），只用于统计，不进 JSON
    events_all: list = field(default_factory=list)
    # 实时赛事监控：只装 status==live 的比赛，带两家赔率并排
    live_rows: list[dict] = field(default_factory=list)
    # 匹配诊断：为什么配不上（没数据 / 项目不重叠 / 队名不像 / 盘口不重叠）
    diagnosis: dict = field(default_factory=dict)

    def to_dict(self) -> dict:
        return {
            "updated": self.updated,
            "data_age": round(self.data_age, 1),
            "last_error": self.last_error,
            "events": self.events,
            "matched": self.matched,
            "opportunities": self.opportunities,
            "book_errors": self.book_errors,
            "signal_count": sum(1 for o in self.opportunities if o.get("should_bet")),
            "mode": self.mode,
            "mock": self.mode == "mock",
            "books": self.books,
            "strategy": self.strategy,
            "markets": self.markets,
            "market_count": len(self.markets),
            "poll_sec": self.poll_sec,
            "updated_ts": round(self.updated_ts, 3),
            "live_count": sum(1 for e in self.events_all if e.status == "live"),
            "upcoming_count": sum(1 for e in self.events_all if e.status == "upcoming"),
            "live_rows": self.live_rows,
            "live_row_count": len(self.live_rows),
            "comparisons": self.comparisons,
            "comparison_count": len(self.comparisons),
            "diagnosis": self.diagnosis,
        }


class Engine:
    """把数据源变成机会列表。"""

    def __init__(
        self,
        sources: dict[str, OddsSource],
        strategy: dict[str, Any] | None = None,
        poll_sec: int = 5,
        on_snapshot: Callable[[Snapshot], None] | None = None,
        mode: str = "mock",
        books: dict[str, str] | None = None,
        match_threshold: float = 0.7,
        team_aliases: dict[str, str] | None = None,
    ) -> None:
        self.sources = sources
        self.mode = str(mode or "mock").lower()
        self.books = dict(books or {})
        self.strategy = dict(calc.DEFAULT_STRATEGY)
        if strategy:
            self.strategy.update(strategy)
        self.poll_sec = max(1, int(poll_sec))
        self.on_snapshot = on_snapshot
        # 以前 matching.threshold / team_aliases 是死键（读了不用）。现在真的生效：
        # 阈值传给 match_events，别名写进 matcher.ALIASES。
        try:
            self.match_threshold = float(match_threshold or 0.7)
        except (TypeError, ValueError):
            self.match_threshold = 0.7
        if team_aliases:
            from .matcher import register_aliases
            register_aliases(team_aliases)

        self.snapshot = Snapshot()
        self.loop: asyncio.AbstractEventLoop | None = None
        self._subscribers: set[asyncio.Queue] = set()
        self._thread: threading.Thread | None = None
        self._stop = threading.Event()
        self._last_fetch_ts = 0.0
        # 日志去重：只在错误变化 / 新机会出现 / 每 5 分钟心跳时打一行
        self._prev_errors: dict[str, str] = {}
        self._prev_counts: dict[str, int] = {}
        self._slow_sources: set[str] = set()
        self._seen_opps: set[str] = set()
        self._prev_diag_stage = ""
        self._last_heartbeat = 0.0

    # ------------------------------------------------------------ 生命周期

    def start(self, loop: asyncio.AbstractEventLoop) -> None:
        """在 uvicorn 的 loop 上启动后台轮询线程。"""
        self.loop = loop
        self._stop.clear()
        self._thread = threading.Thread(
            target=self._loop, name="odds-poll", daemon=True
        )
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()
        if self._thread and self._thread.is_alive():
            self._thread.join(timeout=3)

    # ------------------------------------------------------------ 订阅

    def subscribe(self) -> asyncio.Queue:
        q: asyncio.Queue = asyncio.Queue(maxsize=1)
        self._subscribers.add(q)
        return q

    def unsubscribe(self, q: asyncio.Queue) -> None:
        self._subscribers.discard(q)

    def _publish(self, snap: Snapshot) -> None:
        """线程安全地把快照推给所有 WS 订阅者。"""
        if self.loop is None or self.loop.is_closed():
            return

        def _put() -> None:
            for q in list(self._subscribers):
                try:
                    if q.full():
                        q.get_nowait()  # 只保留最新一帧，慢客户端不拖累别人
                    q.put_nowait(snap.to_dict())
                except Exception:
                    self._subscribers.discard(q)

        try:
            self.loop.call_soon_threadsafe(_put)
        except RuntimeError:
            pass  # loop 正在关闭

    # ------------------------------------------------------------ 轮询

    def _loop(self) -> None:
        while not self._stop.is_set():
            try:
                self.tick()
            except Exception as e:  # 任何异常都不能让线程死掉
                log.exception("轮询异常: %s: %s", type(e).__name__, e)
                snap = Snapshot(
                    updated=_now_str(),
                    updated_ts=time.time(),
                    last_error="%s: %s" % (type(e).__name__, e),
                    mode=self.mode,
                    books=self.books,
                    strategy=dict(self.strategy),
                )
                self.snapshot = snap
                self._publish(snap)
            self._stop.wait(self.poll_sec)

    def tick(self) -> Snapshot:
        """抓一次、算一次、发布一次。返回新快照（也便于测试直接调用）。"""
        books: dict[str, list[Event]] = {}
        errors: dict[str, str] = {}

        for name, src in self.sources.items():
            t0 = time.time()
            try:
                books[name] = src.fetch()
            except Exception as e:
                errors[name] = "%s: %s" % (type(e).__name__, e)
                books[name] = []
            dt = time.time() - t0
            if dt >= 5.0:
                if name not in self._slow_sources:
                    self._slow_sources.add(name)
                    log.warning("抓取慢 %s: %.1fs", name, dt)
            elif name in self._slow_sources:
                self._slow_sources.discard(name)
                log.info("抓取速度恢复 %s: %.1fs", name, dt)

        # 抓取失败 / 恢复 / 空数据只在状态变化时打日志，避免每 5 秒刷屏
        old_errors = self._prev_errors
        for name, err in errors.items():
            if old_errors.get(name) != err:
                log.warning("抓取失败 %s: %s", name, err)
        for name in list(old_errors):
            if name not in errors:
                log.info("抓取恢复 %s: %d 场", name, len(books.get(name) or []))
        counts = {name: len(evs) for name, evs in books.items()}
        for name, n in counts.items():
            if n == 0 and name not in errors:
                if self._prev_counts.get(name, 1) != 0:
                    log.warning("抓取为空 %s: 0 场（接口正常但没有数据）", name)
            elif (n > 0 and self._prev_counts.get(name) == 0
                  and name not in errors and name not in old_errors):
                log.info("数据恢复 %s: %d 场", name, n)
        self._prev_errors = dict(errors)
        self._prev_counts = counts

        sharp = books.get(SHARP_BOOK) or _first_non_soft(books)
        # 软庄现在可能有**多家**（都打同一家锐庄做基准）。
        # 以前这里只有一个 soft，多接一家就得复制整个引擎 —— 改成遍历。
        soft_books = _soft_books(books)
        soft = _merge_events(soft_books)

        opps: list[dict] = []
        matched = 0
        if sharp:
            for book, evs in soft_books.items():
                if not evs:
                    continue
                pairs = match_events(evs, sharp, threshold=self.match_threshold)
                matched += len(pairs)
                for se, pe in pairs:
                    opps.extend(self._scan_pair(se, pe, book=book))

        opps.sort(key=lambda o: -o["profit_pct"])
        preview = _market_preview(books)
        all_events = [ev for evs in books.values() for ev in evs]
        comparisons = []
        if sharp:
            for book, evs in soft_books.items():
                if evs:
                    comparisons.extend(_build_comparisons(
                        evs, sharp, threshold=self.match_threshold, book=book))
            comparisons.sort(key=lambda r: -r["best_margin_pct"])
        live_rows = _build_live_rows(books, threshold=self.match_threshold)
        # 为什么配不上？逐层诊断（没数据 / 项目不重叠 / 队名不像 / 盘口不重叠）
        try:
            diag = diagnose(soft, sharp,
                            soft_errors={SOFT_BOOK: errors[SOFT_BOOK]}
                            if SOFT_BOOK in errors else {},
                            sharp_errors={SHARP_BOOK: errors[SHARP_BOOK]}
                            if SHARP_BOOK in errors else {},
                            threshold=self.match_threshold)
        except Exception as e:      # 诊断自己出错不能拖垮 tick
            diag = {"stage": "error", "headline": "诊断失败: %s: %s"
                    % (type(e).__name__, e), "advice": ""}

        now = time.time()
        snap = Snapshot(
            updated=_now_str(),
            updated_ts=now,
            # data_age = 距上一轮成功抓取的秒数（不是本轮的抓取耗时）
            data_age=round(now - self._last_fetch_ts, 1) if self._last_fetch_ts else -1.0,
            last_error="; ".join("%s %s" % kv for kv in errors.items()),
            events=sum(len(v) for v in books.values()),
            matched=matched,
            opportunities=opps,
            book_errors=errors,
            mode=self.mode,
            books=self.books,
            strategy=dict(self.strategy),
            markets=preview,
            poll_sec=self.poll_sec,
            comparisons=comparisons,
            events_all=all_events,
            live_rows=live_rows,
            diagnosis=diag,
        )
        self._last_fetch_ts = now
        self._log_tick(snap, counts)
        self.snapshot = snap
        self._publish(snap)
        return snap

    def _log_tick(self, snap: Snapshot,
                  counts: dict[str, int] | None = None) -> None:
        """新机会/消失 + 诊断变化 + 5 分钟心跳（错误/恢复在 tick 里单独打）。"""
        opp_ids = {str(o.get("id") or "") for o in snap.opportunities}
        for o in snap.opportunities:
            oid = str(o.get("id") or "")
            if not oid or oid in self._seen_opps:
                continue
            legs = o.get("legs") or [{}]
            leg = legs[0] if isinstance(legs[0], dict) else {}
            log.info(
                "机会出现 [%s] %s | %s %s @ %s | 收益 %.2f%% | 建议=%s",
                o.get("kind") or "", o.get("match") or "",
                o.get("market_label") or "",
                leg.get("outcome_name") or leg.get("outcome_key") or "",
                leg.get("odds"),
                float(o.get("profit_pct") or 0.0),
                "是" if o.get("should_bet") else "否",
            )
        gone = self._seen_opps - opp_ids
        if gone:
            names = sorted(gone)
            log.info("机会消失 %d 条: %s%s", len(gone),
                     "; ".join(names[:3]), " …" if len(names) > 3 else "")
        self._seen_opps = opp_ids

        diag = snap.diagnosis or {}
        stage = str(diag.get("stage") or "")
        if stage and stage != self._prev_diag_stage:
            if stage != "ok":
                log.warning("匹配诊断 %s: %s %s",
                            stage, diag.get("headline") or "",
                            diag.get("advice") or "")
            else:
                log.info("匹配诊断恢复正常")
            self._prev_diag_stage = stage

        now = snap.updated_ts or time.time()
        if now - self._last_heartbeat >= 300:
            self._last_heartbeat = now
            per_book = ",".join("%s:%d" % (k, v)
                                for k, v in (counts or {}).items())
            log.info(
                "行情心跳 %s | 赛事 %d(%s) 匹配 %d 对比 %d 盘口 %d 机会 %d 延迟 %.1fs",
                snap.updated, snap.events, per_book or "-", snap.matched,
                len(snap.comparisons), len(snap.markets),
                len(snap.opportunities), snap.data_age,
            )

    # ------------------------------------------------------------ 单场分析

    def _scan_pair(self, soft_ev: Event, sharp_ev: Event,
                   book: str = SOFT_BOOK) -> list[dict]:
        """一家软庄 + 一家锐庄，逐个对齐的盘口找机会。

        `book` 是这家软庄在配置里的名字（多钝庄时用来区分归属，
        也决定了模拟/真实下单打到哪个账号池）。
        """
        rev = swapped(soft_ev, sharp_ev)
        found: list[dict] = []

        for sm, pm in match_markets(soft_ev, sharp_ev, reverse=rev):
            # 主客对调时，两边的 outcome 顺序也要跟着对调
            s_outs = list(sm.outcomes)
            p_outs = list(pm.outcomes)
            if rev:
                # 只反转锐庄一边。两边都反转等于没转，会算出
                # 「同一支队在两家各下一注」的假套利。
                p_outs = p_outs[::-1]
            if len(s_outs) < 2 or len(p_outs) < 2:
                continue

            label = _market_label(sm)

            mode = str(self.strategy.get("decision_mode", "surebet")).lower()
            min_pin = calc._f(self.strategy.get("min_pin_odds"), 0.0)
            max_pin = calc._f(self.strategy.get("max_pin_odds"), 0.0)

            # 每个软庄选项只评估一次，而且严格按 decision_mode 走单一路径：
            # surebet 只出套利（受 min/max_profit_pct 约束），
            # value 只出价值（受 min_ev_pct 约束），两种模式互斥。
            for i in range(2):
                soft_leg = s_outs[i]
                sharp_same = p_outs[i]
                sharp_opp = p_outs[1 - i]

                # 锐庄反向边赔率区间过滤（幸运星 min_pin_odds / max_pin_odds）
                pin_odds = sharp_opp.odds
                if min_pin > 0 and pin_odds < min_pin:
                    continue
                if max_pin > 0 and pin_odds > max_pin:
                    continue

                ev = calc.evaluate(
                    book_odds=soft_leg.odds,
                    ref_odds=sharp_same.odds,
                    ref_opp_odds=pin_odds,
                    strat=self.strategy,
                    outcome_key=soft_leg.key,
                    outcome_name=soft_leg.name,
                )
                if not ev.should_bet:
                    continue

                if mode == "value":
                    found.append(
                        _mk_opp(
                            kind="value",
                            game=soft_ev.game,
                            league=soft_ev.league,
                            match=soft_ev.title,
                            live=soft_ev.is_live,
                            label=label,
                            legs=[
                                Leg(book, soft_leg.key, soft_leg.name,
                                    soft_leg.odds, ev.stake,
                                    market_id=sm.market_id),
                            ],
                            profit=ev.ev_pct,
                            stake=ev.stake,
                            ev=ev.ev_pct,
                            kelly=ev.kelly,
                            status=soft_ev.status,
                            score=soft_ev.score,
                            start=_iso(soft_ev.start_time),
                            starts_in_min=_minutes_until(soft_ev.start_time),
                            reason="EV %.2f%% (真实概率 %.1f%%)"
                                   % (ev.ev_pct, ev.true_prob * 100),
                            should=ev.should_bet,
                            book=book,
                            market_id=sm.market_id,
                            event_id=soft_ev.event_id,
                            pin_opp_odds=pin_odds,
                        )
                    )
                    continue

                # surebet 模式：按 ev（同一套 decide 结果）出套利
                stake = ev.stake
                hedge = calc.hedge_stake(stake, soft_leg.odds, pin_odds)
                found.append(
                    _mk_opp(
                        kind="arb",
                        game=soft_ev.game,
                        league=soft_ev.league,
                        match=soft_ev.title,
                        live=soft_ev.is_live,
                        label=label,
                        legs=[
                            Leg(book, soft_leg.key, soft_leg.name,
                                soft_leg.odds, round(stake, 2),
                                market_id=sm.market_id),
                            Leg(SHARP_BOOK, sharp_opp.key, sharp_opp.name,
                                pin_odds, round(hedge, 2),
                                market_id=pm.market_id),
                        ],
                        profit=ev.margin_pct,
                        stake=round(stake + hedge, 2),
                        ev=0.0,
                        kelly=0.0,
                        status=soft_ev.status,
                        score=soft_ev.score,
                        start=_iso(soft_ev.start_time),
                        starts_in_min=_minutes_until(soft_ev.start_time),
                        reason="对冲 %.2f%% (总投入 %.0f → 必回 %.0f)"
                               % (ev.margin_pct, stake + hedge,
                                  (stake + hedge) * (1 + ev.margin_pct / 100)),
                        should=ev.should_bet,
                        book=book,
                        market_id=sm.market_id,
                        event_id=soft_ev.event_id,
                        pin_opp_odds=pin_odds,
                    )
                )

        return found

    # ------------------------------------------------------------ 配置

    def set_strategy(self, data: dict[str, Any]) -> dict[str, Any]:
        """合并新参数并立即重算一次（不用等下个轮询周期）。"""
        for k, v in (data or {}).items():
            if k in calc.DEFAULT_STRATEGY or k in (
                "low_odds_stake", "stake_tiers",
            ):
                self.strategy[k] = v
        try:
            self.tick()
        except Exception:
            pass
        return self.strategy


# ---------------------------------------------------------------- 工具


def _mk_opp(**kw) -> dict:
    opp = Opportunity(
        id="%s|%s|%s|%s|%s" % (kw.get("book", "") or "soft", kw["kind"],
                               kw["match"], kw["label"],
                               kw["legs"][0].outcome_key if kw["legs"] else ""),
        kind=kw["kind"],
        game=kw["game"],
        league=kw["league"],
        match=kw["match"],
        market_label=kw["label"],
        live=kw["live"],
        legs=kw["legs"],
        profit_pct=kw["profit"],
        total_stake=kw["stake"],
        ev_pct=kw["ev"],
        kelly=kw["kelly"],
        reason=kw["reason"],
        should_bet=kw["should"],
        updated_ts=time.time(),
        status=kw.get("status", ""),
        score=kw.get("score", ""),
        start=kw.get("start"),
        starts_in_min=kw.get("starts_in_min"),
        book=kw.get("book", ""),
        market_id=kw.get("market_id"),
        event_id=kw.get("event_id", ""),
        pin_opp_odds=kw.get("pin_opp_odds"),
    )
    return opp.to_dict()


def _build_live_rows(books: dict[str, list[Event]],
                    threshold: float = 0.7) -> list[dict]:
    """实时赛事监控：只收正在打的比赛，把两家赔率并排摊开。

    和 `_build_comparisons` 的区别：
      - 只装 status == "live" 的比赛
      - **按比赛分组**，一场一行，把该场所有可对齐的盘口塞进 markets 里
      - 没有对手盘的比赛也显示（单边赔率也有参考价值）
    """
    sharp = books.get(SHARP_BOOK) or _first_non_soft(books)

    # 锐庄覆盖了哪些项目 —— 用来区分"这场没开"还是"整个项目都没开"
    sharp_games = {e.game for e in sharp} if sharp else set()

    # 所有软庄的实时比赛（多钝庄时合并；按开赛时间倒序，最近开始的在前）
    live_soft = [e for e in _merge_events(_soft_books(books))
                 if e.status == "live"]
    live_soft.sort(key=lambda e: e.start_time.timestamp() if e.start_time else 0,
                   reverse=True)
    if not live_soft:
        return []

    # 找每场在锐庄那边的对应比赛
    pairs = ({id(se): pe for se, pe in
              match_events(live_soft, sharp, threshold=threshold)} if sharp else {})

    # 软庄锁盘时 `se.markets` 是空的，而 match_events 要求两边都有盘口，
    # 所以上面拿不到 pe —— 面板就只剩一句「赔率暂停」，用户看不到平博其实
    # 开着盘。这里补一次"忽略盘口"的配对，纯粹为了展示对方的赔率。
    missing = [se for se in live_soft if id(se) not in pairs]
    if missing and sharp:
        from .matcher import similar as _sim
        for se in missing:
            best = None
            for pe in sharp:
                if not pe.markets:
                    continue
                if se.game and pe.game and se.game != pe.game:
                    continue
                sc = max(
                    min(_sim(se.home, pe.home), _sim(se.away, pe.away)),
                    min(_sim(se.home, pe.away), _sim(se.away, pe.home)))
                if best is None or sc > best[0]:
                    best = (sc, pe)
            if best and best[0] >= threshold:
                pairs[id(se)] = best[1]

    rows: list[dict] = []
    # 同一场比赛可能有多家软庄都实时（多钝庄）。以前直接遍历，面板上会
    # 出现两条一模一样的行。这里按「比赛指纹」合并，把各家 book 收进 books 字段。
    seen_fp: dict[tuple, dict] = {}
    for se in live_soft:
        fp = (se.game, se.home.lower().strip(), se.away.lower().strip())
        if fp in seen_fp:
            row = seen_fp[fp]
            if se.source and se.source not in row["books"]:
                row["books"].append(se.source)
            continue
        suspend = getattr(se, "suspended", "") or ""
        pe = pairs.get(id(se))
        rev = swapped(se, pe) if pe is not None else False

        markets: list[dict] = []
        if pe is not None:
            for sm, pm in match_markets(se, pe, reverse=rev):
                s_outs = list(sm.outcomes)
                p_outs = list(pm.outcomes)
                if rev:
                    p_outs = p_outs[::-1]
                if len(s_outs) < 2 or len(p_outs) < 2:
                    continue
                hedges = []
                for i in range(2):
                    m = calc.arb_margin(s_outs[i].odds, p_outs[1 - i].odds) * 100.0
                    hedges.append({
                        "soft_key": s_outs[i].key,
                        "soft_name": s_outs[i].name,
                        "soft_odds": s_outs[i].odds,
                        "sharp_key": p_outs[1 - i].key,
                        "sharp_name": p_outs[1 - i].name,
                        "sharp_odds": p_outs[1 - i].odds,
                        "margin_pct": round(m, 3),
                    })
                best = max(hedges, key=lambda h: h["margin_pct"])
                markets.append({
                    "label": _market_label(sm),
                    # 软庄归属 + 盘口 id：面板点击软庄赔率时作为下注目标
                    "book": se.source or "",
                    "market_id": sm.market_id,
                    "soft": [{"key": o.key, "name": o.name, "odds": o.odds}
                             for o in s_outs],
                    "sharp": [{"key": o.key, "name": o.name, "odds": o.odds}
                              for o in p_outs],
                    "hedges": hedges,
                    "best_margin_pct": best["margin_pct"],
                    "best_hedge": "%s %.2f + %s %.2f" % (
                        best["soft_name"], best["soft_odds"],
                        best["sharp_name"], best["sharp_odds"]),
                })
        if not markets:
            # 配对了但盘口类型/局数/线对不上（比如软庄只有整场胜负，
            # 锐庄只有单局盘），退化成只显示软庄自己的赔率
            for sm in se.markets:
                if len(sm.outcomes) < 2:
                    continue
                markets.append({
                    "label": _market_label(sm),
                    "book": se.source or "",
                    "market_id": sm.market_id,
                    "soft": [{"key": o.key, "name": o.name, "odds": o.odds}
                             for o in sm.outcomes],
                    "sharp": [],
                    "hedges": [],
                    "best_margin_pct": None,
                    "best_hedge": "",
                    "note": (suspend or _live_note(pe, se, sharp_games)),
                })

        if not markets:
            # 一个盘口都没有（软庄赔率被锁）：也要留一行，告诉用户为什么。
            # 这时候锐庄往往**有**数据，把它的盘口摊出来，用户才能确认
            # "不是平博没开，是软庄这边锁盘了"。
            if pe is not None and pe.markets:
                for pm in pe.markets[:6]:
                    if len(pm.outcomes) < 2:
                        continue
                    markets.append({
                        "label": _market_label(pm),
                        "book": "",
                        "market_id": pm.market_id,
                        "soft": [],
                        "sharp": [{"key": o.key, "name": o.name,
                                   "odds": o.odds} for o in pm.outcomes],
                        "hedges": [],
                        "best_margin_pct": None,
                        "best_hedge": "",
                        "note": suspend or "软庄未开盘",
                    })
            else:
                markets = [{
                    "label": "—",
                    "book": "", "market_id": None,
                    "soft": [], "sharp": [], "hedges": [],
                    "best_margin_pct": None, "best_hedge": "",
                    "note": suspend or "暂无盘口",
                }]

        row = {
            "match": se.title,
            "event_id": se.event_id,
            # 这场实时比赛哪几家软庄有（多钝庄时是 ["soft", "soft2"]）
            "books": [se.source] if se.source else [],
            "suspended": suspend,
            "home": se.home,
            "away": se.away,
            "game": se.game,
            "league": se.league,
            "score": se.score,
            "best_of": se.best_of,
            "start": _iso(se.start_time),
            "sharp_start": _iso(pe.start_time) if pe is not None else None,
            "starts_in_min": _minutes_until(se.start_time),
            "paired": pe is not None,
            "markets": markets,
            "best_margin_pct": (max((m["best_margin_pct"] for m in markets
                                     if m["best_margin_pct"] is not None),
                                    default=None)),
        }
        rows.append(row)
        seen_fp[fp] = row
    # 有正利润的排前面，其次按盘口数
    rows.sort(key=lambda r: (not r["markets"], -(r["best_margin_pct"] or -999),
                             -len(r["markets"])))
    return rows


def _live_note(pe: Any, se: Event, sharp_games: set[str]) -> str:
    """给"没有对冲价"的实时比赛一个准确的原因，而不是一律说"缺失"。

    - 锐庄整个项目都没开 → 不是问题，正常现象
    - 锐庄开了这个项目但没这场 → 这场漏了
    - 配上了但盘口类型不重叠 → 盘口层面差异（细分：整场 vs 单局）
    """
    if pe is not None:
        # 细分：软庄只有整场胜负、锐庄只有单局盘 → 说清楚是哪一层对不上
        try:
            soft_types = {m.market_type for m in se.markets}
            sharp_types = {m.market_type for m in pe.markets}
            if soft_types and sharp_types:
                soft_match = any(t.startswith("match_") for t in soft_types)
                sharp_map_only = all(t.startswith("map_") for t in sharp_types)
                if soft_match and sharp_map_only:
                    return "对手盘只开单局，不开整场"
        except Exception:
            pass
        return "无同类型盘口"
    if not sharp_games:
        return "对手盘无数据"
    if se.game and se.game not in sharp_games:
        return "对手盘不开此项目"
    return "对手盘无此赛事"


def _build_comparisons(
    soft_events: list[Event],
    sharp_events: list[Event],
    strat: dict[str, Any] | None = None,
    limit: int = 80,
    threshold: float = 0.7,
    book: str = "",
) -> list[dict]:
    """把匹配上的比赛逐个盘口并排摊开：两家各自的赔率 + 对冲差多少。

    **不做阈值过滤** —— 目的就是让人看见"差多少"，哪怕全是亏的。
    排序按"最接近能赚"排前面，方便一眼找到最值得看的。
    """
    strat = strat or {}
    method = strat.get("devig_method", "power")
    out: list[dict] = []

    for se, pe in match_events(soft_events, sharp_events, threshold=threshold):
        rev = swapped(se, pe)
        for sm, pm in match_markets(se, pe, reverse=rev):
            s_outs = list(sm.outcomes)
            p_outs = list(pm.outcomes)
            if rev:
                # 只反转锐庄一边。两边都反转等于没转，会算出
                # 「同一支队在两家各下一注」的假套利。
                p_outs = p_outs[::-1]
            if len(s_outs) < 2 or len(p_outs) < 2:
                continue

            # pinnacle 去水 → 真实概率（当尺子）
            try:
                probs = calc.devig([o.odds for o in p_outs], method)
            except Exception:
                probs = [0.5, 0.5]

            hedges = []
            for i in range(2):
                # 在 doowhite 下第 i 边，在 pinnacle 下反向边
                m = calc.arb_margin(s_outs[i].odds, p_outs[1 - i].odds) * 100.0
                hedges.append({
                    "soft_key": s_outs[i].key,
                    "soft_name": s_outs[i].name,
                    "soft_odds": s_outs[i].odds,
                    "sharp_key": p_outs[1 - i].key,
                    "sharp_name": p_outs[1 - i].name,
                    "sharp_odds": p_outs[1 - i].odds,
                    "margin_pct": round(m, 3),
                })

            # 单边价值：doowhite 这一边 vs pinnacle 的真实概率
            values = [
                {"key": s_outs[i].key, "name": s_outs[i].name,
                 "odds": s_outs[i].odds,
                 "fair_odds": round(calc.fair_odds(probs[i]), 3),
                 "ev_pct": round(calc.ev_pct(s_outs[i].odds, probs[i]), 3)}
                for i in range(2)
            ]

            best = max(hedges, key=lambda h: h["margin_pct"])
            out.append({
                "book": book or se.source,
                "market_id": sm.market_id,
                "event_id": se.event_id,
                "match": se.title,
                "home": se.home, "away": se.away,
                "game": se.game, "league": se.league, "live": se.is_live,
                "status": se.status, "score": se.score,
                "start": _iso(se.start_time),
                "sharp_start": _iso(pe.start_time),
                "starts_in_min": _minutes_until(se.start_time),
                "market": _market_label(sm),
                "market_type": sm.market_type,
                "soft": [{"key": o.key, "name": o.name, "odds": o.odds} for o in s_outs],
                "sharp": [{"key": o.key, "name": o.name, "odds": o.odds} for o in p_outs],
                "hedges": hedges,
                "values": values,
                "best_margin_pct": best["margin_pct"],
                "best_hedge": "%s / %s" % (best["soft_key"], best["sharp_key"]),
                "soft_vig_pct": round((_overround(s_outs) - 1) * 100, 2),
                "sharp_vig_pct": round((_overround(p_outs) - 1) * 100, 2),
            })
            if len(out) >= limit:
                return sorted(out, key=lambda r: -r["best_margin_pct"])
    return sorted(out, key=lambda r: -r["best_margin_pct"])


_STATUS_RANK = {"live": 0, "upcoming": 1, "finished": 2, "unknown": 3}


def _market_preview(books: dict[str, list[Event]], limit: int = 60) -> list[dict]:
    """把拉到的真实盘口压成面板能直接渲染的扁平列表。

    每行一个「比赛 + 盘口」，带两边的赔率。没有对手盘时这就是唯一的可视化出口。

    **排序**：实时优先，然后按开赛时间由近到远。否则 limit 截断时，
    正在打的比赛可能因为排在后面而完全不显示（KPI 有、表格没有）。
    """
    rows: list[dict] = []
    ordered: list[Event] = []
    for events in books.values():
        ordered.extend(events)
    ordered.sort(key=lambda e: (
        _STATUS_RANK.get(e.status, 3),
        e.start_time.timestamp() if e.start_time else float("inf"),
    ))

    for ev in ordered:
        book = ev.source
        if not ev.markets:
            continue
        for mk in ev.markets:
                outs = mk.outcomes
                if len(outs) < 2:
                    continue
                rows.append({
                    "book": book,
                    "event_id": ev.event_id,
                    "game": ev.game,
                    "league": ev.league,
                    "home": ev.home,
                    "away": ev.away,
                    "live": ev.live,
                    "status": ev.status,
                    "score": ev.score,
                    "best_of": ev.best_of,
                    "start": ev.start_time.isoformat() if ev.start_time else None,
                    "starts_in_min": _minutes_until(ev.start_time),
                    "market": _market_label(mk),
                    "market_type": mk.market_type,
                    "market_id": mk.market_id,
                    "line": mk.line,
                    "odds": [{"key": o.key, "name": o.name, "odds": o.odds} for o in outs],
                    "book_pct": round(_overround(outs), 3),
                })
                if len(rows) >= limit:
                    return rows
    return rows


def _iso(t: Any) -> str | None:
    """把 datetime 序列化成前端可解析的 ISO 字符串。"""
    if t is None:
        return None
    try:
        return t.isoformat()
    except Exception:
        return None


def _minutes_until(t: Any) -> int | None:
    """距开赛还有多少分钟（负数=已开始）。"""
    if t is None:
        return None
    try:
        from datetime import datetime, timezone
        now = datetime.now(timezone.utc)
        if getattr(t, "tzinfo", None) is None:
            t = t.replace(tzinfo=timezone.utc)
        return int((t - now).total_seconds() // 60)
    except Exception:
        return None


def _overround(outs: Any) -> float:
    """这一家自己的水位（>1 才有抽水；越小越好）。"""
    try:
        return sum(1.0 / o.odds for o in outs if o.odds > 1.0)
    except Exception:
        return 0.0


def _market_label(m: Any) -> str:
    base = MARKET_LABELS.get(m.market_type, m.market_type)
    bits = [base]
    if m.map_index:
        bits.append("第%d局" % m.map_index)
    if m.line is not None:
        bits.append("%+g" % m.line)
    return " ".join(bits)


def _now_str() -> str:
    return datetime.now().strftime("%H:%M:%S")


def _soft_books(books: dict[str, list[Event]]) -> dict[str, list[Event]]:
    """所有「软庄」角色：除了锐庄以外的全部。

    以前只认一个 `soft`；接了多家钝庄之后，`soft` / `soft2` / `golden456` …
    都算软庄，各自对同一家锐庄算机会。
    """
    return {k: v for k, v in books.items() if k != SHARP_BOOK}


def _merge_events(soft_books: dict[str, list[Event]]) -> list[Event]:
    """把几家软庄的赛事拼在一起（给"整体预览/诊断"用）。

    同一场比赛在两家都开时会出现两条 —— 这是对的：它们赔率不同，
    面板要能分别下注。真正去重只在具体某一家内部做。
    """
    out: list[Event] = []
    for evs in soft_books.values():
        out.extend(evs)
    return out


def _first_non_soft(books: dict[str, list[Event]]) -> list[Event]:
    for k, v in books.items():
        if k != SOFT_BOOK:
            return v
    return []


def _first_soft(books: dict[str, list[Event]]) -> list[Event]:
    for k, v in books.items():
        if k == SOFT_BOOK:
            return v
    return []
