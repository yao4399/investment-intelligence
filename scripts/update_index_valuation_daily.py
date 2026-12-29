#!/usr/bin/env python3
"""Bounded, market-isolated updater used by both scheduled delivery slots.

One unreliable provider must not restart the entire 19-index download.  Each
market gets at most three bounded attempts.  Morning refreshes the just-closed
US market and reuses the latest *labelled* China close because A shares have not
opened yet; scheduled morning attempts resume across 08:00/10:00/12:00.
Evening refreshes all three market groups independently.
"""

import argparse
import datetime as dt
import json
import os
from pathlib import Path
import subprocess
import sys
import time
from typing import Dict, Optional
from zoneinfo import ZoneInfo

PROJECT_ROOT = Path(__file__).resolve().parents[1]
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from delivery_outbox import atomic_write_json


MARKETS = ("CN", "CN_BROAD", "US")
REPORT_SUFFIX = {"CN": "cn", "CN_BROAD": "cn_broad", "US": "us"}
RETRY_POLICY_VERSION = 'morning-publication-retry-v2'
MORNING_POLICY_VERSION = 'morning-ready-before-email-v1'
DEFERRED_EXIT = 76
EARLY_WAKE_GRACE_SECONDS = 60
from index_valuation.market_calendar import (
    VERSION as US_FRESHNESS_GATE_VERSION,
    CN_VERSION,
    calendar_coverage_status,
    latest_completed_cn_session,
    latest_completed_us_session,
)


def _now_shanghai() -> dt.datetime:
    return dt.datetime.now(ZoneInfo('Asia/Shanghai'))


def _expected_us_close_date(china_date: dt.date, at=None) -> str:
    return latest_completed_us_session(at or dt.datetime.combine(china_date, dt.time(8), ZoneInfo('Asia/Shanghai')))


def _expected_cn_close_date(china_date: dt.date, at=None) -> str:
    return latest_completed_cn_session(at or dt.datetime.combine(china_date, dt.time(8), ZoneInfo('Asia/Shanghai')))


def _latest_report_date(report_dir: Path, market: str) -> Optional[str]:
    paths = sorted(report_dir.glob("????-??-??_%s.json" % REPORT_SUFFIX[market]))
    if not paths:
        return None
    try:
        payload = json.loads(paths[-1].read_text(encoding="utf-8"))
        return str(payload.get("metadata", {}).get("report_date") or "") or None
    except (OSError, ValueError, TypeError):
        return None


def _previous_close(report_dir, market, day):
    from index_valuation.targets import CSI_SECTORS, CN_BROAD_INDICES
    targets = CN_BROAD_INDICES if market == 'CN_BROAD' else {'CSI_' + k: v for k, v in CSI_SECTORS.items()}
    path = report_dir / ("%s_%s.json" % (day, REPORT_SUFFIX[market]))
    try:
        report = json.loads(path.read_text(encoding="utf-8"))
        valid = day and report["metadata"]["report_date"] == day and report["metadata"]["market"] == market
        rows = report.get("sectors", []) if valid else []
        if not isinstance(rows, list):
            raise ValueError("invalid sectors")
    except (OSError, ValueError, TypeError, KeyError):
        valid, rows = False, []
    evidence = {}
    for candidate in sorted((report_dir / "collection_status").glob("*-evening.json"), reverse=True):
        try:
            record = json.loads(candidate.read_text(encoding="utf-8"))
            entry = record["markets"][market]
            if day and record.get("stage") in ("completed", "collection_completed") and entry.get("trade_date") == day:
                evidence = entry
                break
        except (OSError, ValueError, KeyError, TypeError, AttributeError):
            continue
    included = evidence.get("included_index_ids", list(targets))
    if evidence and evidence.get("status") not in ("updated", "partial_updated"):
        included = []
    sources, errors = {}, {}
    for key, target in targets.items():
        matches = [r for r in rows if isinstance(r, dict) and r.get("index_id") == key]
        error = evidence.get("index_errors", {}).get(key, {})
        if (len(matches) == 1 and matches[0].get("trade_date") == day and matches[0].get("market") == market
                and key in included and not error):
            sources[key] = matches[0].get("source") or path.name
        else:
            errors[key] = dict(name=target["sector"], user_reason=error.get("user_reason") or
                               "前收盘快照缺失、重复或交易日不符", source=error.get("source") or path.name)
    return dict(status="previous_close_market_not_open" if valid else "stale_previous_data",
                attempts=0, required_trade_date=day, trade_date=day if valid else None,
                reason="A股尚未开盘，使用最近有效收盘" if valid else "未取得所需交易日的前收盘",
                source=path.name, index_sources=sources, included_index_ids=sorted(sources),
                requested_count=len(targets), success_count=len(sources), missing_count=len(errors),
                index_errors=errors, degraded=bool(errors))


