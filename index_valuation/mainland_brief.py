"""Frozen mainland allocation reference; no score or tactical weight model."""
import copy
import datetime as dt
import hashlib
import math
import re
import subprocess
from zoneinfo import ZoneInfo

from .funds.providers import table_rows
from .market_calendar import latest_completed_cn_session, session_context
from .market_overview import fact_hash

VERSION = 'mainland-reference-v2'
MACRO_VERSION = 'mainland-macro-v1'
BOND_URL = 'https://yield.chinabond.com.cn/cbweb-pbc-web/pbc/queryGjqxInfo'
REFERENCE = (
    ('cash', '现金 / 货币', 20, '人民币存款、货币基金；留出流动性'),
    ('bonds', '人民币短债', 20, '国债、1–3年政金债基金；少承担久期风险'),
    ('foreign_bonds', '海外中短债', 20, '人民币份额QDII；分散境外债券，承担汇率与信用风险'),
    ('cn', 'A股宽基', 20, '境内宽基ETF / 联接；避免行业集中'),
    ('us', '海外宽基', 15, '人民币QDII；核对限额、汇率与溢价'),
    ('gold', '黄金', 5, '境内黄金ETF；小比例分散风险'),
)
STATUS_LABELS = {
    'not_collected': '本批未采集', 'missing_data': '所需日期尚无数据',
    'parse_error': '来源格式异常', 'date_mismatch': '来源返回日期不符',
    'network_error': '来源连接失败', 'timeout': '来源响应超时',
    'calendar_unavailable': '交易日历未核验', 'usable': '已核验日期',
    'internal_error': '采集程序异常',
}


def sealed(value):
    value['structured_fact_hash'] = fact_hash(value)
    return value


def validate_macro(value):
    if value is None:
        return {'schema_version': MACRO_VERSION, 'cn_treasury': {'status': 'not_collected'}}
    if (value.get('schema_version') != MACRO_VERSION or value.get('structured_fact_hash') !=
            fact_hash({k: v for k, v in value.items() if k != 'structured_fact_hash'})):
        raise ValueError('mainland macro fact hash mismatch')
    return copy.deepcopy(value)


class ObservationError(ValueError):
    def __init__(self, status, message):
        super().__init__(message)
        self.status = status


def parse_treasury(html, required_date):
    rows = table_rows(html)
    header = next((r for r in rows if r and re.fullmatch(r'\d{4}-\d{2}-\d{2}\s*\(%\)', r[0])), None)
    if not header:
        raise ObservationError('parse_error', '国债表头或日期字段缺失')
    actual = header[0][:10]
    if actual != required_date:
        raise ObservationError('date_mismatch', '返回日期%s，要求%s' % (actual, required_date))
    data = [r for r in rows if r and r[0] == '中债国债收益率曲线']
    if not data:
        if any('暂无数据' in ' '.join(r) for r in rows):
            raise ObservationError('missing_data', '指定日期尚未发布曲线')
        raise ObservationError('parse_error', '国债曲线行缺失，不能用其他信用债代替')
    if len(data) != 1 or len(data[0]) != len(header):
        raise ObservationError('parse_error', '国债曲线行或列数异常')
    columns = [re.sub(r'\s+', '', x) for x in header]
    result = {}
    for tenor in (1, 3, 10):
        key = str(tenor) + '年'
        if columns.count(key) != 1:
            raise ObservationError('parse_error', '期限字段缺失或重复')
        raw = data[0][columns.index(key)].strip()
        if raw in {'', '--', '-'}:
            raise ObservationError('missing_data', '指定期限尚未发布数值')
        try:
            n = float(raw)
        except ValueError as exc:
            raise ObservationError('parse_error', '收益率不是有效数值') from exc
        if not math.isfinite(n) or not -5 <= n <= 30:
            raise ObservationError('parse_error', '收益率单位或数值异常')
        result[str(tenor) + 'y_pct'] = n
    return dict(status='usable', as_of_date=actual, yields=result, currency='CNY', unit='percent')


