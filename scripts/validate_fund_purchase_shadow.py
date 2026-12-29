#!/usr/bin/env python3
"""Read a digest; simulate delivery in a disposable state directory, never send."""
import argparse
import datetime as dt
import json
import os
from pathlib import Path
import sys
import tempfile
from unittest import mock
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from delivery_outbox import atomic_write_json
from scripts import send_index_valuation_digest as sender
from index_valuation.funds.rendering import render_funds
from index_valuation.funds.service import enabled


def validate(digest_path, output, slot):
    digest_path, output = Path(digest_path), Path(output)
    digest = json.loads(digest_path.read_text())
    date = dt.datetime.now(dt.timezone(dt.timedelta(hours=8))).date().isoformat()
    with tempfile.TemporaryDirectory(prefix='fund-shadow-') as directory:
        root=Path(directory)
        local=root/'digest.json';local.write_text(json.dumps(digest,ensure_ascii=False))
        cfg=root/'feishu.json';cfg.write_text('{"auto_send_enabled":true,"receiver_id":"isolated-mock"}')
        args=argparse.Namespace(digest=str(local),feishu_config=str(cfg),state=str(root/'ledger.json'),calendar_date=date,delivery_slot=slot)
        with mock.patch.dict(os.environ,{'INDEX_FUNDS_ENABLED':'1'}), mock.patch.object(sender,'attach_funds'), mock.patch.object(sender,'send_feishu_notification',return_value={'mock':True}) as send:
            first=sender._run(args);second=sender._run(args)
            ledger=json.loads((root/'ledger.json').read_text())
        result={'schema_version':'fund-shadow-v1','date':date,'slot':slot,'checked_at':dt.datetime.now(dt.timezone.utc).isoformat(),
            'snapshot_id':digest.get('fund_purchase',{}).get('snapshot_id'),'fund_status':digest.get('fund_purchase',{}).get('status'),
            'mock_only':True,'first_result':first,'repeat_result':second,'mock_send_count':send.call_count,
            'restart_persistence_ok':send.call_count==1 and first==second==0,
            'delivery_health':ledger.get('delivery_health'),'fund_text_present':bool(render_funds(digest))}
        atomic_write_json(output/(date+'_'+slot+'.json'),result)
        return result

if __name__=='__main__':
    p=argparse.ArgumentParser(description=__doc__);p.add_argument('--digest',required=True);p.add_argument('--output',required=True);p.add_argument('--slot',choices=['morning','evening'],required=True)
    a=p.parse_args();print(json.dumps(validate(a.digest,a.output,a.slot),ensure_ascii=False))
