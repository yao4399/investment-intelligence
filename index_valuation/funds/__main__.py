import argparse
import json
from pathlib import Path
from .service import refresh, query
from .providers import collect_source
from .registry import FUNDS


def main():
    p=argparse.ArgumentParser(description='基金购买信息：刷新为显式写任务，查询只读')
    p.add_argument('command', choices=['refresh','query','worker'])
    p.add_argument('--root', required=True)
    p.add_argument('--query', default='');p.add_argument('--channel');p.add_argument('--known-at')
    p.add_argument('--source', choices=['eastmoney','cmf','efunds','chinaamc','bosera','99fund','10jqka']);p.add_argument('--batch')
    args=p.parse_args()
    if args.command=='worker':
        funds=[f for f in FUNDS if (args.source in ('eastmoney','10jqka') or
               args.source=='cmf' and f['code'] in ('019547','019548') or
               args.source=='efunds' and f['manager_url']=='https://www.efunds.com.cn/' or
               args.source=='chinaamc' and f['manager_url']=='https://www.chinaamc.com/' or
               args.source=='bosera' and f['manager_url']=='https://www.bosera.com/' or
               args.source=='99fund' and f['manager_url']=='https://www.99fund.com/')]
        collect_source(args.source, funds, args.root, args.batch)
        return
    result=refresh(Path(args.root)) if args.command=='refresh' else query(Path(args.root), args.query, channel=args.channel,known_at=args.known_at)
    print(json.dumps({k:v for k,v in result.items() if k!='funds'} if args.command=='refresh' else result, ensure_ascii=False,indent=2))

if __name__=='__main__':main()
