"""Expected PEG from explicitly sourced, compatible consensus growth only."""
import math
from datetime import date

VERSION = 'expected-peg-display-v1'
GROWTH_FIELDS = {
    'expected_earnings_growth_pct': None,
    'earnings_growth_as_of_date': None,
    'earnings_growth_source': None,
    'earnings_growth_horizon_years': None,
    'earnings_growth_methodology_id': None,
    'earnings_growth_basis': None,
}
LIMITATION = '预期PEG仅供研究，不参与评分；预测增速可能修订，不代表收益保证'


def number(value):
    try:
        n = float(value)
        return n if math.isfinite(n) else None
    except (ValueError, TypeError):
        return None


def _date(value):
    try:
        return date.fromisoformat(str(value)[:10])
    except (ValueError, TypeError):
        return None


def expected_peg(row):
    result = dict(version=VERSION, value=None, status='unavailable', reason=None,
                  pe_ttm=number(row.get('pe_ttm')), pe_basis='TTM',
                  valuation_as_of_date=str(row.get('valuation_as_of_date') or ''),
                  growth_pct=number(row.get('expected_earnings_growth_pct')),
                  growth_as_of_date=row.get('earnings_growth_as_of_date'),
                  source=row.get('earnings_growth_source'),
                  horizon_years=number(row.get('earnings_growth_horizon_years')),
                  growth_basis=row.get('earnings_growth_basis'),
                  limitation=LIMITATION, scoring_status='display_only')

    def unavailable(reason):
        result['reason'] = reason
        return result

    growth = result['growth_pct']
    if growth is None:
        return unavailable('缺少可靠的一致预期盈利增速')
    if growth <= 0:
        return unavailable('预期盈利增速非正，PEG不适用')
    pe = result['pe_ttm']
    if pe is None or pe <= 0:
        return unavailable('PE缺失或非正，PEG不适用')
    if result['growth_basis'] != 'analyst_consensus_eps_cagr':
        return unavailable('缺少分析师一致预期EPS年化增速口径')
    if result['horizon_years'] is None or result['horizon_years'] <= 0:
        return unavailable('缺少盈利预测期限')
    source = result['source']
    if not isinstance(source, str) or not source.strip():
        return unavailable('缺少盈利预测来源')
    method = row.get('earnings_growth_methodology_id')
    if not isinstance(method, str) or not method.strip() or method != row.get('methodology_id'):
        return unavailable('盈利预测与指数PE的聚合口径未匹配')
    growth_day = _date(result['growth_as_of_date'])
    valuation_day = _date(row.get('valuation_as_of_date'))
    trade_day = _date(row.get('trade_date'))
    if not growth_day or not valuation_day or not trade_day:
        return unavailable('缺少有效的预测、估值或交易日期')
    if growth_day != valuation_day or growth_day > trade_day:
        return unavailable('盈利预测与PE日期不一致或晚于交易日')
    value = pe / growth  # percentage points: 20% is 20, not 0.20
    if not math.isfinite(value):
        return unavailable('PEG非有限值')
    result.update(value=value, status='available')
    return result


def peg_text(valuation):
    p = valuation.get('expected_peg') or {}
    if p.get('status') == 'available' and number(p.get('value')) is not None:
        return '%.2f（TTM PE / 未来%g年一致预期EPS年化增速%+.2f%%；截至%s；%s）' % (
            p['value'], p['horizon_years'], p['growth_pct'], p['growth_as_of_date'], p['source'])
    return '不可得：' + (p.get('reason') or '此报告未记录可靠盈利预测')


HISTORICAL_VERSION = 'historical-peg-proxy-v1'
HISTORICAL_METHODS = {
    'csi_800_official_price_tri_rolling_pe_v1',
    'csi_official_broad_price_tri_rolling_pe_v1',
    'csi_official_price_tri_rolling_pe_v1',
}
HISTORICAL_LIMITATION = '低置信度历史隐含盈利代理；换样、除数和亏损股处理会影响结果；非未来盈利预测，非严格PIT，不参与评分'


