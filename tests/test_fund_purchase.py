import copy
import datetime as dt
import hashlib
import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest import mock

from index_valuation.funds import registry, rules, providers, service, rendering
from index_valuation.digest_outbox import deliver
from scripts import send_index_valuation_digest as send_digest

UTC = dt.timezone.utc
NOW = dt.datetime.now(UTC)
FIXTURES = Path(__file__).parent / 'fixtures/funds'
FUND = next(f for f in registry.FUNDS if f['code'] == '019548')


def snapshot(now=NOW):
    row = service.empty_option(FUND)
    row['observations'] = [dict(status='observed', provider='eastmoney',
        observation=providers.parse_eastmoney((FIXTURES/'eastmoney_019548.html').read_text(), FUND),
        evidence=dict(batch_id='test', fetched_at=now.isoformat(), url='https://fundf10.eastmoney.com/jjfl_019548.html'))]
    return dict(snapshot_id='test', status='partial', finished_at=now.isoformat(), funds=[row], counts={'channel_verified': 0})


class FundEvidenceTests(unittest.TestCase):
    def test_real_pages_scoped_and_keep_zero(self):
        agg = providers.parse_eastmoney((FIXTURES/'eastmoney_019548.html').read_text(), FUND)
        official = providers.parse_cmf((FIXTURES/'cmf_019548.html').read_text(), FUND)
        self.assertEqual(agg['status_observed'], '限大额')
        self.assertEqual(agg['daily_limit_observed'], '10.00元')
        self.assertEqual(agg['subscription_status'], 'unknown')
        self.assertIn('0.00%', agg['purchase_fee_text'])
        self.assertEqual(official['management_pct'], .5)
        self.assertEqual(official['sales_service_pct'], .4)
        self.assertIsNone(official['daily_limit_observed'])
        self.assertFalse(official['coverage_complete'])
        self.assertGreater(len(official['notices']), 0)

    def test_wrong_identity_and_schema_fail_closed(self):
        page = (FIXTURES/'cmf_019548.html').read_text()
        with self.assertRaises(ValueError): providers.parse_cmf(page, dict(FUND, code='019547'))
        with self.assertRaises(ValueError): providers.parse_eastmoney('<html>captcha</html>', FUND)
        with self.assertRaises(ValueError): providers.parse_cmf(page.replace('detailItemRate','changed'), FUND)

    def test_independent_manager_fee_fallback(self):
        fund = next(f for f in registry.FUNDS if f['code'] == '110020')
        page = (FIXTURES/'efunds_110020.html').read_text()
        official = providers.parse_efunds(page, fund)
        self.assertIn('M<100万', official['purchase_fee_text'])
        self.assertIn('7-364', official['redemption_fee_text'])
        self.assertEqual(official['management_pct'], .15)
        self.assertEqual(official['custody_pct'], .05)
        self.assertIsNone(official['daily_limit_observed'])
        self.assertEqual(official['subscription_status'], 'unknown')
        self.assertEqual(official['sales_agencies'], ['cmb'])
        with self.assertRaises(ValueError):
            providers.parse_efunds(page, dict(fund, code='007339'))
        row = service.empty_option(fund)
        row['observations'] = [dict(provider='eastmoney', status='failed', error='timeout'),
                               dict(provider='efunds', status='observed', observation=official,
                                    evidence=dict(batch_id='fallback', fetched_at=NOW.isoformat(),
                                                  url='https://www.efunds.com.cn/fund/110020.shtml'))]
        snap = dict(snapshot_id='fallback', finished_at=NOW.isoformat(), status='partial',
                    funds=[row], counts={'pool': 1, 'public_observed': 1, 'channel_verified': 0})
        message = rendering.render_funds({'fund_purchase': snap,
                                          'top_opportunities': [{'index_id': 'CN_CSI300', 'name': '沪深300'}]})
        self.assertIn('易方达基金官网公开费率', message)
        self.assertIn('日累计上限 未知', message)
        self.assertIn('渠道费率/额度未核实', message)

    def test_independent_public_source_is_partial_only(self):
        fund = next(f for f in registry.FUNDS if f['code'] == '110020')
        page = (FIXTURES/'10jqka_110020.html').read_bytes().decode('gbk', errors='replace')
        record = providers.parse_10jqka(page, fund)
        self.assertEqual(record['purchase_fee_text'], '最高申购费 1.20%；非完整费率阶梯')
        self.assertEqual(record['management_pct'], .15)
        self.assertIsNone(record['daily_limit_observed'])
        self.assertEqual(record['subscription_status'], 'unknown')
        with self.assertRaises(ValueError):
            providers.parse_10jqka(page, dict(fund, code='007339'))

    def test_additional_manager_fee_sources_stay_unverified_for_channels(self):
        for code, filename, parser, management, sales in [
            ('005658', 'chinaamc_005658.html', providers.parse_chinaamc, .15, .3),
            ('007076', '99fund_007076.html', providers.parse_99fund, .5, None),
        ]:
            fund = next(f for f in registry.FUNDS if f['code'] == code)
            page = (FIXTURES/filename).read_bytes().decode('gbk', errors='replace')
            record = parser(page, fund)
            self.assertEqual(record['management_pct'], management)
            self.assertEqual(record['sales_service_pct'], sales)
            self.assertIsNone(record['daily_limit_observed'])
            self.assertEqual(record['subscription_status'], 'unknown')
            self.assertFalse(record['coverage_complete'])
            self.assertTrue(record['purchase_fee_text'])
            with self.assertRaises(ValueError):
                parser(page, dict(fund, code='999999'))

    def test_bosera_official_fee_fallback_keeps_channel_unknown(self):
        cases = [('050025', 'bosera_050025.html', 0, '1.20%'),
                 ('006075', 'bosera_006075.html', .35, '不收取申购费')]
        for code, filename, sales_fee, expected_fee in cases:
            with self.subTest(code=code):
                fund = next(f for f in registry.FUNDS if f['code'] == code)
                page = (FIXTURES / filename).read_text()
                record = providers.parse_bosera(page, fund)
                self.assertIn(expected_fee, record['purchase_fee_text'])
                self.assertEqual((record['management_pct'], record['custody_pct'],
                                  record['sales_service_pct']), (.6, .2, sales_fee))
                self.assertIsNone(record['daily_limit_observed'])
                self.assertEqual(record['subscription_status'], 'unknown')
                self.assertFalse(record['coverage_complete'])
                with self.assertRaises(ValueError):
                    providers.parse_bosera(page, dict(fund, code='999999'))
                with self.assertRaises(ValueError):
                    providers.parse_bosera(page.replace('申购费用', '变更后的字段'), fund)
                row = service.empty_option(fund)
                row['observations'] = [dict(provider='eastmoney', status='failed', error='timeout'),
                                       dict(provider='bosera', status='observed', observation=record,
                                            evidence=dict(batch_id='bosera-fallback', fetched_at=NOW.isoformat(),
                                                          url='https://www.bosera.com/fund/' + code + '.html'))]
                snap = dict(snapshot_id='bosera-fallback', finished_at=NOW.isoformat(), status='partial',
                            funds=[row], counts={'pool': 1, 'public_observed': 1, 'channel_verified': 0})
                message = rendering.render_funds({'fund_purchase': snap,
                    'top_opportunities': [{'index_id': fund['index_id'], 'name': '标普500'}]})
                self.assertIn('博时基金官网公开费率', message)
                self.assertIn('日累计上限 未知', message)
                self.assertIn('渠道费率/额度未核实', message)
                self.assertTrue(all(o['status'] == 'unknown' and o['fee'] is None
                                    and o['daily_limit'] is None for o in row['options']))
                html = rendering.render_snapshot_html(snap)
                if fund['share_class'] == 'C':
                    self.assertIn('基金公开申购费 0%；持有费另计', html)

    def test_sales_agency_listing_does_not_become_channel_quote(self):
        fund = next(f for f in registry.FUNDS if f['code'] == '005658')
        page = (FIXTURES/'chinaamc_sales_005658.html').read_bytes().decode('gbk', errors='replace')
        self.assertEqual(providers.parse_chinaamc_sales(page, fund), ['cmb', 'alipay'])
        with self.assertRaises(ValueError):
            providers.parse_chinaamc_sales(page, dict(fund, code='000051'))
        row = service.empty_option(fund)
        for option in row['options']:
            if option['channel_id'] in ('cmb', 'alipay'):
                option['sales_listing'] = {'provider': 'chinaamc',
                                           'url': 'https://www.chinaamc.com/fund/005658/xiaoshouwangdian.shtml',
                                           'fetched_at': NOW.isoformat()}
        self.assertIn('管理人官网列销售机构：蚂蚁基金销售、招商银行', rendering.channel_summary(row))
        self.assertTrue(all(o['status'] == 'unknown' and o['fee'] is None and o['daily_limit'] is None
                            for o in row['options']))
        snap = dict(snapshot_id='test', finished_at=NOW.isoformat(), status='partial', funds=[row],
                    counts={'pool': 1, 'public_observed': 0, 'channel_verified': 0})
        page_html = rendering.render_snapshot_html(snap)
        self.assertIn('管理人官网原始页面', page_html)
        message = rendering.render_funds({'fund_purchase': snap,
                                          'top_opportunities': [{'index_id': fund['index_id'], 'name': '沪深300'}]})
        self.assertIn('管理人官网列销售机构：蚂蚁基金销售、招商银行', message)
        self.assertIn('本次无有效公开费率', message)

    def test_freshness_current_batch_and_future_clock(self):
        e = {'batch_id':'a','fetched_at':NOW.isoformat()}
        self.assertTrue(rules.fresh(e,'a',NOW))
        self.assertFalse(rules.fresh(e,'b',NOW))
        self.assertFalse(rules.fresh(e,'a',NOW+dt.timedelta(seconds=1801)))
        self.assertFalse(rules.fresh(e,'a',NOW-dt.timedelta(seconds=1)))
        self.assertFalse(rules.fresh({},'a',NOW))

    def test_mapping_no_industry_substitute_or_currency_loss(self):
        self.assertEqual(len(registry.FUNDS),34)
        self.assertEqual(len({f['index_id'] for f in registry.FUNDS}),13)
        self.assertFalse(registry.search(index_id='000935'))
        self.assertEqual(registry.search('019548')[0]['currency'],'CNY')
        self.assertFalse(any('增强' in f['name'] for f in registry.FUNDS))

    def test_read_only_query_history_and_channels(self):
        with tempfile.TemporaryDirectory() as d:
            root=Path(d)/'does-not-exist'
            self.assertEqual(len(service.query(root,query='019548')['funds']),1)
            self.assertFalse(root.exists())
            self.assertEqual(service.query(root,known_at=NOW.isoformat())['funds'],[])
            root.mkdir();(root/'snapshots').mkdir()
            data=snapshot();(root/'latest.json').write_text(json.dumps(data))
            (root/'snapshots/a.json').write_text(json.dumps(data))
            before={p:p.stat().st_mtime_ns for p in root.rglob('*')}
            result=service.query(root,code='019548',channel='cmb',known_at=(NOW+dt.timedelta(seconds=1)).isoformat())
            self.assertEqual([o['channel_id'] for o in result['funds'][0]['options']],['cmb'])
            self.assertEqual(before,{p:p.stat().st_mtime_ns for p in root.rglob('*')})

    def test_render_does_not_promote_reference_or_inject_html(self):
        data=snapshot(NOW-dt.timedelta(hours=2))
        text=rendering.render_funds({'fund_purchase':data,'top_opportunities':[{'index_id':'US_NDX','name':'纳指'}]})
        self.assertIn('旧快照',text); self.assertIn('渠道费率/额度未核实',text)
        self.assertIn('10.00元',text);self.assertIn('0.00%',text)
        self.assertIn('| 指数 | 基金/代码 | 优先核查渠道 |',text)
        self.assertIn('| --- | --- | --- |',text)
        data['funds'][0]['name']='<script>alert(1)</script>'
        page=rendering.render_snapshot_html(data)
        self.assertNotIn('<script>alert(1)</script>',page)
        self.assertIn('基金代码</th><th>基金/跟踪指数',page)
        self.assertIn('table-wrap',page)

    def test_plain_push_is_short_and_does_not_require_markdown(self):
        data=snapshot()
        digest={'fund_purchase':data,'top_opportunities':[{'index_id':'US_NDX','name':'纳指'}]}
        plain=rendering.render_funds_plain(digest)
        self.assertIn('019548',plain)
        self.assertIn('公开原申购0%',plain)
        self.assertIn('渠道实际费率和个人额度未核实',plain)
        self.assertNotIn('| --- |',plain)
        self.assertNotIn('**',plain)
        self.assertNotIn('https://',plain)
        self.assertLess(len(plain),500)
        self.assertIn('…C',plain)
        old=snapshot(NOW-dt.timedelta(hours=2))
        old_text=rendering.render_funds_plain({'fund_purchase':old,'top_opportunities':digest['top_opportunities']})
        self.assertIn('旧快照不可用于购买',old_text)
        self.assertNotIn('公开原申购0%',old_text)

    def test_compact_hint_is_one_fund_and_never_claims_cheapest(self):
        data=snapshot()
        other=copy.deepcopy(data['funds'][0]);other['code']='999999';other['name']='第二只同指数基金'
        data['funds'].append(other)
        hint=rendering.render_fund_hint({'index_id':'US_NDX'},data)
        self.assertIn('019548',hint)
        self.assertNotIn('999999',hint)
        self.assertIn('支付宝/招行待核',hint)
        self.assertIn('公开原费0%',hint)
        self.assertIn('页上限10.00元/日',hint)
        self.assertNotIn('最便宜',hint)
        self.assertEqual(len(hint.splitlines()),2)

    def test_failed_refresh_shows_old_values_as_history_only(self):
        old = snapshot(NOW-dt.timedelta(days=1))['funds'][0]
        row = service.empty_option(FUND)
        row['observations'] = [dict(provider='eastmoney', status='failed', error='timeout')]
        row['last_known'] = {'observations': old['observations'],
                             'last_observed_at': (NOW-dt.timedelta(days=1)).isoformat()}
        data = dict(snapshot_id='new', status='unavailable', finished_at=NOW.isoformat(),
                    funds=[row], counts={'pool': 1, 'public_observed': 0, 'channel_verified': 0})
        text = rendering.render_funds({'fund_purchase': data,
                                       'top_opportunities': [{'index_id': 'US_NDX', 'name': '纳指'}]})
        self.assertIn('本次抓取失败', text)
        self.assertIn('最后已知记录，不可作为本次申购依据', text)
        self.assertIn('10.00元', text)
        page = rendering.render_snapshot_html(data)
        self.assertIn('本次抓取失败；以下旧数据不可用于购买', page)
        self.assertIn('最后已知：', page)

    def test_cross_source_annual_fee_conflict_is_visible(self):
        data = snapshot()
        row = data['funds'][0]
        other = copy.deepcopy(row['observations'][0])
        other['provider'] = 'manager'
        other['observation']['management_pct'] = .9
        row['observations'].append(other)
        row['source_conflicts'] = service.annual_conflicts(row['observations'])
        self.assertEqual([c['field'] for c in row['source_conflicts']], ['management_pct'])
        text = rendering.render_funds({'fund_purchase': data,
                                       'top_opportunities': [{'index_id': 'US_NDX', 'name': '纳指'}]})
        self.assertIn('跨源持有费率不一致', text)
        page = rendering.render_snapshot_html(data)
        self.assertIn('跨源不一致；展开详情逐条核对', page)

    def test_all_failure_and_gaps_are_visible(self):
        data=service.unavailable('timeout')
        text=rendering.render_funds({'fund_purchase':data,'top_opportunities':[{'index_id':'000935','name':'信息技术'}]})
        self.assertIn('基金购买信息本次不可用',text);self.assertIn('暂无已核验的同指数产品',text)

    def test_attach_does_not_mutate_index_ranking(self):
        digest={'top_opportunities':[{'index_id':'US_NDX','confidence':'low','opportunity_score':81}], 'score_version':'old'}
        before=copy.deepcopy(digest)
        with mock.patch.dict(os.environ,{'INDEX_FUNDS_ENABLED':'1'}),mock.patch.object(service,'refresh',return_value=snapshot()):
            service.attach(digest,'/unused')
        self.assertEqual({k:v for k,v in digest.items() if k!='fund_purchase'},before)

    def test_attach_failure_keeps_report(self):
        digest={'top_opportunities':[]}
        with mock.patch.dict(os.environ,{'INDEX_FUNDS_ENABLED':'1'}),mock.patch.object(service,'refresh',side_effect=OSError('disk unavailable')):
            service.attach(digest,'/unused')
        self.assertEqual(digest['fund_purchase']['status'],'unavailable')

    def test_hard_timeout_and_partial_results(self):
        with tempfile.TemporaryDirectory() as d:
            value=service.refresh(d,source_seconds=.001,total_seconds=.001)
            self.assertLess(value['elapsed_seconds'],5)
            self.assertEqual(value['status'],'unavailable')
            self.assertEqual(service.load_snapshot(d)['snapshot_id'],value['snapshot_id'])


