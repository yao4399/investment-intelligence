"""Read-only archive adapters and bounded public-platform GET requests (Weibo, Xueqiu, X)."""
from __future__ import annotations

from contextlib import contextmanager
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
import html
import http.cookiejar
import json
import os
from pathlib import Path
import re
import shlex
import time
import tempfile
import urllib.error
import urllib.parse
import urllib.request


class SourceError(RuntimeError):
    pass


X_RESERVED_PATHS = {
    'home', 'explore', 'search', 'i', 'intent', 'settings', 'notifications',
    'messages', 'status', 'hashtag', 'tos', 'privacy', 'login', 'logout',
}

# Curated high-signal global macro, valuation, and US equity/AI supply-chain researchers on X + companion long-form RSS.
DEFAULT_X_RESEARCHERS = (
    dict(uid='AswathDamodaran', name='Aswath Damodaran', rss_url='https://aswathdamodaran.substack.com/feed',
         description='Professor of Finance at NYU Stern: corporate valuation, DCF, free cash flow, equity risk premium & S&P 500'),
    dict(uid='MarcRubinstein', name='Marc Rubinstein (Net Interest)', rss_url='https://www.netinterest.co/feed',
         description='Former hedge fund manager: deep-dive financial sector, asset management, credit & equity fundamental analysis'),
    dict(uid='SamRo', name='Sam Ro (TKer)', rss_url='https://www.tker.co/feed',
         description='S&P 500 earnings, profit margins, valuation multiples, capex & US equity market fundamentals'),
    dict(uid='ApricitasEcon', name='Joseph Politano (Apricitas)', rss_url='https://www.apricitas.io/feed',
         description='Macroeconomist: Federal Reserve policy, inflation, labor market, trade, industrial capex & US economic data'),
    dict(uid='ClaudiaSahm', name='Claudia Sahm', rss_url='https://stayathomemacro.substack.com/feed',
         description='Former Federal Reserve economist (Sahm Rule creator): FOMC monetary policy, interest rates, CPI & business cycle'),
    dict(uid='WolfRichter', name='Wolf Richter', rss_url='https://wolfstreet.com/feed/',
         description='Macro & credit analyst: Federal Reserve balance sheet, QT, treasury yields, inflation & corporate debt'),
    dict(uid='DougLaughlin', name='Doug O\'Laughlin (Fabricated Knowledge)', rss_url='https://www.fabricatedknowledge.com/feed',
         description='Semiconductor & AI hardware supply chain deep research: wafer fab equipment, HBM, foundry capex & valuation'),
    dict(uid='LynAldenContact', name='Lyn Alden', rss_url='https://www.lynalden.com/feed/',
         description='Macroeconomist & investment strategy: fiscal/monetary liquidity, S&P 500 valuation, energy & global equities'),
    dict(uid='MikeFritzell', name='Michael Fritzell (Asian Century Stocks)', rss_url='https://www.asiancenturystocks.com/feed',
         description='Buy-side Asia & HK/Japan equity fundamental research: deep-dive company valuation, free cash flow & governance'),
    dict(uid='jaminball', name='Jamin Ball (Clouded Judgement)', rss_url='https://cloudedjudgement.substack.com/feed',
         description='Altimeter Capital partner: SaaS & cloud software valuation multiples, NRR, AI capex & quarterly earnings data'),
    dict(uid='yetanothervalue', name='Andrew Walker (Yet Another Value)', rss_url='https://www.yetanothervalueblog.com/feed',
         description='Value investing & special situations deep dives: balance sheet catalysts, spinoffs, buybacks & capital allocation'),
    dict(uid='dylan522p', name='Dylan Patel (SemiAnalysis)', rss_url='https://www.semianalysis.com/feed',
         description='Chief analyst at SemiAnalysis: AI datacenter capex, GPU/ASIC supply chain, CoWoS, HBM & semiconductor economics'),
    dict(uid='MacroAlf', name='Alfonso Peccatiello (The Macro Compass)', rss_url='https://themacrocompass.substack.com/feed',
         description='Former institutional head of fixed income: global macro liquidity, credit impulse, yield curve & asset allocation'),
    dict(uid='MebFaber', name='Meb Faber Research', rss_url='https://mebfaber.com/feed/',
         description='Cambria CIO: quantitative asset allocation, CAPE valuation, shareholder yield, drawdowns & global equity cycles'),
    dict(uid='awealthofcs', name='Ben Carlson (A Wealth of Common Sense)', rss_url='https://awealthofcommonsense.com/feed/',
         description='Ritholtz Wealth Management director: S&P 500 historical cycles, valuation regimes, interest rates & portfolio risk'),
    dict(uid='OfDollarsData', name='Nick Maggiulli (Of Dollars And Data)', rss_url='https://ofdollarsanddata.com/feed/',
         description='Data-driven quantitative asset allocation, S&P 500 valuation, drawdowns & empirical portfolio research'),
    dict(uid='StockOpine', name='StockOpine', rss_url='https://www.stockopine.com/feed',
         description='US equity fundamental research: DCF valuation, ROIC, competitive moats & quarterly earnings breakdowns'),
    dict(uid='macrocharts', name='MacroCharts', rss_url='https://macrocharts.substack.com/feed',
         description='Systematic global macro & cross-asset positioning, treasury yields, credit spreads & equity breadth data'),
    dict(uid='DoombergT', name='Doomberg', rss_url='https://newsletter.doomberg.com/feed',
         description='Energy, commodities, industrial supply chains & global macro policy fundamental research'),
    dict(uid='scuttleblurb', name='Scuttleblurb', rss_url='https://scuttleblurb.com/feed/',
         description='Deep fundamental company write-ups: unit economics, competitive moats, capital allocation & free cash flow'),
    dict(uid='Compound248', name='Compounding Quality', rss_url='https://www.compoundingquality.net/feed',
         description='Quality compounder equity research: high ROIC, capital efficiency, free cash flow yield & long-term valuation'),
    dict(uid='TaviCosta', name='Tavi Costa (Crescat Capital)', rss_url='https://www.crescat.net/feed/',
         description='Macro strategist: gold, commodities, fiscal deficits, inflation regimes & equity valuation extremes'),
    dict(uid='LizAnnSonders', name='Liz Ann Sonders',
         description='Chief Investment Strategist at Charles Schwab: S&P 500 earnings, valuation multiples, Fed rates & macro cycles'),
    dict(uid='charliebilello', name='Charlie Bilello',
         description='Chief Market Strategist: cross-asset returns, S&P 500 & Nasdaq valuation, drawdowns, Fed policy & inflation data'),
    dict(uid='TimmerFidelity', name='Jurrien Timmer',
         description='Director of Global Macro at Fidelity: S&P 500 valuation regimes, earnings cycles, treasury yields & asset allocation'),
    dict(uid='NickTimiraos', name='Nick Timiraos',
         description='Chief Economics Correspondent: Federal Reserve monetary policy, interest rates, FOMC, CPI & labor market'),
    dict(uid='biancoresearch', name='Jim Bianco',
         description='Macro & fixed income researcher: treasury yields, yield curve, inflation, Federal Reserve & equity valuation'),
    dict(uid='RenMacLLC', name='Renaissance Macro Research',
         description='Institutional macro & equity strategy research: US GDP, Federal Reserve policy, treasury yields & sector rotation'),
    dict(uid='BobEUnlimited', name='Bob Elliott (Unlimited)',
         description='Former Bridgewater investment committee: global macro, labor market, Fed monetary policy & cross-asset allocation'),
    dict(uid='DampedSpring', name='Andy Constan (Damped Spring)',
         description='Former Bridgewater & Brevan Howard PM: US treasury supply, Fed liquidity, yield curve & risk parity allocation'),
    dict(uid='Brad_Setser', name='Brad Setser (CFR)',
         description='Global capital flows, sovereign balance sheets, US treasury foreign demand, FX reserves & China trade surplus data'),
    dict(uid='LukeGromen', name='Luke Gromen (FFTT)',
         description='Macro strategist: US fiscal dominance, sovereign debt dynamics, gold, energy & treasury market liquidity'),
    dict(uid='RobinBrooksIIF', name='Robin Brooks',
         description='Senior Fellow (ex-IIF Chief Economist & Goldman FX): global macro, interest rates, FX & sovereign yields'),
    dict(uid='GavinSBaker', name='Gavin Baker (Atreides)',
         description='Atreides Management CIO: semiconductor cycles, AI capex ROI, US tech fundamentals & valuation'),
    dict(uid='modestproposal1', name='Modest Proposal',
         description='Institutional TMT & consumer equity research: unit economics, platform moats & US tech earnings'),
    dict(uid='BluegrassCap', name='Bluegrass Capital',
         description='Fundamental equity research: ROIC, capital allocation, free cash flow & industrial/consumer compounders'),
    dict(uid='10kdiver', name='10-K Diver',
         description='Accounting, ROIC, DCF, corporate finance & 10-K balance sheet deep dives'),
    dict(uid='manbanpai_fs', name='慢半拍研究员｜科技财报·美股数据',
         description='专注美股科技股财报拆解、营收毛利率、自由现金流与资本开支数据跟踪'),
    dict(uid='caibaostock', name='美股财报哥Earnings',
         description='专注美股科技与消费龙头季报年报、EPS盈利预期、估值倍数与基本面分析'),
    dict(uid='lowsignalai', name='LowSignal｜美股财报体检',
         description='逐行拆解美股10-Q/10-K财报附注、自由现金流、应收账款、存货与表外采购承诺数据'),
    dict(uid='IvanaSpear', name='IvanaSPEAR',
         description='Ex-Citadel, Millennium, Tiger Cub PM: B2B tech, cybersecurity, enterprise software M&A, earnings & valuation'),
    dict(uid='StAlphaResearch', name='Street αlpha',
         description='10+ years institutional macro & equities research: US tech valuation models, semiconductor capex & rates'),
    dict(uid='Leoskie_L', name='Leonard (AI Semi & Supply Chain)',
         description='AI semiconductor & hardware supply chain physical layer: US demand, TSMC/Taiwan foundry supply & capex'),
    dict(uid='copol66', name='水里的鱼',
         description='专注AI与美股芯片产业链：跟踪英伟达、美光、台积电、亚马逊自研芯片并购与非农/CPI宏观数据'),
    dict(uid='Kshsb783142', name='Kshsb',
         description='专注美股市场与AI硬件/算力供应链基本面拆解、大行策略与财报逻辑'),
    dict(uid='catshit_coffee', name='猫屎咖啡｜美股投资',
         description='美股科技巨头公司研究、标普500与纳指100财报估值定价拆解'),
    dict(uid='FomoSoc', name='KP@FOMOSoc',
         description='Institutional cross-sector & AI fundamentals research: balance sheet commitments, cash flow & macro positioning'),
    dict(uid='tig88411109', name='Tigris',
         description='Buy-side fund partner & CFA (30 yrs): AI, semiconductor cycles, corporate valuation & macro deep dives'),
    dict(uid='jcvpartners', name='nipponNuggets',
         description='Japanese & Asian equity value research: corporate governance reform, buybacks, P/B re-rating & cash flow'),
)

