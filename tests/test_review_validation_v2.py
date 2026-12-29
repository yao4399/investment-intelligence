import datetime as dt
import json
import sqlite3
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import numpy as np
import pandas as pd

from index_valuation.config import AnalyticsConfig
from index_valuation.features import observation_percentile
from index_valuation.live_validation import live_prediction_calibration
from index_valuation.storage import SQLiteStore
from index_valuation.api import IndexQueryService
from index_valuation.digest_outbox import deliver


def fixture():
    dates = pd.bdate_range('2010-01-01', periods=2300)
    history = pd.DataFrame({'trade_date': dates, 'total_return_close': np.arange(2300) + 100.,
                            'source': 'test', 'methodology_id': 'test', 'return_series_kind': 'total_return'})
    rows = []
    for position in range(1, 1900, 22):
        close = history.iloc[position - 1].total_return_close
        rows.append(dict(report_date=dates[position - 1], generated_at=dates[position - 1].strftime('%Y-%m-%dT22:00:00Z'),
                         index_id='TEST', market='US', feature_version='v9', model_version='v2', event_definition_version='v2',
                         vintage_quality='live_vintage_accumulating_backfilled_history',
                         payload_json=json.dumps(dict(prediction_mode='live_frozen_v2', source='test', methodology_id='test', position={'return_series_kind': 'total_return'})),
                         total_return_close=close, running_high=close,
                         expected_return_6m=126 / (close + 1), baseline_return_6m=0.,
                         positive_probability_6m=1., baseline_positive_probability_6m=.5,
                         severe_drawdown_probability_6m=0., baseline_severe_drawdown_probability_6m=.5,
                         entry_adverse_p10_6m=0., baseline_entry_adverse_p10_6m=-.5,
                         probability_high_6m=1., baseline_probability_high_6m=.5,
                         probability_high_12m=1., baseline_probability_high_12m=.5))
    return pd.DataFrame(rows), history, AnalyticsConfig(live_calibration_min_mature_6m_origins=6,
        live_calibration_min_non_overlapping_origins=6, live_calibration_min_subwindow_origins=3)


