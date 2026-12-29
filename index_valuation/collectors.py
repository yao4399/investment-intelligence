"""Public-data collectors for the frozen CN/US universe.

The collectors return the module's normalized row contract.  Raw upstream
responses are deliberately not silently substituted: methodology/source fields
make the index-price and total-return-proxy distinction auditable.
"""

from datetime import date, datetime, timezone
from concurrent.futures import ThreadPoolExecutor
import hashlib
import time
from typing import Optional
import json
import os
from pathlib import Path
import re
import uuid

import numpy as np
import pandas as pd
import requests

from .targets import CN_BROAD_INDICES, CSI_SECTORS, US_INDICES


BASE_COLUMNS = [
    "trade_date", "index_id", "market", "sector", "parent_index_id",
    "close", "total_return_close", "pe_ttm", "pb_lf", "ps_ttm",
    "dividend_yield_ttm", "methodology_id", "source", "known_at",
    "revision_no", "is_backfilled", "profitable_weight", "top10_weight",
    "return_series_kind",
    "valuation_as_of_date",
    "risk_free_10y", "risk_free_as_of_date", "risk_free_source",
    "risk_free_null_reason",
]

NORMALIZED_COLUMNS = BASE_COLUMNS + [
    "effective_at", "observed_at", "data_vintage_id", "vintage_quality",
    "collection_mode",
]


def _stamp_vintage(
    frame: pd.DataFrame,
    market: str,
    *,
    historical_cutoff: bool = False,
    collection_mode: str = "live_provider",
) -> pd.DataFrame:
    """Attach actual receipt time without pretending backfill was known earlier."""
    result = frame.copy()
    for column, default in (
        ("risk_free_10y", np.nan),
        ("risk_free_as_of_date", None),
        ("risk_free_source", None),
        ("risk_free_null_reason", "not_provided"),
    ):
        if column not in result:
            result[column] = default
    observed = datetime.now(timezone.utc)
    observed_at = observed.isoformat()
    digest = hashlib.sha256((market + observed_at).encode("utf-8")).hexdigest()[:16]
    result["effective_at"] = pd.to_datetime(result["trade_date"]).dt.strftime("%Y-%m-%d")
    result["observed_at"] = observed_at
    result["known_at"] = observed_at
    result["data_vintage_id"] = "%s-%s-%s" % (
        market.lower(), observed.strftime("%Y%m%dT%H%M%S%fZ"), digest
    )
    if "collection_mode" not in result:
        result["collection_mode"] = collection_mode
    latest_dates = result.groupby("index_id")["trade_date"].transform("max")
    is_latest = pd.to_datetime(result["trade_date"]) == pd.to_datetime(latest_dates)
    if historical_cutoff:
        is_latest = pd.Series(False, index=result.index)
    cached = result["collection_mode"].isin(
        {"fresh_cache", "cached_after_provider_failure"}
    )
    result["vintage_quality"] = np.where(
        is_latest & cached,
        "live_observed_cached_valuation",
        np.where(is_latest, "live_observed", "backfilled_latest"),
    )
    result["is_backfilled"] = (~is_latest).astype(int)
    return result[NORMALIZED_COLUMNS]


def _with_missing_risk_free(frame: pd.DataFrame, reason: str) -> pd.DataFrame:
    result = frame.copy()
    result["risk_free_10y"] = np.nan
    result["risk_free_as_of_date"] = None
    result["risk_free_source"] = None
    result["risk_free_null_reason"] = reason
    return result


from .collection_reliability import collect_group, CollectionUnavailable, MissingData


def _selected(entries, index_ids, prefix=''):
    allowed = {x.replace('CSI_EW_', 'CSI_', 1) for x in index_ids or []}
    return [(key, value) for key,value in entries if not allowed or prefix + key in allowed]


def _csi_dividend(symbol):
    from io import BytesIO
    response = requests.get('https://oss-ch.csindex.com.cn/static/html/csindex/public/uploads/file/autofile/indicator/%sindicator.xls' % symbol, timeout=(4, 8))
    response.raise_for_status()
    frame = pd.read_excel(BytesIO(response.content))
    if len(frame.columns) != 10:
        raise MissingData('中证估值文件格式变化', 'provider_schema')
    frame.columns = ['日期','指数代码','中文全称','中文简称','英文全称','英文简称','PE1','PE2','股息率1','股息率2']
    frame['日期'] = pd.to_datetime(frame['日期'].astype(str), format='%Y%m%d', errors='coerce')
    return frame

def _date_bounds(years: int, end_date: Optional[str]) -> tuple:
    end = pd.Timestamp(end_date or date.today()).normalize()
    start = end - pd.DateOffset(years=years) - pd.Timedelta(days=10)
    return start, end