X_RESEARCH_QUERIES = (
    'macro research', 'equity research', 'macro strategist',
    'value investor', '美股 财报', '美股 研究',
    '10-Q', '10-K', 'free cash flow', 'ROIC',
    'special situations', 'buy-side', 'equity analyst',
    'semiconductor supply chain', 'CoWoS', 'HBM',
    'optical transceiver', 'datacenter capex', 'foundry capex',
    'treasury yield', 'credit spread', 'fiscal dominance',
    'fixed income research', 'global macro', 'valuation model',
    'deep dive stocks', 'earnings call', 'short seller',
    '美股 10-Q', 'AI 供应链', '科技 财报', '芯片 产业链',
    '港股 财报', '宏观 利率', '半导体 研究', '买方 投研',
    'capital allocation', 'balance sheet', 'unit economics',
    'SaaS multiples', 'gold macro', 'commodities cycle',
    'bond market', 'yield curve', 'real yields', 'CAPE ratio',
    'quality compounders', 'Japan equities', 'China ADR',
    '美股 估值', '财报 拆解', '自由现金流', '红利 估值',
    '算力 供应链', '光模块', '英伟达 财报', '美债 收益率',
)

XUEQIU_RESEARCH_QUERIES = (
    '自由现金流', '创新药', '半导体', '光模块', '出海',
    'DCF', '产能周期', '可转债', '美股财报', '高股息',
    'ROIC', '毛利率', '商誉减值', '资本开支', '股息率',
    '算力租赁', '临床数据', '电网设备', '船舶周期', 'HBM',
    '海风', '煤炭高股息', '消费电子产业链', '港股互联网',
    '护城河', '估值分位', '商业模式', '资产配置', '红利低波',
    '财报拆解', '基本面研究', '买方研究', '深度研报', '财报排雷',
    '银行息差', '保险内含价值', '周期反转', '黄金配置', '宏观利率',
    '美债收益率', '纳斯达克', '标普500', 'ETF定投', '股东回报',
    '应收账款', '存货周期', '机器人供应链', '医药器械',
)

WEIBO_RESEARCH_QUERIES = (
    '财报', '投研', '宏观', '研究员', '策略', '量化',
    '港股', '首席', '基金', '分析师', '行业', '经济',
    '自由现金流', '美股研究', '估值', '红利', '半导体', '创新药',
    '资产配置', '债券', '可转债', 'ETF', '基金经理', '买方',
    '基本面', '消费研究', '黄金', '美债',
)


# Curated non-social-media institutional memos, Substack finance newsletters & independent investment research RSS feeds.
DEFAULT_RSS_RESEARCHERS = (
    dict(uid='michaeljburry', name='Cassandra Unchained (Dr. Michael Burry)',
         url='https://michaeljburry.substack.com', rss_url='https://michaeljburry.substack.com/feed',
         description='Dr. Michael Burry (Scion): contrarian macro, valuation bubbles, US equities & market structure deep dives'),
    dict(uid='baiguan', name='BigOne Lab / Baiguan (百观中国另类数据)',
         url='https://www.baiguan.news', rss_url='https://www.baiguan.news/feed',
         description='China alt-data & macro/consumer research: e-commerce, EVs, real-time consumption & HK/China equity data'),
    dict(uid='pekingnology', name='Pekingnology (中国政策与宏观深研)',
         url='https://www.pekingnology.com', rss_url='https://www.pekingnology.com/feed',
         description='China macro policy, industrial policy, regulatory shifts, energy & trade deep-dive research'),
    dict(uid='chinatalk', name='ChinaTalk (半导体与科技产业政策)',
         url='https://www.chinatalk.media', rss_url='https://www.chinatalk.media/feed',
         description='Semiconductor supply chains, AI export controls, compute capex & US-China tech competition analysis'),
    dict(uid='behindbs', name='Behind the Balance Sheet (Steve Clapham)',
         url='https://behindthebalancesheet.substack.com', rss_url='https://behindthebalancesheet.substack.com/feed',
         description='Former hedge fund analyst: forensic accounting, balance sheet red flags, cash flow quality & equity valuation'),
    dict(uid='bearcave', name='The Bear Cave (Edwin Dorsey)',
         url='https://thebearcave.substack.com', rss_url='https://thebearcave.substack.com/feed',
         description='Investigative equity research: forensic corporate governance, accounting risk & short-side fundamental deep dives'),
    dict(uid='mbi_deepdives', name='Mostly Borrowed Ideas (MBI Deep Dives)',
         url='https://www.mbi-deepdives.com', rss_url='https://www.mbi-deepdives.com/feed/',
         description='Institutional-grade single-stock fundamental deep dives: US tech, consumer & financial moats, unit economics & DCF'),
    dict(uid='klement', name='Klement on Investing (Joachim Klement)',
         url='https://klementoninvesting.substack.com', rss_url='https://klementoninvesting.substack.com/feed',
         description='Institutional investment strategist: empirical macro, equity risk premia, inflation, rates & cross-asset allocation'),
    dict(uid='calculatedrisk', name='Calculated Risk (Bill McBride)',
         url='https://calculatedrisk.substack.com', rss_url='https://calculatedrisk.substack.com/feed',
         description='US macro & housing data research: inventory cycles, mortgage rates, CPI shelter, labor market & recession indicators'),
    dict(uid='macro_ops', name='Macro Ops (全球宏观与周期策略)',
         url='https://macro-ops.com', rss_url='https://macro-ops.com/feed/',
         description='Global macro & trend/fundamental research: liquidity cycles, commodities, US equities & asymmetric risk/reward'),
    dict(uid='alphaarchitect', name='Alpha Architect (量化价值与因子研究)',
         url='https://alphaarchitect.com', rss_url='https://alphaarchitect.com/feed/',
         description='Quantitative value, momentum & asset allocation empirical research: drawdowns, factor premia & portfolio construction'),
    dict(uid='verdad', name='Verdad Research (Dan Rasmussen)',
         url='https://verdadcap.com/archive', rss_url='https://verdadcap.com/archive?format=rss',
         description='Quantitative deep value, leveraged equities, high-yield credit spreads & empirical macro cycle research'),
    dict(uid='overlookedalpha', name='Overlooked Alpha',
         url='https://www.overlookedalpha.com', rss_url='https://www.overlookedalpha.com/feed',
         description='Under-followed mid/small-cap fundamental equity research: free cash flow, capital allocation & catalysts'),
    dict(uid='bilello_blog', name='Bilello Blog (跨资产估值与周期数据)',
         url='https://bilello.blog', rss_url='https://bilello.blog/feed',
         description='Cross-asset historical returns, S&P 500 valuation multiples, Fed policy, inflation & drawdown statistics'),
    dict(uid='neckar', name='Neckar Minds & Markets',
         url='https://neckar.substack.com', rss_url='https://neckar.substack.com/feed',
         description='Buy-side investment case studies: capital allocation history, competitive moats & portfolio risk lessons'),
    dict(uid='generalist', name='The Generalist (Mario Gabriele)',
         url='https://www.generalist.com', rss_url='https://www.generalist.com/feed',
         description='Long-form technology & AI company deep dives: business models, competitive dynamics & capital structure'),
    dict(uid='notboring', name='Not Boring (Packy McCormick)',
         url='https://www.notboring.co', rss_url='https://www.notboring.co/feed',
         description='Deep-dive business strategy & industrial/energy/AI infrastructure fundamental research'),
    dict(uid='abnormalreturns', name='Abnormal Returns (Tadas Viskanta)',
         url='https://abnormalreturns.com', rss_url='https://abnormalreturns.com/feed/',
         description='Curated institutional investment research & empirical market analysis across equities, bonds & macro'),
    dict(uid='bitsaboutmoney', name='Bits About Money (Patrick McKenzie)',
         url='https://www.bitsaboutmoney.com', rss_url='https://www.bitsaboutmoney.com/archive/rss/',
         description='Deep-dive financial infrastructure, banking balance sheets, payment rails, credit & fintech economics'),
    dict(uid='sinocism', name='Sinocism (Bill Bishop)',
         url='https://sinocism.com', rss_url='https://sinocism.com/feed',
         description='China macro policy, trade/tariff dynamics, industrial policy & cross-border capital flows research'),
)


