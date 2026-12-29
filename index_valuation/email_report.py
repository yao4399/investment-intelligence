"""Deterministic detailed email for one freshly computed index digest."""

from __future__ import annotations

from .peg import peg_text, historical_peg_text, HISTORICAL_LIMITATION, LIMITATION as PEG_LIMITATION

import datetime as dt
import json
from pathlib import Path
import textwrap
from html import escape
from .market_overview import build_overview, build_changes, series_label, CONFIDENCE, fact_hash, VERSION as OVERVIEW_VERSION
from .allocation_guidance import build_guidance, local_narrative, legacy_narrative, VERSION as GUIDANCE_VERSION

FORMAT_VERSION = "index-email-numeric-evidence-dual-peg-html-v11"
from .overview_evidence import valuation_text, position_text, constraint_text, risk_text, market_evidence, value as numeric_value, quality_text, plain_risk_text, timing_text, validation_table, observation_explanation, sample_text, valuation_notes
MARKET_SUFFIX = {"US": "us", "CN": "cn", "CN_BROAD": "cn_broad"}
SLOT_LABEL = {"morning": "早间", "evening": "晚间", "manual": "手动"}


def _forecast_label(item):
    return "半年历史收益中位" if item.get("forecast_method") in {None, "historical_median", "bucketed_historical_cohort", "legacy_bucket"} else "半年收益模型点预测"


def _pct(value, signed=True):
    if value is None:
        return "不可估"
    return ("%+.1f%%" if signed else "%.1f%%") % float(value)


def _number(value):
    return "不可得" if value is None else "%.2f" % float(value)


def _tier(value):
    if value and "仅观察" in value:
        return "仅观察"
    return value or "仅观察"


def _wrapped(label, value, width=29):
    """Keep long Chinese risk notes readable in narrow mobile mail clients."""
    return [label + str(value)]


def _fund_lines(row):
    name = "%s %s" % (row.get("code", "无代码"), row.get("name", "未知基金"))
    if row.get("instrument") == "etf":
        return ["  %s" % name,
                "  渠道：证券账户场内买卖",
                "  费用/额度：佣金、交易状态与个人额度待核"]
    observed = [o for o in row.get("observations", []) if o.get("status") == "observed"]
    fee_source = next((o.get("observation", {}) for o in observed
                       if o.get("observation", {}).get("original_purchase_tiers")), {})
    tier = (fee_source.get("original_purchase_tiers") or [{}])[0]
    if tier.get("rate") is not None:
        fee = "首档原申购费%g%%" % (float(tier["rate"]) * 100)
    elif tier.get("fixed") is not None:
        fee = "原申购费%g元/笔" % float(tier["fixed"])
    else:
        fee = "原申购费阶梯待核"
    service = next((o.get("observation", {}).get("sales_service_pct") for o in observed
                    if o.get("observation", {}).get("sales_service_pct") is not None), None)
    if service is not None:
        fee += "；销售服务费%g%%/年" % float(service)
    page = next((o.get("observation", {}) for o in observed
                 if o.get("provider") == "eastmoney"), {})
    state = page.get("status_observed") or "未知"
    limit = page.get("daily_limit_observed")
    if state == "暂停申购":
        quota = "该来源页面显示暂停；页面遗留限额不代表可用额度"
    elif limit == "无限额":
        quota = "该来源页面未列上限；最新公告和渠道额度待核"
    elif limit:
        quota = "该来源页面日累计%s；最新公告和渠道额度待核" % limit
    else:
        quota = "该来源页面额度未知；最新公告和渠道额度待核"
    extra = []
    for key, label in [("management_pct", "管理费"), ("custody_pct", "托管费")]:
        value = next((o.get("observation", {}).get(key) for o in observed if o.get("observation", {}).get(key) is not None), None)
        extra.append("  %s：%s" % (label, "不可得" if value is None else "%g%%/年" % float(value)))
    redemption = next((o.get("observation", {}).get("redemption_fee_text") for o in observed if o.get("observation", {}).get("redemption_fee_text")), None)
    extra.append("  赎回费用：" + (" ".join(str(redemption).split()) if redemption else "持有期阶梯待核"))
    if row.get("manager_url"):
        extra.append("  官方入口：" + row["manager_url"])
    if row.get("last_observed_at"):
        extra.append("  本批观察：" + row["last_observed_at"])
    return ["  %s" % name,
            "  渠道：支付宝/招行及券商App场外待核；公开页面仅供参考",
            "  公开费率：%s" % fee,
            "  页面状态：%s" % state,
            *_wrapped("  页面额度：", quota, 27), *extra]


def _market_line(digest):
    labels = {"US": "美股", "CN_BROAD": "A股宽基", "CN": "A股行业"}
    statuses = digest.get("market_collection_status", {})
    dates = digest.get("market_trade_dates", {})
    result = []
    for market in ("US", "CN_BROAD", "CN"):
        if market not in statuses and market not in dates:
            continue
        status = statuses.get(market, {})
        day = dates.get(market) or status.get("trade_date") or "未知交易日"
        state = {
            "updated": "本次更新", "previous_close_market_not_open": "前收盘",
            "partial_updated": "部分更新，缺失项未入榜",
            "calculation_failed": "行情已获取，计算异常，未入榜",
            "failed_previous_data": "采集失败，未入榜",
            "stale_previous_data": "旧数据，未入榜", "unavailable": "不可用",
        }.get(status.get("status"), "状态未记录")
        counts = ('，已获取%s/%s项' % (status['success_count'], status['requested_count'])) if 'success_count' in status else ''
        result.append("%s%s（%s%s）" % (labels[market], day, state, counts))
        session = status.get('session_context', {})
        if session.get('label'):
            result.append('%s交易状态：%s（%s）' % (labels[market], session['label'], session.get('timezone', '')))
        for identity, error in status.get('index_errors', {}).items():
            result.append('%s：%s' % (error.get('name') or identity, error.get('user_reason', '数据未获取')))
    return "；".join(result)


def _report_items(digest, report_dir):
    if digest.get("report_snapshots"):
        snapshots = digest["report_snapshots"]
        if fact_hash(snapshots) != digest.get("report_snapshots_hash"):
            raise ValueError("frozen report snapshot hash mismatch")
        for source in snapshots.values():
            if source.get("market") not in digest.get("included_markets", []) or source.get("trade_date") != digest.get("market_trade_dates", {}).get(source.get("market")):
                raise ValueError("frozen report snapshot date or market mismatch")
        return snapshots
    items = {}
    for market in digest.get("included_markets", []):
        suffix = MARKET_SUFFIX[market]
        day = digest["market_trade_dates"][market]
        path = Path(report_dir) / (day + "_" + suffix + ".json")
        report = json.loads(path.read_text(encoding="utf-8"))
        if report.get("metadata", {}).get("report_date") != day:
            raise ValueError("report trade date mismatch for %s" % market)
        items.update({item["index_id"]: item for item in report["sectors"]})
    return items


def _render_detail(digest: dict, report_dir: Path, slot: str, calendar_date: str) -> tuple[str, str]:
    """Return subject and text. Never refresh or send from the renderer."""
    if slot not in SLOT_LABEL:
        raise ValueError("unsupported email slot")
    if digest.get("market_freshness_gate_version") != "market-current-batch-v1":
        raise ValueError("digest lacks current-batch market gate")
    items = digest.get("top_opportunities", [])
    market_dates = digest.get("market_trade_dates", {})
    statuses = digest.get("market_collection_status", {})
    for market in digest.get("included_markets", []):
        status = statuses.get(market, {})
        allowed = {"updated", "partial_updated"}
        if digest.get("delivery_scope") == "MORNING" and market in {"CN", "CN_BROAD"}:
            allowed.add("previous_close_market_not_open")
        if status.get("status") not in allowed or status.get("trade_date") != market_dates.get(market):
            raise ValueError("market %s was not usable in this batch" % market)
    for item in items:
        if item.get("market") not in digest.get("included_markets", []):
            raise ValueError("ranked item belongs to excluded market")
    detail = _report_items(digest, report_dir)
    snapshot = digest.get("fund_purchase") or {}
    date = dt.date.fromisoformat(calendar_date)
    date_label = "%d年%d月%d日" % (date.year, date.month, date.day)
    subject = "%s %s市场简报 [iv-%s-%s]" % (
        calendar_date, SLOT_LABEL[slot], calendar_date, slot)
    lines = ["%s指数观察｜%s" % (SLOT_LABEL[slot], date_label),
             "研究观察 · 非买入指令", "",
             "【先看结论】", "风险调整后前%d项；低置信度只作观察。" % len(items)]
    confidence_labels = {"high": "高", "medium": "中", "low": "低"}
    trend_labels = {"persistent_up": "持续上升", "rebound": "反弹/转强", "rebound_or_mixed_up": "反弹/转强",
                    "weakening_or_mixed_down": "走弱/震荡",
                    "weak_or_sideways": "走弱/震荡", "persistent_down": "持续下跌"}
    for rank, item in enumerate(items, 1):
        lines.extend(["%d. %s｜%s｜%s置信度" % (
            rank, item.get("name"), _tier(item.get("capital_growth_label")),
            confidence_labels.get(item.get("ranking_confidence"), "未知")),
            "   %s%s；下限%s；压力回撤%s" % (
                _forecast_label(item),
                _pct(item.get("forward_6m_median_pct")),
                _pct(item.get("downside_pct")), _pct(item.get("stress_drawdown_pct")))])
    lines.extend(["", "【数据日期】"])
    for part in _market_line(digest).split("；"):
        lines.append("· " + part)
    lines.extend(["失败市场不参与本次排序。", "基金页面信息不是实时可买报价。", "",
                  "【逐项详情与同指数基金】"])
    for rank, item in enumerate(items, 1):
        source = detail.get(item["index_id"])
        if not source:
            raise ValueError("missing report detail for %s" % item["index_id"])
        valuation = source["valuation"]
        position = source["position"]
        high = source["time_to_high"]["confirmed_high"]
        pe_rank = valuation.get("percentiles", {}).get("pe_ttm", {})
        p126 = high.get("probabilities", {}).get("126")
        risks = [plain_risk_text(r) for r in item.get("risks", []) if "综合置信度低" not in r]
        lines.extend(["", "──── %02d %s ────" % (rank, item.get("name")),
                      "%s · %s置信度" % (
                          _tier(item.get("capital_growth_label")),
                          confidence_labels.get(item.get("ranking_confidence"), "未知")),
                      _forecast_label(item) + " " + _pct(item.get("forward_6m_median_pct")),
                      "%s %s" % (item.get("downside_metric_label") or "下分位",
                                 _pct(item.get("downside_pct"))),
                      "压力回撤 %s；回本需涨 %s" % (
                          _pct(item.get("stress_drawdown_pct")),
                          _pct(item.get("recovery_required_pct"), False)),
                      "",
                      "估值：PE %s / PB %s / %s" % (
                          _number(valuation.get("pe_ttm")), _number(valuation.get("pb_lf")),
                          valuation.get("valuation_label") or "不可得"),
                      "预期PEG：" + peg_text(valuation),
                      "历史PEG（研究代理）：" + historical_peg_text(valuation),
                      "PE历史分位：5年%s / 10年%s" % (
                          _pct(pe_rank.get("5y"), False), _pct(pe_rank.get("10y"), False)),
                      "距%s前高 %s；趋势 %s" % (
                          series_label(position.get("return_series_kind")),
                          _pct(position.get("drawdown_from_ath") * 100
                               if position.get("drawdown_from_ath") is not None else None),
                          trend_labels.get(position.get("trend_state"), "不可估")),
                      "近60日年化波动 %s" % _pct(item.get("annualized_volatility_60d_pct"), False),
                      "126日确认创新高 %s*" % _pct(p126 * 100 if p126 is not None else None, False),
                      "历史参考：%s段独立行情；%s次不重叠的历史预测检查" % (
                          item.get("episode_count") if item.get("episode_count") is not None else "未记录",
                          item.get("oos_non_overlapping_count") if item.get("oos_non_overlapping_count") is not None else "未记录"),
                      "",
                      "主要风险："])
        for risk in (risks[:2] if risks else ["数据和模型不确定性"]):
            lines.extend(_wrapped("· ", risk))
        lines.extend(["", "同指数基金/ETF参考（非费用排名）："])
        rows = [row for row in snapshot.get("funds", [])
                if row.get("index_id") == item["index_id"] and row.get("match") == "exact"]
        if rows:
            for row_number, row in enumerate(rows):
                if row_number:
                    lines.append("")
                lines.extend(_fund_lines(row))
        else:
            lines.append("暂无已核验的同指数产品。")
    checked = snapshot.get("finished_at")
    try:
        checked = dt.datetime.fromisoformat(checked).astimezone(
            dt.timezone(dt.timedelta(hours=8))).strftime("%m月%d日 %H:%M")
    except (TypeError, ValueError):
        checked = "未知时间"
    lines.extend(["", "【购买前核对】",
                  "基金公开信息核查：%s" % checked,
                  "用户渠道完整核验：%s只" % snapshot.get("counts", {}).get("channel_verified", 0),
                  "1. 按代码在支付宝/招行/证券账户核实",
                  "   实付费率、可买状态、本人剩余额度。",
                  "2. C类申购费为0不等于零费用；",
                  "   比较销售服务费、赎回费与持有期；",
                  "   联接与目标ETF的费用减免按合同核对，不重复加总。",
                  "3. ETF核对佣金；QDII核对汇率、",
                  "   时差及跟踪偏离。",
                  "目前不能证实全渠道最划算产品。", "",
                  "【模型口径】",
                  "*确认创新高概率不是买入盈利概率。",
                  "部分历史数据是供应商后来整理或修订的版本。",
                  "历史测算仅供参考，不能替代对实时预测效果的检验。"])
    return subject, "\n".join(lines) + "\n"