class FundRulesTests(unittest.TestCase):
    def setUp(self):
        self.context=dict(code='019548',currency='CNY',transaction='purchase',investor='retail',channel='cmb')
    def rule(self, ident, **kwargs):
        return dict(id=ident,scope=self.context.copy(),effective_at=(NOW-dt.timedelta(days=1)).isoformat(),**kwargs)
    def test_suspension_beats_old_limit_sip_independent(self):
        cap=self.rule('cap',status='limited',limit={'amount':100,'unit':'CNY','period':'day','shared_group':'all_channels'})
        stop=self.rule('stop',status='suspended')
        self.assertEqual(rules.resolve([cap,stop],self.context,NOW)['status'],'suspended')
        self.assertEqual(rules.resolve([stop],dict(self.context,transaction='sip'),NOW)['status'],'unknown')
    def test_future_and_expired_holiday_not_applied(self):
        future=self.rule('future',status='suspended');future['effective_at']=(NOW+dt.timedelta(days=1)).isoformat()
        expired=self.rule('holiday',status='suspended',expires_at=(NOW-dt.timedelta(seconds=1)).isoformat())
        self.assertEqual(rules.resolve([future,expired],self.context,NOW)['status'],'unknown')
    def test_explicit_recovery_supersedes_suspension(self):
        stop=self.rule('stop',status='suspended');resume=self.rule('resume',status='open',supersedes='stop')
        self.assertEqual(rules.resolve([stop,resume],self.context,NOW)['status'],'open')
    def test_scope_units_groups_and_conflicts(self):
        a=self.rule('a',status='limited',limit={'amount':100,'unit':'CNY','period':'day','shared_group':'AC_all_channels'})
        b=self.rule('b',status='limited',limit={'amount':20,'unit':'shares','period':'transaction','shared_group':'single'})
        wrong=self.rule('usd',status='suspended');wrong['scope']['currency']='USD'
        result=rules.resolve([a,b,wrong],self.context,NOW)
        self.assertEqual(result['status'],'limited');self.assertEqual(len(result['limits']),2);self.assertIsNone(result['personal_remaining'])
        self.assertEqual(rules.resolve([dict(a,conflict=True)],self.context,NOW)['status'],'conflict')
        self.assertEqual(rules.resolve([a],dict(self.context,code='019547'),NOW)['status'],'unknown')
    def test_unknown_not_unlimited(self):
        self.assertEqual(rules.resolve([],self.context,NOW)['status'],'unknown')


