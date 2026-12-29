"""Pure, traceable market descriptions from the entire admitted report universe."""
import hashlib
import json
import math
from collections import Counter

VERSION = 'market-overview-numeric-v3'
EXPECTED = {'US': 3, 'CN_BROAD': 5, 'CN': 11}
LABELS = {'US': '美股宽基', 'CN_BROAD': 'A股宽基', 'CN': 'A股行业'}
TREND = {'persistent_up': '持续上升', 'rebound_or_mixed_up': '反弹/转强',
         'weakening_or_mixed_down': '走弱/震荡', 'persistent_down': '持续下跌'}
CONFIDENCE = {'high': '高', 'medium': '中', 'low': '低', 'unavailable': '不可用'}


def fact_hash(value):
    return hashlib.sha256(json.dumps(value, ensure_ascii=False, sort_keys=True,
                                     separators=(',', ':'), allow_nan=False).encode()).hexdigest()


def number(value):
    try:
        result = float(value)
        return result if math.isfinite(result) else None
    except (TypeError, ValueError):
        return None


def percent(value):
    n = number(value)
    return None if n is None else round(n * 100, 3)


def valuation_label(score):
    n = number(score)
    if n is None or not 0 <= n <= 100:
        return '不可得'
    return next((label for bound, label in [(20, '极低'), (40, '偏低'), (60, '中性'), (80, '偏高')] if n < bound), '极高')


def series_label(kind):
    if kind == 'etf_adjusted_return_proxy':
        return 'ETF复权收益代理'
    if kind and 'price' in kind:
        return '价格序列'
    if kind and ('total_return' in kind or 'wealth' in kind):
        return '总收益序列'
    return '参考收益序列（口径未记录）'


