import unittest
import pandas as pd
from index_valuation.peg import historical_peg, historical_peg_text


def frame():
    return pd.DataFrame([
        dict(index_id='CSI_TEST', trade_date=d, valuation_as_of_date=d, close=float(p), pe_ttm=20.0,
             methodology_id='csi_800_official_price_tri_rolling_pe_v1', source='CSI official index-perf API')
        for d,p in [('2025-10-22',100),('2026-10-22',120)]])


class HistoricalPEGTests(unittest.TestCase):
    def test_formula_percent_units_and_price_not_total_return(self):
        data=frame();data['total_return_close']=[100,900]
        h=historical_peg(data,'2026-10-22')
        self.assertAlmostEqual(h['growth_pct'],20)
        self.assertAlmostEqual(h['value'],1)
        self.assertEqual(h['status'],'research_proxy')
        self.assertEqual(h['confidence'],'low')
        self.assertIn('历史代理',historical_peg_text({'historical_peg':h}))
        self.assertIn('2025-10-22',historical_peg_text({'historical_peg':h}))

    def test_future_does_not_change_result(self):
        data=frame();future=data.iloc[-1].copy()
        future.update(dict(trade_date='2027-10-22', valuation_as_of_date='2027-10-22',close=900,source='new source'))
        self.assertEqual(historical_peg(data,'2026-10-22'), historical_peg(pd.concat([data,pd.DataFrame([future])]),'2026-10-22'))

    def test_nonpositive_growth_is_not_a_missing_observation(self):
        for close in (100,80):
            data=frame();data.loc[1,'close']=close
            h=historical_peg(data,'2026-10-22')
            self.assertIsNone(h['value']);self.assertEqual(h['status'],'not_applicable')
            self.assertIn('不适用',historical_peg_text({'historical_peg':h}))

    def test_bad_data_and_methodology_changes_rejected(self):
        for col,value in [('source','other'),('methodology_id','other'),('valuation_as_of_date','2026-10-01'),
                          ('pe_ttm',0),('pe_ttm',float('nan')),('close',float('inf')),('close',-1),('index_id','OTHER')]:
            with self.subTest(col=col,value=value):
                data=frame();data.loc[1,col]=value
                h=historical_peg(data,'2026-10-22');self.assertIsNone(h['value']);self.assertEqual(h['status'],'unavailable')
        data=frame();middle=data.iloc[0].copy();middle.update(dict(trade_date='2026-01-01',source='other'))
        self.assertIsNone(historical_peg(pd.concat([data,pd.DataFrame([middle])]),'2026-10-22')['value'])

    def test_no_calendar_lookahead_and_tolerance_is_fixed(self):
        for base,allowed in [('2025-10-12',True),('2025-10-11',False),('2025-10-23',False)]:
            data=frame();data.loc[0,'trade_date']=data.loc[0,'valuation_as_of_date']=base
            self.assertEqual(historical_peg(data,'2026-10-22')['value'] is not None,allowed)
        self.assertIsNone(historical_peg(frame().tail(1),'2026-10-22')['value'])

    def test_monthly_and_equal_weighted_inputs_not_used_as_aggregate_eps(self):
        for method in ['yahoo_price_etf_proxy_worldperatio_monthly_pe_v1','etfrun_equal_weighted_pe_pb_chinext_etf_proxy_v1']:
            data=frame();data['methodology_id']=method
            self.assertEqual(historical_peg(data,'2026-10-22')['status'],'unavailable')

    def test_email_keeps_historical_separate_and_preserves_frozen_ranking(self):
        import copy
        import tempfile
        from pathlib import Path
        from tests.test_expected_peg import digest_fixture, freeze
        from index_valuation.email_report import render_email_content
        d, reports, ranked = digest_fixture()
        reports[0]['sectors'][0]['valuation']['historical_peg'] = historical_peg(frame(), '2026-10-22')
        freeze(d, reports, ranked)
        before = copy.deepcopy(d)
        with tempfile.TemporaryDirectory() as tmp:
            content = render_email_content(d, Path(tmp), 'manual', '2026-10-22')
            for kind in ('body', 'html_body'):
                self.assertIn('1.00（低置信度历史代理', content[kind])
                self.assertIn('此报告未记录可靠盈利预测', content[kind])
                self.assertIn('此报告未记录历史PEG证据', content[kind])
                self.assertIn('非未来盈利预测', content[kind])
        self.assertEqual(d, before)