class FeeTests(unittest.TestCase):
    def fees(self):
        return dict(purchase_tiers=[{'min':0,'max':10000,'rate':.01},{'min':10000,'max':None,'fixed':50}], redemption_tiers=[{'min':0,'max':7,'rate':.015},{'min':7,'max':None,'rate':0}],annual_rate=.004,basis='net_assets',target_etf_exemption_verified=True)
    def test_boundaries_fixed_and_zero(self):
        self.assertEqual(rules.estimate(self.fees(),10000,7)['purchase'],50)
        self.assertEqual(rules.estimate(self.fees(),10000,7)['redemption'],0)
        self.assertGreater(rules.estimate(self.fees(),10000,6)['redemption'],0)
        self.assertAlmostEqual(rules.estimate(self.fees(),1000,7)['purchase'],1000-1000/1.01)
    def test_missing_exemptions_unknown_not_cheapest(self):
        for key,value in [('annual_rate',None),('target_etf_exemption_verified',False),('basis','unknown'),('purchase_tiers',[])]:
            fees=self.fees();fees[key]=value
            self.assertEqual(rules.estimate(fees,10000,180)['status'],'unknown')
    def test_discount_expired_and_invalid_inputs(self):
        fees=self.fees();fees['valid_until']=(NOW-dt.timedelta(days=1)).isoformat()
        self.assertEqual(rules.estimate(fees,10000,180,NOW)['status'],'unknown')
        for amount in (-1,0,'NaN','Infinity'):
            with self.assertRaises(ValueError):rules.estimate(self.fees(),amount,180)