def _error_tail(completed: subprocess.CompletedProcess) -> str:
    text = (completed.stderr or completed.stdout or "").strip()
    return "\n".join(text.splitlines()[-8:])[-2000:]


def _universe(market):
    from index_valuation.targets import CSI_SECTORS, CN_BROAD_INDICES, US_INDICES
    return list(US_INDICES) if market == 'US' else list(CN_BROAD_INDICES) if market == 'CN_BROAD' else ['CSI_' + code for code in CSI_SECTORS]


def _write_status(path, payload):
    """Keep each slot's evidence; the evening run must not erase a morning failure."""
    started = dt.datetime.fromisoformat(payload['started_at']).astimezone(ZoneInfo('Asia/Shanghai'))
    slot = payload['delivery_slot']
    if slot not in {'morning', 'evening'}:
        raise ValueError('invalid collection status slot')
    archive = path.parent / 'collection_status' / (started.strftime('%Y-%m-%dT%H%M%S') + '-' + slot + '.json')
    atomic_write_json(archive, payload)
    atomic_write_json(path, payload)


def _read_batch(root, batch_id, market, required_date):
    """Only accept current-batch, hash-checked shards; cached reports are not proof."""
    import hashlib
    import pandas as pd
    from index_valuation.collection_reliability import canonical, VERSION
    accepted, errors = {}, {}
    for identity in _universe(market):
        path = root / (identity + '.json')
        if not path.exists():
            continue
        try:
            record = json.loads(path.read_text(encoding='utf-8'))
            if (record.get('batch_id') != batch_id or record.get('market') != market
                    or record.get('requested_id') != identity or record.get('schema_version') != VERSION):
                raise ValueError('batch identity mismatch')
            if record.get('status') != 'updated':
                errors[identity] = record['error']
                continue
            if record.get('csv') != identity + '.csv':
                raise ValueError('unexpected shard filename')
            payload = (root / record['csv']).read_bytes()
            if hashlib.sha256(payload).hexdigest() != record.get('sha256'):
                raise ValueError('shard hash mismatch')
            frame = pd.read_csv(root / record['csv'])
            ids = set(frame['index_id'].astype(str))
            dates = pd.to_datetime(frame['trade_date'], errors='raise')
            if (len(ids) != 1 or canonical(next(iter(ids))) != identity
                    or set(frame['market']) != {market} or record['index_id'] not in ids
                    or dates.max().strftime('%Y-%m-%d') != required_date
                    or record.get('trade_date') != required_date
                    or frame[['close', 'total_return_close']].isna().any().any()
                    or (frame[['close', 'total_return_close']] <= 0).any().any()):
                raise ValueError('shard date or identity invalid')
            accepted[identity] = frame
        except (OSError, ValueError, KeyError, TypeError) as exc:
            errors[identity] = {'category': 'checkpoint_invalid', 'retryable': False,
                'user_reason': '本批快照校验失败', 'message': str(exc)}
    return accepted, errors


