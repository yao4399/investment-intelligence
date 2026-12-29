"""Public-rate scenarios, explicitly distinct from user-channel costs."""
import re
from decimal import Decimal, InvalidOperation
from .rules import tier_value


def amount_tiers(rows):
    result=[]
    for row in rows:
        if len(row)!=2: continue
        band, fee = row
        # Never silently choose a platform discounted column. First percentage is
        # the explicitly headed original rate; fixed fees use their full amount.
        if '适用金额' in band: continue
        limits=re.findall(r'(小于|大于等于)(\d+(?:\.\d+)?)(万)?元',band)
        if band.strip() in ('---','任意金额'): low,high=0,None
        elif not limits: return []
        else:
            low,high=0,None
            for op,n,wan in limits:
                value=float(n)*(10000 if wan else 1)
                if op=='小于':high=value
                else:low=value
        percent=re.search(r'(\d+(?:\.\d+)?)%',fee)
        fixed=re.fullmatch(r'每笔(\d+(?:\.\d+)?)元',fee.strip())
        if percent: result.append(dict(min=low,max=high,rate=float(percent.group(1))/100))
        elif fixed: result.append(dict(min=low,max=high,fixed=float(fixed.group(1))))
        else:return []
    return result


def public_scenario(observation, amount=10000, days=180):
    try: amount=Decimal(str(amount));days=int(days)
    except (InvalidOperation, ValueError, TypeError) as exc: raise ValueError('金额和天数格式无效') from exc
    if not amount.is_finite() or amount<=0 or days<0: raise ValueError('金额必须为正数，持有天数不得为负')
    tier=tier_value(observation.get('original_purchase_tiers',[]),amount)
    fee=None
    if tier:
        fee=Decimal(str(tier['fixed'])) if 'fixed' in tier else amount-amount/(1+Decimal(str(tier['rate'])))
    raw_limit=observation.get('daily_limit_observed') or ''
    match=re.fullmatch(r'(\d+(?:\.\d+)?)元',raw_limit)
    exceeds=amount>Decimal(match.group(1)) if match else None
    return dict(amount=float(amount),holding_days=days,purchase_fee_public_original=None if fee is None else round(float(fee),2),
                source_status=observation.get('status_observed'),
                total_fee=None,channel_fee=None,exceeds_source_daily_limit=exceeds,
                notice='仅按来源页面原费率估算申购费，不是支付宝/招行/券商适用费率；赎回费及持有计费基数未完成核验，总费用不可估，不评选最低费用。')