class PublicComparisonTests(unittest.TestCase):
    def test_original_rate_not_discount_and_limit_condition(self):
        from index_valuation.funds.fees import amount_tiers, public_scenario
        tiers=amount_tiers([['适用金额','原费率 | 天天基金优惠费率'],['小于100万元','1.20% | 0.12%'],['大于等于100万元','每笔1000元']])
        estimate=public_scenario({'original_purchase_tiers':tiers,'daily_limit_observed':'100.00元'},10000,180)
        self.assertAlmostEqual(estimate['purchase_fee_public_original'],118.58)
        self.assertIsNone(estimate['channel_fee']);self.assertIsNone(estimate['total_fee'])
        self.assertTrue(estimate['exceeds_source_daily_limit'])
        self.assertEqual(public_scenario({'original_purchase_tiers':tiers},1000000,365)['purchase_fee_public_original'],1000)

    def test_unknown_tier_syntax_never_cheapest(self):
        from index_valuation.funds.fees import amount_tiers, public_scenario
        self.assertEqual(amount_tiers([['账户专享','0%']]),[])
        self.assertIsNone(public_scenario({})['purchase_fee_public_original'])


class FundHTTPTests(unittest.TestCase):
    def test_read_only_routes_filter_history_and_compare(self):
        import threading
        from http.server import ThreadingHTTPServer
        from urllib.request import urlopen
        from index_valuation.api import make_handler
        from types import SimpleNamespace
        with tempfile.TemporaryDirectory() as d:
            root=Path(d);(root/'latest.json').write_text(json.dumps(snapshot()))
            server=ThreadingHTTPServer(('127.0.0.1',0),make_handler(SimpleNamespace(fund_root=root)))
            thread=threading.Thread(target=server.serve_forever,daemon=True);thread.start()
            before={p:p.stat().st_mtime_ns for p in root.rglob('*')}
            try:
                for endpoint in ['/funds?query=019548','/v1/funds/019548/purchase-options?channel=cmb&amount=10000&holding_days=180','/indices/US_NDX/funds']:
                    with urlopen('http://127.0.0.1:'+str(server.server_port)+endpoint,timeout=3) as response:
                        value=json.load(response);self.assertEqual(value['funds'][0]['code'],'019548')
                self.assertEqual(before,{p:p.stat().st_mtime_ns for p in root.rglob('*')})
            finally:server.shutdown();server.server_close();thread.join(3)


