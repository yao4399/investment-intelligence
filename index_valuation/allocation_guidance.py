"""Explain existing validated gates; do not invent weights or read user holdings."""
from .market_overview import fact_hash
from .overview_evidence import compact_valuation, position_text, constraint_text, risk_text, market_evidence, value

VERSION = 'allocation-numeric-evidence-v3'


def build_guidance(overview, strict_references):
    groups = {g['market']: g for g in overview['market_groups']}
    refs = {x['index_id']: x for x in strict_references if x.get('is_strong_attention') and x.get('confidence') in {'high', 'medium'}}
    eligible = [x for x in overview['per_index'] if x['index_id'] in refs
                and groups[x['market']]['complete'] and x['quality_status'] == 'ok'
                and x['confidence'] in {'high', 'medium'} and x['trend'] == 'persistent_up'
                and x['pit_quality'] in {'strict_provider_point_in_time', 'live_shadow_validated'}]
    stance = ('存在有条件增配评估依据：' + '、'.join(x['name'] for x in eligible) + '，先核对下行情景与购买条件' if eligible else
              '暂无充分依据调整：本期严格可配置方向0个，新增资金不按榜单加速投入；以宽基分散为基础，行业保留观察')
    directions = []
    for market, g in groups.items():
        members = [x for x in overview['per_index'] if x['market'] == market]
        choices = [x for x in eligible if x['market'] == market]
        if choices:
            conclusion = '、'.join(x['name'] for x in choices) + '通过原有严格闸门，可分阶段评估；先核对下行情景和产品可买性。'
        else:
            conclusion = '严格可配置方向0个；新增资金暂不依据本报告加速投入，保留研究观察。'
        # Data availability is distinct from quality/validation eligibility.
        availability = '%s已纳入%d/%d项；严格质量覆盖%d/%d（历史断点等会阻止配置，不能解释为没有估值数据）。' % (
            g['name'], len(members), g['expected_count'], g['valid_count'], g['expected_count'])
        evidence = [compact_valuation(x) + '；' + position_text(x) for x in market_evidence(overview, market)]
        constraints = [x['name'] + '：' + constraint_text(x) for x in market_evidence(overview, market)]
        risks = [x['name'] + '：' + risk_text(x) for x in market_evidence(overview, market)]
        directions.append({'market': market, 'text': availability + conclusion,
                           'conclusion': conclusion, 'availability': availability,
                           'supporting_evidence': evidence, 'risk_evidence': risks, 'constraints': constraints,
                           'eligible_index_ids': [x['index_id'] for x in choices],
                           'evidence_ids': [x['evidence_id'] for x in members]})
    failed = [{'index_id': x['index_id'], 'reasons': [r for r in (
        '综合置信度不足' if x['confidence'] not in {'high', 'medium'} else None,
        '严格PIT/真实影子与预测校准未就绪' if x['pit_quality'] not in {'strict_provider_point_in_time', 'live_shadow_validated'} else None,
        '持续上升趋势未确认' if x['trend'] != 'persistent_up' else None,
        '未通过现有严格可配置闸门' if x['index_id'] not in refs else None,
        '市场覆盖不足' if not groups[x['market']]['complete'] else None,
        '质量降级' if x['quality_status'] != 'ok' else None) if r]} for x in overview['per_index'] if x not in eligible]
    rates = overview.get('rates_context', {})
    usable = [r for r in rates.get('rows', []) if r['status'] == 'usable'] if rates.get('usable') else []
    if usable:
        representative = usable[0]
        comparisons = ['%s盈利收益率%s，减美债利率%s个百分点（PE截至%s）' % (
            r['name'], value(r['earnings_yield_pct'], 2, '%'),
            value(r['earnings_yield_minus_treasury_pct'], 2, signed=True), r['valuation_as_of_date'] or '未记录') for r in usable]
        rates_guidance = '10年美债%.2f%%（%s）；%s。' % (
            representative['treasury_yield_pct'], representative['as_of_date'], '；'.join(comparisons))
        rates_guidance += '盈利收益率不是总回报，利差仅作估值缓冲诊断；不据此自动减配或增配。'
    else:
        rates_guidance = '美债利率缺失、陈旧或来源冲突，本次不作股债利差判断；不把未知利率当作零。'
    validation_progress = []
    for market in groups:
        representative = next(iter(market_evidence(overview, market)), None)
        if not representative:
            continue
        v = representative.get('validation', {})
        progress = ('真实留存%s/%s个交易日、%s/%s个月；已成熟半年预测%s个' % (
            v['live_trade_dates'], v['required_trade_dates'], v.get('live_months', '未记录'),
            v.get('required_months', '未记录'), v.get('mature_forecasts', '未记录'))
            if v.get('live_trade_dates') is not None and v.get('required_trade_dates') is not None else '原报告未记录真实留存/成熟预测计数')
        validation_progress.append(representative['name'] + '：' + progress)
    result = {'schema_version': VERSION, 'rule_version': VERSION,
              'readiness': 'conditional_research' if eligible else 'insufficient_adjustment_evidence',
              'validation_progress': validation_progress, 'overall_stance': stance, 'rates_guidance': rates_guidance, 'market_directions': directions,
              'eligible_index_ids': [x['index_id'] for x in eligible],
              'core_satellite_notes': '宽基承担分散角色；行业暴露更集中。中美宽基成分可能重叠，三个美股指数不能当作三份独立分散。保留必要流动性，但本系统未计算最优股债现金比例。',
              'new_money_pacing': ('只对通过闸门的方向分阶段评估，先核对费用、额度与承受的路径损失。' if eligible else
                                  '新增资金不因榜单名次加速；没有合格候选不等于看空、清仓或全部转为现金。'),
              'trigger_conditions': ['趋势持续上升确认，同时收益下限与路径风险通过原有闸门。',
                                     '严格PIT或真实影子与成熟预测校准通过后，才重新评估配置依据。',
                                     '来源、日期、覆盖或置信度降级时撤回积极评估；高估值或接近前高单独出现不触发减配。'],
              'failed_gates': failed, 'evidence_ids': [x['evidence_id'] for x in eligible]}
    result['structured_fact_hash'] = fact_hash(result)
    return result


