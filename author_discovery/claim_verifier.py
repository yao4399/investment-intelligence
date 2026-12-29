"""Ex-post market claim verification engine and live shadow PIT claim ledger."""
from __future__ import annotations

from bisect import bisect_right
from datetime import datetime, timedelta, timezone
import json
from pathlib import Path
import re
import sqlite3
from statistics import median
from zoneinfo import ZoneInfo
import time
import urllib.error
import urllib.parse
import urllib.request

from .assessment import build_author_shared_prefix, evidence_spans, sample_posts
from .storage import digest, now

VERIFIER_VERSION = 'claim-verifier-v2.0'
CACHE_MAX_DAYS = 7
CLUSTER_TRADING_DAYS = 30
HORIZONS = (20, 60, 120)

# Local index_valuation.sqlite assets (total_return_close preferred, close fallback).
INDEX_CATALOG = (
    dict(asset_id='CN_CSI300', label='沪深300', market='CN', benchmark_id='CN_CSI300',
         aliases=('沪深300', '000300', '510300', 'A股大盘', 'A股核心资产', '大盘蓝筹')),
    dict(asset_id='CN_CSI500', label='中证500', market='CN', benchmark_id='CN_CSI300',
         aliases=('中证500', '000905', '510500', '中盘股')),
    dict(asset_id='CN_CSI1000', label='中证1000', market='CN', benchmark_id='CN_CSI300',
         aliases=('中证1000', '000852', '512100', '小盘股')),
    dict(asset_id='CN_CHINEXT', label='创业板指', market='CN', benchmark_id='CN_CSI300',
         aliases=('创业板指', '创业板', '399006', '159915')),
    dict(asset_id='CN_STAR50', label='科创50', market='CN', benchmark_id='CN_CSI300',
         aliases=('科创50', '科创板', '000688', '588000')),
    dict(asset_id='CSI_000932', label='主要消费', market='CN', benchmark_id='CN_CSI300',
         aliases=('主要消费', '必选消费', '白酒', '食品饮料', '000932', '消费板块')),
    dict(asset_id='CSI_000931', label='可选消费', market='CN', benchmark_id='CN_CSI300',
         aliases=('可选消费', '家电', '乘用车', '汽车板块', '000931')),
    dict(asset_id='CSI_000933', label='医药卫生', market='CN', benchmark_id='CN_CSI300',
         aliases=('医药卫生', '医药生物', '创新药', '医疗器械', '中药', '医药板块', '000933')),
    dict(asset_id='CSI_000935', label='信息技术', market='CN', benchmark_id='CN_CSI300',
         aliases=('信息技术', '半导体', '芯片', '消费电子', '软件', '算力', '科技板块', '000935')),
    dict(asset_id='CSI_000936', label='通信服务', market='CN', benchmark_id='CN_CSI300',
         aliases=('通信服务', '光模块', '运营商', '通信板块', '传媒', '000936')),
    dict(asset_id='CSI_000934', label='金融地产', market='CN', benchmark_id='CN_CSI300',
         aliases=('金融地产', '银行板块', '银行股', '保险板块', '券商', '非银金融', '000934')),
    dict(asset_id='CSI_000928', label='中证能源', market='CN', benchmark_id='CN_CSI300',
         aliases=('中证能源', '煤炭', '石油石化', '油气', '能源板块', '000928')),
    dict(asset_id='CSI_000929', label='原材料', market='CN', benchmark_id='CN_CSI300',
         aliases=('原材料', '有色金属', '化工', '黄金矿业', '钢铁', '周期股', '000929')),
    dict(asset_id='CSI_000930', label='中证工业', market='CN', benchmark_id='CN_CSI300',
         aliases=('中证工业', '工程机械', '军工', '电网设备', '光伏', '锂电', '新能源', '000930')),
    dict(asset_id='CSI_000937', label='公用事业', market='CN', benchmark_id='CN_CSI300',
         aliases=('公用事业', '电力板块', '水电', '核电', '红利公用', '000937')),
    dict(asset_id='US_SP500', label='标普500', market='US', benchmark_id='US_SP500',
         aliases=('标普500', '标普', 'S&P500', 'S&P 500', 'SPX', 'SPY', 'VOO', '美股大盘', 'US equities', 'U.S. equities')),
    dict(asset_id='US_NDX', label='纳斯达克100', market='US', benchmark_id='US_SP500',
         aliases=('纳斯达克100', '纳指100', '纳斯达克', '纳指', 'NDX', 'QQQ', '美股科技', 'Nasdaq 100', 'Nasdaq')),
    dict(asset_id='US_DJI', label='道琼斯', market='US', benchmark_id='US_SP500',
         aliases=('道琼斯', '道指', 'DJI', 'DIA', 'Dow Jones')),
)

