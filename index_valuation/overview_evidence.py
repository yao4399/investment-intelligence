"""Numeric, unit-labelled evidence for the explanation layer (no scoring rules)."""


def value(n, digits=2, suffix='', signed=False):
    if n is None:
        return '不可得'
    return (('%+.' if signed else '%.') + str(digits) + 'f%s') % (n, suffix)


def valuation_text(x, pb=True):
    p = x['percentiles_5y_10y']
    text = 'PE %s；历史分位：5年%s、10年%s' % (value(x['pe_ttm'], 2, '倍'), value(p['5y'], 1, '%'), value(p['10y'], 1, '%'))
    if pb and x.get('pb_lf') is not None:
        b = x.get('pb_percentiles_5y_10y', {})
        text += '；PB %s（5年%s、10年%s）' % (value(x['pb_lf'], 2, '倍'), value(b.get('5y'), 1, '%'), value(b.get('10y'), 1, '%'))
    return text


def compact_valuation(x):
    return '%s：%s' % (x['name'], valuation_text(x, pb=False))


def position_text(x):
    return '距%s前高%s；20日%s、60日%s；%s' % (
        x['return_series_label'], value(x['drawdown_pct'], 1, '%', True),
        value(x['return_20d_pct'], 1, '%', True), value(x['return_60d_pct'], 1, '%', True), x['trend_label'])


def quality_text(x):
    labels = {'ok': '当前数据可用', 'segmented_history': '历史行情有缺口，只能使用较连续的一段，历史比较仅作参考',
              'stale': '行情较旧，不能代表当前水位', 'unknown': '数据质量尚未核实'}
    return labels.get(x['quality_status'], '数据质量受限，需核实原因')


def timing_text(x):
    return {'strict_provider_point_in_time': '供应商提供了各历史时点的数据',
            'live_shadow_validated': '已通过实时记录和预测结果检验',
            'unknown': '尚未确认历史数据在当时是否已公开'}.get(
                x['pit_quality'], '历史数据可能包含供应商后来整理或修订的值')


def constraint_text(x):
    """Short explanation; exact validation counts live in a separate evidence table."""
    confidence = x['confidence']
    lead = {'high': '高置信度，预测仍有不确定性。', 'medium': '中等置信度，预测仍可能出错。',
            'low': '低置信度，仅观察。'}.get(confidence, '预测可靠性尚无法评估，仅观察。')
    v = x.get('validation', {})
    pending = x['pit_quality'] not in {'strict_provider_point_in_time', 'live_shadow_validated'}
    reasons = []
    if pending:
        if v.get('mature_forecasts') == 0:
            reasons.append('实时跟踪的半年预测还没有实际结果可核验')
        elif (v.get('live_trade_dates') is not None and v.get('required_trade_dates') is not None
              and v['live_trade_dates'] < v['required_trade_dates']):
            reasons.append('持续跟踪时间还不够长')
        if x['pit_quality'] == 'unknown':
            reasons.append('历史数据在当时是否已公开也未确认')
        else:
            reasons.append('历史数据也可能含后续修订')
    if x['quality_status'] == 'segmented_history':
        reasons.append('历史行情还有缺口')
    elif x['quality_status'] != 'ok':
        reasons.append(quality_text(x))
    if reasons:
        lead += '，'.join(reasons) + '。'
    if confidence not in {'high','medium'} or pending or x['quality_status'] != 'ok':
        lead += '暂不作为加仓依据。'
    else:
        lead += '仍需结合趋势和下行情景判断。'
    return lead


def plain_risk_text(text):
    # Translate known diagnostics only; unknown risk notes and every number remain intact.
    return {
        '真实vintage正在积累，历史训练仍含回填数据': '实时跟踪时间还较短，历史预测效果仍需验证。',
        '历史序列存在分段或回填限制': '历史行情有缺口，部分数据也可能是后来整理或修订的，历史比较仅作参考。',
        '预测不足，保持观察': '现有数据还不足以支持可靠预测，先观察。',
    }.get(text, text)


