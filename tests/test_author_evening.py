from datetime import datetime,timedelta,timezone
import copy
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch
from author_discovery import RUBRIC_VERSION
from author_discovery.evening import recent_posts,eligible,build,render,summarize,run_nightly,CST
from author_discovery.assessment import validate,Evaluator
from author_discovery.sources import identity
from author_discovery.storage import Store
from tests.test_author_discovery import posts,response


class EveningTests(unittest.TestCase):
    def setUp(self):
        self.temp=tempfile.TemporaryDirectory();self.addCleanup(self.temp.cleanup);self.store=Store(Path(self.temp.name)/'data')
        self.a=identity('weibo','123','研究者');self.ps=posts(self.a)
        profile=validate(response(self.ps),self.ps,self.a['key'],'profile');profile.update(status='validated',model='test',rubric_version=RUBRIC_VERSION)
        self.a['profile']=profile;self.store.author(self.a);self.store.save_posts(self.a['key'],self.ps);self.cutoff=datetime.now(CST)

    def test_old_future_reposts_and_truncated_are_not_highlights(self):
        p=copy.deepcopy(self.ps[0]);p['created_at']=(self.cutoff+timedelta(days=1)).isoformat()
        self.assertFalse(recent_posts([p],self.cutoff))
        p['created_at']=(self.cutoff-timedelta(days=8)).isoformat();self.assertFalse(recent_posts([p],self.cutoff))
        p=self.ps[0].copy();p['truncated']=True;self.assertFalse(recent_posts([p],self.cutoff))

    def test_eligibility_is_evidence_not_popularity(self):
        self.assertTrue(eligible(self.a,'test'))
        self.assertFalse(eligible(self.a,'future-model'))
        for field,value in [('confidence','low'),('period_days',10),('sample_count',2)]:
            a=copy.deepcopy(self.a);a['profile'][field]=value;self.assertFalse(eligible(a,'test'))
        a=copy.deepcopy(self.a);a['profile']['dimensions']['framework']['citations']=a['profile']['dimensions']['framework']['citations'][:1]
        a['profile']['dimensions']['reuse']['citations']=a['profile']['dimensions']['reuse']['citations'][:1]
        self.assertFalse(eligible(a,'test'))

    def test_no_cached_author_when_refresh_failed_and_no_fill(self):
        self.assertEqual(build(self.store,'test',self.cutoff,[])['count'],0)
        d=build(self.store,'test',self.cutoff,[self.a['key']]);self.assertEqual(d['count'],1)
        mail=render(d);self.assertIn('不足10位不凑数',mail['body']);self.assertIn(self.a['url'],mail['body'])

    def test_top10_bound_and_stable_selection(self):
        keys=[]
        for i in range(20):
            a=copy.deepcopy(self.a);a.update(identity('weibo',str(1000+i),'作者'+str(i)));self.store.author(a)
            ps=posts(a)
            for post in ps:
                post['created_at']=(datetime.fromisoformat(post['created_at'])-timedelta(minutes=1)).isoformat()
                post['text']=str(i)+'号作者的独立研究：'+post['text']
            self.store.save_posts(a['key'],ps);keys.append(a['key'])
        d=build(self.store,'test',self.cutoff,keys);self.assertEqual(d['count'],10)
        self.assertEqual([r['author']['key'] for r in d['rows']], [r['author']['key'] for r in build(self.store,'test',self.cutoff,list(reversed(keys)))['rows']])

    def test_summary_failure_uses_labeled_original_excerpt(self):
        e=Evaluator(self.store,{},max_calls=0)
        result=summarize(self.store,{},self.a,[self.ps[0]],e)
        self.assertIn('原文节选',result[0]['mode']);self.assertEqual(result[0]['points'][0]['text'],self.ps[0]['text'][:220])

    def test_email_dedup_and_unknown_not_resent_after_restart(self):
        import json
        day=self.cutoff.date().isoformat()
        for state in ('sent','sending','delivery_unknown'):
            (self.store.root/'evening_email_state.json').write_text(json.dumps(dict(outbox={day+':author_evening':dict(state=state)})))
            with patch('author_discovery.evening.prepare') as prepare:
                result=run_nightly(self.store.root,Path(self.temp.name));prepare.assert_not_called()
            self.assertEqual(result,0 if state=='sent' else 1)

    def test_html_escapes_author_and_post_text(self):
        self.a['name']='<script>alert(1)</script>';self.store.author(self.a)
        d=build(self.store,'test',self.cutoff,[self.a['key']]);self.assertNotIn('<script>alert',render(d)['html_body'])

    def test_sent_or_unknown_authors_never_reappear_even_with_new_posts(self):
        import json
        initial=build(self.store,'test',self.cutoff,[self.a['key']])
        self.assertEqual(initial['count'],1)
        for state in ('sent','sending','delivery_unknown'):
            ledger=dict(outbox={'yesterday:author_evening':dict(state=state,report_context=initial)})
            (self.store.root/'evening_email_state.json').write_text(json.dumps(ledger))
            self.assertEqual(build(Store(self.store.root),'test',self.cutoff,[self.a['key']])['count'],0)
        new=dict(self.ps[0],post_id='new-post',text='新的研究问题和独立证据，分析资产负债表以及不同阶段的现金流变化。'*5)
        self.store.save_posts(self.a['key'],[new])
        self.assertEqual(build(self.store,'test',self.cutoff,[self.a['key']])['count'],0)

    def test_same_content_under_new_post_id_is_also_excluded(self):
        import json
        initial=build(self.store,'test',self.cutoff,[self.a['key']])
        (self.store.root/'evening_email_state.json').write_text(json.dumps(dict(outbox={'old':dict(state='sent',report_context=initial)})))
        duplicate=dict(self.ps[0],post_id='different-id',text='  '+self.ps[0]['text']+'  ')
        self.store.save_posts(self.a['key'],[duplicate])
        self.assertEqual(build(self.store,'test',self.cutoff,[self.a['key']])['count'],0)

    def test_complete_preparation_freezes_preview_without_delivery(self):
        import json
        from author_discovery.evening import prepare
        from tests.test_author_discovery import FakeClient
        service=Path(self.temp.name)/'service';service.mkdir()
        (service/'weibo_accounts.json').write_text(json.dumps([dict(uid='777',screen_name='种子')]))
        (service/'xueqiu_accounts.json').write_text('[]')
        (service/'deepseek_config.json').write_text(json.dumps(dict(enabled=False,model='test')))
        original=self.ps;profile=self.a['profile']
        class Source(FakeClient):
            def relations(self,a,direction,page,cursor):
                return dict(users=[],next_cursor=0,ended=True,filtered=False,declared_total=0,sort_order='unknown',coverage='完整性未知')
            def timeline(self,a,page):return original
        class Model:
            calls=0;reserved=0;max_calls=0;max_tokens=0;deadline=0
            def run(self,*args,**kwargs):return profile
        report,mail=prepare(self.store,service,cutoff=self.cutoff,client=Source(),evaluator=Model())
        self.assertEqual(report['count'],1)
        self.assertIn('研究者',mail['body'])
        self.assertTrue((self.store.root/'evening'/report['calendar_date']/'email.html').exists())
        self.assertFalse((self.store.root/'evening_email_state.json').exists())

    def test_live_monitor_config_excludes_disabled_account_without_cached_flags(self):
        import json
        service=Path(self.temp.name)/'service';service.mkdir()
        (service/'weibo_accounts.json').write_text(json.dumps([dict(uid='123',enabled=False)]))
        d=build(self.store,'test',self.cutoff,[self.a['key']],service=service)
        self.assertEqual(d['count'],0)
        self.assertEqual(d['filtered_authors'][0]['reason'],'已在监控列表')

    def test_sent_name_alias_and_same_batch_name_are_conservatively_excluded(self):
        import json
        initial=build(self.store,'test',self.cutoff,[self.a['key']])
        (self.store.root/'evening_email_state.json').write_text(json.dumps(dict(outbox={'old':dict(state='sent',report_context=initial)})))
        from author_discovery.policy import reject,sent_authors
        alias=dict(self.a,key='xueqiu:456',uid='456',platform='xueqiu')
        self.assertIn('同名',reject(alias,self.ps,sent=sent_authors(self.store)))

    def test_property_and_mystic_identity_rejected(self):
        from author_discovery.policy import subject_reason
        for name in ['杨红旭聊房','某某房产','命理师','八字研究','星盘占星师']:
            self.assertTrue(subject_reason(dict(self.a,name=name),self.ps))

    def test_dominant_topics_blocked_but_incidental_macro_mention_allowed(self):
        from author_discovery.policy import subject_reason
        property_posts=[dict(p,text='楼市购房攻略、学区房和楼盘买卖研究。'*8) for p in self.ps]
        self.assertTrue(subject_reason(self.a,property_posts))
        mystic_posts=[dict(p,text='八字预测运势、风水改运。'*10) for p in self.ps]
        self.assertTrue(subject_reason(self.a,mystic_posts))
        mixed=copy.deepcopy(self.ps);mixed[0]['text']='房价只是宏观经济的一项变量。'*8
        self.assertIsNone(subject_reason(self.a,mixed))

    def test_old_pending_email_revalidated_before_any_transport(self):
        import json
        day=self.cutoff.date().isoformat();folder=self.store.root/'evening'/day;folder.mkdir(parents=True)
        old=build(self.store,'test',self.cutoff,[self.a['key']]);old['rows'][0]['author']['monitored']=True
        (folder/'report.json').write_text(json.dumps(old));(folder/'email.json').write_text('{}')
        (self.store.root/'evening_email_state.json').write_text(json.dumps(dict(outbox={day+':author_evening':dict(state='retryable_failed')})))
        self.assertEqual(run_nightly(self.store.root,Path(self.temp.name)),1)
        self.assertTrue((folder/'policy_blocked.json').exists())