def _csi_history(symbol: str, start_text: str, end_text: str) -> pd.DataFrame:
    response = requests.get('https://www.csindex.com.cn/csindex-home/perf/index-perf',
                            params={'indexCode': symbol, 'startDate': start_text, 'endDate': end_text},
                            headers={'User-Agent': 'Mozilla/5.0 index-valuation-research/1.0'}, timeout=(4, 10))
    response.raise_for_status()
    rows = response.json().get('data')
    if not rows:
        raise MissingData('中证接口暂未提供%s的历史数据' % symbol)
    frame = pd.DataFrame(rows)
    if not {'tradeDate', 'close', 'indexCode'}.issubset(frame.columns):
        raise MissingData('中证历史数据字段变化', 'provider_schema')
    if set(frame['indexCode'].astype(str)) != {symbol}:
        raise MissingData('中证返回的指数代码与请求不符', 'provider_schema')
    frame = frame.rename(columns={'tradeDate':'日期','close':'收盘','peg':'滚动市盈率'})
    frame['日期'] = pd.to_datetime(frame['日期'].astype(str), format='%Y%m%d', errors='coerce')
    frame['收盘'] = pd.to_numeric(frame['收盘'], errors='coerce')
    if '滚动市盈率' not in frame:
        frame['滚动市盈率'] = np.nan
    else:
        frame['滚动市盈率'] = pd.to_numeric(frame['滚动市盈率'], errors='coerce')
    return frame.dropna(subset=['日期','收盘'])


def collect_csi_sectors(years: int = 10, end_date: Optional[str] = None, index_ids=None, completed_through=None) -> pd.DataFrame:
    """Collect CSI price, official total-return, rolling PE and recent yield."""
    start, end = _date_bounds(years, end_date or completed_through)
    start_text, end_text = start.strftime("%Y%m%d"), end.strftime("%Y%m%d")
    def collect_one(entry):
        code, target = entry
        sector = target["sector"]
        price = _csi_history(code, start_text, end_text)
        total_return = _csi_history(target["total_return_code"], start_text, end_text)
        if price.empty or total_return.empty:
            raise RuntimeError("CSI returned no history for %s" % code)

        left = price[["日期", "收盘", "滚动市盈率"]].rename(
            columns={"日期": "trade_date", "收盘": "close", "滚动市盈率": "pe_ttm"}
        )
        right = total_return[["日期", "收盘"]].rename(
            columns={"日期": "trade_date", "收盘": "total_return_close"}
        )
        frame = left.merge(right, on="trade_date", how="inner")
        frame["trade_date"] = pd.to_datetime(frame["trade_date"])

        # The valuation endpoint exposes only a short recent window.  The
        # calculation-share dividend yield is merged where available; long PE
        # remains the history endpoint's published rolling PE.
        try:
            valuation = _csi_dividend(code)
            valuation = valuation[["日期", "股息率2"]].rename(
                columns={"日期": "trade_date", "股息率2": "dividend_yield_ttm"}
            )
            valuation["trade_date"] = pd.to_datetime(valuation["trade_date"])
            valuation["dividend_yield_ttm"] = pd.to_numeric(
                valuation["dividend_yield_ttm"], errors="coerce"
            ) / 100.0
            frame = frame.merge(valuation, on="trade_date", how="left")
        except Exception:
            frame["dividend_yield_ttm"] = np.nan

        frame = frame.drop_duplicates("trade_date").sort_values("trade_date")
        frame = frame[frame["trade_date"] >= start]
        # CSI occasionally publishes an isolated zero total-return point.  A
        # non-positive index level is not economically valid and must be
        # removed instead of interpolated or allowed into drawdown events.
        frame = frame[
            (pd.to_numeric(frame["close"], errors="coerce") > 0)
            & (pd.to_numeric(frame["total_return_close"], errors="coerce") > 0)
        ]
        frame["index_id"] = "CSI_" + code
        frame["market"] = "CN"
        frame["sector"] = sector
        frame["parent_index_id"] = "CSI_800"
        frame["pb_lf"] = np.nan
        frame["ps_ttm"] = np.nan
        frame["methodology_id"] = "csi_800_official_price_tri_rolling_pe_v1"
        frame["source"] = "CSI official index-perf API"
        frame["known_at"] = frame["trade_date"].dt.strftime("%Y-%m-%dT23:59:59+08:00")
        frame["revision_no"] = 1
        frame["is_backfilled"] = 1
        frame["profitable_weight"] = np.nan
        frame["top10_weight"] = np.nan
        frame["return_series_kind"] = "official_total_return"
        frame["valuation_as_of_date"] = frame["trade_date"]
        frame = _with_missing_risk_free(frame, "cn_10y_pit_source_not_configured")
        return frame[BASE_COLUMNS]
    return collect_group('CN', _selected(CSI_SECTORS.items(), index_ids, 'CSI_'), collect_one,
                         lambda entry: 'CSI_' + entry[0],
                         lambda frame: _stamp_vintage(frame, 'CN', historical_cutoff=end_date is not None, collection_mode='live_provider'),
                         completed_through)


