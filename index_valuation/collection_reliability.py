"""Structured collection evidence. Successful shards survive a worker/process timeout."""
import hashlib
import json
import os
from pathlib import Path
import time
from concurrent.futures import ThreadPoolExecutor

from delivery_outbox import atomic_write_json, atomic_write_text

VERSION = 'collection-reliability-v1'


class MissingData(ValueError):
    def __init__(self, message, category='provider_missing', retryable=False, source_errors=None):
        super().__init__(message)
        self.category, self.retryable = category, retryable
        self.source_errors = source_errors


class CollectionUnavailable(ValueError):
    def __init__(self, diagnostics):
        self.diagnostics = diagnostics
        errors = diagnostics.get('errors', [])
        super().__init__('; '.join(x['message'] for x in errors) or 'no usable provider observations')


def classify_error(exc):
    text = str(exc)
    name = type(exc).__name__
    low = (name + ' ' + text).lower()
    if isinstance(exc, MissingData):
        category, retryable = exc.category, exc.retryable
    elif 'failed to resolve' in low or 'nameresolution' in low or 'getaddrinfo' in low:
        category, retryable = 'network_dns', True
    elif 'proxyerror' in low or 'unable to connect to proxy' in low:
        category, retryable = 'network_proxy', True
    elif 'timeout' in low or 'timed out' in low:
        category, retryable = 'network_timeout', True
    elif getattr(getattr(exc, 'response', None), 'status_code', None) == 429 or '429 client error' in low:
        category, retryable = 'provider_rate_limit', True
    elif 'ssl' in low or 'connection' in low or 'incompleteread' in low or 'remotedisconnected' in low:
        category, retryable = 'network_connection', True
    elif name in {'KeyError', 'JSONDecodeError', 'ParseError', 'ParserError'} or 'payload' in low or 'schema' in low or 'format changed' in low:
        category, retryable = 'provider_schema', False
    elif 'http' in low:
        category, retryable = 'provider_http', True
    else:
        category, retryable = 'program_error', False
    labels = {'network_dns':'网络域名解析失败', 'network_proxy':'代理连接失败', 'network_timeout':'数据请求超时',
              'network_connection':'网络连接中断', 'provider_rate_limit':'数据源限流', 'provider_schema':'数据源格式变化',
              'provider_http':'数据源请求失败', 'provider_missing':'数据源暂未提供数据', 'provider_lag':'数据源更新滞后',
              'program_error':'程序执行异常', 'collection_budget':'本批采集时间预算不足'}
    # Provider details stay in developer logs; user text contains no credentials or traceback.
    message = text[:350] if isinstance(exc, MissingData) else labels.get(category, category)
    result = {'category': category, 'retryable': retryable, 'error_type': name,
              'message': message, 'user_reason': labels.get(category, category)}
    if isinstance(exc, MissingData) and exc.source_errors:
        result.update(source_errors=exc.source_errors, user_reason=message)
    return result


def canonical(index_id):
    return index_id.replace('CSI_EW_', 'CSI_', 1)


def display_name(index_id):
    from .targets import US_INDICES, CN_BROAD_INDICES, CSI_SECTORS
    identity = canonical(index_id)
    target = US_INDICES.get(identity) or CN_BROAD_INDICES.get(identity) or CSI_SECTORS.get(identity.removeprefix('CSI_'))
    return target['sector'] if target else identity


def checkpoint(market, requested_id, frame=None, error=None):
    directory = os.environ.get('INDEX_VALUATION_BATCH_DIR')
    if not directory:
        return
    root = Path(directory)
    root.mkdir(parents=True, exist_ok=True)
    identity = canonical(requested_id)
    if not identity.replace('_', '').isalnum():
        raise ValueError('invalid checkpoint identity')
    path = root / (identity + '.json')
    prior = json.loads(path.read_text()) if path.exists() else {}
    record = {'schema_version': VERSION, 'market': market, 'requested_id': identity,
              'batch_id': os.environ.get('INDEX_VALUATION_BATCH_ID'), 'updated_at': time.time(),
              'history': prior.get('history', [])[-8:]}
    if prior.get('error'):
        record['history'].append(prior['error'])
    if error:
        # A successful sibling/earlier attempt is never overwritten by a failed attempt.
        if prior.get('status') == 'updated':
            return
        record.update(status='unavailable' if error['category'] != 'program_error' else 'failed', error=error)
    else:
        payload = frame.to_csv(index=False)
        filename = identity + '.csv'
        atomic_write_text(root / filename, payload)
        record.update(status='updated', index_id=str(frame.iloc[-1]['index_id']),
                      trade_date=frame['trade_date'].max().strftime('%Y-%m-%d'),
                      csv=filename, sha256=hashlib.sha256(payload.encode()).hexdigest())
        if frame.attrs.get('provider_evidence'):
            record['provider_evidence'] = frame.attrs['provider_evidence']
    atomic_write_json(path, record)


def collect_group(market, entries, worker, id_for, stamp, completed_through=None):
    import pandas as pd
    entries = list(entries)
    started = time.monotonic()
    diagnostics = {'schema_version': VERSION, 'market': market, 'collected': [], 'errors': []}

    def run(entry):
        identity = id_for(entry)
        try:
            # Queued work may not consume the entire market budget after repeated source stalls.
            if time.monotonic() - started > 85:
                raise MissingData('本批采集预算不足，尚未请求该指数', 'collection_budget', True)
            frame = worker(entry)
            if completed_through:
                frame = frame[pd.to_datetime(frame['trade_date']) <= pd.Timestamp(completed_through)].copy()
            frame = frame.dropna(subset=['close', 'total_return_close']).sort_values('trade_date')
            if frame.empty:
                raise MissingData('未获取有效行情与同口径收益序列')
            actual = pd.Timestamp(frame['trade_date'].max()).strftime('%Y-%m-%d')
            if completed_through and actual != completed_through:
                raise MissingData('收盘数据停在%s，需要%s；未沿用旧值冒充更新' % (actual, completed_through), 'provider_lag', True)
            frame = stamp(frame)
            checkpoint(market, identity, frame=frame)
            return frame, {'index_id': str(frame.iloc[-1]['index_id']), 'requested_id': identity, 'trade_date': actual}, None
        except Exception as exc:
            error = dict(classify_error(exc), index_id=identity, name=display_name(identity))
            if error['category'] == 'program_error':
                import traceback
                traceback.print_exc()
            checkpoint(market, identity, error=error)
            return None, None, error

    with ThreadPoolExecutor(max_workers=min(3, max(1, len(entries)))) as executor:
        results = list(executor.map(run, entries))
    pieces = []
    for frame, success, error in results:
        if frame is not None:
            pieces.append(frame)
            diagnostics['collected'].append(success)
        else:
            diagnostics['errors'].append(error)
    if not pieces:
        raise CollectionUnavailable(diagnostics)
    result = pd.concat(pieces, ignore_index=True)
    result.attrs['collection_diagnostics'] = diagnostics
    return result
