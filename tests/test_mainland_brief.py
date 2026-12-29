"""Reference planning is separate from validated tactical equity candidates."""
import copy
import datetime as dt
import json
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest.mock import patch

from index_valuation.mainland_brief import (REFERENCE, build_brief, collect_macro, parse_treasury,
    ObservationError, validate_macro)
from index_valuation.market_overview import fact_hash
from index_valuation.allocation_guidance import build_guidance
from index_valuation.email_report import render_email_content, email_blocks
from tests.test_numeric_overview import digest_fixture, freeze

HTML = '<table><tr><th>2026-10-09(%)</th><th>1年</th><th>3年</th><th>10年</th></tr><tr><td>中债国债收益率曲线</td><td>1.2172</td><td>1.2816</td><td>1.6864</td></tr></table>'


def fixture():
    d,r,ranked=digest_fixture();freeze(d,r,ranked)
    return d


class MainlandBriefTests(unittest.TestCase):
    def test_policy_is_reference_not_market_optimized_and_stress_is_not_a_limit(self):
        d=fixture();d['mainland_brief']={'schema_version':'mainland-reference-v2'};before=copy.deepcopy(d)
        b=build_brief(d['market_overview'],d['allocation_guidance'],d)
        self.assertEqual(d,before)
        self.assertEqual(sum(x['weight_pct'] for x in b['reference_rows']),100)
        self.assertEqual([x['weight_pct'] for x in b['reference_rows']],[20,20,20,20,15,5])
        self.assertIn('至少5年',b['horizon']);self.assertIn('两位数',b['risk'])
        self.assertEqual(b['equity_eligible_ids'],[])
        stress=b['stress_example']
        calculated=sum(weight*stress['asset_returns_pct'][key]/100 for key,_,weight,_ in REFERENCE)
        self.assertAlmostEqual(calculated,stress['portfolio_return_pct'])
        self.assertEqual(stress['kind'],'hypothetical_not_backtest')
        for x in b['reference_rows']:
            if x['asset'] in {'cn','us'}:
                self.assertIn('不据此加仓',x['action'])

    def test_strict_gates_control_actions_and_never_reference_percentages(self):
        d=fixture();d['mainland_brief']={'schema_version':'mainland-reference-v2'};o=d['market_overview']
        refs=[{'index_id':'US0','confidence':'medium','is_strong_attention':True}]
        g=build_guidance(o,refs)
        b=build_brief(o,g,d)
        self.assertEqual(b['equity_eligible_ids'],['US0'])
        self.assertIn('可分批评估',b['headline'])
        original=[x['weight_pct'] for x in b['reference_rows']]
        for confidence,quality in [('low','ok'),('medium','segmented_history')]:
            o['per_index'][0].update(confidence=confidence,quality_status=quality)
            b=build_brief(o,build_guidance(o,refs),d)
            self.assertEqual(b['equity_eligible_ids'],[])
            self.assertEqual([x['weight_pct'] for x in b['reference_rows']],original)

    def test_preview_of_old_digest_never_collects_or_mutates_and_preserves_risks(self):
        d=fixture();before=copy.deepcopy(d)
        with tempfile.TemporaryDirectory() as tmp, patch('index_valuation.mainland_brief.collect_macro',side_effect=AssertionError('must not collect')):
            c=render_email_content(d,Path(tmp),'manual','2026-10-10')
        self.assertEqual(d,before)
        self.assertIn('本批未采集',c['body'])
        self.assertIn('暂停组合压力演算',c['body'])
        self.assertIn('未核验黄金长期水位',c['body'])
        self.assertLess(c['body'].index('大陆账户 · 配置参考'),c['body'].index('先看结论'))

    def test_frozen_brief_roundtrip_and_tampering(self):
        d=fixture();d['mainland_brief']=build_brief(d['market_overview'],d['allocation_guidance'],d)
        d=json.loads(json.dumps(d))
        with tempfile.TemporaryDirectory() as tmp:
            c=render_email_content(d,Path(tmp),'manual','2026-10-10')
            self.assertEqual(c['report_context']['mainland_brief']['structured_fact_hash'],d['mainland_brief']['structured_fact_hash'])
            d['mainland_brief']['reference_rows'][0]['weight_pct']=99
            with self.assertRaisesRegex(ValueError,'contradicts frozen'):
                render_email_content(d,Path(tmp),'manual','2026-10-10')

    def test_opening_is_bounded_and_missing_market_is_visible(self):
        d=fixture();d['market_overview']['market_groups'][0]['reported_count']=0
        b=build_brief(d['market_overview'],d['allocation_guidance'],d)
        self.assertIn('0/3项，部分缺失',b['dates'])
        with tempfile.TemporaryDirectory() as tmp:
            clean=fixture();_,blocks,_=email_blocks(clean,Path(tmp),'manual','2026-10-10')
        self.assertEqual([x['title'] for x in blocks[:3]],['市场综述与整体配置建议','大陆账户 · 配置参考','本期怎么做'])
        self.assertLess(sum(len(str(p)) for b in blocks[:3] for p in b.get('paragraphs',[]))+sum(len(str(p)) for b in blocks[:3] for p in b.get('rows',[])),850)