# High-frequency flagship equities with sector index fallback for offline/proxy resilience.
EQUITY_CATALOG = (
    dict(asset_id='SH600519', label='贵州茅台', market='CN', benchmark_id='CN_CSI300', fallback_index_id='CSI_000932', aliases=('贵州茅台', '茅台', '600519', 'SH600519')),
    dict(asset_id='SZ000858', label='五粮液', market='CN', benchmark_id='CN_CSI300', fallback_index_id='CSI_000932', aliases=('五粮液', '000858', 'SZ000858')),
    dict(asset_id='SZ300750', label='宁德时代', market='CN', benchmark_id='CN_CSI300', fallback_index_id='CSI_000930', aliases=('宁德时代', '宁王', '300750', 'SZ300750')),
    dict(asset_id='SZ002594', label='比亚迪', market='CN', benchmark_id='CN_CSI300', fallback_index_id='CSI_000931', aliases=('比亚迪', '002594', 'SZ002594')),
    dict(asset_id='SH601318', label='中国平安', market='CN', benchmark_id='CN_CSI300', fallback_index_id='CSI_000934', aliases=('中国平安', '601318', 'SH601318')),
    dict(asset_id='SH600036', label='招商银行', market='CN', benchmark_id='CN_CSI300', fallback_index_id='CSI_000934', aliases=('招商银行', '招行', '600036', 'SH600036')),
    dict(asset_id='SH600900', label='长江电力', market='CN', benchmark_id='CN_CSI300', fallback_index_id='CSI_000937', aliases=('长江电力', '长电', '600900', 'SH600900')),
    dict(asset_id='SH601088', label='中国神华', market='CN', benchmark_id='CN_CSI300', fallback_index_id='CSI_000928', aliases=('中国神华', '神华', '601088', 'SH601088')),
    dict(asset_id='SH601899', label='紫金矿业', market='CN', benchmark_id='CN_CSI300', fallback_index_id='CSI_000929', aliases=('紫金矿业', '601899', 'SH601899')),
    dict(asset_id='SH600276', label='恒瑞医药', market='CN', benchmark_id='CN_CSI300', fallback_index_id='CSI_000933', aliases=('恒瑞医药', '600276', 'SH600276')),
    dict(asset_id='SZ000333', label='美的集团', market='CN', benchmark_id='CN_CSI300', fallback_index_id='CSI_000931', aliases=('美的集团', '000333', 'SZ000333')),
    dict(asset_id='SH688981', label='中芯国际', market='CN', benchmark_id='CN_CSI300', fallback_index_id='CSI_000935', aliases=('中芯国际', '688981', 'SH688981')),
    dict(asset_id='SZ300308', label='中际旭创', market='CN', benchmark_id='CN_CSI300', fallback_index_id='CSI_000936', aliases=('中际旭创', '300308', 'SZ300308')),
    dict(asset_id='HK00700', label='腾讯控股', market='HK', benchmark_id='CN_CSI300', fallback_index_id='CSI_000936', aliases=('腾讯控股', '腾讯', '00700', 'HK00700')),
    dict(asset_id='HK09988', label='阿里巴巴', market='HK', benchmark_id='CN_CSI300', fallback_index_id='CSI_000931', aliases=('阿里巴巴', '阿里', '09988', 'BABA', 'HK09988')),
    dict(asset_id='HK03690', label='美团', market='HK', benchmark_id='CN_CSI300', fallback_index_id='CSI_000931', aliases=('美团', '03690', 'HK03690')),
    dict(asset_id='HK01810', label='小米集团', market='HK', benchmark_id='CN_CSI300', fallback_index_id='CSI_000935', aliases=('小米集团', '01810', 'HK01810')),
    dict(asset_id='HK00883', label='中国海洋石油', market='HK', benchmark_id='CN_CSI300', fallback_index_id='CSI_000928', aliases=('中国海洋石油', '中海油', '00883', 'HK00883')),
    dict(asset_id='US_NVDA', label='英伟达', market='US', benchmark_id='US_SP500', fallback_index_id='US_NDX', aliases=('英伟达', 'NVDA', 'NVIDIA')),
    dict(asset_id='US_AAPL', label='苹果', market='US', benchmark_id='US_SP500', fallback_index_id='US_NDX', aliases=('苹果公司', 'AAPL')),
    dict(asset_id='US_MSFT', label='微软', market='US', benchmark_id='US_SP500', fallback_index_id='US_NDX', aliases=('微软', 'MSFT')),
    dict(asset_id='US_TSLA', label='特斯拉', market='US', benchmark_id='US_SP500', fallback_index_id='US_NDX', aliases=('特斯拉', 'TSLA')),
    dict(asset_id='US_META', label='Meta', market='US', benchmark_id='US_SP500', fallback_index_id='US_NDX', aliases=('META', 'Meta')),
    dict(asset_id='US_GOOGL', label='谷歌', market='US', benchmark_id='US_SP500', fallback_index_id='US_NDX', aliases=('谷歌', 'GOOGL', 'GOOG', 'Alphabet')),
    dict(asset_id='US_PDD', label='拼多多', market='US', benchmark_id='US_SP500', fallback_index_id='US_NDX', aliases=('拼多多', 'PDD')),
)

ASSET_BY_ID = {item['asset_id']: item for item in INDEX_CATALOG + EQUITY_CATALOG}

EXPLICIT_TICKER_RE = re.compile(
    r'\$(?P<xq_name>[^$\(\)]{1,20})\((?P<xq_code>(?:SH|SZ)\d{6}|0\d{4}|[A-Z]{2,5})\)\$'
    r'|(?<![A-Za-z0-9])(?P<cn_code>(?:SH|SZ)\d{6})(?![A-Za-z0-9])'
)

BULLISH_CUES = (
    '低估', '明显低估', '估值便宜', '估值底部', '历史低位', '配置价值', '投资价值',
    '买入', '建仓', '加仓', '重仓', '看多', '看好', '底部区域', '赔率极佳', '安全边际高',
    '景气拐点', '周期底部', '向上弹性', '戴维斯双击', '极具性价比', '逢低布局',
    'undervalued', 'bullish', 'attractive valuation', 'buying opportunity', 'accumulating',
)
BEARISH_CUES = (
    '高估', '明显高估', '泡沫', '透支', '见顶', '清仓', '减仓', '卖出', '看空', '回避',
    '风险很大', '风险积聚', '估值偏贵', '估值过高', '警惕回调', '周期见顶', '基本面恶化',
    '盈利下滑', '景气下行', '杀估值', '谨防泡沫',
    'overvalued', 'bearish', 'bubble', 'expensive valuation', 'downside risk', 'multiple compression',
)
HINDSIGHT_CUES = (
    '正如我之前', '正如我去年', '早就说过', '早说过', '当时就提醒', '马后炮',
    '复盘来看', '回过头看', '事实证明我', '印证了此前', '之前我就预测',
    'as i predicted', 'told you so', 'in hindsight',
)
HEDGING_CUES = (
    '或涨或跌', '既可能涨也可能跌', '不排除上涨也不排除下跌', '长期看好但短期注意回调',
    '长期看好但短期不排除', '短期承压长期向好', '涨跌难料', '不好判断', '无法预测',
    'could go either way',
)

CLAIM_EXTRACTION_TASK = '''当前阶段：claims（客观抽取与防作弊核验）。请忽略上方 profile 阶段的 schema，严格按以下 schema 输出 JSON：
{"verifiable_claims":[{"post_id":"输入post_id","span_id":"输入evidence_spans中的ID","asset_mention":"原文具体股票/ETF/行业/指数","normalized_target":"标准代码或行业名，空谈无具体资产填UNMAPPED","stance":"bullish|bearish|neutral_or_hedged","claim_timing":"ex_ante|hindsight_only","thesis_summary":"不超过80字核心依据"}]}
严苛规则：
1. 仅从上方作者原文提取对具体资产/行业/指数的观点，span_id必须来自输入evidence_spans。
2. 事后复盘/吹嘘过去预测（如“早说过会涨”“正如去年预测”）必须标claim_timing="hindsight_only"。
3. 两头堵（“长期看好但短期注意回调”“涨跌皆有可能”）必须标stance="neutral_or_hedged"。
4. 宏大叙事不落具体资产的标normalized_target="UNMAPPED"。
5. 最多输出16条，只输出JSON。'''