def _etfrun_index_payload(code: str, market: str) -> dict:
    url = "https://www.etf.run/index/%s/%s" % (market, code)
    response = requests.get(
        url,
        headers={"User-Agent": "Mozilla/5.0 index-valuation-research/1.0"},
        timeout=(5, 15),
    )
    response.raise_for_status()
    scripts = re.findall(r"<script(?: [^>]*)?>(.*?)</script>", response.text, re.S)
    raw = next((item for item in scripts if "compressedIndexDaily" in item), None)
    if raw is None:
        if '暂无' in response.text and '完整' in response.text:
            raise MissingData("ETF.run暂未提供%s/%s的完整历史数据" % (market, code))
        raise MissingData("ETF.run历史字段缺失，需核查页面格式", 'provider_schema')
    match = re.match(r"self\.__next_f\.push\(\[1,(.*)\]\)$", raw, re.S)
    if not match:
        raise RuntimeError("ETF.run payload format changed for %s" % code)
    decoded = json.loads(match.group(1))
    start = decoded.find('{"indexInfo"')
    if start < 0:
        raise RuntimeError("ETF.run index payload missing for %s" % code)
    payload, _ = json.JSONDecoder().raw_decode(decoded[start:])
    return payload


def collect_csi_sectors_etfrun(years: int = 10, end_date: Optional[str] = None, index_ids=None, completed_through=None) -> pd.DataFrame:
    """Fallback: CSI sector price plus ETF.run equal-weighted PE/PB history.

    This is a separate methodology and uses the price index for high-water-mark
    statistics.  It must never be silently combined with official cap-weighted
    valuation or official total-return levels.
    """
    start, end = _date_bounds(years, end_date or completed_through)
    def collect_one(entry):
        code, target = entry
        payload = _etfrun_index_payload(code, target["etfrun_market"])
        compressed = payload["compressedIndexDaily"]
        frame = pd.DataFrame(compressed["values"], columns=compressed["fieldNames"])
        frame["trade_date"] = pd.to_datetime(frame["date"])
        frame = frame[(frame["trade_date"] >= start) & (frame["trade_date"] <= end)].copy()
        frame["close"] = pd.to_numeric(frame["close"], errors="coerce")
        frame["total_return_close"] = frame["close"]
        frame["pe_ttm"] = pd.to_numeric(frame["equalWeightedPeTtm"], errors="coerce")
        frame["pb_lf"] = pd.to_numeric(frame["equalWeightedPbTtm"], errors="coerce")
        frame["ps_ttm"] = np.nan
        frame["dividend_yield_ttm"] = np.nan
        frame["index_id"] = "CSI_EW_" + code
        frame["market"] = "CN"
        frame["sector"] = target["sector"]
        frame["parent_index_id"] = "CSI_800"
        frame["methodology_id"] = "etfrun_equal_weighted_pe_pb_price_index_v1"
        frame["source"] = "ETF.run (underlying index data: CSI)"
        frame["known_at"] = frame["trade_date"].dt.strftime("%Y-%m-%dT23:59:59+08:00")
        frame["revision_no"] = 1
        frame["is_backfilled"] = 1
        frame["profitable_weight"] = np.nan
        frame["top10_weight"] = np.nan
        frame["return_series_kind"] = "price_index_fallback"
        frame["valuation_as_of_date"] = frame["trade_date"]
        frame = frame.dropna(subset=["close"]).drop_duplicates("trade_date")
        frame = _with_missing_risk_free(frame, "cn_10y_pit_source_not_configured")
        return frame[BASE_COLUMNS]
    return collect_group('CN', _selected(CSI_SECTORS.items(), index_ids, 'CSI_'), collect_one,
                         lambda entry: 'CSI_' + entry[0],
                         lambda frame: _stamp_vintage(frame, 'CN', historical_cutoff=end_date is not None, collection_mode='live_provider_fallback_methodology'),
                         completed_through)


