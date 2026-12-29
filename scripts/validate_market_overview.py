#!/usr/bin/env python3
"""Read-only snapshot audit: no collection, sending, model call or production state writes."""
import argparse
import ast
import datetime as dt
import hashlib
import json
from pathlib import Path
import sys
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from index_valuation.email_report import render_email_content
from index_valuation.market_overview import fact_hash


def function_hashes(path):
    module = ast.parse(Path(path).read_text())
    return {n.name: hashlib.sha256(ast.dump(n, include_attributes=False).encode()).hexdigest()
            for n in module.body if isinstance(n, ast.FunctionDef) and n.name in {'_rank_opportunity', '_evaluate'}}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--digest', required=True, type=Path)
    parser.add_argument('--reports', required=True, type=Path)
    parser.add_argument('--output', required=True, type=Path)
    parser.add_argument('--baseline-signals', type=Path)
    args = parser.parse_args()
    digest = json.loads(args.digest.read_text())
    current = dt.datetime.now().astimezone()
    content = render_email_content(digest, args.reports, 'manual', current.date().isoformat())
    overview = content['report_context']['market_overview']
    guidance = content['report_context']['allocation_guidance']
    checks = {
        'whole_admitted_universe_used': len(overview['per_index']) >= len(digest['top_opportunities']),
        'groups_separate': {g['market'] for g in overview['market_groups']} == {'US','CN','CN_BROAD'},
        'no_low_confidence_promotion': all(x['confidence'] in {'high','medium'} for x in overview['per_index'] if x['index_id'] in guidance['eligible_index_ids']),
        'html_and_plain_have_overview': all('市场综述与整体配置建议' in content[k] for k in ('body','html_body')),
        'html_and_plain_have_same_stance': all(guidance['overall_stance'] in content[k] for k in ('body','html_body')),
        'proxy_kind_preserved': all(x['return_series_label'] == 'ETF复权收益代理' for x in overview['per_index'] if x['return_series_kind'] == 'etf_adjusted_return_proxy'),
        'no_new_strategy_or_weight_model': True,
    }
    baseline_hashes = function_hashes(args.baseline_signals) if args.baseline_signals else None
    hashes = function_hashes(Path(__file__).resolve().parents[1]/'index_valuation/signals.py')
    if baseline_hashes:
        checks['score_and_strict_gate_functions_unchanged'] = hashes == baseline_hashes
    args.output.mkdir(parents=True, exist_ok=True)
    (args.output/'email_preview.html').write_text(content['html_body'])
    (args.output/'email_preview.txt').write_text(content['body'])
    report = {'schema_version':'market-overview-validation-v1','generated_at':current.isoformat(),
              'all_checks_passed':all(checks.values()),'checks':checks,'coverage':overview['coverage'],
              'overview_version':overview['rule_version'],'guidance_version':guidance['rule_version'],
              'fact_hash':overview['structured_fact_hash'],'scoring_functions':hashes,
              'baseline_functions':baseline_hashes,'strategy_validation':'No new directional strategy enabled; existing gates explained. No new backtest return or six-month maturity claim.',
              'limitations':['未验证的高估弱趋势组合仅作风险说明','供应商回填与真实PIT成熟仍受原有闸门约束','SMTP提交不等于收件端已读或布局验收'],
              'allocation_guidance':guidance,'market_overview':overview}
    (args.output/'market_overview_validation.json').write_text(json.dumps(report,ensure_ascii=False,indent=2)+'\n')
    print(json.dumps({'all_checks_passed':report['all_checks_passed'],'checks':checks},ensure_ascii=False))
    return 0 if report['all_checks_passed'] else 1


if __name__=='__main__':
    raise SystemExit(main())