def resolve_asset(mention):
    """Map raw asset mention or ticker to a standardized asset entry, or None if unmapped."""
    text = str(mention or '').strip()
    if not text or text.upper() == 'UNMAPPED':
        return None
    if text in ASSET_BY_ID:
        return ASSET_BY_ID[text]

    m = EXPLICIT_TICKER_RE.search(text)
    if m:
        code = (m.group('xq_code') or m.group('cn_code') or '').upper()
        if code in ASSET_BY_ID:
            return ASSET_BY_ID[code]
        if re.fullmatch(r'(?:SH|SZ)\d{6}', code):
            return dict(
                asset_id=code,
                label=m.group('xq_name') or code,
                market='CN',
                benchmark_id='CN_CSI300',
                fallback_index_id='CN_CSI300',
                aliases=(code,),
            )
        if re.fullmatch(r'0\d{4}', code):
            hk_id = 'HK' + code
            if hk_id in ASSET_BY_ID:
                return ASSET_BY_ID[hk_id]
            return dict(
                asset_id=hk_id,
                label=m.group('xq_name') or hk_id,
                market='HK',
                benchmark_id='CN_CSI300',
                fallback_index_id='CN_CSI300',
                aliases=(hk_id,),
            )

    upper = text.upper()
    for item in EQUITY_CATALOG + INDEX_CATALOG:
        for alias in item['aliases']:
            if alias.isascii():
                if re.search(r'(?<![A-Za-z0-9])' + re.escape(alias.upper()) + r'(?![A-Za-z0-9])', upper):
                    return item
            elif alias in text:
                return item
    return None


def find_assets_in_text(text):
    """Return distinct standardized assets explicitly mentioned in a sentence."""
    found = {}
    body = str(text or '')
    for m in EXPLICIT_TICKER_RE.finditer(body):
        asset = resolve_asset(m.group(0))
        if asset:
            found[asset['asset_id']] = asset
    upper = body.upper()
    for item in EQUITY_CATALOG + INDEX_CATALOG:
        if item['asset_id'] in found:
            continue
        for alias in item['aliases']:
            if alias.isascii():
                if re.search(r'(?<![A-Za-z0-9])' + re.escape(alias.upper()) + r'(?![A-Za-z0-9])', upper):
                    found[item['asset_id']] = item
                    break
            elif alias in body:
                found[item['asset_id']] = item
                break
    return list(found.values())


class PriceResolver:
    """Read-only price loader: local index_valuation.sqlite -> discovery price_cache -> bounded public kline -> sector proxy."""

    def __init__(self, index_db_path, discovery_store=None, allow_network=False, max_network_fetches=8):
        self.index_db_path = Path(index_db_path) if index_db_path else None
        self.store = discovery_store
        self.allow_network = allow_network
        self.max_network_fetches = max_network_fetches
        self._network_fetches = 0
        self._series_cache = {}
        self.adjustments = {}
        self.stale = set()
        self.proxies = {}

    def _load_local_index(self, index_id):
        if not self.index_db_path or not self.index_db_path.exists():
            return []
        try:
            conn = sqlite3.connect(f'file:{self.index_db_path}?mode=ro', uri=True, timeout=5)
            try:
                columns = {r[1] for r in conn.execute('PRAGMA table_info(daily_metric_revision)')}
                kind = 'return_series_kind' if 'return_series_kind' in columns else 'NULL'
                rows = conn.execute(
                    f'''SELECT trade_date, total_return_close, close, {kind}
                       FROM daily_metric_revision d
                       WHERE index_id = ?
                         AND revision_no = (
                             SELECT MAX(revision_no) FROM daily_metric_revision d2
                             WHERE d2.index_id = d.index_id AND d2.trade_date = d.trade_date
                         )
                       ORDER BY trade_date''',
                    (index_id,),
                ).fetchall()
            finally:
                conn.close()
            col = 1 if any(r[1] for r in rows) else 2
            self.adjustments[index_id] = '总收益' if col == 1 else '价格指数'
            if any('proxy' in str(r[3]) for r in rows):
                self.proxies[index_id] = {'US_DJI': 'DIA', 'US_NDX': 'QQQ', 'US_SP500': 'SPY',
                                          'CN_CHINEXT': '159915'}.get(index_id, '代理标的未记录')
                self.adjustments[index_id] = 'ETF复权代理'
            return [(str(r[0])[:10], float(r[col])) for r in rows if r[col] and float(r[col]) > 0]
        except sqlite3.Error:
            return []

    def _fetch_public_kline(self, asset_id):
        if not self.allow_network or self._network_fetches >= self.max_network_fetches:
            return []
        code = None
        if re.fullmatch(r'(?:SH|SZ)\d{6}', asset_id):
            code = asset_id.lower()
        elif re.fullmatch(r'HK\d{5}', asset_id):
            code = 'hk' + asset_id[2:]
        elif asset_id.startswith('US_') and len(asset_id) > 3:
            code = 'us' + asset_id[3:] + '.OQ'
        if not code:
            return []
        self._network_fetches += 1
        url = 'https://web.ifzq.gtimg.cn/appstock/app/fqkline/get?' + urllib.parse.urlencode(
            dict(param=f'{code},day,,,380,qfq')
        )
        req = urllib.request.Request(url, headers={'User-Agent': 'Mozilla/5.0'})
        try:
            with urllib.request.urlopen(req, timeout=5) as resp:
                raw = json.loads(resp.read(1_000_000).decode('utf-8', errors='replace'))
            node = (raw.get('data') or {}).get(code) or {}
            bars = node.get('qfqday') or []
            out = []
            for bar in bars:
                if isinstance(bar, list) and len(bar) >= 3:
                    dt = str(bar[0])[:10]
                    px = float(bar[2])
                    if re.fullmatch(r'\d{4}-\d{2}-\d{2}', dt) and px > 0:
                        out.append((dt, px))
            if out and self.store:
                self.store.save_price_series(asset_id, out, source='tencent_qfq')
            return out
        except Exception:
            return []

    @staticmethod
    def _fresh(rows):
        try:
            age = datetime.now(timezone.utc).date() - datetime.fromisoformat(rows[-1][0]).date()
            return 0 <= age.days <= CACHE_MAX_DAYS
        except (ValueError, TypeError):
            return False

    def get_series(self, asset_id):
        """Return (dates_list, prices_list, price_source) for asset_id."""
        if asset_id in self._series_cache:
            return self._series_cache[asset_id]

        # Level 1: local index_valuation.sqlite
        rows = self._load_local_index(asset_id)
        if rows:
            res = ([r[0] for r in rows], [r[1] for r in rows], 'local_index:' + asset_id)
            self._series_cache[asset_id] = res
            return res

        # Level 2: discovery.sqlite price_cache + bounded network kline
        if self.store:
            rows = self.store.get_price_series(asset_id)
            if rows and not self._fresh(rows):
                self.stale.add(asset_id)
            elif rows:
                self.adjustments[asset_id] = self.store.price_adjustment(asset_id)
                res = ([r[0] for r in rows], [r[1] for r in rows], 'price_cache:' + asset_id)
                self._series_cache[asset_id] = res
                return res
        rows = self._fetch_public_kline(asset_id)
        if rows and self._fresh(rows):
            self.adjustments[asset_id] = '前复权'
            self.stale.discard(asset_id)
            res = ([r[0] for r in rows], [r[1] for r in rows], 'public_kline:' + asset_id)
            self._series_cache[asset_id] = res
            return res

        # Level 3: fallback sector/broad index proxy
        asset = ASSET_BY_ID.get(asset_id) or {}
        fb = asset.get('fallback_index_id')
        if fb and fb != asset_id:
            fb_rows = self._load_local_index(fb)
            if fb_rows:
                res = ([r[0] for r in fb_rows], [r[1] for r in fb_rows], 'sector_proxy:' + fb)
                self._series_cache[asset_id] = res
                return res

        res = ([], [], 'unavailable')
        self._series_cache[asset_id] = res
        return res