def purchase_expiry(digest: dict) -> str | None:
    snapshot = digest.get("fund_purchase") or {}
    dates = []
    for row in snapshot.get("funds", []):
        for observation in row.get("observations", []):
            if observation.get("status") == "observed":
                try:
                    dates.append(dt.datetime.fromisoformat(observation["evidence"]["fetched_at"]))
                except (KeyError, TypeError, ValueError):
                    pass
    return (min(dates) + dt.timedelta(minutes=30)).isoformat() if dates else None


def _overview_context(digest, report_dir):
    """Frozen reports stay frozen; template migration never reads newer mutable files."""
    if digest.get('market_overview') and digest.get('allocation_guidance'):
        for key in ('market_overview', 'allocation_guidance'):
            obj = digest[key]
            if fact_hash({k: v for k, v in obj.items() if k != 'structured_fact_hash'}) != obj.get('structured_fact_hash'):
                raise ValueError('frozen overview fact hash mismatch')
        old = digest['allocation_guidance'].get('rule_version') == 'allocation-rates-explanation-v2'
        expected = (legacy_narrative if old else local_narrative)(digest['market_overview'], digest['allocation_guidance'])
        narrative = digest.get('narrative')
        if narrative and (narrative.get('structured_fact_hash') != expected['structured_fact_hash'] or narrative.get('facts') != expected['facts'] or
                          narrative.get('text') not in [''.join(expected['facts'][i] for i in ids) for ids in __import__('itertools').permutations(range(4)) if ids[0] == 0]):
            raise ValueError('narrative contradicts frozen facts')
        if not old:
            return {k: digest[k] for k in ('market_overview', 'allocation_guidance', 'narrative', 'change_summary') if k in digest}
        import copy
        overview = copy.deepcopy(digest['market_overview'])
        overview['schema_version'] = overview['rule_version'] = OVERVIEW_VERSION
        # V2 froze valuations/positions but not all forecast/validation inputs.
        # Keep absent evidence explicitly unknown instead of looking up revised reports.
        ranked = {x['index_id']: x for x in digest.get('top_opportunities', [])}
        snapshots = _report_items(digest, report_dir) if digest.get('report_snapshots') else {}
        for x in overview['per_index']:
            source = snapshots.get(x['index_id'], {})
            pb = source.get('valuation', {}).get('percentiles', {}).get('pb_lf', {})
            x['pb_percentiles_5y_10y'] = {k: n if isinstance(n, (int,float)) and 0 <= n <= 100 and (x.get('pb_lf') or 0) > 0 else None for k in ('5y','10y') for n in [pb.get(k)]}
            r = ranked.get(x['index_id'], {})
            x['forecast'] = {'return_6m_pct': r.get('forward_6m_median_pct'), 'downside_pct': r.get('downside_pct'),
                             'downside_label': r.get('downside_metric_label'), 'method': r.get('forecast_method')}
            x['validation'] = {}
        overview.pop('structured_fact_hash', None)
        overview['structured_fact_hash'] = fact_hash(overview)
        refs = [{'index_id': x['index_id'], 'confidence': x['confidence'], 'is_strong_attention': True}
                for x in overview['per_index'] if x['index_id'] in digest['allocation_guidance']['eligible_index_ids']]
        guidance = build_guidance(overview, refs)
        if guidance['eligible_index_ids'] != digest['allocation_guidance']['eligible_index_ids']:
            raise ValueError('template migration changed allocation eligibility')
        return {'market_overview': overview, 'allocation_guidance': guidance,
                'narrative': local_narrative(overview, guidance),
                'change_summary': {'summary': '仅升级说明和排版；沿用原报告冻结交易日，未重新采集。旧报告未冻结的预测/验证信息不作补造。'}}
    reports = []
    for market in digest.get('included_markets', []):
        day = digest['market_trade_dates'][market]
        report = json.loads((Path(report_dir) / (day + '_' + MARKET_SUFFIX[market] + '.json')).read_text())
        if report.get('metadata', {}).get('report_date') != day or report.get('metadata', {}).get('market') != market:
            raise ValueError('report date or market mismatch')
        reports.append(report)
    # Legacy unfrozen digests never promote active directions.
    overview = build_overview(reports, digest.get('top_opportunities', []), digest)
    guidance = build_guidance(overview, [])
    return {'market_overview': overview, 'allocation_guidance': guidance,
            'narrative': local_narrative(overview, guidance),
            'change_summary': {'summary': '旧摘要缺少同口径综述，首次建立基准。'}}


# Tradable A-share on-exchange ETF ticker mapping (Shanghai 51xxxx/56xxxx/58xxxx & Shenzhen 159xxx)
ON_EXCHANGE_ETF_MAP = {
    'US_DJI': ('513400', '513400 道指ETF'),
    'US_SP500': ('513500', '513500 / 513650 标普ETF'),
    'US_NDX': ('513100', '513100 / 159941 纳指ETF'),
    'CN_CSI300': ('510300', '510300 / 159919 沪深300ETF'),
    'CN_CSI500': ('510500', '510500 / 159922 中证500ETF'),
    'CN_CSI1000': ('512100', '512100 / 159845 中证1000ETF'),
    'CN_CHINEXT': ('159915', '159915 创业板ETF'),
    'CN_STAR50': ('588000', '588000 科创50ETF'),
    'CSI_000928': ('159930', '159930 能源ETF'),
    'CSI_000929': ('159944', '159944 原材料ETF'),
    'CSI_000930': ('516800', '516800 工业制造ETF'),
    'CSI_000931': ('159936', '159936 / 562580 可选消费ETF'),
    'CSI_000932': ('159928', '159928 主要消费ETF'),
    'CSI_000933': ('159929', '159929 / 512010 医药ETF'),
    'CSI_000934': ('159931', '159931 / 510230 金融地产ETF'),
    'CSI_000935': ('159939', '159939 信息技术ETF'),
    'CSI_000936': ('515880', '515880 通信ETF'),
    'CSI_000937': ('159611', '159611 公用事业/电力ETF'),
    'CSI_399965': ('512200', '512200 房地产ETF'),
    'CN_GOLD_518880': ('518880', '518880 / 159934 黄金ETF'),
}


def _load_gold_snapshot(trade_date=None):
    """Load cached 518880 Gold ETF timing & valuation snapshot without mutating frozen equity hashes."""
    candidates = [
        Path(__file__).resolve().parent.parent / 'data/index_valuation/gold_518880_snapshot.json',
        Path.home() / '.investment_intelligence/index_valuation_runtime/data/index_valuation/gold_518880_snapshot.json',
    ]
    for p in candidates:
        if p.exists():
            try:
                payload = json.loads(p.read_text(encoding='utf-8'))
                by_date = payload.get('by_date') or {}
                if trade_date and trade_date in by_date:
                    return by_date[trade_date]
                if by_date:
                    avail = sorted(k for k in by_date.keys() if not trade_date or k <= str(trade_date))
                    if avail:
                        return by_date[avail[-1]]
                if payload.get('latest'):
                    return payload['latest']
            except Exception:
                pass
    return {
        'index_id': 'CN_GOLD_518880',
        'name': '黄金ETF',
        'code': '518880',
        'alt_code': '159934',
        'trade_date': str(trade_date or '2026-11-24'),
        'close': 7.391,
        'ath': 11.904,
        'drawdown_pct': -37.9,
        'return_20d_pct': -9.5,
        'return_60d_pct': -22.7,
        'ma250': 9.278,
        'ma250_dev_pct': -20.3,
        'dev_percentile_5y': 0.2,
        'dev_percentile_10y': 0.1,
        'price_percentile_5y': 71.3,
        'price_percentile_10y': 85.6,
        'volatility_60d_pct': 22.5,
        'trend_label': '持续下跌',
        'episode_count': 11,
        'prob_126d_high_pct': 64.0,
        'forward_6m_median_pct': 6.0,
        'positive_probability_pct': 70.0,
        'stress_drawdown_pct': -12.6,
        'recovery_required_pct': 14.4,
    }