class ValidationV2Tests(unittest.TestCase):
    def test_later_revision_cannot_change_earlier_percentiles(self):
        short = observation_percentile(pd.Series([10., 20., 30.]), pd.Series(['a', 'b', 'c']), None, 2)[0]
        long = observation_percentile(pd.Series([10., 20., 30., 40.]), pd.Series(['a', 'b', 'c', 'b']), None, 2)[0]
        pd.testing.assert_series_equal(short, long.iloc[:3])
        self.assertEqual(long.iloc[-1], 1.)

    def test_all_targets_and_both_windows_pass_for_perfect_forecasts(self):
        p, h, c = fixture()
        result = live_prediction_calibration(p, h, c)
        self.assertTrue(result['model_upgrade_allowed'], result)
        positions = [h.index[h.trade_date.eq(date)][0] for date in pd.to_datetime(result['selected_origins'])]
        self.assertTrue(all(b - a > 253 for a, b in zip(positions, positions[1:])))

    def test_missing_target_and_disjoint_model_baseline_samples_fail(self):
        p, h, c = fixture()
        p['probability_high_12m'] = np.nan
        result = live_prediction_calibration(p, h, c)
        self.assertFalse(result['model_upgrade_allowed'])
        self.assertEqual(result['target_valid_counts']['confirmed_high_12m_brier_skill'], 0)
        p, h, c = fixture()
        p.loc[p.index % 2 == 0, 'expected_return_6m'] = np.nan
        p.loc[p.index % 2 == 1, 'baseline_return_6m'] = np.nan
        self.assertEqual(live_prediction_calibration(p, h, c)['common_valid_origin_count'], 0)

    def test_late_window_failure_blocks_even_if_full_skill_positive(self):
        p, h, c = fixture()
        p.loc[p.index >= len(p) // 2, 'expected_return_6m'] = -0.1
        result = live_prediction_calibration(p, h, c)
        self.assertFalse(result['model_upgrade_allowed'])
        self.assertIn('late_forward_return_mae_skill', result['failed_gates'])

    def test_legacy_and_backdated_generation_are_excluded(self):
        p, h, c = fixture()
        p['payload_json'] = '{}'
        self.assertFalse(live_prediction_calibration(p, h, c)['model_upgrade_allowed'])
        p, h, c = fixture()
        p['generated_at'] = '2026-09-16T00:00:00Z'
        result = live_prediction_calibration(p, h, c)
        self.assertEqual(result['excluded_prediction_count'], len(p))

    def test_mature_outcomes_are_immutable_and_rebasing_is_consistent(self):
        p, h, c = fixture()
        with tempfile.TemporaryDirectory() as directory:
            store = SQLiteStore(str(Path(directory) / 'test.db'))
            first = live_prediction_calibration(p, h, c, store)
            revised = h.copy()
            revised['total_return_close'] *= 0.01
            rebased = live_prediction_calibration(p, revised, c)
            self.assertEqual(first['confirmed_high_12m_brier_skill'], rebased['confirmed_high_12m_brier_skill'])
            revised['total_return_close'] = revised['total_return_close'].iloc[::-1].to_numpy()
            after = live_prediction_calibration(p, revised, c, store)
            self.assertEqual(first['forward_return_mae'], after['forward_return_mae'])
            with store.connect() as connection:
                payload = json.loads(connection.execute('SELECT payload_json FROM live_outcome LIMIT 1').fetchone()[0])
            self.assertTrue(payload['path'])
            self.assertEqual(payload['provenance']['source'], 'test')

    def test_methodology_and_source_changes_are_isolated(self):
        p, h, c = fixture()
        h['methodology_id'] = 'changed'
        result = live_prediction_calibration(p, h, c)
        self.assertGreater(result['isolated_outcome_count'], 0)
        self.assertFalse(result['model_upgrade_allowed'])

    def test_reports_append_and_known_at_is_real_readonly(self):
        with tempfile.TemporaryDirectory() as directory:
            db = Path(directory) / 'test.db'
            store = SQLiteStore(str(db))
            base = dict(report_date='2020-01-01', market='US', feature_version='v', event_definition_version='v', model_version='v', generated_at='2020-01-02T00:00:00Z', prediction_mode='historical_research')
            store.save_report({'metadata': dict(base), 'sectors': []})
            cutoff = dt.datetime.now(dt.timezone.utc).isoformat()
            store.save_report({'metadata': dict(base), 'sectors': []})
            self.assertEqual(len(store.load_report_snapshots()), 2)
            self.assertEqual(len(store.load_report_snapshots(known_at=cutoff)), 1)
            self.assertTrue(store.load_live_predictions().empty)
            service = IndexQueryService(str(db))
            with service.store.connect() as connection:
                with self.assertRaises(sqlite3.OperationalError):
                    connection.execute('CREATE TABLE forbidden (id INTEGER)')
            missing = Path(directory) / 'missing.db'
            with self.assertRaises(sqlite3.OperationalError):
                IndexQueryService(str(missing)).daily_reports()
            self.assertFalse(missing.exists())


class DigestOutboxV2Tests(unittest.TestCase):
    def run_delivery(self, root, sender, slot='morning'):
        path = root / 'state.json'
        state = json.loads(path.read_text()) if path.exists() else {}
        result = deliver(path, state, {'receiver_id': 'test'}, 'title', 'content', '2026-09-16', slot, sender)
        return result, json.loads(path.read_text())

    def test_timeout_retries_same_uuid_and_success_never_repeats(self):
        with tempfile.TemporaryDirectory() as directory:
            sender = mock.Mock(side_effect=[TimeoutError('lost response'), {'message_id': 'ok'}])
            result, state = self.run_delivery(Path(directory), sender)
            self.assertEqual(result, 0)
            self.assertEqual(sender.call_args_list[0].args[0]['message_uuid'], sender.call_args_list[1].args[0]['message_uuid'])
            self.run_delivery(Path(directory), sender)
            self.assertEqual(sender.call_count, 2)
            self.assertTrue(state['delivery_health']['delivery_ok'])

    def test_crash_after_success_resumes_uuid_and_expired_unknown_is_held(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            sender = mock.Mock(side_effect=SystemExit('crash after server acceptance'))
            with self.assertRaises(SystemExit):
                self.run_delivery(root, sender)
            saved = json.loads((root / 'state.json').read_text())
            item = saved['outbox']['2026-09-16:morning']
            self.assertEqual(item['state'], 'sending')
            token = item['uuid']
            sender = mock.Mock(return_value={})
            self.run_delivery(root, sender)
            self.assertEqual(sender.call_args.args[0]['message_uuid'], token)
            item['first_request_at'] = '2026-01-01T00:00:00+00:00'
            (root / 'state.json').write_text(json.dumps(saved))
            sender.reset_mock()
            result, state = self.run_delivery(root, sender)
            sender.assert_not_called()
            self.assertEqual(result, 1)
            self.assertEqual(state['delivery_health']['delivery_unknown_count'], 1)

    def test_foreign_exception_does_not_abort_other_slots(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            result, state = self.run_delivery(root, mock.Mock(side_effect=RuntimeError('foreign')))
            self.assertEqual(result, 1)
            sender = mock.Mock(side_effect=[RuntimeError('foreign')] * 3 + [{}])
            result, state = self.run_delivery(root, sender, 'evening')
            self.assertEqual(state['outbox']['2026-09-16:evening']['state'], 'sent')
            self.assertEqual(state['delivery_health']['pending_count'], 1)

class AdditionalBoundaryTests(unittest.TestCase):
    def test_uuid_reaches_feishu_request_body(self):
        import weibo_archive as weibo
        token = mock.MagicMock()
        token.__enter__.return_value.read.return_value = b'{"tenant_access_token":"token"}'
        response = mock.MagicMock()
        response.__enter__.return_value.read.return_value = b'{"code":0,"data":{"message_id":"id"}}'
        with mock.patch.object(weibo.urllib.request, 'urlopen', side_effect=[token, response]) as network:
            weibo.send_feishu_notification(dict(app_id='id', app_secret='secret', receiver_id='test', message_uuid='fixed-id'), 't', 'c', 1)
        self.assertEqual(json.loads(network.call_args.args[0].data)['uuid'], 'fixed-id')

    def test_later_token_failure_cannot_reset_unknown_delivery_window(self):
        from weibo_archive import FeishuDeliveryError
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            helper = DigestOutboxV2Tests()
            sender = mock.Mock(side_effect=[TimeoutError('unknown'), FeishuDeliveryError('token', stage='token'), FeishuDeliveryError('token', stage='token')])
            result, state = helper.run_delivery(root, sender)
            item = state['outbox']['2026-09-16:morning']
            self.assertEqual(item['state'], 'delivery_unknown')
            self.assertIn('first_request_at', item)

    def test_append_does_not_reclassify_earlier_valuation_frequency(self):
        from index_valuation.features import add_features
        dates = pd.to_datetime(['2020-01-01', '2020-01-02', '2020-02-02', '2020-03-03', '2020-04-03'])
        frame = pd.DataFrame(dict(trade_date=dates, total_return_close=100., pe_ttm=[10., 20., 30., 40., 50.],
                                  pb_lf=np.nan, ps_ttm=np.nan, dividend_yield_ttm=np.nan,
                                  valuation_as_of_date=dates.strftime('%Y-%m-%d')))
        config = AnalyticsConfig(min_percentile_observations=2, max_calendar_gap_days=60)
        before, after = add_features(frame.iloc[:2], config), add_features(frame, config)
        pd.testing.assert_series_equal(before['pe_ttm_percentile_expanding'], after['pe_ttm_percentile_expanding'].iloc[:2])
