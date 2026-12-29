from datetime import datetime,timedelta,timezone
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from author_discovery.storage import Store,BusyError,digest
from author_discovery.sources import identity,parse_author,normalize_post,Client,SourceError,archive_posts
from author_discovery.assessment import Evaluator,validate,sample_posts,DIMENSIONS
from author_discovery.service import scan,feedback,sync_seeds,candidates
from author_discovery.report import render,group


def posts(a,n=8):
    return [dict(author_key=a['key'],post_id=str(i+1),created_at=(datetime.now(timezone.utc)-timedelta(days=i*20)).isoformat(),
                 text=('第%s个研究案例，必须区分盈利变化与估值变化，观察现金流和资产负债表，若利润持续下滑则原假设失效。'%i)*3,
                 url=a['url']+'/'+str(i+1),is_repost=False,truncated=False) for i in range(n)]


def response(ps):
    refs=[dict(author_key=p['author_key'],post_id=p['post_id'],quote=p['text'][5:35]) for p in ps[:3]]
    return dict(primary_domain='equity_fundamental',invest_content_ratio=0.85,domain_rejection_reason='',
                rhetoric_red_flags=[],
                claims=[dict(kind='framework',text='用现金流等证据检查盈利与估值假设，仍需核实适用边界',citations=refs)],
                dimensions={k:dict(level='strong',citations=refs) for k in DIMENSIONS})


class FakeClient:
    def __init__(self,fail=False):self.remaining=100;self.calls=0;self.deadline=1e20;self.fail=fail;self.pages=[]
    def check(self):pass
    def relations(self,a,direction,page,cursor):
        self.pages.append((a['key'],direction,page));self.calls+=1;self.remaining-=1
        if self.fail and a['uid']=='1':raise SourceError('平台HTTP 429')
        uid=str(1000+int(a['uid'])*10+(1 if direction=='following' else 2))
        return dict(users=[identity(a['platform'],uid,'候选'+uid)],next_cursor=page+1,ended=False,filtered=True,
                    declared_total=999,sort_order='未知',coverage='部分可见')
    def timeline(self,a,page):return []


