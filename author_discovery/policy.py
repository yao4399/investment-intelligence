"""Versioned new-author and subject gates; relationships never imply endorsement."""
from __future__ import annotations

import re
import unicodedata
from pathlib import Path
from .sources import load_json

VERSION = 'new-author-subject-filter-v2.3'

PROPERTY_ID = (
    '聊房', '房产', '楼市', '房价', '房产经纪', '置业顾问', '卖房', '买房指导',
    '房地产', '地产投资',
)
PROPERTY_POST = (
    '楼市', '房价', '买房', '卖房', '楼盘', '购房', '学区房', '房产投资', '房地产投资',
)
MYSTIC = (
    '玄学', '命理', '八字', '算命', '风水', '占星', '塔罗', '紫微斗数', '奇门遁甲',
    '星盘', '预测运势', '面相', '测字', '周易', '易经', '六爻', '改运', '起卦',
    '梅花易数', '半仙', '五术',
)

# Expanded deterministic non-investment identity blacklist (name + bio + verified_reason, CN + EN).
NON_INVEST_ID_GROUPS = (
    (
        ('娱乐八卦', '明星八卦', '追星', '饭圈', '影视解说', '影评人', '剧评', '吃瓜博主', '综艺',
         '配音演员', '配音导演', '声优', '演员', '歌手', '唱作人', '音乐人', '戏剧导演', '纪录片',
         '脱口秀', '粉丝团', '球迷俱乐部', '后援会', 'fans之家', '超话社区', '大电影官方', '艺人',
         'fan account', 'stan account', 'parody account', 'onlyfans'),
        '娱乐/演艺/音乐/粉丝团导向账号',
    ),
    (
        ('情感博主', '情感咨询', '恋爱技巧', '婚姻情感', '星座运势', '心理情感', '母婴育儿', '育儿博主', '相亲',
         '两性生活', '情趣话题', 'astrology', 'horoscope', 'tarot'),
        '情感/星座/育儿导向账号',
    ),
    (
        ('原神', '星铁', '崩坏', '王者荣耀', '阴阳师', '碧蓝航线', '蔚蓝档案', '恋与深空', '元梦之星',
         '燕云十六声', '海贼王', '神奇宝贝', '动漫', '动画电影', '字幕组', '画师', '画手', '约稿',
         '同人女', 'pixiv', '弹幕网', 'bilibili', '手游', '游戏玩家', '游戏攻略', '游戏发仔', 'coser',
         '波兰球', '数字艺术家'),
        '二次元/游戏/ACG/画师导向账号',
    ),
    (
        ('数码博主', '手机评测', '装机', '车评人', '汽车评测', '汽车视频', '汽车故事', '美食博主', '探店',
         '旅游博主', '萌宠', '宠物博主', '铲屎官', '穿搭博主', '美妆博主', '淘宝店', '头像壁纸',
         '摸鱼事务所', '广告人', '做菜'),
        '泛生活/数码/汽车/宠物导向账号',
    ),
    (
        ('副主任医师', '主任医师', '普外科', '眼科医生', '医学博士', '协和医学院', '法考', '理论法',
         '法治周末', '地震局', '地铁运营', '大使馆', '领事馆', '天文博物馆', '全国重点大学', '教育部直属',
         'IT资产处置', '农业发展有限责任公司', '微博经营会员', '微博社交会员'),
        '医疗/法考/政务/高校/非金融机构账号',
    ),
    (
        ('历史杂谈', '野史', '文史杂谈', '励志鸡汤', '每日金句', '国学大师', '段子手', '搞笑博主', '抄书匠'),
        '历史杂谈/鸡汤/搞笑导向账号',
    ),
    (
        ('免费诊股', '私信领牛股', '加群领股', '涨停战法', '龙头战法教学', '抓妖股', '内部消息股',
         '实盘带飞', '付费荐股', '稳赚不赔', '保本高收益', '代客理财', '十倍牛股',
         '100x gem', 'memecoin', 'nft giveaway', 'airdrop hunter', 'dm for signals', 'crypto pump',
         '0dte', 'discordgg', 'paid group', 'shitcoin', 'web3 gaming', 'solana maxi'),
        '疑似荐股引流/卖课喊单/空气币营销账号',
    ),
)

DEFAULT_NUMERIC_NAME_RE = re.compile(r'^用户\d{6,}$')

