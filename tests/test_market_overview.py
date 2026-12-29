import copy
import datetime as dt
import json
from pathlib import Path
import tempfile
import unittest
from unittest import mock
from zoneinfo import ZoneInfo

from index_valuation.market_overview import build_overview, build_changes, valuation_label, fact_hash
from index_valuation.allocation_guidance import build_guidance, local_narrative, explain, validate_narrative_response
from index_valuation.market_calendar import latest_completed_us_session, latest_completed_cn_session
from index_valuation.email_report import render_email_content
from index_valuation.email_delivery import deliver, _target
from tests.test_index_email import fixture
from tests import test_index_smtp as smtp_fixture


def input_fixture():
    digest = {'generated_at': '2026-10-09T00:00:00Z', 'calculation_versions': {'model_version': 'fixed'},
              'collection_run': {'started_at': 'now'}}
    reports, ranks = [], []
    for market, n in [('US', 3), ('CN_BROAD', 5), ('CN', 11)]:
        sectors = []
        for i in range(n):
            idx = market + str(i)
            sectors.append({'index_id': idx, 'sector': idx, 'market': market, 'trade_date': '2026-10-07',
                'source': 'provider', 'quality_status': 'ok', 'data_vintage': {'pit_quality': 'strict_provider_point_in_time'},
                'valuation': {'pe_ttm': 20, 'pb_lf': None, 'valuation_score': 70, 'valuation_basis': ['pe_ttm'],
                              'percentiles': {'pe_ttm': {'5y': 10, '10y': 70}},
                              'observation_frequency': 'monthly', 'observation_counts': {'pe_ttm': {'5y': 60, '10y': 73}},
                              'valuation_as_of_date': '2026-10-01'},
                'position': {'trend_state': 'persistent_up', 'drawdown_from_ath': -.1,
                             'return_series_kind': 'etf_adjusted_return_proxy'},
                'time_to_high': {'confirmed_high': {'episode_count': 12}}})
            ranks.append({'index_id': idx, 'ranking_confidence': 'medium', 'risks': ['原始风险']})
        reports.append({'metadata': {'market': market, 'report_date': '2026-10-07'}, 'sectors': sectors})
    return digest, reports, ranks


