from __future__ import annotations

from datetime import date, datetime, timedelta, timezone
import json
from pathlib import Path
import sqlite3
import tempfile
import unittest

from author_discovery import RUBRIC_VERSION
from author_discovery.assessment import Evaluator, validate
from author_discovery.claim_verifier import (
    PriceResolver,
    cluster_episodes,
    extract_claims_rule_based,
    settle_episode,
    settle_maturing_ledger,
    verify_author_claims,
)
from author_discovery.evening import CST, build, eligible, render as render_evening
from author_discovery.policy import is_seed_invest_pure, subject_reason
from author_discovery.report import group, render
from author_discovery.service import assess, candidates, purge_legacy_noise, scan, sync_seeds
from author_discovery.sources import identity
from author_discovery.storage import Store
from tests.test_author_discovery import FakeClient, posts, response


def _build_mock_index_db(db_path: Path, series_map: dict):
    """Create a minimal read-only-compatible index_valuation.sqlite with daily_metric_revision."""
    db_path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(db_path))
    try:
        conn.execute(
            '''CREATE TABLE daily_metric_revision(
                index_id TEXT NOT NULL,
                trade_date TEXT NOT NULL,
                revision_no INTEGER NOT NULL,
                close REAL,
                total_return_close REAL
            )'''
        )
        rows = []
        for idx_id, pairs in series_map.items():
            for dt, px in pairs:
                rows.append((idx_id, dt, 1, px, px))
        conn.executemany('INSERT INTO daily_metric_revision VALUES(?,?,?,?,?)', rows)
        conn.commit()
    finally:
        conn.close()


def _trading_dates(start: date, count: int):
    out = []
    cur = start
    while len(out) < count:
        if cur.weekday() < 5:
            out.append(cur.isoformat())
        cur += timedelta(days=1)
    return out


class ClaimVerifierAndPhaseCDTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.service = self.root / 'service'
        self.service.mkdir()
        (self.service / 'weibo_accounts.json').write_text(
            json.dumps([dict(uid='1', screen_name='种子1')])
        )
        (self.service / 'xueqiu_accounts.json').write_text('[]')
        (self.service / 'deepseek_config.json').write_text(json.dumps(dict(enabled=True, model='deepseek-flash')))
        self.store = Store(self.root / 'discovery')
        self.index_db = self.service / 'index_valuation_runtime/data/index_valuation/index_valuation.sqlite'
        self.a = identity('weibo', '9001', '基本面研究员')

    # --- Phase B+: Entertainment, short-post bypass, staging buffer, legacy noise purge, seed purity ---

    def test_short_post_entertainment_and_verified_reason_blocked(self):
        # 1. verified_reason immediately blocks at posts=0
        actor = dict(identity('weibo', '7001', '某明星'), description='', verified_reason='演员 代表作《某剧》')
        self.assertIsNotNone(subject_reason(actor, []))

        # 2. 20 short non-invest posts (long_orig < 5) must NOT bypass domain gate
        singer = dict(identity('weibo', '7002', '小李日常'), description='', fetch_status='ok')
        short_posts = [
            dict(
                author_key=singer['key'],
                post_id=str(i),
                created_at=(datetime.now(timezone.utc) - timedelta(days=i)).isoformat(),
                text='今天演唱会现场太燃了，感谢大家的支持，明天见！',
                is_repost=False,
                truncated=False,
            )
            for i in range(20)
        ]
        self.assertIn('几乎无投研内容', subject_reason(singer, short_posts) or '')

    def test_staging_unfetched_hidden_from_main_cards_and_legacy_follower_purged(self):
        # Unfetched candidate with no bio invest clues -> staging_unfetched
        st = identity('weibo', '8001', '神秘账号')
        self.store.author(st)
        self.store.put('edge', 'e1', dict(id='e1', candidate=st['key'], kind='following', seed='weibo:1', observed_at=datetime.now(timezone.utc).isoformat()))

        # Legacy follower-only candidate -> purged by purge_legacy_noise
        fl = identity('weibo', '8002', '路人粉丝号')
        self.store.author(fl)
        self.store.put('edge', 'e2', dict(id='e2', candidate=fl['key'], kind='follower', seed='weibo:1', observed_at=datetime.now(timezone.utc).isoformat()))

        # Unfetched candidate WITH bio invest clues -> visible
        inv = dict(identity('weibo', '8003', '价值研究'), description='专注ROE、自由现金流与沪深300估值')
        self.store.author(inv)
        self.store.put('edge', 'e3', dict(id='e3', candidate=inv['key'], kind='following', seed='weibo:1', observed_at=datetime.now(timezone.utc).isoformat()))

        purged = purge_legacy_noise(self.store)
        self.assertEqual(purged, 1)
        self.assertEqual(self.store.get('author', fl['key'])['pool_state'], 'rejected_auto')

        html = render(self.store)
        self.assertIn('后台待拉文初筛池', html)
        self.assertIn('价值研究', html)
        # Staging account should NOT be rendered as an <article class="card">
        self.assertNotIn('<h2><a href="https://weibo.com/u/8001">神秘账号</a>', html)

    def test_low_purity_seed_excluded_from_expansion(self):
        seed_a = identity('weibo', '1', '种子1')
        self.store.author(dict(seed_a, seed=True, monitored=True))
        non_invest_posts = [
            dict(
                author_key=seed_a['key'],
                post_id=str(i),
                created_at=(datetime.now(timezone.utc) - timedelta(days=i)).isoformat(),
                text='今天玩手游抽卡运气真不错，顺便看了部新番动漫。',
                is_repost=False,
                truncated=False,
            )
            for i in range(20)
        ]
        self.store.save_posts(seed_a['key'], non_invest_posts)
        self.assertFalse(is_seed_invest_pure(non_invest_posts))
        active_seeds = sync_seeds(self.store, self.service)
        self.assertEqual(active_seeds, [])
        self.assertIn('投研词密度低于10%', self.store.get('author', seed_a['key']).get('seed_purity_warning', ''))

    # --- Phase C: Ex-ante filtering, 30d clustering, right-censoring, MAE, grading ---

    def test_extract_filters_hindsight_and_hedging_and_clusters_30d(self):
        dates = _trading_dates(date(2025, 1, 2), 260)
        _build_mock_index_db(
            self.index_db,
            {
                'CN_CSI300': [(d, 100.0 * (1.0005 ** i)) for i, d in enumerate(dates)],
                'CSI_000932': [(d, 100.0 * (1.0015 ** i)) for i, d in enumerate(dates)],
            },
        )
        resolver = PriceResolver(self.index_db, discovery_store=self.store, allow_network=False)

        raw_posts = [
            # Hindsight -> discarded
            dict(
                author_key=self.a['key'], post_id='h1', created_at='2025-02-01T10:00:00+00:00', url='https://weibo.com/9001/h1',
                text='正如我去年所说，主要消费和白酒果然见底反弹了，早说过估值便宜具备配置价值。' * 3,
                is_repost=False, truncated=False,
            ),
            # Both-sides hedging -> discarded
            dict(
                author_key=self.a['key'], post_id='hd1', created_at='2025-02-05T10:00:00+00:00', url='https://weibo.com/9001/hd1',
                text='主要消费长期看好但短期不排除回调，涨跌难料，大家结合自身仓位观察。' * 3,
                is_repost=False, truncated=False,
            ),
            # Ex-ante bullish on 主要消费 on Feb 10 & Feb 20 (within 30 trading days -> 1 episode!)
            dict(
                author_key=self.a['key'], post_id='c1', created_at='2025-02-10T10:00:00+00:00', url='https://weibo.com/9001/c1',
                text='当前主要消费板块估值处于历史低位，自由现金流稳健，明确看多并逢低布局。' * 3,
                is_repost=False, truncated=False,
            ),
            dict(
                author_key=self.a['key'], post_id='c2', created_at='2025-02-20T10:00:00+00:00', url='https://weibo.com/9001/c2',
                text='继续重申主要消费明显低估，股息率与安全边际高，坚持加仓看多。' * 3,
                is_repost=False, truncated=False,
            ),
            # Ex-ante bullish on 主要消费 on May 15 (> 30 trading days later -> 2nd independent episode!)
            dict(
                author_key=self.a['key'], post_id='c3', created_at='2025-05-15T10:00:00+00:00', url='https://weibo.com/9001/c3',
                text='二季度财报验证主要消费盈利韧性，估值便宜且赔率极佳，继续看多买入。' * 3,
                is_repost=False, truncated=False,
            ),
        ]
        claims, stats = extract_claims_rule_based(self.a, raw_posts)
        self.assertGreaterEqual(stats['discarded_hindsight'], 1)
        self.assertGreaterEqual(stats['discarded_hedged'], 1)
        self.assertEqual(len(claims), 3)

        episodes = cluster_episodes(claims, resolver, cluster_trading_days=30)
        self.assertEqual(len(episodes), 2)
        self.assertEqual(episodes[0]['supporting_posts'], 2)
        self.assertGreater(episodes[0]['anchor_trade_date'], '2025-02-10')

    def test_mae_drawdown_penalty_and_right_censoring(self):
        dates = _trading_dates(date(2025, 1, 2), 100)
        # Price starts at 100, crashes to 70 (-30% MAE!) on day 20, then rebounds to 105 on day 61
        prices = []
        for i in range(100):
            if i <= 20:
                px = 100.0 - 1.5 * i
            elif i <= 65:
                px = 70.0 + (35.0 * (i - 20) / 45.0)
            else:
                px = 105.0
            prices.append((dates[i], px))
        _build_mock_index_db(
            self.index_db,
            {
                'CN_CSI300': [(d, 100.0) for d in dates],
                'CSI_000935': prices,
            },
        )
        resolver = PriceResolver(self.index_db, discovery_store=self.store, allow_network=False)

        # Episode at day 1 -> 60d matured with MAE = -30% -> NOT a hit despite +5% final return; 120d is maturing (right-censored)
        ep = dict(
            asset_id='CSI_000935',
            benchmark_id='CN_CSI300',
            stance='bullish',
            anchor_trade_date=dates[0],
        )
        res = settle_episode(ep, resolver, horizons=(20, 60, 120))
        h60 = res['horizons']['60']
        self.assertEqual(h60['status'], 'matured')
        self.assertLessEqual(h60['mae'], -0.25)
        self.assertFalse(h60['is_hit'])
        self.assertEqual(res['horizons']['120']['status'], 'maturing')

    def test_verified_effective_vs_contrarian_auto_rejection_and_live_pit_shadow(self):
        # Build 320 trading days ending near today so claims over the past 14 months mature cleanly.
        start_dt = date.today() - timedelta(days=460)
        dates = _trading_dates(start_dt, 320)
        # Benchmark flat at 100; CSI_000932 rises steadily; CSI_000935 falls steadily
        _build_mock_index_db(
            self.index_db,
            {
                'CN_CSI300': [(d, 100.0) for d in dates],
                'CSI_000932': [(d, 100.0 * (1.002 ** i)) for i, d in enumerate(dates)],
                'CSI_000935': [(d, 100.0 * (0.997 ** i)) for i, d in enumerate(dates)],
            },
        )

        # 1. Strong researcher: 6 independent bullish claims on CSI_000932 spaced > 35 trading days apart + 1 recent claim (2d ago)
        good_author = identity('weibo', '9101', '实证研究员')
        good_posts = []
        for idx, day_idx in enumerate([10, 50, 90, 130, 170, 210]):
            good_posts.append(
                dict(
                    author_key=good_author['key'],
                    post_id=f'g{idx}',
                    created_at=dates[day_idx] + 'T09:00:00+00:00',
                    url=f'https://weibo.com/9101/g{idx}',
                    text=f'第{idx}次深度复盘：主要消费板块自由现金流充沛，估值处于历史低位，安全边际高，明确看多并逢低布局。' * 3,
                    is_repost=False,
                    truncated=False,
                )
            )
        # Recent post (1 day ago) -> frozen into immutable live_pit_shadow ledger!
        recent_ts = (datetime.now(timezone.utc) - timedelta(days=1)).isoformat()
        good_posts.append(
            dict(
                author_key=good_author['key'],
                post_id='g_recent',
                created_at=recent_ts,
                url='https://weibo.com/9101/g_recent',
                text='最新跟踪：主要消费股息率与ROE优势明显，估值便宜，继续看多配置价值凸显。' * 3,
                is_repost=False,
                truncated=False,
            )
        )
        self.store.author(good_author)
        self.store.save_posts(good_author['key'], good_posts)

        ver = verify_author_claims(self.store, self.service, good_author, good_posts, allow_network=False, index_db_path=self.index_db)
        self.assertEqual(ver['guidance_grade'], 'verified_effective')
        self.assertGreaterEqual(ver['horizons']['60']['matured_count'], 5)
        self.assertGreaterEqual(ver['horizons']['60']['hit_rate'], 0.80)
        self.assertGreaterEqual(ver['pit_shadow_episodes'], 1)
        self.assertTrue(ver['representative_cases'])

        # Anti-deletion survivorship check: delete g_recent from posts, frozen ledger claim still exists!
        remaining_posts = [p for p in good_posts if p['post_id'] != 'g_recent']
        pit_claims = self.store.claims_by_author(good_author['key'], origin_mode='live_pit_shadow')
        self.assertEqual(len(pit_claims), 1)
        settle_maturing_ledger(self.store, self.service, allow_network=False, index_db_path=self.index_db)
        ver_after_delete = verify_author_claims(
            self.store, self.service, good_author, remaining_posts, allow_network=False, index_db_path=self.index_db
        )
        self.assertGreaterEqual(ver_after_delete['pit_shadow_episodes'], 1)

        # Verify Tier 1 ranking & rendering in evening digest
        prof = validate(response(good_posts), good_posts, good_author['key'], 'profile')
        prof.update(status='validated', model='deepseek-flash', rubric_version=RUBRIC_VERSION)
        good_author.update(profile=prof, verification=ver)
        self.store.author(good_author)
        self.assertTrue(eligible(good_author, 'deepseek-flash'))
        rep = build(self.store, 'deepseek-flash', datetime.now(CST), [good_author['key']])
        self.assertEqual(rep['count'], 1)
        mail = render_evening(rep)
        self.assertIn('第一梯队·实证有效观察', mail['body'])
        self.assertIn('已结算案例', mail['body'])

        # 2. Contrarian researcher: 5 bullish claims on falling CSI_000935 -> verified_weak_or_contrarian -> auto-rejected!
        bad_author = identity('weibo', '9102', '反指大V')
        bad_posts = []
        for idx, day_idx in enumerate([10, 50, 90, 130, 170]):
            bad_posts.append(
                dict(
                    author_key=bad_author['key'],
                    post_id=f'b{idx}',
                    created_at=dates[day_idx] + 'T09:00:00+00:00',
                    url=f'https://weibo.com/9102/b{idx}',
                    text=f'第{idx}次判断：信息技术半导体板块估值便宜，底部区域赔率极佳，重仓看多买入！' * 3,
                    is_repost=False,
                    truncated=False,
                )
            )
        self.store.author(bad_author)
        self.store.save_posts(bad_author['key'], bad_posts)
        bad_ver = verify_author_claims(self.store, self.service, bad_author, bad_posts, allow_network=False, index_db_path=self.index_db)
        self.assertEqual(bad_ver['guidance_grade'], 'verified_weak_or_contrarian')

        bad_author.update(profile=prof, verification=bad_ver)
        self.assertFalse(eligible(bad_author, 'deepseek-flash'))

    # --- Phase D: Controlled 2-hop expansion & Xueqiu symbol-topic recall ---

    def test_controlled_two_hop_and_symbol_topic_recall(self):
        # Seed a verified pivot author
        pivot = dict(identity('weibo', '5001', '已验证投研'), pool_state='verified_watch', description='估值与财报研究')
        self.store.author(pivot)

        class PhaseDClient(FakeClient):
            def relations(self, a, direction, page, cursor):
                if a['key'] == pivot['key']:
                    return dict(
                        users=[
                            # Non-invest account with no co-follow -> MUST be rejected by 2-hop gate
                            dict(identity('weibo', '6001', '路人日常'), description='今天天气真好'),
                            # Account with hard invest bio clues -> admitted via 2-hop
                            dict(identity('weibo', '6002', '宏观研究员'), description='长期跟踪美债利率、社融与沪深300估值'),
                        ],
                        next_cursor=0, ended=True, filtered=False, declared_total=2, sort_order='default', coverage='ok',
                    )
                return dict(users=[], next_cursor=0, ended=True, filtered=False, declared_total=0, sort_order='default', coverage='ok')

            def symbol_topic_authors(self, symbols=(), count=15):
                return [
                    (
                        dict(identity('xueqiu', '7001', '雪球深研'), description='价值投资'),
                        'SH000300',
                        'https://xueqiu.com/7001/999',
                        '深度拆解沪深300成分股财报：ROE、自由现金流、毛利率与分红股息率显示当前估值处于历史低位。' * 10,
                    ),
                    (
                        dict(identity('xueqiu', '7002', '水帖号'), description='随便看看'),
                        'SH000300',
                        'https://xueqiu.com/7002/998',
                        '今天涨得真不错，开心！' * 30,
                    ),
                ]

        scan(self.store, self.service, PhaseDClient(), pages=1, timeline_limit=0, enable_two_hop=True, enable_symbol_recall=True)
        cand_keys = {c['key'] for c in candidates(self.store)}
        self.assertNotIn('weibo:6001', cand_keys)
        self.assertIn('weibo:6002', cand_keys)
        self.assertIn('xueqiu:7001', cand_keys)
        self.assertNotIn('xueqiu:7002', cand_keys)

    # --- Phase E: X (Twitter) platform integration, bilingual claims & fast 90-day history backfill ---

    def test_x_platform_identity_bilingual_claims_and_fast_backfill(self):
        from author_discovery.sources import parse_author, Client
        from author_discovery.policy import invest_term_matches
        from author_discovery.service import fetch_candidate_with_backfill
        from unittest.mock import patch

        x_author = parse_author('https://x.com/LynAldenContact')
        self.assertEqual(x_author['key'], 'x:lynaldencontact')
        self.assertEqual(parse_author('x:AswathDamodaran')['key'], 'x:aswathdamodaran')
        with self.assertRaises(ValueError):
            parse_author('https://x.com/explore')

        # Bilingual hard investment terms & English claim extraction on S&P 500
        en_text = 'S&P 500 valuation and free cash flow yield show US equities remain undervalued with attractive valuation and strong earnings.'
        self.assertTrue(len(invest_term_matches(en_text)) >= 3)
        en_posts = [
            dict(
                author_key=x_author['key'],
                post_id='tw1',
                created_at='2025-04-10T14:00:00+00:00',
                url='https://x.com/LynAldenContact/status/tw1',
                text=en_text,
                is_repost=False,
                truncated=False,
            )
        ]
        claims, _ = extract_claims_rule_based(x_author, en_posts)
        self.assertEqual(len(claims), 1)
        self.assertEqual(claims[0]['asset_id'], 'US_SP500')
        self.assertEqual(claims[0]['stance'], 'bullish')

        # Fast 90-day multi-page history backfill in a single run
        wb_cand = dict(identity('weibo', '9500', '深度价值'), description='专注ROE与自由现金流估值')
        self.store.author(wb_cand)

        class BackfillClient(FakeClient):
            def timeline(self, a, page):
                base_day = (page - 1) * 40
                return [
                    dict(
                        author_key=a['key'],
                        post_id=f'p_{page}_{i}',
                        created_at=(datetime.now(timezone.utc) - timedelta(days=base_day + i * 15)).isoformat(),
                        url=f'{a["url"]}/p_{page}_{i}',
                        text='深度复盘沪深300与主要消费财报：自由现金流、ROE与股息率显示当前估值处于历史低位。' * 3,
                        is_repost=False,
                        truncated=False,
                    )
                    for i in range(3)
                ]

        bc = BackfillClient()
        ok, reason = fetch_candidate_with_backfill(self.store, bc, wb_cand, max_extra_pages=4)
        self.assertTrue(ok)
        self.assertIsNone(reason)
        fetched_posts = self.store.posts(wb_cand['key'])
        self.assertGreaterEqual(len(fetched_posts), 9)

    def test_permanent_sent_author_history_blocks_duplicates_even_if_outbox_cleared(self):
        from author_discovery.policy import sent_authors, reject
        a = identity('xueqiu', '99999', '已推送博主')
        self.store.record_sent_authors([dict(author=a)], batch_id='2026-11-23:author_evening')
        # Even without evening_email_state.json, permanent SQLite history blocks this author forever.
        keys, names = sent_authors(self.store)
        self.assertIn(a['key'], keys)
        self.assertEqual(reject(a, [], sent=(keys, names)), '已推荐过该博主')

    def test_recall_supply_flywheel_sent_pivots_pagination_and_cofollow_promotion(self):
        from author_discovery.service import active_pool_count, eligible_two_hop_pivots

        # 1. Sent validated author becomes a dynamic 2-hop pivot while remaining excluded from candidates()
        sent_pivot = dict(
            identity('xueqiu', '88001', '已推荐深研'),
            profile=dict(status='validated', gate_passed=True),
        )
        self.store.author(sent_pivot)
        self.store.record_sent_authors([dict(author=sent_pivot)], batch_id='2026-11-23:author_evening')
        pivots = eligible_two_hop_pivots(self.store)
        self.assertIn(sent_pivot['key'], [p['key'] for p in pivots])
        self.assertNotIn(sent_pivot['key'], [c['key'] for c in candidates(self.store)])

        # 2. Staging candidate with empty bio promotes to new_unfetched once co-followed by >= 2 sources!
        quiet_gem = dict(identity('weibo', '77001', '低调高手'), description='')
        self.store.author(quiet_gem)
        self.store.put(
            'edge',
            'cf1',
            dict(id='cf1', seed='weibo:1', candidate=quiet_gem['key'], kind='following', observed_at=datetime.now(timezone.utc).isoformat()),
        )
        c1 = next(c for c in candidates(self.store) if c['key'] == quiet_gem['key'])
        self.assertEqual(c1['pool_state'], 'staging_unfetched')

        # Add 2nd co-follow edge from sent_pivot -> promotes quiet_gem to new_unfetched!
        self.store.put(
            'edge',
            'cf2',
            dict(id='cf2', seed=sent_pivot['key'], candidate=quiet_gem['key'], kind='two_hop', observed_at=datetime.now(timezone.utc).isoformat()),
        )
        c2 = next(c for c in candidates(self.store) if c['key'] == quiet_gem['key'])
        self.assertEqual(c2['pool_state'], 'new_unfetched')
        self.assertEqual(c2['co_follow_count'], 2)

        # 3. Persisted 2-hop pagination advances from page 1 to page 2 across scan() calls
        seen_pivot_pages = []

        class FlywheelClient(FakeClient):
            def relations(self, a, direction, page, cursor):
                if a['key'] == sent_pivot['key']:
                    seen_pivot_pages.append(page)
                    return dict(
                        users=[dict(identity('xueqiu', str(89000 + page), f'新同行{page}'), description='专注ROIC与自由现金流')],
                        next_cursor=page + 1,
                        ended=(page >= 2),
                        filtered=False,
                        declared_total=50,
                        sort_order='default',
                        coverage='ok',
                    )
                return dict(users=[], next_cursor=0, ended=True, filtered=False, declared_total=0, sort_order='default', coverage='ok')

        fc = FlywheelClient()
        scan(self.store, self.service, fc, pages=1, timeline_limit=0, enable_two_hop=True, enable_symbol_recall=False)
        scan(self.store, self.service, fc, pages=1, timeline_limit=0, enable_two_hop=True, enable_symbol_recall=False)
        self.assertEqual(seen_pivot_pages, [1, 2])
        cand_keys = {c['key'] for c in candidates(self.store)}
        self.assertIn('xueqiu:89001', cand_keys)
        self.assertIn('xueqiu:89002', cand_keys)


if __name__ == '__main__':
    unittest.main()