PROMO_FUNNEL_TERMS = (
    '私信领', '加微领', '进群领', '免费诊股', '涨停战法', '龙头战法',
    '抓妖股', '稳赚不赔', '保本高收益', '粉丝福利群', '内部消息股', '私信回复领取',
    '免费领取牛股', '加群一起吃肉', '100x gem', 'nft giveaway', 'dm for signals',
)

SLOGAN_PUMP_TERMS = (
    '满仓满融', '满仓干', '满融干', '梭哈干', '闭眼买', '送钱机会', '无脑买', '全部梭哈', '融资梭哈',
)

NON_INVEST_POST_TERMS = (
    '明星', '热搜', '八卦', '综艺', '追剧', '饭圈', '穿搭', '美妆', '探店', '打卡美食',
    '萌宠', '遛娃', '育儿', '恋爱脑', '相亲', '星座', '减肥食谱', '旅游攻略', '开箱评测',
    '原神', '王者', '手游', '配音', '剧组', '动漫', '画画',
)

# Positive hard investment / financial research terms (CN + EN).
HARD_INVEST_CN_TERMS = (
    '财报', '年报', '季报', '中报', '营收', '净利润', '扣非', '毛利率', '净利率',
    '现金流', '自由现金流', '资产负债表', '利润表', '商誉', '存货', '应收账款',
    '资本开支', '分红', '股息率', '回购', '派息', '股东回报', '盈利', '业绩', '每股收益',
    '估值', '市盈率', '市净率', '市销率', '估值分位', '安全边际', '赔率', '胜率',
    '回撤', '仓位', '止损', '资产配置', '再平衡', '组合', '持仓', '建仓', '加仓', '减仓', '清仓',
    '多头', '空头', '国债收益率', '美债', '美联储', '降息', '加息', '缩表', '扩表',
    '社融', '汇率', '通胀', '通缩', '利率', '流动性', '信用周期', '财政政策', '货币政策',
    '沪深300', '中证500', '中证1000', '中证红利', '创业板', '科创50', '上证50',
    '恒生指数', '恒生科技', '标普500', '纳斯达克', '纳指', '道琼斯', '指数基金',
    '宽基', 'A股', '港股', '美股', '可转债', '红利', '周期股', '成长股', '价值股',
    '景气度', '产能周期', '供需格局', '竞争格局', '护城河', '市占率', '渗透率',
    '出货量', '库存周期', '行业研究', '研报', '估值修复', '基金', '股票', '债券', '大宗商品',
    '价值投资', '商业模式', '基本面', '公司研究', '买股票', '股权', '半导体', '光模块', '算力', '创新药',
)

HARD_INVEST_EN_PHRASES = (
    'free cash flow', 'cash flow', 'balance sheet', 'gross margin', 'operating margin',
    'net income', 'earnings', 'revenue', 'profit', 'margin', 'valuation', 'multiple',
    'dividend', 'buyback', 'capex', 'yield curve', 'yield', 'treasury', 'bond',
    'federal reserve', 'monetary policy', 'fiscal', 'inflation', 'deflation',
    'recession', 'liquidity', 'interest rate', 'rate cut', 'rate hike', 'central bank',
    's&p 500', 's&p', 'nasdaq', 'dow jones', 'equities', 'equity', 'stock', 'market',
    'portfolio', 'drawdown', 'asset allocation', 'risk premium', 'undervalued', 'overvalued',
    'bullish', 'bearish', 'semiconductor', 'supply chain', 'credit', 'debt', 'leverage',
    'macro', 'cycle', 'guidance', 'consensus', 'quarter', 'q1', 'q2', 'q3', 'q4',
    'tariff', 'trade', 'labor', 'payroll', 'unemployment', 'consumer', 'industrial',
)

HARD_INVEST_ASCII_RE = re.compile(
    r'(?<![A-Za-z])(?:PE|P/E|PB|P/B|PS|ROE|ROIC|DCF|EPS|FCF|CPI|PPI|PMI|GDP|ETF|M1|M2|CAPEX|EV/EBITDA|CAGR|TTM|YOY|QOQ|SPX|NDX|QQQ|SPY|FOMC)(?![A-Za-z])',
    re.IGNORECASE,
)
TICKER_RE = re.compile(
    r'\$[^$\s]{1,24}\$|\$[A-Za-z]{2,5}\b|\b(?:SH|SZ|HK)\d{5,6}\b|\b\d{6}\.(?:SH|SZ)\b'
)

HARD_INVEST_TERMS = HARD_INVEST_CN_TERMS + (
    'PE', 'PB', 'ROE', 'ROIC', 'DCF', 'EPS', 'FCF', 'CPI', 'PPI', 'PMI', 'GDP', 'ETF', 'CAPEX', 'SPX', 'NDX', 'QQQ',
)


