import copy
import json
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest.mock import Mock, patch

from index_valuation.dynamic_allocation import ASSETS, make_inputs, generate, verify, validate_response, SYSTEM_PROMPT
from index_valuation.mainland_brief import build_brief
from index_valuation.email_report import render_email_content
from tests.test_mainland_brief import fixture
from tests import test_overseas_assets as overseas_fixtures


def response(inputs, weights=(40, 25, 0, 15, 15, 5)):
    prose = lambda text, ids: {'text': text, 'evidence_ids': ids}
    return {'input_hash': inputs['input_hash'],
        'summary': prose('当前证据仍有限，兼顾人民币流动性和境外分散，股票保留观察。', ['gates', 'coverage']),
        'allocations': [{'asset': a, 'weight_pct': w, 'reason': prose('结合当前资料控制集中风险', inputs['asset_evidence'][a][:1])} for a, w in zip(ASSETS, weights)],
        'comparison': prose('根据本期覆盖和风险重新评估，保留分散同时增加流动性。', ['coverage', 'liquidity']),
        'risk': prose('主要承担股票波动、境外汇率和信用风险。', ['foreign_bonds', 'gates']),
        'review': prose('市场数据补齐、趋势确认或购买限制变化后重新评估。', ['coverage', 'gates'])}


def data():
    d = fixture()
    d['fund_purchase'] = overseas_fixtures.OverseasAssetsTests().snapshot()
    return d


