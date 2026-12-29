#!/usr/bin/env python3
import argparse
import datetime as dt
import sys
import fcntl
import json
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from index_valuation.digest_outbox import deliver
from index_valuation.funds.rendering import render_fund_hint
from index_valuation.funds.service import enabled as funds_enabled, attach as attach_funds
from index_valuation.funds.rules import fresh
from weibo_archive import load_json_object, send_feishu_notification, write_json
from scripts.update_index_valuation_daily import _expected_us_close_date


MARKET_LABELS = {"US": "美股", "CN": "A股行业", "CN_BROAD": "A股宽基"}
PUSH_FORMAT_VERSION = "feishu-mobile-plain-v2"


def _market_freshness_lines(digest: dict) -> str:
    dates = digest.get("market_trade_dates", {})
    statuses = digest.get("market_collection_status", {})
    status_labels = {
        "updated": "本次更新",
        "previous_close_market_not_open": "前收盘",
        "failed_previous_data": "采集失败，旧数据",
        "stale_previous_data": "交易日未前进，旧数据",
        "unavailable": "不可用",
    }
    def market_line(market, label):
        status = statuses.get(market, {})
        state = status_labels.get(status.get('status'), status.get('status') or '状态未记录')
        date = dates.get(market) or status.get('trade_date') or '无交易日'
        return '%s%s（%s）' % (label, date, state)
    lines = []
    if 'US' in dates or 'US' in statuses:
        lines.append(market_line('US', '美股'))
    cn = [market for market in ('CN', 'CN_BROAD') if market in dates or market in statuses]
    same_cn_date = (dates.get('CN') or statuses.get('CN', {}).get('trade_date')) == (
        dates.get('CN_BROAD') or statuses.get('CN_BROAD', {}).get('trade_date'))
    same_cn_status = statuses.get('CN', {}).get('status') == statuses.get('CN_BROAD', {}).get('status')
    if len(cn) == 2 and same_cn_date and same_cn_status:
        lines.append(market_line('CN', 'A股'))
    else:
        lines.extend(market_line(market, MARKET_LABELS[market]) for market in cn)
    return '；'.join(lines) or '未提供分市场状态'


def _compact_market_dates(digest: dict) -> str:
    dates = digest.get('market_trade_dates', {})
    statuses = digest.get('market_collection_status', {})
    labels = {'US': '美', 'CN_BROAD': 'A宽', 'CN': 'A行业'}
    def compact_date(value):
        parts = str(value or '').split('-')
        try:
            return '%s/%s' % (int(parts[1]), int(parts[2])) if len(parts) == 3 else '未知'
        except ValueError:
            return '未知'
    parts = []
    for market in ('US', 'CN_BROAD', 'CN'):
        if market not in dates and market not in statuses:
            continue
        status = statuses.get(market, {})
        state = status.get('status')
        suffix = {'updated': '新', 'previous_close_market_not_open': '前收',
                  'failed_previous_data': '失败未入榜',
                  'stale_previous_data': '旧数据未入榜',
                  'unavailable': '不可用'}.get(state, '状态待核')
        parts.append('%s%s%s' % (labels[market],
                                  compact_date(dates.get(market) or status.get('trade_date')),
                                  suffix))
    return '交易日 ' + ' · '.join(parts or ['未知'])


def _short_risk(item: dict) -> str:
    risks = [str(value).strip() for value in item.get('risks', []) if str(value).strip()]
    risk = next((value for value in risks
                 if '综合置信度低' not in value and '低置信度' not in value),
                risks[0] if risks else '数据与模型风险待核')
    if '深回撤' in risk and ('趋势' in risk or '反弹' in risk):
        return '深回撤，趋势待确认'
    if 'vintage' in risk or '回填数据' in risk:
        return '历史回填待验证'
    if '历史序列存在分段' in risk:
        return '历史分段/回填'
    if '预测区间下限' in risk:
        return '下行情景仍明显'
    return risk if len(risk) <= 12 else risk[:11] + '…'