class FundDeliveryTests(unittest.TestCase):
    def test_plain_market_dates_collapse_matching_china_groups(self):
        value=send_digest._market_freshness_lines({
            'market_trade_dates':{'US':'2026-10-06','CN':'2026-09-30','CN_BROAD':'2026-09-30'},
            'market_collection_status':{
                'US':{'status':'failed_previous_data'},
                'CN':{'status':'previous_close_market_not_open'},
                'CN_BROAD':{'status':'previous_close_market_not_open'}}})
        self.assertIn('美股2026-10-06（采集失败，旧数据）',value)
        self.assertIn('A股2026-09-30（前收盘）',value)
        self.assertNotIn('A股行业',value)

    def test_plain_research_prefers_specific_risk_over_repeated_confidence_label(self):
        value=send_digest._plain_research({'top_opportunities':[dict(
            name='测试指数',ranking_confidence='low',capital_growth_label='仅观察',
            forward_6m_median_pct=3.2,downside_pct=-8.0,stress_drawdown_pct=-14.0,
            risks=['综合置信度低，只能作为弹性观察','趋势仍在下行'])]})
        self.assertIn('低置信度',value)
        self.assertIn('风险：趋势仍在下行',value)
        self.assertNotIn('综合置信度低，只能作为弹性观察',value)
        self.assertNotIn('**',value)

    def test_sender_omits_failed_market_even_for_pre_gate_digest(self):
        with tempfile.TemporaryDirectory() as d:
            root=Path(d)
            digest=root/'digest.json';cfg=root/'config.json'
            cfg.write_text('{"auto_send_enabled":true}')
            digest.write_text(json.dumps({
                'report_date':'2026-10-08','delivery_scope':'ALL',
                'market_trade_dates':{'US':'2026-10-07','CN':'2026-09-30'},
                'market_collection_status':{
                    'US':{'status':'updated','trade_date':'2026-10-07'},
                    'CN':{'status':'failed_previous_data','trade_date':'2026-09-30'}},
                'top_opportunities':[
                    {'index_id':'US_SP500','market':'US','name':'标普500'},
                    {'index_id':'CSI_000933','market':'CN','name':'医药卫生'}]
            },ensure_ascii=False))
            args=type('Args',(),dict(digest=str(digest),feishu_config=str(cfg),
                state=str(root/'state.json'),calendar_date='2026-10-08',delivery_slot='evening'))()
            with mock.patch.dict(os.environ,{'INDEX_FUNDS_ENABLED':'0'}),mock.patch.object(
                    send_digest,'send_feishu_notification',return_value={'ok':True}) as send:
                self.assertEqual(send_digest._run(args),0)
                body=send.call_args.args[2]
                self.assertIn('标普500',body)
                self.assertNotIn('医药卫生',body)
                self.assertIn('A行业9/30失败未入榜',body)

    def test_frozen_expired_queue_never_replaced(self):
        with tempfile.TemporaryDirectory() as d:
            path=Path(d)/'ledger.json';state={};sender=mock.Mock()
            expiry=(NOW-dt.timedelta(seconds=1)).isoformat()
            self.assertEqual(deliver(path,state,{},'title','old quota','2026-10-07','morning',sender,purchase_expires_at=expiry),1)
            token=state['outbox']['2026-10-07:morning']['uuid']
            state=json.loads(path.read_text())
            deliver(path,state,{},'new title','new quota','2026-10-07','morning',sender,purchase_expires_at=(NOW+dt.timedelta(hours=1)).isoformat())
            sender.assert_not_called();item=state['outbox']['2026-10-07:morning']
            self.assertEqual(item['uuid'],token);self.assertEqual(item['content'],'old quota');self.assertTrue(item['requires_review'])
    def test_both_slots_and_ai_paths_attach_same_numbers(self):
        with tempfile.TemporaryDirectory() as d:
            root=Path(d);cfg=root/'config.json';cfg.write_text('{"auto_send_enabled":true}')
            texts=[]
            for slot,ai in [('morning',{'status':'ok','markdown':'研究正文'}),('evening',{'status':'unavailable'})]:
                data={'report_date':'2026-10-07','delivery_scope':'MORNING','included_markets':['US'],
                      'top_opportunities':[{'index_id':'US_NDX','name':'纳指','ranking_confidence':'low',
                                            'capital_growth_label':'仅观察'}],
                      'ai_commentary':ai,'fund_purchase':snapshot()}
                # Plain push content is deterministic across model success/fallback.
                with mock.patch.object(send_digest,'send_feishu_notification',return_value={'ok':True}) as send,mock.patch.dict(os.environ,{'INDEX_FUNDS_ENABLED':'1'}):
                    digest=root/'digest.json';digest.write_text(json.dumps(data))
                    args=type('Args',(),dict(digest=str(digest),feishu_config=str(cfg),state=str(root/'state.json'),calendar_date='2026-10-07',delivery_slot=slot))()
                    self.assertEqual(send_digest._run(args),0)
                    body=send.call_args.args[2]
                    self.assertIn('基金019548',body)
                    self.assertNotIn('**',body)
                    self.assertNotIn('| --- |',body)
                    self.assertNotIn('研究正文',body)
                    self.assertIn('无法确认最省钱产品',body)
                    texts.append(body.split('基金019548')[1])
                    self.assertEqual(send_digest._run(args),0);self.assertEqual(send.call_count,1)
            self.assertEqual(texts[0],texts[1])

if __name__=='__main__':unittest.main()
