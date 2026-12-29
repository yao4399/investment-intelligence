"""Deterministic fund text shared by AI/fallback digests and query views."""
import html
from datetime import datetime, timezone, timedelta
import json
import re
from .fees import public_scenario
from .rules import fresh


def display_time(value):
    try:
        text = str(value).strip()
        if text.endswith('Z'):
            text = text[:-1] + '+00:00'
        return datetime.fromisoformat(text).astimezone(timezone(timedelta(hours=8))).strftime('%Y-%m-%d %H:%M:%S 北京时间')
    except (TypeError, ValueError):
        return '未知'


def _safe_https_link(url, label):
    text = str(url or '').strip()
    if text.startswith('https://'):
        return '<a href="%s">%s</a>' % (html.escape(text, quote=True), html.escape(label))
    return html.escape(label)


def compact(value, limit=420):
    text = ' '.join(str(value if value is not None else '未知').split())
    return text if len(text) <= limit else text[:limit] + '…完整阶梯见来源'


def channel_summary(row):
    if row['instrument'] == 'etf':
        return '证券账户场内买卖；账户佣金/交易状态待核实'
    listed = {o['channel_id'] for o in row.get('options', []) if o.get('sales_listing')}
    if listed:
        names = [name for key, name in [('alipay', '蚂蚁基金销售'), ('cmb', '招商银行')]
                 if key in listed]
        return '管理人官网列销售机构：%s；App内状态待核实' % '、'.join(names)
    return '支付宝/招商银行App优先核查；券商App待配置'


def public_brief(row):
    if row['instrument'] == 'etf':
        return '场内佣金待核实', '场内个人买入额度待核实'
    observed = [o for o in row.get('observations', []) if o.get('status') == 'observed']
    observed.sort(key=lambda o: o.get('provider') != 'cmf')
    if not observed:
        return '本次无有效公开费率', '本次无有效公开额度'
    value = observed[0]['observation']
    tiers = value.get('original_purchase_tiers') or []
    first = tiers[0] if tiers else {}
    if first.get('rate') is not None:
        fee = '公开原申购费%g%%起' % (first['rate'] * 100)
    elif first.get('fixed') is not None:
        fee = '公开原申购费%g元/笔起' % first['fixed']
    else:
        fee = '公开申购费：' + compact(value.get('purchase_fee_text'), 65)
    quota = ('来源页：' + value['daily_limit_observed'] + '；公告待核实') if value.get('daily_limit_observed') else '未知，待查最新公告'
    if value.get('status_observed') == '暂停申购':
        quota = '来源页暂停；遗留额度不可用'
    if row.get('source_conflicts'):
        fee = '跨源费用冲突，待核实'
    return fee, quota


def public_reference(row, batch, historical=False):
    observed = [o for o in row.get('observations', []) if o.get('status') == 'observed']
    # Prefer the manager for contractual fee fields, preserve other scopes separately.
    observed.sort(key=lambda o: o.get('provider') != 'cmf')
    if not observed:
        previous = row.get('last_known') or {}
        history = [o for o in previous.get('observations', []) if o.get('status') == 'observed']
        if history:
            return ('公开费率、额度：本次抓取失败；以下为最后已知记录，不可作为本次申购依据。\n' +
                    public_reference({'observations': history}, batch, historical=True))
        return '公开费率、额度：本次不可用；无可复核的最后已知记录'
    reference = observed[0]; value = reference['observation']; evidence = reference['evidence']
    age_label = '快照记录，非实时状态' if historical else ('本批次抓取（未完成当期规则核验）' if fresh(evidence, batch) else '旧快照，仅最后已知')
    fee = compact(value.get('purchase_fee_text'), 160)
    costs = '管理%s / 托管%s / 销售服务%s（年）' % tuple('未知' if value.get(k) is None else '%g%%' % value[k] for k in ('management_pct','custody_pct','sales_service_pct'))
    quota = value.get('daily_limit_observed') or '未知（须核对最新公告）'
    if value.get('status_observed') == '暂停申购':
        quota = '来源暂停申购；页面遗留值 ' + quota + ' 不代表可用额度'
    text = '%s：申购费阶梯 %s；持有费 %s；日累计上限 %s；来源页面状态 %s。%s %s\n来源：%s' % (
        value['scope'], fee, costs, quota, value.get('status_observed') or '未知', age_label, display_time(evidence['fetched_at']), evidence['url'])
    if reference.get('provider') == 'cmf':
        other = next((o for o in observed if o.get('provider') == 'eastmoney'), None)
        if other:
            v = other['observation']
            text += '\n天天基金交叉参考（不适用于上述用户渠道）：页面日累计上限 %s，状态 %s；未核验当期有效性。来源：%s' % (v.get('daily_limit_observed') or '未知', v.get('status_observed') or '未知', other['evidence']['url'])
    return text