def _plain_research(digest: dict, show_funds: bool = False) -> str:
    """Short mobile notification; all numbers come from deterministic digest fields."""
    items = digest.get('top_opportunities', [])
    if not items:
        return '本次没有满足质量门槛的研究观察项。'
    lines = ['风险调整后观察（非买入指令）']
    for rank, item in enumerate(items, start=1):
        confidence = {'low': '低', 'medium': '中', 'high': '高'}.get(
            str(item.get('ranking_confidence', item.get('confidence', ''))).lower(), '未知')
        tier = {'core_candidate': '稳健候选', 'cautious_watch': '谨慎观察'}.get(
            item.get('capital_growth_tier'), '仅观察')
        median = item.get('forward_6m_median_pct')
        downside = item.get('downside_pct', item.get('forward_6m_p25_pct'))
        stress = item.get('stress_drawdown_pct')
        numbers = []
        if median is not None:
            numbers.append('6月%+.1f%%' % median)
        if downside is not None:
            numbers.append('下限%+.1f%%' % downside)
        if stress is not None:
            numbers.append('压力%.1f%%' % stress)
        name = str(item.get('name') or item.get('index_id') or '指数').removesuffix('指数')
        if rank > 1:
            lines.append('')
        lines.append('%d %s｜%s·%s置信度｜风险：%s' % (
            rank, name, tier, confidence, _short_risk(item)))
        lines.append('   %s' % ('  '.join(numbers) or '收益区间不可估'))
        if show_funds:
            lines.append(render_fund_hint(item, digest.get('fund_purchase')))
    return '\n'.join(lines)


def _purchase_expiry(digest):
    """Old frozen snapshots require review, never a replacement message UUID."""
    snapshot = digest.get('fund_purchase') or {}
    dates = [o.get('evidence', {}).get('fetched_at') for f in snapshot.get('funds', [])
             for o in f.get('observations', []) if o.get('status') == 'observed']
    dates = [dt.datetime.fromisoformat(v) for v in dates if v]
    return (min(dates) + dt.timedelta(minutes=30)).isoformat() if dates else None