def build_overview(reports, ranked, digest):
    ranks = {r['index_id']: r for r in ranked}
    per_index = []
    seen = set()
    for report in reports:
        metadata = report.get('metadata', {})
        market = metadata.get('market')
        for source in sorted(report.get('sectors', []), key=lambda x: (x['index_id'].startswith('CSI_EW_'), x['index_id'])):
            index_id = source['index_id']
            canonical_id = index_id.replace('CSI_EW_', 'CSI_', 1)
            if canonical_id in seen:
                continue
            seen.add(canonical_id)
            rank = ranks.get(index_id, {})
            v, p = source.get('valuation', {}), source.get('position', {})
            pe = number(v.get('pe_ttm'))
            pe_valid = pe is not None and pe > 0
            pe_ranks = v.get('percentiles', {}).get('pe_ttm', {}) if pe_valid else {}
            percentile = {k: number(pe_ranks.get(k)) for k in ('5y', '10y')}
            percentile = {k: n if n is not None and 0 <= n <= 100 else None for k, n in percentile.items()}
            basis = v.get('valuation_basis') or []
            # Negative earnings cannot become a cheap PE signal. PB-based scores remain usable.
            score = v.get('valuation_score') if pe_valid or any(k != 'pe_ttm' for k in basis) else None
            high = source.get('time_to_high', {}).get('confirmed_high', {})
            diagnostics = source.get('model_diagnostics', {})
            live = diagnostics.get('live_shadow_validation', {})
            calibration = diagnostics.get('live_prediction_calibration', {})
            pb_ranks = v.get('percentiles', {}).get('pb_lf', {})
            pb_percentiles = {k: number(pb_ranks.get(k)) for k in ('5y', '10y')}
            pb_percentiles = {k: n if n is not None and 0 <= n <= 100 and (number(v.get('pb_lf')) or 0) > 0 else None for k, n in pb_percentiles.items()}

            per_index.append({
                'evidence_id': '%s:%s' % (market, index_id), 'index_id': index_id,
                'name': source.get('sector') or rank.get('name') or index_id,
                'market': market, 'trade_date': source.get('trade_date') or metadata.get('report_date'),
                'valuation_as_of_date': v.get('valuation_as_of_date'),
                'observation_frequency': v.get('observation_frequency'),
                'observation_counts': v.get('observation_counts', {}),
                'percentiles_5y_10y': percentile, 'valuation_basis': basis,
                'pb_percentiles_5y_10y': pb_percentiles,
                'forecast': {'return_6m_pct': rank.get('forward_6m_median_pct'), 'downside_pct': rank.get('downside_pct'),
                             'downside_label': rank.get('downside_metric_label'), 'method': rank.get('forecast_method')},
                'validation': {'live_trade_dates': live.get('trade_date_count'), 'required_trade_dates': live.get('required_trade_dates'),
                               'live_months': live.get('calendar_month_count'), 'required_months': live.get('required_calendar_months'),
                               'mature_forecasts': calibration.get('mature_6m_origin_count'),
                               'oos_count': rank.get('oos_non_overlapping_count')},
                'risk_free_10y_pct': percent(v.get('risk_free_10y')),
                'risk_free_as_of_date': v.get('risk_free_as_of_date'),
                'risk_free_source': v.get('risk_free_source'),
                'risk_free_null_reason': v.get('risk_free_null_reason'),
                'earnings_yield_pct': percent(1 / pe) if pe_valid else None,
                'earnings_yield_minus_treasury_pct': percent(1 / pe - float(v['risk_free_10y'])) if pe_valid and market == 'US' and number(v.get('risk_free_10y')) is not None else None,
                'pe_ttm': pe if pe_valid else None, 'pe_null_reason': None if pe_valid else '缺失或非正PE，不解释为低估',
                'pb_lf': number(v.get('pb_lf')), 'valuation_label': valuation_label(score),
                'percentile_conflict': (percentile['5y'] is not None and percentile['10y'] is not None and
                                        valuation_label(percentile['5y']) != valuation_label(percentile['10y'])),
                'return_series_kind': p.get('return_series_kind'),
                'return_series_label': series_label(p.get('return_series_kind')),
                'drawdown_pct': percent(p.get('drawdown_from_ath')),
                'underwater_days': p.get('underwater_days'), 'peak_date': p.get('peak_reference_date') or p.get('ath_date'),
                'trend': p.get('trend_state'), 'trend_label': TREND.get(p.get('trend_state'), '不可估'),
                'return_20d_pct': percent(p.get('return_20d')), 'return_60d_pct': percent(p.get('return_60d')),
                'risk': {'stress_drawdown_pct': rank.get('stress_drawdown_pct'),
                         'recovery_required_pct': rank.get('recovery_required_pct'),
                         'path_adverse_p10_pct': rank.get('path_adverse_p10_pct'),
                         'risks': rank.get('risks') or ['预测不足，保持观察']},
                'confidence': rank.get('ranking_confidence', 'unavailable'),
                'episode_count': high.get('episode_count'),
                'quality_status': source.get('quality_status', 'unknown'),
                'pit_quality': source.get('data_vintage', {}).get('pit_quality', 'unknown'),
                'source': source.get('source'), 'known_at': source.get('known_at'),
                'calculation_versions': digest.get('calculation_versions', {}),
            })
    groups = []
    for market, expected in EXPECTED.items():
        members = [x for x in per_index if x['market'] == market]
        valid = [x for x in members if x['quality_status'] == 'ok']
        exclusions = [x for k in ('excluded_incompatible_reports', 'excluded_stale_reports')
                      for x in digest.get(k, []) if x.get('market') == market]
        quality_issues = [{'index_id': x['index_id'], 'issues': ['质量状态%s' % x['quality_status']]}
                          for x in members if x['quality_status'] != 'ok']
        status = digest.get('market_collection_status', {}).get(market, {})
        groups.append({'market': market, 'name': LABELS[market], 'valid_count': len(valid),
                       'reported_count': len(members), 'expected_count': expected,
                       'complete': len(valid) == expected,
                       'valuation_distribution': dict(Counter(x['valuation_label'] for x in valid)),
                       'trend_distribution': dict(Counter(x['trend_label'] for x in valid)),
                       'excluded_reasons': exclusions + quality_issues,
                       'collection_status': status,
                       'summary': ''})
    from .overview_evidence import compact_valuation
    for group in groups:
        members = [x for x in per_index if x['market'] == group['market']]
        if group['market'] == 'CN':
            members = sorted([x for x in members if x['percentiles_5y_10y']['10y'] is not None], key=lambda x:x['percentiles_5y_10y']['10y'])
            members = members[:1] + members[-1:] if len(members) > 1 else members
        group['summary'] = '；'.join(compact_valuation(x) for x in members) or '未获取可描述的估值数值'
    rate_rows = []
    for x in per_index:
        if x['market'] != 'US':
            continue
        rate = x['risk_free_10y_pct']
        date = x['risk_free_as_of_date']
        source = x['risk_free_source']
        status = 'usable' if rate is not None and date and source else 'unavailable'
        if status == 'usable':
            try:
                import datetime as dt
                lag = (dt.date.fromisoformat(x['trade_date']) - dt.date.fromisoformat(date)).days
                if not 0 <= lag <= 7:
                    status = 'stale_or_future'
            except (ValueError, TypeError):
                status = 'unavailable'
        if status != 'usable':
            x['earnings_yield_minus_treasury_pct'] = None
        rate_rows.append({'index_id': x['index_id'], 'name': x['name'], 'treasury_yield_pct': rate,
                          'as_of_date': date, 'source': source, 'status': status,
                          'earnings_yield_pct': x['earnings_yield_pct'], 'valuation_as_of_date': x['valuation_as_of_date'],
                          'earnings_yield_minus_treasury_pct': x['earnings_yield_minus_treasury_pct']})
    usable_rates = {(r['treasury_yield_pct'], r['as_of_date'], r['source']) for r in rate_rows if r['status'] == 'usable'}
    rate_conflict = len(usable_rates) > 1
    rates_context = {'schema_version': 'treasury-valuation-context-v1', 'currency': 'USD', 'tenor_years': 10,
                     'rows': rate_rows, 'source_conflict': rate_conflict,
                     'usable': bool(usable_rates) and not rate_conflict,
                     'status': 'conflicting_sources' if rate_conflict else 'usable' if usable_rates else 'unavailable',
                     'limit': '仅作机会成本与估值诊断；盈利收益率不是股票总回报，利差不是预期超额收益。10年美债具有久期风险，美元收益不能视为人民币收益。'}
    result = {'schema_version': VERSION, 'rule_version': VERSION,
              'collection_run_id': fact_hash(digest.get('collection_run', {}))[:20],
              'generated_at': digest.get('generated_at'), 'market_groups': groups,
              'rates_context': rates_context, 'per_index': per_index, 'coverage': {g['market']: {'valid': g['valid_count'], 'expected': g['expected_count']} for g in groups},
              'evidence_ids': [x['evidence_id'] for x in per_index]}
    result['structured_fact_hash'] = fact_hash(result)
    return result


