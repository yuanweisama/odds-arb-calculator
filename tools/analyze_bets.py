#!/usr/bin/env python3
"""分析捕获的真实下单记录，产出「该改什么」的清单。

    python tools/analyze_bets.py                        # 分析默认文件
    python tools/analyze_bets.py data/bet_records/manual.jsonl
    python tools/analyze_bets.py --json

它回答四个问题
--------------
1. 站点实际返回了哪些**状态码 + 消息键 + 措辞**（跟我们的假设对不对得上）
2. 我们的解析器 `parse_site_response()` 有没有漏掉真实形态
3. 每个端点的**响应耗时**分布（决定超时/重试策略）
4. 哪些字段是真的存在、哪些只是我们猜的
"""

from __future__ import annotations

import argparse
import collections
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "src"))

from oddsarb.betting.errors import MSG_KEYS, parse_site_response  # noqa: E402

DEFAULT = "data/bet_records/manual.jsonl"


INTERESTING = ("single-bet", "bet-range", "wallet", "combo-bet", "prebooking")


def load_jsonl(path: Path) -> list[dict]:
    out = []
    for ln in path.read_text(encoding="utf-8").splitlines():
        ln = ln.strip()
        if not ln:
            continue
        try:
            out.append(json.loads(ln))
        except json.JSONDecodeError:
            continue
    return out


def load_har(path: Path) -> list[dict]:
    """从浏览器导出的 HAR 里提取下单相关记录。

    浏览器 F12 → Network → 右键 → Save all as HAR with content
    这样不用让 Cloudflare 放行我们的程序 —— 用你自己已经登录的浏览器。
    """
    raw = json.loads(path.read_text(encoding="utf-8"))
    entries = (((raw.get("log") or {}).get("entries")) or [])
    out = []
    for e in entries:
        req = e.get("request") or {}
        resp = e.get("response") or {}
        url = str(req.get("url") or "")
        if not any(k in url for k in INTERESTING):
            continue

        body_text = ((resp.get("content") or {}).get("text")) or ""
        parsed_body = None
        is_json = False
        try:
            parsed_body = json.loads(body_text) if body_text else None
            is_json = parsed_body is not None
        except json.JSONDecodeError:
            pass

        msg = ""
        if isinstance(parsed_body, dict):
            for k in ("message", "detail", "error", "errors"):
                if parsed_body.get(k):
                    v = parsed_body[k]
                    msg = v if isinstance(v, str) else json.dumps(v, ensure_ascii=False)[:200]
                    break

        started = e.get("startedDateTime") or ""
        latency = float(e.get("time") or 0)
        out.append({
            "ts": 0,
            "time": started[11:19] if len(started) > 19 else started,
            "method": req.get("method"),
            "url": url,
            "path": url.split("?")[0].split("://")[-1],
            "request_headers": {h.get("name"): h.get("value")
                                for h in (req.get("headers") or [])},
            "request_body": ((req.get("postData") or {}).get("text")),
            "status": (resp.get("status") or 0),
            "response_headers": {},
            "response_body": parsed_body,
            "response_text": body_text[:8000],
            "latency_ms": round(latency, 1),
            "parsed_ok": (resp.get("status") in (200, 201)
                          and isinstance(parsed_body, dict) and "id" in parsed_body),
            "parsed_msg": msg,
            "is_json": is_json,
        })
    return out


