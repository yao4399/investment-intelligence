#!/usr/bin/env python3
"""Isolated ranking/digest regression; fixtures may be public snapshots, never live delivery state."""
import argparse
import datetime as dt
import json
import os
from pathlib import Path
import sys
import tempfile
from unittest import mock
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from index_valuation.signals import generate_signal_digest
from index_valuation.funds.rendering import render_funds
from scripts import send_index_valuation_digest as sender
from delivery_outbox import atomic_write_json


def validate(reports, snapshot_path, output):
    snapshot=json.loads(Path(snapshot_path).read_text())
    results=[]
    with tempfile.TemporaryDirectory(prefix='fund-integration-') as directory:
        root=Path(directory)
        for scope,slot in [('MORNING','morning'),('ALL','evening')]:
            baseline=root/(scope+'baseline');enhanced=root/(scope+'funds')
            with mock.patch.dict(os.environ,{'INDEX_FUNDS_ENABLED':'0'}):
                files=generate_signal_digest(str(reports),str(baseline),scope=scope)
            original=json.loads(Path(files['json']).read_text())
            with mock.patch.dict(os.environ,{'INDEX_FUNDS_ENABLED':'1'}),mock.patch('index_valuation.funds.service.refresh',return_value=snapshot):
                files=generate_signal_digest(str(reports),str(enhanced),scope=scope)
            digest=json.loads(Path(files['json']).read_text())
            assert original['top_opportunities']==digest['top_opportunities']
            assert '基金购买信息' in Path(files['markdown']).read_text()
            cfg=root/'mock-config.json';cfg.write_text('{"auto_send_enabled":true,"receiver_id":"isolated-test"}')
            content=[]
            for mode in ['ok','unavailable']:
                value=dict(digest,ai_commentary={'status':mode,'markdown':'模拟模型正文'})
                path=root/(scope+mode+'.json');path.write_text(json.dumps(value))
                state=root/(scope+mode+'-ledger.json')
                args=argparse.Namespace(digest=str(path),feishu_config=str(cfg),state=str(state),calendar_date='2026-10-07',delivery_slot=slot)
                simulated_now=dt.datetime.fromisoformat(snapshot['finished_at'])+dt.timedelta(minutes=1)
                with mock.patch.dict(os.environ,{'INDEX_FUNDS_ENABLED':'1'}),mock.patch.object(sender,'attach_funds'),mock.patch.object(sender,'fresh',return_value=True),mock.patch('index_valuation.funds.rendering.fresh',return_value=True),mock.patch('index_valuation.digest_outbox._now',return_value=simulated_now),mock.patch.object(sender,'send_feishu_notification',return_value={'mock':True}) as send:
                    first=sender._run(args);second=sender._run(args)
                    assert first==second==0 and send.call_count==1
                    body=send.call_args.args[2]
                    assert '基金' in body and '当前无法确认最省钱产品' in body
                    assert '| --- |' not in body and '**' not in body and '#' not in body
                    content.append(body)
                    atomic_write_json(Path(output)/(slot+'_'+mode+'_preview.json'),{'mock_only':True,'content':body,'chars':len(body),'lines':len(body.splitlines()),'bytes':len(body.encode()),'snapshot_id':snapshot['snapshot_id']})
            assert content[0]==content[1]
            results.append(dict(scope=scope,slot=slot,rankings_unchanged=True,ai_fallback_fund_text_identical=True,mock_sent=2,duplicate_sent=0,pending=0,failed=0,restart_dedup_ok=True))
    result=dict(schema_version='fund-integration-v1',mock_only=True,results=results)
    atomic_write_json(Path(output)/'integration.json',result)
    print(json.dumps(result,ensure_ascii=False,indent=2))

if __name__=='__main__':
    p=argparse.ArgumentParser(description=__doc__);p.add_argument('--reports',required=True);p.add_argument('--snapshot',required=True);p.add_argument('--output',required=True)
    a=p.parse_args();validate(a.reports,a.snapshot,a.output)