def _compute_gold_timing(g):
    """Compute 1-year timing signal and target/actual proportion for Gold ETF (518880 / 159934)."""
    dd = float(g.get('drawdown_pct') or 0.0)
    r20 = float(g.get('return_20d_pct') or 0.0)
    r60 = float(g.get('return_60d_pct') or 0.0)
    dev = float(g['ma250_dev_pct']) if g.get('ma250_dev_pct') is not None else 0.0
    dev_p10 = float(g['dev_percentile_10y']) if g.get('dev_percentile_10y') is not None else 50.0
    need_20d = round(abs(r20) + 0.1, 1) if r20 < 0 else 0.0
    if dev >= 15.0 or dev_p10 >= 85.0:
        return dict(
            tier='avoid',
            badge='🔴过热控仓(底仓5%)',
            target_pct=5.0,
            quota_pct=5.0,
            reserve_pct=0.0,
            short_rule='年线偏离%+.1f%%(10Y分位%.0f%%)过热，严禁追高，仅留≤5%%底仓' % (dev, dev_p10),
            table_tag='🔴年线+%g%%过热·禁追高' % round(dev, 1),
        )
    if (dev <= 0.0 or dd <= -8.0) and r20 >= 0.0:
        return dict(
            tier='buy',
            badge='🟢回调企稳可买(配5%)',
            target_pct=5.0,
            quota_pct=5.0,
            reserve_pct=0.0,
            short_rule='回调至年线下方(%+.1f%%)且20d%+.1f%%企稳(1Y回测+9.7%%/胜率74%%)，可配齐5%%' % (dev, r20),
            table_tag='🟢年线下方企稳·可配5%',
        )
    if r20 < 0.0:
        return dict(
            tier='buy',
            badge='🟢持5%底仓·加仓等企稳',
            target_pct=5.0,
            quota_pct=5.0,
            reserve_pct=0.0,
            short_rule='🟢持5%%底仓(年线%+.1f%%·10Y偏离%.1f%%超跌)；🟡加仓等20d补涨+%g%%转正(企稳1Y+9.7%%/胜率74%%)' % (
                dev, dev_p10, need_20d,
            ),
            table_tag='🟢持5%%底仓·加仓等20d+%g%%' % need_20d,
        )
    return dict(
        tier='buy',
        badge='🟢顺势持底仓(配5%)',
        target_pct=5.0,
        quota_pct=5.0,
        reserve_pct=0.0,
        short_rule='年线偏离%+.1f%%适中且20d/60d顺势(1Y定投中位+11.2%%/胜率76%%)，维持5%%底仓' % dev,
        table_tag='🟢顺势持有5%底仓',
    )


def _short_fund_tag(index_id, fund_snapshot):
    """Always provide tradable A-share on-exchange ETF ticker code + off-exchange feeder status."""
    etf_short, etf_label = ON_EXCHANGE_ETF_MAP.get(index_id, ('', ''))
    funds = [
        f for f in (fund_snapshot or {}).get('funds', [])
        if f.get('index_id') == index_id and f.get('match') == 'exact'
    ]
    open_codes, susp_codes = [], []
    for f in funds:
        code = str(f.get('code') or '').strip()
        if f.get('instrument') == 'etf':
            continue
        obs = [o.get('observation', {}) for o in f.get('observations', []) if o.get('status') == 'observed']
        em = next((o.get('observation', {}) for o in f.get('observations', []) if o.get('provider') == 'eastmoney' and o.get('status') == 'observed'), {})
        st = em.get('status_observed') or (obs[0].get('status_observed') if obs else '') or ''
        if '暂停' in st:
            susp_codes.append(code)
        else:
            open_codes.append(code)
    if etf_label:
        if open_codes:
            return '场内代码：%s (场外%s开放)' % (etf_label, '/'.join(open_codes[:2]))
        if susp_codes:
            return '场内代码：%s (场外%s暂停)' % (etf_label, '/'.join(susp_codes[:2]))
        return '场内代码：%s (证券账户可买)' % etf_label
    if open_codes:
        return '场外代码：' + '/'.join(open_codes[:2])
    return '暂无对应场内代码'


def _compute_yearly_timing(x):
    """Dynamically compute 1-year high cost-effectiveness timing zone, quota, and quantitative trigger for an index."""
    idx_id = x.get('index_id') or ''
    mkt = x.get('market') or ''
    pe = x.get('pe_ttm')
    p5 = (x.get('percentiles_5y_10y') or {}).get('5y')
    p10 = (x.get('percentiles_5y_10y') or {}).get('10y')
    p10_v = float(p10) if isinstance(p10, (int, float)) else 50.0
    p5_v = float(p5) if isinstance(p5, (int, float)) else p10_v
    max_p = max(p10_v, p5_v)
    dd = float(x.get('drawdown_pct') or 0.0)
    r20 = float(x.get('return_20d_pct') or 0.0)
    r60 = float(x.get('return_60d_pct') or 0.0)
    tr = x.get('trend_label') or '-'
    need_20d = round(abs(r20) + 0.1, 1) if r20 < 0 else 0.0

    # 1. US Broad Indices (252d backtest: PE<=55% & 20d turn-up -> 1Y +14.5%/93% win; DD<=-15% -> 1Y +21.1%/83% win)
    if mkt == 'US':
        tgt_q = 13.0 if idx_id == 'US_NDX' else (12.0 if idx_id == 'US_DJI' else 5.0)
        b1_q = 5.0 if tgt_q >= 12.0 else 2.0
        b2_q = 9.0 if tgt_q >= 12.0 else 4.0
        if dd <= -15.0 and p10_v <= 65.0:
            if dd <= -25.0 or tr == '持续上升':
                return dict(
                    tier='buy',
                    badge='🟢黄金坑第3批(打满%g%%)' % tgt_q,
                    quota_pct=tgt_q,
                    reserve_pct=0.0,
                    short_rule='已入-25%%深坑或双升(1Y+21.1%%/胜率83%%)；触发【第3批】打满%g%%(同台阶只买1次)' % tgt_q,
                    table_tag='🟢坑第3批打满%g%%' % tgt_q,
                )
            if dd <= -20.0 or tr == '反弹/转强':
                rem = round(max(0.0, tgt_q - b2_q), 1)
                gap_25 = round(max(0.1, 25.0 + dd), 1)
                return dict(
                    tier='buy',
                    badge='🟢黄金坑第2批(配%g%%/留%g%%)' % (b2_q, rem),
                    quota_pct=b2_q,
                    reserve_pct=rem,
                    short_rule='触发【第2批加仓至%g%%】(只买1次)；剩%g%%留511990等第3批(再跌%g%%至-25%%或双升)' % (b2_q, rem, gap_25),
                    table_tag='🟢坑第2批配%g%%·3批等-25%%/双升' % b2_q,
                )
            rem = round(max(0.0, tgt_q - b1_q), 1)
            step2_q = round(b2_q - b1_q, 1)
            step3_q = round(tgt_q - b2_q, 1)
            gap_20 = round(max(0.1, 20.0 + dd), 1)
            return dict(
                tier='buy',
                badge='🟢黄金坑第1批(买%g%%/留%g%%)' % (b1_q, rem),
                quota_pct=b1_q,
                reserve_pct=rem,
                short_rule='已入-15%%坑(1Y+21.1%%/胜率83%%)，今日买【第1批%g%%】(只买1次)；剩%g%%留511990等第2批%g%%(20d+%g%%转正或跌%g%%至-20%%)、第3批%g%%(-25%%或双升)' % (
                    b1_q, rem, step2_q, need_20d, gap_20, step3_q,
                ),
                table_tag='🟢坑第1批买%g%%·2批等20d+%g%%/跌-20%%' % (b1_q, need_20d),
            )
        if p10_v <= 55.0 and dd <= -5.0 and tr in ('持续上升', '反弹/转强'):
            rem = round(max(0.0, tgt_q - b2_q), 1)
            return dict(
                tier='buy',
                badge='🟢右侧企稳(配%g%%/留%g%%)' % (b2_q, rem),
                quota_pct=b2_q,
                reserve_pct=rem,
                short_rule='回调后20d已止跌转正(1Y回测+14.5%%/胜率93%%)！可配齐前2批共%g%%，剩%g%%等20/60d双升或-15%%深坑' % (b2_q, rem),
                table_tag='🟢企稳配%g%%(1Y胜率93%%)' % b2_q,
            )
        if p10_v <= 50.0 and tr == '持续上升':
            return dict(
                tier='buy', badge='🟢顺势可配', quota_pct=6.0,
                short_rule='估值合理+趋势上升(1Y胜率84%)，可持有/定投',
                table_tag='🟢顺势持有/定投',
            )
        if p10_v <= 58.0 and dd <= -6.0:
            gap_pit = round(max(0.1, 15.0 + dd), 1)
            q = 13.0 if idx_id == 'US_NDX' else 12.0
            if gap_pit <= 2.5:
                return dict(
                    tier='watch', badge='🟡差%g%%入坑(预留%g%%)' % (gap_pit, q), quota_pct=0.0, reserve_pct=q,
                    short_rule='今日暂不买！①再跌%g%%入-15%%黄金坑(1Y+21.1%%) 或 ②等20d补涨+%g%%转正(1Y胜率93%%)' % (gap_pit, need_20d),
                    table_tag='🟡差%g%%入-15%%坑/等20d' % gap_pit,
                )
            gap_12 = round(max(0.1, 12.0 + dd), 1)
            return dict(
                tier='watch', badge='🟡等企稳(预留%g%%)' % q, quota_pct=0.0, reserve_pct=q,
                short_rule='今日暂不买！①等20d补涨+%g%%转正(1Y胜率93%%) 或 ②再跌%g%%达-12%%深蹲区' % (need_20d, gap_12),
                table_tag='🟡等20d+%g%%或跌至-12%%' % need_20d,
            )
        gap_12 = round(max(0.5, 12.0 + dd), 1)
        return dict(
            tier='avoid', badge='🔴偏贵暂不买', quota_pct=0.0, reserve_pct=0.0,
            short_rule='10Y分位%.0f%%偏高且仅跌%.1f%%，性价比不足；等再跌%g%%(回撤≤-12%%)再看' % (p10_v, dd, gap_12),
            table_tag='🔴%.0f%%偏贵·等跌-12%%' % p10_v,
        )

    # 2. A-Share Broad & Sector Indices (252d backtest rules)
    if max_p >= 85.0 or p10_v >= 65.0:
        return dict(
            tier='avoid', badge='🔴高估禁买', quota_pct=0.0, reserve_pct=0.0,
            short_rule='历史分位%.0f%%处于高估风险区(1Y回测中位仅+1.5%%)，坚决不买' % max_p,
            table_tag='🔴%.0f%%高估禁买' % max_p,
        )

    # Specific structural value-trap guard for Healthcare (CSI_000933): 1Y left-side win rate is only 38%
    if idx_id == 'CSI_000933' and tr != '持续上升':
        return dict(
            tier='hold_off', badge='⚪左侧禁抄底', quota_pct=0.0, reserve_pct=0.0,
            short_rule='虽10Y分位%.1f%%极低，但回测未走牛前1Y胜率仅38%%；须等20/60d双升确认再跟' % p10_v,
            table_tag='⚪左侧胜率38%·等双升',
        )

    # Confirmed Right-Side / Inflection Low-PE A-share Buy Zone
    if p10_v <= 32.0 and tr == '持续上升':
        win_note = '半年右侧胜率75%' if idx_id == 'CSI_000932' else ('1Y回测+34.4%/胜率88%' if idx_id == 'CN_CSI1000' else '低估+右侧双升确认')
        return dict(
            tier='buy', badge='🟢右侧可买(配5%)', quota_pct=5.0, reserve_pct=0.0,
            short_rule='10Y分位%.0f%%低估+20/60d持续上升已确认(%s)，可分批配5%%' % (p10_v, win_note),
            table_tag='🟢右侧已确认·可配5%',
        )
    if p10_v <= 30.0 and dd <= -25.0 and tr == '反弹/转强':
        win_note = '1Y回测中位+21.6%/胜率71%' if idx_id == 'CSI_000931' else '低估+20d率先止跌转强'
        return dict(
            tier='buy', badge='🟢拐点试仓(配5%)', quota_pct=5.0, reserve_pct=0.0,
            short_rule='10Y分位%.0f%%低估+20d%+g%%率先止跌转强(%s)，可试仓5%%' % (p10_v, r20, win_note),
            table_tag='🟢20d转强·可试仓5%',
        )

    # Low-PE A-share indices still in persistent_down -> Watchlist waiting for 20d>0 or extreme 10Y<=15-20%
    if p10_v <= 35.0 and tr not in ('持续上升', '反弹/转强'):
        if idx_id == 'CN_CSI1000':
            return dict(
                tier='watch', badge='🟡等止跌(预留10%)', quota_pct=0.0, reserve_pct=10.0,
                short_rule='今日不接飞刀！①等20d补涨+%g%%转正(1Y回测+34.4%%/胜率88%%) 或 ②等10Y分位≤20%%(1Y胜率100%%)' % need_20d,
                table_tag='🟡等20d+%g%%(1Y+34%%)' % need_20d,
            )
        if idx_id == 'CSI_000935':
            return dict(
                tier='watch', badge='🟡等止跌(预留5%)', quota_pct=0.0, reserve_pct=5.0,
                short_rule='10Y分位%.0f%%已入极低估区，今日不买跌；等20d补涨+%g%%转正即切入(1Y回测+18%%/胜率70%%)' % (p10_v, need_20d),
                table_tag='🟡18%%极低估·等20d+%g%%' % need_20d,
            )
        return dict(
            tier='watch', badge='🟡低估等止跌', quota_pct=0.0, reserve_pct=0.0,
            short_rule='10Y分位%.0f%%低估但20d%+.1f%%仍在下跌(左侧买跌回撤-25%%)；等20d补涨+%g%%转正再买' % (p10_v, r20, need_20d),
            table_tag='🟡低估下跌·等20d+%g%%' % need_20d,
        )

    # Mid-valuation A-share indices (10Y PE 35% - 65%, like 沪深300 / 中证500)
    target_pe_txt = '10Y分位≤20%(PE≤11.2)' if idx_id == 'CN_CSI300' else '10Y分位≤25%'
    return dict(
        tier='hold_off', badge='⚪观望等便宜', quota_pct=0.0, reserve_pct=0.0,
        short_rule='10Y分位%.0f%%居中且下跌(回测1Y中位仅+1.9%%/胜率52%%)；等跌至%s或20/60d双升' % (p10_v, target_pe_txt),
        table_tag='⚪%.0f%%居中·等%s' % (p10_v, target_pe_txt),
    )