def name_key(value):
    s = re.sub(r'[\W_]+', '', unicodedata.normalize('NFKC', str(value or '')).casefold())
    return '' if s.isdigit() else s


def configured(service):
    keys = set()
    names = set()
    for platform, file in [('weibo', 'weibo_accounts.json'), ('xueqiu', 'xueqiu_accounts.json'), ('x', 'x_accounts.json')]:
        rows = load_json(Path(service) / file, [])
        if not isinstance(rows, list):
            raise ValueError('监控列表格式异常，停止推荐发送')
        for a in rows:
            uid = a.get('uid') or a.get('user_id') or a.get('handle') or a.get('screen_name_id')
            if uid:
                k = (platform + ':' + str(uid).lower()) if platform == 'x' else (platform + ':' + str(uid))
                keys.add(k)
            n = name_key(a.get('screen_name') or a.get('name'))
            if n:
                names.add(n)
    return keys, names


def sent_authors(store):
    keys = set()
    names = set()
    if hasattr(store, 'sent_author_history'):
        try:
            h_keys, h_names = store.sent_author_history()
            keys.update(h_keys)
            names.update(h_names)
        except Exception:
            pass
    ledger = load_json(store.root / 'evening_email_state.json', {})
    for item in ledger.get('outbox', {}).values():
        if item.get('state') not in ('sent', 'sending', 'delivery_unknown'):
            continue
        for row in (item.get('report_context') or {}).get('rows', []):
            a = row['author']
            keys.add(a['key'])
            n = name_key(a.get('name'))
            if n:
                names.add(n)
    return keys, names


def invest_term_matches(text):
    """Return sorted distinct hard investment terms (CN + EN) matched in text."""
    body = str(text or '')
    lower = body.lower()
    hits = {term for term in HARD_INVEST_CN_TERMS if term in body}
    for phrase in HARD_INVEST_EN_PHRASES:
        if phrase in lower:
            hits.add(phrase)
    for m in HARD_INVEST_ASCII_RE.finditer(body):
        hits.add(m.group(0).upper())
    if TICKER_RE.search(body):
        hits.add('证券代码/标的')
    return sorted(hits)


def bio_invest_clues(author):
    meta = ' '.join(str(author.get(k) or '') for k in ('name', 'description', 'verified_reason'))
    return invest_term_matches(meta)


def invest_density(posts, window=20, min_len=80):
    """Measure hard investment term density across recent original posts."""
    original = sorted(
        [
            p
            for p in posts
            if not p.get('is_repost')
            and len(p.get('text', '')) >= (60 if str(p.get('author_key', '')).startswith('x:') else min_len)
        ],
        key=lambda p: p.get('created_at') or '',
        reverse=True,
    )[:window]
    if not original:
        return dict(total=0, strong_hits=0, any_hits=0, ratio=0.0, any_ratio=0.0)
    strong = 0
    any_hit = 0
    for p in original:
        count = len(invest_term_matches(p.get('text', '')))
        if count >= 2:
            strong += 1
        if count >= 1:
            any_hit += 1
    total = len(original)
    return dict(
        total=total,
        strong_hits=strong,
        any_hits=any_hit,
        ratio=round(strong / total, 4),
        any_ratio=round(any_hit / total, 4),
    )


def is_seed_invest_pure(posts):
    """Check whether a seed's archived posts have enough investment signal for 1-hop expansion."""
    if len(posts) < 15:
        return True
    recent = sorted(posts, key=lambda p: p.get('created_at') or '', reverse=True)[:40]
    hit_posts = sum(1 for p in recent if invest_term_matches(p.get('text', '')))
    return (hit_posts / len(recent)) >= 0.08