def historical_peg(frame, as_of):
    import pandas as pd

    result = dict(version=HISTORICAL_VERSION, value=None, status='unavailable', reason=None,
                  as_of_date=None, base_date=None, growth_pct=None, source=None,
                  methodology_id=None, pe_ttm=None, base_pe_ttm=None,
                  price_close=None, base_price_close=None, horizon_years=1,
                  confidence='low', limitation=HISTORICAL_LIMITATION,
                  scoring_status='display_only')

    def unavailable(reason, status='unavailable'):
        result.update(reason=reason, status=status)
        return result

    required = {'trade_date', 'index_id', 'close', 'pe_ttm', 'valuation_as_of_date', 'methodology_id', 'source'}
    if frame.empty or not required.issubset(frame.columns):
        return unavailable('缺少同口径价格、PE或日期')
    data = frame.copy()
    data['trade_date'] = pd.to_datetime(data['trade_date'], errors='coerce')
    data = data[data['trade_date'] <= pd.Timestamp(as_of)].sort_values('trade_date')
    if data.empty:
        return unavailable('报告日期前无可用数据')
    if data['index_id'].isna().any() or data['index_id'].nunique() != 1 or data['trade_date'].duplicated().any():
        return unavailable('指数不唯一或日期重复')
    current = data.iloc[-1]
    result.update(as_of_date=current['trade_date'].strftime('%Y-%m-%d'),
                  source=current['source'], methodology_id=current['methodology_id'])
    if current['methodology_id'] not in HISTORICAL_METHODS:
        return unavailable('当前PE非可比的官方整体日频口径（等权或月度数据不混算）')
    target = current['trade_date'] - pd.DateOffset(years=1)
    candidates = data[(data['trade_date'] <= target) & (data['trade_date'] >= target - pd.Timedelta(days=10))]
    if candidates.empty:
        return unavailable('缺少一年前可比数据（向前最多10个自然日）')
    base = candidates.iloc[-1]
    result['base_date'] = base['trade_date'].strftime('%Y-%m-%d')
    window = data[data['trade_date'] >= base['trade_date']]
    for field in ('source', 'methodology_id'):
        if window[field].isna().any() or window[field].astype(str).str.strip().eq('').any() or window[field].nunique() != 1:
            return unavailable('比较区间数据来源或方法学发生变化')
    for row in (base, current):
        if pd.to_datetime(row['valuation_as_of_date'], errors='coerce') != row['trade_date']:
            return unavailable('PE日期与价格日期不一致')
    pe, old_pe = number(current['pe_ttm']), number(base['pe_ttm'])
    close, old_close = number(current['close']), number(base['close'])
    if any(x is None or x <= 0 for x in (pe, old_pe, close, old_close)):
        return unavailable('PE或价格缺失、非正或非有限')
    result.update(pe_ttm=pe, base_pe_ttm=old_pe, price_close=close, base_price_close=old_close)
    earnings, old_earnings = close / pe, old_close / old_pe
    if not all(math.isfinite(x) and x > 0 for x in (earnings, old_earnings)):
        return unavailable('隐含盈利非有限或数值下溢')
    growth = (earnings / old_earnings - 1) * 100
    if not math.isfinite(growth):
        return unavailable('隐含盈利增长率非有限')
    result['growth_pct'] = growth
    if growth <= 0:
        return unavailable('历史隐含盈利同比非正，PEG不适用', 'not_applicable')
    peg = pe / growth
    if not math.isfinite(peg) or peg <= 0:
        return unavailable('PEG非有限或数值下溢')
    result.update(value=peg, status='research_proxy')
    return result


def historical_peg_text(valuation):
    p = valuation.get('historical_peg') or {}
    if p.get('status') == 'research_proxy' and number(p.get('value')) is not None:
        return '%.2f（低置信度历史代理；隐含盈利同比%+.2f%%；%s对比%s；%s）' % (
            p['value'], p['growth_pct'], p['as_of_date'], p['base_date'], p['source'])
    if p.get('status') == 'not_applicable':
        return '不适用：隐含盈利同比%+.2f%%（%s对比%s）' % (p['growth_pct'], p['as_of_date'], p['base_date'])
    return '不可得：' + (p.get('reason') or '此报告未记录历史PEG证据')