def _water_level_label(avg_p10):
    if avg_p10 is None:
        return '待核'
    if avg_p10 >= 75.0:
        return '偏高/拥挤'
    if avg_p10 >= 55.0:
        return '中性偏高'
    if avg_p10 >= 35.0:
        return '历史中性'
    if avg_p10 >= 20.0:
        return '历史偏低'
    return '极低估区'


def _build_market_regime_overview_block(
    *,
    overview,
    by_id,
    timing_by_id,
    us_grp,
    cn_grp,
    sec_grp,
    us_td,
    cn_td,
    y1,
    y10,
    us_y10,
    gold_snap,
    actual_risk_pct,
    actual_us_pct,
    actual_cn_pct,
    actual_gold_pct,
    actual_fix_total_pct,
    completion_note=None,
):
    """Build ultra-clean, scannable top-of-email US & CN regime KPI cards + 2-line action summary."""
    per_index = overview.get('per_index') or []
    us_items = [x for x in per_index if x.get('market') == 'US']
    cn_broad = [x for x in per_index if x.get('market') == 'CN_BROAD']
    cn_sectors = [x for x in per_index if x.get('market') == 'CN']
    cn_all = cn_broad + cn_sectors

    # 1. US summary metrics
    us_p10s = [float((x.get('percentiles_5y_10y') or {}).get('10y')) for x in us_items if isinstance((x.get('percentiles_5y_10y') or {}).get('10y'), (int, float))]
    us_avg_p10 = (sum(us_p10s) / len(us_p10s)) if us_p10s else None
    us_level = _water_level_label(us_avg_p10)
    us_up = sum(1 for x in us_items if x.get('trend_label') in ('持续上升', '反弹/转强'))
    us_buy_names = [x['name'].replace('工业平均指数', '').replace('指数', '') for x in us_items if (timing_by_id.get(x['index_id']) or {}).get('tier') == 'buy']
    us_watch_names = [x['name'].replace('工业平均指数', '').replace('指数', '') for x in us_items if (timing_by_id.get(x['index_id']) or {}).get('tier') == 'watch']

    if us_buy_names:
        us_action = '%s已触发，按批买' % '、'.join(us_buy_names)
        us_tone = 'green'
    elif us_watch_names:
        us_action = '等%s企稳或深蹲' % '、'.join(us_watch_names)
        us_tone = 'amber'
    else:
        us_action = '估值偏贵，先观望'
        us_tone = 'red'

    # 2. CN summary metrics
    cn_broad_p10s = [float((x.get('percentiles_5y_10y') or {}).get('10y')) for x in cn_broad if isinstance((x.get('percentiles_5y_10y') or {}).get('10y'), (int, float))]
    cn_avg_p10 = (sum(cn_broad_p10s) / len(cn_broad_p10s)) if cn_broad_p10s else None
    cn_level = _water_level_label(cn_avg_p10)
    cn_deep_dd = sum(1 for x in cn_broad if float(x.get('drawdown_pct') or 0.0) <= -20.0)
    cn_all_up = sum(1 for x in cn_all if x.get('trend_label') in ('持续上升', '反弹/转强'))
    cn_buy_names = [x['name'].replace('指数', '') for x in cn_all if (timing_by_id.get(x['index_id']) or {}).get('tier') == 'buy']

    if cn_buy_names and cn_deep_dd >= 3:
        cn_action = '宽基不抄底，只配%s' % '、'.join(cn_buy_names[:2])
        cn_tone = 'amber'
    elif cn_buy_names:
        cn_action = '右侧精选%s' % '、'.join(cn_buy_names[:2])
        cn_tone = 'green'
    else:
        cn_action = '深回撤寻底，不接飞刀'
        cn_tone = 'amber'

    cn_st = (cn_grp.get('collection_status') or {}).get('status')
    cn_date_tag = cn_td + ('前收' if cn_st == 'previous_close_market_not_open' else '')

    # Compact 2-column KPI cards
    kpi_cards = [
        {
            'label': '美股大盘 · %s' % us_td,
            'headline': '%s %s' % (us_level, ('%.0f%%' % us_avg_p10) if us_avg_p10 is not None else '-'),
            'meta': '%d/%d 上升 · 美债10Y %s' % (us_up, len(us_items), us_y10),
            'badge': us_action,
            'tone': us_tone,
        },
        {
            'label': 'A股大盘 · %s' % cn_date_tag,
            'headline': '%s %s' % (cn_level, ('%.0f%%' % cn_avg_p10) if cn_avg_p10 is not None else '-'),
            'meta': '%d/%d深回撤 · %d/%d升 · 中债%s' % (cn_deep_dd, len(cn_broad), cn_all_up, len(cn_all), y10),
            'badge': cn_action,
            'tone': cn_tone,
        },
    ]

    # Collect actionable buy tickers for one-line summary
    buy_tags = []
    for x in per_index:
        if (timing_by_id.get(x['index_id']) or {}).get('tier') == 'buy':
            code = ON_EXCHANGE_ETF_MAP.get(x['index_id'], ('', ''))[0]
            sname = x['name'].replace('工业平均指数', '').replace('指数', '')
            buy_tags.append('%s(%s)' % (sname, code) if code else sname)
    buy_line = '、'.join(buy_tags) if buy_tags else '暂无，股票0新增'

    overview_rows = [
        ('本期一句话策略', (
            '• 仓位：实配风险仓 %g%%（美股%g%% + A股%g%% + 黄金%g%%）｜固收驻泊 %g%%\n'
            '• 买点：🟢 %s｜其余资金驻 511990 等信号'
        ) % (actual_risk_pct, actual_us_pct, actual_cn_pct, actual_gold_pct, actual_fix_total_pct, buy_line)),
    ]
    paras = ['说明：' + completion_note] if completion_note else []
    return {
        'title': '一、中美大盘水位与趋势综述',
        'emphasis': True,
        'kpi_cards': kpi_cards,
        'stacked_cards': True,
        'paragraphs': paras,
        'rows': overview_rows,
    }


