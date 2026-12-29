from __future__ import annotations

import argparse
import json
import os
import uuid
from pathlib import Path
from typing import Optional, Sequence

from .service import IndexValuationService


DEFAULT_DB_PATH = "data/index_valuation/index_valuation.sqlite"


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="每日行业估值与创新高统计")
    parser.add_argument("--db", default=DEFAULT_DB_PATH, help="SQLite database path")
    subparsers = parser.add_subparsers(dest="command", required=True)

    update = subparsers.add_parser("update", help="导入每日/历史 CSV 并生成报告")
    update.add_argument("--input", required=True, help="CSV input path")
    update.add_argument("--as-of", help="report cutoff date, YYYY-MM-DD")
    update.add_argument('--completed-through')
    update.add_argument('--index-id', action='append')
    update.add_argument("--market", action="append", help="market filter; repeatable")
    update.add_argument("--output", default="reports/index_valuation", help="report output directory")

    report = subparsers.add_parser("report", help="从数据库重新生成报告")
    report.add_argument("--as-of", help="report cutoff date, YYYY-MM-DD")
    report.add_argument("--market", action="append", help="market filter; repeatable")
    report.add_argument("--output", default="reports/index_valuation", help="report output directory")

    collect = subparsers.add_parser("collect", help="采集目标指数历史数据并生成报告")
    collect.add_argument("--years", type=int, default=22, choices=range(1, 26), metavar="1..25")
    collect.add_argument("--completed-through", help="实时采集仅保留已完成交易日，不切换历史研究模式")
    collect.add_argument('--only-index', action='append')
    collect.add_argument('--defer-report', action='store_true', help='仅采集并保存本批分指数快照')
    collect.add_argument("--end-date", help="collection end date, YYYY-MM-DD")
    collect.add_argument("--raw-output", default="data/index_valuation/normalized_latest.csv")
    collect.add_argument("--market", action="append", choices=["CN", "CN_BROAD", "US"])
    collect.add_argument("--output", default="reports/index_valuation", help="report output directory")

    signals = subparsers.add_parser("signals", help="从最新报告生成每日机会筛选")
    signals.add_argument("--reports", default="reports/index_valuation")
    signals.add_argument("--output", default="reports/index_valuation")
    signals.add_argument(
        "--scope", choices=["ALL", "MORNING", "US"], default="ALL",
        help="ALL生成晚间全市场榜，MORNING生成中美早间榜，US保留纯美股兼容模式",
    )
    signals.add_argument(
        "--collection-status",
        help="本次分市场采集状态JSON；用于显式标注更新、前收盘复用和失败降级",
    )
    signals.add_argument(
        "--deepseek-config",
        help="复用微博监控 DeepSeek 配置；不传则只生成确定性报告",
    )
    serve_parser = subparsers.add_parser("serve", help="启动只读本地查询 API")
    serve_parser.add_argument("--host", default="127.0.0.1")
    serve_parser.add_argument("--port", type=int, default=8765)
    serve_parser.add_argument("--fund-root", help="基金快照目录；GET只读，不触发采集")
    serve_parser.add_argument(
        "--allow-remote", action="store_true",
        help="显式允许绑定非回环地址；默认只允许本机访问",
    )
    return parser


def main(argv: Optional[Sequence[str]] = None) -> int:
    args = build_parser().parse_args(argv)
    if args.command == "serve":
        if args.host not in {"127.0.0.1", "localhost", "::1"} and not args.allow_remote:
            raise SystemExit("refusing non-loopback bind without --allow-remote")
        if not Path(args.db).exists():
            raise SystemExit("SQLite database not found: %s" % args.db)
        from .api import serve

        serve(args.db, args.host, args.port, args.fund_root)
        return 0
    if args.command == "report" and not Path(args.db).exists():
        raise SystemExit("SQLite database not found: %s" % args.db)
    if args.command == "signals":
        from .signals import generate_signal_digest

        files = generate_signal_digest(
            args.reports,
            args.output,
            args.deepseek_config,
            scope=args.scope,
            collection_status_path=args.collection_status,
        )
        print(json.dumps({"signals": files}, ensure_ascii=False, indent=2))
        return 0
    service = None if args.command == 'collect' and args.defer_report else IndexValuationService(args.db)
    batch_id = None
    index_ids = getattr(args, 'index_id', None)
    if args.command == "update":
        batch_id = service.update_from_csv(args.input)
    elif args.command == "collect":
        from .collectors import collect_cn_broad_indices, collect_csi_sectors_with_fallback, collect_us_indices

        selected = set(args.market or ["CN", "CN_BROAD", "US"])
        frames = []
        if "CN" in selected:
            frames.append(collect_csi_sectors_with_fallback(args.years, args.end_date, args.only_index, args.completed_through))
        if "CN_BROAD" in selected:
            frames.append(collect_cn_broad_indices(args.years, args.end_date, args.only_index, args.completed_through))
        if "US" in selected:
            frames.append(collect_us_indices(args.years, args.end_date, completed_through=args.completed_through, index_ids=args.only_index))
        import pandas as pd

        diagnostics = [f.attrs.get('collection_diagnostics', {}) for f in frames]
        if args.defer_report:
            print(json.dumps({'collection_diagnostics': diagnostics}, ensure_ascii=False))
            return 0
        collected = pd.concat(frames, ignore_index=True)
        index_ids = list(collected['index_id'].unique())
        if args.completed_through:
            cutoff = pd.Timestamp(args.completed_through)
            collected = collected[pd.to_datetime(collected["trade_date"]) <= cutoff].copy()
            if collected.empty:
                raise ValueError("no completed session data collected")
        raw_output = Path(args.raw_output)
        raw_output.parent.mkdir(parents=True, exist_ok=True)
        tmp_output = raw_output.parent / (".%s.%d.%s.tmp" % (raw_output.name, os.getpid(), uuid.uuid4().hex[:8]))
        try:
            collected.to_csv(tmp_output, index=False)
            os.replace(tmp_output, raw_output)
        except Exception:
            if tmp_output.exists():
                tmp_output.unlink()
            raise
        batch_id = service.update_from_csv(str(raw_output))
    reports = service.build_reports(
        as_of_date=getattr(args, "as_of", None) or getattr(args, "end_date", None),
        markets=args.market,
        output_directory=args.output,
        completed_through=getattr(args, "completed_through", None),
        index_ids=index_ids,
    )
    summary = {
        "batch_id": batch_id,
        "reports": [
            {
                "market": report["metadata"]["market"],
                "report_date": report["metadata"]["report_date"],
                "sector_count": report["metadata"]["sector_count"],
                "quality_status": report["metadata"]["quality_status"],
                "output_files": report.get("output_files", {}),
            }
            for report in reports
        ],
    }
    print(json.dumps(summary, ensure_ascii=False, indent=2))
    return 0
