"""Deterministic evidence admission, separate from AI weights and equity scores."""
import math

from .market_overview import fact_hash

VERSION = 'allocation-evidence-policy-v1'
FOREIGN_REASON = '人民币历史总回报、回撤修复与同期间基准比较尚未验证；信用、久期和对冲待核。'
FOREIGN_MISSING = ['人民币分红再投资总回报', '最大回撤与修复时间（保留未修复样本）',
                   '同期间现金/人民币短债风险收益比较', '最新信用、久期、汇率对冲及申赎成本']


def current_members(digest, market):
    day = digest.get('market_trade_dates', {}).get(market)
    collection = digest.get('market_collection_status', {}).get(market)
    allowed_statuses = {'updated', 'partial_updated'}
    scope = str(digest.get('delivery_scope') or '').upper()
    if scope == 'MORNING' and market in {'CN', 'CN_BROAD'}:
        allowed_statuses.add('previous_close_market_not_open')
    if collection and collection.get('status') not in allowed_statuses:
        return []
    def finite(n):
        return type(n) in (int, float) and math.isfinite(n)
    return [x for x in digest['market_overview']['per_index']
            if day and x['market'] == market and x.get('trade_date') == day
            and x.get('quality_status') != 'stale'
            and finite(x.get('pe_ttm')) and x['pe_ttm'] > 0
            and all(finite(x.get('percentiles_5y_10y', {}).get(k))
                    and 0 <= x['percentiles_5y_10y'][k] <= 100 for k in ('5y', '10y'))
            and x.get('trend_label') not in (None, '', '不可估')]


def build_policy(digest, products):
    """No external status or model claim can unlock the suspended bond category."""
    rows = {
        'cash': {'status': 'liquidity_reserve', 'label': '流动性储备',
                 'action': '核对到账与赎回安排；货币基金不保本',
                 'reason': '按人民币支出与流动性需要安排，不据此承诺收益。'},
        'bonds': {'status': 'category_research', 'label': '类别研究，产品待核',
                  'action': '核对具体产品历史回报、回撤、久期、信用与费用',
                  'reason': '国债利率是市场背景，不能替代短债基金净回报。'},
        'foreign_bonds': {'status': 'suspended', 'label': '仅观察，暂停配置',
                          'max_weight_pct': 0, 'action': '仅观察，暂停配置；业绩与风险证据未通过',
                          'reason': FOREIGN_REASON, 'missing_evidence': FOREIGN_MISSING[:]},
        'gold': {'status': 'diversification_research', 'label': '仅作分散研究',
                 'max_weight_pct': 5, 'action': '历史水位未核验，不作便宜或加仓判断',
                 'reason': '分散作用与当前买入吸引力分别评估。'},
    }
    allowed = set(digest['allocation_guidance']['eligible_index_ids'])
    for key, market in [('cn', 'CN_BROAD'), ('us', 'US')]:
        members = current_members(digest, market)
        candidates = [x['name'] for x in members if x['index_id'] in allowed]
        rows[key] = {'status': 'conditional_research' if candidates else 'observation_only' if members else 'suspended',
                     'label': '通过原严格门槛，仍需核对产品' if candidates else '仅观察，不据此加仓' if members else '本批依据不足，暂停比例',
                     'action': '可分阶段评估：' + '、'.join(candidates) if candidates else '仅观察，不据此加仓',
                     'reason': '估值和趋势可用于类别研究；执行资格独立受原严格门槛约束。' if members else '本批没有日期有效且估值与趋势可用的指数。',
                     'available_index_ids': [x['index_id'] for x in members]}
        if not members:
            rows[key].update(max_weight_pct=0, action='本批依据不足，暂停配置研究')
    product_rows = [{ 'code': p['code'], 'status': 'observation_only',
                      'label': '仅观察，暂停配置', 'historical_performance_status': 'not_verified',
                      'public_information_status': p['status'], 'reason': FOREIGN_REASON,
                      'missing_evidence': FOREIGN_MISSING[:] } for p in products]
    result = {'schema_version': VERSION, 'assets': rows, 'products': product_rows,
              'note': '资料可用、历史风险收益验证和本期执行资格分别判断；引用检查不等于策略有效。',
              'foreign_bond_review': '本政策未通过历史验证准入；需完成可复现比较并发布新政策后重新评估，模型不能解禁。'}
    result['structured_fact_hash'] = fact_hash(result)
    return result


def apply_policy(brief, policy):
    """Show authoritative actions even when model generation fails."""
    brief.update(schema_version='mainland-reference-v5', allocation_policy=policy)
    brief['source_hashes']['allocation_policy'] = policy['structured_fact_hash']
    brief['policy_note'] = '每期长期资金配置研究，比例不代表本期可买；执行层级与产品证据须单独满足。现金与短债不能统称保本，美股宽基成分可能重叠。'
    brief['scope_limit'] = '海外中短债证据准入未通过，暂停配置；未核验黄金长期水位。各类比例均非最优组合或收益保证。'
    brief['execution'] = '先满足执行条件；未满足的拟投入资金保留流动性。不为买满研究比例放宽门槛或追溢价。'
    brief['admission_note'] = '海外中短债暂停配置：人民币历史回报、回撤修复、信用及基准比较尚未验证。'
    for row in brief['reference_rows']:
        gate = policy['assets'][row['asset']]
        row.update(action=gate['action'], evidence_status=gate['label'])
        if gate['status'] == 'suspended':
            row['reason'] = gate['reason']
        if row['asset'] == 'foreign_bonds':
            row['path'] = '仅保留观察工具；完成业绩与风险验证后再评估'
    for p in brief['overseas_products']:
        p.update(decision='仅观察，暂停配置', historical_performance_status='not_verified',
                 missing_evidence=FOREIGN_MISSING[:], evidence_reason=FOREIGN_REASON)
    stress = brief['stress_example']
    loss = stress['portfolio_return_pct']
    stress['recovery_gain_pct'] = round(-loss / (100 + loss) * 100, 2) if loss is not None and -100 < loss < 0 else None
    return brief
