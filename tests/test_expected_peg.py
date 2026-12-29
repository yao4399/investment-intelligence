import copy
import json
import tempfile
import unittest
from pathlib import Path

import pandas as pd

from index_valuation.peg import expected_peg, peg_text
from index_valuation.storage import SQLiteStore
from index_valuation.email_report import render_email_content, email_blocks
from index_valuation.market_overview import build_overview, fact_hash
from index_valuation.allocation_guidance import build_guidance, local_narrative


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

def sample():
    return dict(pe_ttm=20, expected_earnings_growth_pct=10,
                earnings_growth_as_of_date='2026-10-21', valuation_as_of_date='2026-10-21',
                trade_date='2026-10-21', earnings_growth_source='consensus-test',
                earnings_growth_horizon_years=3, earnings_growth_methodology_id='test',
                methodology_id='test', earnings_growth_basis='analyst_consensus_eps_cagr')


class ExpectedPEGTests(unittest.TestCase):
    def test_percentage_units_and_provenance(self):
        p = expected_peg(sample())
        self.assertEqual(p['value'], 2)
        self.assertEqual(p['status'], 'available')
        self.assertEqual(p['scoring_status'], 'display_only')
        text = peg_text({'expected_peg': p})
        for part in ('2.00', '+10.00%', '未来3年', '2026-10-21', 'consensus-test'):
            self.assertIn(part, text)

    def test_missing_invalid_nonpositive_and_incompatible_never_produce_number(self):
        cases = [('expected_earnings_growth_pct', x) for x in (None, 0, -1, float('nan'), float('inf'))]
        cases += [('pe_ttm', x) for x in (None, 0, -1, float('inf'))]
        cases += [('earnings_growth_source', ''), ('earnings_growth_horizon_years', None),
                  ('earnings_growth_basis', 'historical'), ('earnings_growth_methodology_id', 'other'),
                  ('earnings_growth_as_of_date', '2026-10-20'),
                  ('earnings_growth_as_of_date', '2026-10-22'), ('trade_date', '2026-10-20')]
        for key, value in cases:
            with self.subTest(key=key, value=value):
                row = sample(); row[key] = value
                p = expected_peg(row)
                self.assertIsNone(p['value'])
                self.assertTrue(p['reason'])
                self.assertIn('不可得', peg_text({'expected_peg': p}))

    def test_old_input_and_growth_revision_round_trip(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory); store = SQLiteStore(str(root / 'db.sqlite'))
            frame = pd.DataFrame([dict(trade_date='2026-10-21', index_id='TEST', market='CN', sector='测试', close=100, total_return_close=100, pe_ttm=20, pb_lf=2, dividend_yield_ttm=0.02, methodology_id='test', source='test')])
            path = root / 'input.csv'; frame.to_csv(path, index=False); store.ingest_csv(str(path))
            self.assertIsNone(expected_peg(store.load_latest().iloc[-1])['value'])
            row = sample(); row['trade_date'] = frame.iloc[0]['trade_date']
            row['valuation_as_of_date'] = row['earnings_growth_as_of_date'] = row['trade_date']
            for key, value in row.items():
                frame[key] = value
            frame.to_csv(path, index=False); store.ingest_csv(str(path))
            loaded = store.load_latest().iloc[-1]
            self.assertEqual(expected_peg(loaded)['value'], 2)
            revision = loaded['revision_no']
            store.ingest_csv(str(path))
            self.assertEqual(store.load_latest().iloc[-1]['revision_no'], revision)
            frame['expected_earnings_growth_pct'] = 20
            frame.to_csv(path, index=False); store.ingest_csv(str(path))
            loaded = store.load_latest().iloc[-1]
            self.assertEqual(expected_peg(loaded)['value'], 1)
            self.assertEqual(loaded['revision_no'], revision + 1)

    def test_all_indices_in_email_and_frozen_evidence_not_mutated(self):
        d, reports, ranked = digest_fixture()
        reports[0]['sectors'][0]['valuation']['expected_peg'] = expected_peg(sample())
        freeze(d, reports, ranked)
        before = copy.deepcopy(d)
        with tempfile.TemporaryDirectory() as tmp:
            _, blocks, _ = email_blocks(d, Path(tmp), 'manual', '2026-10-22')
            peg = next(b for b in blocks if b['title'] == 'PEG（全指数：预期与历史分列）')
            self.assertEqual(len(peg['table_rows']), 19)
            content = render_email_content(d, Path(tmp), 'manual', '2026-10-22')
            for kind in ('body', 'html_body'):
                self.assertIn('2.00', content[kind])
                self.assertIn('此报告未记录可靠盈利预测', content[kind])
                self.assertIn('此报告未记录历史PEG证据', content[kind])
        self.assertEqual(d, before)