def _default_index_db(service):
    service = Path(service)
    candidates = (
        service / 'index_valuation_runtime/data/index_valuation/index_valuation.sqlite',
        service / 'data/index_valuation/index_valuation.sqlite',
    )
    for path in candidates:
        if path.exists():
            return path
    return candidates[0]


def _select_candidate_posts(posts, limit=24, max_age_days=540):
    today = datetime.now(timezone.utc)
    selected = []
    seen = set()
    for p in sorted(posts, key=lambda x: x.get('created_at') or '', reverse=True):
        min_len = 60 if str(p.get('author_key', '')).startswith('x:') else 100
        if p.get('is_repost') or p.get('truncated') or len(p.get('text', '')) < min_len or not p.get('created_at'):
            continue
        try:
            dt = datetime.fromisoformat(p['created_at'].replace('Z', '+00:00'))
            dt = dt.replace(tzinfo=dt.tzinfo or timezone.utc)
        except ValueError:
            continue
        age_days = (today - dt).total_seconds() / 86400.0
        if not 0 <= age_days <= max_age_days:
            continue
        key = re.sub(r'\W+', '', p['text'])[:200]
        if key in seen:
            continue
        seen.add(key)
        selected.append(p)
        if len(selected) >= limit:
            break
    return selected


def extract_claims_rule_based(author, posts):
    """Deterministic sentence-level ex-ante claim extractor (0-token fallback & offline mode)."""
    valid_claims = []
    stats = dict(discarded_hindsight=0, discarded_hedged=0, unmapped_count=0, total_detected=0, mode='rule_based')
    for p in posts:
        spans = evidence_spans(p['text'][:2000])
        post_assets_seen = {}
        for sp in spans:
            quote = sp['quote']
            q_low = quote.lower()
            is_hindsight = any((w in q_low if w.isascii() else w in quote) for w in HINDSIGHT_CUES)
            is_hedged = any((w in q_low if w.isascii() else w in quote) for w in HEDGING_CUES)
            has_bull = any((w in q_low if w.isascii() else w in quote) for w in BULLISH_CUES)
            has_bear = any((w in q_low if w.isascii() else w in quote) for w in BEARISH_CUES)
            if not has_bull and not has_bear:
                continue
            stats['total_detected'] += 1
            if is_hindsight:
                stats['discarded_hindsight'] += 1
                continue
            if is_hedged or (has_bull and has_bear):
                stats['discarded_hedged'] += 1
                continue
            stance = 'bullish' if has_bull else 'bearish'
            assets = find_assets_in_text(quote)
            if not assets:
                # Try post-level asset mention only if post has a single unambiguous primary asset
                post_level = find_assets_in_text(p['text'][:600])
                if len(post_level) == 1:
                    assets = post_level
                else:
                    stats['unmapped_count'] += 1
                    continue
            for asset in assets[:2]:
                aid = asset['asset_id']
                if aid in post_assets_seen and post_assets_seen[aid] != stance:
                    # Conflicting bullish + bearish in same post on same asset -> hedged
                    stats['discarded_hedged'] += 1
                    valid_claims = [c for c in valid_claims if not (c['post_id'] == p['post_id'] and c['asset_id'] == aid)]
                    continue
                if aid in post_assets_seen:
                    continue
                post_assets_seen[aid] = stance
                claim_id = digest([author['key'], p['post_id'], aid, stance])[:24]
                valid_claims.append(
                    dict(
                        claim_id=claim_id,
                        author_key=author['key'],
                        post_id=p['post_id'],
                        published_at=p['created_at'],
                        url=p.get('url', ''),
                        asset_id=aid,
                        asset_label=asset['label'],
                        market=asset['market'],
                        benchmark_id=asset['benchmark_id'],
                        stance=stance,
                        quote=quote,
                        thesis_summary=quote[:80],
                        origin_mode='historical_backtest',
                    )
                )
    return valid_claims, stats