class MainlandMacroTests(unittest.TestCase):
    def test_explicit_date_and_tenor_values(self):
        x=parse_treasury(HTML,'2026-10-09')
        self.assertEqual(x['yields']['10y_pct'],1.6864)
        for html,status in [(HTML.replace('2026-10-09','2026-10-10'),'date_mismatch'),
                            (HTML.replace('1.2172','--'),'missing_data'),
                            (HTML.replace('1.2172','nan'),'parse_error'),
                            (HTML.replace('1.2172','168.64'),'parse_error'),
                            (HTML.replace('中债国债收益率曲线','中债商业银行债'),'parse_error'),
                            ('<html>blocked</html>','parse_error')]:
            with self.assertRaises(ObservationError) as ctx:
                parse_treasury(html,'2026-10-09')
            self.assertEqual(ctx.exception.status,status)

    def test_holiday_morning_publication_and_timezone(self):
        for at,expected in [('2026-10-10T08:00:00+08:00','2026-10-09'),
                            ('2026-10-09T08:00:00+08:00','2026-10-08'),
                            ('2026-10-09T17:59:00+08:00','2026-10-08'),
                            ('2026-10-09T10:00:00+00:00','2026-10-09'),
                            ('2026-10-06T20:00:00+08:00','2026-09-30')]:
            html=HTML.replace('2026-10-09',expected).encode()
            with patch('index_valuation.mainland_brief.subprocess.run',return_value=subprocess.CompletedProcess([],0,html,b'')) as run:
                m=collect_macro(dt.datetime.fromisoformat(at))
            self.assertEqual(m['cn_treasury']['status'],'usable')
            self.assertEqual(m['cn_treasury']['requested_date'],expected)
            self.assertIn(expected,run.call_args[0][0][-1])
            self.assertEqual(run.call_args.kwargs['timeout'],15)
            self.assertEqual(validate_macro(m),m)

    def test_timeout_is_bounded_and_does_not_become_zero_yield(self):
        with patch('index_valuation.mainland_brief.subprocess.run',side_effect=subprocess.TimeoutExpired('curl',15)) as run:
            m=collect_macro(dt.datetime.fromisoformat('2026-10-10T20:00:00+08:00'))
        self.assertEqual(run.call_count,2)
        self.assertEqual(m['cn_treasury']['status'],'timeout')
        d=fixture();d['mainland_macro']=m
        b=build_brief(d['market_overview'],d['allocation_guidance'],d)
        text=dict(b['water_rows'])['国内利率']
        self.assertIn('响应超时',text);self.assertNotIn('0.00%',text)
        m['cn_treasury']['status']='usable'
        with self.assertRaisesRegex(ValueError,'hash mismatch'):
            validate_macro(m)

    def test_parser_failure_not_retried_and_future_calendar_not_guessed(self):
        with patch('index_valuation.mainland_brief.subprocess.run',return_value=subprocess.CompletedProcess([],0,b'bad page',b'')) as run:
            m=collect_macro(dt.datetime.fromisoformat('2026-10-10T20:00:00+08:00'))
            self.assertEqual(run.call_count,1);self.assertEqual(m['cn_treasury']['status'],'parse_error')
            m=collect_macro(dt.datetime.fromisoformat('2030-10-10T20:00:00+08:00'))
            self.assertEqual(run.call_count,1);self.assertEqual(m['cn_treasury']['status'],'calendar_unavailable')


if __name__=='__main__':
    unittest.main()