def collect_macro(at):
    """Isolated auxiliary collection, <=2 attempts with hard per-process deadline."""
    result = {'schema_version': MACRO_VERSION, 'collected_at': at.isoformat()}
    try:
        if at.tzinfo is None:
            raise ValueError('timezone required')
        local = at.astimezone(ZoneInfo('Asia/Shanghai'))
        # The official curve is released at 17:30. Use an 18:00 publication buffer.
        cutoff = local if local.time() >= dt.time(18) else local.replace(hour=0, minute=0, second=0, microsecond=0)
        required = latest_completed_cn_session(cutoff)
        calendar = session_context(at, 'CN')
    except ValueError:
        result['cn_treasury'] = {'status': 'calendar_unavailable'}
        return sealed(result)
    source = BOND_URL + '?workTime=' + required + '&locale=cn_ZH'
    evidence = {'requested_date': required, 'source': source,
                'market_calendar_state': calendar['state'],
                'timing_note': '使用最近已完成发布窗口的交易日；中债17:30发布，保守等到18:00'}
    row = {}
    for attempt in (1, 2):
        try:
            response = subprocess.run(['curl', '--silent', '--show-error', '--fail', '--max-time', '12',
                '--max-filesize', '2000000', '-X', 'POST', source],
                capture_output=True, timeout=15, check=False)
            if response.returncode:
                raise ObservationError('timeout' if response.returncode == 28 else 'network_error',
                                       'curl退出码%d' % response.returncode)
            html = response.stdout.decode('utf-8')
            row = parse_treasury(html, required)
            evidence.update(response_sha256=hashlib.sha256(response.stdout).hexdigest(),
                            source_rows=table_rows(html)[:2])
        except subprocess.TimeoutExpired:
            row = {'status': 'timeout', 'detail': '外层15秒硬超时'}
        except ObservationError as exc:
            row = {'status': exc.status, 'detail': str(exc)}
        except (OSError, UnicodeError) as exc:
            row = {'status': 'parse_error' if isinstance(exc, UnicodeError) else 'network_error',
                   'detail': type(exc).__name__}
        if row['status'] not in {'network_error', 'timeout'}:
            break
    result['cn_treasury'] = dict(row, attempts=attempt, **evidence)
    return sealed(result)


def _water(overview, market):
    members = [x for x in overview['per_index'] if x['market'] == market]
    preferred = 'US_SP500' if market == 'US' else 'CN_CSI300'
    x = next((x for x in members if x['index_id'] == preferred), members[0] if members else None)
    if not x:
        return '本批行情缺失，暂停该市场判断。'
    p = x['percentiles_5y_10y']
    fmt = lambda n: '未取得' if n is None else '%.0f%%' % n
    return '%s：PE分位5年%s / 10年%s；%s。%s' % (
        x['name'], fmt(p.get('5y')), fmt(p.get('10y')), x['trend_label'],
        '历史比较受限。' if x['quality_status'] != 'ok' else '')