RSS_BOILERPLATE_RE = re.compile(
    r'(?:Subscribe now|Upgrade to paid|Share this post|Leave a comment|Read more(?:\s+at|\s+on)?|Thanks for reading[^。.\n]{0,120}(?:Subscribe|post)[^。.\n]{0,120}|This post is public so feel free to share it\.?)',
    re.IGNORECASE,
)


def _strip_rss_boilerplate(text):
    cleaned = RSS_BOILERPLATE_RE.sub(' ', str(text or ''))
    return re.sub(r'\s{2,}', ' ', cleaned).strip()
def _sanitize_cookie(cookie):
    if not cookie:
        return None
    cleaned = re.sub(r'[\r\n]+', '', str(cookie)).strip()
    return cleaned or None


def identity(platform, uid, name=None, url=None):
    if platform in ('weibo', 'xueqiu'):
        if not re.fullmatch(r'[0-9]{1,24}', str(uid)):
            raise ValueError('需要微博或雪球的数字账号ID')
        uid = str(uid)
        return dict(
            key=platform + ':' + uid,
            platform=platform,
            uid=uid,
            name=str(name or uid)[:100],
            url=('https://weibo.com/u/' if platform == 'weibo' else 'https://xueqiu.com/') + uid,
        )
    if platform == 'x':
        handle = str(uid or '').strip().lstrip('@')
        if not re.fullmatch(r'[A-Za-z0-9_]{1,30}', handle) or handle.lower() in X_RESERVED_PATHS:
            raise ValueError('需要合法的 X (Twitter) 账号 handle')
        return dict(
            key='x:' + handle.lower(),
            platform='x',
            uid=handle,
            name=str(name or handle)[:100],
            url='https://x.com/' + handle,
        )
    if platform == 'rss':
        slug = re.sub(r'[^A-Za-z0-9_-]', '', str(uid or '').strip()).lower()[:64]
        if not slug:
            raise ValueError('需要合法的独立专栏标识')
        site_url = str(url or '').strip()
        if not site_url.startswith(('https://', 'http://')):
            site_url = 'https://' + slug + '.substack.com'
        return dict(
            key='rss:' + slug,
            platform='rss',
            uid=slug,
            name=str(name or slug)[:100],
            url=site_url,
        )
    raise ValueError('需要微博、雪球、X 或独立专栏标识')


def parse_author(value):
    value = value.strip()
    m = re.fullmatch(r'(weibo|xueqiu):([0-9]{1,24})', value)
    if m:
        return identity(*m.groups())
    mx = re.fullmatch(r'x:@?([A-Za-z0-9_]{1,30})', value, re.IGNORECASE)
    if mx:
        return identity('x', mx[1])
    u = urllib.parse.urlparse(value)
    if u.scheme not in ('http', 'https') or u.username or u.password:
        raise ValueError('请填写微博/雪球/X主页链接或 platform:ID')
    if u.hostname in ('weibo.com', 'www.weibo.com', 'm.weibo.cn'):
        m = re.fullmatch(r'/(?:u/|profile/)?([0-9]{1,24})/?', u.path)
        if m:
            return identity('weibo', m[1])
    if u.hostname in ('xueqiu.com', 'www.xueqiu.com'):
        m = re.fullmatch(r'/(?:u/)?([0-9]{1,24})/?', u.path)
        if m:
            return identity('xueqiu', m[1])
    if u.hostname in ('x.com', 'www.x.com', 'twitter.com', 'www.twitter.com'):
        m = re.fullmatch(r'/@?([A-Za-z0-9_]{1,30})/?', u.path)
        if m and m[1].lower() not in X_RESERVED_PATHS:
            return identity('x', m[1])
    raise ValueError('暂支持包含数字ID的微博/雪球主页或 X 账号主页')


def load_json(path, default):
    try:
        return json.loads(Path(path).read_text())
    except FileNotFoundError:
        return default


def env_values(service):
    result = {}
    try:
        lines = (Path(service) / '.env').read_text().splitlines()
    except FileNotFoundError:
        return result
    for line in lines:
        if line.lstrip().startswith('#') or '=' not in line:
            continue
        k, v = line.removeprefix('export ').split('=', 1) if hasattr(line, 'removeprefix') else line.split('=', 1)
        try:
            parts = shlex.split(v)
            result[k.strip()] = parts[0] if parts else ''
        except ValueError:
            continue
    return result


def seeds(service):
    out = []
    for platform, name in [('weibo', 'weibo_accounts.json'), ('xueqiu', 'xueqiu_accounts.json'), ('x', 'x_accounts.json')]:
        for row in load_json(Path(service) / name, []):
            uid = row.get('uid') or row.get('user_id') or row.get('handle')
            if uid and row.get('enabled', True):
                a = identity(platform, uid, row.get('screen_name') or row.get('name'))
                a['seed'] = True
                out.append(a)
    return out


def _import_service_module(mod_name, service=None):
    import importlib
    import sys
    try:
        return importlib.import_module(mod_name)
    except ImportError:
        candidates = []
        if service:
            candidates.append(str(Path(service)))
        candidates.append(str(Path.home() / '.investment_intelligence'))
        candidates.append(str(Path(__file__).resolve().parent.parent))
        for path_str in candidates:
            if path_str and path_str not in sys.path and Path(path_str).exists():
                sys.path.insert(0, path_str)
        return importlib.import_module(mod_name)


def read_chrome_x_cookie(service=None):
    return None


def credentials(service, platform, uid=None, allow_chrome_fallback=False):
    env = env_values(service)
    rows = load_json(Path(service) / (platform + '_accounts.json'), [])
    matching = [r for r in rows if str(r.get('uid') or r.get('user_id') or r.get('handle')) == str(uid)]
    for row in matching + rows:
        value = (
            row.get('cookie')
            or os.environ.get(row.get('cookie_env') or platform.upper() + '_COOKIE')
            or env.get(row.get('cookie_env') or platform.upper() + '_COOKIE')
        )
        if value and not allow_chrome_fallback:
            return str(value)
    val = os.environ.get(platform.upper() + '_COOKIE') or env.get(platform.upper() + '_COOKIE')
    if val and not allow_chrome_fallback:
        return str(val)
    if platform == 'xueqiu':
        try:
            xueqiu_archive = _import_service_module('xueqiu_archive', service=service)
            chrome_val = xueqiu_archive.read_chrome_xueqiu_cookie()
            if chrome_val:
                return chrome_val
        except Exception:
            pass
    if platform == 'weibo':
        try:
            weibo_archive = _import_service_module('weibo_archive', service=service)
            if hasattr(weibo_archive, 'read_chrome_weibo_cookie'):
                chrome_wb = weibo_archive.read_chrome_weibo_cookie()
                if chrome_wb:
                    return chrome_wb
        except Exception:
            pass
    if platform == 'x':
        chrome_x = read_chrome_x_cookie(service=service)
        if chrome_x:
            return chrome_x
    return val


def clean(value):
    return html.unescape(re.sub(r'<[^>]*>', ' ', str(value or ''))).strip()


def date_iso(value):
    try:
        if isinstance(value, (int, float)):
            return datetime.fromtimestamp(value / (1000 if value > 1e11 else 1), timezone.utc).isoformat()
        text = str(value or '')
        try:
            d = datetime.fromisoformat(text.replace('Z', '+00:00'))
        except ValueError:
            d = parsedate_to_datetime(text)
        return d.replace(tzinfo=d.tzinfo or timezone.utc).isoformat()
    except (ValueError, TypeError, OverflowError):
        return None


