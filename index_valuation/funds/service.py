"""Bounded refresh, immutable batch snapshots and strictly read-only queries."""
from __future__ import annotations
import copy
import fcntl
import json
import os
import signal
from pathlib import Path
import subprocess
import sys
import time
import uuid
from datetime import datetime, timezone
from delivery_outbox import atomic_write_json, atomic_write_text
from . import VERSION
from .registry import FUNDS, CHANNELS, UNIVERSE, VERSION as REGISTRY_VERSION, search
from .rules import FRESH_SECONDS, fresh, timestamp

SOURCE_SECONDS = 60
TOTAL_SECONDS = 180


def now(): return datetime.now(timezone.utc).isoformat()


def enabled(report_dir):
    override = os.environ.get('INDEX_FUNDS_ENABLED')
    if override is not None: return override == '1'
    config = Path(report_dir) / 'funds_config.json'
    try: return json.loads(config.read_text()).get('enabled') is True
    except (OSError, ValueError): return False


def root_for(report_dir): return Path(report_dir) / 'funds'


def coverage():
    return {key: {'name': name, 'codes': [f['code'] for f in FUNDS if f['index_id'] == key],
                  'gap': None if any(f['index_id'] == key for f in FUNDS) else '暂无已核验的同指数产品'}
            for key, name in UNIVERSE.items()}


def empty_option(fund):
    channels = ['securities'] if fund['instrument'] == 'etf' else ['alipay', 'cmb', 'broker_otc']
    return dict(fund, quality='unknown', purchase_status='unknown', observations=[],
                options=[dict(CHANNELS[c], channel_id=c, status='unknown', fee=None, daily_limit=None,
                              single_limit=None, personal_remaining=None, payment_limit=None,
                              sip_status='unknown', next_open_day=None, cutoff=None) for c in channels],
                transaction_notice='接受申请不等于确认；下一开放日、截止时间及节假日安排待核实',
                tracking_warning='基金存在费用、跟踪偏离；QDII另有汇率风险，不附用指数收益作为基金净收益预测')


def annual_conflicts(observations):
    """Compare only identical annual-fee fields; never reconcile unlike scopes."""
    found = []
    for field in ('management_pct', 'custody_pct', 'sales_service_pct'):
        values = [(o['provider'], o['observation'].get(field), o.get('evidence', {}).get('url'))
                  for o in observations if o.get('status') == 'observed'
                  and o.get('observation', {}).get(field) is not None]
        if len(values) >= 2 and max(v[1] for v in values) - min(v[1] for v in values) > 0.0001:
            found.append(dict(field=field, sources=[dict(provider=p, value=v, url=u) for p, v, u in values]))
    return found


def unavailable(error='基金购买信息本次不可用'):
    return dict(version=VERSION, snapshot_id=None, status='unavailable', finished_at=now(),
                funds=[empty_option(f) for f in FUNDS], error=error, source_health={},
                counts=dict(pool=len(FUNDS), public_observed=0, channel_verified=0,
                            sales_listed_funds=0, sales_listings=0,
                            unknown=len(FUNDS), suspended_verified=0, conflict=0),
                coverage=coverage())


def refresh(root, source_seconds=SOURCE_SECONDS, total_seconds=TOTAL_SECONDS):
    root = Path(root); root.mkdir(parents=True, exist_ok=True)
    with (root / 'refresh.lock').open('a') as lock:
        try: fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError: return unavailable('基金刷新已在运行，本次不复用旧批次')
        return _refresh(root, min(source_seconds, SOURCE_SECONDS), min(total_seconds, TOTAL_SECONDS))


