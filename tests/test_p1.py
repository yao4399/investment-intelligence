import datetime as dt
import json
from pathlib import Path
import tempfile
import unittest
import sys
from types import SimpleNamespace
from social_common import run_platforms, merge_monitor_status, TimelineScan
from index_valuation import email_delivery as mail
from index_valuation.email_review import review
from author_discovery.evening import _short_verification_note

from author_discovery import claim_verifier as cv
from author_discovery.storage import Store
from index_valuation.signals import _signal_transitions
from scripts.update_index_valuation_daily import _previous_close


class P1(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)

    def test_failed_same_day_not_revived(self):
        path = self.root / 'signal_state.json'
        item = dict(index_id='A', trade_date='2026-12-25', is_strong_attention=True)
        for day, value, expected in [(24, True, 'new'), (25, False, 'invalidated'),
                                     (25, False, 'invalidated'), (25, None, None),
                                     (25, True, 'new'), (25, True, 'new'),
                                     (26, None, 'suspended'), (27, True, 'continued')]:
            rows = [] if value is None else [dict(item, is_strong_attention=value)]
            result = _signal_transitions('2026-12-%d' % day, rows, self.root)
            path.write_text(json.dumps(result['state']))
            self.assertEqual(result['state']['last_decisions']['A']['trade_date'], item['trade_date'])
            if expected:
                self.assertEqual(len(result[expected]), 1)
            else:
                self.assertFalse(result['state']['active_signals'])
                self.assertFalse(result['suspended'])
        for bad in ['{', '{"active_signals":{"A":3},"last_report_date":"2026-12-25"}']:
            path.write_text(bad)
            with self.assertRaisesRegex(ValueError, '暂停覆盖'):
                _signal_transitions('2026-12-28', [], self.root)
            self.assertEqual(path.read_text(), bad)

    def test_previous_close(self):
        day = '2026-12-25'
        keys = ['CN_CSI300', 'CN_CSI500', 'CN_CSI1000', 'CN_CHINEXT']
        data = dict(metadata=dict(report_date=day, market='CN_BROAD'),
                    sectors=[dict(index_id=k, market='CN_BROAD', trade_date=day, source='CSI') for k in keys])
        data['sectors'].append(dict(index_id='CN_STAR50', market='CN_BROAD', trade_date='2026-12-24'))
        (self.root / (day + '_cn_broad.json')).write_text(json.dumps(data))
        directory = self.root / 'collection_status'
        directory.mkdir()
        entry = dict(status='partial_updated', included_index_ids=keys, trade_date=day,
                     index_errors=dict(CN_STAR50=dict(user_reason='数据源更新滞后')))
        (directory / 'batch-evening.json').write_text(json.dumps(dict(stage='completed', markets=dict(CN_BROAD=entry))))
        status = _previous_close(self.root, 'CN_BROAD', day)
        self.assertEqual(sorted(keys), status['included_index_ids'])
        self.assertEqual((status['success_count'], status['requested_count']), (4, 5))
        self.assertEqual(status['index_errors']['CN_STAR50']['user_reason'], '数据源更新滞后')
        self.assertEqual(_previous_close(self.root, 'CN_BROAD', '2026-12-28')['success_count'], 0)

    def test_frozen_weekend_and_timezone(self):
        r = cv.PriceResolver(None)
        dates = ['2026-12-18', '2026-12-21', '2026-12-24', '2026-12-28', '2026-12-29']
        r.get_series = lambda k: (dates, [1]*5, 'test')
        c = dict(author_key='x', asset_id='US_SP500', stance='bullish', post_id='1',
                 claim_id='1', published_at='2026-12-18T01:00:00+08:00')
        live = dict(c, origin_mode='live_pit_shadow', frozen_at='2026-12-24T01:00:00+08:00')
        episodes = cv.cluster_episodes([c, live], r)
        self.assertEqual([e['anchor_trade_date'] for e in episodes], [dates[0], dates[2]])
        live.update(frozen_at='2026-12-27T20:00:00+00:00')
        store = Store(self.root)
        store.freeze_claim(live)
        store.freeze_claim(dict(live, frozen_at='2026-12-30T00:00:00Z'))
        store.update_claim_settlement('1', dict(price_source='old'))
        store.update_claim_settlement('1', dict(verifier_version=cv.VERIFIER_VERSION))
        saved = store.claims_by_author('x')
        self.assertEqual(saved[0]['previous_settlements'][0]['settlement']['price_source'], 'old')
        self.assertEqual(cv.cluster_episodes(saved, r)[0]['anchor_trade_date'], dates[3])
        for _ in range(2):
            post = dict(post_id='1')
            store.save_posts('x', [post])
            if _ == 0:
                first = post['discovered_at']
        self.assertEqual(post['discovered_at'], first)

    def test_proxy_stale_missing_benchmark_and_bearish(self):
        r = cv.PriceResolver(None, Store(self.root))
        dates = ['2026-01-01', '2026-01-02']
        r.store.save_price_series('SH600519', list(zip(dates, [100, 80])), source='tencent_qfq')
        r._load_local_index = lambda key: list(zip(dates, [100, 120])) if key.startswith('CSI_') else []
        ep = dict(asset_id='SH600519', stance='bearish', benchmark_id='CN_CSI300', anchor_trade_date=dates[0])
        res = cv.settle_episode(ep, r, [1])
        self.assertTrue(res['cache_stale'] and res['reference_only'])
        self.assertEqual(res['actual_asset_id'], 'CSI_000932')
        self.assertIsNone(res['horizons']['1']['is_hit'])
        r.get_series = lambda k: (dates, [100, 80], 'test') if k == ep['asset_id'] else (dates[:1], [100], 'test')
        h = cv.settle_episode(ep, r, [1])['horizons']['1']
        self.assertEqual((h['excess_ret'], h['is_hit'], h['dir_ret']), (None, None, .2))
        r.get_series = lambda k: (dates, [100, 80 if k == ep['asset_id'] else 70], 'test')
        h = cv.settle_episode(ep, r, [1])['horizons']['1']
        self.assertEqual((h['relative_ret'], h['excess_ret'], h['avoidance_ret']), (.1, -.1, .2))

    def test_overlap_by_horizon(self):
        dates = [(dt.date(2025, 1, 1) + dt.timedelta(days=i)).isoformat() for i in range(400)]
        r = cv.PriceResolver(None)
        r.get_series = lambda k: (dates, [100+i if k.startswith('CSI_') else 100 for i in range(400)], 'test')
        episodes = []
        for idx in range(6):
            ep = dict(asset_id='CSI_000932', stance='bullish', benchmark_id='CN_CSI300',
                      episode_id=str(idx), anchor_trade_date=dates[idx*40])
            ep['settlement'] = cv.settle_episode(ep, r)
            episodes.append(ep)
        result = cv.grade_verification(episodes, {}, 6)[2]
        self.assertEqual([result['horizons'][h]['independent_count'] for h in ('20','60','120')], [6,3,2])
        self.assertEqual(result['primary_horizon_days'], 20)
        self.assertNotEqual(cv.grade_verification(episodes[:3], {}, 3)[0], 'verified_effective')

    def test_summary_primary_period(self):
        h = dict(matured_count=6, independent_count=6, comparable_count=6,
                 hit_rate=.8333, hit_interval_95=[.44, .97])
        ver = dict(guidance_grade='verified_effective', primary_horizon_days=20,
                   horizons={'20': h, '60': dict(h, hit_rate=.3333)})
        note = _short_verification_note(ver)
        for expected in ('20日', '83%', '独立6', '95%区间', '相对不可估'):
            self.assertIn(expected, note)
        self.assertNotIn('33%', note)

    def test_timeout_isolated_and_success_watermark(self):
        output = self.root / 'monitor.json'
        prev = '2026-12-25T08:00:00+08:00'
        output.write_text(json.dumps(dict(platforms=dict(weibo=dict(last_success_at=prev)))))
        fresh = self.root / 'status.json'
        codes = run_platforms({'weibo': [sys.executable, '-c', 'import time;time.sleep(20)'],
                               'xueqiu': [sys.executable, '-c',
                                          'import pathlib,sys;pathlib.Path(sys.argv[1]).write_text(sys.argv[2])',
                                          str(fresh), json.dumps(dict(run_id='n', accounts=[dict(ok=True)]))]}, 1)
        self.assertEqual(codes, dict(weibo=124, xueqiu=0))
        self.assertFalse(merge_monitor_status(output, 'n', [(k, fresh, v) for k, v in codes.items()]))
        status = json.loads(output.read_text())['platforms']
        self.assertEqual(status['weibo']['last_success_at'], prev)
        self.assertTrue(status['weibo']['timed_out'])
        self.assertTrue(status['xueqiu']['last_success_at'])

    def test_continuous_overflow_boundary_deletion_restart_reorder(self):
        prior = [SimpleNamespace(post_id='0', created_at_iso='2026-12-01T08:00:00+08:00')]
        def run(rows, interrupt=False):
            scan = TimelineScan(self.root, prior, 2)
            while True:
                ids = rows[scan.page-1:scan.page]
                if not scan.advance(ids):
                    break
                if interrupt and scan.requests == 3:
                    return {}
            status = {}
            scan.finish(status)
            return status
        run(list('abcdefghi'), True)
        self.assertTrue((self.root/'timeline_scan.json').exists())
        for n in (20, 40, 60):
            rows = [str(i) for i in range(n, 0, -1)]
            status = run(rows)
            self.assertTrue(status['gap_start'] and status['gap_end'] and status['gap_reason'])
            self.assertFalse(status['fetch_ok'])
        rows[7], rows[9] = rows[9], rows[7]
        status = run(rows)
        self.assertIn('重排', status['gap_reason'])
        for _ in range(15):
            status = run(rows)
            if '未找到原历史边界' in status.get('gap_reason', ''):
                break
        self.assertIn('未找到原历史边界', status['gap_reason'])
        self.assertGreater(status['checked_pages'], 60)
        self.assertFalse(status['fetch_ok'])
        self.assertEqual(run(rows+['0']), {})

    def test_review_archive_without_send(self):
        path = self.root / 'evening_email_state.json'
        day = '2025-01-01'
        t = day + 'T20:30:00+08:00'
        row = dict(calendar_date=day, slot='author_evening', created_at=t, attempts=1, last_attempt_at=t,
                   message_id='id', last_error='SMTPDeliveryError: private', state='retryable_failed')
        key = day + ':author_evening'
        old = '2025-01-02:author_evening'
        state = dict(schema_version=mail.SCHEMA_VERSION, outbox={key: row, old: dict(
            row, state='delivery_unknown', calendar_date='2025-01-02', last_attempt_at=t.replace(day,'2025-01-02'))})
        path.write_text(json.dumps(state))
        before = path.read_bytes()
        self.assertEqual(review(path, archive=True)['changed'], [key])
        self.assertEqual(path.read_bytes(), before)
        self.assertEqual(review(path, archive=True, apply=True)['changed'], [key])
        self.assertEqual(review(path, archive=True, apply=True)['changed'], [])
        evidence = dict(batch=old, message_id='id', sent_at=t.replace(day,'2025-01-02'),
                        sent_record_id='server', body_and_addresses_match=False)
        with self.assertRaises(ValueError):
            review(path, evidence=evidence, apply=True)
        evidence['body_and_addresses_match'] = True
        self.assertEqual(review(path, evidence=evidence, apply=True)['changed'], [old])
        self.assertEqual(review(path, evidence=evidence, apply=True)['changed'], [])
        self.assertNotIn('private', path.with_suffix('.health.json').read_text())

    def test_etf_proxy_and_missing_time_do_not_pass(self):
        r = cv.PriceResolver(None)
        r.proxies['US_NDX'] = 'QQQ'
        dates = ['2026-01-01', '2026-01-02']
        r.get_series = lambda k: (dates, [100, 120], 'local_index:' + k)
        ep = dict(asset_id='US_NDX', stance='bullish', benchmark_id='US_SP500', anchor_trade_date=dates[0])
        result = cv.settle_episode(ep, r, [1])
        self.assertEqual(result['actual_asset_id'], 'QQQ')
        self.assertFalse(result['horizons']['1']['comparable'])
        post = SimpleNamespace(post_id='0', created_at_iso=None)
        scan = TimelineScan(self.root, [post], 1)
        self.assertTrue(scan.advance(['2']))
        self.assertFalse(scan.include(post))
        self.assertFalse(scan.advance(['0']))
        status = {}
        scan.finish(status)
        self.assertFalse(status['fetch_ok'])
        self.assertIn('时间无法核验', status['gap_reason'])