def local_narrative(overview, guidance):
    members = overview['per_index']
    n = len(members)
    low = sum(x['confidence'] not in {'high', 'medium'} for x in members)
    pit = sum(x['pit_quality'] not in {'strict_provider_point_in_time', 'live_shadow_validated'} for x in members)
    trend = sum(x['trend'] != 'persistent_up' for x in members)
    facts = [
        '配置结论：' + guidance['overall_stance'] + '。严格可配置方向%d/%d；低或不可估置信度%d项，PIT/真实留存验证未通过%d项，持续上升未确认%d项（原因可重叠）。%s' % (
            len(guidance['eligible_index_ids']), n, low, pit, trend, guidance['new_money_pacing']),
        '美股水位：' + ('；'.join(compact_valuation(x) for x in market_evidence(overview, 'US')) or '本批次未纳入美股数据') + '。',
        'A股水位：' + ('；'.join(compact_valuation(x) for x in market_evidence(overview, 'CN_BROAD')) or '本批次未纳入A股宽基数据') + '。行业分位见下表，仅与各行业自身历史比较。',
        guidance['rates_guidance'] + '配置依据和预测限制逐市场列在下表；低置信度只能观察。']
    return {'schema_version': 'overview-narrative-v1', 'template_version': 'overview-template-numeric-v3',
            'structured_fact_hash': fact_hash({'overview': overview['structured_fact_hash'], 'guidance': guidance['structured_fact_hash']}),
            'provider': 'local_template', 'validation_status': 'deterministic',
            'facts': facts, 'text': ''.join(facts)}


