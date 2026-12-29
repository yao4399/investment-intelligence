import copy
import json
from pathlib import Path
import tempfile
import unittest
from index_valuation.evidence_profile import build_profile, profile_rows
from index_valuation.mainland_brief import build_brief
from index_valuation.dynamic_allocation import generate, make_inputs, validate_response
from index_valuation.email_report import render_email_content
from tests.test_dynamic_allocation import data, response


class EvidenceProfileTests(unittest.TestCase):
    def test_comparison_reference_is_available_even_without_previous_weights(self):
        inputs=make_inputs(data());self.assertEqual(inputs['evidence']['previous']['status'],'unavailable')
        self.assertEqual(set(inputs['available_evidence_ids']),set(inputs['evidence']))
        r=response(inputs);r['comparison']={'text':'无上一期有效比例，依据本期资料建立参考。','evidence_ids':['previous','coverage']}
        validate_response(r,inputs)
        r['comparison']['evidence_ids']=['previous.weights']
        with self.assertRaisesRegex(ValueError,'evidence_unknown'):validate_response(r,inputs)

    def test_short_history_is_not_described_as_a_full_ten_year_window(self):
        d=data();x=d['market_overview']['per_index'][0]
        d['report_snapshots']={x['index_id']:{'position':{'series_segment_start':'2023-01-01'}}}
        p=build_profile(d)
        self.assertIn(x['name']+'历史不足十年',dict(profile_rows(p))['市场事实'])
        self.assertTrue(any(m['short_history'] for m in p['markets']))

    def test_quality_eligibility_does_not_leak_into_current_coverage(self):
        d=data()
        for g in d['market_overview']['market_groups']:g.update(complete=False,valid_count=0)
        inputs=make_inputs(d)
        self.assertNotIn('groups',inputs['evidence']['coverage'])
        self.assertNotIn('stance',inputs['evidence']['gates'])
        r=response(inputs)
        r['summary']['text']='A股宽基覆盖不完整，因此增加现金。'
        with self.assertRaisesRegex(ValueError,'coverage_contradiction'):validate_response(r,inputs)
        r['summary']['text']='A股预测尚未验证，估值与趋势可供配置研究。'
        validate_response(r,inputs)
        for x in d['market_overview']['per_index']:
            if x['market']=='CN_BROAD':x['trade_date']='1999-01-01'
        partial=make_inputs(d);r=response(partial, (60,25,0,0,10,5))
        r['summary']['text']='A股宽基覆盖不完整，因此增加现金。'
        validate_response(r,partial)

    def test_complete_facts_remain_usable_with_low_predictions_and_segmented_history(self):
        d=data()
        for x in d['market_overview']['per_index']:
            x.update(confidence='low',quality_status='segmented_history')
        for g in d['market_overview']['market_groups']:g.update(complete=False,valid_count=0)
        p=build_profile(d)
        self.assertTrue(all(m['current']==m['expected'] for m in p['markets']))
        self.assertTrue(all(m['basis_status']=='available' for m in p['markets']))
        self.assertEqual(p['prediction']['status'],'awaiting_outcomes')
        self.assertIn('估值与趋势资料较完整',dict(profile_rows(p))['配置依据'])

    def test_maturity_alone_never_becomes_validated(self):
        d=data()
        for x in d['market_overview']['per_index']:x['validation']['mature_forecasts']=24
        p=build_profile(d)
        self.assertEqual(p['prediction']['status'],'limited')
        d['report_snapshots']={x['index_id']:{'model_diagnostics':{'live_prediction_calibration':{'status':'validated','model_upgrade_allowed':True}}} for x in d['market_overview']['per_index']}
        self.assertEqual(build_profile(d)['prediction']['status'],'validated')

    def test_missing_or_old_market_facts_are_not_reclassified_by_good_confidence(self):
        d=data()
        for x in d['market_overview']['per_index']:
            if x['market']=='US':x.update(confidence='high',trade_date='1999-01-01')
        m=next(x for x in build_profile(d)['markets'] if x['market']=='US')
        self.assertEqual(m['basis_status'],'unavailable');self.assertEqual(m['current'],0)

    def test_partial_history_metrics_are_not_invented(self):
        d=data();d['market_overview']['per_index'][0]['percentiles_5y_10y']['10y']=None
        p=build_profile(d)
        m=next(m for m in p['markets'] if m['market']==d['market_overview']['per_index'][0]['market'])
        self.assertEqual(m['historical_percentiles'],m['expected']-1)
        self.assertEqual(m['basis_status'],'partial')

    def test_new_summary_does_not_assign_global_low_and_keeps_index_gates(self):
        d=data()
        with tempfile.TemporaryDirectory() as tmp:
            c=Path(tmp)/'config.json';c.write_text(json.dumps({'enabled':True,'api_key':'fake-test'}))
            def caller(config,messages,**kw):return json.dumps(response(json.loads(messages[1]['content'])))
            d['dynamic_allocation']=generate(d,c,caller=caller)
            d['mainland_brief']=build_brief(d['market_overview'],d['allocation_guidance'],d)
            b=d['mainland_brief'];self.assertEqual(b['schema_version'],'mainland-reference-v5')
            self.assertNotIn('预测证据置信度低，配置仅作研究',b['headline'])
            self.assertEqual(b['equity_eligible_ids'],[])
            before=copy.deepcopy(d);out=render_email_content(d,Path(tmp),'manual','2026-10-11')
            self.assertEqual(d,before)
            for field in ['body','html_body']:
                for s in ['市场事实','配置依据','预测验证','尚未验证','不据此加仓']:self.assertIn(s,out[field])

    def test_fallback_still_displays_available_facts_and_validation_state(self):
        d=data();d['dynamic_allocation']=generate(d)
        b=build_brief(d['market_overview'],d['allocation_guidance'],d)
        self.assertEqual(b['schema_version'],'mainland-reference-v5')
        self.assertEqual(dict(b['evidence_rows'])['预测验证'], '尚未验证：真实记录仍在积累，半年预测尚无成熟结果。')
        self.assertTrue(all(r['weight_pct'] is None for r in b['reference_rows']))

if __name__=='__main__':unittest.main()
