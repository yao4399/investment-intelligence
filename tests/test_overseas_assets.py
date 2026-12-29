import copy
import datetime as dt
import json
from pathlib import Path
import tempfile
import unittest

from index_valuation.mainland_brief import build_brief, REFERENCE
from index_valuation.mainland_brief_legacy import build_brief as legacy
from index_valuation.overseas_assets import product_references, rmb_return
from index_valuation.funds import providers, registry
from index_valuation.email_report import render_email_content
from tests.test_mainland_brief import fixture


class OverseasAssetsTests(unittest.TestCase):
    def snapshot(self):
        rows=[]
        for code in ('007360','007361'):
            f=copy.deepcopy(next(x for x in registry.FUNDS if x['code']==code))
            html=(Path(__file__).parent/'fixtures/funds'/('efunds_'+code+'.html')).read_text()
            o=providers.parse_efunds(html,f)
            f['observations']=[{'status':'observed','provider':'efunds','observation':o,
                'evidence':{'batch_id':'test','fetched_at':'2026-10-11T04:00:00+00:00','url':f['identity_source']}}]
            rows.append(f)
        return {'snapshot_id':'test','finished_at':'2026-10-11T04:01:00+00:00','funds':rows}

    def test_verified_identity_currency_and_fees_without_cash_or_tracker_claim(self):
        rows=product_references(self.snapshot())
        self.assertEqual([r['annual_fixed_fees_pct'] for r in rows],[.65,.95])
        self.assertIn('单笔不足100万元',rows[0]['purchase_fee'])
        self.assertEqual(rows[1]['purchase_fee'],'原申购费0%')
        for r in rows:
            self.assertIn('未知',r['quota']);self.assertIn('不是纯美国国债',r['risk'])
        for code in ('007360','007361'):
            f=next(x for x in registry.FUNDS if x['code']==code)
            self.assertEqual(f['currency'],'CNY');self.assertEqual(f['match'],'asset_reference')
            self.assertNotIn(f['index_id'],registry.US_INDICES)

    def test_old_wrong_batch_and_conflicting_costs_cannot_be_presented_as_current(self):
        s=self.snapshot();s['funds'][0]['observations'][0]['evidence']['batch_id']='old'
        rows=product_references(s)
        self.assertIsNone(rows[0]['annual_fixed_fees_pct']);self.assertEqual(rows[0]['status'],'not_collected')
        s=self.snapshot();s['funds'][0]['source_conflicts']=[{'field':'management_pct'}]
        r=product_references(s)[0]
        self.assertIsNone(r['annual_fixed_fees_pct']);self.assertIn('冲突',r['purchase_fee'])
        s=self.snapshot();s['finished_at']='2026-10-12T04:01:00+00:00'
        self.assertTrue(all(r['status']=='not_collected' for r in product_references(s)))

    def test_fx_is_compounded_and_currency_direction_is_correct(self):
        self.assertAlmostEqual(rmb_return(4,-5),-1.2)
        self.assertAlmostEqual(rmb_return(4,5),9.2)
        self.assertEqual(rmb_return(0,0),0)
        with self.assertRaises(ValueError):rmb_return(float('nan'),0)
        with self.assertRaises(ValueError):rmb_return(4,-101)

    def test_v1_frozen_policy_stays_identical_and_corruption_stops_rendering(self):
        d=fixture();d['mainland_brief']=legacy(d['market_overview'],d['allocation_guidance'],d)
        d=json.loads(json.dumps(d));before=copy.deepcopy(d)
        with tempfile.TemporaryDirectory() as tmp:
            c=render_email_content(d,Path(tmp),'manual','2026-10-11')
            self.assertEqual(d,before)
            self.assertEqual(c['report_context']['mainland_brief']['structured_fact_hash'],d['mainland_brief']['structured_fact_hash'])
            self.assertNotIn('境外资产 · 大陆购买参考',c['body'])
            self.assertEqual(d['mainland_brief']['reference_rows'][1]['weight_pct'],40)
            d['mainland_brief']['reference_rows'][1]['weight_pct']=20
            with self.assertRaisesRegex(ValueError,'contradicts'):
                render_email_content(d,Path(tmp),'manual','2026-10-11')

    def test_historical_v2_freezes_products_and_respects_equity_gates(self):
        d=fixture();d['fund_purchase']=self.snapshot();d['mainland_brief']={'schema_version':'mainland-reference-v2'}
        b=build_brief(d['market_overview'],d['allocation_guidance'],d)
        self.assertEqual(sum(x['weight_pct'] for x in b['reference_rows']),100)
        self.assertEqual(b['equity_eligible_ids'],[])
        self.assertEqual(next(x['weight_pct'] for x in b['reference_rows'] if x['asset']=='foreign_bonds'),20)
        self.assertEqual(sum(w*b['stress_example']['asset_returns_pct'][key]/100 for key,_,w,_ in REFERENCE),-21)
        d['mainland_brief']=json.loads(json.dumps(b))
        with tempfile.TemporaryDirectory() as tmp:
            c=render_email_content(d,Path(tmp),'manual','2026-10-11')
            for k in ('body','html_body'):
                for value in ('007360','007361','0.65%','0.95%','-1.2%','-21%','研究候选'):
                    self.assertIn(value,c[k])
            d['fund_purchase']['funds'][0]['observations'][0]['observation']['management_pct']=0
            with self.assertRaisesRegex(ValueError,'contradicts'):
                render_email_content(d,Path(tmp),'manual','2026-10-11')

if __name__=='__main__':unittest.main()