def _refresh(root, source_seconds, total_seconds):
    started = time.monotonic(); batch = uuid.uuid4().hex
    snapshot = dict(version=VERSION, registry_version=REGISTRY_VERSION, snapshot_id=batch,
                    started_at=now(), status='running', source_health={}, funds=[],
                    budgets=dict(request_seconds=10, source_seconds=source_seconds, total_seconds=total_seconds, max_attempts=3, concurrency_per_source=3))
    atomic_write_json(root / 'progress.json', snapshot)
    groups = {'eastmoney': list(FUNDS),
              'cmf': [f for f in FUNDS if f['code'] in ('019547', '019548')],
              'efunds': [f for f in FUNDS if f['manager_url'] == 'https://www.efunds.com.cn/'],
              'chinaamc': [f for f in FUNDS if f['manager_url'] == 'https://www.chinaamc.com/'],
              'bosera': [f for f in FUNDS if f['manager_url'] == 'https://www.bosera.com/'],
              '99fund': [f for f in FUNDS if f['manager_url'] == 'https://www.99fund.com/']}
    processes = {}
    try:
        for source in groups:
            processes[source] = subprocess.Popen([sys.executable, '-m', 'index_valuation.funds', 'worker', '--source', source,
                                                  '--root', str(root.resolve()), '--batch', batch],
                                                 cwd=str(Path(__file__).resolve().parents[2]), stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, start_new_session=True)
        while processes:
            for source, proc in list(processes.items()):
                elapsed = time.monotonic() - started
                if proc.poll() is None and elapsed >= min(source_seconds, total_seconds):
                    try:
                        os.killpg(proc.pid, signal.SIGKILL)
                    except ProcessLookupError:
                        pass
                    proc.wait(timeout=5)
                    snapshot['source_health'][source] = {'status': 'timeout', 'error': 'hard_budget_exhausted'}
                elif proc.poll() is None: continue
                else: snapshot['source_health'][source] = {'status': 'completed' if proc.returncode == 0 else 'failed', 'returncode': proc.returncode}
                del processes[source]
            if processes: time.sleep(.05)
    finally:
        for proc in processes.values():
            if proc.poll() is None:
                try:
                    os.killpg(proc.pid, signal.SIGKILL)
                except ProcessLookupError:
                    pass
            proc.wait(timeout=5)
    prior = load_snapshot(root)
    for fund in FUNDS:
        row = empty_option(fund)
        for source, members in groups.items():
            if fund not in members: continue
            path = root / 'work' / batch / (source + '_' + fund['code'] + '.json')
            try: result = json.loads(path.read_text())
            except (OSError, ValueError): result = dict(code=fund['code'], provider=source, status='failed', error='未在来源预算内完成')
            row['observations'].append(result)
        observed = [x for x in row['observations'] if x['status'] == 'observed']
        if observed:
            for observation in observed:
                full_name = observation['observation'].get('full_name') or observation['observation'].get('identity', {}).get('full_name')
                if full_name: row['full_name'] = full_name
                parsed = observation['observation']
                proof = parsed.get('sales_evidence') or observation['evidence']
                for channel_id in parsed.get('sales_agencies', []):
                    option = next((o for o in row['options'] if o['channel_id'] == channel_id), None)
                    if option is not None:
                        option['sales_listing'] = dict(provider=observation['provider'],
                                                       url=proof.get('url'), fetched_at=proof.get('fetched_at'),
                                                       sha256=proof.get('sha256'))
                        option['reason'] = ('管理人官网销售机构目录列出该机构；App内当前可申请状态、'
                                            '账户适用费率和额度仍须核实')
            row['quality'] = 'partial_public_reference'
            row['last_observed_at'] = max(x['evidence']['fetched_at'] for x in observed)
            row['source_conflicts'] = annual_conflicts(observed)
            if row['source_conflicts']:
                row['quality'] = 'source_conflict'
        else:
            old = next((f for f in prior.get('funds', []) if f['code'] == fund['code']), {})
            row['last_known'] = old.get('last_known') or {k: old[k] for k in ('observations', 'last_observed_at') if k in old}
        # Public manager/aggregate pages do not close the user-channel evidence gap.
        row['last_verified_at'] = None
        snapshot['funds'].append(row)
    success = sum(f['quality'] in ('partial_public_reference', 'source_conflict') for f in snapshot['funds'])
    conflicts = sum(f['quality'] == 'source_conflict' for f in snapshot['funds'])
    sales_listed_funds = sum(any(o.get('sales_listing') for o in f['options']) for f in snapshot['funds'])
    sales_listings = sum(bool(o.get('sales_listing')) for f in snapshot['funds'] for o in f['options'])
    for source in groups:
        results = [o for f in snapshot['funds'] for o in f['observations'] if o['provider'] == source]
        snapshot['source_health'][source].update(observed=sum(o['status'] == 'observed' for o in results), failed=sum(o['status'] != 'observed' for o in results))
    snapshot.update(status='partial' if success else 'unavailable', finished_at=now(), elapsed_seconds=round(time.monotonic()-started, 3),
                    counts=dict(pool=len(FUNDS), public_observed=success, channel_verified=0,
                                sales_listed_funds=sales_listed_funds, sales_listings=sales_listings,
                                unknown=len(FUNDS), suspended_verified=0, conflict=conflicts),
                    coverage=coverage(),
                    channel_availability={key: dict(value, verified_fields=0, required_fields=4) for key, value in CHANNELS.items()})
    atomic_write_json(root / 'snapshots' / (batch + '.json'), snapshot)
    atomic_write_json(root / 'latest.json', snapshot)
    atomic_write_json(root / 'progress.json', {k: v for k, v in snapshot.items() if k != 'funds'})
    from .rendering import render_snapshot_html, render_funds
    atomic_write_text(root / 'latest.html', render_snapshot_html(snapshot))
    atomic_write_text(root / 'latest.md', render_funds({'fund_purchase': snapshot, 'top_opportunities': [{'index_id': k, 'name': v} for k,v in UNIVERSE.items()]}))
    return snapshot