def extract_claims(author, posts, evaluator=None, store=None):
    """Extract ex-ante verifiable claims using DeepSeek (if budgeted) with deterministic fallback."""
    selected = _select_candidate_posts(posts, limit=24, max_age_days=540)
    if not selected:
        return [], dict(discarded_hindsight=0, discarded_hedged=0, unmapped_count=0, total_detected=0, mode='none')

    if evaluator is not None and store is not None:
        cfg = getattr(evaluator, 'config', {}) or {}
        if cfg.get('enabled', True) and evaluator.calls < evaluator.max_calls and time.monotonic() < evaluator.deadline:
            # Reuse the exact sample_posts + shared prefix from Evaluator.run('profile')
            # so DeepSeek KV prefix cache hits ~90%+ across profile -> claims for the same author.
            llm_selected = sample_posts(posts) or selected
            prepared = [dict(p, evidence_spans=evidence_spans(p['text'][:1200])) for p in llm_selected]
            messages = build_author_shared_prefix(author, prepared) + [
                dict(role='user', content=CLAIM_EXTRACTION_TASK),
            ]
            cache_key = digest(dict(kind='claims_v2_shared_prefix', version=VERIFIER_VERSION, model=cfg.get('model'), messages=messages))
            cached = store.get('assessment', cache_key)
            if cached and cached.get('status') == 'validated':
                return cached['claims'], cached['stats']
            estimate = sum(len(m['content'].encode('utf-8')) for m in messages) + 2200
            if evaluator.reserved + estimate <= evaluator.max_tokens:
                caller = evaluator.caller
                if caller is None:
                    from weibo_archive import call_deepseek_json, deepseek_configured
                    if deepseek_configured(cfg):
                        caller = call_deepseek_json
                if caller is not None:
                    evaluator.calls += 1
                    evaluator.reserved += estimate
                    call_cfg = dict(cfg, timeout=min(40, max(1, evaluator.deadline - time.monotonic())))
                    try:
                        raw = caller(
                            call_cfg,
                            messages,
                            max_tokens=2200,
                            purpose='author_discovery_claims',
                        )
                        by_id = {p['post_id']: p for p in llm_selected}
                        span_lookup = {
                            p['post_id']: {s['span_id']: s['quote'] for s in evidence_spans(p['text'][:1200])}
                            for p in llm_selected
                        }
                        rows = raw.get('verifiable_claims') if isinstance(raw, dict) else None
                        if isinstance(rows, list):
                            valid_claims = []
                            stats = dict(discarded_hindsight=0, discarded_hedged=0, unmapped_count=0, total_detected=0, mode='deepseek')
                            seen_pair = set()
                            for item in rows[:16]:
                                if not isinstance(item, dict):
                                    continue
                                pid = str(item.get('post_id') or '')
                                sid = str(item.get('span_id') or '')
                                p = by_id.get(pid)
                                quote = (span_lookup.get(pid) or {}).get(sid)
                                if not p or not quote:
                                    continue
                                stats['total_detected'] += 1
                                timing = item.get('claim_timing')
                                stance = item.get('stance')
                                if timing != 'ex_ante' or any(w in quote for w in HINDSIGHT_CUES):
                                    stats['discarded_hindsight'] += 1
                                    continue
                                if stance == 'hedged' or any(w in quote for w in HEDGING_CUES):
                                    stats['discarded_hedged'] += 1
                                    continue
                                if stance not in ('bullish', 'bearish'):
                                    continue
                                asset = resolve_asset(item.get('normalized_target')) or resolve_asset(item.get('asset_mention'))
                                if not asset:
                                    stats['unmapped_count'] += 1
                                    continue
                                pair = (pid, asset['asset_id'])
                                if pair in seen_pair:
                                    continue
                                seen_pair.add(pair)
                                claim_id = digest([author['key'], pid, asset['asset_id'], stance])[:24]
                                valid_claims.append(
                                    dict(
                                        claim_id=claim_id,
                                        author_key=author['key'],
                                        post_id=pid,
                                        published_at=p['created_at'],
                                        url=p.get('url', ''),
                                        asset_id=asset['asset_id'],
                                        asset_label=asset['label'],
                                        market=asset['market'],
                                        benchmark_id=asset['benchmark_id'],
                                        stance=stance,
                                        quote=quote,
                                        thesis_summary=str(item.get('thesis_summary') or quote)[:80],
                                        origin_mode='historical_backtest',
                                    )
                                )
                            store.put('assessment', cache_key, dict(status='validated', claims=valid_claims, stats=stats))
                            return valid_claims, stats
                    except Exception:
                        pass

    return extract_claims_rule_based(author, selected)


def _market(asset):
    return ASSET_BY_ID.get(asset, {}).get('market') or ('US' if asset.startswith('US_') else
                                                       'HK' if asset.startswith('HK') else 'CN')


def _kind(asset):
    if asset.startswith('CSI_'):
        return 'industry'
    return 'broad' if any(i['asset_id'] == asset for i in INDEX_CATALOG) else 'equity'


def _observation_day(claim):
    fields = ['published_at']
    if claim.get('origin_mode') == 'live_pit_shadow':
        fields.append('frozen_at')
        if claim.get('discovered_at'):
            fields.append('discovered_at')
    zone = {'US': 'America/New_York', 'CN': 'Asia/Shanghai', 'HK': 'Asia/Hong_Kong'}[_market(claim['asset_id'])]
    times = []
    for field in fields:
        instant = datetime.fromisoformat(claim[field].replace('Z', '+00:00'))
        times.append(instant.replace(tzinfo=instant.tzinfo or timezone.utc))
    return max(times).astimezone(ZoneInfo(zone)).date().isoformat()


def cluster_episodes(claims, price_resolver, cluster_trading_days=CLUSTER_TRADING_DAYS):
    grouped = {}
    for c in claims:
        mode = c.get('origin_mode', 'historical_backtest')
        try:
            day = _observation_day(c)
        except (KeyError, ValueError, TypeError, AttributeError):
            continue
        key = (c['author_key'], mode, c['asset_id'], c['stance'])
        grouped.setdefault(key, []).append((day, c['claim_id'], c))
    episodes = []
    for key, items in grouped.items():
        dates, prices, source = price_resolver.get_series(key[2])
        current = None
        for day, _, c in sorted(items):
            idx = bisect_right(dates, day)
            anchor = dates[idx] if idx < len(dates) else None
            if anchor and current and idx - current['anchor_idx'] <= cluster_trading_days:
                current['supporting_posts'] += 1
                current['supporting_post_ids'].append(c['post_id'])
                continue
            current = dict(c, episode_id=digest([key, anchor, c['claim_id']])[:20],
                           asset_label=c.get('asset_label') or key[2], origin_mode=key[1],
                           benchmark_id=c.get('benchmark_id') or 'CN_CSI300',
                           observation_day=day, anchor_idx=idx, anchor_trade_date=anchor,
                           anchor_price=prices[idx] if anchor else None, price_source=source,
                           supporting_posts=1, supporting_post_ids=[c['post_id']])
            episodes.append(current)
    return sorted(episodes, key=lambda e: e['anchor_trade_date'] or e['observation_day'])