class DynamicAllocationTests(unittest.TestCase):
    def config(self, root):
        p = Path(root)/'model.json'
        p.write_text(json.dumps({'enabled': True, 'api_key': 'fake-test', 'model': 'deepseek-flash'}))
        return p

    def decision(self, d, path, weights=(40, 25, 0, 15, 15, 5), previous=None):
        def caller(config, messages, **kw):
            self.assertTrue(kw['thinking'])
            self.assertEqual(config['reasoning_effort'], 'high')
            self.assertEqual(kw['max_tokens'],16384)
            self.assertEqual(config['timeout'],120)
            self.assertEqual(messages[0]['content'], SYSTEM_PROMPT)
            return json.dumps(response(json.loads(messages[1]['content']), weights), ensure_ascii=False)
        return generate(d, path, previous, caller)

    def test_real_contract_inputs_include_risks_dates_sources_fees_and_gates(self):
        d = data(); inputs = make_inputs(d)
        self.assertIn('us_rates', inputs['evidence'])
        self.assertIn('cn_rates', inputs['evidence'])
        self.assertIn('risk', next(v for k,v in inputs['evidence'].items() if ':' in k))
        self.assertEqual(inputs['evidence']['foreign_bonds']['products'][0]['annual_fixed_fees_pct'], .65)
        self.assertEqual(inputs['evidence']['gates']['eligible_index_ids'], [])
        self.assertEqual(inputs['limits']['gold'][1], 5)

    def test_different_batches_can_have_different_weights_without_mutating_scores(self):
        d = data(); before = copy.deepcopy(d)
        with tempfile.TemporaryDirectory() as tmp:
            p = self.config(tmp)
            a = self.decision(d, p)
            changed = copy.deepcopy(d)
            changed['market_overview']['per_index'][0]['trend_label'] = '持续下跌'
            b = self.decision(changed, p, (50, 25, 0, 10, 10, 5))
        self.assertEqual(a['status'], 'validated'); self.assertEqual(b['status'], 'validated')
        self.assertNotEqual(a['inputs']['input_hash'], b['inputs']['input_hash'])
        self.assertNotEqual(a['response']['allocations'], b['response']['allocations'])
        self.assertEqual(d, before)
        self.assertEqual(verify(a, d), a)

    def test_rejects_bad_total_types_concentration_and_fabricated_references(self):
        inputs = make_inputs(data()); good = response(inputs)
        for weights in [(25,25,15,15,15,0), (-5,55,15,15,15,5), (25,25,15,15,10,10),
                        (10,10,30,20,25,5), (25,25,15,15,float('nan'),5), (True,49,15,15,15,5)]:
            with self.subTest(weights=weights), self.assertRaises(ValueError):
                validate_response(response(inputs, weights), inputs)
        for mutate in [lambda r:r.update(input_hash='old'),
                       lambda r:r['summary'].update(text='建议买入并保证收益'),
                       lambda r:r['summary'].update(text='海外利率为99%'),
                       lambda r:r['summary'].update(evidence_ids=['invented']),
                       lambda r:r['allocations'][0]['reason'].update(evidence_ids=['gold']),
                       lambda r:r['allocations'][1].update(asset='cash')]:
            r = copy.deepcopy(good); mutate(r)
            with self.assertRaises(ValueError): validate_response(r, inputs)

    def test_absent_market_and_product_information_cannot_receive_weights(self):
        d = data(); d['fund_purchase'] = {}
        d['market_overview']['per_index'] = [x for x in d['market_overview']['per_index'] if x['market'] != 'US']
        inputs = make_inputs(d)
        self.assertEqual(inputs['limits']['foreign_bonds'][1], 0)
        self.assertEqual(inputs['limits']['us'][1], 0)
        with self.assertRaises(ValueError): validate_response(response(inputs), inputs)
        validate_response(response(inputs, (40,35,0,20,0,5)), inputs)

    def test_thinking_runs_each_generation_no_final_response_cache(self):
        d = data()
        with tempfile.TemporaryDirectory() as tmp:
            p = self.config(tmp)
            caller = Mock(side_effect=lambda c,m,**kw: json.dumps(response(json.loads(m[1]['content']))))
            for _ in range(2): self.assertEqual(generate(d,p,caller=caller)['status'], 'validated')
            self.assertEqual(caller.call_count, 2)
            self.assertTrue(caller.call_args.kwargs['thinking'])

    def test_fallback_is_visible_and_never_presents_old_weights_as_current(self):
        d = data()
        with tempfile.TemporaryDirectory() as tmp:
            p = self.config(tmp)
            for caller in [Mock(side_effect=TimeoutError()), Mock(return_value='bad json'), Mock(return_value='{}')]:
                x = copy.deepcopy(d); x['dynamic_allocation'] = generate(x,p,caller=caller)
                self.assertEqual(x['dynamic_allocation']['status'], 'unavailable')
                x['mainland_brief'] = build_brief(x['market_overview'],x['allocation_guidance'],x)
                c = render_email_content(x,Path(tmp),'manual','2026-10-11')
                self.assertIn('本期 AI 配置未生成',c['body'])
                self.assertTrue(all(r['weight_pct'] is None for r in x['mainland_brief']['reference_rows']))
                self.assertIn('待生成',c['html_body'])
                self.assertNotIn('是固定规划示例',c['body'])

    def test_process_hard_timeout_and_disabled_model_do_not_break_report(self):
        d = data()
        with patch('index_valuation.dynamic_allocation.subprocess.run', side_effect=subprocess.TimeoutExpired('worker',135)) as run:
            r = generate(d, '/not/a/real/config')
        self.assertEqual(run.call_args.kwargs['timeout'],135)
        self.assertEqual(r['error_category'],'timeout')
        self.assertEqual(generate(d)['error_category'],'not_configured')

    def test_truncated_thinking_output_is_distinct_from_network_failure(self):
        with patch('index_valuation.dynamic_allocation.subprocess.run', return_value=subprocess.CompletedProcess([],1,'','deepseek_error truncated_text_response')):
            r = generate(data(), '/audit/no-config')
        self.assertEqual(r['error_category'],'output_truncated')
        self.assertEqual(r['status'],'unavailable')

    def test_freezing_preview_and_tampering_no_network_no_gate_promotion(self):
        d = data(); prior = copy.deepcopy(d)
        prior['mainland_brief'] = {'schema_version': 'mainland-reference-v2'}
        prior['mainland_brief'] = build_brief(prior['market_overview'],prior['allocation_guidance'],prior)
        with tempfile.TemporaryDirectory() as tmp:
            d['dynamic_allocation'] = self.decision(d,self.config(tmp),previous=prior)
            d['mainland_brief'] = build_brief(d['market_overview'],d['allocation_guidance'],d)
            before = copy.deepcopy(d)
            with patch('index_valuation.dynamic_allocation.generate',side_effect=AssertionError('no new call')):
                c = render_email_content(d,Path(tmp),'manual','2026-10-11')
            self.assertEqual(d, before)
            self.assertEqual(d['mainland_brief']['equity_eligible_ids'],[])
            self.assertEqual(d['mainland_brief']['stress_example']['portfolio_return_pct'], -15.25)
            for k in ('body','html_body'):
                self.assertIn('DeepSeek 思考后生成',c[k])
                self.assertIn('现金 / 货币+20个百分点',c[k])
                self.assertIn('仅观察，不据此加仓',c[k])
            d['dynamic_allocation']['response']['allocations'][0]['weight_pct'] = 80
            with self.assertRaisesRegex(ValueError,'hash mismatch'):
                render_email_content(d,Path(tmp),'manual','2026-10-11')
            d = copy.deepcopy(before);d['market_trade_dates']['US'] = '2099-01-01'
            with self.assertRaisesRegex(ValueError,'source mismatch'):
                verify(d['dynamic_allocation'],d)

    def test_unchanged_weights_are_reconsidered_and_labelled_honestly(self):
        d = data(); prior = copy.deepcopy(d)
        prior['mainland_brief'] = {'schema_version': 'mainland-reference-v2'}
        prior['mainland_brief'] = build_brief(prior['market_overview'],prior['allocation_guidance'],prior)
        with tempfile.TemporaryDirectory() as tmp:
            prior['mainland_brief']['reference_rows'] = [dict(r, weight_pct=w) for r,w in zip(prior['mainland_brief']['reference_rows'], (40,25,0,15,15,5))]
            d['dynamic_allocation'] = self.decision(d,self.config(tmp),(40,25,0,15,15,5),prior)
            b = build_brief(d['market_overview'],d['allocation_guidance'],d)
        self.assertIn('比例维持',b['allocation_comparison'])
        self.assertIsNotNone(b['dynamic_allocation']['response']['comparison']['text'])

if __name__ == '__main__': unittest.main()
