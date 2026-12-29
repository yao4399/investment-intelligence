#!/usr/bin/env python3
"""Read-only production coverage audit; all outputs go to an explicit directory."""
import argparse
from collections import Counter
import json
from pathlib import Path
import sqlite3
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import pandas as pd
from index_valuation.peg import historical_peg, expected_peg, HISTORICAL_VERSION


def validate(database, digest_path, output):
    digest = json.loads(Path(digest_path).read_text())
    results = []
    with sqlite3.connect(Path(database).resolve().as_uri() + '?mode=ro', uri=True) as c:
        c.execute('PRAGMA query_only=ON')
        for idx, item in digest['report_snapshots'].items():
            day = item['trade_date']
            start = (pd.Timestamp(day) - pd.DateOffset(years=1) - pd.Timedelta(days=10)).strftime('%Y-%m-%d')
            frame = pd.read_sql_query('''SELECT * FROM (
                SELECT *, ROW_NUMBER() OVER(PARTITION BY index_id,trade_date ORDER BY revision_no DESC) n
                FROM daily_metric_revision WHERE index_id=? AND trade_date>=? AND trade_date<=?
                ) WHERE n=1 ORDER BY trade_date''', c, params=(idx,start,day))
            history = historical_peg(frame, day)
            if history['value'] is not None:
                # Independent arithmetic identity: (Pnow * PEold)/(Pold * PEnow).
                growth = 100 * ((history['price_close'] * history['base_pe_ttm']) /
                                (history['base_price_close'] * history['pe_ttm']) - 1)
                assert abs(history['value'] - history['pe_ttm'] / growth) < 1e-8
            results.append(dict(index_id=idx, name=item.get('sector',idx), market=item['market'],
                                trade_date=day, expected_peg=expected_peg(frame.iloc[-1]) if len(frame) else {},
                                historical_peg=history))
    counts = Counter(x['historical_peg']['status'] for x in results)
    summary = dict(version=HISTORICAL_VERSION,total=len(results),historical_counts=dict(counts),
                   expected_available=sum(x['expected_peg'].get('value') is not None for x in results),
                   historical_numeric_available=counts['research_proxy'],
                   historical_numeric_unavailable_pct=round(100*(1-counts['research_proxy']/len(results)),2),
                   rows=results)
    output=Path(output);output.mkdir(parents=True,exist_ok=True)
    (output/'coverage.json').write_text(json.dumps(summary,ensure_ascii=False,indent=2))
    lines=['# 历史PEG只读覆盖核验', '', f'版本：{HISTORICAL_VERSION}；活跃指数{len(results)}项。', '',
           '|指数|历史PEG|隐含盈利同比|状态/原因|','|---|---:|---:|---|']
    for x in results:
        h=x['historical_peg'];lines.append('|%s|%s|%s|%s|' % (x['name'],
            '%.2f'%h['value'] if h['value'] is not None else '—',
            '%+.2f%%'%h['growth_pct'] if h['growth_pct'] is not None else '—', h['reason'] or '低置信度研究代理'))
    (output/'coverage.md').write_text('\n'.join(lines)+'\n')
    print(json.dumps({k:v for k,v in summary.items() if k!='rows'},ensure_ascii=False))


if __name__=='__main__':
    p=argparse.ArgumentParser();p.add_argument('--database',required=True);p.add_argument('--digest',required=True);p.add_argument('--output',required=True)
    args=p.parse_args();validate(args.database,args.digest,args.output)