def settle_episode(episode, price_resolver, horizons=HORIZONS):
    """Settle one independent episode over H-trading-day horizons with right-censoring and MAE."""
    dates, prices, price_source = price_resolver.get_series(episode['asset_id'])
    asset = episode['asset_id']
    proxy = price_source.startswith('sector_proxy:')
    actual = price_source.split(':')[-1] if proxy else asset
    stale = asset in getattr(price_resolver, 'stale', ())
    anchor_date = episode.get('anchor_trade_date')
    adjustment = getattr(price_resolver, 'adjustments', {}).get(actual, '未知')
    info = dict(verifier_version=VERIFIER_VERSION, price_source=price_source, asset_id=asset,
                actual_asset_id=actual if dates else None, asset_kind=_kind(asset),
                currency={'CN': 'CNY', 'US': 'USD', 'HK': 'HKD'}[_market(actual)],
                adjustment=adjustment, cache_stale=stale, reference_only=proxy or not dates or
                (price_source.startswith('price_cache:') and adjustment == '未知'),
                proxy_reason=('原标的缓存过期' if stale else '原标的行情不可用') if proxy else None,
                anchor_trade_date=anchor_date, observation_day=episode.get('observation_day'),
                discovered_at=episode.get('discovered_at'), frozen_at=episode.get('frozen_at'),
                published_at=episode.get('published_at'), benchmark_id=episode['benchmark_id'])
    proxies = getattr(price_resolver, 'proxies', {})
    if actual in proxies:
        info.update(reference_only=True, actual_asset_id=proxies[actual],
                    proxy_reason='本地指数使用ETF复权代理' + ('，原标的行情不可用' if proxy else ''))
    if not dates:
        return dict(info, horizons={})
    if not anchor_date:
        return dict(info, horizons={str(h): dict(status='maturing', elapsed_days=0, horizon_days=h,
                                                 mtm_dir_ret=None) for h in horizons})
    anchor_idx = bisect_right(dates, anchor_date) - 1
    if anchor_idx < 0 or dates[anchor_idx] != anchor_date:
        return dict(info, horizons={}, reference_only=True)

    p0 = prices[anchor_idx]
    sign = 1.0 if episode['stance'] == 'bullish' else -1.0

    b_dates, b_prices, bench_source = price_resolver.get_series(episode['benchmark_id'])
    info['benchmark_source'] = bench_source
    info['benchmark_proxy'] = proxies.get(episode['benchmark_id'])
    info['benchmark_adjustment'] = getattr(price_resolver, 'adjustments', {}).get(episode['benchmark_id'], '未知')
    b_map = dict(zip(b_dates, b_prices))
    b0 = b_map.get(dates[anchor_idx])

    settled = {}
    for h in horizons:
        target_idx = anchor_idx + h
        if target_idx >= len(dates):
            elapsed = (len(dates) - 1) - anchor_idx
            cur_ret = (prices[-1] / p0) - 1.0 if p0 > 0 else 0.0
            settled[str(h)] = dict(
                status='maturing',
                elapsed_days=elapsed,
                horizon_days=h,
                mtm_dir_ret=round(sign * cur_ret, 4),
            )
            continue
        ph = prices[target_idx]
        raw_ret = (ph / p0) - 1.0
        dir_ret = sign * raw_ret

        bh = b_map.get(dates[target_idx])
        usable = (not info['reference_only'] and b0 and bh and b0 > 0 and bh > 0
                  and not info['benchmark_proxy'] and not bench_source.startswith('sector_proxy:')
                  and not (bench_source.startswith('price_cache:') and info['benchmark_adjustment'] == '未知')
                  and _market(asset) == _market(episode['benchmark_id']))
        bench_ret = bh / b0 - 1.0 if usable else None
        relative = raw_ret - bench_ret if usable else None
        excess_ret = sign * relative if usable else None

        path_rets = [sign * ((px / p0) - 1.0) for px in prices[anchor_idx:target_idx + 1]]
        mae = min(path_rets) if path_rets else 0.0

        is_hit = bool(
            ((dir_ret > 0.0 and excess_ret >= -0.01) or excess_ret >= 0.02)
            and mae > -0.22
        ) if usable else None
        settled[str(h)] = dict(
            status='matured',
            horizon_days=h,
            end_trade_date=dates[target_idx],
            raw_ret=round(raw_ret, 4),
            bench_ret=round(bench_ret, 4) if usable else None,
            comparable=bool(usable), relative_ret=round(relative, 4) if usable else None,
            avoidance_ret=round(-raw_ret, 4) if sign < 0 else None,
            dir_ret=round(dir_ret, 4),
            excess_ret=round(excess_ret, 4) if usable else None,
            mae=round(mae, 4),
            is_hit=is_hit,
        )
    return dict(info, horizons=settled)


def _summarize_horizon(episodes, h_key):
    matured = [e for e in episodes if (e.get('settlement', {}).get('horizons', {}).get(h_key) or {}).get('status') == 'matured']
    maturing = [e for e in episodes if (e.get('settlement', {}).get('horizons', {}).get(h_key) or {}).get('status') == 'maturing']
    comparable = [e for e in matured if e['settlement']['horizons'][h_key].get('comparable')]
    rows, starts = [], []
    for ep in sorted(comparable, key=lambda e: (e['settlement']['horizons'][h_key]['end_trade_date'], e['episode_id'])):
        if rows and ep['anchor_trade_date'] < rows[-1]['end_trade_date']:
            continue
        rows.append(ep['settlement']['horizons'][h_key])
        starts.append(ep['anchor_trade_date'])
    n = len(rows)
    result = dict(matured_count=len(matured), comparable_count=len(comparable), independent_count=n,
                  maturing_count=len(maturing), hit_rate=None, hit_interval_95=None,
                  median_dir_ret=None, median_excess_ret=None, median_relative_ret=None,
                  median_avoidance_ret=None, median_mae=None, worst_mae=None, span_days=0)
    if not n:
        return result
    rate = sum(bool(r['is_hit']) for r in rows) / n
    z = 1.96
    center = rate + z*z / (2*n)
    width = z * ((rate*(1-rate) + z*z / (4*n)) / n)**0.5
    result.update(hit_rate=round(rate, 4) if n >= 3 else None, raw_hit_rate=round(rate, 4),
                  hit_interval_95=[round((center + sign*width)/(1+z*z/n), 4) for sign in (-1, 1)],
                  span_days=(datetime.fromisoformat(starts[-1]) - datetime.fromisoformat(starts[0])).days,
                  worst_mae=round(min(r['mae'] for r in rows), 4))
    for field in ('dir_ret', 'relative_ret', 'excess_ret', 'avoidance_ret', 'mae'):
        values = [r[field] for r in rows if r.get(field) is not None]
        if values:
            result['median_' + field] = round(median(values), 4)
    return result