def render_funds(digest):
    snapshot = digest.get('fund_purchase')
    if snapshot is None: return ''
    lines = ['基金购买信息｜与研究评分、置信度及排序独立',
             '公开上限不是本人今日剩余额度，不能跨渠道相加；08:00/20:00接受申请不等于立即确认。',
             '优先核查支付宝、招商银行App；券商场外需配置销售机构，证券账户场内单列。渠道费率/额度未核实，不作可买承诺。']
    if snapshot.get('status') == 'unavailable': lines.append('基金购买信息本次不可用：' + snapshot.get('error', '所有动态来源失败'))
    lines.append('快照：%s；完成抓取：%s；管理人目录列名份额：%s；已闭环核验用户渠道数：%s' % (
        snapshot.get('snapshot_id') or '无', snapshot.get('finished_at') or '无',
        snapshot.get('counts',{}).get('sales_listed_funds',0), snapshot.get('counts',{}).get('channel_verified',0)))
    table = ['| 指数 | 基金/代码 | 优先核查渠道 | 渠道费率/额度 | 公开费率 | 公开额度 | 状态 |',
             '| --- | --- | --- | --- | --- | --- | --- |']
    details = []
    def cell(value):
        return compact(value, 160).replace('|', '／')
    for item in digest.get('top_opportunities', []):
        rows = [r for r in snapshot.get('funds', []) if r['index_id'] == item.get('index_id') and r.get('match') == 'exact']
        if not rows:
            table.append('| %s | 无 | 无 | 未知 | 无 | 无 | 暂无已核验的同指数产品；不能用相似行业基金替代 |' % cell(item.get('name', item.get('index_id'))))
        for row in rows[:3]:
            fee, quota = public_brief(row)
            table.append('| %s | %s %s | %s | 待核实 | %s | %s | 渠道未知 |' % (
                cell(item.get('name', row['index_id'])), cell(row['name']), cell(row['code']),
                cell(channel_summary(row)), cell(fee), cell(quota)))
            details.append('%s %s｜公开参考与来源：' % (row['name'], row['code']))
            if row['instrument'] == 'etf':
                details.append('场内费用/额度｜佣金按账户；交易单位和状态待核实；ETF一级申赎额度不等于个人买入上限。跨境折溢价数据不足。')
                details.append(public_reference(row, snapshot.get('snapshot_id')))
            else:
                details.append(public_reference(row, snapshot.get('snapshot_id')))
            if row.get('source_conflicts'):
                details.append('跨源持有费率不一致：来源证据见查询详情；该份额费用不可比较，渠道仍待核实。')
            details.append('购买前核查：%s；下一开放日/截止时间未知；申购费0不代表零费用。' % row['manager_url'])
    return '\n'.join(lines + [''] + table + (['', '公开参考逐项依据：'] + details if details else []))