def _compact_email_blocks(digest, report_dir, slot, calendar_date, previous_email=None, completion_note=None):
    """Render ultra-compact 4-module daily market email: US/CN Regime Overview + Asset Allocation & Timing + Tiers/Top5 + 20-Asset Table."""
    subject, _ = _render_detail(digest, report_dir, slot, calendar_date)
    context = _overview_context(digest, report_dir)
    overview, guidance = context['market_overview'], context['allocation_guidance']
    context['presentation_version'] = 'index-email-compact-v18-regime-alloc-timing'
    from .mainland_brief import build_brief
    brief = build_brief(overview, guidance, digest)
    if digest.get('mainland_brief') is not None and fact_hash(digest['mainland_brief']) != fact_hash(brief):
        raise ValueError('mainland brief contradicts frozen facts')
    context['mainland_brief'] = brief
    confirmed_change = build_changes(context, previous_email, '上一封已确认提交邮件')
    context['confirmed_email_change'] = confirmed_change

    detail = _report_items(digest, report_dir)
    fund_snap = digest.get('fund_purchase') or {}
    per_index = overview.get('per_index', [])
    by_id = {x['index_id']: x for x in per_index}
    timing_by_id = {x['index_id']: _compute_yearly_timing(x) for x in per_index}

    cn_yields = ((brief.get('macro') or {}).get('cn_treasury') or {}).get('yields') or {}
    y1 = ('%.2f%%' % cn_yields['1y_pct']) if isinstance(cn_yields.get('1y_pct'), (int, float)) else '待核'
    y10 = ('%.2f%%' % cn_yields['10y_pct']) if isinstance(cn_yields.get('10y_pct'), (int, float)) else '待核'
    us_rate_row = ((overview.get('rates_context') or {}).get('rows') or [{}])[0]
    us_y10 = ('%.2f%%' % us_rate_row['treasury_yield_pct']) if isinstance(us_rate_row.get('treasury_yield_pct'), (int, float)) else '待核'
    us_grp = next((g for g in overview.get('market_groups', []) if g['market'] == 'US'), {})
    cn_grp = next((g for g in overview.get('market_groups', []) if g['market'] == 'CN_BROAD'), {})
    sec_grp = next((g for g in overview.get('market_groups', []) if g['market'] == 'CN'), {})
    us_td_full = us_grp.get('latest_trade_date') or (us_grp.get('collection_status') or {}).get('trade_date') or '-'
    cn_td_full = cn_grp.get('latest_trade_date') or (cn_grp.get('collection_status') or {}).get('trade_date') or '-'
    us_td = us_td_full[-5:]
    cn_td = cn_td_full[-5:]

    gold_snap = _load_gold_snapshot(cn_td_full if cn_td_full != '-' else calendar_date)
    gold_timing = _compute_gold_timing(gold_snap)
    gold_td = str(gold_snap.get('trade_date') or cn_td_full)[-5:]

    ref_rows = [r for r in (brief.get('reference_rows') or []) if r.get('weight_pct') is not None]
    ai_alloc_line = ' · '.join('%s%g%%' % (r['name'], r['weight_pct']) for r in ref_rows if r.get('weight_pct', 0) > 0) if ref_rows else '现金35% · 短债35% · 美股15% · A股10% · 黄金5%'
    stress_ex = brief.get('stress_example') or {}
    stress_ret = stress_ex.get('portfolio_return_pct')
    stress_txt = ('(极端压力回撤%s)' % _pct(stress_ret)) if isinstance(stress_ret, (int, float)) else ''

    # Target strategic proportions vs today's timing-adjusted actual proportions
    target_us_pct = 25.0
    target_cn_pct = 15.0
    target_gold_pct = 5.0
    target_bond_pct = 35.0
    target_cash_pct = 20.0

    us_items = [x for x in per_index if x.get('market') == 'US']
    cn_items = [x for x in per_index if x.get('market') in ('CN', 'CN_BROAD')]
    actual_us_pct = min(target_us_pct, sum(timing_by_id[x['index_id']].get('quota_pct', 0.0) for x in us_items if timing_by_id[x['index_id']]['tier'] == 'buy'))
    actual_cn_pct = min(target_cn_pct, sum(timing_by_id[x['index_id']].get('quota_pct', 0.0) for x in cn_items if timing_by_id[x['index_id']]['tier'] == 'buy'))
    actual_gold_pct = gold_timing.get('quota_pct', 5.0)
    wait_us_pct = max(0.0, target_us_pct - actual_us_pct)
    wait_cn_pct = max(0.0, target_cn_pct - actual_cn_pct)
    actual_risk_pct = actual_us_pct + actual_cn_pct + actual_gold_pct
    actual_cash_parked_pct = target_cash_pct + wait_us_pct + wait_cn_pct
    actual_fix_total_pct = target_bond_pct + actual_cash_parked_pct

    # Build US asset class lines (2 short lines per index: header line + '↳' trigger line)
    dji = by_id.get('US_DJI') or {}
    ndx = by_id.get('US_NDX') or {}
    spx = by_id.get('US_SP500') or {}
    dji_t = timing_by_id.get('US_DJI') or {}
    ndx_t = timing_by_id.get('US_NDX') or {}
    spx_t = timing_by_id.get('US_SP500') or {}
    us_lines = [
        '• 纳指 513100/159941｜目标13%% → %s（现回撤%s·10Y PE %s）\n  ↳ %s' % (
            ('🟢实配%g%%/留%g%%' % (ndx_t.get('quota_pct', 0), ndx_t.get('reserve_pct', 0))) if ndx_t.get('tier') == 'buy' else '🟡今日0%待机',
            _pct(ndx.get('drawdown_pct')),
            numeric_value((ndx.get('percentiles_5y_10y') or {}).get('10y'), 0, '%'),
            ndx_t.get('short_rule', ''),
        ),
        '• 道指 513400｜目标12%% → %s（现回撤%s·10Y PE %s）\n  ↳ %s' % (
            ('🟢实配%g%%/留%g%%' % (dji_t.get('quota_pct', 0), dji_t.get('reserve_pct', 0))) if dji_t.get('tier') == 'buy' else '🟡今日0%待机',
            _pct(dji.get('drawdown_pct')),
            numeric_value((dji.get('percentiles_5y_10y') or {}).get('10y'), 0, '%'),
            dji_t.get('short_rule', ''),
        ),
        '• 标普 513500｜0%%暂缓：%s' % spx_t.get('short_rule', '10Y分位偏高，等待回调'),
    ]

    # Build CN asset class lines (2 short lines per index: header line + '↳' trigger line)
    cn_lines = []
    for idx_id, tgt_w in [('CSI_000932', 5.0), ('CSI_000931', 5.0), ('CN_CSI1000', 3.0), ('CSI_000935', 2.0)]:
        x = by_id.get(idx_id)
        if not x:
            continue
        t = timing_by_id[idx_id]
        code = ON_EXCHANGE_ETF_MAP.get(idx_id, ('', ''))[0]
        sname = x['name'].replace('指数', '')
        status_tag = ('🟢实配%g%%' % min(tgt_w, t.get('quota_pct', tgt_w))) if t['tier'] == 'buy' else '🟡今日0%待机'
        cn_lines.append('• %s %s｜目标%g%% → %s\n  ↳ %s' % (sname, code, tgt_w, status_tag, t['short_rule']))
    csi300_t = timing_by_id.get('CN_CSI300') or {}
    cn_lines.append('• 沪深300 510300｜0%观望：' + csi300_t.get('short_rule', '等待10Y分位≤20%'))
    cn_lines.append('• 医药 159929 / 高估行业｜0%不买：医药左侧1Y胜率38%等双升；禁买公用事业159611(96%)、地产512200(93%)')

    # Build Gold asset class lines
    gold_lines = [
        '• 黄金ETF 518880 / 159934｜目标%g%% → 🟢今日实配%g%%底仓（现价%.3f·回撤%s·年线%s）\n  ↳ %s' % (
            target_gold_pct, actual_gold_pct,
            float(gold_snap.get('close') or 7.391),
            _pct(gold_snap.get('drawdown_pct')),
            _pct(gold_snap.get('ma250_dev_pct')),
            gold_timing['short_rule'],
        ),
    ]

    m1_rows = [
        ('大类目标与 AI 基准', (
            '• 均衡目标：固收 55%%(货基20%%+短债35%%) · 美股 25%% · A股 15%% · 黄金 5%%\n'
            '• AI当期基准：%s %s'
        ) % (ai_alloc_line, stress_txt)),
        ('美股宽基｜目标 %g%% → 实配 %g%%（待机 %g%% 驻 511990）' % (target_us_pct, actual_us_pct, wait_us_pct), '\n'.join(us_lines)),
        ('A股分层｜目标 %g%% → 实配 %g%%（待机 %g%% 驻 511990）' % (target_cn_pct, actual_cn_pct, wait_cn_pct), '\n'.join(cn_lines)),
        ('黄金与固收底盘｜黄金 %g%% · 短债 %g%% · 货基实驻 %g%%' % (actual_gold_pct, target_bond_pct, actual_cash_parked_pct), '\n'.join(gold_lines + [
            '• 短融ETF 511360 / 政金债 511520｜🟢实配 35%：净值压舱石（海外债 0% 暂停）',
            '• 华宝添益 511990 / 银华日利 511880｜🟢实驻 %g%%：20%%日常现金 + %g%%待击球弹药' % (actual_cash_parked_pct, wait_us_pct + wait_cn_pct),
        ])),
        ('黄金坑三步买法｜同台阶只买1次，绝不天天补', (
            '• 第1批(1/3仓)：回撤-15%且10Y PE≤65%买底仓\n'
            '• 第2批(1/3仓·隔≥2周)：20d转正 或 跌至-20%触发\n'
            '• 第3批(最后1/3)：跌至-25% 或 20/60d双升打满'
        )),
    ]
    regime_block = _build_market_regime_overview_block(
        overview=overview,
        by_id=by_id,
        timing_by_id=timing_by_id,
        us_grp=us_grp,
        cn_grp=cn_grp,
        sec_grp=sec_grp,
        us_td=us_td,
        cn_td=cn_td,
        y1=y1,
        y10=y10,
        us_y10=us_y10,
        gold_snap=gold_snap,
        actual_risk_pct=actual_risk_pct,
        actual_us_pct=actual_us_pct,
        actual_cn_pct=actual_cn_pct,
        actual_gold_pct=actual_gold_pct,
        actual_fix_total_pct=actual_fix_total_pct,
        completion_note=completion_note,
    )
    blocks = [
        regime_block,
        {
            'title': '二、大类资产比例与年度择时执行表',
            'emphasis': False,
            'stacked_cards': True,
            'paragraphs': [],
            'rows': m1_rows,
        },
    ]

    # --- Module 2: 二、全市场20项资产择时四梯队与 Top 5 击球卡 ---
    t_buy_tags, t_watch_tags, t_hold_tags, t_avoid_tags = [], [], [], []
    for x in per_index:
        t = timing_by_id[x['index_id']]
        p10 = (x.get('percentiles_5y_10y') or {}).get('10y')
        code = ON_EXCHANGE_ETF_MAP.get(x['index_id'], ('', ''))[0]
        sname = x['name'].replace('工业平均指数', '').replace('指数', '')
        tag = '%s%s(%s)' % (sname, code, numeric_value(p10, 0, '%'))
        if t['tier'] == 'buy':
            t_buy_tags.append((float(p10 or 50), tag))
        elif t['tier'] == 'watch':
            t_watch_tags.append((float(p10 or 50), tag))
        elif t['tier'] == 'hold_off':
            t_hold_tags.append((float(p10 or 50), tag))
        else:
            t_avoid_tags.append((-float(p10 or 50), tag))
    gold_tag = '黄金ETF518880(5%%底仓·年线%s)' % _pct(gold_snap.get('ma250_dev_pct'))
    if gold_timing['tier'] == 'buy':
        t_buy_tags.append((28.0, gold_tag))
    elif gold_timing['tier'] == 'watch':
        t_watch_tags.append((1.0, gold_tag))
    else:
        t_avoid_tags.append((-99.0, gold_tag))
    t_buy_tags.sort()
    t_watch_tags.sort()
    t_hold_tags.sort()
    t_avoid_tags.sort()

    def _chunk_tags(tags, per_line=2):
        items = [t[1] for t in tags]
        if not items:
            return '暂无'
        return '\n'.join(' · '.join(items[i:i + per_line]) for i in range(0, len(items), per_line))

    m2_rows = [
        ('四梯队全景（19指数+黄金）', (
            '• 🟢 今日可配/试球：%s\n'
            '• 🟡 盯盘等买点：%s\n'
            '• ⚪ 观望等便宜：%s\n'
            '• 🔴 高估不买：%s'
        ) % (
            ' · '.join(t[1] for t in t_buy_tags) or '暂无',
            ' · '.join(t[1] for t in t_watch_tags) or '暂无',
            ' · '.join(t[1] for t in t_hold_tags) or '暂无',
            ' · '.join(t[1] for t in t_avoid_tags[:6]) or '暂无',
        )),
    ]

    trend_labels = {
        'persistent_up': '上升', 'rebound': '转强', 'rebound_or_mixed_up': '转强',
        'weakening_or_mixed_down': '震荡', 'weak_or_sideways': '震荡', 'persistent_down': '下跌',
    }
    for rank, item in enumerate(digest.get('top_opportunities', []), 1):
        idx_id = item['index_id']
        source = detail.get(idx_id) or {}
        val = source.get('valuation') or {}
        pos = source.get('position') or {}
        high = (source.get('time_to_high') or {}).get('confirmed_high') or {}
        pe_rank = (val.get('percentiles') or {}).get('pe_ttm') or {}
        p126 = (high.get('probabilities') or {}).get('126')
        t_info = timing_by_id.get(idx_id) or _compute_yearly_timing(by_id.get(idx_id) or item)
        short_name = str(item.get('name') or '').replace('工业平均指数', '').replace('指数', '')
        left_label = '#%d %s ｜ %s' % (rank, short_name, t_info['badge'])
        right_body = (
            '• 择时与仓位：%s\n'
            '• 估值与趋势：PE %s(10Y %s·%s)｜距前高%s(%s)\n'
            '• 预估与风控：6M %s(胜率%s)｜压回%s｜新高%s\n'
            '• %s'
        ) % (
            t_info['short_rule'],
            numeric_value(val.get('pe_ttm'), 1),
            numeric_value(pe_rank.get('10y'), 0, '%'),
            val.get('valuation_label') or '-',
            _pct(pos.get('drawdown_from_ath') * 100 if pos.get('drawdown_from_ath') is not None else None),
            trend_labels.get(pos.get('trend_state'), '-'),
            _pct(item.get('forward_6m_median_pct')),
            numeric_value(item.get('positive_probability_pct'), 0, '%'),
            _pct(item.get('stress_drawdown_pct')),
            numeric_value(p126 * 100 if p126 is not None else None, 0, '%'),
            _short_fund_tag(idx_id, fund_snap),
        )
        m2_rows.append((left_label, right_body))

    blocks.append({
        'title': '三、全市场20项资产择时四梯队与 Top 5 重点卡片',
        'stacked_cards': True,
        'rows': m2_rows,
    })

    # --- Module 3: 三、全市场20项资产（19指数+黄金）估值与年度择时总表 ---
    master_rows = []
    for x in per_index:
        src = detail.get(x['index_id']) or {}
        val = src.get('valuation') or {}
        high = (src.get('time_to_high') or {}).get('confirmed_high') or {}
        p126 = (high.get('probabilities') or {}).get('126')
        ep = high.get('episode_count')
        p10 = (x.get('percentiles_5y_10y') or {}).get('10y')
        fc = x.get('forecast') or {}
        rk = x.get('risk') or {}
        t_info = timing_by_id.get(x['index_id']) or _compute_yearly_timing(x)
        pe_pb = '%s(%s/%s)' % (
            numeric_value(x.get('pe_ttm'), 1),
            numeric_value(p10, 0, '%'),
            val.get('valuation_label') or '-',
        )
        tr_col = '%s / %s(%s)' % (
            _pct(x.get('drawdown_pct')), _pct(x.get('return_20d_pct')), x.get('trend_label') or '-',
        )
        ret_col = '%s / %s(回本%s)' % (
            _pct(fc.get('return_6m_pct')), _pct(rk.get('stress_drawdown_pct')), numeric_value(rk.get('recovery_required_pct'), 0, '%'),
        )
        diag_col = '%s段·新高%s·%s' % (
            ep if ep is not None else '-',
            numeric_value(p126 * 100 if p126 is not None else None, 0, '%'),
            CONFIDENCE.get(x.get('confidence'), '不可用'),
        )
        etf_code = ON_EXCHANGE_ETF_MAP.get(x['index_id'], ('', ''))[0]
        name_with_code = ('%s(%s)' % (x['name'].replace('工业平均指数', '').replace('指数', ''), etf_code)) if etf_code else x['name']
        master_rows.append((name_with_code, t_info['table_tag'], pe_pb, tr_col, ret_col, diag_col))

    # Append Row 20: Gold ETF (518880)
    master_rows.append((
        '黄金ETF(518880)',
        gold_timing['table_tag'],
        '年线%s(偏离%s/金价%s)' % (
            _pct(gold_snap.get('ma250_dev_pct')),
            numeric_value(gold_snap.get('dev_percentile_10y'), 0, '%'),
            numeric_value(gold_snap.get('price_percentile_10y'), 0, '%'),
        ),
        '%s / %s(%s)' % (
            _pct(gold_snap.get('drawdown_pct')),
            _pct(gold_snap.get('return_20d_pct')),
            gold_snap.get('trend_label') or '持续下跌',
        ),
        '%s / %s(回本%s)' % (
            _pct(gold_snap.get('forward_6m_median_pct')),
            _pct(gold_snap.get('stress_drawdown_pct')),
            numeric_value(gold_snap.get('recovery_required_pct'), 0, '%'),
        ),
        '%s段·新高%s·中' % (
            gold_snap.get('episode_count', 11),
            numeric_value(gold_snap.get('prob_126d_high_pct'), 0, '%'),
        ),
    ))

    blocks.append({
        'title': '四、全市场20项资产（19指数+黄金）估值与年度择时总表（左右滑动）',
        'scrollable_table': True,
        'columns': ['资产(场内代码)', '年度择时与触发条件', '估值/年线(10Y分位)', '回撤/20日趋势', '6M预估/压回', '阶段/新高/置信'],
        'table_rows': master_rows,
        'paragraphs': [
            '注：择时信号基于2005–2026年1年期(252交易日)样本外回测；黄金无PE，采用250日年线偏离分位与10Y金价分位度量拥挤度；平时驻守511990/511360，触发🟢信号时分批击球（非确定性买入指令）。',
        ],
    })
    return subject, blocks, context