def collect_csi_sectors_with_fallback(years=10, end_date=None, index_ids=None, completed_through=None):
    frames, errors = [], []
    try:
        official = collect_csi_sectors(years, end_date, index_ids, completed_through)
        frames.append(official)
        errors = official.attrs['collection_diagnostics']['errors']
    except CollectionUnavailable as exc:
        errors = exc.diagnostics['errors']
    primary_errors = {e['index_id']: e for e in errors}
    missing = [e['index_id'] for e in errors if e['category'] != 'program_error']
    if missing:
        try:
            fallback = collect_csi_sectors_etfrun(years, end_date, missing, completed_through)
            frames.append(fallback)
            recovered = {x.replace('CSI_EW_', 'CSI_', 1) for x in fallback['index_id'].unique()}
            errors = [e for e in errors if e['index_id'] not in recovered]
            fallback_errors = {e['index_id']: e for e in fallback.attrs['collection_diagnostics']['errors']}
            errors = [fallback_errors.get(e['index_id'], e) for e in errors]
        except CollectionUnavailable as exc:
            fallback_errors = {e['index_id']:e for e in exc.diagnostics['errors']}
            errors = [fallback_errors.get(e['index_id'],e) for e in errors]
    # A permanently empty alternate cannot suppress retries of a transient primary outage.
    from .collection_reliability import checkpoint, display_name
    for i, error in enumerate(errors):
        identity = error['index_id']
        primary = primary_errors.get(identity)
        if primary and identity in missing:
            combined = dict(error, name=display_name(identity),
                retryable=bool(primary.get('retryable') or error.get('retryable')),
                source_errors={'csi': primary, 'etfrun': error},
                user_reason='中证：%s；ETF.run：%s' % (primary.get('user_reason', primary['category']), error.get('user_reason', error['category'])))
            errors[i] = combined
            checkpoint('CN', identity, error=combined)
    if not frames:
        raise CollectionUnavailable({'market':'CN','errors':errors,'collected':[]})
    result = pd.concat(frames,ignore_index=True)
    result.attrs['collection_diagnostics'] = {'market':'CN','errors':errors,'collected':[
        {'index_id': x, 'requested_id': x.replace('CSI_EW_', 'CSI_', 1)} for x in result['index_id'].unique()]}
    return result


def _eastmoney_etf_hfq(symbol, start_text, end_text):
    # Frozen ChiNext proxy trades in Shenzhen: no unbounded security-map lookup.
    response = requests.get('https://push2his.eastmoney.com/api/qt/stock/kline/get',
        params={'secid': '0.' + symbol, 'fields1': 'f1,f2,f3,f4,f5,f6',
                'fields2': 'f51,f52,f53,f54,f55,f56,f57,f58,f59,f60,f61,f116',
                'ut': '7eea3edcaed734bea9cbfc24409ed989',
                'klt': '101', 'fqt': '2', 'beg': pd.Timestamp(start_text).replace(day=1).strftime('%Y%m%d'), 'end': end_text},
        headers={'User-Agent': 'Mozilla/5.0', 'Referer': 'https://quote.eastmoney.com/sz%s.html' % symbol},
        timeout=(4, 10))
    response.raise_for_status()
    rows = (response.json().get('data') or {}).get('klines')
    if not rows:
        raise MissingData('东方财富暂未提供创业板ETF复权序列', retryable=True)
    split = [row.split(',') for row in rows]
    if any(len(row) < 3 for row in split):
        raise MissingData('东方财富ETF行情字段变化', 'provider_schema')
    frame = pd.DataFrame({'trade_date': [row[0] for row in split],
                          'total_return_close': [row[2] for row in split]})
    frame['trade_date'] = pd.to_datetime(frame['trade_date'], errors='coerce')
    frame['total_return_close'] = pd.to_numeric(frame['total_return_close'], errors='coerce')
    return frame.dropna().loc[frame['trade_date'] >= pd.Timestamp(start_text)].sort_values('trade_date')