def validation_table(overview):
    """Group identical tracking counts within a market, never extrapolate a representative."""
    from collections import defaultdict
    groups = defaultdict(list)
    keys = ('live_trade_dates','required_trade_dates','live_months','required_months','mature_forecasts')
    for x in overview['per_index']:
        groups[(x['market'],) + tuple(x.get('validation', {}).get(k) for k in keys)].append(x)
    names = {'US':'美股宽基','CN_BROAD':'A股宽基','CN':'A股行业'}
    rows = []
    for key, members in groups.items():
        market, days, needed_days, months, needed_months, mature = key
        all_members = [x for x in overview['per_index'] if x['market'] == market]
        name = (names[market] + '（%d项）' % len(members) if len(members) == len(all_members)
                else '、'.join(x['name'] for x in members))
        days_text = '未记录' if days is None else '记录%d天' % days
        if needed_days is not None:
            days_text += '\n至少%d天' % needed_days
        elif days is not None:
            days_text += '\n验证要求未记录'
        months_text = '未记录' if months is None else '跨%d个月' % months
        if needed_months is not None:
            months_text += '\n至少%d个月' % needed_months
        elif months is not None:
            months_text += '\n验证要求未记录'
        result_text = '未记录' if mature is None else '%d期可核对' % mature
        rows.append((name, days_text, months_text, result_text))
    return rows


def valuation_notes(items):
    from collections import defaultdict
    grouped = defaultdict(list)
    for x in items:
        grouped[(x['market'], x['trade_date'], x['valuation_as_of_date'], x['observation_frequency'])].append(x)
    rows = []
    labels = {'US':'美股宽基','CN_BROAD':'A股宽基','CN':'所列行业'}
    for (market,day,as_of,frequency), group in grouped.items():
        all_items = [x for x in items if x['market'] == market]
        label = (labels[market] + '（%d项）' % len(group) if len(group)==len(all_items)
                 else '、'.join(x['name'] for x in group))
        rows.append((label, '行情截至%s；PE截至%s（%s）。' % (day, as_of or '未记录',
                     {'monthly':'月频','daily':'日频'}.get(frequency,'频率未记录'))))
    limited = [x for x in items if x['quality_status'] != 'ok']
    if limited:
        rows.append(('数据提醒', '所列表中%d项资料受限，历史比较仅作参考；具体原因见各指数明细。' % len(limited)))
    return rows


def observation_explanation(overview, guidance):
    members = overview['per_index']
    if not members:
        return '本批次没有可核验的市场数据，暂不能形成配置判断。'
    counts = [(sum(x['confidence'] not in {'high','medium'} for x in members), '预测暂不够可靠'),
              (sum(x['trend'] != 'persistent_up' for x in members), '尚未确认持续上涨'),
              (sum(x['pit_quality'] not in {'strict_provider_point_in_time','live_shadow_validated'} for x in members), '历史数据版本还需验证')]
    reasons = ['%d项%s' % (n,label) for n,label in counts if n]
    if reasons:
        return '本期覆盖%d项，%s。同一项可能有多个问题（原因可重叠）。' % (len(members), '，'.join(reasons))
    if not guidance['eligible_index_ids']:
        return '估值和趋势可供参考，但没有方向通过全部收益与风险要求，暂不据此加快投入。'
    return '本期有%d项通过现有配置条件，仍需核对下行情景与购买费用，预测不能保证结果。' % len(guidance['eligible_index_ids'])


def sample_text(x):
    episodes = '独立行情数量未记录' if x['episode_count'] is None else '%d段独立行情' % x['episode_count']
    oos = x.get('validation', {}).get('oos_count')
    return episodes + ('；历史预测检查次数未记录' if oos is None else '；%d次不重叠的历史预测检查' % oos)

def risk_text(x):
    f = x.get('forecast', {})
    if f.get('return_6m_pct') is None:
        return '数据不足，半年收益不可估。'
    label = '半年历史收益中位' if f.get('method') in {'historical_median','bucketed_historical_cohort','historical_baseline','legacy_bucket',None} else '半年模型点估计'
    return '%s%s；%s%s；压力情景回撤%s，回本需%s' % (
        label, value(f['return_6m_pct'], 1, '%', True), f.get('downside_label') or '下行情景',
        value(f.get('downside_pct'), 1, '%', True), value(x['risk']['stress_drawdown_pct'], 1, '%', True),
        value(x['risk']['recovery_required_pct'], 1, '%', True))


def market_evidence(overview, market):
    members = [x for x in overview['per_index'] if x['market'] == market]
    # Broad indexes all have their own rows. Sector extremes are descriptive, not a buy ranking.
    if market != 'CN':
        order = {'US_SP500':0, 'US_NDX':1, 'US_DJI':2, 'CN_CSI300':0,'CN_CSI500':1,'CN_CSI1000':2,'CN_CHINEXT':3,'CN_STAR50':4}
        return sorted(members, key=lambda x: (order.get(x['index_id'], 99), x['index_id']))
    eligible = [x for x in members if x['percentiles_5y_10y']['10y'] is not None]
    ranked = sorted(eligible, key=lambda x: (x['percentiles_5y_10y']['10y'], x['index_id']))
    ids = {x['index_id'] for x in ranked[:2] + ranked[-2:]}
    return [x for x in ranked if x['index_id'] in ids]
