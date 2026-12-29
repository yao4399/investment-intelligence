"""Versioned conservative rule resolver. No implicit unrestricted/zero defaults."""
from datetime import datetime, timezone
from decimal import Decimal

VERSION = 'fund-rules-v1'
FRESH_SECONDS = 1800


def timestamp(value):
    parsed = datetime.fromisoformat(value.replace('Z', '+00:00'))
    if parsed.tzinfo is None:
        raise ValueError('timezone required')
    return parsed


def fresh(evidence, batch_id, now=None):
    try:
        age = ((now or datetime.now(timezone.utc)) - timestamp(evidence['fetched_at'])).total_seconds()
        return evidence.get('batch_id') == batch_id and 0 <= age <= FRESH_SECONDS
    except (KeyError, ValueError, TypeError):
        return False


def resolve(rules, context, at):
    """Rules must explicitly match scope; supersession only within a restriction group."""
    applicable = []
    for rule in rules:
        if not rule.get('effective_at') or timestamp(rule['effective_at']) > at:
            continue
        if rule.get('expires_at') and timestamp(rule['expires_at']) <= at:
            continue
        scope = rule.get('scope', {})
        if any(scope.get(k) not in (context.get(k), '*') for k in ('code', 'currency', 'transaction', 'investor', 'channel')):
            continue
        applicable.append(rule)
    removed = {r.get('supersedes') for r in applicable if r.get('supersedes')}
    applicable = [r for r in applicable if r['id'] not in removed]
    if any(r.get('conflict') for r in applicable):
        return {'status': 'conflict', 'limits': [], 'evidence': applicable}
    if any(r.get('status') == 'suspended' for r in applicable):
        return {'status': 'suspended', 'limits': [], 'evidence': applicable}
    limits = [dict(r['limit'], rule_id=r['id']) for r in applicable if r.get('limit')]
    # Retain differing units/shared groups independently; never add allowances.
    states = {r.get('status') for r in applicable}
    status = 'limited' if limits else ('open' if 'open' in states else 'unknown')
    return {'status': status, 'limits': limits, 'evidence': applicable, 'personal_remaining': None}


def tier_value(tiers, value):
    """Half-open intervals [min, max); fee=rate or fixed, never both."""
    matches = [t for t in tiers if Decimal(str(t.get('min', 0))) <= value and
               (t.get('max') is None or value < Decimal(str(t['max'])))]
    if len(matches) != 1:
        return None
    tier = matches[0]
    if ('rate' in tier) == ('fixed' in tier):
        return None
    return tier


def estimate(fees, amount, days, at=None):
    """Constant NAV estimate. Unknown bases/ETF exemptions stop total estimates."""
    amount, days = Decimal(str(amount)), int(days)
    if not amount.is_finite() or amount <= 0 or days < 0:
        raise ValueError('amount must be finite and positive; days must be nonnegative')
    if fees.get('valid_until') and timestamp(fees['valid_until']) <= (at or datetime.now(timezone.utc)):
        return {'status': 'unknown', 'reason': '优惠已过期'}
    buy, sell = tier_value(fees.get('purchase_tiers', []), amount), tier_value(fees.get('redemption_tiers', []), Decimal(days))
    if not buy or not sell or fees.get('annual_rate') is None or fees.get('basis') != 'net_assets' or not fees.get('target_etf_exemption_verified'):
        return {'status': 'unknown', 'reason': '阶梯、计费基数或联接费用减免资料不完整；不评选最低费用'}
    purchase = Decimal(str(buy['fixed'])) if 'fixed' in buy else amount - amount / (1 + Decimal(str(buy['rate'])))
    net = amount - purchase
    holding = net * Decimal(str(fees['annual_rate'])) * Decimal(days) / 365
    redemption = Decimal(str(sell['fixed'])) if 'fixed' in sell else max(Decimal(0), net - holding) * Decimal(str(sell['rate']))
    return dict(status='estimated', purchase=float(purchase), holding=float(holding), redemption=float(redemption), total=float(purchase + holding + redemption), assumption='净值不变，按365日估算；不从历史净值收益重复扣费，不换算指数预测收益')