def collect_cn_broad_indices(years: int = 10, end_date: Optional[str] = None, index_ids=None, completed_through=None) -> pd.DataFrame:
    """Collect the five China broad indexes frozen in the research framework."""
    start, end = _date_bounds(years, end_date or completed_through)
    start_text, end_text = start.strftime("%Y%m%d"), end.strftime("%Y%m%d")
    def collect_one(entry):
        index_id, target = entry
        if index_id == "CN_CHINEXT":
            payload = _etfrun_index_payload(target["price_code"], target["etfrun_market"])
            compressed = payload["compressedIndexDaily"]
            frame = pd.DataFrame(compressed["values"], columns=compressed["fieldNames"])
            frame["trade_date"] = pd.to_datetime(frame["date"])
            frame = frame[(frame["trade_date"] >= start) & (frame["trade_date"] <= end)].copy()
            frame["close"] = pd.to_numeric(frame["close"], errors="coerce")
            frame["pe_ttm"] = pd.to_numeric(frame["equalWeightedPeTtm"], errors="coerce")
            frame["pb_lf"] = pd.to_numeric(frame["equalWeightedPbTtm"], errors="coerce")
            try:
                wealth = _eastmoney_etf_hfq(target['wealth_proxy'], start_text, end_text)
                if completed_through and wealth['trade_date'].max() < pd.Timestamp(completed_through):
                    raise MissingData('东方财富ETF收益序列更新滞后', 'provider_lag', True)
                wealth_source = "Eastmoney ChiNext ETF"
            except Exception as primary_exc:
                try:
                    wealth = _yahoo_chart(target["wealth_proxy"] + ".SZ", start, end,
                                         expected_date=completed_through, adjusted_required=True)[
                        ["trade_date", "adjusted_close"]
                    ].rename(columns={"adjusted_close": "total_return_close"})
                except Exception as fallback_exc:
                    from .collection_reliability import classify_error
                    primary, fallback = classify_error(primary_exc), classify_error(fallback_exc)
                    raise MissingData('东方财富：%s；Yahoo：%s' % (primary['user_reason'], fallback['user_reason']),
                        fallback['category'], primary['retryable'] or fallback['retryable'],
                        source_errors={'eastmoney': primary, 'yahoo': fallback}) from fallback_exc
                wealth_source = "Yahoo Finance ChiNext ETF"
            frame = frame.merge(wealth, on="trade_date", how="inner")
            frame["methodology_id"] = "etfrun_equal_weighted_pe_pb_chinext_etf_proxy_v1"
            frame["source"] = "ETF.run index valuation + " + wealth_source
            frame["return_series_kind"] = "etf_adjusted_return_proxy"
        else:
            price = _csi_history(target["price_code"], start_text, end_text)
            total_return = _csi_history(target["total_return_code"], start_text, end_text)
            left = price[["日期", "收盘", "滚动市盈率"]].rename(
                columns={"日期": "trade_date", "收盘": "close", "滚动市盈率": "pe_ttm"}
            )
            right = total_return[["日期", "收盘"]].rename(
                columns={"日期": "trade_date", "收盘": "total_return_close"}
            )
            frame = left.merge(right, on="trade_date", how="inner")
            frame["trade_date"] = pd.to_datetime(frame["trade_date"])
            frame = frame[(frame["trade_date"] >= start) & (frame["trade_date"] <= end)].copy()
            frame["pb_lf"] = np.nan
            frame["methodology_id"] = "csi_official_broad_price_tri_rolling_pe_v1"
            frame["source"] = "CSI official index-perf API"
            frame["return_series_kind"] = "official_total_return"
        frame["index_id"] = index_id
        frame["market"] = "CN_BROAD"
        frame["sector"] = target["sector"]
        frame["parent_index_id"] = None
        frame["ps_ttm"] = np.nan
        frame["dividend_yield_ttm"] = np.nan
        frame["known_at"] = frame["trade_date"].dt.strftime("%Y-%m-%dT23:59:59+08:00")
        frame["valuation_as_of_date"] = frame["trade_date"]
        frame["revision_no"] = 1
        frame["is_backfilled"] = 1
        frame["profitable_weight"] = np.nan
        frame["top10_weight"] = np.nan
        frame = frame.dropna(subset=["close", "total_return_close"]).drop_duplicates("trade_date")
        frame = frame[
            (pd.to_numeric(frame["close"], errors="coerce") > 0)
            & (pd.to_numeric(frame["total_return_close"], errors="coerce") > 0)
        ]
        frame = _with_missing_risk_free(frame, "cn_10y_pit_source_not_configured")
        return frame[BASE_COLUMNS]
    return collect_group('CN_BROAD', _selected(CN_BROAD_INDICES.items(), index_ids, ''), collect_one,
                         lambda entry: '' + entry[0],
                         lambda frame: _stamp_vintage(frame, 'CN_BROAD', historical_cutoff=end_date is not None, collection_mode='live_provider'),
                         completed_through)