def normalize_post(row, author):
    owner = row.get('user_id') or (row.get('user') or {}).get('id') or row.get('owner_uid')
    if owner is not None and str(owner).lower() != str(author['uid']).lower() and str(owner) != str(author.get('x_user_id')):
        return None
    pid = str(row.get('post_id') or row.get('idstr') or row.get('id') or '')
    if not re.fullmatch(r'[A-Za-z0-9_-]{1,80}', pid):
        return None
    if author['platform'] == 'weibo':
        url = 'https://weibo.com/' + author['uid'] + '/' + str(row.get('bid') or row.get('mblogid') or pid)
    elif author['platform'] == 'xueqiu':
        url = 'https://xueqiu.com/' + author['uid'] + '/' + pid
    else:
        url = 'https://x.com/' + author['uid'] + '/status/' + pid
    raw_text = row.get('text_raw') or row.get('text') or row.get('description') or ''
    if row.get('title') and str(row.get('title')) not in raw_text:
        raw_text = str(row['title']) + '。' + raw_text
    text = clean(raw_text)
    return dict(
        post_id=pid,
        author_key=author['key'],
        text=text[:20000],
        url=url,
        created_at=date_iso(row.get('created_at_iso') or row.get('created_at')),
        is_repost=bool(row.get('is_repost') or row.get('retweeted_status') or row.get('quote_cards')),
        truncated=bool(row.get('isLongText') and not row.get('text_raw')) or len(text) > 20000,
        observed_at=datetime.now(timezone.utc).isoformat(),
    )


@contextmanager
def archive_snapshot(path):
    with tempfile.TemporaryDirectory(prefix='author-discovery-snapshot-') as folder:
        copy = Path(folder) / 'archive.jsonl'
        for attempt in range(2):
            before = path.stat()
            with path.open('rb') as src, copy.open('wb') as dst:
                remaining = 48 * 1024 * 1024
                while remaining:
                    block = src.read(min(65536, remaining))
                    if not block:
                        break
                    dst.write(block)
                    remaining -= len(block)
            after = path.stat()
            if (before.st_ino, before.st_size, before.st_mtime_ns) == (after.st_ino, after.st_size, after.st_mtime_ns):
                break
        else:
            raise SourceError('种子归档正在变化，稍后重试快照')
        with copy.open() as handle:
            yield handle


def archive_posts(service, author, limit=300):
    """Stream bounded archive files; never call monitor loaders or write checkpoints."""
    selected = {}
    bytes_read = 0
    roots = Path(service) / 'accounts'
    if not roots.exists():
        return []
    for folder in sorted(roots.glob('*_' + author['uid'])):
        if folder.name.startswith('xueqiu_') != (author['platform'] == 'xueqiu'):
            continue
        for path in folder.glob('*历史*.jsonl'):
            with archive_snapshot(path) as f:
                for line in f:
                    bytes_read += len(line.encode())
                    if bytes_read > 48 * 1024 * 1024:
                        break
                    try:
                        row = json.loads(line)
                    except ValueError:
                        continue
                    p = normalize_post(row, author)
                    if p and p['text']:
                        selected[p['post_id']] = p
                        if len(selected) > limit * 2:
                            selected = {
                                p['post_id']: p
                                for p in sorted(selected.values(), key=lambda p: p['created_at'] or '', reverse=True)[:limit]
                            }
    return sorted(selected.values(), key=lambda p: p['created_at'] or '', reverse=True)[:limit]


def archive_repost_authors(service, author, limit=200):
    """Extract original authors reposted/quoted by a seed from read-only archive files."""
    found = {}
    bytes_read = 0
    roots = Path(service) / 'accounts'
    if not roots.exists():
        return []
    platform = author['platform']
    for folder in sorted(roots.glob('*_' + author['uid'])):
        if folder.name.startswith('xueqiu_') != (platform == 'xueqiu'):
            continue
        for path in folder.glob('*历史*.jsonl'):
            with archive_snapshot(path) as f:
                for line in f:
                    bytes_read += len(line.encode())
                    if bytes_read > 48 * 1024 * 1024:
                        break
                    try:
                        row = json.loads(line)
                    except ValueError:
                        continue
                    pid = str(row.get('post_id') or row.get('idstr') or row.get('id') or '')
                    if not pid:
                        continue
                    rt = row.get('retweeted_status') if isinstance(row.get('retweeted_status'), dict) else None
                    rt_user = (rt.get('user') if isinstance(rt, dict) and isinstance(rt.get('user'), dict) else None)
                    rt_uid = None
                    rt_name = None
                    rt_desc = ''
                    if rt_user:
                        rt_uid = rt_user.get('idstr') or rt_user.get('id') or rt_user.get('user_id')
                        rt_name = rt_user.get('screen_name') or rt_user.get('name')
                        rt_desc = clean(rt_user.get('description'))[:500]
                    elif isinstance(rt, dict) and rt.get('user_id'):
                        rt_uid = rt.get('user_id')
                        rt_name = rt.get('screen_name') or rt.get('user_name')
                    elif row.get('retweeted_user_id'):
                        rt_uid = row.get('retweeted_user_id')
                        rt_name = row.get('retweeted_screen_name')
                    if not rt_uid or str(rt_uid) == author['uid']:
                        continue
                    try:
                        cand = identity(platform, str(rt_uid), rt_name)
                    except ValueError:
                        continue
                    if rt_desc:
                        cand['description'] = rt_desc
                    post_url = (
                        'https://weibo.com/' + author['uid'] + '/' + str(row.get('bid') or row.get('mblogid') or pid)
                        if platform == 'weibo'
                        else 'https://xueqiu.com/' + author['uid'] + '/' + pid
                    )
                    found[(cand['key'], pid)] = (cand, dict(post_id=pid, url=post_url))
                    if len(found) >= limit:
                        return list(found.values())
    return list(found.values())


def references(posts):
    found = {}
    pattern = r'https?://(?:www\.)?(weibo\.com|xueqiu\.com)/(?:u/)?([0-9]{1,24})(?:/[^\s<>]*)?'
    x_pattern = r'https?://(?:www\.)?(?:x\.com|twitter\.com)/([A-Za-z0-9_]{1,30})(?:/status/[0-9]+)?'
    for p in posts:
        for m in re.finditer(pattern, p['text']):
            a = identity('weibo' if m[1] == 'weibo.com' else 'xueqiu', m[2])
            found[(a['key'], p['post_id'])] = (a, p)
        for mx in re.finditer(x_pattern, p['text']):
            handle = mx[1]
            if handle.lower() not in X_RESERVED_PATHS:
                try:
                    a = identity('x', handle)
                    found[(a['key'], p['post_id'])] = (a, p)
                except ValueError:
                    pass
    return list(found.values())


class SafeRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        old_host = urllib.parse.urlparse(req.full_url).hostname
        new_host = urllib.parse.urlparse(newurl).hostname
        aliases = {'xueqiu.com', 'www.xueqiu.com', 'x.com', 'www.x.com', 'twitter.com', 'api.x.com', 'api.twitter.com'}
        if new_host != old_host and not {new_host, old_host}.issubset(aliases):
            raise SourceError('平台跳转至其他域名，可能需要重新登录')
        return super().redirect_request(req, fp, code, msg, headers, newurl)