def grade_verification(episodes, extraction_stats, sample_post_count):
    """Classify author's objective forward market guidance grade."""
    h60 = _summarize_horizon(episodes, '60')
    h20 = _summarize_horizon(episodes, '20')
    h120 = _summarize_horizon(episodes, '120')

    total_detected = int(extraction_stats.get('total_detected') or 0)
    hedged_only = int(extraction_stats.get('discarded_hedged') or 0)
    unmapped_or_hedged_ratio = round(hedged_only / total_detected, 4) if total_detected > 0 else 0.0

    primary_h = '60'
    primary = h60
    if ((h60['independent_count'] < 5 and h20['independent_count'] >= 6)
            or (h60['independent_count'] < 4 and h20['independent_count'] >= 4)):
        primary_h = '20'
        primary = h20

    span_days = primary['span_days']
    n_matured = primary['independent_count']
    hit_rate = primary.get('raw_hit_rate')
    med_exc = primary.get('median_excess_ret')
    med_dir = primary.get('median_dir_ret')
    med_mae = primary.get('median_mae')

    if (
        n_matured >= 4
        and hit_rate is not None
        and hit_rate < 0.40
        and med_exc is not None
        and med_exc < -0.02
    ):
        grade = 'verified_weak_or_contrarian'
        reason = '事后行情检验偏弱/反指（%s日已结算%d次独立观点，命中率%.0f%%，中位方向超额%+.1f%%）' % (
            primary_h, n_matured, hit_rate * 100, med_exc * 100
        )
    elif sample_post_count >= 10 and total_detected >= 6 and unmapped_or_hedged_ratio >= 0.80 and len(episodes) == 0:
        grade = 'verified_weak_or_contrarian'
        reason = '长期空谈或两头堵（抽样观点中%.0f%%无具体资产锚定或为两头堵）' % (unmapped_or_hedged_ratio * 100)
    elif (
        ((h60['independent_count'] >= 5) or (h60['independent_count'] >= 3 and h20['independent_count'] >= 6))
        and span_days >= 90
        and hit_rate is not None
        and hit_rate >= 0.55
        and ((med_exc is not None and med_exc >= 0.015) or (med_dir is not None and med_dir >= 0.04))
        and (med_mae is None or med_mae > -0.15)
    ):
        grade = 'verified_effective'
        reason = '实证指引有效（%s日已结算%d次独立观点，命中率%.0f%%，中位方向超额%+.1f%%，中位MAE %.1f%%）' % (
            primary_h, n_matured, hit_rate * 100, (med_exc or 0.0) * 100, (med_mae or 0.0) * 100
        )
    elif n_matured >= 5:
        grade = 'verified_mixed'
        reason = '历史观点胜率或回撤表现一般（%s日已结算%d次，命中率%.0f%%，中位方向超额%+.1f%%，中位MAE %.1f%%）' % (
            primary_h, n_matured, (hit_rate or 0.0) * 100, (med_exc or 0.0) * 100, (med_mae or 0.0) * 100
        )
    else:
        grade = 'pending_proof'
        reason = '独立可比阶段不足（20日%d次、60日%d次），暂作方法论观察' % (
            h20['independent_count'], h60['independent_count'])

    pit_episodes = [e for e in episodes if e.get('origin_mode') == 'live_pit_shadow']
    summary = dict(
        verifier_version=VERIFIER_VERSION,
        guidance_grade=grade,
        grade_reason=reason,
        primary_horizon_days=int(primary_h),
        independent_episodes_total=len(episodes),
        pit_shadow_episodes=len(pit_episodes),
        span_days=span_days,
        horizons={'20': h20, '60': h60, '120': h120},
        unmapped_or_hedged_ratio=unmapped_or_hedged_ratio,
        extraction_stats=extraction_stats,
        limitations=[
            '历史帖回测受限于当前可见文章，无法完全排除早年删帖导致的幸存者偏差',
            '实时影子账本（live_pit_shadow）按冻结后下一个交易日验证，首次发现前的删帖仍不可见',
            '历史指引有效仅代表样本期内相对表现，不构成未来收益保证',
        ],
    )
    return grade, reason, summary


