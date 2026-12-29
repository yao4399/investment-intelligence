"""Regression checks for numeric market evidence and frozen-report compatibility."""
import copy
import json
from pathlib import Path
import tempfile
import unittest

from tests.test_market_overview import input_fixture
from index_valuation.market_overview import build_overview, fact_hash
from index_valuation.allocation_guidance import build_guidance, local_narrative, legacy_narrative
from index_valuation.email_report import email_blocks, render_email_content, _overview_context
from index_valuation.overview_evidence import risk_text, valuation_text


def digest_fixture():
    d, reports, ranked = input_fixture()
    d.update(market_freshness_gate_version='market-current-batch-v1', delivery_scope='ALL',
             included_markets=['US','CN_BROAD','CN'], top_opportunities=[], strong_attention=[],
             market_trade_dates={m:'2026-10-07' for m in ('US','CN_BROAD','CN')},
             market_collection_status={m:{'status':'updated','trade_date':'2026-10-07'} for m in ('US','CN_BROAD','CN')})
    return d, reports, ranked


def freeze(d, reports, ranked):
    d['report_snapshots'] = {x['index_id']: copy.deepcopy(x) for r in reports for x in r['sectors']}
    d['report_snapshots_hash'] = fact_hash(d['report_snapshots'])
    d['market_overview'] = build_overview(reports, ranked, d)
    d['allocation_guidance'] = build_guidance(d['market_overview'], [])
    d['narrative'] = local_narrative(d['market_overview'], d['allocation_guidance'])


class NumericOverviewTests(unittest.TestCase):
    def test_all_broad_numbers_are_up_front_even_with_segmented_history(self):
        d,reports,ranked=digest_fixture()
        for x in reports[1]['sectors'] + reports[2]['sectors']:
            x['quality_status']='segmented_history'
        reports[1]['sectors'][0]['valuation'].update(pe_ttm=13.11, percentiles={'pe_ttm':{'5y':65.0119,'10y':48.7892}})
        freeze(d,reports,ranked)
        with tempfile.TemporaryDirectory() as tmp:
            _,blocks,_=email_blocks(d,Path(tmp),'manual','2026-10-09')
            water=next(b for b in blocks if b['title']=='市场历史水位')
            self.assertEqual(len(water['table_rows']),8)
            self.assertIn(('CN_BROAD0','13.11','65.0%','48.8%'),water['table_rows'])
            content=render_email_content(d,Path(tmp),'manual','2026-10-09')
            for k in ('body','html_body'):
                self.assertIn('已纳入11/11项',content[k])
                self.assertIn('历史行情有缺口',content[k])
                self.assertNotIn('0/11有效',content[k])
            self.assertLess(content['body'].index('13.11'),content['body'].index('先看结论'))
            self.assertIn('scope="col"',content['html_body'])

    def test_why_contains_numeric_trend_risk_and_real_validation_count(self):
        d,r,ranked=digest_fixture()
        x=r[0]['sectors'][0]
        x['position'].update(return_20d=.02378,return_60d=.02788,drawdown_from_ath=-.00662)
        x['data_vintage']['pit_quality']='latest_provider_backfill'
        x['model_diagnostics']={'live_shadow_validation':{'trade_date_count':19,'required_trade_dates':126,
             'calendar_month_count':2,'required_calendar_months':6},
             'live_prediction_calibration':{'mature_6m_origin_count':0}}
        ranked[0].update(ranking_confidence='low', forward_6m_median_pct=9.51,
                         downside_pct=.75,downside_metric_label='80%预测区间下限',
                         forecast_method='historical_median',stress_drawdown_pct=-13.94,recovery_required_pct=16.2)
        freeze(d,r,ranked)
        with tempfile.TemporaryDirectory() as tmp:
            c=render_email_content(d,Path(tmp),'manual','2026-10-09')
        for k in ('body','html_body'):
            for evidence in ['+2.4%','+2.8%','-13.9%','+16.2%','记录19天','至少126天','跨2个月','至少6个月','0期可核对','严格可配置方向0个']:
                self.assertIn(evidence,c[k])
        self.assertEqual(d['allocation_guidance']['eligible_index_ids'],[])

    def test_pb_has_its_own_percentiles_and_invalid_values_stay_unknown(self):
        d,r,ranked=digest_fixture()
        v=r[0]['sectors'][0]['valuation'];v.update(pb_lf=2.3)
        v['percentiles']['pb_lf']={'5y':22.22,'10y':100.1}
        x=build_overview(r,ranked,d)['per_index'][0]
        self.assertIn('PB 2.30倍（5年22.2%、10年不可得）',valuation_text(x))
        self.assertIn('5年10.0%、10年70.0%',valuation_text(x))
        ranked[0]['forecast_method']='ridge';ranked[0]['forward_6m_median_pct']=4.2
        x=build_overview(r,ranked,d)['per_index'][0]
        self.assertIn('模型点估计+4.2%',risk_text(x))
        self.assertNotIn('历史收益中位',risk_text(x))

    def test_missing_forecast_is_not_zero_or_an_allocation_action(self):
        d,r,ranked=digest_fixture();freeze(d,r,ranked)
        with tempfile.TemporaryDirectory() as tmp:
            c=render_email_content(d,Path(tmp),'manual','2026-10-09')
        self.assertIn('半年收益不可估',c['body'])
        self.assertNotIn('半年历史收益中位+0.0%',c['body'])
        self.assertIn('没有方向通过全部收益与风险要求',c['body'])

    def test_old_template_uses_frozen_numbers_without_loading_newer_report(self):
        d,r,ranked=digest_fixture();freeze(d,r,ranked)
        for key,version in [('market_overview','market-overview-rates-v2'),('allocation_guidance','allocation-rates-explanation-v2')]:
            d[key]['schema_version']=d[key]['rule_version']=version
            d[key].pop('structured_fact_hash');d[key]['structured_fact_hash']=fact_hash(d[key])
        d['narrative']=legacy_narrative(d['market_overview'],d['allocation_guidance'])
        old=copy.deepcopy(d)
        with tempfile.TemporaryDirectory() as tmp:
            (Path(tmp)/'2026-10-07_us.json').write_text('deliberately not a report')
            c=render_email_content(d,Path(tmp),'manual','2026-10-09')
        self.assertEqual(d,old)
        self.assertIn('20.00',c['body'])
        self.assertIn('未重新采集',c['body'])
        self.assertIn('新版',c['format_version'].replace('numeric-evidence','新版'))
        bad=copy.deepcopy(d);bad['narrative']['facts'][0]='伪造数据';bad['narrative']['text']='伪造数据'
        with self.assertRaisesRegex(ValueError,'contradicts'):
            _overview_context(bad,Path('/does-not-exist'))

    def test_frozen_fact_corruption_stops_rendering(self):
        d,r,ranked=digest_fixture();freeze(d,r,ranked)
        d['market_overview']['per_index'][0]['pe_ttm']=999
        with self.assertRaisesRegex(ValueError,'fact hash mismatch'):
            _overview_context(d,Path('/does-not-exist'))


if __name__=='__main__':
    unittest.main()