class Client:
    CHROME_UA = (
        'Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) '
        'AppleWebKit/537.36 (KHTML, like Gecko) Chrome/137.0.0.0 Safari/537.36'
    )
    X_WEB_BEARER = os.getenv('X_WEB_BEARER', '')
    X_FEATURES = {
        'hidden_profile_subscriptions_enabled': True,
        'rweb_tipjar_consumption_enabled': True,
        'responsive_web_graphql_exclude_directive_enabled': True,
        'verified_phone_label_enabled': False,
        'subscriptions_verification_info_is_identity_verified_enabled': True,
        'subscriptions_verification_info_verified_since_enabled': True,
        'highlights_tweets_tab_ui_enabled': True,
        'responsive_web_twitter_article_notes_tab_enabled': True,
        'subscriptions_feature_can_gift_premium': False,
        'creator_subscriptions_tweet_preview_api_enabled': True,
        'responsive_web_graphql_skip_user_profile_image_extensions_enabled': False,
        'responsive_web_graphql_timeline_navigation_enabled': True,
        'c9s_tweet_anatomy_moderator_badge_enabled': True,
        'tweetypie_unmention_optimization_enabled': True,
        'responsive_web_edit_tweet_api_enabled': True,
        'graphql_is_translatable_rweb_tweet_is_translatable_enabled': True,
        'view_counts_everywhere_api_enabled': True,
        'longform_notetweets_consumption_enabled': True,
        'responsive_web_twitter_article_tweet_consumption_enabled': True,
        'tweet_awards_web_tipping_enabled': False,
        'freedom_of_speech_not_reach_fetch_enabled': True,
        'standardized_nudges_misinfo': True,
        'tweet_with_visibility_results_prefer_gql_limited_actions_policy_enabled': True,
        'rweb_video_timestamps_enabled': True,
        'longform_notetweets_rich_text_read_enabled': True,
        'longform_notetweets_inline_media_enabled': True,
        'responsive_web_media_download_video_enabled': False,
        'responsive_web_enhance_cards_enabled': False,
    }

    def __init__(self, service, max_requests=60, seconds=240, root=None):
        self.service = Path(service)
        self.remaining = max_requests
        self.calls = 0
        self.deadline = time.monotonic() + seconds
        self.root = Path(root) if root else None
        self.jar = http.cookiejar.CookieJar()
        self.opener = urllib.request.build_opener(
            urllib.request.HTTPCookieProcessor(self.jar),
            SafeRedirect(),
        )
        self._xueqiu_warmed = False
        self._xueqiu_chrome_fallback = False
        self._weibo_chrome_fallback = False
        self._x_guest_token = None
        self._last_x_used_auth = False
        self.harvested_authors = []

    def check(self):
        if self.root and (self.root / 'cancel').exists():
            raise SourceError('用户已停止本轮任务')
        if self.remaining <= 0 or time.monotonic() >= self.deadline:
            raise SourceError('本轮请求或时间预算已用完')

    def _warm_xueqiu(self, uid):
        if self._xueqiu_warmed:
            return
        self._xueqiu_warmed = True
        cookie = _sanitize_cookie(credentials(self.service, 'xueqiu', uid, allow_chrome_fallback=self._xueqiu_chrome_fallback))
        headers = {
            'User-Agent': self.CHROME_UA,
            'Accept': 'text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8',
            'Accept-Language': 'zh-CN,zh;q=0.9,en;q=0.8',
            'Referer': 'https://xueqiu.com/',
        }
        if cookie:
            headers['Cookie'] = cookie
        req = urllib.request.Request('https://xueqiu.com/', headers=headers)
        try:
            with self.opener.open(req, timeout=max(0.5, min(6, self.deadline - time.monotonic()))) as r:
                r.read(2048)
        except Exception:
            pass

    def _ensure_x_guest_token(self, refresh=False):
        if self._x_guest_token and not refresh:
            return self._x_guest_token
        req = urllib.request.Request(
            'https://api.x.com/1.1/guest/activate.json',
            data=b'',
            headers={
                'Authorization': self.X_WEB_BEARER,
                'User-Agent': self.CHROME_UA,
                'Accept': 'application/json',
            },
        )
        try:
            with self.opener.open(req, timeout=max(0.5, min(6, self.deadline - time.monotonic()))) as r:
                data = json.loads(r.read(65536).decode('utf-8', errors='replace'))
            self._x_guest_token = data.get('guest_token')
            return self._x_guest_token
        except Exception as exc:
            raise SourceError('X Guest Token 获取失败') from exc

    def _get_x_cookie(self):
        if not hasattr(self, '_cached_x_cookie'):
            self._cached_x_cookie = _sanitize_cookie(credentials(self.service, 'x'))
        return self._cached_x_cookie

    def x_graphql(self, query_id, operation, variables):
        if not self.X_WEB_BEARER:
            raise SourceError("X 接口未配置，跳过在线查询")
        self.check()
        self.remaining -= 1
        self.calls += 1
        params = urllib.parse.urlencode({
            'variables': json.dumps(variables, separators=(',', ':')),
            'features': json.dumps(self.X_FEATURES, separators=(',', ':')),
        })
        x_cookie = self._get_x_cookie()
        m_ct0 = re.search(r'(?:^|;\s*)ct0=([^;]+)', x_cookie or '')
        has_auth = bool(x_cookie and m_ct0 and 'auth_token=' in (x_cookie or ''))
        for attempt in range(2):
            use_auth = has_auth and attempt == 0
            if use_auth:
                url = f'https://x.com/i/api/graphql/{query_id}/{operation}?{params}'
                headers = {
                    'Authorization': self.X_WEB_BEARER,
                    'Cookie': x_cookie,
                    'x-csrf-token': m_ct0.group(1),
                    'x-twitter-auth-type': 'OAuth2Session',
                    'x-twitter-active-user': 'yes',
                    'User-Agent': self.CHROME_UA,
                    'Accept': 'application/json',
                    'Referer': 'https://x.com/',
                    'Origin': 'https://x.com',
                }
            else:
                url = f'https://api.x.com/graphql/{query_id}/{operation}?{params}'
                gt = self._ensure_x_guest_token(refresh=(attempt > 0))
                headers = {
                    'Authorization': self.X_WEB_BEARER,
                    'x-guest-token': str(gt or ''),
                    'User-Agent': self.CHROME_UA,
                    'Accept': 'application/json',
                    'Referer': 'https://x.com/',
                    'Origin': 'https://x.com',
                }
            try:
                req = urllib.request.Request(url, headers=headers)
                with self.opener.open(req, timeout=max(0.5, min(8, self.deadline - time.monotonic()))) as r:
                    payload = r.read(2_000_001)
                if len(payload) > 2_000_000:
                    raise SourceError('X 响应过大')
                self._last_x_used_auth = bool(use_auth)
                return json.loads(payload)
            except urllib.error.HTTPError as e:
                if e.code in (401, 403, 429) and attempt == 0:
                    continue
                raise SourceError('X HTTP ' + str(e.code) + ' (' + operation + ')') from None
            except (urllib.error.URLError, ValueError, OSError):
                raise SourceError('X 连接超时或返回异常') from None
        raise SourceError('X 接口访问受限')

    def get(self, platform, path, params, uid):
        self.check()
        if platform == 'xueqiu':
            self._warm_xueqiu(uid)
        self.remaining -= 1
        self.calls += 1
        base = 'https://weibo.com' if platform == 'weibo' else 'https://xueqiu.com'
        for attempt in range(2):
            headers = {
                'User-Agent': self.CHROME_UA,
                'Accept': 'application/json, text/plain, */*',
                'Accept-Language': 'zh-CN,zh;q=0.9,en;q=0.8',
                'Referer': base + '/',
            }
            if platform == 'xueqiu':
                headers.update({
                    'Origin': 'https://xueqiu.com',
                    'X-Requested-With': 'XMLHttpRequest',
                    'Sec-Fetch-Dest': 'empty',
                    'Sec-Fetch-Mode': 'cors',
                    'Sec-Fetch-Site': 'same-origin',
                })
            cookie = _sanitize_cookie(
                credentials(
                    self.service,
                    platform,
                    uid,
                    allow_chrome_fallback=(
                        (platform == 'xueqiu' and self._xueqiu_chrome_fallback)
                        or (platform == 'weibo' and self._weibo_chrome_fallback)
                    ),
                )
            )
            if cookie:
                headers['Cookie'] = cookie
            req = urllib.request.Request(base + path + '?' + urllib.parse.urlencode(params), headers=headers)
            try:
                with self.opener.open(req, timeout=max(0.1, min(8, self.deadline - time.monotonic()))) as r:
                    payload = r.read(2_000_001)
                if len(payload) > 2_000_000:
                    raise SourceError('平台响应过大，已停止')
                data = json.loads(payload)
                if (
                    platform == 'weibo'
                    and attempt == 0
                    and not self._weibo_chrome_fallback
                    and (not isinstance(data, dict) or data.get('error_code') or data.get('ok') in (0, -100))
                ):
                    self._weibo_chrome_fallback = True
                    continue
                break
            except urllib.error.HTTPError as e:
                if platform == 'xueqiu' and attempt == 0 and not self._xueqiu_chrome_fallback:
                    self._xueqiu_chrome_fallback = True
                    self._xueqiu_warmed = False
                    self._warm_xueqiu(uid)
                    continue
                if platform == 'weibo' and attempt == 0 and not self._weibo_chrome_fallback:
                    self._weibo_chrome_fallback = True
                    continue
                raise SourceError('平台HTTP ' + str(e.code) + ' (' + path + ')') from None
            except (urllib.error.URLError, ValueError, OSError):
                if platform == 'xueqiu' and attempt == 0 and not self._xueqiu_chrome_fallback:
                    self._xueqiu_chrome_fallback = True
                    self._xueqiu_warmed = False
                    self._warm_xueqiu(uid)
                    continue
                if platform == 'weibo' and attempt == 0 and not self._weibo_chrome_fallback:
                    self._weibo_chrome_fallback = True
                    continue
                raise SourceError('平台超时、连接失败或返回非JSON，需检查登录/访问限制') from None
        if not isinstance(data, dict) or data.get('error_code') or data.get('ok') in (0, -100):
            raise SourceError('平台拒绝访问或登录状态失效')
        return data

    def relations(self, a, direction, page=1, cursor=None):
        platform = a['platform']
        uid = a['uid']
        if platform == 'rss':
            return dict(users=[], next_cursor=0, ended=True, filtered=False, declared_total=0, sort_order='rss', coverage='独立专栏无关注列表')
        if platform == 'x':
            if direction != 'following' or page > 1:
                return dict(users=[], next_cursor=0, ended=True, filtered=False, declared_total=0, sort_order='x_following', coverage='X关注列表第1页')
            x_uid = a.get('x_user_id')
            if not x_uid:
                try:
                    prof = self.x_graphql('NimuplG1OB7Fd2btCLdBOw', 'UserByScreenName', {'screen_name': uid, 'withSafetyModeUserFields': True})
                    x_uid = (((prof.get('data') or {}).get('user') or {}).get('result') or {}).get('rest_id')
                    if x_uid:
                        a['x_user_id'] = str(x_uid)
                except Exception:
                    x_uid = None
            if not x_uid:
                return dict(users=[], next_cursor=0, ended=True, filtered=False, declared_total=0, sort_order='x_following', coverage='X账号未解析rest_id')
            raw = self.x_graphql('eWTmcJY3EMh-dxIR7CYTKw', 'Following', {'userId': str(x_uid), 'count': 50, 'includePromotedContent': False})
            instructions = ((((raw.get('data') or {}).get('user') or {}).get('result') or {}).get('timeline') or {}).get('timeline', {}).get('instructions', [])
            users = []
            for inst in instructions:
                for entry in inst.get('entries', []):
                    u = (((entry.get('content') or {}).get('itemContent') or {}).get('user_results') or {}).get('result') or {}
                    leg = u.get('legacy') or {}
                    sn = leg.get('screen_name')
                    if sn:
                        try:
                            users.append(
                                dict(
                                    identity('x', sn, leg.get('name') or sn),
                                    description=clean(leg.get('description'))[:500],
                                    x_user_id=str(u.get('rest_id') or ''),
                                )
                            )
                        except ValueError:
                            pass
            return dict(
                users=users,
                next_cursor=0,
                ended=True,
                filtered=False,
                declared_total=len(users),
                sort_order='x_following',
                coverage='X已登录Following列表',
            )
        if platform == 'weibo':
            params = dict(uid=uid, page=page, count=20)
            if cursor is not None:
                params['cursor'] = cursor
            path = '/ajax/friendships/friends'
            if direction == 'follower':
                params['relate'] = 'fans'
            data = self.get(platform, path, params, uid)
            field = 'users'
        else:
            if direction == 'following':
                # /friendships/friends.json?uid=...&pageNo=...&size=20 returns full friends list on Xueqiu.
                path = '/friendships/friends.json'
                params = dict(uid=uid, user_id=uid, pageNo=page, page=page, size=20, count=20)
                try:
                    data = self.get(platform, path, params, uid)
                except SourceError:
                    path = '/friendships/groups/members.json'
                    params = dict(uid=uid, page=page, gid=0)
                    data = self.get(platform, path, params, uid)
                field = 'friends' if isinstance(data.get('friends'), list) else 'users'
            else:
                path = '/friendships/followers.json'
                params = dict(uid=uid, user_id=uid, pageNo=page, size=20)
                data = self.get(platform, path, params, uid)
                field = 'followers' if isinstance(data.get('followers'), list) else 'users'

        rows = data.get(field)
        if not isinstance(rows, list):
            raise SourceError('关系列表结构不受支持')
        users = []
        for r in rows:
            if isinstance(r, dict):
                try:
                    item = dict(
                        identity(
                            platform,
                            r.get('idstr') or r.get('id') or r.get('user_id'),
                            r.get('screen_name') or r.get('name'),
                        ),
                        description=clean(r.get('description'))[:500],
                    )
                    verified_reason = clean(r.get('verified_reason') or r.get('verified_description'))[:200]
                    if verified_reason:
                        item['verified_reason'] = verified_reason
                    users.append(item)
                except ValueError:
                    pass
        if rows and not users:
            raise SourceError('关系列表返回账号ID无法验证')
        filtered = any(data.get(k) for k in ['has_filtered_attentions', 'has_filtered_fans', 'anonymous_count'])
        max_page = data.get('maxPage')
        next_cursor = data.get('next_cursor')
        ended = not rows or next_cursor in (0, '0') or (isinstance(max_page, int) and page >= max_page)
        total = data.get('total_number') or data.get('count')
        return dict(
            users=users,
            next_cursor=next_cursor,
            ended=ended,
            filtered=filtered,
            declared_total=total,
            sort_order=str(data.get('sort_type') or '平台排序未说明'),
            coverage='部分可见' if filtered else '完整性未经平台证明',
        )

    def _x_rss_posts(self, a):
        import xml.etree.ElementTree as ET
        rss_url = a.get('rss_url')
        if not rss_url:
            for item in DEFAULT_X_RESEARCHERS + DEFAULT_RSS_RESEARCHERS:
                if item['uid'].lower() == a['uid'].lower():
                    rss_url = item.get('rss_url')
                    break
        if not rss_url:
            return []
        self.check()
        self.remaining -= 1
        self.calls += 1
        req = urllib.request.Request(rss_url, headers={'User-Agent': self.CHROME_UA, 'Accept': 'application/rss+xml, application/atom+xml, application/xml, text/xml'})
        try:
            with self.opener.open(req, timeout=max(0.5, min(10, self.deadline - time.monotonic()))) as r:
                xml_bytes = r.read(2_500_000)
            root = ET.fromstring(xml_bytes)
        except Exception:
            return []
        ns = {
            'content': 'http://purl.org/rss/1.0/modules/content/',
            'atom': 'http://www.w3.org/2005/Atom',
        }
        posts = []
        items = root.findall('.//item')[:25]
        is_atom = False
        if not items:
            items = root.findall('.//{http://www.w3.org/2005/Atom}entry')[:25]
            is_atom = bool(items)
        for idx, item in enumerate(items):
            if is_atom:
                title = clean(item.findtext('{http://www.w3.org/2005/Atom}title') or '')
                link_el = item.find('{http://www.w3.org/2005/Atom}link')
                link = (link_el.attrib.get('href') if link_el is not None else '') or ''
                pub = (
                    item.findtext('{http://www.w3.org/2005/Atom}published')
                    or item.findtext('{http://www.w3.org/2005/Atom}updated')
                    or ''
                )
                body = clean(
                    item.findtext('{http://www.w3.org/2005/Atom}content')
                    or item.findtext('{http://www.w3.org/2005/Atom}summary')
                    or ''
                )
            else:
                title = clean(item.findtext('title') or '')
                link = (item.findtext('link') or '').strip()
                pub = item.findtext('pubDate') or ''
                encoded = item.findtext('content:encoded', default='', namespaces=ns)
                desc = item.findtext('description') or ''
                body = clean(encoded or desc)
            full_text = (title + '。' + body) if title and title not in body else (body or title)
            full_text = _strip_rss_boilerplate(full_text)
            if len(full_text) < 80:
                continue
            pid = re.sub(r'[^A-Za-z0-9_-]', '', link.rstrip('/').split('/')[-1])[:60] or ('rss_' + str(idx))
            created = date_iso(pub)
            if not created:
                continue
            posts.append(
                dict(
                    post_id='rss_' + pid,
                    author_key=a['key'],
                    text=full_text[:20000],
                    url=link if link.startswith(('https://', 'http://')) else a['url'],
                    created_at=created,
                    is_repost=False,
                    truncated=False,
                    observed_at=datetime.now(timezone.utc).isoformat(),
                )
            )
        return posts

    def _x_timeline(self, a, page=1):
        if not hasattr(self, '_x_cursors'):
            self._x_cursors = {}
        rss_posts = self._x_rss_posts(a) if page == 1 else []
        x_uid = a.get('x_user_id')
        if not x_uid:
            try:
                prof = self.x_graphql(
                    'NimuplG1OB7Fd2btCLdBOw',
                    'UserByScreenName',
                    {'screen_name': a['uid'], 'withSafetyModeUserFields': True},
                )
                u_res = ((prof.get('data') or {}).get('user') or {}).get('result') or {}
                x_uid = u_res.get('rest_id')
                leg = u_res.get('legacy') or {}
                if leg.get('description') and not a.get('description'):
                    a['description'] = clean(leg.get('description'))[:500]
                if leg.get('name') and a.get('name') == a.get('uid'):
                    a['name'] = clean(leg.get('name'))[:100]
                if x_uid:
                    a['x_user_id'] = str(x_uid)
            except SourceError:
                if rss_posts:
                    return rss_posts
                raise
        if not x_uid:
            if rss_posts:
                return rss_posts
            raise SourceError('无法解析 X 账号数字 rest_id')

        variables = {
            'userId': str(x_uid),
            'count': 50,
            'includePromotedContent': False,
            'withQuickPromoteEligibilityTweetFields': True,
            'withVoice': True,
            'withV2Timeline': True,
        }
        if page > 1:
            cur = self._x_cursors.get(a['key'])
            if not cur:
                return []
            variables['cursor'] = cur

        try:
            raw = self.x_graphql(
                'V1ze5q3ijDS1VeLwLY0m7g',
                'UserTweets',
                variables,
            )
            a['_last_fetch_used_x_auth'] = bool(self._last_x_used_auth) or bool(rss_posts)
        except SourceError:
            if rss_posts:
                a['_last_fetch_used_x_auth'] = True
                return rss_posts
            raise
        instructions = (
            (((raw.get('data') or {}).get('user') or {}).get('result') or {})
            .get('timeline_v2', {})
            .get('timeline', {})
            .get('instructions', [])
        )
        raw_tweets = []
        bottom_cursor = None
        for inst in instructions:
            for entry in inst.get('entries', []):
                eid = str(entry.get('entryId') or '')
                content = entry.get('content') or {}
                if eid.startswith('cursor-bottom-'):
                    bottom_cursor = content.get('value') or bottom_cursor
                    continue
                if eid.startswith('who-to-follow-'):
                    for it in content.get('items') or []:
                        u_node = (((it.get('item') or {}).get('itemContent') or {}).get('user_results') or {}).get('result') or {}
                        u_leg = u_node.get('legacy') or {}
                        u_sn = u_leg.get('screen_name')
                        if u_sn and u_sn.lower() != a['uid'].lower():
                            try:
                                cand = dict(
                                    identity('x', u_sn, u_leg.get('name') or u_sn),
                                    description=clean(u_leg.get('description'))[:500],
                                    x_user_id=str(u_node.get('rest_id') or ''),
                                )
                                self.harvested_authors.append((cand, a['key'], a['url']))
                            except ValueError:
                                pass
                    continue

                item_contents = []
                if content.get('itemContent'):
                    item_contents.append(content['itemContent'])
                for it in content.get('items') or []:
                    ic = (it.get('item') or {}).get('itemContent')
                    if ic:
                        item_contents.append(ic)

                for ic in item_contents:
                    res = (ic.get('tweet_results') or {}).get('result') or {}
                    if res.get('__typename') == 'TweetWithVisibilityResults':
                        res = res.get('tweet') or {}
                    legacy = res.get('legacy') or {}
                    pid = legacy.get('id_str') or res.get('rest_id')
                    if not pid:
                        continue
                    author_id_str = str(legacy.get('user_id_str') or (((res.get('core') or {}).get('user_results') or {}).get('result') or {}).get('rest_id') or '')
                    if author_id_str and str(x_uid) and author_id_str != str(x_uid):
                        continue
                    note = (((res.get('note_tweet') or {}).get('note_tweet_results') or {}).get('result') or {}).get('text')
                    full_text = note or legacy.get('full_text') or ''
                    is_rt = full_text.startswith('RT @') or bool(legacy.get('retweeted_status_result'))

                    q_res = (res.get('quoted_status_result') or {}).get('result') or {}
                    if q_res.get('__typename') == 'TweetWithVisibilityResults':
                        q_res = q_res.get('tweet') or {}
                    q_legacy = q_res.get('legacy') or {}
                    q_text = clean(q_legacy.get('full_text') or '')
                    if not is_rt and q_text and len(clean(full_text)) >= 25:
                        full_text = full_text + ' [引用背景: ' + q_text[:260] + ']'

                    for q_node in (
                        q_res,
                        ((legacy.get('retweeted_status_result') or {}).get('result') or {}),
                    ):
                        if q_node.get('__typename') == 'TweetWithVisibilityResults':
                            q_node = q_node.get('tweet') or {}
                        q_user = (((q_node.get('core') or {}).get('user_results') or {}).get('result') or {})
                        q_leg = q_user.get('legacy') or {}
                        q_screen = q_leg.get('screen_name')
                        if q_screen and q_screen.lower() != a['uid'].lower():
                            try:
                                cand = dict(
                                    identity('x', q_screen, q_leg.get('name') or q_screen),
                                    description=clean(q_leg.get('description'))[:500],
                                    x_user_id=str(q_user.get('rest_id') or ''),
                                )
                                self.harvested_authors.append((cand, a['key'], 'https://x.com/' + a['uid'] + '/status/' + str(pid)))
                            except ValueError:
                                pass

                    conv_id = str(legacy.get('conversation_id_str') or pid)
                    raw_tweets.append((conv_id, str(pid), full_text, legacy.get('created_at'), is_rt))

        # Thread stitching: merge self-threads sharing conversation_id_str into single cohesive posts
        conv_groups = {}
        repost_items = []
        for conv_id, pid, txt, c_at, is_rt in raw_tweets:
            if is_rt:
                repost_items.append((pid, txt, c_at, True))
            else:
                conv_groups.setdefault(conv_id, []).append((pid, txt, c_at))

        posts = list(rss_posts)
        for conv_id, items in conv_groups.items():
            items.sort(key=lambda x: x[0])
            head_pid, _, head_created = items[0]
            stitched_text = ' '.join(clean(x[1]) for x in items if clean(x[1]))
            row = dict(
                post_id=str(head_pid),
                owner_uid=a['uid'],
                text_raw=stitched_text,
                created_at=head_created,
                is_repost=False,
            )
            post = normalize_post(row, a)
            if post and post['text']:
                posts.append(post)
        for pid, txt, c_at, is_rt in repost_items:
            row = dict(post_id=str(pid), owner_uid=a['uid'], text_raw=txt, created_at=c_at, is_repost=True)
            post = normalize_post(row, a)
            if post and post['text']:
                posts.append(post)
        if bottom_cursor:
            self._x_cursors[a['key']] = bottom_cursor
        return posts

    def timeline(self, a, page=1):
        if a['platform'] == 'rss':
            return self._x_rss_posts(a) if page == 1 else []
        if a['platform'] == 'x':
            if page > 5:
                return []
            return self._x_timeline(a, page=page)
        if a['platform'] == 'weibo':
            d = self.get('weibo', '/ajax/statuses/mymblog', dict(uid=a['uid'], page=page, feature=0), a['uid'])
            rows = d.get('data', {}).get('list')
        else:
            d = self.get('xueqiu', '/statuses/user_timeline.json', dict(user_id=a['uid'], page=page, count=20), a['uid'])
            rows = d.get('list') or d.get('statuses')
        if not isinstance(rows, list):
            raise SourceError('文章列表结构不受支持或不可访问')
        posts = []
        extended = 0
        for row in rows:
            if not isinstance(row, dict):
                continue
            row = dict(row)
            # Zero-cost harvesting of reposted/quoted original authors
            rt = (
                row.get('retweeted_status')
                if isinstance(row.get('retweeted_status'), dict)
                else (row.get('quoted_status') if isinstance(row.get('quoted_status'), dict) else row.get('origin_status'))
            )
            rt_user = rt.get('user') if isinstance(rt, dict) and isinstance(rt.get('user'), dict) else None
            if rt_user:
                rt_uid = rt_user.get('idstr') or rt_user.get('id') or rt_user.get('user_id')
                if rt_uid and str(rt_uid) != a['uid']:
                    try:
                        cand = dict(
                            identity(a['platform'], str(rt_uid), rt_user.get('screen_name') or rt_user.get('name')),
                            description=clean(rt_user.get('description'))[:500],
                        )
                        v_reason = clean(rt_user.get('verified_reason') or rt_user.get('verified_description'))[:200]
                        if v_reason:
                            cand['verified_reason'] = v_reason
                        self.harvested_authors.append((cand, a['key'], a['url']))
                    except ValueError:
                        pass
            if a['platform'] == 'weibo' and row.get('isLongText') and not row.get('text_raw') and extended < 2:
                extended += 1
                try:
                    full = self.get('weibo', '/ajax/statuses/longtext', dict(id=row.get('idstr') or row.get('id')), a['uid'])
                    text = full.get('data', {}).get('longTextContent')
                    if isinstance(text, str) and text:
                        row['text_raw'] = text
                except SourceError:
                    pass
            post = normalize_post(row, a)
            if post and post['text']:
                posts.append(post)
        return posts

    def symbol_topic_authors(self, symbols=('SH000300', 'SH510300', 'HK00700', 'SH600519'), count=20, extra_queries=0):
        """Recall deep Xueqiu researchers via expanded category column streams + multi-page vertical user search."""
        found = {}
        # 1. Xueqiu category column streams (-1: 热门专栏, 105: 沪深, 102: 美股, 104: 港股, 111: 基金, 113: 债基/可转债, 110: 商品/黄金)
        for cat, cat_label in [
            (-1, '雪球专栏'), (105, '雪球沪深'), (102, '雪球美股'),
            (104, '雪球港股'), (111, '雪球基金'), (113, '雪球债券'), (110, '雪球商品'),
        ]:
            if self.remaining <= 6:
                break
            try:
                data = self.get(
                    'xueqiu',
                    '/v4/statuses/public_timeline_by_category.json',
                    dict(since_id=-1, max_id=-1, count=count, category=cat),
                    '0',
                )
            except SourceError:
                continue
            for item in data.get('list') or []:
                if not isinstance(item, dict):
                    continue
                try:
                    node = json.loads(item['data']) if isinstance(item.get('data'), str) else item
                except ValueError:
                    continue
                u = node.get('user') if isinstance(node.get('user'), dict) else {}
                uid = u.get('id') or node.get('user_id')
                if not uid:
                    continue
                text = clean((str(node.get('title') or '') + ' ' + str(node.get('description') or node.get('text') or '')))
                try:
                    cand = dict(
                        identity('xueqiu', str(uid), u.get('screen_name') or u.get('name')),
                        description=clean(u.get('description'))[:500],
                    )
                    v_desc = clean(u.get('verified_description'))[:200]
                    if v_desc:
                        cand['verified_reason'] = v_desc
                except ValueError:
                    continue
                pid = str(node.get('id') or '')
                post_url = ('https://xueqiu.com/' + str(uid) + '/' + pid) if pid else cand['url']
                found[cand['key']] = (cand, cat_label, post_url, text + ' ' + cand.get('description', ''))

        # 2. Xueqiu vertical researcher search (/query/v1/search/user.json) with rotating pages 1-3
        day_offset = datetime.now(timezone.utc).timetuple().tm_yday
        q_count = min(len(XUEQIU_RESEARCH_QUERIES), 8 + max(0, int(extra_queries)))
        search_page = (day_offset % 3) + 1
        queries = [
            XUEQIU_RESEARCH_QUERIES[(day_offset * 5 + i) % len(XUEQIU_RESEARCH_QUERIES)]
            for i in range(q_count)
        ]
        for q in queries:
            if self.remaining <= 6:
                break
            try:
                data = self.get('xueqiu', '/query/v1/search/user.json', dict(q=q, page=search_page, count=15), '0')
            except SourceError:
                continue
            for u in data.get('list') or []:
                if not isinstance(u, dict):
                    continue
                uid = u.get('id')
                if not uid or int(u.get('status_count') or 0) < 40:
                    continue
                desc = clean(u.get('description'))[:500]
                v_desc = clean(u.get('verified_description'))[:200]
                try:
                    cand = dict(identity('xueqiu', str(uid), u.get('screen_name') or u.get('name')), description=desc)
                    if v_desc:
                        cand['verified_reason'] = v_desc
                except ValueError:
                    continue
                found[cand['key']] = (cand, '雪球投研搜索:' + q, cand['url'], q + ' ' + desc + ' ' + v_desc)
        return list(found.values())

    def weibo_topic_authors(self, extra_queries=0):
        """Recall vertical finance researchers on Weibo via /ajax/side/search."""
        found = {}
        day_offset = datetime.now(timezone.utc).timetuple().tm_yday
        q_count = min(len(WEIBO_RESEARCH_QUERIES), 6 + max(0, int(extra_queries)))
        queries = [
            WEIBO_RESEARCH_QUERIES[(day_offset * 3 + i) % len(WEIBO_RESEARCH_QUERIES)]
            for i in range(q_count)
        ]
        for q in queries:
            if self.remaining <= 6:
                break
            try:
                data = self.get('weibo', '/ajax/side/search', dict(q=q), '0')
            except SourceError:
                continue
            users = (data.get('data') or {}).get('users') or []
            if not isinstance(users, list):
                continue
            for u in users:
                if not isinstance(u, dict):
                    continue
                uid = u.get('id') or u.get('idstr')
                if not uid:
                    continue
                desc = clean(u.get('description') or u.get('desc1') or u.get('desc2'))[:500]
                v_reason = clean(u.get('verified_reason'))[:200]
                try:
                    cand = dict(identity('weibo', str(uid), u.get('screen_name') or u.get('name')), description=desc)
                    if v_reason:
                        cand['verified_reason'] = v_reason
                except ValueError:
                    continue
                found[cand['key']] = (cand, '微博投研搜索:' + q, cand['url'], q + ' ' + desc + ' ' + v_reason)
        return list(found.values())

    def x_topic_authors(self, extra_queries=0):
        """Recall curated global macro, valuation & US equity researchers on X + live authenticated X search."""
        found = {}
        for item in DEFAULT_X_RESEARCHERS:
            cand = dict(
                identity('x', item['uid'], item['name']),
                description=item['description'],
                rss_url=item.get('rss_url'),
            )
            found[cand['key']] = (cand, 'X全球宏观与美股投研池', cand['url'], item['description'])

        x_cookie = self._get_x_cookie()
        m_ct0 = re.search(r'(?:^|;\s*)ct0=([^;]+)', x_cookie or '')
        if self.X_WEB_BEARER and x_cookie and 'auth_token=' in x_cookie:
            day_offset = datetime.now(timezone.utc).timetuple().tm_yday
            q_count = min(len(X_RESEARCH_QUERIES), 8 + max(0, int(extra_queries)))
            queries = [
                X_RESEARCH_QUERIES[(day_offset * 5 + i) % len(X_RESEARCH_QUERIES)]
                for i in range(q_count)
            ]
            headers = {
                'Authorization': self.X_WEB_BEARER,
                'Cookie': x_cookie,
                'x-csrf-token': m_ct0.group(1),
                'x-twitter-auth-type': 'OAuth2Session',
                'x-twitter-active-user': 'yes',
                'User-Agent': self.CHROME_UA,
                'Accept': 'application/json',
                'Referer': 'https://x.com/',
            }
            for q in queries:
                if self.remaining <= 6:
                    break
                try:
                    self.check()
                    self.remaining -= 1
                    self.calls += 1
                    url = 'https://x.com/i/api/1.1/search/typeahead.json?' + urllib.parse.urlencode(
                        {'q': q, 'src': 'search_box', 'result_type': 'users'}
                    )
                    with self.opener.open(urllib.request.Request(url, headers=headers), timeout=5) as r:
                        data = json.loads(r.read(500_000).decode('utf-8', errors='replace'))
                    for u in (data.get('users') or [])[:10]:
                        sn = u.get('screen_name')
                        if not sn:
                            continue
                        cand = dict(
                            identity('x', sn, u.get('name') or sn),
                            description=clean(u.get('description') or q)[:500],
                            x_user_id=str(u.get('id_str') or u.get('id') or ''),
                        )
                        if cand['key'] not in found:
                            found[cand['key']] = (cand, 'X投研搜索:' + q, cand['url'], q + ' ' + cand['description'])
                except Exception:
                    continue
        return list(found.values())

    def rss_topic_authors(self, extra_pages=0):
        """Recall non-social-media institutional memos, independent research blogs & live Substack Finance leaderboard."""
        found = {}
        existing_rss_urls = {str(item.get('rss_url') or '').rstrip('/').lower() for item in DEFAULT_X_RESEARCHERS if item.get('rss_url')}
        for item in DEFAULT_RSS_RESEARCHERS:
            cand = dict(
                identity('rss', item['uid'], item['name'], url=item.get('url')),
                description=item['description'],
                rss_url=item['rss_url'],
            )
            existing_rss_urls.add(item['rss_url'].rstrip('/').lower())
            found[cand['key']] = (cand, '非社媒独立投研专栏池', cand['url'], item['description'])

        # Dynamically discover top Finance newsletters via public Substack Finance leaderboard API (no login needed)
        day_offset = datetime.now(timezone.utc).timetuple().tm_yday
        page_count = min(6, 2 + max(0, int(extra_pages)))
        for idx in range(page_count):
            if self.remaining <= 6:
                break
            pg = (day_offset * 2 + idx) % 10
            try:
                self.check()
                self.remaining -= 1
                self.calls += 1
                url = 'https://substack.com/api/v1/category/public/153/top?page=%d' % pg
                req = urllib.request.Request(url, headers={'User-Agent': self.CHROME_UA, 'Accept': 'application/json'})
                with self.opener.open(req, timeout=max(0.5, min(10, self.deadline - time.monotonic()))) as r:
                    data = json.loads(r.read(4_000_000).decode('utf-8', errors='replace'))
            except Exception:
                continue
            for pub in (data.get('publications') or [])[:25]:
                if not isinstance(pub, dict):
                    continue
                sub = str(pub.get('subdomain') or '').strip().lower()
                custom = str(pub.get('custom_domain') or '').strip().lower().rstrip('/')
                if not sub:
                    continue
                base_url = ('https://' + custom) if custom else ('https://' + sub + '.substack.com')
                rss_url = base_url + '/feed'
                if rss_url.rstrip('/').lower() in existing_rss_urls:
                    continue
                name = clean(pub.get('name') or sub)[:100]
                desc = clean(pub.get('hero_text') or pub.get('description') or '')[:500]
                try:
                    cand = dict(
                        identity('rss', sub, name, url=base_url),
                        description=desc,
                        rss_url=rss_url,
                    )
                except ValueError:
                    continue
                if cand['key'] not in found:
                    found[cand['key']] = (cand, 'Substack金融专栏榜:P%d' % (pg + 1), base_url, name + ' ' + desc)
        return list(found.values())