def verify_author_claims(store, service, author, posts, evaluator=None, allow_network=False, index_db_path=None):
    """Run Phase C historical verification + Phase D live PIT shadow freezing for an author."""
    db_path = index_db_path or _default_index_db(service)
    resolver = PriceResolver(db_path, discovery_store=store, allow_network=allow_network)

    extracted, stats = extract_claims(author, posts, evaluator=evaluator, store=store)

    # Freeze recent (<= 7 days) ex-ante claims into immutable live_pit_shadow ledger.
    now_dt = datetime.now(timezone.utc)
    discoveries = {p['post_id']: p.get('discovered_at') for p in store.posts(author['key'])}
    for c in extracted:
        c['verifier_version'] = VERIFIER_VERSION
        c['discovered_at'] = discoveries.get(c['post_id'], now_dt.isoformat())
        try:
            pub_dt = datetime.fromisoformat(c['published_at'].replace('Z', '+00:00'))
            pub_dt = pub_dt.replace(tzinfo=pub_dt.tzinfo or timezone.utc)
        except (ValueError, KeyError, TypeError):
            continue
        if 0 <= (now_dt - pub_dt).total_seconds() <= 7 * 86400:
            pit_claim = dict(c, origin_mode='live_pit_shadow', frozen_at=now_dt.isoformat())
            store.freeze_claim(pit_claim)

    # Merge immutable live_pit_shadow claims (survives post deletion!) with extracted historical claims.
    ledger_claims = store.claims_by_author(author['key'])
    merged_by_id = {c['claim_id']: c for c in extracted}
    for lc in ledger_claims:
        merged_by_id[lc['claim_id']] = lc
    all_claims = list(merged_by_id.values())

    episodes = cluster_episodes(all_claims, resolver, cluster_trading_days=CLUSTER_TRADING_DAYS)
    for ep in episodes:
        ep['settlement'] = settle_episode(ep, resolver, horizons=HORIZONS)
        if ep.get('origin_mode') == 'live_pit_shadow':
            store.update_claim_settlement(ep['claim_id'], ep['settlement'])

    sample_post_count = len(_select_candidate_posts(posts, limit=24, max_age_days=540))
    groups = {}
    for ep in episodes:
        key = (ep['origin_mode'], _kind(ep['asset_id']))
        groups.setdefault(key, []).append(ep)
    graded = {key: grade_verification(group, stats, sample_post_count)[2] for key, group in groups.items()}
    historical = [key for key in graded if key[0] == 'historical_backtest']
    selected = max(historical, key=lambda key: (
        graded[key]['horizons']['60']['independent_count'],
        graded[key]['horizons']['20']['independent_count'], key[1]), default=None)
    summary = dict(graded[selected]) if selected else grade_verification([], stats, sample_post_count)[2]
    summary['primary_asset_kind'] = selected[1] if selected else None
    summary['groups'] = {mode: {kind: result for (m, kind), result in graded.items() if m == mode}
                         for mode in ('historical_backtest', 'live_pit_shadow')}
    summary['pit_shadow_episodes'] = sum(e['origin_mode'] == 'live_pit_shadow' for e in episodes)
    summary['evidence'] = [dict(e['settlement'], origin_mode=e['origin_mode'], claim_id=e['claim_id'])
                           for e in episodes]
    rep_cases = []
    chosen_h = str(summary['primary_horizon_days'])
    for ep in reversed(groups.get(selected, [])):
        h_data = ep['settlement']['horizons'].get(chosen_h, {})
        if not h_data.get('comparable'):
            continue
        rep_cases.append(
            dict(
                published_at=ep['published_at'][:10],
                anchor_trade_date=ep['anchor_trade_date'],
                asset_id=ep['asset_id'],
                asset_label=ep['asset_label'],
                stance=ep['stance'],
                horizon_days=int(chosen_h),
                dir_ret=h_data['dir_ret'],
                excess_ret=h_data['excess_ret'],
                relative_ret=h_data['relative_ret'],
                avoidance_ret=h_data['avoidance_ret'],
                mae=h_data['mae'],
                is_hit=h_data['is_hit'],
                origin_mode=ep['origin_mode'],
                price_source=ep.get('settlement', {}).get('price_source', ''),
                quote=ep.get('quote', '')[:120],
                url=ep.get('url', ''),
            )
        )
        if len(rep_cases) >= 3:
            break

    summary['representative_cases'] = rep_cases
    summary['verified_at'] = now()
    return summary


def settle_maturing_ledger(store, service, allow_network=False, index_db_path=None):
    """Daily settlement pass for maturing claims in live_pit_shadow ledger."""
    db_path = index_db_path or _default_index_db(service)
    resolver = PriceResolver(db_path, discovery_store=store, allow_network=allow_network)
    claims = store.all_claims(origin_mode='live_pit_shadow')
    updated = 0
    for c in claims:
        old_horizons = ((c.get('settlement') or {}).get('horizons') or {})
        if ((c.get('settlement') or {}).get('verifier_version') == VERIFIER_VERSION and
                all((old_horizons.get(str(h)) or {}).get('comparable') for h in HORIZONS)):
            continue
        episodes = cluster_episodes([c], resolver)
        if not episodes:
            continue
        settlement = settle_episode(episodes[0], resolver)
        if settlement == c.get('settlement'):
            continue
        if store.update_claim_settlement(c['claim_id'], settlement):
            updated += 1
    return updated


def current_verification(author):
    verification = author.get('verification') or {}
    if verification.get('verifier_version') != VERIFIER_VERSION and verification.get('guidance_grade') == 'verified_effective':
        return dict(guidance_grade='pending_proof', grade_reason='旧版评级待按新口径复核')
    return verification


def _pct(value):
    return '不可估' if value is None else '%+.1f%%' % (value * 100)


def verification_note(ver):
    labels = {'industry': '行业', 'broad': '宽基', 'equity': '个股'}
    parts = []
    for mode, prefix in [('historical_backtest', '历史'), ('live_pit_shadow', '前瞻')]:
        groups = ver.get('groups', {}).get(mode, {})
        if not groups and mode == 'historical_backtest' and ver.get('horizons'):
            groups = {'': ver}
        for kind, group in sorted(groups.items(), key=lambda kv: kv[0] != ver.get('primary_asset_kind')):
            h = str(group.get('primary_horizon_days', 60))
            stats = group['horizons'].get(h, {})
            rate = stats.get('hit_rate')
            ci = stats.get('hit_interval_95')
            grade = {'verified_effective': '有效观察', 'verified_mixed': '表现一般',
                     'verified_weak_or_contrarian': '偏弱'}.get(group.get('guidance_grade'), '样本不足')
            parts.append('%s%s%s · %s日成熟%d，可比%s，独立%s，待到期%d，命中率%s%s，方向%s，相对%s，方向超额%s，避险%s' % (
                prefix, labels.get(kind, ''), grade, h, stats.get('matured_count', 0),
                stats.get('comparable_count', '未知'), stats.get('independent_count', '未知'),
                stats.get('maturing_count', 0), '不可估' if rate is None else '%.0f%%' % (rate * 100),
                '（95%%区间 %.0f%%–%.0f%%）' % (ci[0]*100, ci[1]*100) if ci else '',
                _pct(stats.get('median_dir_ret')), _pct(stats.get('median_relative_ret')),
                _pct(stats.get('median_excess_ret')), _pct(stats.get('median_avoidance_ret'))))
    refs = [e for e in ver.get('evidence', []) if e.get('proxy_reason')]
    if refs:
        parts.append('代理仅供参考，不参与评级（%d条）' % len(refs))
    return '。'.join(parts) or '样本积累中'


def case_line(case):
    return 'T+%s日方向%s / 标准相对%s / 看空避险%s' % (
        case['horizon_days'], _pct(case.get('dir_ret')), _pct(case.get('relative_ret')),
        _pct(case.get('avoidance_ret')))