def _yahoo_chart(symbol: str, start: pd.Timestamp, end: pd.Timestamp,
                 *, expected_date=None, adjusted_required=False) -> pd.DataFrame:
    """Same-provider full-history transports; completed-session checks stay strict.

    A fixed midnight cutoff can serve a lagging chart even after the market
    closed. After both aliases lag, change only the request's upper bound and
    ask for revalidation. Never stitch a quote/short range into adjusted history.
    """
    params = {
            "period1": int(start.timestamp()),
            "period2": int((end + pd.Timedelta(days=1)).timestamp()),
            "interval": "1d",
            "events": "div,splits",
            "includeAdjustedClose": "true",
        }
    headers = {'User-Agent': 'Mozilla/5.0 index-valuation-research/1.0'}
    attempts = [('query1.finance.yahoo.com', params, headers, 'fixed_window'),
                ('query2.finance.yahoo.com', params, headers, 'fixed_window')]
    errors = []
    for host, request_params, request_headers, mode in attempts:
        try:
            response = requests.get('https://%s/v8/finance/chart/%s' % (host, symbol),
                                    params=request_params, headers=request_headers,
                                    timeout=(5, 15))
            response.raise_for_status()
            payload = response.json()['chart']
            if not payload.get('result'):
                raise MissingData('Yahoo暂未提供%s的行情' % symbol, retryable=True)
            result = payload['result'][0]
            meta = result.get('meta', {})
            if meta.get('symbol') and meta['symbol'] != symbol:
                raise MissingData('Yahoo返回代码不匹配', 'provider_schema')
            dates = pd.to_datetime(result['timestamp'], unit='s', utc=True)
            dates = dates.tz_convert(meta.get('exchangeTimezoneName') or 'UTC').tz_localize(None).normalize()
            adjusted = result['indicators'].get('adjclose', [{}])[0].get('adjclose')
            frame = pd.DataFrame({'trade_date': dates,
                'close': result['indicators']['quote'][0]['close'],
                'adjusted_close': adjusted if adjusted is not None else np.nan})
            for column in ('close', 'adjusted_close'):
                frame[column] = pd.to_numeric(frame[column], errors='coerce')
            frame = frame.dropna(subset=['close'] + (['adjusted_close'] if adjusted_required else []))
            frame = frame[frame['close'] > 0].drop_duplicates('trade_date').sort_values('trade_date')
            if adjusted_required:
                frame = frame[frame['adjusted_close'] > 0]
            frame = frame[frame['trade_date'] >= start]
            if expected_date:
                frame = frame[frame['trade_date'] <= pd.Timestamp(expected_date)]
            else:
                frame = frame[frame['trade_date'] <= end]
            if frame.empty:
                raise MissingData('Yahoo未提供%s的有效%s序列' % (symbol, '复权收益' if adjusted_required else '行情'), retryable=True)
            actual = frame['trade_date'].max().strftime('%Y-%m-%d')
            if expected_date and actual != expected_date:
                raise MissingData('Yahoo %s停在%s，需要%s' % (symbol, actual, expected_date), 'provider_lag', True)
            frame.attrs['transport'] = host
            frame.attrs['request_mode'] = mode
            frame.attrs['request_period2'] = request_params['period2']
            frame.attrs['required_trade_date'] = expected_date
            frame.attrs['observed_trade_date'] = actual
            return frame
        except (requests.RequestException, ValueError, KeyError, TypeError, IndexError) as exc:
            errors.append(exc)
            # Only publication/missing-data cases benefit from a cache variant.
            # DNS, parser bugs and rate limits must not multiply network work.
            if len(errors) == 2 and expected_date and all(
                isinstance(error, MissingData) and error.category in {'provider_lag', 'provider_missing'}
                for error in errors
            ):
                # Cross the provider's daily cutoff, rather than changing it by
                # a few seconds at 08:00 (00:00 UTC). Returned rows are still
                # trimmed to the required completed exchange session below.
                fresh_params = dict(params, period2=max(params['period2'] + 86400, int(time.time())))
                attempts.append(('query2.finance.yahoo.com', fresh_params,
                    dict(headers, **{'Cache-Control': 'no-cache', 'Pragma': 'no-cache'}), 'revalidated_full_window'))
            if len(errors) == len(attempts):
                raise


def _worldperatio_monthly_pe(slug: str) -> pd.DataFrame:
    cache_root = Path(
        os.environ.get(
            "INDEX_VALUATION_SOURCE_CACHE_DIR",
            "data/index_valuation/source_cache",
        )
    )
    cache_path = cache_root / ("worldperatio_%s.csv" % slug)

    def cached(max_age_seconds: int, mode: str) -> Optional[pd.DataFrame]:
        try:
            if time.time() - cache_path.stat().st_mtime > max_age_seconds:
                return None
            frame = pd.read_csv(cache_path, parse_dates=["valuation_as_of_date"])
            if frame.empty:
                return None
            frame.attrs["source_mode"] = mode
            return frame.sort_values("valuation_as_of_date")
        except (OSError, ValueError, KeyError):
            return None

    # The provider publishes monthly observations.  Reusing a successful fetch
    # within 18 hours removes the duplicate 08:00/20:00 request without reducing
    # valuation freshness.
    recent = cached(18 * 3600, "fresh_cache")
    if recent is not None:
        return recent
    url = "https://worldperatio.com/index/%s/" % slug
    try:
        response = requests.get(
            url,
            headers={"User-Agent": "Mozilla/5.0 index-valuation-research/1.0"},
            timeout=(5, 15),
        )
        response.raise_for_status()
        match = re.search(r"detailPE_data\s*=\s*\[(.*?)\];", response.text, re.S)
        if not match:
            raise RuntimeError("WorldPEratio history missing for %s" % slug)
        points = re.findall(
            r"Date\.UTC\((\d+),\s*(\d+),\s*(\d+)\),\s*([-+\d.]+)",
            match.group(1),
        )
        if not points:
            raise RuntimeError("WorldPEratio returned no PE observations for %s" % slug)
        frame = pd.DataFrame(
            {
                "valuation_as_of_date": [
                    pd.Timestamp(int(year), int(month) + 1, int(day))
                    for year, month, day, _ in points
                ],
                "pe_ttm": [float(value) for _, _, _, value in points],
            }
        ).sort_values("valuation_as_of_date")
        cache_root.mkdir(parents=True, exist_ok=True)
        temporary = cache_root / (".%s.%d.%s.tmp" % (cache_path.name, os.getpid(), uuid.uuid4().hex[:8]))
        try:
            frame.to_csv(temporary, index=False)
            os.replace(temporary, cache_path)
        finally:
            if temporary.exists():
                temporary.unlink()
        frame.attrs["source_mode"] = "live"
        return frame
    except (requests.RequestException, RuntimeError, ValueError):
        fallback = cached(45 * 24 * 3600, "cached_after_provider_failure")
        if fallback is not None:
            return fallback
        raise