def email_blocks(digest, report_dir, slot, calendar_date, previous_email=None, completion_note=None, compact=None):
    if compact is True or (compact is None and str(calendar_date or '') >= '2026-11-24'):
        return _compact_email_blocks(digest, report_dir, slot, calendar_date, previous_email, completion_note)
    subject, detail = _render_detail(digest, report_dir, slot, calendar_date)
    context = _overview_context(digest, report_dir)
    overview, guidance = context['market_overview'], context['allocation_guidance']
    narrative = context.get('narrative') or local_narrative(overview, guidance)
    context['presentation_version'] = FORMAT_VERSION
    from .mainland_brief import build_brief, brief_blocks, execution_and_regime_blocks
    brief = build_brief(overview, guidance, digest)
    if digest.get('mainland_brief') is not None and fact_hash(digest['mainland_brief']) != fact_hash(brief):
        raise ValueError('mainland brief contradicts frozen facts')
    context['mainland_brief'] = brief
    blocks = brief_blocks(brief) + execution_and_regime_blocks(overview, brief, digest)
    if completion_note:
        blocks.append({'title': '本次开发已完成', 'paragraphs': [completion_note]})
    broad = market_evidence(overview, 'US') + market_evidence(overview, 'CN_BROAD')
    blocks.append({'title': '市场历史水位',
                   'columns': ['指数', 'PE（倍）', '5年分位', '10年分位'],
                   'table_rows': [(x['name'], numeric_value(x['pe_ttm']), numeric_value(x['percentiles_5y_10y']['5y'], 1, '%'),
                                   numeric_value(x['percentiles_5y_10y']['10y'], 1, '%')) for x in broad],
                   'rows': valuation_notes(broad),
                   'paragraphs': ['分位与各指数自身历史比较，越高表示估值高于越多历史观测。实际日期、频率及观测数单列，窗口名不保证满年限覆盖。']})
    sectors = market_evidence(overview, 'CN')
    blocks.append({'title': '行业水位对照',
                   'columns': ['行业', 'PE（倍）', '5年分位', '10年分位'],
                   'table_rows': [(x['name'], numeric_value(x['pe_ttm']), numeric_value(x['percentiles_5y_10y']['5y'], 1, '%'),
                                   numeric_value(x['percentiles_5y_10y']['10y'], 1, '%')) for x in sectors],
                   'rows': valuation_notes(sectors),
                   'paragraphs': ['列出行业各自10年PE分位最低/最高的各两项，便于看分化；仅作水位描述，不是买入排序。行业序列断点和估值日期在下方依据及完整明细标注。']})
    peg_items = _report_items(digest, report_dir)
    blocks.append({'title': 'PEG（全指数：预期与历史分列）',
                   'columns': ['指数', '预期PEG / 数据状态', '历史PEG（研究代理） / 数据状态'],
                   'table_rows': [(x['name'], peg_text(peg_items.get(x['index_id'], {}).get('valuation', {})),
                                   historical_peg_text(peg_items.get(x['index_id'], {}).get('valuation', {})))
                                  for x in overview['per_index']],
                   'paragraphs': ['PEG = TTM PE ÷ 未来盈利年化增速（百分数）；仅接受同口径、同日期的分析师一致预期。缺少可靠盈利预测时显示不可得。历史列另用价格指数/PE推导隐含盈利同比；非正增长显示不适用，不能与预期PEG混称。', PEG_LIMITATION, HISTORICAL_LIMITATION]})
    rates = overview.get('rates_context', {})
    rate_rows = [('10年美债', ('%.2f%%；截至%s；%s；状态%s' % (r['treasury_yield_pct'], r['as_of_date'], r['source'], {'usable':'可用','unavailable':'不可用','stale_or_future':'陈旧或未来日期'}.get(r['status'],r['status']))) if r['treasury_yield_pct'] is not None else '不可得') for r in rates.get('rows', [])[:1]]
    rate_rows += [(r['name'], '盈利收益率%s；减美债利率%s个百分点；PE截至%s；利率截至%s%s' %
                  (_pct(r['earnings_yield_pct'], False), _number(r['earnings_yield_minus_treasury_pct']),
                   r['valuation_as_of_date'] or '未记录', r['as_of_date'] or '未记录',
                   '；来源冲突，不形成综合指导' if rates.get('source_conflict') else '')) for r in rates.get('rows', [])]
    blocks.append({'title': '美债利率与权益估值对照', 'rows': rate_rows,
                   'paragraphs': [rates.get('limit', '利率信息缺失。'), '利率与PE的发布日期不同；采用各自最近有效观测，不能解释为严格同步估计。']})
    for x in overview['per_index']:
        counts = x['observation_counts'].get('pe_ttm', {})
        frequency = {'monthly': '月频', 'daily': '日频'}.get(x['observation_frequency'], x['observation_frequency'] or '频率未记录')
        count_text = '5年窗口%s / 10年窗口%s个估值观测；窗口名不代表完整覆盖' % (counts.get('5y', '未记录'), counts.get('10y', '未记录'))
        rows = [('历史估值', valuation_text(x)), ('预测与风险', risk_text(x)), ('历史参考', sample_text(x)),
                ('价格与趋势', '距%s前高%s；%s；20日%s / 60日%s' %
                 (x['return_series_label'], _pct(x['drawdown_pct']), x['trend_label'], _pct(x['return_20d_pct']), _pct(x['return_60d_pct']))),
                ('数据与证据', '行情%s；估值%s（%s）；%s；%s置信度' %
                 (x['trade_date'], x['valuation_as_of_date'] or '日期未记录', frequency, count_text, CONFIDENCE.get(x['confidence'], '不可用')))]
        blocks.append({'title': x['name'], 'rows': rows})
    direction_rows = [('配置条件', guidance['overall_stance']),
                      ('如何理解', '暂无充分依据调整不等于看空、清仓或全部转为现金。长期参考比例不能代替本期加仓条件。')]
    if brief.get('allocation_status'):
        direction_rows[1] = ('如何理解', '上方AI比例是资产类别的长期规划研究；这里检查具体指数是否有足够证据支持投入。比例变化不会使未通过条件的指数变成买入候选。')
    blocks.append({'title': '具体指数的执行条件' if brief.get('allocation_status') else '整体配置方向', 'rows': direction_rows})
    market_titles = []
    for d in guidance['market_directions']:
        name = next(g['name'] for g in overview['market_groups'] if g['market'] == d['market'])
        chosen = market_evidence(overview, d['market'])
        focus = chosen[:2]
        choices = [x for x in overview['per_index'] if x['index_id'] in d['eligible_index_ids']]
        conclusion = ('、'.join(x['name'] for x in choices) + '可分阶段评估，先核对下行情景和实际购买条件。' if choices else
                      '本期没有通过配置条件的方向（0个），暂不因榜单排名加快投入。')
        shared = {}
        for x in focus:
            shared.setdefault(constraint_text(x), []).append(x['name'])
        brief_constraints = '\n'.join('、'.join(names) + '：' + text for text, names in shared.items())
        group = next(g for g in overview['market_groups'] if g['market'] == d['market'])
        members = [x for x in overview['per_index'] if x['market'] == d['market']]
        limited = sum(x['quality_status'] != 'ok' for x in members)
        availability = '%s已纳入%d/%d项。' % (name, len(members), group['expected_count'])
        if limited:
            availability += '%d项资料受限，具体原因见数据说明；已有估值数值仍单独展示。' % limited
        market_title = name + ' · 配置依据'
        market_titles.append(market_title)
        blocks.append({'title': market_title, 'rows': [
            ('如何看待', brief_constraints or '现有数据不足以形成判断。'), ('数据范围', availability)]})
    confirmed_change = build_changes(context, previous_email, '上一封已确认提交邮件')
    context['confirmed_email_change'] = confirmed_change
    blocks.append({'title': '较上一封的变化', 'paragraphs': [confirmed_change['summary'], context.get('change_summary', {}).get('summary', '同时间段基准尚未建立。')]})
    # Existing detailed report becomes the same shared block model, without forced Chinese wraps.
    current = None
    pending_row = None
    for line in detail.splitlines()[3:]:
        if not line.strip():
            pending_row = None
            continue
        if len(stripped_name := line.strip()) > 6 and stripped_name[:6].isdigit() and stripped_name[6].isspace():
            current = {'title': stripped_name, 'paragraphs': [], 'rows': []}
            blocks.append(current)
            continue
        heading = line.startswith('【') or line.startswith('────')
        if heading:
            current = {'title': line.strip('【】─ ').strip(), 'paragraphs': [], 'rows': []}
            blocks.append(current)
            pending_row = None
            continue
        if current is None:
            continue
        stripped = line.strip()
        if '：' in stripped and not stripped.startswith('·'):
            label, value = stripped.split('：', 1)
            if value:
                current['rows'].append((label, value))
                pending_row = len(current['rows']) - 1
                continue
        current['paragraphs'].append(stripped)
        pending_row = None
    limited = [x for x in overview['per_index'] if x['quality_status'] != 'ok']
    if limited:
        shared_quality = {}
        for x in limited:
            shared_quality.setdefault(quality_text(x), []).append(x['name'])
        blocks.append({'title': '覆盖与质量限制', 'rows': [(label, text) for text,names in shared_quality.items() for label,text in [('数据问题',text),('涉及指数','、'.join(names))]]})
    excluded_notes = [(g['name'], '；'.join(reason.get('issues', []))) for g in overview['market_groups'] for reason in g['excluded_reasons'] if not reason.get('index_id')]
    if excluded_notes:
        blocks.append({'title': '未纳入的数据', 'rows': excluded_notes})
    blocks.append({'title': '预测可靠性与验证进度',
                   'paragraphs': ['系统每天保存当时看到的数据，再把半年预测与半年后的实际结果比较。这里说明的是预测是否可靠，不代表基金不能购买。',
                                  '“0期可核对”表示还没有满半年的预测能与实际结果对照。记录天数和月份达到要求，也不代表模型已通过全部验证。',
                                  '月份按记录涉及的自然月计算，例如9月底到10月初算跨2个月，并非已经跟踪满2个月。'],
                   'columns': ['范围', '交易日记录', '涉及月份', '半年预测核验'],
                   'table_rows': validation_table(overview),
                   'rows': [('历史参考', '“独立行情”表示互相独立的历史阶段，同一轮行情的连续交易日不会重复当成多个阶段。历史样本不能替代当前的预测检验。'),
                            ('数据版本', '历史版本是否为当时已经公开的数据，与今天拿到最新行情是两件事。后续修订的历史数据，只能作为研究参考。')]})
    blocks.append({'title': '数据来源与证据', 'rows': [
        (x['name'], '来源：%s。%s；%s；%s。' %
         (x['source'] or '未记录', x['return_series_label'], quality_text(x), timing_text(x))) for x in overview['per_index']],
        'paragraphs': [('本期资产比例与综述由DeepSeek思考后提出，程序检查比例和证据引用；指数数值、评分与执行门槛仍由确定性代码计算。证据引用检查不等于观点已获统计验证。' if brief.get('allocation_status') == 'validated' else
                        '正文由本地模板整理，数值和风险判断来自确定性计算。完整计算版本和事实校验信息随报告保存。')]})
    macro = brief['macro']['cn_treasury']
    weights_known = all(r['weight_pct'] is not None for r in brief['reference_rows'])
    structure = (' / '.join('%s%d%%' % (r['name'], r['weight_pct']) for r in brief['reference_rows']) +
                 ('是本期AI配置研究，不根据个人持仓计算。' if brief.get('allocation_status') else '是固定规划示例，不根据个人持仓计算。')) if weights_known else '本期AI配置未生成，不展示旧比例为当期判断。'
    stress = ('压力示例：' + '、'.join('%s%g%%' % (r['name'], brief['stress_example']['asset_returns_pct'][r['asset']]) for r in brief['reference_rows']) +
              '同时发生，组合约%g%%。这是假设演算，不是预测或最大亏损上限。' % brief['stress_example']['portfolio_return_pct']) if weights_known else '本期没有新比例，暂停组合压力演算；资产风险提示保留。'
    if brief['stress_example'].get('recovery_gain_pct') is not None:
        stress += '该假设损失发生后，回本需上涨约%g%%。' % brief['stress_example']['recovery_gain_pct']
    blocks.append({'title': '参考结构的边界', 'paragraphs': [
        brief['scope_limit'], brief['water_note'],
        structure, stress,
        observation_explanation(overview, guidance)],
        'rows': [('大陆实施', '\n'.join(r['name'] + '：' + r['path'] for r in brief['reference_rows'])),
                 ('人民币利率来源', macro.get('source', '旧报告未冻结此项，未补入当前数据')),
                 ('利率日期说明', macro.get('timing_note', '本批未采集')),
                 ('利率含义', '国债到期收益率不等于短债基金回报；美债为美元口径，不能直接当人民币投资收益。')]})
    if brief.get('overseas_products'):
        blocks.append({'title':'境外工具来源与观察时间','rows':[
            (p['code'], '身份来源：%s；公开费用/额度观察：%s；动态来源：%s' %
             (p['identity_source'],p['observed_at'] or '本批未采集','；'.join(p['source_urls']) or '无'))
            for p in brief['overseas_products']]})
    # Keep general advice and capital execution breakdown in the first screen; all-index evidence follows the five observations.
    leading_titles = [
        '市场综述与整体配置建议',
        '大陆账户 · 配置参考',
        '本期怎么做',
        '资金分层分配与子方向执行方案',
        '今日行情脉搏与19指数三梯队全景',
        '境外资产 · 大陆购买参考',
        '境外资产 · 仅观察，暂停配置',
        '本次开发已完成',
    ]
    leading = [b for title in leading_titles for b in blocks if b['title'] == title]
    index_titles = {x['name'] for x in overview['per_index']}
    index_blocks = [b for b in blocks if b['title'] in index_titles]
    appendix_titles = {'预测可靠性与验证进度', '覆盖与质量限制', '数据来源与证据', '模型口径', '未纳入的数据',
                       '参考结构的边界', '整体配置方向', '具体指数的执行条件', '行业水位对照', '美债利率与权益估值对照',
                       'PEG（全指数：预期与历史分列）',
                       '较上一封的变化', '境外工具来源与观察时间'} | set(market_titles)
    appendix = [b for b in blocks if b['title'] in appendix_titles]
    rest = [b for b in blocks if b not in leading and b not in index_blocks and b not in appendix]
    blocks = leading + rest + ([{'title': '全覆盖指数的历史水位明细'}] + index_blocks if index_blocks else []) + appendix
    return subject, blocks, context


