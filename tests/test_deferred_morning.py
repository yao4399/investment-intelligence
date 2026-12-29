"""Publication wakeups use only temporary state and mocked providers/delivery."""
import datetime as dt
import json
import os
from pathlib import Path
import plistlib
import subprocess
import tempfile
import unittest
from unittest.mock import patch
from zoneinfo import ZoneInfo

from index_valuation.collection_reliability import checkpoint, classify_error, MissingData
from scripts import update_index_valuation_daily as updater
from scripts.send_index_valuation_email import _fresh_digest
from index_valuation.email_delivery import deliver
from tests.test_index_email import CONFIG, Transport
from tests.test_collection_partial import rows
from tests.test_index_valuation_shell_runtime import publish_report

ROOT = Path(__file__).resolve().parents[1]
DAY = '2026-10-20'


class Clock(dt.datetime):
    hour = 8

    @classmethod
    def now(cls, tz=None):
        value = cls(2026, 10, 21, cls.hour, tzinfo=ZoneInfo('Asia/Shanghai'))
        return value.astimezone(tz) if tz else value.replace(tzinfo=None)


class DeferredMorningTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.reports = self.root / 'reports/index_valuation'
        self.reports.mkdir(parents=True)
        self.collections = []
        self.signals = 0
        self.ready_at = 10
        self.crash_after_shards = False

    def worker(self, command, **kwargs):
        if 'collect' in command:
            ids = [command[i+1] for i, value in enumerate(command) if value == '--only-index']
            self.collections.append(ids)
            with patch.dict(os.environ, kwargs['env']):
                for identity in ids:
                    if identity == 'US_DJI' and Clock.hour < self.ready_at:
                        checkpoint('US', identity, error=classify_error(MissingData('等待复权数据', 'provider_lag', True)))
                    else:
                        checkpoint('US', identity, frame=rows(identity, DAY))
            if self.crash_after_shards:
                raise KeyboardInterrupt()
        elif 'update' in command:
            publish_report(command, self.root, DAY)
        elif 'signals' in command:
            self.signals += 1
        return subprocess.CompletedProcess(command, 0, '{}', '')

    def run_at(self, hour):
        Clock.hour = hour
        with patch.object(updater.dt, 'datetime', Clock), \
             patch.object(updater, '_expected_us_close_date', return_value=DAY), \
             patch.object(updater, '_expected_cn_close_date', return_value=DAY), \
             patch.object(updater.subprocess, 'run', side_effect=self.worker), \
             patch('index_valuation.mainland_brief.collect_macro', return_value={}), \
             patch.object(updater.time, 'sleep', side_effect=AssertionError('scheduled wakeups never sleep')):
            return updater.main(['--slot', 'morning', '--scheduled-morning',
                                 '--runtime', str(self.root)])

    def state(self):
        return json.loads((self.reports / 'morning_refresh_state.json').read_text())

    def test_restart_resumes_only_missing_then_later_wakeup_does_not_recalculate(self):
        self.assertEqual(self.run_at(8), 76)
        self.assertEqual(self.signals, 0)
        self.assertEqual(self.state()['us']['success_count'], 2)
        self.assertEqual(self.run_at(8), 76)
        self.assertEqual(len(self.collections), 1)
        self.assertEqual(self.run_at(10), 0)
        self.assertEqual(self.collections[1], ['US_DJI'])
        self.assertEqual(self.state()['us']['attempts'], 2)
        self.assertEqual(self.run_at(12), 0)
        self.assertEqual(len(self.collections), 2)
        self.assertEqual(self.signals, 1)
        self.assertEqual(self.state()['stage'], 'completed')

    def test_no_fourth_attempt_no_partial_report_after_noon(self):
        self.ready_at = 24
        for hour in (8, 10, 12, 13):
            self.assertEqual(self.run_at(hour), 76)
        self.assertEqual(len(self.collections), 3)
        self.assertEqual(self.signals, 0)
        self.assertEqual(self.state()['stage'], 'awaiting_evening')
        status = json.loads((self.reports / 'latest_collection_status.json').read_text())
        self.assertIn('20:00', status['summary'])
        self.assertEqual(self.collections[1:], [['US_DJI'], ['US_DJI']])

    def test_deferred_recovery_delivers_once_across_later_wakeups(self):
        transport = Transport()
        ledger = self.root / 'email_state.json'
        for hour in (8, 10, 12):
            code = self.run_at(hour)
            if code == 0:
                self.assertEqual(deliver(ledger, CONFIG, '2026-10-21', 'morning',
                                         '正式报告', '冻结后的完整报告', None, transport), 0)
            else:
                self.assertFalse(ledger.exists())
        self.assertEqual(transport.sends, 1)
        self.assertEqual(json.loads(ledger.read_text())['outbox']['2026-10-21:morning']['state'], 'sent')

    def test_crash_after_last_shards_recovers_without_fourth_network_attempt(self):
        self.ready_at = 12
        self.run_at(8)
        self.run_at(10)
        self.crash_after_shards = True
        with self.assertRaises(KeyboardInterrupt):
            self.run_at(12)
        self.assertEqual(self.state()['us']['attempts'], 3)
        self.crash_after_shards = False
        self.assertEqual(self.run_at(12), 0)
        self.assertEqual(len(self.collections), 3)
        self.assertEqual(self.signals, 1)

    def test_crash_reserves_attempt_even_without_new_checkpoint(self):
        self.ready_at = 24
        self.run_at(8)
        self.run_at(10)
        self.crash_after_shards = True
        with self.assertRaises(KeyboardInterrupt):
            self.run_at(12)
        self.crash_after_shards = False
        self.assertEqual(self.run_at(12), 76)
        self.assertEqual(len(self.collections), 3)
        self.assertEqual(self.signals, 0)
        self.assertEqual(self.state()['stage'], 'awaiting_evening')

    def test_program_error_still_returns_failure_for_alert(self):
        with patch.object(updater, '_collect_market', return_value={
                'status': 'unavailable', 'attempts': 1, 'success_count': 0, 'missing_count': 3,
                'index_errors': {'US_DJI': {'category': 'program_error'}},
        }):
            self.assertEqual(self.run_at(8), 1)
        self.assertEqual(self.state()['stage'], 'program_error')

    def test_next_day_resets_budget_and_batch(self):
        self.run_at(8)
        old = self.state()
        old['calendar_date'] = '2026-10-20'
        (self.reports / 'morning_refresh_state.json').write_text(json.dumps(old))
        self.assertEqual(self.run_at(8), 76)
        self.assertNotEqual(self.state()['us']['batch_id'], old['us']['batch_id'])
        self.assertEqual(self.state()['us']['attempts'], 1)
        self.assertEqual(len(self.collections[-1]), 3)

    def test_corrupt_completed_shard_is_not_silently_accepted(self):
        self.run_at(8)
        state = self.state()
        shard = self.reports / 'collection_batches' / state['us']['batch_id'] / 'US_SP500.csv'
        shard.write_text('corrupt')
        self.assertEqual(self.run_at(10), 0)
        self.assertEqual(set(self.collections[-1]), {'US_DJI', 'US_SP500'})

    def test_runner_suppresses_both_report_and_failure_email_on_deferral(self):
        service = self.root
        runtime = service / 'index_valuation_runtime'
        scripts = runtime / 'scripts'
        scripts.mkdir(parents=True)
        update = scripts / 'update_index_valuation_daily.sh'
        update.write_text('#!/bin/zsh\nexit 76\n')
        update.chmod(0o755)
        marker = service / 'must-not-send'
        sender = scripts / 'send_index_valuation_email.py'
        sender.write_text("from pathlib import Path\nPath(%r).touch()\n" % str(marker))
        env = dict(os.environ, WEIBO_ARCHIVE_SERVICE_DIR=str(service),
                   INDEX_VALUATION_RUNTIME_DIR=str(runtime),
                   INDEX_VALUATION_DELIVERY_SLOT_OVERRIDE='morning',
                   INDEX_VALUATION_SKIP_FAILURE_NOTIFY='0')
        result = subprocess.run(['/bin/zsh', str(ROOT / 'scripts/run_index_valuation_digest.sh')],
                                env=env, text=True, capture_output=True)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertFalse(marker.exists())
        self.assertFalse((service / '.index_valuation_digest.lock').exists())

    def test_sender_requires_three_completed_snapshots(self):
        identities = ['US_DJI', 'US_SP500', 'US_NDX']
        digest = {'delivery_scope': 'MORNING', 'included_markets': ['US'],
                  'collection_run': {'delivery_slot': 'morning', 'started_at': '2026-10-21T08:00:00+08:00',
                                     'morning_publication_policy': updater.MORNING_POLICY_VERSION},
                  'market_trade_dates': {'US': DAY},
                  'market_collection_status': {'US': {'status': 'updated', 'included_index_ids': identities}},
                  'report_snapshots': {identity: {'trade_date': DAY} for identity in identities}}
        path = self.root / 'digest.json'
        path.write_text(json.dumps(digest))
        self.assertEqual(_fresh_digest(path, 'morning', '2026-10-21'), digest)
        del digest['report_snapshots']['US_DJI']
        path.write_text(json.dumps(digest))
        with self.assertRaisesRegex(ValueError, 'all three'):
            _fresh_digest(path, 'morning', '2026-10-21')

    def test_schedule_has_bounded_recovery_windows(self):
        p = plistlib.loads((ROOT / 'org.investmentintelligence.index.valuation.digest.plist').read_bytes())
        self.assertEqual(p['StartCalendarInterval'], [{'Hour': h, 'Minute': 0} for h in (8, 10, 12, 20)])


if __name__ == '__main__':
    unittest.main()
