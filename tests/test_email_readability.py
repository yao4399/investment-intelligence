"""Keep explanations understandable without losing frozen evidence or risk gates."""
import copy
from pathlib import Path
import tempfile
import unittest
from index_valuation.overview_evidence import constraint_text, validation_table, plain_risk_text
from index_valuation.email_report import email_blocks, render_email_content
from tests.test_numeric_overview import digest_fixture, freeze


def example():
    d,reports,ranked=digest_fixture()
    for item in reports[0]['sectors']:
        item['data_vintage']['pit_quality']='live_vintage_accumulating_backfilled_history'
        item['model_diagnostics']={'live_shadow_validation':{'trade_date_count':19,'required_trade_dates':126,
            'calendar_month_count':2,'required_calendar_months':6},'live_prediction_calibration':{'mature_6m_origin_count':0}}
    for r in ranked[:3]:
        r['ranking_confidence']='low'
    freeze(d,reports,ranked)
    return d


class EmailReadabilityTests(unittest.TestCase):
    def test_quoted_diagnostics_become_short_explanation_with_same_restriction(self):
        d=example();x=d['market_overview']['per_index'][0]
        text=constraint_text(x)
        self.assertIn('低置信度，仅观察',text)
        self.assertIn('半年预测还没有实际结果可核验',text)
        self.assertIn('后续修订',text)
        self.assertIn('暂不作为加仓依据',text)
        self.assertLess(len(text),85)
        for jargon in ['逐日留存','19/126','2/6','已成熟','当时可交易','PIT','vintage']:
            self.assertNotIn(jargon,text)

    def test_tracking_counts_are_preserved_in_appendix_not_market_cards(self):
        d=example();before=copy.deepcopy(d)
        with tempfile.TemporaryDirectory() as tmp:
            _,blocks,_=email_blocks(d,Path(tmp),'manual','2026-10-10')
            c=render_email_content(d,Path(tmp),'manual','2026-10-10')
        self.assertEqual(d,before)
        card=next(b for b in blocks if b['title']=='美股宽基 · 配置依据')
        message=next(v for k,v in card['rows'] if k=='如何看待')
        self.assertEqual(message.count('低置信度'),1)  # shared explanation, not repeated per index
        self.assertNotIn('126',message)
        appendix=next(b for b in blocks if b['title']=='预测可靠性与验证进度')
        self.assertIn(('美股宽基（3项）','记录19天\n至少126天','跨2个月\n至少6个月','0期可核对'),appendix['table_rows'])
        self.assertGreater(c['body'].index('【预测可靠性与验证进度】'),c['body'].index('【全覆盖指数的历史水位明细】'))
        for k in ('body','html_body'):
            self.assertIn('不代表基金不能购买',c[k])
            self.assertIn('满半年的预测',c[k])
            self.assertNotIn('真实逐日留存',c[k])
            self.assertNotIn('已成熟半年预测',c[k])
        self.assertIn('记录19天<br>至少126天',c['html_body'])

    def test_unknown_tracking_does_not_become_zero_or_ready(self):
        d=example();x=d['market_overview']['per_index'][0];x['validation']={};x['pit_quality']='unknown'
        rows=validation_table({'per_index':[x]})
        self.assertEqual(rows[0][1:],('未记录','未记录','未记录'))
        text=constraint_text(x)
        self.assertIn('当时是否已公开',text)
        self.assertNotIn('后续修订',text)
        self.assertIn('暂不作为加仓依据',text)

    def test_different_counts_within_a_market_are_not_merged(self):
        d=example();o=d['market_overview'];o['per_index'][0]['validation']['live_trade_dates']=18
        rows=validation_table(o)
        us=[r for r in rows if 'US' in r[0]]
        self.assertEqual(len(us),2)
        self.assertTrue(any('记录18天' in r[1] for r in us))
        self.assertTrue(any('记录19天' in r[1] for r in us))
        self.assertFalse(any(r[0]=='美股宽基（3项）' for r in rows))

    def test_completed_validation_does_not_keep_claiming_no_completed_forecasts(self):
        d=example();x=d['market_overview']['per_index'][0]
        x.update(confidence='medium',pit_quality='live_shadow_validated')
        x['validation']['mature_forecasts']=12
        text=constraint_text(x)
        self.assertNotIn('还没有实际结果',text)
        self.assertNotIn('后续修订',text)
        self.assertIn('仍需结合趋势和下行情景',text)
        # Still not a recommendation upgrade: renderer leaves all gates and references unchanged.
        self.assertEqual(d['allocation_guidance']['eligible_index_ids'],[])

    def test_risk_translation_keeps_numeric_or_unknown_risks_verbatim(self):
        self.assertIn('实时跟踪',plain_risk_text('真实vintage正在积累，历史训练仍含回填数据'))
        for text in ['压力情景回撤后需上涨16.2%才能回本','80%预测区间下限为负，存在明显下行情景','其他来源风险']:
            self.assertEqual(plain_risk_text(text),text)


if __name__=='__main__':
    unittest.main()
