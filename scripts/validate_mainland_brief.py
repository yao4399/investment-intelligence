#!/usr/bin/env python3
"""Generate into an isolated snapshot, collect rates only, mock all delivery."""
import argparse
import copy
import datetime as dt
import json
from pathlib import Path
import shutil
import sys
import tempfile
from unittest.mock import patch
sys.path.insert(0,str(Path(__file__).resolve().parents[1]))
from index_valuation.mainland_brief import collect_macro, REFERENCE
from index_valuation.signals import generate_signal_digest
from index_valuation.email_report import render_email_content
from index_valuation.email_delivery import deliver
from scripts.validate_market_overview import function_hashes


def main():
    p=argparse.ArgumentParser(description=__doc__)
    p.add_argument('--reports',type=Path,required=True)
    p.add_argument('--output',type=Path,required=True)
    args=p.parse_args()
    service=(Path.home()/'.investment_intelligence').resolve()
    if args.output.resolve()==service or service in args.output.resolve().parents:
        raise ValueError('audit output must not be production')
    args.output.mkdir(parents=True,exist_ok=True)
    original=json.loads((args.reports/'latest_signals.json').read_text())
    # A later morning run may have replaced the latest manifest while this is
    # auditing an evening digest. Reuse that digest's own frozen batch evidence.
    manifest=dict(original['collection_run'], markets=copy.deepcopy(original['market_collection_status']))
    macro=collect_macro(dt.datetime.now(dt.timezone.utc))
    manifest['mainland_macro']=macro
    calls=[]
    class FakeSMTP:
        def send(self, subject, body, message_id, **kw):
            calls.append({'subject':subject,'body':body,'html_body':kw.get('html_body')})
            return 'mock_smtp_accepted'
    with tempfile.TemporaryDirectory(prefix='mainland-brief-audit-') as tmp:
        root=Path(tmp); reports=root/'reports'; reports.mkdir()
        for market,day in original['market_trade_dates'].items():
            if market not in original['included_markets']:
                continue
            suffix={'US':'us','CN':'cn','CN_BROAD':'cn_broad'}[market]
            shutil.copy2(args.reports/(day+'_'+suffix+'.json'),reports)
        status=root/'collection.json';status.write_text(json.dumps(manifest))
        def frozen_funds(digest,output):
            digest['fund_purchase']=copy.deepcopy(original.get('fund_purchase',{}))
        with patch('index_valuation.funds.service.attach',side_effect=frozen_funds):
            generate_signal_digest(str(reports),str(root/'out'),scope='ALL',collection_status_path=str(status))
        d=json.loads((root/'out/latest_signals.json').read_text())
        c=render_email_content(d,reports,'evening',dt.date.today().isoformat())
        keys=('index_id','opportunity_score','forward_6m_median_pct','downside_pct','ranking_confidence')
        old=[{k:x.get(k) for k in keys} for x in original['top_opportunities']]
        new=[{k:x.get(k) for k in keys} for x in d['top_opportunities']]
        checks={'top_five_unchanged':old==new,
                'eligibility_unchanged':d['allocation_guidance']['eligible_index_ids']==original['allocation_guidance']['eligible_index_ids'],
                'no_model_has_explicit_fallback':d['dynamic_allocation']['status']=='unavailable' and all(r['weight_pct'] is None for r in d['mainland_brief']['reference_rows']),
                'macro_frozen_from_manifest':d['mainland_macro']==macro,
                'markdown_has_fallback_notice':'本期 AI 配置未生成' in (root/'out/latest_signals.md').read_text()}
        config={'enabled':True,'transport':'smtp','recipient':'test@example.com','sender':'sender@example.com','smtp_host':'smtp.example.com','smtp_port':465,'smtp_security':'ssl'}
        for _ in range(2):
            result=deliver(root/'mock-outbox.json',config,'2026-10-10','evening',c['subject'],c['body'],None,FakeSMTP(),
                           html_body=c['html_body'],report_context=c['report_context'],format_version=c['format_version'])
            assert result==0
        state=json.loads((root/'mock-outbox.json').read_text())
        checks['single_frozen_submission']=len(calls)==1 and calls[0]['html_body']==c['html_body']
        checks['outbox_reference_frozen']=state['outbox']['2026-10-10:evening']['report_context']['mainland_brief']==json.loads(json.dumps(c['report_context']['mainland_brief']))
        for name,payload in [('preview.html',c['html_body']),('preview.txt',c['body']),
                             ('preview_digest.json',json.dumps(d,ensure_ascii=False,indent=2)),
                             ('macro.json',json.dumps(macro,ensure_ascii=False,indent=2))]:
            (args.output/name).write_text(payload)
        baseline=args.reports.parents[1]/'index_valuation/signals.py'
        if baseline.exists():
            checks['scoring_and_gate_ast_unchanged']=function_hashes(baseline)==function_hashes(Path(__file__).resolve().parents[1]/'index_valuation/signals.py')
        result={'all_passed':all(checks.values()),'checks':checks,'macro_status':macro['cn_treasury']['status'],
                'market_dates':d['market_trade_dates'],'real_email_sent':False,
                'limitations':['股市与基金使用只读冻结快照；仅人民币国债为本次实时采集',
                               '压力演算不等于最优组合回测；原有低置信度闸门不变']}
        (args.output/'validation.json').write_text(json.dumps(result,ensure_ascii=False,indent=2))
        print(json.dumps(result,ensure_ascii=False))
        return 0 if result['all_passed'] else 1


if __name__=='__main__':
    raise SystemExit(main())
