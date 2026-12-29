import argparse
from contextlib import redirect_stderr
import json
from pathlib import Path
import sys

from .report import render
from .service import add_manual,assess,feedback,purge_legacy_noise,scan,status,sync_seeds
from .storage import BusyError,Store,atomic


def main():
    p=argparse.ArgumentParser(description='独立博主发现交互 CLI（不触发发送；晚报邮件由独立脚本 run_author_evening.py 调度）')
    p.add_argument('--root',type=Path,default=Path.home()/'.investment_intelligence/author_discovery_runtime/data')
    p.add_argument('--service',type=Path,default=Path.home()/'.investment_intelligence')
    p.add_argument('action',choices=['init','scan','assess','render','add','feedback','cancel','purge'])
    p.add_argument('--value');p.add_argument('--key');p.add_argument('--limit',type=int,default=3)
    args=p.parse_args()
    if not 1<=args.limit<=10:p.error('limit须在1–10之间')
    # An output root inside monitored archives could corrupt checkpoints; forbid it.
    for protected in (args.service/'accounts',args.service/'index_valuation_runtime'):
        if args.root.resolve()==protected.resolve() or protected.resolve() in args.root.resolve().parents:
            p.error('发现数据不能写入现有监控或指数运行目录')
    store=Store(args.root)
    if args.action=='cancel':
        atomic(store.root/'cancel','stop');print('已请求停止，等待当前有界请求结束');return 0
    try:
        with store.lock():
            if args.action in ('scan','assess'):(store.root/'cancel').unlink(missing_ok=True)
            if args.action=='init':sync_seeds(store,args.service)
            elif args.action=='scan':scan(store,args.service)
            elif args.action=='assess':
                log=store.root/'deepseek.log'
                if log.exists() and log.stat().st_size>256*1024:log.replace(store.root/'deepseek.log.1')
                with log.open('a') as f,redirect_stderr(f):assess(store,args.service,args.limit)
            elif args.action=='add':add_manual(store,args.value or '')
            elif args.action=='feedback':feedback(store,args.key,args.value)
            elif args.action=='purge':
                n=purge_legacy_noise(store)
                status(store,'存量噪音清理完成：自动过滤%s名非投研/粉丝噪音账号'%n,stage='idle')
            render(store)
    except BusyError as e:print(str(e));return 2
    except Exception:
        # Do not log upstream payloads, cookies or credentials.
        status(store,'任务未完成，已保存进度；请查看来源覆盖或重试',stage='error');render(store)
        print('任务未完成，已保存独立进度');return 1
    print('博主发现内容已更新');return 0


if __name__=='__main__':sys.exit(main())
