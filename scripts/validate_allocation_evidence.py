#!/usr/bin/env python3
"""Validate one real allocation call on copied evidence; never collect or send."""
import argparse
import copy
import json
from pathlib import Path
import sys
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from index_valuation.dynamic_allocation import generate, verify
from index_valuation.market_overview import fact_hash
from index_valuation.mainland_brief import build_brief
from index_valuation.email_report import render_email_content
from scripts.validate_market_overview import function_hashes


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument('--reports', type=Path, required=True)
    source = p.add_mutually_exclusive_group(required=True)
    source.add_argument('--config', type=Path)
    source.add_argument('--decision', type=Path, help='Replay an already validated real response without calling again')
    p.add_argument('--output', type=Path, required=True)
    args = p.parse_args()
    production = (Path.home()/'.investment_intelligence').resolve()
    if args.output.resolve() == production or production in args.output.resolve().parents:
        raise ValueError('audit output must not be production')
    args.output.mkdir(parents=True, exist_ok=True)
    original = json.loads((args.reports/'latest_signals.json').read_text())
    before = copy.deepcopy(original)
    # Replay existing frozen facts before constructing a new, isolated decision.
    old = render_email_content(original, args.reports, 'manual', '2026-10-12')
    checks = {'historical_frozen_replay': original == before and fact_hash(old['report_context']['mainland_brief']) == fact_hash(original['mainland_brief'])}
    d = copy.deepcopy(original)
    d.pop('mainland_brief', None); d.pop('dynamic_allocation', None)
    decision = verify(json.loads(args.decision.read_text()), d) if args.decision else generate(d, args.config, original)
    (args.output/'decision.json').write_text(json.dumps(decision, ensure_ascii=False, indent=2))
    d['dynamic_allocation'] = decision
    d['mainland_brief'] = build_brief(d['market_overview'], d['allocation_guidance'], d)
    out = render_email_content(d, args.reports, 'manual', '2026-10-12')
    (args.output/'preview.html').write_text(out['html_body'])
    (args.output/'preview.txt').write_text(out['body'])
    (args.output/'digest.json').write_text(json.dumps(d, ensure_ascii=False, indent=2))
    checks.update(real_model_contract_passed=decision['status']=='validated',
                  equity_scores_and_gates_preserved=all(d.get(k)==original.get(k) for k in ('top_opportunities','allocation_guidance','market_overview')),
                  source_snapshot_unmodified=original==before,
                  foreign_bond_limit_zero=decision['inputs']['limits']['foreign_bonds']==[0,0],
                  no_fixed_twenty_percent='20%代表资产类别' not in out['body'] and '海外债券20%' not in out['body'],
                  product_status_visible='境外资产 · 仅观察，暂停配置' in out['body'])
    baseline = args.reports.parents[1]/'index_valuation/signals.py'
    if baseline.exists(): checks['scoring_ast_unchanged'] = function_hashes(baseline) == function_hashes(Path(__file__).resolve().parents[1]/'index_valuation/signals.py')
    result = {'schema_version':'allocation-evidence-validation-v1', 'checks':checks,
              'all_passed':all(checks.values()), 'real_email_sent':False,
              'market_trade_dates':d['market_trade_dates'], 'model_error':decision['error_category'],
              'limitation':'历史冻结行情副本上的合同验收，不是重新采集当日行情，也不是策略收益回测。'}
    (args.output/'validation.json').write_text(json.dumps(result, ensure_ascii=False, indent=2))
    print(json.dumps(result, ensure_ascii=False))
    return 0 if result['all_passed'] else 1


if __name__ == '__main__': raise SystemExit(main())