def _fred_dgs10(start: pd.Timestamp, end: pd.Timestamp) -> pd.DataFrame:
    """Fetch the official daily US 10-year constant-maturity yield.

    FRED publishes DGS10 in percent.  The normalized contract stores decimals
    and the observation date separately so an older holiday value is never
    labelled as the index trade date.
    """
    response = requests.get(
        "https://fred.stlouisfed.org/graph/fredgraph.csv",
        params={"id": "DGS10", "cosd": start.strftime("%Y-%m-%d"), "coed": end.strftime("%Y-%m-%d")},
        headers={"User-Agent": "Mozilla/5.0 index-valuation-research/1.0"},
        timeout=(5, 15),
    )
    response.raise_for_status()
    from io import StringIO

    frame = pd.read_csv(StringIO(response.text))
    date_column = "observation_date" if "observation_date" in frame.columns else "DATE"
    if date_column not in frame or "DGS10" not in frame:
        raise RuntimeError("FRED DGS10 response schema changed")
    frame = frame.rename(columns={date_column: "risk_free_as_of_date"})
    frame["risk_free_as_of_date"] = pd.to_datetime(frame["risk_free_as_of_date"], errors="coerce")
    frame["risk_free_10y"] = pd.to_numeric(frame["DGS10"], errors="coerce") / 100.0
    return frame.dropna(subset=["risk_free_as_of_date", "risk_free_10y"])[
        ["risk_free_as_of_date", "risk_free_10y"]
    ].sort_values("risk_free_as_of_date")


def _treasury_10y(end):
    """Official par-curve alternative; separately labelled, no inferred observations."""
    import xml.etree.ElementTree as ET
    response = requests.get('https://home.treasury.gov/resource-center/data-chart-center/interest-rates/pages/xml',
        params={'data': 'daily_treasury_yield_curve', 'field_tdr_date_value_month': end.strftime('%Y%m')},
        timeout=(4, 10))
    response.raise_for_status()
    ns = {'m':'http://schemas.microsoft.com/ado/2007/08/dataservices/metadata',
          'd':'http://schemas.microsoft.com/ado/2007/08/dataservices'}
    root = ET.fromstring(response.content)
    points = []
    for entry in root.findall('.//m:properties', ns):
        date_node, rate_node = entry.find('d:NEW_DATE', ns), entry.find('d:BC_10YEAR', ns)
        if date_node is not None and rate_node is not None and date_node.text and rate_node.text:
            points.append({'risk_free_as_of_date': date_node.text, 'risk_free_10y': rate_node.text})
    if not points:
        raise MissingData('美国财政部暂未提供该月份10年期收益率')
    frame = pd.DataFrame(points)
    frame['risk_free_as_of_date'] = pd.to_datetime(frame['risk_free_as_of_date'], errors='coerce')
    frame['risk_free_10y'] = pd.to_numeric(frame['risk_free_10y'], errors='coerce') / 100
    frame = frame.dropna()
    return frame[frame['risk_free_as_of_date'] <= end].sort_values('risk_free_as_of_date')