def load(path: Path) -> list[dict]:
    """按扩展名自动选 jsonl 或 har。"""
    if not path.exists():
        return []
    if path.suffix.lower() in (".har", ".json"):
        return load_har(path)
    return load_jsonl(path)


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="分析真实下单记录")
    ap.add_argument("path", nargs="?", default=DEFAULT)
    ap.add_argument("--json", action="store_true")
    a = ap.parse_args(argv)

    p = Path(a.path)
    if not p.is_absolute():
        p = ROOT / p
    rows = load(p)

    print("文件: %s" % p)
    print("记录: %d 条" % len(rows))
    if not rows:
        print()
        print("没有记录。两条路：")
        print("  1. tools/capture_bets.py  （我们起浏览器录，需要 Cloudflare 放行）")
        print("  2. 浏览器 F12 → Network → 右键 → Save all as HAR，然后")
        print("     tools/analyze_bets.py 你导出的.har")
        return 1
    print("=" * 66)

    report: dict = {"file": str(p), "count": len(rows)}

    # ---- 1. 端点 × 状态码
    print("\n## 1. 端点 × 状态码\n")
    ep = collections.Counter()
    for r in rows:
        path_part = str(r.get("path") or r.get("url") or "?").split("?")[0]
        # 只留最后两段，太长
        seg = "/".join(path_part.split("/")[-3:])
        ep[(seg, r.get("status"))] += 1
    for (seg, st), n in sorted(ep.items(), key=lambda x: -x[1]):
        print("  %-46s HTTP %-4s × %d" % (seg, st, n))
    report["endpoints"] = [{"path": s, "status": t, "count": n} for (s, t), n in ep.items()]

    # ---- 2. 消息键分布（验证 MSG_KEYS 假设）
    print("\n## 2. 响应里的消息键（我们的假设：%s）\n" % " / ".join(MSG_KEYS))
    keys = collections.Counter()
    unknown = []
    for r in rows:
        body = r.get("response_body")
        if not isinstance(body, dict):
            if r.get("status") not in (200, 201):
                unknown.append(r)
            continue
        hit = [k for k in MSG_KEYS if body.get(k) not in (None, "", [], {})]
        if hit:
            keys[hit[0]] += 1
        elif r.get("status") not in (200, 201):
            unknown.append(r)
    if keys:
        for k, n in keys.most_common():
            mark = "✓ 已支持" if k in MSG_KEYS else "✗ 新键！"
            print("  %-20s × %-3d %s" % (k, n, mark))
    else:
        print("  （没有失败响应，或全是成功）")
    if unknown:
        print("\n  ⚠ 有 %d 条失败响应没有我们认识的任何消息键：" % len(unknown))
        for r in unknown[:3]:
            print("     HTTP %s  body=%s" % (r.get("status"),
                                             str(r.get("response_text"))[:120]))
    report["msg_keys"] = dict(keys)
    report["unknown_failure_count"] = len(unknown)

    # ---- 3. 解析器对真实数据的覆盖
    print("\n## 3. 解析器覆盖度\n")
    mism = 0
    for r in rows:
        parsed = parse_site_response(r.get("status") or 0,
                                     r.get("response_body"),
                                     r.get("response_text") or "")
        raw_msg = r.get("parsed_msg") or ""
        # HAR 的 parsed_msg 是原始 JSON，解析器给的是摊平文案；
        # 只检查"解析器有没有吐出非空消息"，不做字符串包含比较
        if raw_msg and not parsed.msg:
            mism += 1
            if mism <= 3:
                print("  解析器没吐出消息: 录制=%r" % (raw_msg[:70],))
        if not raw_msg and not parsed.msg and r.get("status") not in (200, 201):
            mism += 1
            if mism <= 3:
                print("  未解析出消息: HTTP %s" % r.get("status"))
    print("  %d 条全部可用解析器处理" % len(rows) if mism == 0
          else "  ⚠ %d 条有差异（见上）" % mism)
    report["parse_mismatch"] = mism

    # ---- 4. 耗时
    print("\n## 4. 响应耗时\n")
    lat = sorted(float(r.get("latency_ms") or 0) for r in rows)
    if lat and lat[-1] > 0:
        def pct(q):
            return lat[min(len(lat) - 1, int(len(lat) * q))]
        print("  min %.0fms  p50 %.0fms  p90 %.0fms  p99 %.0fms  max %.0fms"
              % (lat[0], pct(0.5), pct(0.9), pct(0.99), lat[-1]))
        report["latency"] = {"min": lat[0], "p50": pct(0.5), "p90": pct(0.9),
                             "max": lat[-1]}
        if pct(0.9) > 5000:
            print("  ⚠ p90 超过 5 秒 —— 建议把 timeout 调大，或加更长的退避")

    # ---- 5. 字段清单
    print("\n## 5. 成功响应里出现的字段\n")
    fields = collections.Counter()
    for r in rows:
        body = r.get("response_body")
        if isinstance(body, dict) and r.get("status") in (200, 201):
            for k in body:
                fields[k] += 1
    if fields:
        for k, n in fields.most_common(20):
            print("  %-24s × %d" % (k, n))
        report["response_fields"] = dict(fields)
    else:
        print("  （没有成功响应）")

    print("\n" + "=" * 66)
    print("结论：把上面 ⚠ 的项补进 src/oddsarb/betting/errors.py 的 MSG_KEYS，")
    print("      或用 tools/replay_errors.py 加一个对应场景。")

    if a.json:
        print()
        print(json.dumps(report, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
