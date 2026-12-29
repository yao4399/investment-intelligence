#!/usr/bin/env python3
from __future__ import annotations

import argparse
import re
from pathlib import Path


PATTERN = re.compile(
    r"deepseek_cache usage type=(?P<kind>\S+)(?: purpose=(?P<purpose>\S+))? "
    r"hit=(?P<hit>\d+) miss=(?P<miss>\d+) hit_rate=(?P<rate>[0-9.]+)%"
)


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Summarize DeepSeek prompt cache hit rates from monitor logs.")
    parser.add_argument(
        "logs",
        nargs="*",
        default=[str(Path.home()/".investment_intelligence/logs/launchd.err.log")],
        help="Log files to parse.",
    )
    parser.add_argument("--last", type=int, default=200, help="Only include the last N DeepSeek cache lines.")
    return parser.parse_args()


def main() -> int:
    args = parse_args()
    rows: list[tuple[str, str, int, int]] = []
    for raw in args.logs:
        path = Path(raw)
        if not path.exists():
            continue
        for line in path.read_text(encoding="utf-8", errors="replace").splitlines():
            match = PATTERN.search(line)
            if not match:
                continue
            purpose = match.group("purpose") or f"legacy_{match.group('kind')}"
            rows.append((match.group("kind"), purpose, int(match.group("hit")), int(match.group("miss"))))

    if args.last > 0:
        rows = rows[-args.last :]
    totals: dict[str, tuple[int, int, int]] = {}
    for _kind, purpose, hit, miss in rows:
        count, old_hit, old_miss = totals.get(purpose, (0, 0, 0))
        totals[purpose] = (count + 1, old_hit + hit, old_miss + miss)

    grand_hit = sum(hit for _count, hit, _miss in totals.values())
    grand_miss = sum(miss for _count, _hit, miss in totals.values())
    grand_total = grand_hit + grand_miss
    print(f"overall calls={len(rows)} hit={grand_hit} miss={grand_miss} hit_rate={(grand_hit / grand_total if grand_total else 0):.2%}")
    for purpose, (count, hit, miss) in sorted(totals.items()):
        total = hit + miss
        print(f"{purpose} calls={count} hit={hit} miss={miss} hit_rate={(hit / total if total else 0):.2%}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