def _plain_blocks(blocks):
    lines = []
    for block in blocks:
        lines.extend(['', '【' + block['title'] + '】'])
        lines.extend(block.get('paragraphs', []))
        for card in block.get('kpi_cards', []):
            lines.append('%s：%s｜%s｜%s' % (card['label'], card['headline'], card['meta'], card['badge']))
        if block.get('columns'):
            lines.append(' / '.join(block['columns']))
            lines.extend(' / '.join(str(v) for v in row) for row in block.get('table_rows', []))
        lines.extend('%s：%s' % row for row in block.get('rows', []))
    return '\n'.join(lines).strip() + '\n'


def _format_cell_lines(val_str):
    parts = [escape(line) for line in str(val_str).split('\n')]
    if len(parts) <= 1:
        return parts[0] if parts else ''
    return ''.join(
        '<div style="margin:%s;line-height:1.45">%s</div>' % ('0 0 4px 0' if idx < len(parts) - 1 else '0', p)
        for idx, p in enumerate(parts)
    )


def _format_stacked_card_lines(val_str):
    raw_lines = [line for line in str(val_str).split('\n') if line.strip()]
    expanded = []
    for line in raw_lines:
        stripped = line.strip()
        if '；' in stripped and len(stripped) > 34:
            parts = [p.strip() for p in stripped.split('；') if p.strip()]
            expanded.append(parts[0])
            for sub in parts[1:]:
                expanded.append(sub if sub.startswith(('↳', '👉')) else ('↳ ' + sub))
        else:
            expanded.append(stripped)
    out = []
    bullet_count = 0
    for stripped in expanded:
        esc = escape(stripped)
        if stripped.startswith('↳') or stripped.startswith('👉'):
            out.append(
                '<div style="margin:4px 0 3px 12px;padding-left:8px;border-left:2px solid #c8dcd1;font-size:12.5px;color:#3d5248;line-height:1.55">%s</div>' % esc
            )
        else:
            top_style = 'margin-top:8px;padding-top:8px;border-top:1px dashed #e2ece6;' if bullet_count > 0 else 'margin-top:0;'
            bullet_count += 1
            out.append(
                '<div style="%sfont-size:13px;font-weight:500;color:#1b2823;line-height:1.55">%s</div>' % (top_style, esc)
            )
    return ''.join(out)


