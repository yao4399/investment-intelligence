import copy
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from index_valuation.dynamic_allocation import generate, make_inputs, validate_response, verify
from index_valuation.mainland_brief import build_brief
from index_valuation.email_report import render_email_content
from tests.test_dynamic_allocation import data, response


class AllocationPolicyTests(unittest.TestCase):
    def decision(self, d):
        with tempfile.TemporaryDirectory() as tmp:
            config = Path(tmp)/'model.json'
            config.write_text(json.dumps({'enabled': True, 'api_key': 'fake'}))
            return generate(d, config, caller=lambda c,m,**kw: json.dumps(response(json.loads(m[1]['content']))))

    def test_public_fees_and_injected_performance_status_cannot_unlock_bonds(self):
        d = data()
        for p in d['fund_purchase']['funds']:
            p['performance'] = {'status': 'validated', 'return_pct': 100}
        inputs = make_inputs(d)
        self.assertEqual(inputs['limits']['foreign_bonds'], [0, 0])
        self.assertEqual(inputs['evidence']['foreign_bonds']['products'][0]['annual_fixed_fees_pct'], .65)
        with self.assertRaises(ValueError):
            validate_response(response(inputs, (25,25,15,15,15,5)), inputs)
        # Even a relaxed numeric limit cannot bypass the separate policy gate.
        inputs['limits']['foreign_bonds'][1] = 30
        with self.assertRaisesRegex(ValueError, 'evidence_gate'):
            validate_response(response(inputs, (25,25,15,15,15,5)), inputs)

    def test_old_market_and_partial_facts_have_market_specific_limits(self):
        d = data()
        for x in d['market_overview']['per_index']:
            if x['market'] == 'US':
                x.update(trade_date='1999-01-01', confidence='high')
        inputs = make_inputs(d)
        self.assertEqual(inputs['limits']['us'][1], 0)
        self.assertGreater(inputs['limits']['cn'][1], 0)
        with self.assertRaises(ValueError): validate_response(response(inputs), inputs)
        for x in d['market_overview']['per_index']:
            if x['market'] == 'CN_BROAD': x['trend_label'] = '不可估'
        self.assertEqual(make_inputs(d)['limits']['cn'][1], 0)

    def test_bond_reason_cannot_cite_only_the_treasury_yield(self):
        inputs = make_inputs(data()); r = response(inputs)
        r['allocations'][2]['reason']['evidence_ids'] = ['us_rates']
        with self.assertRaisesRegex(ValueError, 'unrelated_asset'): validate_response(r, inputs)

    def test_failed_collection_cannot_reuse_same_day_cached_facts(self):
        d = data()
        decision = self.decision(d)
        d['market_collection_status'] = {'US': {'status': 'failed'}}
        self.assertEqual(make_inputs(d)['limits']['us'][1], 0)
        with self.assertRaisesRegex(ValueError, 'policy mismatch'): verify(decision, d)
        d['market_collection_status']['US']['status'] = 'updated'
        self.assertGreater(make_inputs(d)['limits']['us'][1], 0)

    def test_both_success_and_failure_show_deterministic_admission(self):
        for success in (True, False):
            with self.subTest(success=success), tempfile.TemporaryDirectory() as tmp:
                d = data(); original = copy.deepcopy(d)
                d['dynamic_allocation'] = self.decision(d) if success else generate(d)
                d['mainland_brief'] = build_brief(d['market_overview'], d['allocation_guidance'], d)
                b = d['mainland_brief']
                self.assertEqual(b['schema_version'], 'mainland-reference-v5')
                self.assertEqual(b['equity_eligible_ids'], original['allocation_guidance']['eligible_index_ids'])
                self.assertEqual(d['market_overview'], original['market_overview'])
                self.assertEqual(d['fund_purchase'], original['fund_purchase'])
                row = next(r for r in b['reference_rows'] if r['asset'] == 'foreign_bonds')
                self.assertEqual(row['weight_pct'], 0 if success else None)
                self.assertIn('暂停配置', row['action'])
                before = copy.deepcopy(d)
                with patch('index_valuation.dynamic_allocation.generate', side_effect=AssertionError('frozen replay')):
                    out = render_email_content(d, Path(tmp), 'manual', '2026-10-12')
                self.assertEqual(d, before)
                for key in ('body', 'html_body'):
                    self.assertIn('境外资产 · 仅观察，暂停配置', out[key])
                    self.assertIn('人民币历史回报', out[key])
                    self.assertIn('货币基金不保本', out[key])
                    self.assertNotIn('20%代表资产类别', out[key])
                    self.assertNotIn('是固定规划示例', out[key])
                if success:
                    self.assertAlmostEqual(b['stress_example']['recovery_gain_pct'], 17.99)
                    self.assertIn('回本需上涨', out['body'])

    def test_missing_model_result_never_silently_restores_fixed_weights(self):
        d = data()
        d['mainland_brief'] = build_brief(d['market_overview'], d['allocation_guidance'], d)
        self.assertTrue(all(r['weight_pct'] is None for r in d['mainland_brief']['reference_rows']))
        with tempfile.TemporaryDirectory() as tmp:
            out = render_email_content(d, Path(tmp), 'manual', '2026-10-12')
        self.assertIn('暂不发布新比例', out['body'])


if __name__ == '__main__': unittest.main()