def collect_us_indices(years: int = 10, end_date: Optional[str] = None, completed_through: Optional[str] = None, index_ids=None) -> pd.DataFrame:
    """Collect public price data, ETF wealth proxies and third-party monthly PE.

    The PE history is useful for research but is explicitly not treated as an
    official, point-in-time vendor vintage.
    """
    start, end = _date_bounds(years, end_date or completed_through)
    pe_slugs = {
        "US_DJI": "dow-jones",
        "US_SP500": "sp-500",
        "US_NDX": "nasdaq-100",
    }
    try:
        risk_free = _fred_dgs10(start, end)
        risk_free_error = None
        risk_free_source = 'Federal Reserve H.15 DGS10 via FRED'
    except (requests.RequestException, RuntimeError, ValueError, KeyError) as exc:
        risk_free = pd.DataFrame(columns=["risk_free_as_of_date", "risk_free_10y"])
        risk_free_error = "fred_dgs10_unavailable:%s" % type(exc).__name__
        risk_free_source = None
        try:
            risk_free = _treasury_10y(pd.Timestamp(completed_through or end_date or end))
            risk_free_source = 'US Treasury daily par yield curve (official alternative to FRED DGS10)'
            risk_free_error = None
        except Exception as fallback_exc:
            from .collection_reliability import classify_error
            risk_free_error += ';treasury_alternative:' + classify_error(fallback_exc)['category']

    def collect_one(entry) -> pd.DataFrame:
        index_id, target = entry
        price = (_yahoo_chart(target["price_symbol"], start, end, expected_date=completed_through) if completed_through else _yahoo_chart(target["price_symbol"], start, end))[["trade_date", "close"]]
        wealth = (_yahoo_chart(target["total_return_symbol"], start, end, expected_date=completed_through, adjusted_required=True) if completed_through else _yahoo_chart(target["total_return_symbol"], start, end))[
            ["trade_date", "adjusted_close"]
        ].rename(columns={"adjusted_close": "total_return_close"})
        provider_evidence = {'price': dict(price.attrs), 'total_return': dict(wealth.attrs)}
        if completed_through:
            cutoff = pd.Timestamp(completed_through)
            price = price[price['trade_date'] <= cutoff].copy()
            wealth = wealth[wealth['trade_date'] <= cutoff].copy()
        if price.empty or wealth.empty:
            raise ValueError('US index price or total-return proxy has no observations for %s' % index_id)
        if end_date is None and price['trade_date'].max() > wealth['trade_date'].max():
            raise MissingData(
                'US total-return proxy lags index price for %s: price %s, proxy %s' %
                (index_id, price['trade_date'].max().date(), wealth['trade_date'].max().date()), 'provider_lag', True
            )
        frame = price.merge(wealth, on="trade_date", how="inner")
        frame = frame[frame["trade_date"] >= start]
        monthly_pe = _worldperatio_monthly_pe(pe_slugs[index_id])
        valuation_source_mode = monthly_pe.attrs.get("source_mode", "live")
        frame = pd.merge_asof(
            frame.sort_values("trade_date"),
            monthly_pe,
            left_on="trade_date",
            right_on="valuation_as_of_date",
            direction="backward",
        )
        if risk_free.empty:
            frame["risk_free_10y"] = np.nan
            frame["risk_free_as_of_date"] = None
            frame["risk_free_source"] = None
            frame["risk_free_null_reason"] = risk_free_error
        else:
            frame = pd.merge_asof(
                frame.sort_values("trade_date"),
                risk_free,
                left_on="trade_date",
                right_on="risk_free_as_of_date",
                direction="backward",
            )
            frame["risk_free_source"] = risk_free_source
            frame["risk_free_null_reason"] = np.where(
                frame["risk_free_10y"].notna(), None, "no_prior_dgs10_observation"
            )
        frame["index_id"] = index_id
        frame["market"] = "US"
        frame["sector"] = target["sector"]
        frame["parent_index_id"] = None
        for metric in ["pb_lf", "ps_ttm", "dividend_yield_ttm"]:
            frame[metric] = np.nan
        frame["methodology_id"] = "yahoo_price_etf_proxy_worldperatio_monthly_pe_v1"
        frame["source"] = "Yahoo Finance public chart + WorldPEratio third-party monthly PE"
        if any(e.get('request_mode') == 'revalidated_full_window' for e in provider_evidence.values()):
            frame['source'] += ' (same-provider full-history cache revalidation)'
        frame["collection_mode"] = valuation_source_mode
        frame["known_at"] = frame["trade_date"].dt.strftime("%Y-%m-%dT23:59:59-04:00")
        frame["revision_no"] = 1
        frame["is_backfilled"] = 1
        frame["profitable_weight"] = np.nan
        frame["top10_weight"] = np.nan
        frame["return_series_kind"] = "etf_adjusted_return_proxy"
        result = frame[BASE_COLUMNS + ["collection_mode"]]
        result.attrs['provider_evidence'] = provider_evidence
        return result

    return collect_group('US', _selected(US_INDICES.items(), index_ids), collect_one, lambda entry: entry[0],
                         lambda frame: _stamp_vintage(frame, 'US', historical_cutoff=end_date is not None), completed_through)


def collect_all(years: int = 10, end_date: Optional[str] = None) -> pd.DataFrame:
    return pd.concat(
        [
            collect_csi_sectors_with_fallback(years, end_date),
            collect_cn_broad_indices(years, end_date),
            collect_us_indices(years, end_date),
        ],
        ignore_index=True,
    )