def load_snapshot(root, known_at=None):
    root = Path(root)
    try:
        if known_at:
            cutoff = timestamp(known_at)
            candidates = []
            for path in (root / 'snapshots').glob('*.json'):
                value = json.loads(path.read_text())
                if timestamp(value['finished_at']) <= cutoff: candidates.append(value)
            return max(candidates, key=lambda x: x['finished_at']) if candidates else {}
        return json.loads((root / 'latest.json').read_text())
    except (OSError, ValueError, KeyError): return {}


def query(root, query='', index_id=None, code=None, channel=None, known_at=None, amount=None, holding_days=180):
    if known_at: timestamp(known_at)
    snapshot = load_snapshot(root, known_at)
    permitted = {f['code'] for f in search(query, index_id)}
    rows = copy.deepcopy(snapshot.get('funds', []) if snapshot else ([] if known_at else [empty_option(f) for f in FUNDS]))
    rows = [f for f in rows if f['code'] in permitted and (not code or f['code'] == code)]
    for row in rows:
        if channel: row['options'] = [o for o in row['options'] if o['channel_id'] == channel]
        for obs in row.get('observations', []):
            obs['fresh_for_display'] = fresh(obs.get('evidence', {}), snapshot.get('snapshot_id'))
            if amount is not None and obs.get('status') == 'observed':
                from .fees import public_scenario
                obs['public_scenario'] = public_scenario(obs['observation'], amount, holding_days)
    return dict(snapshot_id=snapshot.get('snapshot_id'), status=snapshot.get('status', 'unavailable'),
                finished_at=snapshot.get('finished_at'), source_health=snapshot.get('source_health', {}),
                funds=rows, notice='公开上限不是本人今日剩余额度；不得跨渠道相加；渠道待核实不代表可买',
                progress=_progress(root))


def _progress(root):
    try: return json.loads((Path(root)/'progress.json').read_text())
    except (OSError, ValueError): return {'status': 'not_started'}


def attach(digest, report_dir):
    if not enabled(report_dir): return
    try: snapshot = refresh(root_for(report_dir))
    except Exception as exc: snapshot = unavailable(type(exc).__name__ + ': ' + str(exc))
    digest['fund_purchase'] = snapshot