def legacy_narrative(overview, guidance):
    china = [g for g in overview['market_groups'] if g['market'] != 'US']
    us = next(g for g in overview['market_groups'] if g['market'] == 'US')
    china_text = '、'.join('%s%d/%d有效%s' %
                           (g['name'], g['valid_count'], g['expected_count'],
                            '（' + '、'.join('%s%d项' % (k,v) for k,v in g['valuation_distribution'].items()) + '）' if g['valid_count'] else '') for g in china)
    us_items = [x for x in overview['per_index'] if x['market'] == 'US' and x['quality_status'] == 'ok']
    us_text = '美股%d/%d有效：%s' % (us['valid_count'], us['expected_count'],
                                   '、'.join('%s%d项' % (k,v) for k,v in us['valuation_distribution'].items()) or '暂不评估')
    losses = [abs(x['drawdown_pct']) for x in us_items if x['drawdown_pct'] is not None and x['drawdown_pct'] <= 0]
    if losses:
        us_text += '；距参考收益前高回撤%.1f%%–%.1f%%' % (min(losses),max(losses))
    if us['trend_distribution']:
        us_text += '；' + '、'.join('%s%d项' % (k,v) for k,v in us['trend_distribution'].items())
    rates = overview.get('rates_context', {})
    rate = next((r for r in rates.get('rows', []) if r['status'] == 'usable'), None) if rates.get('usable') else None
    rate_text = ('10年美债%.2f%%（%s），与权益估值共同评估。' % (rate['treasury_yield_pct'],rate['as_of_date'])) if rate else '利率证据不足，暂不作利差判断。'
    facts = [china_text + ('；覆盖不足。' if any(not g['complete'] for g in china) else '。'),
             us_text + '。', '配置判断：' + guidance['overall_stance'] + '。',
             rate_text + '置信度/PIT闸门仍有效，榜单不是仓位比例。']
    return {'schema_version': 'overview-narrative-v1', 'template_version': 'overview-template-v1',
            'structured_fact_hash': fact_hash({'overview': overview['structured_fact_hash'], 'guidance': guidance['structured_fact_hash']}),
            'provider': 'local_template', 'validation_status': 'deterministic',
            'facts': facts, 'text': ''.join(facts)}


def validate_narrative_response(response, local, stance):
    # Closed vocabulary: model can arrange explanations, never change a fact or direction.
    return (isinstance(response, dict) and set(response) == {'fact_hash', 'stance', 'sentence_ids'} and
            response['fact_hash'] == local['structured_fact_hash'] and response['stance'] == stance and
            isinstance(response['sentence_ids'], list) and all(type(x) is int for x in response['sentence_ids']) and
            sorted(response['sentence_ids']) == list(range(len(local['facts']))) and response['sentence_ids'][0] == 0)


def explain(overview, guidance, config_path=None, caller=None):
    local = local_narrative(overview, guidance)
    if not config_path:
        local['fallback_reason'] = '未请求大模型'
        return local
    try:
        import json
        from pathlib import Path
        from weibo_archive import call_deepseek_text, deepseek_configured
        config = json.loads(Path(config_path).read_text())
        if not deepseek_configured(config):
            raise ValueError('模型未启用')
        model = config.get('model') or 'deepseek-flash'
        config = dict(config, timeout=min(20, float(config.get('timeout') or 20)))
        payload = {'fact_hash': local['structured_fact_hash'], 'stance': guidance['overall_stance'], 'sentences': local['facts']}
        text = (caller or call_deepseek_text)(config, [
            {'role': 'system', 'content': '你只安排已验证综述句的阅读顺序，首句为0。只输出JSON，三个键fact_hash、stance原样回传，sentence_ids是0到3的完整排列。禁止添加文字或改变数字、方向、置信度。'},
            {'role': 'user', 'content': json.dumps(payload, ensure_ascii=False)}], max_tokens=250, thinking=False, purpose='index_market_overview_v1')
        response = json.loads(text or '')
        if not validate_narrative_response(response, local, guidance['overall_stance']):
            raise ValueError('事实合同不通过')
        return dict(local, provider=model, validation_status='validated_closed_facts', text=''.join(local['facts'][i] for i in response['sentence_ids']))
    except Exception as exc:
        # Do not leak keys, prompts or provider response into the user report.
        return dict(local, fallback_reason=type(exc).__name__, validation_status='fallback')