def render_funds_plain(digest):
    """Short, plain-text fund cards for a destination without Markdown rendering."""
    snapshot = digest.get('fund_purchase')
    if snapshot is None:
        return ''
    if snapshot.get('status') == 'unavailable':
        return '基金购买信息本次不可用：%s。旧费率和额度不作为本次依据。' % snapshot.get('error', '公开来源采集失败')

    def short_name(row):
        name = row['name']
        if len(name) <= 22:
            return name
        suffix = row['share_class'] if row['share_class'] in ('A', 'C') else ''
        return name[:19] + '…' + suffix

    def channel(row):
        if row['instrument'] == 'etf':
            return '证券账户，佣金待核'
        listed = {o['channel_id'] for o in row.get('options', []) if o.get('sales_listing')}
        if listed:
            names = [name for key, name in [('alipay', '支付宝'), ('cmb', '招行')]
                     if key in listed]
            return '官网目录列%s，App待核' % '/'.join(names)
        return '支付宝/招行待核'

    def fee_and_limit(row, observations):
        if row.get('source_conflicts'):
            return '跨源费用冲突', '额度待核'
        if row['instrument'] == 'etf':
            return '场内佣金未知', '个人买入额度未知'
        observations = sorted(observations, key=lambda o: o.get('provider') != 'cmf')
        value = observations[0]['observation']
        tiers = value.get('original_purchase_tiers') or []
        first = tiers[0] if tiers else {}
        if first.get('rate') is not None:
            fee = '公开原申购%g%%' % (first['rate'] * 100)
        elif first.get('fixed') is not None:
            fee = '公开原申购%g元/笔' % first['fixed']
        else:
            raw = value.get('purchase_fee_text') or ''
            rate = re.search(r'(\d+(?:\.\d+)?)\s*%', raw)
            if row['share_class'] == 'C' and ('不收取申购费' in raw or '0.00%' in raw):
                fee = '公开原申购0%'
            elif rate:
                fee = '公开首档申购%s%%' % rate.group(1)
            else:
                fee = '公开申购费阶梯待核'
        service = value.get('sales_service_pct')
        if service is not None and service > 0:
            fee += '，销售服务%g%%/年' % service
        if any(o['observation'].get('status_observed') == '暂停申购' for o in observations):
            limit = '来源页暂停，额度不可用'
        else:
            source_limit = next((o['observation'].get('daily_limit_observed') for o in observations
                                 if o['observation'].get('daily_limit_observed')), None)
            if source_limit == '无限额':
                limit = '来源页未列上限，公告待核'
            elif source_limit:
                limit = '来源页上限%s，公告待核' % compact(source_limit, 24)
            else:
                limit = '额度未知，公告待核'
        return fee, limit

    lines = ['基金代码与费用（同指数公开参考）']
    for item in digest.get('top_opportunities', []):
        rows = [r for r in snapshot.get('funds', [])
                if r['index_id'] == item.get('index_id') and r.get('match') == 'exact']
        if not rows:
            lines.append('%s：暂无已核验的同指数基金。' % item.get('name', item.get('index_id', '指数')))
            continue
        selected = rows[:2]
        etf = next((r for r in rows if r['instrument'] == 'etf' and r not in selected), None)
        if etf:
            selected.append(etf)
        lines.append('%s：' % item.get('name', item.get('index_id', '指数')))
        for row in selected:
            current = [o for o in row.get('observations', []) if o.get('status') == 'observed'
                       and fresh(o.get('evidence', {}), snapshot.get('snapshot_id'))]
            prefix = '  %s %s · %s' % (row['code'], short_name(row), channel(row))
            if not current:
                lines.append(prefix + '\n    本次无有效公开费用；旧快照不可用于购买。')
                continue
            fee, limit = fee_and_limit(row, current)
            lines.append(prefix + '\n    %s；%s。' % (fee, limit))
    try:
        checked = datetime.fromisoformat(snapshot['finished_at']).astimezone(
            timezone(timedelta(hours=8))).strftime('%m-%d %H:%M')
    except (KeyError, TypeError, ValueError):
        checked = '未知'
    lines.append('基金核查%s；渠道实际费率和个人额度未核实。公开申购费较低不等于总成本最低；完整阶梯与原始来源请在应用内按代码查看。' % checked)
    return '\n'.join(lines)


