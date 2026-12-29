"""Mainland-accessible overseas asset research, separate from equity scoring."""
import copy
import math
import re
from .funds.registry import FUNDS
from .funds.rendering import public_brief
from .funds.rules import fresh, timestamp

CODES = ('007360', '007361')


def rmb_return(net_foreign_pct, fx_pct):
    values = (net_foreign_pct, fx_pct)
    if any(not math.isfinite(float(x)) or float(x) < -100 for x in values):
        raise ValueError('invalid return scenario')
    return round(((1 + net_foreign_pct / 100) * (1 + fx_pct / 100) - 1) * 100, 4)


def fx_scenarios():
    return {'kind':'hypothetical_not_forecast', 'horizon':'一年', 'assumed_net_usd_return_pct':4,
            'rows':[{'usd_cny_change_pct':fx,'rmb_return_pct':rmb_return(4,fx)} for fx in (-5,0,5)]}


def product_references(snapshot):
    result=[]
    for code in CODES:
        identity=next(f for f in FUNDS if f['code']==code)
        row=copy.deepcopy(next((r for r in snapshot.get('funds',[]) if r.get('code')==code),identity))
        try:
            observed=[o for o in row.get('observations',[]) if o.get('status')=='observed'
                      and fresh(o.get('evidence',{}),snapshot.get('snapshot_id'),timestamp(snapshot['finished_at']))]
        except (KeyError,TypeError,ValueError):
            observed=[]
        row['observations']=observed
        fee,quota=public_brief(row)
        official=next((o for o in observed if o.get('provider')=='efunds'),observed[0] if observed else None)
        if official and official.get('provider') == 'efunds' and not row.get('source_conflicts'):
            purchase = official['observation'].get('purchase_fee_text') or ''
            first = re.search(r'M<100万\s+(\d+(?:\.\d+)?)%', purchase)
            if first:
                fee = '原申购费%s%%（单笔不足100万元）' % first.group(1)
            elif '不收取申购费' in purchase:
                fee = '原申购费0%'
        values=[official['observation'].get(k) for k in ('management_pct','custody_pct','sales_service_pct')] if official else []
        valid=len(values)==3 and all(isinstance(v,(int,float)) and math.isfinite(v) and v>=0 for v in values)
        total=round(sum(values),4) if valid and not row.get('source_conflicts') else None
        result.append({'code':code,'name':identity['name'],'identity_source':identity['identity_source'],
            'channel':'基金公司直销或境内代销App；账户可申请状态待核',
            'annual_fixed_fees_pct':total, 'purchase_fee':fee,'quota':quota,
            'observed_at':max((o['evidence']['fetched_at'] for o in observed),default=None),
            'status':'public_reference' if observed else 'not_collected',
            'source_urls':list(dict.fromkeys(o.get('evidence',{}).get('url') for o in observed if o.get('evidence',{}).get('url'))),
            'risk':'主动中短期美元债，含信用债风险；人民币份额不等于汇率对冲，也不是纯美国国债',
            'decision':'研究候选，需核实最新组合信用、对冲与购买限制后再评估'})
    return result


def blocks(brief):
    if not brief.get('overseas_products'):
        return []
    rows=[]
    for p in brief['overseas_products']:
        annual='年度固定费待核' if p['annual_fixed_fees_pct'] is None else '年度固定费小计%g%%' % p['annual_fixed_fees_pct']
        rows.append((p['name']+'\n'+p['code'], annual+'；'+p['purchase_fee']+'\n额度：'+p['quota']))
    if brief.get('allocation_policy'):
        return [{'title':'境外资产 · 仅观察，暂停配置', 'columns':['产品 / 代码','证据与公开费用'], 'column_widths':[38,62],
            'table_rows': [(name, '仅观察，暂停配置。\n' + value) for name, value in rows],
            'paragraphs': [brief['admission_note'],
                '公开费用和产品身份不代表通过推荐门槛；人民币份额仍可能承担汇率与信用风险。',
                '证据不足不等于预期收益为零，也不构成对现有持仓的卖出指令。'],
            'rows': [('重新评估条件', '先验证人民币分红再投资总回报、回撤修复、同期间现金与短债比较，再核对最新信用、久期、对冲和交易成本。'),
                     ('费用口径', '历史基金净值已扣管理、托管及销售服务费，不重复扣除；投资者申购和赎回费用另计。'),
                     ('汇率情景', '假设一年扣费后美元收益4%，美元兑人民币下跌5%，人民币收益约-1.2%；仅作情景演算，不是收益预测。')]}]
    return [{'title':'境外资产 · 大陆购买参考', 'columns':['产品 / 代码','公开费用与额度'], 'column_widths':[38,62],
        'table_rows':rows,'paragraphs':[
            '海外债券优先研究中短久期品种；本表是候选工具，20%代表资产类别，不是单只基金仓位。',
            '人民币申购仍可能有汇率风险；本表美元债基金也持有信用债，不能当作纯美债或现金。',
            '渠道：基金公司直销或境内代销App，具体账户费率与剩余额度待核。年度固定费含管理、托管、销售服务费；另核对申购与赎回成本。'],
        'rows':[('海外股票','沿用下方标普500、纳斯达克100和道指QDII；只按原有配置条件评估，注意持仓重叠。'),
                ('收益怎么看','假设一年扣费后美元收益4%，美元兑人民币下跌5% / 不变 / 上涨5%，人民币收益约-1.2% / +4.0% / +9.2%。仅作情景演算。'),
                ('取舍','先比扣费后回报与汇率风险；对冲成本未核实，不能声称锁定中美利差。长久期美债和高收益债不作为稳健短债替代。')]}]
