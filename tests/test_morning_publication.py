import datetime as dt
import json
import os
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest import mock

import pandas as pd
import requests

from index_valuation import collectors
from index_valuation.collection_reliability import checkpoint, classify_error, MissingData
from scripts import update_index_valuation_daily as updater
from scripts.send_index_valuation_email import _failure_draft
from tests.test_collection_partial import rows, yahoo_response
from tests.test_index_valuation_shell_runtime import publish_report, publish_shards

DAY = '2026-10-09'


def history_response(days, adjusted=True):
    response = yahoo_response(DAY, adjusted=adjusted)
    data = response.json.return_value['chart']['result'][0]
    data['meta']['symbol'] = 'DIA'
    data['timestamp'] = [int(pd.Timestamp(d + ' 16:00', tz='America/New_York').timestamp()) for d in days]
    data['indicators']['quote'][0]['close'] = [100. + i for i in range(len(days))]
    if adjusted:
        data['indicators']['adjclose'][0]['adjclose'] = [90. + i for i in range(len(days))]
    return response


class MorningPublicationTests(unittest.TestCase):
    def test_full_window_revalidation_recovers_lag_without_stitching_or_unfinished_bar(self):
        old = history_response(['2026-10-07', '2026-10-08'])
        fresh = history_response(['2026-10-07', '2026-10-08', DAY, '2026-10-12'])
        with mock.patch.object(collectors.requests, 'get', side_effect=[old, old, fresh]) as get:
            frame = collectors._yahoo_chart('DIA', pd.Timestamp('2026-10-01'), pd.Timestamp(DAY),
                expected_date=DAY, adjusted_required=True)
        self.assertEqual(frame['trade_date'].dt.strftime('%Y-%m-%d').tolist(), ['2026-10-07', '2026-10-08', DAY])
        self.assertEqual(frame['adjusted_close'].tolist(), [90., 91., 92.])
        self.assertEqual(frame.attrs['request_mode'], 'revalidated_full_window')
        self.assertEqual(get.call_count, 3)
        first, last = get.call_args_list[0].kwargs, get.call_args_list[-1].kwargs
        self.assertEqual(first['params']['period1'], last['params']['period1'])
        self.assertGreater(last['params']['period2'], first['params']['period2'])
        self.assertEqual(last['headers']['Cache-Control'], 'no-cache')
        self.assertEqual(last['timeout'], (5, 15))

    def test_revalidation_requires_explicit_adjustment_and_exact_completed_day(self):
        for response, category in [(history_response([DAY], adjusted=False), 'provider_missing'),
                                   (history_response(['2026-10-08']), 'provider_lag')]:
            with mock.patch.object(collectors.requests, 'get', return_value=response) as get:
                with self.assertRaises(MissingData) as raised:
                    collectors._yahoo_chart('DIA', pd.Timestamp('2026-10-01'), pd.Timestamp(DAY),
                        expected_date=DAY, adjusted_required=True)
            self.assertEqual(raised.exception.category, category)
            self.assertEqual(get.call_count, 3)

    def test_network_and_schema_errors_do_not_add_cache_variant_requests(self):
        bad = history_response([DAY]); bad.json.return_value['chart']['result'][0]['meta']['symbol'] = 'SPY'
        with mock.patch.object(collectors.requests, 'get', return_value=bad) as get:
            with self.assertRaises(MissingData) as raised:
                collectors._yahoo_chart('DIA', pd.Timestamp('2026-10-01'), pd.Timestamp(DAY), expected_date=DAY)
        self.assertEqual(raised.exception.category, 'provider_schema')
        self.assertEqual(get.call_count, 2)
        with mock.patch.object(collectors.requests, 'get', side_effect=requests.ConnectionError('Failed to resolve')) as get:
            with self.assertRaises(requests.ConnectionError):
                collectors._yahoo_chart('DIA', pd.Timestamp('2026-10-01'), pd.Timestamp(DAY), expected_date=DAY)
        self.assertEqual(get.call_count, 2)

    def test_revalidated_provenance_survives_per_index_receipt(self):
        with tempfile.TemporaryDirectory() as directory:
            frame = rows(day=DAY)
            frame.attrs['provider_evidence'] = {'total_return': {'request_mode': 'revalidated_full_window'}}
            with mock.patch.dict(os.environ, {'INDEX_VALUATION_BATCH_DIR': directory, 'INDEX_VALUATION_BATCH_ID': 'test'}):
                checkpoint('US', 'US_DJI', frame=frame)
            record = json.loads((Path(directory) / 'US_DJI.json').read_text())
            self.assertEqual(record['provider_evidence'], frame.attrs['provider_evidence'])

    def _run_market(self, root, failure, succeeds_at=None):
        calls, progress = [], []
        def run(command, **kwargs):
            if 'collect' in command:
                ids = [command[i + 1] for i, item in enumerate(command) if item == '--only-index']
                calls.append(ids)
                with mock.patch.dict(os.environ, kwargs['env']):
                    for identity in ids:
                        if identity == 'US_DJI' and (succeeds_at is None or len(calls) < succeeds_at):
                            checkpoint('US', identity, error=classify_error(failure))
                        else:
                            checkpoint('US', identity, frame=rows(identity, DAY))
            else:
                publish_report(command, root, DAY)
            return subprocess.CompletedProcess(command, 0, '{}', '')
        with mock.patch.object(updater.subprocess, 'run', side_effect=run), mock.patch.object(updater.time, 'sleep') as sleep:
            result = updater._collect_market(python_bin='python', runtime=root, market='US', years=2,
                attempts=3, timeout_seconds=150, retry_delays=(5, 15),
                publication_retry_delays=(600, 1200), required_trade_date=DAY, on_progress=progress.append)
        return result, calls, progress, sleep

    def test_publication_lag_waits_then_recovers_only_missing_index(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory); (root / 'reports/index_valuation').mkdir(parents=True)
            result, calls, progress, sleep = self._run_market(root, MissingData('DIA仍滞后', 'provider_lag', True), 3)
        self.assertEqual(result['status'], 'updated')
        self.assertEqual(result['success_count'], 3)
        self.assertEqual(calls[1:], [['US_DJI'], ['US_DJI']])
        self.assertEqual([call.args[0] for call in sleep.call_args_list], [600, 1200])
        waiting = [entry for entry in progress if entry['status'] == 'waiting_provider']
        self.assertEqual([entry['success_count'] for entry in waiting], [2, 2])
        self.assertTrue(all(entry['next_retry_at'] for entry in waiting))
        self.assertEqual(progress[-1]['status'], 'collecting')

    def test_missing_or_network_failure_keeps_short_retry_policy(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory); (root / 'reports/index_valuation').mkdir(parents=True)
            result, calls, progress, sleep = self._run_market(root, requests.ReadTimeout('timeout'), 2)
        self.assertEqual(result['status'], 'updated')
        self.assertEqual(sleep.call_args.args[0], 5)
        self.assertEqual([entry['status'] for entry in progress], ['collecting', 'retrying', 'collecting'])

    def test_after_three_lag_attempts_partial_results_remain_and_no_fourth_attempt(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory); (root / 'reports/index_valuation').mkdir(parents=True)
            result, calls, _, sleep = self._run_market(root, MissingData('DIA仍滞后', 'provider_lag', True))
        self.assertEqual(len(calls), 3)
        self.assertEqual(result['status'], 'partial_updated')
        self.assertEqual(result['included_index_ids'], ['US_NDX', 'US_SP500'])
        self.assertEqual(sleep.call_count, 2)

    def test_manifest_persists_waiting_then_completion_without_evening_overwrite(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory); reports = root / 'reports/index_valuation'; reports.mkdir(parents=True)
            collect_calls = []; waited = []
            def run(command, **kwargs):
                if 'collect' in command:
                    collect_calls.append(command)
                    if len(collect_calls) == 1:
                        with mock.patch.dict(os.environ, kwargs['env']):
                            for identity in collectors.US_INDICES:
                                checkpoint('US', identity, error=classify_error(MissingData('延迟', 'provider_lag', True)))
                    else:
                        publish_shards(command, kwargs, DAY)
                elif 'update' in command:
                    publish_report(command, root, DAY)
                return subprocess.CompletedProcess(command, 0, '{}', '')
            def wait(seconds):
                status = json.loads((reports / 'latest_collection_status.json').read_text())
                self.assertEqual(status['stage'], 'waiting_provider')
                self.assertIn('预计北京时间', status['summary'])
                waited.append(seconds)
            env = {'INDEX_VALUATION_RETRY_DELAYS': '5,15', 'INDEX_VALUATION_PUBLICATION_RETRY_DELAYS': '600,1200'}
            with mock.patch.dict(os.environ, env), mock.patch.object(updater, '_expected_us_close_date', return_value=DAY), \
                 mock.patch.object(updater.subprocess, 'run', side_effect=run), mock.patch.object(updater.time, 'sleep', side_effect=wait):
                self.assertEqual(updater.main(['--slot', 'morning', '--runtime', str(root)]), 0)
            status = json.loads((reports / 'latest_collection_status.json').read_text())
            self.assertEqual(status['stage'], 'completed')
            self.assertEqual(waited, [600])
            archive = list((reports / 'collection_status').glob('*-morning.json'))
            self.assertEqual(json.loads(archive[0].read_text()), status)
            updater._write_status(reports / 'latest_collection_status.json',
                {'started_at': '2026-10-10T20:00:00+08:00', 'delivery_slot': 'evening', 'stage': 'completed'})
            self.assertEqual(json.loads(archive[0].read_text()), status)

    def test_final_alert_explains_publication_lag_without_calling_market_closed_a_failure(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory); reports = root / 'index_valuation_runtime/reports/index_valuation'; reports.mkdir(parents=True)
            (reports / 'latest_collection_status.json').write_text(json.dumps({
                'started_at': '2026-10-10T08:00:00+08:00', 'delivery_slot': 'morning', 'summary': '未取得有效新数据',
                'markets': {'US': {'index_errors': {'US_DJI': {'category': 'provider_lag', 'user_reason': '数据源更新滞后'}}},
                    'CN': {'status': 'previous_close_market_not_open', 'reason': 'A股尚未开盘，使用最近有效收盘'}}}))
            args = type('Args', (), {'log': str(root / 'logs/update.log'), 'slot': 'morning', 'calendar_date': '2026-10-10', 'exit_code': 1})()
            draft = _failure_draft(args, {'recipient': 'u@example.com', 'transport': 'smtp', 'host': 'smtp.example.com', 'sender': 'u@example.com'})
        self.assertIn('收盘数据发布延迟', draft['subject'])
        self.assertIn('已完成本时段的有界重试', draft['body'])
        self.assertIn('A股尚未开盘', draft['body'])
        self.assertNotIn('previous_close_market_not_open', draft['body'])


if __name__ == '__main__':
    unittest.main()