def render_fund_hint(item, snapshot):
    """One exact-match purchase reference for a narrow plain-text notification."""
    if not snapshot or snapshot.get('status') == 'unavailable':
        return '   基金：本次核查不可用'
    rows = [row for row in snapshot.get('funds', [])
            if row.get('index_id') == item.get('index_id') and row.get('match') == 'exact']
    if not rows:
        return '   基金：暂无已核验的同指数产品'

    def current(row):
        return [o for o in row.get('observations', []) if o.get('status') == 'observed'
                and fresh(o.get('evidence', {}), snapshot.get('snapshot_id'))]

    def rank(row):
        observations = current(row)
        paused = any(o.get('observation', {}).get('status_observed') == '暂停申购'
                     for o in observations)
        return (not bool(observations), bool(row.get('source_conflicts')), paused,
                row.get('instrument') == 'etf', row.get('share_class') != 'A',
                row.get('code', ''))

    row = min(rows, key=rank)
    name = ' '.join(str(row.get('name') or '同指数基金').split())
    label = name if len(name) <= 15 else name[:14] + '…'
    first_line = '   基金%s %s' % (row['code'], label)
    if row.get('instrument') == 'etf':
        return first_line + '\n   证券账户｜佣金/个人额度待核'
    channel = '支付宝/招行待核'
    observations = current(row)
    if not observations:
        return first_line + '\n   %s｜费率/额度本次不可用' % channel
    if row.get('source_conflicts'):
        return first_line + '\n   %s｜费用冲突，额度待核' % channel
    observations.sort(key=lambda o: o.get('provider') != 'cmf')
    value = observations[0].get('observation', {})
    fee_value = next((o.get('observation', {}) for o in observations
                      if o.get('observation', {}).get('original_purchase_tiers')), value)
    tier = (fee_value.get('original_purchase_tiers') or [{}])[0]
    if tier.get('rate') is not None:
        fee = '公开原费%g%%' % (tier['rate'] * 100)
    elif tier.get('fixed') is not None:
        fee = '公开原费%g元/笔' % tier['fixed']
    else:
        fee = '公开费率待核'
    if row.get('share_class') == 'C':
        service = next((o.get('observation', {}).get('sales_service_pct')
                        for o in observations
                        if o.get('observation', {}).get('sales_service_pct') is not None), None)
        if service is not None and service > 0:
            fee += '+服务%g%%/年' % service
    if any(o.get('observation', {}).get('status_observed') == '暂停申购'
           for o in observations):
        limit = '来源页暂停'
    else:
        source_limit = next((o.get('observation', {}).get('daily_limit_observed')
                             for o in observations
                             if o.get('observation', {}).get('daily_limit_observed')), None)
        if source_limit and source_limit != '无限额':
            limit = '页上限%s/日待核' % compact(source_limit, 12)
        else:
            limit = '额度待核'
    return first_line + '\n   %s｜%s｜%s' % (channel, fee, limit)