def build_changes(current, previous, label):
    result = {'schema_version': 'market-change-v1', 'comparison_basis': label,
              'comparison_report_id': (previous or {}).get('market_overview', {}).get('collection_run_id'),
              'changes': [], 'comparable_index_ids': []}
    if not previous or not previous.get('market_overview'):
        result['summary'] = '%s缺少可比综述，首次建立基准。' % label
        return result
    a, b = current['market_overview'], previous['market_overview']
    if a['rule_version'] != b.get('rule_version') or current['allocation_guidance']['rule_version'] != previous.get('allocation_guidance', {}).get('rule_version'):
        result['summary'] = '规则版本已变化，不能把版本差异当成行情变化。'
        return result
    old = {x['index_id']: x for x in b.get('per_index', [])}
    for x in a['per_index']:
        y = old.get(x['index_id'])
        if not y or any(x.get(k) != y.get(k) for k in ('return_series_kind', 'source', 'calculation_versions')):
            continue
        result['comparable_index_ids'].append(x['index_id'])
        fields = [k for k in ('percentiles_5y_10y', 'valuation_label', 'drawdown_pct', 'trend', 'confidence', 'risk', 'valuation_as_of_date', 'risk_free_10y_pct', 'risk_free_as_of_date', 'earnings_yield_minus_treasury_pct') if x.get(k) != y.get(k)]
        if fields:
            result['changes'].append({'index_id': x['index_id'], 'name': x['name'],
                                     'kind': '数据修订' if x['trade_date'] == y.get('trade_date') else '新交易日',
                                     'fields': fields, 'from_trade_date': y.get('trade_date'), 'to_trade_date': x['trade_date']})
    if current['allocation_guidance']['overall_stance'] != previous.get('allocation_guidance', {}).get('overall_stance'):
        result['changes'].append({'kind': '姿态变化', 'reason': '现有严格闸门或覆盖状态变化'})
    current_ids = {x['index_id'] for x in a['per_index']}
    if current_ids != set(old):
        result['changes'].append({'kind': '覆盖变化', 'added': sorted(current_ids - set(old)), 'removed': sorted(set(old) - current_ids)})
    result['summary'] = ('较%s，主要判断未变；相同交易日不重复描述为新行情。' % label if not result['changes']
                         else '较%s：%s。' % (label, '；'.join((x.get('name', '') + x['kind']) for x in result['changes'])))
    if not result['comparable_index_ids']:
        result['summary'] = '缺少相同来源、序列及版本的指数，暂不可比；' + result['summary']
    return result
