#!/usr/bin/env python3
"""Replay actual model output through isolated early/evening pipelines; never sends."""
import argparse
import copy
import json
from pathlib import Path
import shutil
import sys
import tempfile
from unittest.mock import patch
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from index_valuation.signals import generate_signal_digest
from index_valuation.email_report import render_email_content
from index_valuation.email_delivery import deliver
from scripts.validate_market_overview import function_hashes


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument('--reports', type=Path, required=True)
    p.add_argument('--decision', type=Path, required=True)
    p.add_argument('--output', type=Path, required=True)
    args = p.parse_args()
    production = Path.home()/'.investment_intelligence'
    if args.output.resolve() == production.resolve() or production.resolve() in args.output.resolve().parents:
        raise ValueError('audit must not write production state')
    args.output.mkdir(parents=True, exist_ok=True)
    original = json.loads((args.reports/'latest_signals.json').read_text())
    decision = json.loads(args.decision.read_text())
    assert decision['status'] == 'validated'
    model_calls, deliveries, checks = [], [], {}
    class SMTP:
        def send(self, subject, body, message_id, **kwargs):
            deliveries.append({'subject': subject, 'body': body, 'html_body': kwargs.get('html_body')})
            return 'mock_smtp_accepted'
    def model_call(config_path, inputs, caller=None):
        model_calls.append(inputs)
        response = copy.deepcopy(decision['response']);response['input_hash'] = inputs['input_hash']
        return json.dumps(response, ensure_ascii=False)
    def funds(digest, output):
        digest['fund_purchase'] = copy.deepcopy(original['fund_purchase'])
    with tempfile.TemporaryDirectory(prefix='dynamic-allocation-audit-') as tmp:
        root = Path(tmp);reports = root/'reports';reports.mkdir()
        for market, day in original['market_trade_dates'].items():
            suffix = {'US':'us', 'CN':'cn', 'CN_BROAD':'cn_broad'}[market]
            source = args.reports/(day+'_'+suffix+'.json')
            if source.exists(): shutil.copy2(source,reports)
        for scope,slot in [('ALL','evening'),('MORNING','morning')]:
            out = root/slot;out.mkdir()
            manifest = dict(original['collection_run'], markets=original['market_collection_status'],
                            mainland_macro=original.get('mainland_macro'), delivery_slot=slot)
            path = root/(slot+'.json');path.write_text(json.dumps(manifest))
            filename = 'latest_signals.json' if scope == 'ALL' else 'latest_signals_morning.json'
            (out/filename).write_text(json.dumps(original))
            with patch('index_valuation.dynamic_allocation._call',side_effect=model_call), patch('index_valuation.funds.service.attach',side_effect=funds), patch('index_valuation.signals._deepseek_commentary',return_value={'status':'disabled_for_audit'}):
                generate_signal_digest(str(reports),str(out),scope=scope,collection_status_path=str(path),deepseek_config_path='/audit/no-credentials')
            d = json.loads((out/filename).read_text())
            c = render_email_content(d,reports,slot,'2026-10-11')
            checks[slot+'_dynamic_model_used'] = d['dynamic_allocation']['status'] == 'validated' and d['mainland_brief']['schema_version'] == 'mainland-reference-v5'
            checks[slot+'_foreign_bonds_suspended'] = next(r for r in d['mainland_brief']['reference_rows'] if r['asset']=='foreign_bonds')['weight_pct'] == 0
            checks[slot+'_no_fixed_bond_weight'] = '20%代表资产类别' not in c['body'] and '海外债券20%' not in c['body']
            checks[slot+'_weights_sum_100'] = sum(r['weight_pct'] for r in d['mainland_brief']['reference_rows']) == 100
            checks[slot+'_eligibility_unchanged'] = d['allocation_guidance']['eligible_index_ids'] == original['allocation_guidance']['eligible_index_ids']
            checks[slot+'_markdown_dynamic'] = 'DeepSeek 思考后生成' in (out/filename.replace('.json','.md')).read_text()
            if scope == 'ALL':
                keys = ('index_id','opportunity_score','forward_6m_median_pct','ranking_confidence')
                checks['ranking_unchanged'] = [{k:x.get(k) for k in keys} for x in d['top_opportunities']] == [{k:x.get(k) for k in keys} for x in original['top_opportunities']]
            config = {'enabled':True,'transport':'smtp','recipient':'test@example.com','sender':'sender@example.com','smtp_host':'smtp.example.com','smtp_port':465,'smtp_security':'ssl'}
            for _ in range(2):
                assert deliver(root/'mock-outbox.json',config,'2026-10-11',slot,c['subject'],c['body'],None,SMTP(),html_body=c['html_body'],report_context=c['report_context'],format_version=c['format_version']) == 0
            (args.output/(slot+'.html')).write_text(c['html_body'])
        checks['one_model_generation_per_new_batch'] = len(model_calls) == 2
        checks['frozen_delivery_no_duplicate_submission'] = len(deliveries) == 2
        baseline = args.reports.parents[1]/'index_valuation/signals.py'
        if baseline.exists(): checks['scoring_and_gate_ast_unchanged'] = function_hashes(baseline) == function_hashes(Path(__file__).resolve().parents[1]/'index_valuation/signals.py')
    result = {'all_passed':all(checks.values()),'checks':checks,'real_email_sent':False,
              'model_validation':'Replays an actual validated response; both delivery calls are mocked; input snapshots are isolated copies.'}
    (args.output/'validation.json').write_text(json.dumps(result,ensure_ascii=False,indent=2))
    print(json.dumps(result,ensure_ascii=False))
    return 0 if result['all_passed'] else 1

if __name__ == '__main__': raise SystemExit(main())