def render_snapshot_html(snapshot):
    """Static comparison table; all source details stay in expandable rows."""
    from .registry import UNIVERSE
    e = html.escape
    table_rows = []
    for fund in snapshot.get('funds', []):
        observations = [o for o in fund.get('observations', []) if o.get('status') == 'observed']
        observations.sort(key=lambda o: o.get('provider') != 'cmf')
        history = [o for o in (fund.get('last_known') or {}).get('observations', []) if o.get('status') == 'observed']
        historical = not observations and bool(history)
        selected = observations[0] if observations else history[0] if history else {}
        values = selected.get('observation', {})
        evidence = selected.get('evidence', {})
        is_etf = fund['instrument'] == 'etf'
        channel = channel_summary(fund)
        source_status = '来源页面：' + values['status_observed'] + '；当期公告待核实' if values.get('status_observed') else '来源页面状态未知'
        if values.get('status_observed') == '暂停申购':
            source_status = '来源页面显示暂停；渠道状态未知'
        if is_etf:
            source_status = '场内交易状态未知'
        if fund.get('source_conflicts'):
            source_status = '跨源持有费率冲突；需核对原文'
        if historical:
            source_status = '本次抓取失败；以下旧数据不可用于购买'
        original_tiers = values.get('original_purchase_tiers') or []
        first_tier = original_tiers[0] if original_tiers else {}
        if is_etf:
            fee = '买入佣金按账户，未知'
        elif first_tier.get('rate') is not None:
            fee = '公开原费率 %g%% 起；阶梯见详情' % (first_tier['rate'] * 100)
        elif first_tier.get('fixed') is not None:
            fee = '公开固定费用 %g元/笔；阶梯见详情' % first_tier['fixed']
        elif selected.get('provider') == '10jqka':
            fee = '仅公开最高费率参考；完整阶梯未知'
        elif (fund['share_class'] == 'C' and values.get('purchase_fee_text') and
              ('0.00%' in values['purchase_fee_text'] or '不收取申购费' in values['purchase_fee_text'])):
            fee = '基金公开申购费 0%；持有费另计'
        else:
            fee = '公开原费率阶梯见详情'
        quota = '场内个人买入额度待核实' if is_etf else ('来源页：' + values['daily_limit_observed'] + '；公告待核实' if values.get('daily_limit_observed') else '未知；公告待核实')
        if values.get('status_observed') == '暂停申购' and not is_etf:
            quota = '暂停申购；页面遗留额度不表示可用'
        if historical:
            fee = '最后已知：' + fee + '；本次不可用'
            quota = '最后已知：' + quota + '；本次不可用'
        if fund.get('source_conflicts'):
            fee = '跨源费用冲突；费率见各原始证据，不作估算'
        annual = ' / '.join('%s%s' % (label, '未知' if values.get(key) is None else '%g%%' % values[key])
                            for label, key in [('管理', 'management_pct'), ('托管', 'custody_pct'), ('销售服务', 'sales_service_pct')])
        if fund.get('source_conflicts'):
            annual = '跨源不一致；展开详情逐条核对'
        evidence_rows = []
        for observation in fund.get('observations', []) + history:
            record = observation.get('observation', {})
            proof = observation.get('evidence', {})
            def add(label, value):
                evidence_rows.append('<tr><th>%s</th><td>%s</td></tr>' % (e(label), e(compact(value, 2400))))
            add('证据属性', '最后已知旧快照；不能用于本次购买' if observation in history else '本次抓取')
            add('来源口径', record.get('scope', observation.get('provider')))
            add('采集结果', '取得公开参考，渠道未核验' if observation.get('status') == 'observed' else observation.get('error', '本次失败'))
            for label, key in [('页面申购状态（仅该来源）', 'status_observed'),
                               ('首次最低额（仅该来源）', 'first_minimum_observed'),
                               ('追加最低额（仅该来源）', 'additional_minimum_observed'),
                               ('单日上限（仅该来源）', 'daily_limit_observed'),
                               ('完整申购费阶梯（仅该来源）', 'purchase_fee_text'),
                               ('完整赎回费阶梯（仅该来源）', 'redemption_fee_text'),
                               ('定投状态（仅该来源）', 'sip_observed')]:
                add(label, record.get(key))
            add('公告发布/生效时间', '公告覆盖不完整；需逐条核对，抓取时间不能代替生效时间')
            add('采集时间', display_time(proof.get('fetched_at')))
            add('数据质量', record.get('warning'))
            if proof.get('url'):
                evidence_rows.append('<tr><th>原始证据</th><td>%s · SHA256 %s</td></tr>' %
                                     (_safe_https_link(proof['url'], '打开来源页面'), e(proof.get('sha256') or '未记录')))
        scenario = public_scenario(values)
        evidence_rows.insert(0, '<tr><th>基金全称</th><td>%s</td></tr>' % e(fund.get('full_name') or fund['name']))
        evidence_rows.append('<tr><th>单笔/共享限制/支付限额</th><td>未知；不能跨渠道相加，公开上限不是本人今日剩余额度</td></tr>')
        if fund.get('source_conflicts'):
            evidence_rows.append('<tr><th>跨源冲突</th><td>%s</td></tr>' % e(json.dumps(fund['source_conflicts'], ensure_ascii=False)))
        evidence_rows.append('<tr><th>下一开放日/截止时间</th><td>未知；接受申请与份额确认分别核查</td></tr>')
        evidence_rows.append('<tr><th>假设1万元持有180天</th><td>公开原申购费估算 %s；渠道费用和总费用不可估。%s</td></tr>' %
                             (e('%.2f元' % scenario['purchase_fee_public_original'] if scenario['purchase_fee_public_original'] is not None else '不可估'),
                              e('超过来源页面单日额度，不满足一次申购条件。' if scenario['exceeds_source_daily_limit'] else '费用资料不全，不评选最低费用。')))
        evidence_rows.append('<tr><th>渠道核验</th><td>%s</td></tr>' % e('；'.join(
            o['name'] + '：' + o['reason'] for o in fund['options'])))
        for option in fund['options']:
            listing = option.get('sales_listing')
            if listing and listing.get('url'):
                evidence_rows.append('<tr><th>%s销售机构目录</th><td>%s · %s · SHA256 %s；仅证明目录列名，不证明App内可申购、账户费率或额度</td></tr>' % (
                    e(option['name']), _safe_https_link(listing['url'], '管理人官网原始页面'), e(display_time(listing.get('fetched_at'))),
                    e(listing.get('sha256') or '未记录')))
        evidence_rows.append('<tr><th>基金管理人/身份依据</th><td>%s · %s</td></tr>' %
                             (_safe_https_link(fund['manager_url'], '管理人官网'), _safe_https_link(fund['identity_source'], '产品依据')))
        details = '<details><summary>查看费率阶梯、额度依据与来源</summary><div class="detail-scroll"><table class="details">%s</table></div></details>' % ''.join(evidence_rows)
        search_text = ' '.join([fund['code'], fund['name'], fund['index_id'], fund['tracking_index'], UNIVERSE.get(fund['index_id'], '')])
        table_rows.append('<tr data-search="%s"><td class="fixed code"><button data-code="%s" onclick="copyCode(this)" title="复制基金代码">%s</button></td><td class="fixed name">%s<small>%s · %s · %s</small></td><td>%s</td><td><strong>渠道待核实</strong><small>%s</small></td><td>%s</td><td>%s</td><td>%s</td><td>%s</td><td>%s</td><td>%s</td><td>%s</td></tr>' % (
            e(search_text), e(fund['code']), e(fund['code']), e(fund['name']), e(UNIVERSE.get(fund['index_id'], fund['index_id'])), e(fund['share_class']), e(fund['currency']),
            e(channel), e(source_status), e(fee), e('未知；该渠道页面或账户内核实'), e(quota), e(annual),
            e(display_time(evidence.get('fetched_at'))), e(values.get('scope') or '无公开参考'), details))
    for index_id, coverage in snapshot.get('coverage', {}).items():
        if coverage.get('codes'):
            continue
        name = coverage.get('name') or index_id
        table_rows.append('<tr class="gap" data-search="%s"><td class="fixed code">—</td><td class="fixed name">%s<small>%s · 精确匹配缺口</small></td><td colspan="9">暂无已核验的同指数基金；不将相似行业或不同样本范围的产品冒充精确匹配。若该指数进入早晚榜单，推荐摘要会明确显示无可核验同指数代码。</td></tr>' %
                          (e(name + ' ' + index_id), e(name), e(index_id)))
    gaps = '、'.join(v['name'] for v in snapshot.get('coverage', {}).values() if not v['codes']) or '无'
    template = '''<!doctype html><html lang="zh"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width, initial-scale=1"><title>基金购买查询</title><style>
:root{color-scheme:dark;--bg:#14161a;--panel:#22252b;--line:#45474e;--text:#f7f2e9;--muted:#bfb8ad;--gold:#f0c581}*{box-sizing:border-box}body{margin:0;padding:24px;background:var(--bg);color:var(--text);font:14px/1.55 -apple-system,BlinkMacSystemFont,sans-serif}main{max-width:1500px;margin:auto}h1{margin:0 0 8px;font-size:26px}p{margin:8px 0 14px}small{display:block;color:var(--muted);font-size:12px;margin-top:4px}label{display:block;margin-top:16px}input,button{font:inherit}input{width:100%;max-width:580px;padding:11px;border:1px solid #7d746b;border-radius:9px;background:#292c33;color:white}.notice{background:#32281f;color:#f6d5a7;border:1px solid #62503b;border-radius:10px;padding:12px 14px}.table-wrap{height:min(66vh,720px);min-height:250px;overflow:auto;border:1px solid var(--line);border-radius:11px;background:var(--panel);margin:14px 0}.overview{border-collapse:separate;border-spacing:0;min-width:1760px;width:100%}.overview th,.overview td{padding:12px 10px;border-right:1px solid #3a3d44;border-bottom:1px solid #3a3d44;vertical-align:top;text-align:left;overflow-wrap:anywhere}.overview thead th{position:sticky;top:0;background:#303039;color:#f1c990;z-index:6;white-space:nowrap}.overview th:nth-child(1),.overview td:nth-child(1){position:sticky;left:0;min-width:92px;max-width:92px;background:#252832;z-index:4}.overview th:nth-child(2),.overview td:nth-child(2){position:sticky;left:92px;min-width:215px;max-width:215px;background:#252832;z-index:4;box-shadow:8px 0 12px #15171b77}.overview thead th:nth-child(-n+2){background:#303039;z-index:8}.overview tbody tr:nth-child(even) td:not(:nth-child(-n+2)){background:#24272e}.overview tbody tr.gap td{background:#302b29;color:#e6caaa}.overview td:nth-child(3){min-width:220px}.overview td:nth-child(4){min-width:195px}.overview td:nth-child(5){min-width:190px}.overview td:nth-child(6){min-width:170px}.overview td:nth-child(7){min-width:170px}.overview td:nth-child(8){min-width:210px}.overview td:nth-child(9){min-width:210px}.overview td:nth-child(10){min-width:160px}.overview td:nth-child(11){min-width:270px}strong{color:#ffd192}button{cursor:pointer;color:#dce8ff;background:#303c52;border:1px solid #526787;border-radius:7px;padding:5px 8px}a{color:#abd2ff}summary{cursor:pointer;color:#cfe3ff}details[open]{min-width:400px}.detail-scroll{max-width:580px;max-height:330px;overflow:auto;margin-top:8px}.details{border-collapse:collapse;width:100%;font-size:12px}.details td,.details th{padding:7px;border-bottom:1px solid #464b54;vertical-align:top}.details th{min-width:145px;text-align:left;color:#f2cf95}footer{color:var(--muted);padding-bottom:24px}@media(max-width:650px){body{padding:14px}.table-wrap{height:57vh}.overview{font-size:13px}.overview th:nth-child(2),.overview td:nth-child(2){min-width:180px;max-width:180px}.overview th:nth-child(3){left:92px}}
</style></head><body><main><h1>基金购买查询与比较</h1><p>公开参考与渠道核验分开；渠道状态未知时，请到相应平台核查，不代表可申购。</p><div class="notice">公开上限不是本人今日剩余额度，不能跨渠道相加。基金申请、确认、场内买卖和开放日各有不同时间。申购费为0也有持有费用。</div><p>快照 SNAPSHOT_ID · 抓取完成 FINISHED_AT · 本次公开参考 PUBLIC_COUNT / POOL_COUNT 个份额 · 管理人目录列名 LISTED_COUNT 个份额 · 用户渠道完整核验 0</p><p id="age"></p><label for="q">按代码、名称或指数查询</label><input id="q" placeholder="例如 019548、纳斯达克、医药卫生"><p id="count"></p><div class="table-wrap" role="region" aria-label="基金购买信息横向滚动表格"><table class="overview"><thead><tr><th>基金代码</th><th>基金/跟踪指数</th><th>优先核查渠道</th><th>渠道状态</th><th>公开原申购费</th><th>渠道优惠费</th><th>公开页额度（未核公告）</th><th>持有费率/年</th><th>本次抓取</th><th>依据</th><th>详情</th></tr></thead><tbody>TABLE_ROWS</tbody></table></div><footer>暂无同指数已核验产品：GAPS。费用估算和完整历史字段请展开表格中的详情。场内ETF的一级申赎上限不能充当证券账户买入额度。本文只提供研究与查询信息。</footer></main><script>
const q=document.getElementById('q'),rows=[...document.querySelectorAll('.overview > tbody > tr')];function filter(){let n=0,g=0;rows.forEach(r=>{const matches=r.dataset.search.toLowerCase().includes(q.value.trim().toLowerCase());r.style.display=matches?'':'none';if(matches){if(r.classList.contains('gap'))g++;else n++}});document.getElementById('count').textContent=n+' 个份额 · '+g+' 个精确匹配缺口'}q.addEventListener('input',filter);filter();const finished=Date.parse('FINISHED_ISO');if(!Number.isFinite(finished)||Date.now()-finished>30*60*1000){document.getElementById('age').textContent='本快照已超过30分钟；当前费率、限额及交易状态须重新核查。'}function copyCode(b){const t=document.createElement('textarea');t.value=b.dataset.code;document.body.append(t);t.select();const ok=document.execCommand('copy');t.remove();if(ok)b.textContent='已复制 '+b.dataset.code}
</script></body></html>'''
    counts = snapshot.get('counts') or {}
    return (template.replace('SNAPSHOT_ID', e(snapshot.get('snapshot_id') or '无'))
                    .replace('FINISHED_AT', e(display_time(snapshot.get('finished_at'))))
                    .replace('FINISHED_ISO', e(snapshot.get('finished_at') or ''))
                    .replace('PUBLIC_COUNT', str(counts.get('public_observed', 0)))
                    .replace('POOL_COUNT', str(counts.get('pool', len(snapshot.get('funds', [])))))
                    .replace('LISTED_COUNT', str(counts.get('sales_listed_funds', 0)))
                    .replace('GAPS', e(gaps)).replace('TABLE_ROWS', ''.join(table_rows)))
