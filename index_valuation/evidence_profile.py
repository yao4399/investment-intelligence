"""Separate available market facts from historical integrity and forecast validation."""
import math
import datetime as dt
from .mainland_brief import validate_macro
from .overseas_assets import product_references

VERSION = 'allocation-evidence-profile-v1'


def finite(x):
    return isinstance(x, (int, float)) and not isinstance(x, bool) and math.isfinite(x)


def build_profile(digest):
    overview = digest['market_overview']
    snapshots = digest.get('report_snapshots', {})
    markets = []
    for group in overview['market_groups']:
        members = [x for x in overview['per_index'] if x['market'] == group['market']]
        required = digest.get('market_trade_dates', {}).get(group['market'])
        fresh = [x for x in members if required and x.get('trade_date') == required and x.get('quality_status') != 'stale']
        pe = [x for x in fresh if finite(x.get('pe_ttm')) and x['pe_ttm'] > 0]
        historical = [x for x in pe if all(finite(x.get('percentiles_5y_10y', {}).get(k)) for k in ('5y', '10y'))]
        trends = [x for x in fresh if x.get('trend_label') not in {None, '不可估'}]
        available = min(len(historical), len(trends))
        status = 'available' if available == group['expected_count'] else 'partial' if available else 'unavailable'
        history = []
        for x in members:
            p = snapshots.get(x['index_id'], {}).get('position', {})
            history.append({'name': x['name'], 'segment_start': p.get('series_segment_start'),
                'excluded_earlier_rows': p.get('dropped_disconnected_rows'),
                'quality_status': x.get('quality_status')})
        short_history = []
        for h, x in zip(history, members):
            try:
                years = (dt.date.fromisoformat(x['trade_date'][:10]) - dt.date.fromisoformat(h['segment_start'][:10])).days / 365.25
                if years < 10:
                    short_history.append({'name': h['name'], 'available_years': round(years, 1),
                                          'note': '十年窗口只包含现有历史，不能称为完整十年分位。'})
            except (TypeError, ValueError, KeyError):
                continue
        markets.append({'market': group['market'], 'name': group['name'], 'expected': group['expected_count'],
                        'current': len(fresh), 'pe': len(pe), 'historical_percentiles': len(historical),
                        'trends': len(trends), 'basis_status': status, 'history': history, 'short_history': short_history,
                        'note': '当前资料完整性与历史断点、预测有效性分别检查；资料可用不代表预测准确。'})
    cn = validate_macro(digest.get('mainland_macro'))['cn_treasury']
    us = overview.get('rates_context', {})
    products = product_references(digest.get('fund_purchase') or {})
    diagnostics = [snapshots.get(x['index_id'], {}).get('model_diagnostics', {}).get('live_prediction_calibration', {})
                   for x in overview['per_index']]
    passed = sum(d.get('status') == 'validated' and d.get('model_upgrade_allowed') is True for d in diagnostics)
    mature = [x.get('validation', {}).get('mature_forecasts') for x in overview['per_index']]
    maximum = max([int(x) for x in mature if finite(x)] or [0])
    prediction = 'validated' if diagnostics and passed == len(diagnostics) else 'awaiting_outcomes' if maximum == 0 else 'limited'
    return {'schema_version': VERSION, 'markets': markets,
            'rates': {'cn': cn.get('status', 'not_collected'), 'us': us.get('status', 'unavailable')},
            'foreign_bonds': {'public_fee_count': sum(p['annual_fixed_fees_pct'] is not None for p in products),
                             'product_count': len(products), 'account_quota': 'unknown', 'portfolio_credit': 'not_verified'},
            'gold': 'not_verified',
            'prediction': {'status': prediction, 'passed_indexes': passed, 'total_indexes': len(diagnostics),
                           'max_mature_half_year_forecasts_per_index': maximum,
                           'note': '历史回填可支持历史比较，无法补造真实时点记录及尚未发生的未来结果。'}}


def profile_rows(profile):
    markets = profile['markets']
    total = sum(x['expected'] for x in markets)
    facts = '行情%d/%d项；历史估值分位%d/%d项。' % (
        sum(x['current'] for x in markets), total, sum(x['historical_percentiles'] for x in markets), total)
    facts += '中美利率' + ('均可用。' if profile['rates']['cn'] == profile['rates']['us'] == 'usable' else '部分受限，见实际来源状态。')
    short = [h['name'] for m in markets for h in m.get('short_history', [])]
    if short:
        facts += '、'.join(short) + '历史不足十年，分位按已有区间计算。'
    eligible = [x['name'] for x in markets if x['market'] in {'US', 'CN_BROAD'} and x['basis_status'] == 'available']
    basis = ('、'.join(eligible) + '估值与趋势资料较完整。' if eligible else '股票配置资料部分可用，需按市场核实。')
    basis += '海外债的信用/账户额度、黄金水位仍待核实。'
    status = profile['prediction']['status']
    forecast = {'validated': '相关预测已通过实时结果检验，仍可能出错。',
                'awaiting_outcomes': '尚未验证：真实记录仍在积累，半年预测尚无成熟结果。',
                'limited': '验证不足：已有可核对结果，但尚未全部通过检验。'}[status]
    return [('市场事实', facts), ('配置依据', basis), ('预测验证', forecast)]