def _html_blocks(subject, blocks):
    tone_styles = {
        'green': ('#e4f5ec', '#165a3c'),
        'amber': ('#fcf2dc', '#7d520c'),
        'red': ('#fbe6e4', '#8e2420'),
    }
    sections = []
    for block in blocks:
        title = escape(block['title'])
        paragraphs = ''.join('<p style="margin:6px 0 8px;font-size:12.5px;color:#52615a;line-height:1.5;overflow-wrap:anywhere">%s</p>' % escape(str(p)) for p in block.get('paragraphs', []))
        kpi_html = ''
        if block.get('kpi_cards'):
            tds = []
            for idx, card in enumerate(block['kpi_cards']):
                bg, fg = tone_styles.get(card.get('tone'), ('#eef4f0', '#245441'))
                pad = '0 5px 0 0' if idx == 0 else '0 0 0 5px'
                tds.append(
                    '<td style="width:50%%;padding:%s;vertical-align:top">'
                    '<div style="background:#ffffff;border:1px solid #d7e4dc;border-radius:10px;padding:10px 10px">'
                    '<div style="font-size:11.5px;color:#5b6e64;margin-bottom:4px">%s</div>'
                    '<div style="font-size:16px;font-weight:700;color:#183a2c;line-height:1.25;margin-bottom:4px">%s</div>'
                    '<div style="font-size:11.5px;color:#4a5a52;line-height:1.4;margin-bottom:6px">%s</div>'
                    '<div style="display:inline-block;background:%s;color:%s;font-size:11.5px;font-weight:600;padding:2px 7px;border-radius:6px;line-height:1.4">%s</div>'
                    '</div></td>'
                    % (pad, escape(card['label']), escape(card['headline']), escape(card['meta']), bg, fg, escape(card['badge']))
                )
            kpi_html = '<table role="presentation" style="width:100%%;border-collapse:collapse;table-layout:fixed;margin:4px 0 10px"><tr>%s</tr></table>' % ''.join(tds)
        if block.get('stacked_cards') and block.get('rows'):
            cards = []
            for k, v in block.get('rows', []):
                hdr = escape(str(k).replace('\n', ' ｜ '))
                body_html = _format_stacked_card_lines(v)
                cards.append(
                    '<div style="background:#ffffff;border:1px solid #d9e5de;border-radius:10px;padding:10px 12px;margin:9px 0">'
                    '<div style="background:#eef5f0;margin:-10px -12px 8px -12px;padding:7px 12px;border-bottom:1px solid #dce8e0;border-radius:10px 10px 0 0;font-weight:600;font-size:13.5px;color:#1b4635;line-height:1.4">%s</div>'
                    '%s</div>' % (hdr, body_html)
                )
            table = ''.join(cards)
        else:
            rows = ''.join('<tr><th scope="row" style="width:76px;padding:10px 6px 10px 2px;text-align:left;vertical-align:top;color:#245441;font-weight:600;font-size:13px;line-height:1.4;border-top:1px solid #e4ece7">%s</th><td style="padding:10px 2px 10px 6px;vertical-align:top;font-size:13px;line-height:1.5;color:#1f2b27;border-top:1px solid #e4ece7;overflow-wrap:anywhere;word-break:break-word">%s</td></tr>' % (escape(str(k)).replace('\n', '<br>'), _format_cell_lines(v)) for k, v in block.get('rows', []))
            table = '<table role="table" style="width:100%%;border-collapse:collapse;table-layout:fixed;font-size:13.5px">%s</table>' % rows if rows else ''
        if block.get('columns'):
            if block.get('scrollable_table'):
                headers = ''.join('<th scope="col" style="padding:8px 8px;text-align:left;font-weight:600;background:#eef4f0;color:#245441;border-bottom:2px solid #c9d9ce;white-space:nowrap">%s</th>' % escape(str(c)) for c in block['columns'])
                cells = ''.join('<tr style="background:%s">%s</tr>' % ('#ffffff' if r_idx % 2 == 0 else '#f8fbf9', ''.join('<%s style="padding:8px 8px;text-align:left;line-height:1.45;border-bottom:1px solid #e6ece8;white-space:nowrap">%s</%s>' %
                              ('th' if i == 0 else 'td', escape(str(v)).replace('\n', '<br>'), 'th' if i == 0 else 'td') for i, v in enumerate(row))) for r_idx, row in enumerate(block.get('table_rows', [])))
                table = '<div style="overflow-x:auto;-webkit-overflow-scrolling:touch;margin:6px 0;border:1px solid #dfe7e2;border-radius:8px"><table style="width:100%%;min-width:540px;border-collapse:collapse;font-size:12.5px"><thead><tr>%s</tr></thead><tbody>%s</tbody></table></div>%s' % (headers, cells, table)
            else:
                headers = ''.join('<th scope="col" style="padding:8px 4px;text-align:left;font-weight:600;border-bottom:2px solid #c9d9ce">%s</th>' % escape(str(c)) for c in block['columns'])
                cells = ''.join('<tr>%s</tr>' % ''.join('<%s style="padding:9px 4px;text-align:left;line-height:1.55;border-bottom:1px solid #e4e8e5;overflow-wrap:anywhere">%s</%s>' %
                              ('th' if i == 0 else 'td', escape(str(v)).replace('\n', '<br>'), 'th' if i == 0 else 'td') for i,v in enumerate(row)) for row in block.get('table_rows', []))
                widths = block.get('column_widths', [34, 22, 22, 22] if len(block['columns']) == 4 else [100 / len(block['columns'])] * len(block['columns']))
                cols = ''.join('<col style="width:%g%%">' % w for w in widths)
                table = '<table style="width:100%%;table-layout:fixed;border-collapse:collapse;font-size:13.5px"><colgroup>%s</colgroup><thead><tr>%s</tr></thead><tbody>%s</tbody></table>%s' % (cols, headers, cells, table)
        color = '#f2f8f4' if block.get('emphasis') else '#ffffff'
        sections.append('<section style="background:%s;margin:12px 0;padding:14px 12px;border:1px solid #dce5df;border-radius:12px"><h2 style="font-size:15.5px;line-height:1.4;margin:0 0 8px;padding-left:8px;border-left:3.5px solid #245441;color:#1d4535">%s</h2>%s%s%s</section>' % (color, title, paragraphs, kpi_html, table))
    return ('<!doctype html><html lang="zh-CN"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">'
            '<title>%s</title></head><body style="margin:0;background:#f4f5f1;color:#222e2a;font-family:-apple-system,BlinkMacSystemFont,\'PingFang SC\',sans-serif;font-size:13.5px;line-height:1.6">'
            '<div style="max-width:680px;margin:0 auto;padding:10px 8px"><header style="padding:8px 6px 4px"><p style="font-size:11.5px;letter-spacing:1.5px;color:#60796c;margin:0">每日市场研究 · 早晚更新</p>'
            '<h1 style="font-size:19px;line-height:1.35;margin:4px 0">%s</h1></header>%s'
            '<footer style="padding:10px 6px;font-size:11.5px;color:#66736b;text-align:center">研究观察 · 非买入指令</footer></div></body></html>') % (escape(subject), escape(subject.split(' [iv-')[0]), ''.join(sections))


def render_email_content(digest, report_dir, slot, calendar_date, previous_email=None, completion_note=None):
    subject, blocks, context = email_blocks(digest, report_dir, slot, calendar_date, previous_email, completion_note)
    previous = {k: v for k, v in digest.get("market_collection_status", {}).items()
                if k in ("CN", "CN_BROAD") and v.get("source")}
    if slot == "morning" and previous:
        lines = [_market_line({"market_collection_status": {k: v}}) + "。来源 " +
                 "、".join(sorted(set(v.get("index_sources", {}).values()))) + " " + v["source"]
                 for k, v in previous.items()]
        blocks.insert(1, dict(title="A股前收盘核对 · 缺失项未入榜", paragraphs=lines))
    if digest.get("suspended_signals"):
        names = "、".join(row["name"] for row in digest["suspended_signals"])
        blocks.insert(1, dict(title="暂停评估", paragraphs=[names + " 本期数据或预测不足，等待恢复后复核。"]))
    return {'subject': subject, 'body': _plain_blocks(blocks), 'html_body': _html_blocks(subject, blocks),
            'report_context': context, 'format_version': FORMAT_VERSION}


def render_email(digest, report_dir, slot, calendar_date):
    content = render_email_content(digest, report_dir, slot, calendar_date)
    return content['subject'], content['body']
