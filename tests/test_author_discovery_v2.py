from __future__ import annotations

from datetime import datetime, timedelta, timezone
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from author_discovery import RUBRIC_VERSION
from author_discovery.assessment import DIMENSIONS, Evaluator, validate
from author_discovery.evening import CST, eligible, select_evening_queue
from author_discovery.policy import invest_density, invest_term_matches, subject_reason
from author_discovery.report import render
from author_discovery.service import (
    active_pool_count,
    assess,
    candidates,
    feedback,
    mark_rejected,
    scan,
)
from author_discovery.sources import Client, SourceError, archive_repost_authors, identity
from author_discovery.storage import Store
from tests.test_author_discovery import FakeClient, posts, response


class AuthorDiscoveryV2Tests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.service = self.root / 'service'
        self.service.mkdir()
        (self.service / 'weibo_accounts.json').write_text(
            json.dumps([dict(uid='1', screen_name='种子1'), dict(uid='2', screen_name='种子2')])
        )
        (self.service / 'xueqiu_accounts.json').write_text('[]')
        (self.service / 'deepseek_config.json').write_text(json.dumps(dict(enabled=True, model='deepseek-flash')))
        self.store = Store(self.root / 'discovery')
        self.a = identity('weibo', '99', '投研观察者')

    # --- Phase A: Recall deadlock, Xueqiu fix, repost extraction, queue rotation ---

    def test_default_scan_skips_noisy_followers(self):
        client = FakeClient()
        scan(self.store, self.service, client, pages=2, timeline_limit=0)
        directions = {d for _, d, _ in client.pages}
        self.assertEqual(directions, {'following'})

    def test_rejected_auto_frees_active_pool_quota_and_unblocks_cursor(self):
        # Pre-fill 2 rejected_auto authors in cooldown; active pool cap is 2.
        for uid in ('501', '502'):
            a = identity('weibo', uid, '旧噪音' + uid)
            self.store.author(a)
            mark_rejected(self.store, a['key'], '非投资研究主业')
        self.assertEqual(active_pool_count(self.store), 0)

        client = FakeClient()
        scan(self.store, self.service, client, max_candidates=2, pages=1, timeline_limit=0)
        # Both seeds should admit 1 new candidate each despite 2 rejected_auto authors in DB.
        self.assertEqual(active_pool_count(self.store), 2)
        self.assertEqual(self.store.get('scan', 'weibo:1:following')['next_page'], 2)

        # Manual reset restores an auto-rejected author.
        feedback(self.store, 'weibo:501', 'reset')
        self.assertTrue(any(c['key'] == 'weibo:501' for c in candidates(self.store)))

    def test_archive_repost_authors_extracts_without_mutating_archive(self):
        folder = self.service / 'accounts/种子1_1'
        folder.mkdir(parents=True)
        line = json.dumps(
            dict(
                post_id='p1',
                user_id='1',
                text='转发微博',
                created_at_iso=datetime.now(timezone.utc).isoformat(),
                retweeted_status=dict(
                    id='rt1',
                    user=dict(id='8888', screen_name='价值研究员', description='专注ROE与自由现金流分析'),
                ),
            )
        )
        path = folder / '种子1_微博历史博文.jsonl'
        path.write_text(line + '\n')
        before = path.read_bytes()
        extracted = archive_repost_authors(self.service, identity('weibo', '1', '种子1'))
        self.assertEqual(path.read_bytes(), before)
        self.assertEqual(len(extracted), 1)
        self.assertEqual(extracted[0][0]['key'], 'weibo:8888')

        scan(self.store, self.service, FakeClient(), pages=0, timeline_limit=0)
        self.assertTrue(any(c['key'] == 'weibo:8888' for c in candidates(self.store)))

    def test_xueqiu_relations_uses_friends_and_falls_back_to_groups_members(self):
        client = Client(self.service)
        calls = []

        def fake_get(platform, path, params, uid):
            calls.append((path, params))
            if path == '/friendships/friends.json':
                raise SourceError('平台HTTP 400 (/friendships/friends.json)')
            return dict(users=[dict(id=777, screen_name='雪球研究员', description='估值分析')], maxPage=1)

        with patch.object(client, 'get', side_effect=fake_get):
            res = client.relations(identity('xueqiu', '12345'), 'following', page=1)
        self.assertEqual(calls[0][0], '/friendships/friends.json')
        self.assertEqual(calls[1][0], '/friendships/groups/members.json')
        self.assertEqual(calls[1][1]['uid'], '12345')
        self.assertEqual(len(res['users']), 1)
        self.assertEqual(res['users'][0]['key'], 'xueqiu:777')

    def test_evening_queue_rotates_new_and_oldest_fetched(self):
        now_dt = datetime.now(CST)
        # 12 never-fetched new candidates + 12 previously fetched candidates
        for i in range(12):
            a = identity('weibo', str(2000 + i), '新候选' + str(i))
            self.store.author(a)
        for i in range(12):
            a = identity('weibo', str(3000 + i), '老候选' + str(i))
            a['last_fetch_at'] = (now_dt - timedelta(days=20 - i)).isoformat()
            self.store.author(a)
        # 1 recently assessed & fetched candidate should be skipped
        recent = identity('weibo', '4000', '刚评估过')
        recent['last_fetch_at'] = (now_dt - timedelta(hours=2)).isoformat()
        recent['last_assessed_at'] = (now_dt - timedelta(days=1)).isoformat()
        self.store.author(recent)

        queue = select_evening_queue(self.store, (set(), set()), (set(), set()), limit=10, cutoff=now_dt)
        self.assertEqual(len(queue), 10)
        new_selected = [a for a in queue if not a.get('last_fetch_at')]
        old_selected = [a for a in queue if a.get('last_fetch_at')]
        self.assertEqual(len(new_selected), 6)
        self.assertEqual(len(old_selected), 4)
        self.assertNotIn('weibo:4000', [a['key'] for a in queue])
        # Oldest fetched (3000, 20 days ago) must come before newer fetched (3011)
        self.assertEqual(old_selected[0]['key'], 'weibo:3000')

    # --- Phase B: Strict domain admission & anti-fluff rubric v2 ---

    def test_expanded_non_invest_identities_and_promo_posts_blocked(self):
        for name, desc in [
            ('娱乐圈吃瓜日常', '每日明星八卦热搜'),
            ('科技数码博主', '最新手机评测与装机指南'),
            ('情感咨询师', '婚姻情感与恋爱技巧'),
            ('涨停战法教学', '私信领牛股，稳赚不赔'),
        ]:
            self.assertIsNotNone(subject_reason(dict(self.a, name=name, description=desc), []))

        promo_posts = [
            dict(
                author_key=self.a['key'],
                post_id=str(i),
                created_at=(datetime.now(timezone.utc) - timedelta(days=i)).isoformat(),
                text='今天大盘震荡，想抓妖股的私信领牛股，免费诊股进粉丝福利群，涨停战法稳赚不赔！' * 4,
                is_repost=False,
                truncated=False,
            )
            for i in range(4)
        ]
        self.assertIn('引流', subject_reason(self.a, promo_posts) or '')

    def test_hard_invest_density_blocks_vague_essays_and_avoids_ascii_false_positives(self):
        # ASCII word boundary: "people" / "step" / "open" must NOT match "PE"
        self.assertEqual(invest_term_matches('Many people step into open discussions about logic.'), [])
        self.assertIn('PE', invest_term_matches('当前沪深300的PE处于历史低位，ROE稳定。'))

        # Vague essays using old generic terms ("逻辑/制度/风险/商业") without real finance terms
        vague_posts = [
            dict(
                author_key=self.a['key'],
                post_id=str(i),
                created_at=(datetime.now(timezone.utc) - timedelta(days=i * 5)).isoformat(),
                text=('这篇文章探讨社会制度演变与商业世界的底层逻辑，提醒大家注意人生选择中的各种风险与机会。' * 4),
                is_repost=False,
                truncated=False,
            )
            for i in range(6)
        ]
        self.assertEqual(invest_density(vague_posts)['ratio'], 0.0)
        self.assertIn('非投资研究主业', subject_reason(self.a, vague_posts) or '')

        # Genuine research posts pass
        good_posts = posts(self.a, n=6)
        self.assertGreaterEqual(invest_density(good_posts)['ratio'], 0.50)
        self.assertIsNone(subject_reason(self.a, good_posts))

    def test_evaluator_pre_rejects_off_topic_with_zero_llm_calls(self):
        called = []

        def fake_call(*args, **kwargs):
            called.append(True)
            return {}

        e = Evaluator(self.store, dict(enabled=True, model='deepseek-flash'), caller=fake_call)
        off_topic = dict(self.a, name='数码博主小王', description='专注手机评测')
        res = e.run(off_topic, posts(self.a))
        self.assertEqual(res['status'], 'rejected')
        self.assertFalse(res['gate_passed'])
        self.assertEqual(len(called), 0)

    def test_rubric_v2_blocks_fluff_hedging_and_non_invest_domain(self):
        ps = posts(self.a)
        # 1. Non-investment primary_domain -> gate_passed=False, confidence='low'
        raw_non_invest = response(ps)
        raw_non_invest['primary_domain'] = 'other_non_invest'
        raw_non_invest['domain_rejection_reason'] = '时政杂谈'
        r1 = validate(raw_non_invest, ps, self.a['key'], 'profile')
        self.assertFalse(r1['gate_passed'])
        self.assertEqual(r1['confidence'], 'low')
        self.assertIn('时政杂谈', r1['gate_rejection_reason'])

        # 2. Low invest_content_ratio -> gate_passed=False
        raw_low_ratio = response(ps)
        raw_low_ratio['invest_content_ratio'] = 0.35
        r2 = validate(raw_low_ratio, ps, self.a['key'], 'profile')
        self.assertFalse(r2['gate_passed'])

        # 3. Multiple red flags + weak data grounding -> gate_passed=False
        raw_fluff = response(ps)
        raw_fluff['rhetoric_red_flags'] = ['both_sides_hedging', 'macro_handwaving']
        raw_fluff['dimensions']['data_grounding']['level'] = 'insufficient'
        r3 = validate(raw_fluff, ps, self.a['key'], 'profile')
        self.assertFalse(r3['gate_passed'])
        self.assertEqual(r3['confidence'], 'low')

        # 4. Insufficient falsifiability + 1 red flag -> gate_passed=False
        raw_unfals = response(ps)
        raw_unfals['rhetoric_red_flags'] = ['both_sides_hedging']
        raw_unfals['dimensions']['falsifiability']['level'] = 'insufficient'
        r4 = validate(raw_unfals, ps, self.a['key'], 'profile')
        self.assertFalse(r4['gate_passed'])

        # 5. Mediocre news recap / slogan investing / insufficient originality -> 1-strike gate_passed=False
        for flag in ('news_recap_or_consensus', 'slogan_investing', 'clickbait_certainty'):
            raw_m = response(ps)
            raw_m['rhetoric_red_flags'] = [flag]
            rm = validate(raw_m, ps, self.a['key'], 'profile')
            self.assertFalse(rm['gate_passed'])

        raw_no_orig = response(ps)
        raw_no_orig['dimensions']['originality']['level'] = 'insufficient'
        self.assertFalse(validate(raw_no_orig, ps, self.a['key'], 'profile')['gate_passed'])

        # 6. All-mediocre 'some' profile (zero 'strong' core dimensions) blocked by eligible()
        raw_some = response(ps)
        for dim_k in DIMENSIONS:
            raw_some['dimensions'][dim_k]['level'] = 'some'
        prof_some = validate(raw_some, ps, self.a['key'], 'profile')
        prof_some.update(status='validated', model='deepseek-flash', rubric_version=RUBRIC_VERSION)
        self.assertFalse(eligible(dict(self.a, profile=prof_some), 'deepseek-flash'))

    def test_assess_auto_rejects_gate_failed_and_renders_audit_section(self):
        self.store.author(self.a)
        ps = posts(self.a)
        self.store.save_posts(self.a['key'], ps)

        def fluff_caller(cfg, messages, **kwargs):
            raw = response(ps)
            raw['rhetoric_red_flags'] = ['both_sides_hedging', 'macro_handwaving']
            raw['dimensions']['data_grounding']['level'] = 'insufficient'
            return raw

        ev = Evaluator(self.store, dict(enabled=True, model='deepseek-flash'), caller=fluff_caller)
        assess(self.store, self.service, limit=3, evaluator=ev)

        stored = self.store.get('author', self.a['key'])
        self.assertEqual(stored['pool_state'], 'rejected_auto')
        self.assertFalse(eligible(stored, 'deepseek-flash'))
        # Excluded from active candidates, visible in audit section of HTML report
        self.assertEqual(candidates(self.store), [])
        html = render(self.store)
        self.assertIn('已自动过滤审计', html)
        self.assertIn('投研观察者', html)


if __name__ == '__main__':
    unittest.main()