def main() -> int:
    parser = argparse.ArgumentParser(description="通过微博监控的飞书通道发送指数Top5")
    parser.add_argument("--digest", required=True)
    parser.add_argument("--feishu-config", required=True)
    parser.add_argument("--state", required=True)
    parser.add_argument("--calendar-date", default=dt.date.today().isoformat())
    parser.add_argument(
        "--delivery-slot",
        choices=("morning", "evening", "manual"),
        required=True,
        help="同一自然日内独立去重的推送批次",
    )
    args = parser.parse_args()

    state_path = Path(args.state)
    state_path.parent.mkdir(parents=True, exist_ok=True)
    with state_path.with_suffix(state_path.suffix + ".lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        return _run(args)


def _run(args):
    digest = load_json_object(Path(args.digest))
    if args.delivery_slot == "morning":
        delivery_scope = str(digest.get("delivery_scope") or "").upper()
        included = {str(value).upper() for value in digest.get("included_markets", [])}
        market_status = digest.get("market_collection_status", {})
        us_status = (market_status.get("US") or {}).get("status")
        if delivery_scope != "MORNING" or "US" not in included:
            raise SystemExit("早间推送安全校验失败：必须使用包含美股的中美早间摘要")
        if market_status and us_status != "updated":
            raise SystemExit("早间推送安全校验失败：本次美股数据未成功更新")
        if market_status:
            expected = _expected_us_close_date(dt.date.fromisoformat(args.calendar_date))
            actual = str(digest.get('market_trade_dates', {}).get('US') or (market_status.get('US') or {}).get('trade_date') or '')
            if actual != expected:
                raise SystemExit('早间推送安全校验失败：美股交易日%s，不是预期的%s' % (actual or '未知', expected))
    # Defense in depth for an older digest that was generated before the batch gate.
    statuses = digest.get('market_collection_status') or {}
    if statuses:
        dates = digest.get('market_trade_dates') or {}
        cn_dates = [str(value.get('trade_date')) for market, value in statuses.items()
                    if market in {'CN', 'CN_BROAD'} and value.get('trade_date')]
        latest_cn = max(cn_dates, default=None)
        def usable(item):
            market = item.get('market')
            if not market:
                return True
            status = statuses.get(market) or {}
            allowed = {'updated'}
            if args.delivery_slot == 'morning' and market in {'CN', 'CN_BROAD'}:
                allowed.add('previous_close_market_not_open')
            if status.get('status') not in allowed:
                return False
            if status.get('trade_date') and dates.get(market) != status['trade_date']:
                return False
            if args.delivery_slot == 'morning' and market in {'CN', 'CN_BROAD'}:
                return dates.get(market) == latest_cn
            return True
        digest['top_opportunities'] = [item for item in digest.get('top_opportunities', [])
                                       if usable(item)]
    config = load_json_object(Path(args.feishu_config))
    state_path = Path(args.state)
    # Corrupt delivery state must fail closed; an empty fallback could resend.
    state = json.loads(state_path.read_text()) if state_path.exists() else {}
    if not isinstance(state, dict) or not isinstance(state.get("deliveries", {}), dict) or not isinstance(state.get("outbox", {}), dict):
        raise ValueError("invalid index delivery ledger; restore or audit before sending")
    if any(not isinstance(slots, list) for slots in state.get("deliveries", {}).values()):
        raise ValueError("invalid delivery slots; refusing to reset deduplication")
    deliveries = state.get("deliveries", {})
    if not isinstance(deliveries, dict):
        deliveries = {}
    sent_slots = deliveries.get(args.calendar_date, [])
    if not isinstance(sent_slots, list):
        sent_slots = []
    if not config.get("auto_send_enabled"):
        raise SystemExit("飞书自动发送未启用")
    fund_enabled = funds_enabled(Path(args.digest).parent)
    if fund_enabled:
        key = args.calendar_date + ':' + args.delivery_slot
        snapshot = digest.get('fund_purchase') or {}
        observations = [o for f in snapshot.get('funds', []) for o in f.get('observations', []) if o.get('status') == 'observed']
        stale = not snapshot or any(not fresh(o.get('evidence', {}), snapshot.get('snapshot_id')) for o in observations)
        if stale and key not in state.get('outbox', {}) and args.delivery_slot not in sent_slots:
            attach_funds(digest, Path(args.digest).parent)
    content = _plain_research(digest, show_funds=fund_enabled)
    if fund_enabled:
        snapshot = digest.get('fund_purchase') or {}
        try:
            checked = dt.datetime.fromisoformat(snapshot['finished_at']).astimezone(
                dt.timezone(dt.timedelta(hours=8))).strftime('%H:%M')
        except (KeyError, TypeError, ValueError):
            checked = '未知'
        content += ('\n\n基金核查%s。公开原费和页面限额不等于渠道实付价或本人余额；'
                    '当前无法确认最省钱产品，请在App与最新公告核对。' % checked)
    try:
        title_date = dt.date.fromisoformat(args.calendar_date).strftime('%Y年%-m月%-d日')
    except ValueError:
        title_date = args.calendar_date
    slot_label = {
        "morning": "早间",
        "evening": "晚间",
        "manual": "手动",
    }[args.delivery_slot]
    content = _compact_market_dates(digest) + '\n\n' + content
    return deliver(
        state_path, state, config,
        "指数观察｜%s%s" % (title_date, slot_label), content,
        args.calendar_date, args.delivery_slot, send_feishu_notification,
        purchase_expires_at=_purchase_expiry(digest) if fund_enabled else None,
    )


if __name__ == "__main__":
    raise SystemExit(main())