def _collect_market(*, python_bin, runtime, market, years, attempts, timeout_seconds,
                    retry_delays, required_trade_date=None, publication_retry_delays=None,
                    on_progress=None, resume=None, require_complete=False):
    import uuid
    import pandas as pd
    from index_valuation.collection_reliability import classify_error, MissingData
    report_dir = runtime / 'reports/index_valuation'
    resume = resume or {}
    batch_id = resume.get('batch_id') or uuid.uuid4().hex
    if len(batch_id) != 32 or any(c not in '0123456789abcdef' for c in batch_id):
        raise ValueError('invalid collection batch id')
    batch_dir = report_dir / 'collection_batches' / batch_id
    batch_dir.mkdir(parents=True, exist_ok=True)
    env = dict(os.environ, INDEX_VALUATION_BATCH_DIR=str(batch_dir), INDEX_VALUATION_BATCH_ID=batch_id)
    requested = _universe(market)
    accepted, errors = _read_batch(batch_dir, batch_id, market, required_trade_date)
    remaining = [identity for identity in requested if identity not in accepted]
    history = list(resume.get('attempt_history', []))
    started = time.monotonic()
    offset = int(resume.get('attempts', 0))
    actual_attempts = offset
    stale_observed = False
    for attempt in range(offset + 1, offset + attempts + 1):
        if not remaining:
            break
        actual_attempts = attempt
        if on_progress:
            on_progress({'status': 'collecting', 'stage': 'collection', 'attempts': attempt,
                'requested_count': len(requested), 'success_count': len(accepted),
                'missing_count': len(requested) - len(accepted), 'index_errors': dict(errors),
                'attempt_history': list(history), 'batch_id': batch_id,
                'required_trade_date': required_trade_date,
                'trade_date': _latest_report_date(report_dir, market)})
        command = [python_bin, '-m', 'index_valuation', '--db', 'data/index_valuation/index_valuation.sqlite',
                   'collect', '--years', str(years), '--market', market, '--defer-report']
        if required_trade_date:
            command.extend(['--completed-through', required_trade_date])
        for identity in remaining:
            command.extend(['--only-index', identity])
        print('index valuation collect market=%s attempt=%d invocation_budget=%d missing=%d' % (market, attempt, attempts, len(remaining)), flush=True)
        try:
            completed = subprocess.run(command, cwd=str(runtime), text=True, stdout=subprocess.PIPE,
                stderr=subprocess.PIPE, timeout=timeout_seconds, check=False, env=env)
            if 'Traceback' in (completed.stderr or '') and completed.returncode in (0, 3):
                print(_error_tail(completed), file=sys.stderr, flush=True)
            failure = None
            if completed.returncode not in (0, 3):
                # Keep the traceback in logs, never in the customer summary.
                print(_error_tail(completed), file=sys.stderr, flush=True)
                failure = classify_error(RuntimeError(_error_tail(completed) or 'worker exited'))
                if failure['category'] == 'program_error' and not (completed.stderr or '').strip():
                    failure = classify_error(MissingData('采集进程未返回有效快照', 'network_connection', True))
            elif completed.returncode == 0:
                stale_observed = True  # A zero exit without verified shards is not freshness evidence.
        except subprocess.TimeoutExpired as exc:
            failure = classify_error(exc)
            print('index valuation market=%s hard timeout=%s' % (market, timeout_seconds), file=sys.stderr, flush=True)
        shards, diagnosed = _read_batch(batch_dir, batch_id, market, required_trade_date)
        accepted.update(shards)
        errors.update(diagnosed)
        for identity in remaining:
            if identity in accepted:
                errors.pop(identity, None)
            elif identity not in errors:
                errors[identity] = failure or classify_error(MissingData('采集结束但未返回本交易日数据', 'provider_lag', True))
        history.append({'attempt': attempt, 'success_count': len(accepted), 'errors': dict(errors)})
        remaining = [identity for identity in requested if identity not in accepted and errors.get(identity, {}).get('retryable')]
        if not remaining:
            break
        if attempt < offset + attempts:
            delay = retry_delays[min(attempt - 1, len(retry_delays) - 1)]
            publication_lag = any(errors[identity].get('category') == 'provider_lag' for identity in remaining)
            if publication_lag and publication_retry_delays:
                delay = max(delay, publication_retry_delays[min(attempt - 1, len(publication_retry_delays) - 1)])
            next_retry = dt.datetime.now(dt.timezone.utc) + dt.timedelta(seconds=delay)
            reason = 'provider_lag' if publication_lag else 'transient_failure'
            history[-1].update(retry_delay_seconds=delay, retry_reason=reason,
                               next_retry_at=next_retry.isoformat(timespec='seconds'))
            progress = {'status': 'waiting_provider' if publication_lag else 'retrying',
                'stage': 'waiting_retry', 'attempts': attempt, 'requested_count': len(requested),
                'success_count': len(accepted), 'missing_count': len(requested) - len(accepted),
                'index_errors': dict(errors), 'attempt_history': list(history), 'batch_id': batch_id,
                'required_trade_date': required_trade_date,
                'trade_date': _latest_report_date(report_dir, market),
                'next_retry_at': next_retry.isoformat(timespec='seconds'), 'retry_delay_seconds': delay}
            if on_progress:
                on_progress(progress)
            print('index valuation waiting market=%s reason=%s delay=%ss next=%s remaining=%s' %
                  (market, reason, delay, next_retry.isoformat(timespec='seconds'), ','.join(remaining)), flush=True)
            if delay:
                time.sleep(delay)
    base = {'attempts': actual_attempts, 'elapsed_seconds': round(time.monotonic() - started, 1),
            'batch_id': batch_id, 'requested_count': len(requested), 'success_count': len(accepted),
            'missing_count': len(requested) - len(accepted), 'index_errors': errors,
            'attempt_history': history, 'required_trade_date': required_trade_date,
            'last_known_trade_date': _latest_report_date(report_dir, market), 'stage': 'collection'}
    if not accepted:
        return dict(base, status='stale_previous_data' if stale_observed and base['last_known_trade_date'] else 'failed_previous_data' if base['last_known_trade_date'] else 'unavailable',
                    trade_date=base['last_known_trade_date'], error='；'.join(sorted({e['user_reason'] for e in errors.values()})))
    if require_complete and len(accepted) != len(requested):
        return dict(base, status='awaiting_publication', trade_date=base['last_known_trade_date'],
                    included_index_ids=sorted(accepted), error='美股三项尚未补齐，等待后续采集')
    from delivery_outbox import atomic_write_text
    aggregate = batch_dir / 'accepted.csv'
    combined = pd.concat(list(accepted.values()), ignore_index=True)
    atomic_write_text(aggregate, combined.to_csv(index=False))
    ids = sorted(combined['index_id'].unique())
    command = [python_bin, '-m', 'index_valuation', '--db', 'data/index_valuation/index_valuation.sqlite',
               'update', '--input', str(aggregate), '--market', market, '--output', 'reports/index_valuation',
               '--completed-through', required_trade_date]
    for identity in ids:
        command.extend(['--index-id', identity])
    exact = report_dir / (required_trade_date + '_' + REPORT_SUFFIX[market] + '.json')
    before = exact.stat().st_mtime_ns if exact.exists() else None
    try:
        completed = subprocess.run(command, cwd=str(runtime), text=True, stdout=subprocess.PIPE,
            stderr=subprocess.PIPE, timeout=timeout_seconds, check=False)
        if completed.returncode:
            print(_error_tail(completed), file=sys.stderr, flush=True)
            raise RuntimeError('报告计算进程异常退出')
        report = json.loads(exact.read_text(encoding='utf-8'))
        if (exact.stat().st_mtime_ns == before or report['metadata']['report_date'] != required_trade_date
                or report['metadata']['market'] != market or {x['index_id'] for x in report['sectors']} != set(ids)):
            raise ValueError('报告与本批有效指数快照不一致')
    except (OSError, ValueError, KeyError, RuntimeError, subprocess.TimeoutExpired) as exc:
        return dict(base, status='calculation_failed', trade_date=base['last_known_trade_date'], stage='calculation',
                    error='行情已获取，报告计算未完成：' + type(exc).__name__)
    return dict(base, status='partial_updated' if errors else 'updated', trade_date=required_trade_date,
                included_index_ids=ids, stage='completed', elapsed_seconds=round(time.monotonic() - started, 1))


