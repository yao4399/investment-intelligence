#!/usr/bin/env python3
"""Explicit fund-only refresh. Does not touch index/monitor state or send messages."""
import argparse
import json
import sys
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from index_valuation.funds.service import refresh

if __name__ == '__main__':
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument('--root', required=True)
    args = p.parse_args()
    snapshot = refresh(Path(args.root))
    print(json.dumps({k: snapshot.get(k) for k in ('status', 'counts', 'snapshot_id', 'elapsed_seconds')}, ensure_ascii=False))