def subject_reason(author, posts):
    name = str(author.get('name', ''))
    desc = str(author.get('description', ''))
    verified = str(author.get('verified_reason', ''))
    meta = ' '.join((name, desc, verified))
    meta_lower = meta.lower()

    if DEFAULT_NUMERIC_NAME_RE.match(name.strip()) and not bio_invest_clues(author):
        return '默认数字昵称且无投研线索'
    if any(w in meta for w in PROPERTY_ID):
        return '房产/楼市导向账号'
    if any(w in meta for w in MYSTIC):
        return '玄学/命理导向账号'
    for words, label in NON_INVEST_ID_GROUPS:
        if any((w in meta_lower if w.isascii() else w in meta) for w in words):
            return label

    min_len = 60 if author.get('platform') == 'x' else 80
    original = sorted(
        [p for p in posts if not p.get('is_repost') and len(p.get('text', '')) >= min_len],
        key=lambda p: p.get('created_at') or '',
        reverse=True,
    )[:60]
    if len(original) >= 3:
        property_count = sum(any(w in p['text'] for w in PROPERTY_POST) for p in original)
        mystic_count = sum(any(w in p['text'] for w in MYSTIC) for p in original)
        promo_count = sum(any(w in p['text'].lower() for w in PROMO_FUNNEL_TERMS) for p in original)
        slogan_count = sum(any(w in p['text'] for w in SLOGAN_PUMP_TERMS) for p in original)
        if property_count >= 3 and property_count / len(original) >= 0.5:
            return '原创内容以房产/楼市为主'
        if mystic_count >= 2 and mystic_count / len(original) >= 0.25:
            return '原创内容包含持续玄学/命理主题'
        if promo_count >= 2:
            return '原创内容包含持续荐股引流/卖课喊单特征'
        if slogan_count >= 2:
            return '原创内容包含持续情绪化喊单/杠杆梭哈口号'

        non_invest_count = sum(
            any(w in p['text'] for w in NON_INVEST_POST_TERMS) and len(invest_term_matches(p['text'])) < 2
            for p in original[:20]
        )
        recent_n = min(len(original), 20)
        if non_invest_count >= 3 and non_invest_count / recent_n >= 0.4:
            return '原创内容以非投研泛生活/娱乐为主'

    # Catch fetched entertainment/lifestyle accounts that post mostly short tweets/photos/reposts.
    if len(posts) >= 8 or (author.get('fetch_status') == 'ok' and len(posts) >= 5):
        recent_all = sorted(posts, key=lambda p: p.get('created_at') or '', reverse=True)[:30]
        newest_ts = next((p.get('created_at') for p in recent_all if p.get('created_at')), None)
        if newest_ts:
            from datetime import datetime, timezone
            try:
                dt = datetime.fromisoformat(str(newest_ts).replace('Z', '+00:00'))
                dt = dt.replace(tzinfo=dt.tzinfo or timezone.utc)
                if (datetime.now(timezone.utc) - dt).total_seconds() > 90 * 86400:
                    return '长期停更账号（最近90天无动态）'
            except ValueError:
                pass
        non_repost_all = [p for p in recent_all if not p.get('is_repost')] or recent_all
        any_hit_posts = sum(1 for p in non_repost_all if invest_term_matches(p.get('text', '')))
        combined_text = meta + ' ' + ' '.join(p.get('text', '')[:500] for p in non_repost_all[:20])
        distinct_clues = invest_term_matches(combined_text)
        if len(distinct_clues) < 2 or (any_hit_posts / len(non_repost_all)) < 0.15:
            return '非投资研究主业（已拉取动态中几乎无投研内容）'

    if len(posts) >= 15 and len(original) < 3:
        return '缺乏原创长文（以转发或短评互动为主）'
    if len(original) >= 3:
        newest_orig_ts = next((p.get('created_at') for p in original if p.get('created_at')), None)
        if newest_orig_ts:
            from datetime import datetime, timezone
            try:
                dt_o = datetime.fromisoformat(str(newest_orig_ts).replace('Z', '+00:00'))
                dt_o = dt_o.replace(tzinfo=dt_o.tzinfo or timezone.utc)
                if (datetime.now(timezone.utc) - dt_o).total_seconds() > 120 * 86400:
                    return '近期缺乏原创投研长文（最近120天无原创长文）'
            except ValueError:
                pass
    if len(original) >= 5:
        density = invest_density(original, window=20, min_len=min_len)
        if density['ratio'] < 0.15 or density['any_ratio'] < 0.30:
            return '非投资研究主业（近期原创长文投研术语密度不足）'
    return None


def reject(author, posts, tracked=(set(), set()), sent=(set(), set())):
    if author.get('seed') or author.get('monitored') or author['key'] in tracked[0]:
        return '已在监控列表'
    n = name_key(author.get('name'))
    # Conservative exclusion only: same name is not evidence to merge cross-platform identity.
    if n and n in tracked[1]:
        return '与已监控账号同名，保守排除'
    if author['key'] in sent[0]:
        return '已推荐过该博主'
    if n and n in sent[1]:
        return '与已推荐博主同名，保守排除'
    return subject_reason(author, posts)