class OverviewTests(unittest.TestCase):
    def test_entire_universe_not_top_five(self):
        d, reports, ranks = input_fixture()
        o = build_overview(reports, ranks, d)
        self.assertEqual(len(o['per_index']), 19)
        self.assertEqual(o['coverage']['CN'], {'valid': 11, 'expected': 11})
        self.assertTrue(all(g['complete'] for g in o['market_groups']))
        self.assertNotIn('market_average_percentile', o)

    def test_missing_negative_pe_monthly_history_proxy_and_conflict(self):
        d, r, ranks = input_fixture()
        r[0]['sectors'][0]['valuation']['pe_ttm'] = -1
        o = build_overview(r, ranks, d)
        invalid, valid = o['per_index'][:2]
        self.assertIsNone(invalid['percentiles_5y_10y']['5y'])
        self.assertEqual(invalid['valuation_label'], '不可得')
        self.assertIsNone(valid['pb_lf'])
        self.assertEqual(valid['observation_counts']['pe_ttm']['10y'], 73)
        self.assertTrue(valid['percentile_conflict'])
        self.assertEqual(valid['return_series_label'], 'ETF复权收益代理')

    def test_official_and_equal_weight_alternative_not_double_counted(self):
        d,r,ranks=input_fixture()
        first=r[2]['sectors'][0];first['index_id']='CSI_000928'
        alternate=copy.deepcopy(first);alternate['index_id']='CSI_EW_000928'
        r[2]['sectors'].insert(0,alternate)
        o=build_overview(r,ranks,d)
        self.assertEqual(o['coverage']['CN']['valid'],11)
        self.assertNotIn('CSI_EW_000928',[x['index_id'] for x in o['per_index']])

    def test_boundary_labels_and_nonfinite(self):
        self.assertEqual([valuation_label(v) for v in [19.99, 20, 40, 60, 80]], ['极低','偏低','中性','偏高','极高'])
        self.assertEqual(valuation_label(float('nan')), '不可得')

    def test_zero_candidates_does_not_mean_bearish_or_liquidation(self):
        d,r,ranks=input_fixture();g=build_guidance(build_overview(r,ranks,d), [])
        self.assertEqual(g['readiness'], 'insufficient_adjustment_evidence')
        self.assertIn('不等于看空、清仓', g['new_money_pacing'])
        self.assertNotIn('个人仓位', json.dumps(g,ensure_ascii=False))

    def test_valid_strict_reference_and_no_confidence_promotion(self):
        d,r,ranks=input_fixture();refs=[{'index_id':'US0','is_strong_attention':True,'confidence':'medium'}]
        o=build_overview(r,ranks,d)
        self.assertEqual(build_guidance(o,refs)['eligible_index_ids'],['US0'])
        ranks[0]['ranking_confidence']='low'
        self.assertEqual(build_guidance(build_overview(r,ranks,d),refs)['eligible_index_ids'],[])

    def test_high_uptrend_and_low_downtrend_do_not_create_new_actions(self):
        d,r,ranks=input_fixture()
        for value, trend in [(90,'persistent_up'),(10,'persistent_down')]:
            r[0]['sectors'][0]['valuation']['valuation_score']=value
            r[0]['sectors'][0]['position']['trend_state']=trend
            g=build_guidance(build_overview(r,ranks,d),[])
            self.assertEqual(g['eligible_index_ids'],[])
            self.assertIn('暂无充分依据',g['overall_stance'])

    def test_partial_coverage_with_strict_reference_cannot_extrapolate(self):
        d,r,ranks=input_fixture();r[0]['sectors']=r[0]['sectors'][:1]
        g=build_guidance(build_overview(r,ranks,d),[{'index_id':'US0','confidence':'medium','is_strong_attention':True}])
        self.assertEqual(g['eligible_index_ids'],[])
        self.assertIn('覆盖1/3',g['market_directions'][0]['text'])

    def test_quality_failure_reduces_coverage(self):
        d,r,ranks=input_fixture();r[0]['sectors'][0]['quality_status']='stale'
        o=build_overview(r,ranks,d)
        self.assertEqual(o['coverage']['US']['valid'],2)
        self.assertTrue(o['market_groups'][0]['excluded_reasons'])

    def test_revision_vs_new_session_and_incompatible_version(self):
        d,r,ranks=input_fixture();o=build_overview(r,ranks,d);g=build_guidance(o,[])
        before={'market_overview':o,'allocation_guidance':g}
        self.assertIn('主要判断未变', build_changes(before,before,'已确认邮件')['summary'])
        after=copy.deepcopy(before);after['market_overview']['per_index'][0]['drawdown_pct']=-20
        self.assertEqual(build_changes(after,before,'已确认邮件')['changes'][0]['kind'],'数据修订')
        after['market_overview']['per_index'][0]['trade_date']='2026-10-08'
        self.assertEqual(build_changes(after,before,'已确认邮件')['changes'][0]['kind'],'新交易日')
        after['market_overview']['rule_version']='v2'
        self.assertIn('规则版本',build_changes(after,before,'已确认邮件')['summary'])

    def test_closed_ai_contract_rejects_numbers_direction_and_cache_mismatch(self):
        d,r,ranks=input_fixture();o=build_overview(r,ranks,d);g=build_guidance(o,[]);local=local_narrative(o,g)
        good={'fact_hash':local['structured_fact_hash'],'stance':g['overall_stance'],'sentence_ids':[0,2,1,3]}
        self.assertTrue(validate_narrative_response(good,local,g['overall_stance']))
        for bad in [dict(good,fact_hash='wrong-cache'),dict(good,stance='立即买入'),dict(good,number=80),dict(good,sentence_ids=[0,1,2,2])]:
            self.assertFalse(validate_narrative_response(bad,local,g['overall_stance']))

    def test_ai_timeout_and_corruption_fall_back(self):
        d,r,ranks=input_fixture();o=build_overview(r,ranks,d);g=build_guidance(o,[])
        with tempfile.TemporaryDirectory() as directory:
            path=Path(directory)/'model.json';path.write_text(json.dumps({'enabled':True,'api_key':'fake-test','model':'deepseek-flash'}))
            for caller in [mock.Mock(side_effect=TimeoutError()),mock.Mock(return_value='{"stance":"买入"}')]:
                actual=explain(o,g,path,caller)
                self.assertEqual(actual['text'],local_narrative(o,g)['text'])
                self.assertEqual(actual['provider'],'local_template')

    def test_treasury_combination_dates_units_and_no_auto_action(self):
        d,r,ranks=input_fixture()
        for x in r[0]['sectors']:
            x['valuation'].update(risk_free_10y=.06, risk_free_as_of_date='2026-10-06', risk_free_source='FRED:DGS10')
        o=build_overview(r,ranks,d);g=build_guidance(o,[])
        self.assertTrue(o['rates_context']['usable'])
        self.assertEqual(o['per_index'][0]['earnings_yield_pct'],5)
        self.assertEqual(o['per_index'][0]['earnings_yield_minus_treasury_pct'],-1)
        self.assertIn('6.00%',g['rates_guidance'])
        self.assertIn('不据此自动减配',g['rates_guidance'])
        self.assertEqual(g['eligible_index_ids'],[])
        self.assertIn('10年美债6.00%',local_narrative(o,g)['text'])

    def test_stale_future_missing_and_conflicting_treasury(self):
        d,r,ranks=input_fixture()
        for x in r[0]['sectors']:
            x['valuation'].update(risk_free_10y=.05,risk_free_as_of_date='2026-10-06',risk_free_source='FRED:DGS10')
        for date in ['2026-09-01','2026-10-08',None]:
            for x in r[0]['sectors']:x['valuation']['risk_free_as_of_date']=date
            o=build_overview(r,ranks,d)
            self.assertFalse(o['rates_context']['usable'])
            self.assertIsNone(o['per_index'][0]['earnings_yield_minus_treasury_pct'])
        for x in r[0]['sectors']:x['valuation']['risk_free_as_of_date']='2026-10-06'
        r[0]['sectors'][1]['valuation']['risk_free_10y']=.06
        o=build_overview(r,ranks,d)
        self.assertTrue(o['rates_context']['source_conflict'])
        self.assertIn('来源冲突',build_guidance(o,[])['rates_guidance'])

    def test_html_escape_plain_parity_and_shared_fund_group(self):
        with tempfile.TemporaryDirectory() as directory:
            root=Path(directory);day,d=fixture(root)
            d['top_opportunities'][0]['name']='<script>alert(1)</script>指数'
            c=render_email_content(d,root,'morning',day)
            self.assertNotIn('<script>',c['html_body'])
            self.assertIn('&lt;script&gt;',c['html_body'])
            for value in ['019548','10元','-9.0%','市场综述与整体配置建议','具体指数的执行条件','暂无充分依据调整']:
                self.assertIn(value,c['body']);self.assertIn(value,c['html_body'])
            self.assertLess(c['body'].index('大陆账户 · 配置参考'),c['body'].index('先看结论'))
            self.assertGreater(c['body'].index('具体指数的执行条件'),c['body'].index('先看结论'))
            self.assertNotIn('javascript:',c['html_body'])
            self.assertNotIn('src=',c['html_body'])