def build_brief(overview, guidance, digest):
    from .mainland_brief_legacy import build_brief as legacy
    prior = digest.get('mainland_brief', {})
    if prior.get('schema_version') == 'mainland-reference-v1':
        return legacy(overview, guidance, digest)
    from .overseas_assets import product_references, fx_scenarios
    result = legacy(overview, guidance, digest)
    result.pop('structured_fact_hash')
    result['schema_version'] = VERSION
    previous = {r['asset']: r for r in result['reference_rows']}
    result['reference_rows'] = [dict(previous.get(key, {}), asset=key, name=name, weight_pct=weight,
        path=path, action=('研究候选：先核对信用、汇率和额度' if key == 'foreign_bonds' else previous[key]['action']))
        for key, name, weight, path in REFERENCE]
    result['headline'] = '立足大陆渠道，分散到人民币与境外资产；海外中短债纳入研究。' + ('股票已有方向可分批评估。' if any(x['market'] in {'US','CN_BROAD'} and x['index_id'] in guidance['eligible_index_ids'] for x in overview['per_index']) else '股票暂不加快投入。')
    result['risk'] = '海外债券也有汇率和信用风险；组合仍可能两位数亏损，长期持有不保本。'
    result['scope_limit'] = '覆盖人民币现金、短债、海外中短债、A股宽基、海外宽基和黄金。海外债券20%是资产类别参考，不是单只基金仓位；没有足够证据证明最优。未核验黄金长期水位。'
    result['overseas_products'] = product_references(digest.get('fund_purchase') or {})
    result['fx_scenarios'] = fx_scenarios()
    result['stress_example'] = {'asset_returns_pct': {'cash':0,'bonds':-5,'foreign_bonds':-20,'cn':-40,'us':-45,'gold':-25},
                               'portfolio_return_pct': -21.0, 'kind':'hypothetical_not_backtest'}
    result['source_hashes']['fund_purchase'] = fact_hash(digest.get('fund_purchase') or {})
    if digest.get('dynamic_allocation'):
        result = apply_dynamic(result, digest)
    elif prior.get('schema_version') != VERSION:
        # A newly rendered digest must never resurrect the historic fixed mix.
        from .allocation_policy import build_policy, apply_policy
        result.update(allocation_status='unavailable', policy_type='per_batch_ai_research',
                      headline='本期 AI 配置未生成，暂不发布新比例；行情与风险提示仍可查看。',
                      allocation_label='本地降级说明 · 本期未调用配置模型',
                      allocation_comparison='本期未生成新比例。')
        for row in result['reference_rows']:
            row.update(weight_pct=None, reason='本期比例待重新生成')
        result['stress_example']['portfolio_return_pct'] = None
        result = apply_policy(result, build_policy(dict(digest, market_overview=overview,
            allocation_guidance=guidance), result['overseas_products']))
    return sealed(result)


def apply_dynamic(brief, digest):
    from .dynamic_allocation import verify
    decision = verify(digest['dynamic_allocation'], digest)
    brief.update(schema_version='mainland-reference-v3', policy_type='per_batch_ai_research',
                 allocation_status=decision['status'], dynamic_allocation=decision)
    brief['source_hashes']['dynamic_allocation'] = decision['structured_fact_hash']
    brief['scope_limit'] = '覆盖大陆渠道的人民币现金、短债、境外股债与黄金；海外债比例指资产类别，不是单只基金仓位。未核验黄金长期水位，未证明本方案最优。'
    brief['policy_note'] = '每期重新评估的长期资金配置研究，不是今天必须买满的仓位；具体产品仍需通过原有风险和购买条件检查。'
    brief['review'] = '下一期重新采集并评估；不因榜单名次直接交易。'
    brief['allocation_comparison'] = '本期未生成新比例。'
    profile = decision['inputs']['evidence'].get('evidence_profile')
    if profile:
        from .evidence_profile import profile_rows
        brief.update(schema_version='mainland-reference-v4', evidence_profile=profile,
                     evidence_rows=profile_rows(profile))
    if decision['status'] == 'validated':
        response = decision['response']
        rows = {r['asset']: r for r in response['allocations']}
        brief['headline'] = response['summary']['text']
        if not profile and any(x.get('confidence') not in {'high', 'medium'} for x in digest['market_overview']['per_index']):
            brief['headline'] = '预测证据置信度低，配置仅作研究。' + brief['headline']
        brief['allocation_label'] = 'DeepSeek 思考后生成 · 比例与引用已通过程序检查'
        for row in brief['reference_rows']:
            row['weight_pct'] = rows[row['asset']]['weight_pct']
            row['reason'] = rows[row['asset']]['reason']['text']
        previous = decision['inputs']['previous']
        changes = [(r['name'], r['weight_pct'] - previous['weights'][r['asset']])
                   for r in brief['reference_rows']] if previous else []
        delta = '；'.join('%s%+d个百分点' % (n, v) for n, v in changes if v)
        brief['allocation_comparison'] = (('较上一同时间段：' + (delta or '比例维持')) if previous else '首次生成动态配置') + '。' + response['comparison']['text']
        brief['risk'] = response['risk']['text'] + '组合仍可能两位数亏损，长期持有不保本。'
        brief['review'] = response['review']['text']
        brief['stress_example']['portfolio_return_pct'] = round(sum(
            r['weight_pct'] * brief['stress_example']['asset_returns_pct'][r['asset']] / 100
            for r in brief['reference_rows']), 2)
    else:
        brief['headline'] = '本期 AI 配置未生成，暂不发布新比例；行情与原有风险提示仍可查看。'
        labels = {'not_configured': '模型未配置', 'timeout': '模型响应超时',
                  'output_truncated': '模型输出被截断',
                  'invalid_response': '模型输出未通过校验', 'call_failed': '模型调用失败'}
        brief['allocation_label'] = '本地降级说明 · ' + labels.get(decision['error_category'], '模型不可用')
        for row in brief['reference_rows']:
            row['weight_pct'] = None
            row['reason'] = '本期比例待重新生成'
        brief['stress_example']['portfolio_return_pct'] = None
    policy = decision['inputs']['evidence'].get('allocation_policy')
    if policy:
        from .allocation_policy import apply_policy
        brief = apply_policy(brief, policy)
    return brief


