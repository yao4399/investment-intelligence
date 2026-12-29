#!/usr/bin/env python3
"""Build a numeric preview from saved reports; never collect, call AI or send mail."""
import argparse
import copy
import datetime as dt
import json
from pathlib import Path
import sys
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from index_valuation.signals import _rank_opportunity, _evaluate
from index_valuation.market_overview import build_overview, fact_hash, build_changes
from index_valuation.allocation_guidance import build_guidance, local_narrative
from index_valuation.email_report import render_email_content, _report_items


def preview_digest(original, report_dir):
    digest = copy.deepcopy(original)
    frozen = _report_items(original, report_dir)
    reports = []
    for market in original['included_markets']:
        suffix = {'US':'us','CN':'cn','CN_BROAD':'cn_broad'}[market]
        day = original['market_trade_dates'][market]
        report = json.loads((report_dir/(day+'_'+suffix+'.json')).read_text())
        if report['metadata']['market'] != market or report['metadata']['report_date'] != day:
            raise ValueError('saved report market/date mismatch')
        if report['metadata'].get('generated_at') and original.get('generated_at'):
            report_at=dt.datetime.fromisoformat(report['metadata']['generated_at'].replace('Z','+00:00'))
            digest_at=dt.datetime.fromisoformat(original['generated_at'].replace('Z','+00:00'))
            if report_at > digest_at:
                raise ValueError('saved report was revised after frozen digest')
        reports.append(report)
    items = [x for r in reports for x in r['sectors']]
    if set(frozen) != {x['index_id'] for x in items}:
        raise ValueError('saved report universe differs from frozen digest')
    for item in items:
        for key in ('index_id','market','trade_date','valuation','position','time_to_high'):
            if frozen[item['index_id']].get(key) != item.get(key):
                raise ValueError('saved report differs from frozen %s:%s' % (item['index_id'],key))
    ranked = [_rank_opportunity(x) for x in items]
    ranked = sorted([x for x in ranked if x], key=lambda x:(-x['opportunity_score'],x['index_id']))
    by_id = {x['index_id']:x for x in ranked}
    for old in original['top_opportunities']:
        new = by_id[old['index_id']]
        for key in ('opportunity_score','forward_6m_median_pct','downside_pct','stress_drawdown_pct',
                    'recovery_required_pct','ranking_confidence','capital_growth_tier'):
            if old.get(key) != new.get(key):
                raise ValueError('quantitative output changed: %s:%s' % (old['index_id'],key))
    strong = [x for x in (_evaluate(item) for item in items) if x.get('is_strong_attention') and x.get('is_candidate')]
    if {x['index_id'] for x in strong} != {x['index_id'] for x in original.get('strong_attention',[])}:
        raise ValueError('strict reference eligibility changed')
    digest['report_snapshots'] = {x['index_id']:copy.deepcopy(x) for x in items}
    digest['report_snapshots_hash'] = fact_hash(digest['report_snapshots'])
    digest['observation_evidence'] = ranked
    digest['observation_evidence_hash'] = fact_hash(ranked)
    digest['market_overview'] = build_overview(reports,ranked,digest)
    digest['allocation_guidance'] = build_guidance(digest['market_overview'],strong)
    digest['narrative'] = local_narrative(digest['market_overview'],digest['allocation_guidance'])
    digest['change_summary'] = build_changes(digest,original,'原模板报告')
    return digest


def main():
    p=argparse.ArgumentParser(description=__doc__)
    p.add_argument('--digest',type=Path,required=True)
    p.add_argument('--reports',type=Path,required=True)
    p.add_argument('--output',type=Path,required=True)
    args=p.parse_args()
    # This audit has an artifact-only write boundary, even if someone gives it production paths.
    service=(Path.home()/'.investment_intelligence').resolve()
    if args.output.resolve()==service or service in args.output.resolve().parents:
        raise ValueError('diagnostic output must not be a production directory')
    original=json.loads(args.digest.read_text())
    upgraded=preview_digest(original,args.reports)
    content=render_email_content(upgraded,args.reports,'manual',dt.date.today().isoformat())
    args.output.mkdir(parents=True,exist_ok=True)
    for name,text in [('digest.json',json.dumps(upgraded,ensure_ascii=False,indent=2)),
                      ('email_preview.html',content['html_body']),('email_preview.txt',content['body'])]:
        (args.output/name).write_text(text)
    print(json.dumps({'numeric_preview':True,'quantitative_outputs_unchanged':True,
                      'market_trade_dates':upgraded['market_trade_dates'],
                      'format_version':content['format_version'],
                      'eligible_count':len(upgraded['allocation_guidance']['eligible_index_ids'])},ensure_ascii=False))


if __name__=='__main__':
    main()