class CalendarTests(unittest.TestCase):
    def assert_session(self, timestamp, session):
        self.assertEqual(latest_completed_us_session(dt.datetime.fromisoformat(timestamp)),session)

    def test_manual_before_close_and_am_pm_dst(self):
        self.assert_session('2026-10-09T01:00:00+08:00','2026-10-07')
        self.assert_session('2026-10-09T04:14:00+08:00','2026-10-07')
        self.assert_session('2026-10-09T04:15:00+08:00','2026-10-08')
        self.assert_session('2026-12-03T05:14:00+08:00','2026-12-01')
        self.assert_session('2026-12-03T08:00:00+08:00','2026-12-02')
        self.assert_session('2026-12-03T20:00:00+08:00','2026-12-02')

    def test_cn_manual_before_close_and_national_holiday(self):
        for at, expected in [('2026-10-09T10:00:00+08:00','2026-10-08'),('2026-10-09T15:14:00+08:00','2026-10-08'),
                             ('2026-10-09T15:15:00+08:00','2026-10-09'),('2026-10-08T08:00:00+08:00','2026-09-30')]:
            self.assertEqual(latest_completed_cn_session(dt.datetime.fromisoformat(at)),expected)
        with self.assertRaisesRegex(ValueError,'CN holiday evidence'):
            latest_completed_cn_session(dt.datetime.fromisoformat('2028-02-01T20:00:00+08:00'))

    def test_holiday_weekend_early_close_unknown_calendar(self):
        self.assert_session('2026-07-04T08:00:00+08:00','2026-07-02')
        self.assert_session('2026-10-12T08:00:00+08:00','2026-10-09')
        self.assert_session('2026-11-28T02:14:00+08:00','2026-11-25')
        self.assert_session('2026-11-28T02:15:00+08:00','2026-11-27')
        with self.assertRaisesRegex(ValueError,'holiday evidence'):
            latest_completed_us_session(dt.datetime(2030,1,10,tzinfo=ZoneInfo('Asia/Shanghai')))


class HTMLSMTPTests(unittest.TestCase):
    setUp = smtp_fixture.SMTPTests.setUp
    def test_multipart_is_frozen_and_duplicate_not_resent(self):
        from email import policy
        from email.parser import BytesParser
        with mock.patch('index_valuation.smtp_delivery.smtplib.SMTP_SSL',return_value=self.client):
            transport=__import__('index_valuation.smtp_delivery',fromlist=['SMTPTransport']).SMTPTransport(self.config)
            args=(self.root/'state.json',self.config,'2026-10-09','evening','报告','数字4.2%',None,transport)
            self.assertEqual(deliver(*args,html_body='<p>数字4.2%</p>',report_context={'evidence':'frozen'}),0)
            self.assertEqual(deliver(*args,html_body='<p>更改</p>'),0)
        message=BytesParser(policy=policy.default).parsebytes(self.client.data.call_args.args[0])
        self.assertEqual(message.get_content_type(),'multipart/alternative')
        self.assertIn('4.2%',message.get_body(preferencelist=('plain',)).get_content())
        self.assertIn('4.2%',message.get_body(preferencelist=('html',)).get_content())
        self.assertEqual(self.item_for_evening()['html_body'],'<p>数字4.2%</p>')
        self.assertEqual(self.client.data.call_count,1)

    def item_for_evening(self):
        return json.loads((self.root/'state.json').read_text())['outbox']['2026-10-09:evening']


if __name__=='__main__':
    unittest.main()