def main(argv=None) -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--slot", choices=("morning", "evening"), required=True)
    parser.add_argument("--runtime", required=True)
    parser.add_argument("--python-bin", default=sys.executable)
    parser.add_argument("--deepseek-config")
    parser.add_argument("--scheduled-morning", action="store_true",
                        help="Persist up to three morning attempts across 08:00/10:00/12:00 wakeups")
    args = parser.parse_args(argv)

    runtime = Path(args.runtime).expanduser().resolve()
    import fcntl
    runtime.mkdir(parents=True, exist_ok=True)
    with (runtime / '.index_collection.lock').open('a') as lock_handle:
        try:
            fcntl.flock(lock_handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            print('index valuation update already running', file=sys.stderr)
            return 75
        try:
            return _run_update(args, runtime)
        except Exception:
            import traceback
            traceback.print_exc()
            status_path = runtime / 'reports/index_valuation/latest_collection_status.json'
            try:
                status = json.loads(status_path.read_text())
            except (OSError, ValueError):
                status = {'started_at': dt.datetime.now().astimezone().isoformat(), 'delivery_slot': args.slot}
            status.update(stage='program_error', summary='更新程序异常；已取得的数据保留，未发送旧榜单')
            _write_status(status_path, status)
            return 1


def _run_update(args, runtime):
    report_dir = runtime / "reports" / "index_valuation"
    report_dir.mkdir(parents=True, exist_ok=True)
    attempts = max(1, min(3, int(os.environ.get("INDEX_VALUATION_COLLECT_ATTEMPTS", "3"))))
    timeout_seconds = max(30, min(300, int(os.environ.get("INDEX_VALUATION_MARKET_TIMEOUT", "150"))))
    years = max(1, min(5, int(os.environ.get("INDEX_VALUATION_DAILY_YEARS", "2"))))
    retry_delays = tuple(
        max(0, int(value))
        for value in os.environ.get("INDEX_VALUATION_RETRY_DELAYS", "5,15").split(",")
        if value.strip()
    ) or (5, 15)
    publication_retry_delays = tuple(max(0, min(1800, int(value))) for value in
        os.environ.get('INDEX_VALUATION_PUBLICATION_RETRY_DELAYS', '600,1200').split(',') if value.strip()) or (600, 1200)

    now = _now_shanghai()
    started_at = now
    scheduled = args.slot == 'morning' and args.scheduled_morning
    morning_path = report_dir / 'morning_refresh_state.json'
    morning = {}
    if scheduled:
        if morning_path.exists():
            morning = json.loads(morning_path.read_text(encoding='utf-8'))
        if morning.get('calendar_date') != now.date().isoformat():
            morning = {}
        if morning:
            if morning.get('policy_version') != MORNING_POLICY_VERSION:
                raise ValueError('unknown morning publication policy')
            started_at = dt.datetime.fromisoformat(morning['started_at'])
            if morning.get('stage') == 'completed':
                # The sender's same-day ledger makes later wakeups no-ops.
                return 0
            if morning.get('stage') == 'awaiting_evening':
                return DEFERRED_EXIT
            next_at = morning.get('next_retry_at')
            if next_at and now + dt.timedelta(seconds=EARLY_WAKE_GRACE_SECONDS) < dt.datetime.fromisoformat(next_at):
                return DEFERRED_EXIT
            prior_us = morning.get('us', {})
            if int(prior_us.get('attempts', 0)) >= attempts:
                batch_id = prior_us.get('batch_id', '')
                if len(batch_id) != 32 or any(c not in '0123456789abcdef' for c in batch_id):
                    raise ValueError('invalid morning batch id')
                shards, _ = _read_batch(report_dir / 'collection_batches' / batch_id,
                                        batch_id, 'US', prior_us.get('required_trade_date'))
                if len(shards) != len(_universe('US')):
                    morning.update(stage='awaiting_evening', next_retry_at=None)
                    atomic_write_json(morning_path, morning)
                    _write_status(report_dir / 'latest_collection_status.json', {
                        'schema_version': 'collection-status-v3',
                        'started_at': morning['started_at'], 'delivery_slot': 'morning',
                        'morning_publication_policy': MORNING_POLICY_VERSION,
                        'stage': 'awaiting_evening', 'next_retry_at': None,
                        'summary': '早间采集次数已用尽，重启后仍未补齐；等待20:00全市场更新',
                        'markets': {'US': dict(prior_us, status='awaiting_publication',
                                              success_count=len(shards), missing_count=3-len(shards))}})
                    return DEFERRED_EXIT
        else:
            morning = {'policy_version': MORNING_POLICY_VERSION,
                       'calendar_date': now.date().isoformat(),
                       'started_at': started_at.isoformat(timespec='microseconds'), 'us': {}}
        atomic_write_json(morning_path, morning)
    manifest_path = report_dir / 'latest_collection_status.json'
    _write_status(manifest_path, {'schema_version': 'collection-status-v3',
        'started_at': started_at.isoformat(timespec='seconds'), 'delivery_slot': args.slot,
        'stage': 'collecting', 'summary': '正在按交易日分市场采集', 'markets': {}})
    china_date = started_at.astimezone(ZoneInfo('Asia/Shanghai')).date()
    statuses: Dict[str, Dict[str, object]] = {}
    cn_reference_at = (
        dt.datetime.combine(china_date, dt.time(8, 0), ZoneInfo('Asia/Shanghai'))
        if args.slot == 'morning'
        else started_at
    )
    try:
        required_cn_date = _expected_cn_close_date(china_date, cn_reference_at)
    except ValueError:
        required_cn_date = None
    if args.slot == "morning":
        for market in ("CN", "CN_BROAD"):
            statuses[market] = _previous_close(report_dir, market, required_cn_date)
        attempted_markets = ("US",)
        scope = "MORNING"
    else:
        attempted_markets = MARKETS
        scope = "ALL"

    try:
        required_us_date = _expected_us_close_date(china_date, started_at)
    except ValueError as exc:
        required_us_date = None
        statuses["US"] = {"status": "unavailable", "error": str(exc), "attempts": 0}
    for market in attempted_markets:
        if market == "US" and required_us_date is None:
            continue
        if market in {"CN", "CN_BROAD"} and required_cn_date is None:
            statuses[market] = {"status": "unavailable", "error": "A股交易日历证据缺失", "attempts": 0}
            continue
        def progress(value):
            statuses[market] = value
            if scheduled:
                # Reserve the attempt before starting its subprocess. Restarting
                # cannot reset the daily budget or forget already saved shards.
                morning.update(us=value, stage='collecting', next_retry_at=None)
                atomic_write_json(morning_path, morning)
            waiting = value['status'] == 'waiting_provider'
            label = {'US': '美股', 'CN': 'A股行业', 'CN_BROAD': 'A股宽基'}[market]
            summary = '正在采集%s收盘数据（第%d/%d次），已完成%d/%d项' % (
                label, value['attempts'], attempts, value['success_count'], value['requested_count'])
            if value.get('next_retry_at'):
                retry_at = dt.datetime.fromisoformat(value['next_retry_at']).astimezone(ZoneInfo('Asia/Shanghai'))
                summary = '%s%s，已完成%d/%d项；预计北京时间%s再次采集（第%d/%d次）' % (
                    label, '收盘数据发布延迟' if waiting else '部分数据暂未获取',
                    value['success_count'], value['requested_count'], retry_at.strftime('%H:%M:%S'), value['attempts'] + 1, attempts)
            _write_status(manifest_path, {'schema_version': 'collection-status-v3',
                'retry_policy_version': RETRY_POLICY_VERSION,
                'started_at': started_at.isoformat(timespec='seconds'), 'delivery_slot': args.slot,
                'stage': 'collecting' if value['status'] == 'collecting' else 'waiting_provider' if waiting else 'retrying',
                'summary': summary,
                'markets': statuses})
        statuses[market] = _collect_market(
            python_bin=args.python_bin,
            runtime=runtime,
            market=market,
            years=years,
            attempts=1 if scheduled else attempts,
            timeout_seconds=timeout_seconds,
            retry_delays=retry_delays,
            publication_retry_delays=publication_retry_delays if args.slot == 'morning' and market == 'US' else None,
            on_progress=progress,
            required_trade_date=required_us_date if market == 'US' else required_cn_date,
            resume=morning.get('us') if scheduled else None,
            require_complete=scheduled,
        )
        if scheduled:
            morning.update(us=statuses[market], stage='collected', next_retry_at=None)
            atomic_write_json(morning_path, morning)
        _write_status(manifest_path, {'schema_version': 'collection-status-v3',
            'started_at': started_at.isoformat(timespec='seconds'), 'delivery_slot': args.slot,
            'stage': 'collecting', 'summary': '正在采集，已完成%s市场' % market, 'markets': statuses})

    from index_valuation.market_calendar import session_context
    for market, status in statuses.items():
        try:
            status['session_context'] = session_context(started_at, market)
        except ValueError:
            status['session_context'] = {'state': 'calendar_unavailable', 'label': '交易日历证据缺失，不推测交易日'}
    fresh_count = sum(1 for market in attempted_markets if statuses[market]["status"] in {"updated", "partial_updated"})
    manifest = {
        "schema_version": "collection-status-v3",
        "us_freshness_gate_version": US_FRESHNESS_GATE_VERSION,
        "required_us_trade_date": required_us_date,
        "required_cn_trade_date": required_cn_date,
        "cn_freshness_gate_version": CN_VERSION,
        "calendar_coverage": {
            "US": calendar_coverage_status(started_at, "US"),
            "CN": calendar_coverage_status(started_at, "CN"),
        },
        "delivery_slot": args.slot,
        "started_at": started_at.isoformat(timespec="seconds"),
        "finished_at": dt.datetime.now().astimezone().isoformat(timespec="seconds"),
        "daily_lookback_years": years,
        "max_attempts_per_market": attempts,
        "retry_policy_version": RETRY_POLICY_VERSION,
        "morning_publication_retry_delays_seconds": list(publication_retry_delays),
        "market_timeout_seconds": timeout_seconds,
        "markets": statuses,
    }
    if scheduled:
        manifest['morning_publication_policy'] = MORNING_POLICY_VERSION
    manifest_path = report_dir / "latest_collection_status.json"
    missing = sum(int(v.get('missing_count', 0)) for v in statuses.values())
    manifest['run_id'] = started_at.isoformat(timespec='microseconds')
    manifest['stage'] = 'collection_completed' if fresh_count else 'no_fresh_data'
    manifest['summary'] = ('部分数据已更新，%d项未获取' % missing if missing else '数据采集完成') if fresh_count else '本次未获取有效新数据；未使用旧榜单'
    calculations_failed = [m for m, s in statuses.items() if s.get('status') == 'calculation_failed']
    if calculations_failed:
        manifest['summary'] = ('部分报告已更新；' if fresh_count else '行情已获取，未形成新报告；') + '、'.join(calculations_failed) + '报告计算异常'
    _write_status(manifest_path, manifest)

    if scheduled and statuses.get('US', {}).get('status') != 'updated':
        us = statuses.get('US', {})
        if (us.get('status') in {'calculation_failed', 'unavailable'}
                or any(error.get('category') == 'program_error' for error in us.get('index_errors', {}).values())):
            manifest.update(stage='program_error', summary='早间采集或计算程序异常，请检查；未发送旧榜单')
            morning.update(stage='program_error', next_retry_at=None, us=us)
            atomic_write_json(morning_path, morning)
            _write_status(manifest_path, manifest)
            return 1
        later = [now.replace(hour=hour, minute=0, second=0, microsecond=0)
                 for hour in (10, 12) if now.hour < hour]
        next_at = later[0].isoformat() if later and int(us.get('attempts', 0)) < attempts else None
        summary = ('早间数据尚未补齐，暂缓邮件；北京时间%s继续采集' %
                   dt.datetime.fromisoformat(next_at).strftime('%H:%M') if next_at else
                   '早间数据未补齐，本期暂缓邮件；20:00全市场更新继续处理')
        manifest.update(stage='waiting_publication' if next_at else 'awaiting_evening',
                        summary=summary, next_retry_at=next_at)
        morning.update(stage=manifest['stage'], next_retry_at=next_at, us=us)
        atomic_write_json(morning_path, morning)
        _write_status(manifest_path, manifest)
        print(json.dumps({'email_deferred': True, 'summary': summary}, ensure_ascii=False))
        return DEFERRED_EXIT

    if fresh_count == 0:
        print("no attempted market was refreshed; refusing to send stale-only digest", file=sys.stderr)
        return 1

    # Auxiliary rates have their own bounded failure state; they never invalidate
    # a successfully refreshed equity market or silently reuse an old curve.
    from index_valuation.mainland_brief import collect_macro, sealed, MACRO_VERSION
    try:
        manifest['mainland_macro'] = collect_macro(dt.datetime.now(dt.timezone.utc))
    except Exception as exc:
        manifest['mainland_macro'] = sealed({'schema_version': MACRO_VERSION,
            'cn_treasury': {'status': 'internal_error', 'detail': type(exc).__name__}})
    _write_status(manifest_path, manifest)
    signal_command = [
        args.python_bin,
        "-m",
        "index_valuation",
        "signals",
        "--reports",
        "reports/index_valuation",
        "--output",
        "reports/index_valuation",
        "--scope",
        scope,
        "--collection-status",
        str(manifest_path),
    ]
    if args.deepseek_config:
        signal_command.extend(("--deepseek-config", args.deepseek_config))
    try:
        # Top5 explanation + bounded fund refresh + allocation thinking worker
        # need their own budgets; do not kill a healthy allocation at the old limit.
        completed = subprocess.run(signal_command, cwd=str(runtime), check=False, timeout=360)
    except (OSError, subprocess.TimeoutExpired) as exc:
        print('signal generation failed: ' + type(exc).__name__, file=sys.stderr)
        completed = subprocess.CompletedProcess(signal_command, 1)
    if completed.returncode == 0:
        from index_valuation.funds.service import enabled as funds_enabled
        if funds_enabled(report_dir):
            digest_name = 'latest_signals_morning.json' if args.slot == 'morning' else 'latest_signals.json'
            try:
                # Disposable mock delivery state; no production ledger or API calls.
                subprocess.run([args.python_bin, str(runtime / 'scripts/validate_fund_purchase_shadow.py'),
                    '--digest', str(report_dir / digest_name), '--output', str(report_dir / 'fund_shadow'),
                    '--slot', args.slot], cwd=str(runtime), timeout=30, check=False)
            except (OSError, subprocess.TimeoutExpired) as exc:
                print('fund shadow validation failed: ' + str(exc), file=sys.stderr)
    manifest['stage'] = 'completed' if completed.returncode == 0 else 'signals_failed'
    if completed.returncode:
        manifest['summary'] = '行情已获取，综述与报告生成异常；未发送邮件'
    _write_status(manifest_path, manifest)
    if scheduled:
        morning.update(stage=manifest['stage'], next_retry_at=None)
        atomic_write_json(morning_path, morning)
    print(json.dumps({'update_summary': manifest['summary'], 'stage': manifest['stage']}, ensure_ascii=False))
    return completed.returncode


if __name__ == "__main__":
    raise SystemExit(main())