class DiscoveryTests(unittest.TestCase):
    def setUp(self):
        self.temp=tempfile.TemporaryDirectory();self.addCleanup(self.temp.cleanup)
        self.root=Path(self.temp.name);self.service=self.root/'service';self.service.mkdir()
        (self.service/'weibo_accounts.json').write_text(json.dumps([dict(uid='1',screen_name='种子1'),dict(uid='2',screen_name='种子2')]))
        (self.service/'xueqiu_accounts.json').write_text('[]')
        self.store=Store(self.root/'discovery');self.a=identity('weibo','99','研究者')

    def test_platform_identity_and_url_validation(self):
        self.assertEqual(parse_author('https://xueqiu.com/123')['key'],'xueqiu:123')
        self.assertEqual(parse_author('https://weibo.com/u/123')['key'],'weibo:123')
        for u in ['https://weibo.com.evil.com/123','https://evil.com/123','file:///123','https://xueqiu.com/name','weibo:../123']:
            with self.assertRaises(ValueError):parse_author(u)

    def test_source_posts_do_not_attribute_another_author(self):
        p=dict(id='10',user=dict(id='55'),text='别人的文章')
        self.assertIsNone(normalize_post(p,self.a))

    def test_archive_read_and_scan_never_mutate_monitor_state(self):
        folder=self.service/'accounts/种子1_1';folder.mkdir(parents=True)
        path=folder/'种子1_微博历史博文.jsonl';path.write_text(json.dumps(dict(post_id='123',user_id='1',text='引用https://weibo.com/u/99 仅作讨论',created_at_iso=datetime.now(timezone.utc).isoformat())))
        outbox=folder/'delivery_outbox.json';outbox.write_text('{"test":"unchanged"}')
        before={p.name:p.read_bytes() for p in folder.iterdir()}
        scan(self.store,self.service,FakeClient(),pages=1,timeline_limit=0)
        self.assertEqual(before,{p.name:p.read_bytes() for p in folder.iterdir()})
        self.assertTrue(any(a['key']=='weibo:99' for a in candidates(self.store)))

    def test_relation_direction_duplicates_and_one_hop(self):
        c=FakeClient();scan(self.store,self.service,c,pages=2,timeline_limit=0,include_followers=True)
        self.assertTrue(all(k in ['weibo:1','weibo:2'] for k,d,p in c.pages))
        edges=self.store.all('edge')
        for e in edges:
            self.assertEqual(e['source'],e['seed'] if e['kind']=='following' else e['candidate'])
        self.assertEqual(len(edges),4)
        self.assertEqual(len(candidates(self.store)),4)

    def test_failure_isolated_and_cursor_survives_store_reopen(self):
        c=FakeClient(fail=True);scan(self.store,self.service,c,pages=1,timeline_limit=0)
        self.assertTrue(any(e['seed']=='weibo:2' for e in self.store.all('edge')))
        self.assertEqual(self.store.get('scan','weibo:1:following')['status'],'error')
        reopened=Store(self.store.root);c2=FakeClient();scan(reopened,self.service,c2,pages=1,timeline_limit=0)
        self.assertIn(('weibo:2','following',2),c2.pages)

    def test_profiles_and_unknown_claims_require_verified_evidence(self):
        ps=posts(self.a);raw=response(ps);r=validate(raw,ps,self.a['key'],'profile')
        self.assertEqual(r['confidence'],'medium')
        self.assertEqual(r['dimensions']['framework']['level'],'strong')
        bad=response(ps);bad['claims'][0]['citations'][0]['quote']='这句话并不存在于原文中，引用应当失败'
        with self.assertRaises(ValueError):validate(bad,ps,self.a['key'],'profile')
        bad=response(ps);bad['claims'][0]['citations'][0]['post_id']='nonexistent'
        with self.assertRaises(ValueError):validate(bad,ps,self.a['key'],'profile')

    def test_single_month_cannot_claim_strong_reuse(self):
        ps=posts(self.a)
        for p in ps:p['created_at']=datetime.now(timezone.utc).isoformat()
        r=validate(response(ps),ps,self.a['key'],'profile')
        self.assertEqual(r['confidence'],'low');self.assertEqual(r['dimensions']['reuse']['level'],'some')

    def test_comparison_requires_seed_and_candidate_references(self):
        ps=posts(self.a);raw=response(ps);raw['claims'][0]['kind']='increment'
        with self.assertRaises(ValueError):validate(raw,ps,self.a['key'],'compare')
        seed=posts(identity('xueqiu','1'))
        raw['claims'][0]['citations']=list(raw['claims'][0]['citations'])
        raw['claims'][0]['citations'].append(dict(author_key=seed[0]['author_key'],post_id=seed[0]['post_id'],quote=seed[0]['text'][5:35]))
        self.assertTrue(validate(raw,ps+seed,self.a['key'],'compare')['claims'])

    def test_sampling_drops_reposts_duplicates_future_and_missing_dates(self):
        ps=posts(self.a);ps[0]['is_repost']=True;ps[1]['truncated']=True;ps[2]['created_at']=None
        ps[3]['created_at']=(datetime.now(timezone.utc)+timedelta(days=1)).isoformat()
        ps.append(dict(ps[-1],post_id='dup'))
        sampled=sample_posts(ps)
        self.assertEqual(len(sampled),4)

    def test_cache_ignores_observation_metadata_but_follows_model(self):
        def call(config,messages,**kwargs):return response(posts(self.a))
        cfg=dict(enabled=True,model='future-deepseek')
        e=Evaluator(self.store,cfg,caller=call)
        a=dict(self.a,observed_at='old');self.assertEqual(e.run(a,posts(self.a))['status'],'validated')
        # Freeze source data; changed observations/profile fields must not bust cache.
        ps=posts(self.a);first=e.run(a,ps);calls=e.calls
        changed=dict(a,observed_at='new',profile=first,feedback=dict(state='observe'))
        self.assertEqual(e.run(changed,ps),first);self.assertEqual(e.calls,calls)
        e2=Evaluator(self.store,dict(cfg,model='next-model'),caller=call)
        self.assertEqual(e2.run(self.a,ps)['model'],'next-model');self.assertEqual(e2.calls,1)

    def test_llm_unavailable_or_invalid_is_pending_not_ranked(self):
        e=Evaluator(self.store,dict(enabled=True,model='test'),caller=lambda *a,**kw:None)
        r=e.run(self.a,posts(self.a));self.assertEqual(r['status'],'pending')
        self.assertEqual(group(dict(profile=r,comparison=r)),'待观察')
        e=Evaluator(self.store,dict(enabled=True),max_calls=0,caller=lambda *a,**kw: {})
        self.assertEqual(e.run(self.a,posts(self.a))['status'],'pending')

    def test_seed_preferences_and_disabled_accounts_never_recommended(self):
        sync_seeds(self.store,self.service);feedback(self.store,'weibo:1','exclude')
        self.assertEqual([a['uid'] for a in sync_seeds(self.store,self.service)],['2'])
        self.assertFalse(candidates(self.store))

    def test_feedback_and_renderer_escape_untrusted_content(self):
        self.store.author(dict(self.a,name='<script>bad()</script>'))
        feedback(self.store,self.a['key'],'observe');html=render(self.store)
        self.assertIn('试观察中',html);self.assertNotIn('<script>bad()',html)
        feedback(self.store,self.a['key'],'dismiss');self.assertIn('恢复候选',render(self.store))
        self.assertEqual(Store(self.store.root).get('feedback',self.a['key'])['state'],'dismiss')

    def test_concurrent_task_lock(self):
        with self.store.lock():
            with self.assertRaises(BusyError):
                with Store(self.store.root).lock():pass

    def test_client_budget_without_network(self):
        c=Client(self.service,max_requests=0)
        with self.assertRaises(SourceError):c.get('weibo','/none',{},'1')

    def test_followers_and_following_request_contract(self):
        c=Client(self.service)
        with patch.object(c,'get',return_value=dict(users=[],next_cursor=0)) as get:
            c.relations(identity('weibo','1'),'follower');self.assertEqual(get.call_args[0][2]['relate'],'fans')
        with patch.object(c,'get',return_value=dict(friends=[],maxPage=1)):
            self.assertTrue(c.relations(identity('xueqiu','1'),'following')['ended'])

    def test_source_budget_fairness(self):
        class Large(FakeClient):
            def relations(self,a,direction,page,cursor):
                r=super().relations(a,direction,page,cursor)
                r['users']=[identity('weibo',str(1000+int(a['uid'])*100+i+(30 if direction=='follower' else 0))) for i in range(20)]
                return r
        scan(self.store,self.service,Large(),max_candidates=8,pages=1,timeline_limit=0)
        self.assertEqual(len(candidates(self.store)),8)
        self.assertEqual(len({e['seed'] for e in self.store.all('edge')}),2)

    def test_discovery_llm_disables_thinking_without_changing_social_or_quantitative_calls(self):
        import weibo_archive
        from unittest.mock import MagicMock
        response_context=MagicMock()
        response_context.__enter__.return_value.read.return_value=json.dumps({'choices':[{'message':{'content':'{"claims":[]}'}}]}).encode()
        with patch.object(weibo_archive.urllib.request,'urlopen',return_value=response_context) as call:
            result=weibo_archive.call_deepseek_json(dict(api_key='test-only',model='future-model'),[dict(role='user',content='test')],purpose='author_discovery_profile')
            payload=json.loads(call.call_args[0][0].data)
            self.assertEqual(payload['thinking']['type'],'disabled')
            self.assertEqual(payload['model'],'future-model')
            self.assertNotIn('reasoning_effort',payload)
            self.assertEqual(result['claims'],[])
            weibo_archive.call_deepseek_json(dict(api_key='test-only',model='future-model'),[dict(role='user',content='test')],purpose='index_allocation')
            self.assertEqual(json.loads(call.call_args[0][0].data)['thinking']['type'],'enabled')

    def test_span_id_resolves_to_exact_original_and_rejects_invented_id(self):
        from author_discovery.assessment import evidence_spans,checked_evidence
        p=posts(self.a)[0];spans=evidence_spans(p['text'])
        ref=dict(author_key=p['author_key'],post_id=p['post_id'],span_id=spans[0]['span_id'])
        checked=checked_evidence([ref],{(p['author_key'],p['post_id']):p})
        self.assertEqual(checked[0]['quote'],spans[0]['quote'])
        ref['span_id']='invented'
        with self.assertRaises(ValueError):checked_evidence([ref],{(p['author_key'],p['post_id']):p})
