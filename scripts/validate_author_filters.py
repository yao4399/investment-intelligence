#!/usr/bin/env python3
"""Read-only audit of earlier delivered author recommendations under current policy."""
import argparse
import json
from pathlib import Path
import sqlite3
import sys
sys.path.insert(0,str(Path(__file__).resolve().parents[1]))
from author_discovery.policy import configured,name_key,subject_reason,VERSION


def main():
    p=argparse.ArgumentParser();p.add_argument('--service',type=Path,required=True);p.add_argument('--output',type=Path,required=True);a=p.parse_args()
    root=a.service/'author_discovery_runtime/data';ledger=json.loads((root/'evening_email_state.json').read_text())
    tracked=configured(a.service);seen=set();seen_names=set();rows=[]
    with sqlite3.connect((root/'discovery.sqlite').resolve().as_uri()+'?mode=ro',uri=True) as c:
        for batch,item in sorted(ledger.get('outbox',{}).items()):
            if item['state'] not in ('sent','sending','delivery_unknown'):continue
            for row in (item.get('report_context') or {}).get('rows',[]):
                author=row['author'];key=author['key'];n=name_key(author['name'])
                current=c.execute('SELECT payload FROM author WHERE key=?',(key,)).fetchone()
                current=json.loads(current[0]) if current else author
                posts=[json.loads(x[0]) for x in c.execute('SELECT payload FROM post WHERE key=?',(key,))]
                reasons=[]
                if key in seen or (n and n in seen_names):reasons.append('重复推荐博主')
                if key in tracked[0] or (n and n in tracked[1]) or current.get('monitored') or current.get('seed'):reasons.append('已有监控博主')
                topic=subject_reason(current,posts)
                if topic:reasons.append(topic)
                rows.append(dict(batch=batch,key=key,name=author['name'],reasons=reasons))
                seen.add(key)
                if n:seen_names.add(n)
    a.output.mkdir(parents=True,exist_ok=True)
    summary=dict(policy_version=VERSION,delivered_rows=len(rows),flagged_rows=sum(bool(r['reasons']) for r in rows),rows=rows)
    (a.output/'historical_audit.json').write_text(json.dumps(summary,ensure_ascii=False,indent=2))
    (a.output/'historical_audit.md').write_text('# 历史推送只读复核\n\n|批次|博主|新规则拦截原因|\n|---|---|---|\n'+'\n'.join('|%s|%s|%s|'%(r['batch'],r['name'],'；'.join(r['reasons']) or '无已知硬过滤原因') for r in rows)+'\n')
    print('Reviewed %s frozen rows; flagged %s.'%(len(rows),summary['flagged_rows']))


if __name__=='__main__':main()