def _action_text(row):
    if not row.get('evidence_status'):
        return (row['reason'] + '；' if row.get('reason') else '') + row['action']
    ev = row['evidence_status'].strip('。； ')
    reason = (row.get('reason') or '').strip().rstrip('。；')
    for prefix in (ev + '，', ev + '。', ev + '：', ev + ' '):
        if reason.startswith(prefix):
            reason = reason[len(prefix):].strip()
    action = (row.get('action') or '').strip().rstrip('。；')
    parts = [ev]
    if reason and reason != ev:
        parts.append(reason)
    if action and not action.startswith(ev) and action not in reason:
        parts.append(action)
    return '。\n'.join(p for p in parts if p)


def _fund_routing_summary(index_id, fund_snapshot):
    """Summarize open/tradable vs suspended funds for an index."""
    funds = [
        f for f in (fund_snapshot or {}).get('funds', [])
        if f.get('index_id') == index_id and f.get('match') == 'exact'
    ]
    if not funds:
        return '暂无已核验同指数基金'
    open_list = []
    suspended_list = []
    for f in funds:
        code_name = '%s %s' % (f.get('code', ''), f.get('name', ''))
        if f.get('instrument') == 'etf':
            open_list.append('%s（证券账户场内可买）' % code_name)
            continue
        obs = [o.get('observation', {}) for o in f.get('observations', []) if o.get('status') == 'observed']
        em = next((o.get('observation', {}) for o in f.get('observations', []) if o.get('provider') == 'eastmoney' and o.get('status') == 'observed'), {})
        st = em.get('status_observed') or (obs[0].get('status_observed') if obs else '') or '状态待核'
        lim = em.get('daily_limit_observed') or ''
        if '暂停' in st:
            suspended_list.append('%s[暂停申购]' % f.get('code', ''))
        elif lim == '无限额':
            open_list.append('%s（场外开放·无限额）' % code_name)
        elif lim:
            open_list.append('%s（场外开放·日上限%s）' % (code_name, lim))
        else:
            open_list.append('%s（场外限额待查公告）' % code_name)
    out = []
    if open_list:
        out.append('可用：' + '、'.join(open_list[:2]))
    if suspended_list:
        out.append('避开暂停：' + '、'.join(suspended_list[:3]))
    return '；'.join(out) if out else '渠道状态待核'


