"""Immutable v1 rendering contract for previously frozen reports."""
from .mainland_brief import validate_macro, sealed, _water, STATUS_LABELS
VERSION = 'mainland-reference-v1'
REFERENCE = (
    ('cash', '现金 / 货币', 20, '人民币存款、货币基金；留出流动性'),
    ('bonds', '人民币短债', 40, '国债、1–3年政金债基金；少承担久期风险'),
    ('cn', 'A股宽基', 20, '境内宽基ETF / 联接；避免行业集中'),
    ('us', '海外宽基', 15, '人民币QDII；核对限额、汇率与溢价'),
    ('gold', '黄金', 5, '境内黄金ETF；小比例分散风险'),
)

def build_brief(overview, guidance, digest):
    macro = validate_macro(digest.get('mainland_macro'))
    rate = macro['cn_treasury']
    usable = rate.get('status') == 'usable'
    if usable:
        yields = rate['yields']
        domestic = '人民币国债1年%.2f%% / 10年%.2f%%（%s）。' % (
            yields['1y_pct'], yields['10y_pct'], rate['as_of_date'])
    else:
        domestic = '人民币国债利率：%s；不据此调整比例。' % STATUS_LABELS.get(rate.get('status'), '状态待核')
    us_rates = overview.get('rates_context', {})
    rates = [r for r in us_rates.get('rows', []) if r.get('status') == 'usable']
    if us_rates.get('status') == 'usable' and rates:
        r = rates[0]
        foreign = '美元美债10年%.2f%%（%s），不是人民币收益。' % (r['treasury_yield_pct'], r['as_of_date'])
    else:
        foreign = '美债利率本批不可用；暂不比较中美利率。'
    allowed = set(guidance['eligible_index_ids'])
    names = [x['name'] for x in overview['per_index'] if x['index_id'] in allowed and x['market'] in {'US', 'CN_BROAD'}]
    stance = ('以现金和人民币短债打底；%s通过原有条件，可分批评估，仍需核对购买限制。' % '、'.join(names) if names else
              '本期先稳后进：现金与人民币短债打底，股票暂不加快投入。')
    actions = {}
    for market, key in [('CN_BROAD','cn'), ('US','us')]:
        candidates = [x['name'] for x in overview['per_index'] if x['market'] == market and x['index_id'] in allowed]
        actions[key] = ('可分批评估：' + '、'.join(candidates)) if candidates else '仅观察，不据此加仓'
    rows = []
    for key, name, weight, path in REFERENCE:
        action = actions.get(key, {'cash': '留作流动性与待投入资金', 'bonds': '优先核对短久期与信用质量',
                                  'gold': '仅分散参考；历史水位未核验'}.get(key))
        rows.append({'asset': key, 'name': name, 'weight_pct': weight, 'path': path, 'action': action})
    dates = '；'.join('%s %s（%d/%d项%s）' % (g['name'],
                    digest.get('market_trade_dates', {}).get(g['market'], '本批缺失'),
                    g['reported_count'], g['expected_count'],
                    '，部分缺失' if g['reported_count'] < g['expected_count'] else '')
                    for g in overview['market_groups'] if g['market'] in {'CN_BROAD', 'US'})
    return sealed({'schema_version': VERSION, 'policy_type': 'fixed_reference_not_optimized',
        'headline': stance, 'reference_rows': rows, 'equity_eligible_ids': sorted(allowed),
        'horizon': '适用：至少5年的长期资金；三年内要用的钱不套用此比例。',
        'risk': '仍可能出现两位数亏损；债券、黄金也会跌，长期持有不保本。',
        'policy_note': '合计100%的长期规划参考，不要求今天买满，也未证明是最优比例。',
        'execution': '未满足条件或限购的部分，待投入资金先留现金/货币工具；不为凑比例追涨或追溢价。',
        'water_rows': [('A股水位', _water(overview, 'CN_BROAD')), ('美股水位', _water(overview, 'US')),
                       ('国内利率', domestic), ('海外利率', foreign)],
        'dates': dates, 'macro': macro,
        'water_note': '分位越高，估值相对自身历史越贵。所列指数只说明各自水位，不代表全市场平均；完整水位见表格。',
        'scope_limit': '覆盖人民币现金、短债、A股宽基、海外宽基和黄金；未覆盖资产不作最优比较。未核验黄金长期水位，不判断贵便宜。',
        'source_hashes': {'overview': overview.get('structured_fact_hash'), 'guidance': guidance.get('structured_fact_hash'),
                          'macro': macro.get('structured_fact_hash')},
        'stress_example': {'asset_returns_pct': {'cash':0, 'bonds':-5, 'cn':-40, 'us':-45, 'gold':-25},
                           'portfolio_return_pct': -18.0, 'kind': 'hypothetical_not_backtest'}})

