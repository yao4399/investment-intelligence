#!/usr/bin/env python3
"""Independent nightly worker; parent imposes a hard wall-clock limit."""
import argparse
import os
from pathlib import Path
import subprocess
import sys
import traceback


def _rotate_log_in_place(path: Path, max_bytes: int = 512 * 1024, retain_bytes: int = 128 * 1024) -> None:
    try:
        size = path.stat().st_size
    except OSError:
        return
    if size <= max_bytes:
        return
    with path.open('rb') as src:
        src.seek(max(0, size - retain_bytes))
        tail = src.read()
    backup = path.with_name(path.name + '.1')
    backup.write_bytes(tail)
    try:
        os.chmod(backup, 0o600)
    except OSError:
        pass
    with path.open('r+b') as active:
        active.truncate(0)
        active.flush()
        os.fsync(active.fileno())


def main():
    p=argparse.ArgumentParser();p.add_argument('--worker',action='store_true');p.add_argument('--prepare-only',action='store_true')
    args=p.parse_args();service=Path.home()/'.investment_intelligence';runtime=service/'author_discovery_runtime'
    if not args.worker:
        for name in ('author_evening.out.log','author_evening.err.log'):
            _rotate_log_in_place(service/'logs'/name)
        command=[sys.executable,str(Path(__file__).resolve()),'--worker']+(['--prepare-only'] if args.prepare_only else [])
        try:return subprocess.run(command,cwd=str(runtime),timeout=1000,check=False).returncode
        except subprocess.TimeoutExpired:
            sys.path.insert(0,str(runtime))
            from author_discovery.storage import atomic,now
            atomic(runtime/'data/status.json',dict(message='晚报任务达到硬超时，已停止；发送账本保留待核实状态',stage='error',updated_at=now()))
            return 1
    sys.path.insert(0,str(runtime))
    from author_discovery.evening import run_nightly
    from author_discovery.storage import BusyError,atomic,now
    try:return run_nightly(runtime/'data',service,send=not args.prepare_only)
    except BusyError:return 75
    except Exception:
        traceback.print_exc(file=sys.stderr)
        atomic(runtime/'data/status.json',dict(message='晚报运行异常；请查看独立晚报目录及发送账本',stage='error',updated_at=now()))
        return 1


if __name__=='__main__':raise SystemExit(main())