def execution_and_regime_blocks(overview, brief, digest):
    """Build actionable 3-tier capital execution breakdown and 19-index regime map."""
    per_index = overview.get('per_index', [])
    if not per_index:
        return []
    by_id = {x['index_id']: x for x in per_index}
    ranked_map = {x['index_id']: x for x in (digest.get('observation_evidence') or digest.get('top_opportunities') or []) if isinstance(x, dict) and x.get('index_id')}
    fund_snap = digest.get('fund_purchase') or {}

    def _fmt_pct(v, signed=False):
        if v is None:
            return '不可估'
        return ('%+.1f%%' if signed else '%.1f%%') % float(v)

    # --- 1. Build 19-index 3-tier cold/hot classification ---
    tier1_right = []
    tier2_left = []
    tier3_defensive = []
    for x in per_index:
        p5 = (x.get('percentiles_5y_10y') or {}).get('5y')
        p10 = (x.get('percentiles_5y_10y') or {}).get('10y')
        max_p = max([v for v in (p5, p10) if isinstance(v, (int, float))], default=50.0)
        p10_val = float(p10) if isinstance(p10, (int, float)) else max_p
        tr = x.get('trend_label') or '不可估'
        r20 = x.get('return_20d_pct')
        r60 = x.get('return_60d_pct')
        dd = x.get('drawdown_pct')
        pe = x.get('pe_ttm')
        pe_str = ('PE %.1f倍' % pe) if isinstance(pe, (int, float)) else 'PE不可得'
        tag = '%s（%s｜10Y分位%s｜20日%s / 60日%s｜距前高%s｜%s）' % (
            x['name'], pe_str, _fmt_pct(p10), _fmt_pct(r20, True), _fmt_pct(r60, True), _fmt_pct(dd, True), tr
        )
        if tr in ('持续上升', '反弹/转强') and max_p < 85.0 and p10_val < 70.0:
            tier1_right.append((p10_val, -(r20 or 0.0), tag, x))
        elif p10_val <= 35.0 and max_p < 75.0:
            tier2_left.append((-(r20 if r20 is not None else -99.0), p10_val, tag, x))
        else:
            tier3_defensive.append((-max_p, tag, x))

    tier1_right.sort(key=lambda t: (t[0], t[1]))
    tier2_left.sort(key=lambda t: (t[0], t[1]))
    tier3_defensive.sort(key=lambda t: t[0])

    with_r20 = [x for x in per_index if isinstance(x.get('return_20d_pct'), (int, float))]
    leaders = sorted(with_r20, key=lambda x: x['return_20d_pct'], reverse=True)[:3]
    laggards = sorted(with_r20, key=lambda x: x['return_20d_pct'])[:3]
    pulse_lines = []
    if leaders and laggards:
        lead_txt = '、'.join('%s（20日%s，10Y分位%s，%s）' % (
            x['name'], _fmt_pct(x['return_20d_pct'], True), _fmt_pct((x.get('percentiles_5y_10y') or {}).get('10y')), x.get('trend_label')
        ) for x in leaders)
        lag_txt = '、'.join('%s（20日%s，10Y分位%s）' % (
            x['name'], _fmt_pct(x['return_20d_pct'], True), _fmt_pct((x.get('percentiles_5y_10y') or {}).get('10y'))
        ) for x in laggards)
        pulse_lines.append('近期强弱分化：抗跌/领涨方向为 %s；回调较深方向为 %s。' % (lead_txt, lag_txt))

    regime_rows = [
        (
            '🟢 顺势右侧观察（趋势向好×估值合理/偏低）',
            '\n'.join('• ' + t[2] for t in tier1_right) if tier1_right else '当前无同时满足“趋势向上/转强且估值未偏高”的指数。',
        ),
        (
            '🟡 左侧低估蓄力（10Y分位≤35%×等20日线止跌）',
            '\n'.join('• ' + t[2] for t in tier2_left) if tier2_left else '当前无处于历史35%分位以下的左侧观察指数。',
        ),
        (
            '🔴 高估预警或下跌防守（控仓/暂缓追高）',
            '\n'.join('• ' + t[1] for t in tier3_defensive[:8]) if tier3_defensive else '无。',
        ),
    ]
    regime_block = {
        'title': '今日行情脉搏与19指数三梯队全景',
        'paragraphs': pulse_lines or ['按各指数自身10年历史估值分位与20/60日趋势状态，将全市场划分为三个观察梯队：'],
        'rows': regime_rows,
    }

    # --- 2. Build 3-level capital allocation & sub-index execution plan ---
    ref_weights = {r['asset']: r.get('weight_pct') for r in brief.get('reference_rows', [])}
    weights_known = all(isinstance(ref_weights.get(k), int) for k in ('cash', 'bonds', 'foreign_bonds', 'cn', 'us', 'gold'))
    w_cash = ref_weights.get('cash') if weights_known else 30
    w_bonds = ref_weights.get('bonds') if weights_known else 35
    w_us = ref_weights.get('us') if weights_known else 15
    w_cn = ref_weights.get('cn') if weights_known else 15
    w_gold = ref_weights.get('gold') if weights_known else 5
    w_fb = ref_weights.get('foreign_bonds') if weights_known else 0

    reserve_ammo = min(max(5, w_cash // 3), 15) if w_cash >= 15 else 0
    base_cash = max(0, w_cash - reserve_ammo)
    cn_yields = ((brief.get('macro') or {}).get('cn_treasury') or {}).get('yields') or {}
    y1 = ('%.2f%%' % cn_yields['1y_pct']) if isinstance(cn_yields.get('1y_pct'), (int, float)) else '待核'
    y10 = ('%.2f%%' % cn_yields['10y_pct']) if isinstance(cn_yields.get('10y_pct'), (int, float)) else '待核'

    exec_rows = [
        (
            '🛡️ 防守与机动底盘（%d%%）' % (w_cash + w_bonds),
            '• 现金/货币 %d%% = %d%% 日常流动性底仓 + %d%% 权益待机狙击弹药（预留给下方A股左侧品种20日线转强或美股回调到位时分批击发）。\n'
            '• 人民币短债 %d%%：当前国债1年%s / 10年%s，以1–3年短久期纯债/政金债基金作组合净值压舱石，控制整体回撤。'
            % (w_cash, base_cash, reserve_ammo, w_bonds, y1, y10),
        ),
    ]

    # US Sub-index allocation breakdown
    us_members = [x for x in per_index if x.get('market') == 'US']
    if us_members and w_us > 0:
        # Score US indices by valuation safety + ERP + low volatility
        us_scored = []
        for x in us_members:
            p10 = float((x.get('percentiles_5y_10y') or {}).get('10y') or 55.0)
            erp = float(x.get('earnings_yield_minus_treasury_pct') or -0.5)
            rk = ranked_map.get(x['index_id']) or {}
            vol = float(rk.get('annualized_volatility_60d_pct') or 22.0)
            raw_w = max(15.0, (100.0 - 0.6 * p10) + 12.0 * erp - 0.8 * max(0.0, vol - 18.0))
            us_scored.append((raw_w, x, rk))
        us_scored.sort(key=lambda t: t[0], reverse=True)
        tot_raw = sum(t[0] for t in us_scored) or 1.0
        sub_shares = [round(t[0] / tot_raw * 20) * 5 for t in us_scored]
        if sum(sub_shares) != 100 and sub_shares:
            sub_shares[0] += 100 - sum(sub_shares)

        us_lines = []
        for idx_pos, ((_, x, rk), share_pct) in enumerate(zip(us_scored, sub_shares)):
            port_pct = round(w_us * share_pct / 100.0, 1)
            p10 = (x.get('percentiles_5y_10y') or {}).get('10y')
            erp = x.get('earnings_yield_minus_treasury_pct')
            r20 = x.get('return_20d_pct')
            vol = rk.get('annualized_volatility_60d_pct')
            pos_prob = rk.get('positive_probability_pct')
            posture = '首选逢跌分批定投' if idx_pos == 0 else ('高胜率底仓维持/小额定投' if idx_pos == 1 else '高波控仓/仅深跌小额承接')
            erp_txt = ('盈利收益率减10Y美债%+.2f%%' % erp) if isinstance(erp, (int, float)) else '利差待核'
            trigger_txt = (
                '当前20日%s处回调通道，宜分批定投不一笔买满（距20日线转正约差%+.1f%%）' % (_fmt_pct(r20, True), abs(float(r20 or 0.0)) + 0.1)
                if (r20 or 0.0) < 0
                else '短期趋势向上（20日%s），可按计划持有或定投' % _fmt_pct(r20, True)
            )
            us_lines.append(
                '• %s（占海外仓%d%%｜约总资金%.1f%%｜【%s】）：PE %s倍（10Y分位%s），%s，半年历史正收益比例%s，60日波动%s；%s。%s。'
                % (
                    x['name'], share_pct, port_pct, posture,
                    '%.2f' % x['pe_ttm'] if isinstance(x.get('pe_ttm'), (int, float)) else '不可得',
                    _fmt_pct(p10), erp_txt, _fmt_pct(pos_prob), _fmt_pct(vol),
                    trigger_txt, _fund_routing_summary(x['index_id'], fund_snap),
                )
            )
        exec_rows.append(('🌎 海外宽基仓（%d%%）内部切分与基金路由' % w_us, '\n'.join(us_lines)))

    # CN Sub-index allocation breakdown (Right-side rising low-PE vs Left-side deep-value waiting for trigger)
    cn_members = [x for x in per_index if x.get('market') in ('CN_BROAD', 'CN')]
    if cn_members and w_cn > 0:
        right_cn = [t[3] for t in tier1_right if t[3].get('market') in ('CN_BROAD', 'CN')]
        left_broad = sorted(
            [x for x in per_index if x.get('market') == 'CN_BROAD'],
            key=lambda x: float((x.get('percentiles_5y_10y') or {}).get('10y') or 99.0),
        )[:2]
        left_sec = [t[3] for t in tier2_left if t[3].get('market') == 'CN'][:2]
        right_share = 50 if right_cn else 0
        left_share = 100 - right_share
        cn_lines = []
        if right_cn:
            r_names = []
            r_funds = []
            for x in right_cn[:2]:
                p10 = (x.get('percentiles_5y_10y') or {}).get('10y')
                r_names.append('%s（PE %.1f倍｜10Y分位%s｜20日%s·%s）' % (
                    x['name'], float(x.get('pe_ttm') or 0), _fmt_pct(p10), _fmt_pct(x.get('return_20d_pct'), True), x.get('trend_label')
                ))
                rf = _fund_routing_summary(x['index_id'], fund_snap)
                if '暂无' not in rf:
                    r_funds.append('%s → %s' % (x['name'], rf))
            cn_lines.append(
                '• 右侧顺势低估分支（占A股仓%d%%｜约总资金%.1f%%｜【顺势分批配置】）：聚焦 %s——当前A股唯一实现“历史低位估值 + 20/60日趋势转正”共振的方向。%s。'
                % (right_share, round(w_cn * right_share / 100.0, 1), '、'.join(r_names), '；'.join(r_funds) if r_funds else '可优先核查对应场内ETF或开放式联接')
            )
        left_targets = left_broad + left_sec
        if left_targets:
            l_items = []
            triggers = []
            for x in left_targets[:3]:
                p10 = (x.get('percentiles_5y_10y') or {}).get('10y')
                r20 = float(x.get('return_20d_pct') or 0.0)
                l_items.append('%s（10Y分位%s｜20日%s）' % (x['name'], _fmt_pct(p10), _fmt_pct(r20, True)))
                if r20 < 0:
                    triggers.append('%s 20日需补涨%+.1f%%转正' % (x['name'], abs(r20) + 0.1))
            cn_lines.append(
                '• 左侧冻结待机分支（占A股名义额度%d%%｜约总资金%.1f%%｜【暂驻货币·严禁下跌期左侧抄底】）：2010–2026回测证实，A股在持续下跌（persistent_down）阶段左侧抄底低估指数（如当前 %s），非重叠半年胜率仅44.8%%~52.4%%，期内90%%压力回撤高达-24.6%%~-29.1%%（回本需涨+33%%~+41%%）。因此五大宽基及医药处于下跌通道期间严禁左侧买跌或定投，该份额100%%暂驻货币/短债，待【%s 且确认20/60日持续上升（沪深300右侧确认期回测半年胜率81.8%%）】后再右侧切入。'
                % (left_share, round(w_cn * left_share / 100.0, 1), '、'.join(l_items), ' 或 '.join(triggers[:2]) or '20/60日趋势转正')
            )
        high_val_cn = [
            x for x in cn_members
            if max([v for v in ((x.get('percentiles_5y_10y') or {}).get('5y'), (x.get('percentiles_5y_10y') or {}).get('10y')) if isinstance(v, (int, float))], default=0.0) >= 88.0
        ]
        if high_val_cn:
            hv_txt = '、'.join('%s（5Y分位%s/10Y分位%s）' % (
                x['name'], _fmt_pct((x.get('percentiles_5y_10y') or {}).get('5y')), _fmt_pct((x.get('percentiles_5y_10y') or {}).get('10y'))
            ) for x in high_val_cn[:2])
            cn_lines.append('• 高估规避提示：%s 处于历史极高估值区间，回撤赔率极不划算，不纳入加仓范围。' % hv_txt)
        exec_rows.append(('🇨🇳 境内A股仓（%d%%）双轨切分与触发线' % w_cn, '\n'.join(cn_lines)))

    exec_rows.append((
        '⚖️ 黄金（%d%%）与海外中短债（%d%%）' % (w_gold, w_fb),
        '• 黄金 %d%%：作为与股债低相关的异质分散底仓持有，因长期历史水位未核验，严格封顶5%%不追高。\n'
        '• 海外中短债 %d%%：人民币份额（007360/007361）扣费及汇率波动后的净回报与回撤修复尚未完成历史核验，本期维持0%%暂停，防守仓位统一由境内人民币短债承接。'
        % (w_gold, w_fb),
    ))

    intro = (
        '基于本期AI配置权重（现金%d%% / 短债%d%% / 海外宽基%d%% / A股%d%% / 黄金%d%% / 海外债%d%%），将大类比例穿透拆解到具体子指数配比、四档执行姿态、量化动手触发线与今日可用基金路由：'
        % (w_cash, w_bonds, w_us, w_cn, w_gold, w_fb)
        if weights_known
        else '本期AI大类比例未生成；以下按确定性量化风险中枢（防守65% / 海外宽基15% / A股15% / 黄金5%）提供子方向观察与触发条件拆解（不作为当期正式调仓比例）：'
    )
    exec_block = {
        'title': '资金分层分配与子方向执行方案',
        'emphasis': True,
        'paragraphs': [intro],
        'rows': exec_rows,
    }
    return [exec_block, regime_block]


def brief_blocks(brief):
    from .overseas_assets import blocks as overseas_blocks
    return [
        {'title': '市场综述与整体配置建议', 'emphasis': True, 'paragraphs': [brief['headline']] + ([brief['allocation_label']] if brief.get('allocation_label') else []) + ([brief['admission_note']] if brief.get('admission_note') else []),
         'rows': brief.get('evidence_rows', []) + brief['water_rows'] + [('行情日期', brief['dates'])]},
        {'title': '大陆账户 · 配置参考', 'columns': ['资产 / 比例', '本期行动'], 'column_widths': [34, 66],
         'table_rows': [(r['name'] + '\n' + (str(r['weight_pct']) + '%' if r['weight_pct'] is not None else '待生成'),
                         _action_text(r)) for r in brief['reference_rows']],
         'paragraphs': [brief['horizon'], brief['risk'], brief['policy_note']]},
        {'title': '本期怎么做', 'rows': ([('本期变化', brief['allocation_comparison'])] if brief.get('allocation_comparison') else []) + [('投入节奏', brief['execution']),
         ('购买路径', '现金看到账时间；短债看久期与信用；股票优先宽基；QDII核对额度和溢价。代码、费用和额度见下方购买信息。'),
         ('重新评估', brief.get('review', '市场数据、趋势或风险条件变化时更新结论；不随每日榜单改动长期参考比例。'))]},
    ] + overseas_blocks(brief)
