#!/usr/bin/env python3
"""生成一份样例行情 JSON，用来试 FileSource（离线模式）。

用法:
    python tools/make_sample_data.py                 # 写到 data/sample_odds.json
    python tools/make_sample_data.py --out x.json
    python tools/make_sample_data.py --dry-run

生成的是 mock.build_events() 的数据，格式见 oddsarb/sources/file_source.py 顶部注释。
你可以照着这个格式把别处拿到的行情整理进来。
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "src"))

from oddsarb.sources.mock import build_events  # noqa: E402


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="生成样例行情 JSON")
    ap.add_argument("--out", default="data/sample_odds.json")
    ap.add_argument("--seed", type=int, default=20261207)
    ap.add_argument("--dry-run", action="store_true", help="只打印不写盘")
    a = ap.parse_args(argv)

    out = Path(a.out)
    if not out.is_absolute():
        out = ROOT / out

    events = build_events(seed=a.seed)
    payload = [e.to_dict() for e in events]
    text = json.dumps(payload, ensure_ascii=False, indent=2)

    market_count = sum(len(e.markets) for e in events)
    print("比赛 %d 场，盘口 %d 个，源: %s"
          % (len(events), market_count,
             ", ".join(sorted({e.source for e in events}))))
    print("目标文件: %s (%d 字节)" % (out, len(text.encode("utf-8"))))

    if a.dry_run:
        print("--dry-run: 不写盘")
        return 0

    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(text, encoding="utf-8")
    print("已写入")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
