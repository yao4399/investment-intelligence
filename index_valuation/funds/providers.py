"""Public HTML adapters; aggregate observations never become user-channel quotes."""
import hashlib
import json
import re
import urllib.request
import subprocess
import tempfile
import time
from datetime import datetime, timezone
from html.parser import HTMLParser
from pathlib import Path
from urllib.parse import urljoin
from delivery_outbox import atomic_write_text, atomic_write_bytes
from .fees import amount_tiers

PARSER_VERSION = 'public-html-v6'
MAX_BYTES = 2_000_000


class Text(HTMLParser):
    def __init__(self):
        super().__init__(); self.parts = []
    def handle_data(self, data):
        if data.strip(): self.parts.append(data.strip())


def plain(html):
    parser = Text()
    parser.feed(re.sub(r'<(script|style)\b[^>]*>.*?</\1>', '', html, flags=re.S | re.I))
    return '\n'.join(parser.parts)


def section(html, start, end):
    match = re.search(r'id=["\']' + start + r'["\']', html)
    if not match: raise ValueError('missing section: ' + start)
    stop = re.search(r'id=["\']' + end + r'["\']', html[match.end():])
    return html[match.end():match.end()+stop.start()] if stop else html[match.end():]


def table_rows(html):
    return [[plain(cell) for cell in re.findall(r'<t[dh]\b[^>]*>(.*?)</t[dh]>', row, re.S | re.I)]
            for row in re.findall(r'<tr\b[^>]*>(.*?)</tr>', html, re.S | re.I)]


def field(text, label):
    match = re.search(r'(?:^|\n)' + re.escape(label) + r'\n([^\n]+)', text)
    return match.group(1) if match else None


def pct(text, label):
    value = field(text, label)
    match = re.fullmatch(r'(\d+(?:\.\d+)?)%(?:（每年）)?', value or '')
    return float(match.group(1)) if match else None


def parse_eastmoney(html, fund):
    title = re.search(r'<title>(.*?)</title>', html, re.S | re.I)
    if not title or '(' + fund['code'] + ')' not in title.group(1) or '基金费率' not in title.group(1):
        raise ValueError('unexpected fund identity/page schema')
    text = plain(html)
    if '运作费用' not in text or (fund['instrument'] != 'etf' and '申购与赎回金额' not in text):
        raise ValueError('missing fee/transaction sections')
    ops = text[text.index('运作费用'):]
    tables = table_rows(html)
    purchase, redemption = [], []
    # Keep the entire applicable amount/holding-period table, not one headline discount.
    for match in re.finditer(r'<h4\b[^>]*>(.*?)</h4>(.*?)(?=<h4|$)', html, re.S | re.I):
        heading = plain(match.group(1))
        rows = table_rows(match.group(2).split('</table>')[0] + '</table>')
        if heading.startswith('申购费率'): purchase = rows
        if heading.startswith('赎回费率'): redemption = rows
    if not purchase:
        # Schema with h3 headers is common; preserve text rather than inventing tiers.
        start = ops.find('\n申购费率\n')
        end = ops.find('\n赎回费率\n', max(start, 0))
        purchase_text = ops[start:end].split('友情提示')[0].strip() if start >= 0 and end > start else None
    else: purchase_text = '；'.join(' / '.join(r) for r in purchase)
    start = ops.find('\n赎回费率\n')
    redemption_text = ops[start:].split('友情提示')[0].strip() if start >= 0 else None
    transaction = text[text.index('交易状态\n申购状态'):] if '交易状态\n申购状态' in text else ''
    status = field(transaction, '申购状态')
    if fund['instrument'] != 'etf' and status not in {'限大额', '暂停申购', '开放申购'}: raise ValueError('unknown subscription status schema')
    if fund['instrument'] == 'etf':
        status, purchase_text, redemption_text = '场内交易状态未知（一级申赎信息不适用）', None, None
    return dict(provider='eastmoney', scope='天天基金公开交叉参考，非用户所选渠道',
                status_observed=status, subscription_status='unknown',
                sip_observed=field(text, '定投状态'),
                daily_limit_observed=field(text, '日累计申购限额') if fund['instrument'] != 'etf' else None,
                first_minimum_observed=field(text, '首次购买'), additional_minimum_observed=field(text, '追加购买'),
                purchase_fee_text=purchase_text, redemption_fee_text=redemption_text,
                original_purchase_tiers=amount_tiers(purchase) if fund['instrument'] != 'etf' else [],
                management_pct=pct(ops, '管理费率'), custody_pct=pct(ops, '托管费率'), sales_service_pct=pct(ops, '销售服务费率'),
                coverage_complete=False, source_as_of=None,
                warning='页面未提供交易规则更新时间，公告覆盖不完整；仅最后观察值，不能证明今日可买或渠道适用')


def parse_identity(html, fund):
    title = re.search(r'<title>(.*?)</title>', html, re.S | re.I)
    if not title or '(' + fund['code'] + ')' not in title.group(1):
        raise ValueError('identity page does not match fund code')
    fields = {}
    for row in table_rows(html):
        for i in range(0, len(row)-1, 2): fields[row[i]] = row[i+1]
    target = fields.get('跟踪标的', '').replace('(价格)', '').replace('（价格）', '')
    if target != fund['tracking_index'] or '增强' in fields.get('基金全称',''):
        raise ValueError('tracking index/strategy changed; mapping requires review')
    return {'full_name': fields.get('基金全称'), 'tracking_index': target, 'share_class': fund['share_class'], 'currency': fund['currency']}


def parse_cmf(html, fund):
    header = section(html, 'detailItemIntro', 'detailItemManager')
    text = plain(header)
    if field(text, '基金代码') != fund['code'] or fund['tracking_index'] not in text:
        raise ValueError('manager identity/index mismatch')
    fees = plain(section(html, 'detailItemRate', 'detailItemHoldings'))
    if '申购费率' not in fees or '运作费用' not in fees: raise ValueError('fee schema changed')
    buy = fees.split('赎回费率')[0].split('申购费率', 1)[-1].strip()
    sell = fees.split('赎回费率', 1)[1].split('运作费用')[0].strip()
    notice_html = section(html, 'detailItemNotice', 'detailItemSalesPoint')
    notices = []
    for href, body in re.findall(r'<a[^>]+href="([^"]+)"[^>]*>(.*?)</a>', notice_html, re.S):
        if 'notice' in href.lower():
            notices.append({'url': urljoin('https://static.cmfchina.com/', href), 'title': plain(body)})
    return dict(provider='cmf', scope='招商基金官网公开规则，非招商银行优惠',
                full_name=field(text, '基金全称'), purchase_fee_text=buy, redemption_fee_text=sell,
                management_pct=pct(fees, '管理费率'), custody_pct=pct(fees, '托管费率'), sales_service_pct=pct(fees, '销售服务费'),
                status_observed='限额，须查最新公告' if '本基金设有申购上限' in html else '未知',
                subscription_status='unknown', daily_limit_observed=None,
                coverage_complete=False, source_as_of=None, notices=notices,
                warning='产品页不能证明完整当期申购规则，当前额度与下一开放日待核实')


def parse_efunds(html, fund):
    """Manager fee schedule is an independent fallback for Eastmoney rates.

    Its calendar and current limit are not a complete notice audit, so this
    adapter deliberately leaves purchase status and quota unverified.
    """
    text = plain(html)
    if field(text, '基金代码:') != fund['code'] or fund['tracking_index'] not in text:
        raise ValueError('manager identity/index mismatch')
    fee_start = text.find('\n费率结构\n申购费率\n')
    fee_end = text.find('\n资产组合\n', fee_start)
    if fee_start < 0 or fee_end <= fee_start:
        raise ValueError('manager fee schema changed')
    fee_text = text[fee_start:fee_end]
    purchase = fee_text.split('\n申购费率\n', 1)[1].split('\n赎回费率\n', 1)[0].strip()
    redemption = fee_text.split('\n赎回费率\n', 1)[1].split('\n管理费、托管费、销售服务费\n', 1)[0].strip()
    def annual(label):
        match = re.search(r'\n' + re.escape(label) + r'\n(\d+(?:\.\d+)?)%', fee_text)
        return float(match.group(1)) if match else None
    return dict(provider='efunds', scope='易方达基金官网公开费率，非支付宝/招行/券商优惠',
                full_name=field(text, '基金名称:'), purchase_fee_text=purchase,
                redemption_fee_text=redemption, original_purchase_tiers=[],
                management_pct=annual('管理费'), custody_pct=annual('托管费'),
                sales_service_pct=annual('销售服务费'),
                status_observed='未知，须查最新公告', subscription_status='unknown',
                daily_limit_observed=None, coverage_complete=False, source_as_of=None,
                sales_agencies=['cmb'] if '招商银行股份有限公司' in html.split('销售机构', 1)[-1] else [],
                warning='管理人费率表未完成当期公告覆盖；申购状态和额度不可由费率页面推断')


def parse_chinaamc(html, fund):
    text = plain(html)
    if fund['name'] not in text or '基金代码：' + fund['code'] not in text:
        raise ValueError('manager identity mismatch')
    start, end = text.find('\n申购费率\n收费方式\n'), text.find('\n基金工具\n')
    if start < 0 or end <= start:
        raise ValueError('manager fee schema changed')
    fee = text[start:end]
    purchase = fee.split('\n申购费率\n', 1)[1].split('\n基金赎回费率\n', 1)[0].strip()
    redemption = fee.split('\n基金赎回费率\n', 1)[1].split('\n基金运作费\n', 1)[0].strip()
    def annual(label):
        match = re.search(r'\n' + re.escape(label) + r'\n(\d+(?:\.\d+)?)%', fee)
        return float(match.group(1)) if match else None
    if not purchase or annual('基金管理费') is None or annual('基金托管费') is None:
        raise ValueError('manager fee fields missing')
    return dict(provider='chinaamc', scope='华夏基金官网公开费率，非支付宝/招行/券商优惠',
                full_name=fund['name'], purchase_fee_text=purchase,
                redemption_fee_text=redemption, original_purchase_tiers=[],
                management_pct=annual('基金管理费'), custody_pct=annual('基金托管费'),
                sales_service_pct=annual('销售服务费'),
                status_observed='未知，须查最新公告', subscription_status='unknown',
                daily_limit_observed=None, coverage_complete=False, source_as_of=None,
                warning='管理人费率表不证明当期申购状态、额度或用户渠道优惠；需核查最新公告')


def parse_chinaamc_sales(html, fund):
    text = plain(html)
    if fund['name'] not in text or '基金代码：' + fund['code'] not in text:
        raise ValueError('manager sales-list identity mismatch')
    return [channel for channel, agency in [('cmb', '招商银行股份有限公司'),
                                              ('alipay', '蚂蚁（杭州）基金销售有限公司')]
            if agency in text]


def parse_bosera(html, fund):
    """Independent manager fee schedule; live eligibility still needs notices."""
    title = re.search(r'<title>(.*?)</title>', html, re.S | re.I)
    keywords = re.search(r'<meta[^>]+name="keywords"[^>]+content="([^"]+)"', html, re.I)
    text = plain(html)
    share_label = 'A类份额（人民币）:' if fund['share_class'] == 'A' else 'C类份额（人民币）:'
    if (not title or not keywords or fund['code'] not in keywords.group(1) or
            '博时标普500ETF联接' not in title.group(1) or
            fund['share_class'] + '（人民币）' not in title.group(1) or
            share_label + fund['code'] not in text):
        raise ValueError('manager identity/share mismatch')
    start = text.rfind('\n申购费用\n')
    end = text.find('\n投资组合\n', start)
    if start < 0 or end <= start:
        raise ValueError('manager fee schema changed')
    fees = text[start:end]
    purchase = fees.split('\n申购费用\n', 1)[1].split('\n赎回费用\n', 1)[0].strip()
    redemption = fees.split('\n赎回费用\n', 1)[1].split('\n管理费、托管费及销售服务费\n', 1)[0].strip()
    if not purchase or not redemption or pct(fees, '管理费') is None or pct(fees, '托管费') is None:
        raise ValueError('manager fee fields missing')
    return dict(provider='bosera', scope='博时基金官网公开费率，非支付宝/招行/券商优惠',
                full_name=field(text, '基金名称'), purchase_fee_text=purchase,
                redemption_fee_text=redemption, original_purchase_tiers=[],
                management_pct=pct(fees, '管理费'), custody_pct=pct(fees, '托管费'),
                sales_service_pct=pct(fees, '销售服务费'),
                status_observed='未知，须查最新公告', subscription_status='unknown',
                daily_limit_observed=None, coverage_complete=False, source_as_of=None,
                warning='官网费率表不能证明当期申购状态、最新公告覆盖、个人额度或用户渠道优惠')


def parse_99fund(html, fund):
    text = plain(html)
    if fund['name'] not in text or '( 基金代码 ' + fund['code'] + ' )' not in text:
        raise ValueError('manager identity mismatch')
    start = text.find('\n申购/定投前端费率\n')
    end = text.find('\n我知道了\n', start)
    if start < 0 or end <= start:
        raise ValueError('manager fee schema changed')
    fee = text[start:end]
    purchase = fee.split('\n申购/定投前端费率\n', 1)[1].split('\n赎回费率\n', 1)[0].strip()
    redemption = fee.split('\n赎回费率\n', 1)[1].split('\n其他费用\n', 1)[0].strip()
    annual_match = re.search(r'\n其他费用\n管理费\n托管费\n销售服务费\n增值服务费\n' +
                             re.escape(fund['name']) + r'\n([^\n]+)\n([^\n]+)\n([^\n]+)', fee)
    if not annual_match:
        raise ValueError('manager annual fee schema changed')
    def annual(value):
        match = re.fullmatch(r'(\d+(?:\.\d+)?)%', value)
        return float(match.group(1)) if match else None
    return dict(provider='99fund', scope='汇添富基金官网公开费率，非用户渠道优惠',
                full_name=fund['name'], purchase_fee_text=purchase if fund['instrument'] != 'etf' else None,
                redemption_fee_text=redemption if fund['instrument'] != 'etf' else None,
                original_purchase_tiers=[], management_pct=annual(annual_match.group(1)),
                custody_pct=annual(annual_match.group(2)),
                sales_service_pct=annual(annual_match.group(3)),
                status_observed='场内交易状态未知' if fund['instrument'] == 'etf' else '未知，须查最新公告',
                subscription_status='unknown', daily_limit_observed=None,
                coverage_complete=False, source_as_of=None,
                warning='管理人费率页未完成当期公告和销售机构核验；单账号限额页为空不代表不限额')


def parse_10jqka(html, fund):
    """Independent public identity/annual-cost fallback, never a channel quote."""
    title = re.search(r'<title>(.*?)</title>', html, re.S | re.I)
    if not title or '(' + fund['code'] + ')' not in title.group(1):
        raise ValueError('independent source identity mismatch')
    text = plain(html)
    if fund['tracking_index'] not in text and fund['instrument'] != 'etf':
        raise ValueError('independent source tracking index not confirmed')
    def rate(label):
        value = field(text, label)
        match = re.fullmatch(r'(\d+(?:\.\d+)?)%', value or '')
        return float(match.group(1)) if match else None
    max_purchase = field(text, '最高申购费')
    management, custody = rate('管理费'), rate('托管费')
    if management is None and custody is None and not max_purchase:
        raise ValueError('independent source cost fields missing')
    return dict(provider='10jqka', scope='同花顺爱基金公开交叉参考，非用户所选渠道',
                full_name=field(text, '基金全称'),
                purchase_fee_text=('最高申购费 ' + max_purchase + '；非完整费率阶梯') if max_purchase else None,
                redemption_fee_text=None, original_purchase_tiers=[],
                management_pct=management, custody_pct=custody, sales_service_pct=None,
                first_minimum_observed=field(text, '首次最低金额(元)'),
                status_observed='未知，须查最新公告', subscription_status='unknown',
                daily_limit_observed=None, coverage_complete=False, source_as_of=None,
                warning='该来源仅提供基金身份和费用上限等交叉参考；不含完整申购/赎回阶梯、当期额度、渠道优惠或状态')


def fetch(url, evidence_dir, batch_id):
    # curl's wall-clock cap includes DNS, connect and slow streaming bodies.
    with tempfile.TemporaryDirectory(prefix='fund-fetch-') as directory:
        body_path, header_path = Path(directory)/'body', Path(directory)/'headers'
        completed = subprocess.run(['/usr/bin/curl', '--silent', '--show-error', '--fail', '--location',
            '--max-time', '10', '--max-filesize', str(MAX_BYTES), '--proto', '=https',
            '--proto-redir', '=https', '-A', 'Mozilla/5.0 fund-research/1.0',
            '-H', 'Cache-Control: no-cache', '-D', str(header_path), '-o', str(body_path), url],
            check=False, capture_output=True, timeout=11)
        if completed.returncode:
            raise RuntimeError('curl exit %d: %s' %
                               (completed.returncode, completed.stderr.decode('utf-8', errors='replace')[:240].strip()))
        body = body_path.read_bytes()
        if len(body) > MAX_BYTES: raise ValueError('response too large')
        headers = header_path.read_text(errors='replace')
        charset_match = re.search(r'charset=["\']?([\w-]+)', headers, re.I)
        if not charset_match:
            charset_match = re.search(rb'<meta\s+[^>]*charset=["\']?([\w-]+)', body[:4096], re.I)
        charset = charset_match.group(1) if charset_match else 'utf-8'
        if isinstance(charset, bytes): charset = charset.decode('ascii', errors='replace')
        result = dict(url=url, http_headers=headers, http_status=200)
    digest = hashlib.sha256(body).hexdigest()
    path = Path(evidence_dir) / (digest + '.html')
    if not path.exists():
        atomic_write_bytes(path, body)
    result.update(sha256=digest, raw_path=str(path), batch_id=batch_id,
                  fetched_at=datetime.now(timezone.utc).isoformat(), parser_version=PARSER_VERSION,
                  published_at=None, effective_at=None)
    return body.decode(charset, errors='replace'), result


def collect_source(source, funds, root, batch_id):
    """Worker killed by parent at 60s even on DNS/slow-drip/read stalls."""
    from concurrent.futures import ThreadPoolExecutor, as_completed
    root = Path(root)
    def one(fund):
        code = fund['code']
        url = ('https://fundf10.eastmoney.com/jjfl_' + code + '.html' if source == 'eastmoney'
               else 'https://static.cmfchina.com/web/fundDetail/' + code + '/index.html' if source == 'cmf'
               else 'https://www.efunds.com.cn/fund/' + code + '.shtml' if source == 'efunds'
               else 'https://www.chinaamc.com/fund/' + code + '/jijinfeilv.shtml' if source == 'chinaamc'
               else 'https://www.bosera.com/fund/' + code + '.html' if source == 'bosera'
               else 'https://www.99fund.com/main/products/pofund/' + code + '/fundrate.shtml' if source == '99fund'
               else 'https://fund.10jqka.com.cn/pc/' + code + '/interduce.html')
        result = dict(code=code, provider=source, status='failed', url=url)
        for attempt in range(1, 4):
            evidence = None
            try:
                html, evidence = fetch(url, root / 'evidence', batch_id)
                parsed = {'eastmoney': parse_eastmoney, 'cmf': parse_cmf,
                          'efunds': parse_efunds, 'chinaamc': parse_chinaamc,
                          'bosera': parse_bosera, '99fund': parse_99fund,
                          '10jqka': parse_10jqka}[source](html, fund)
                if source == 'eastmoney':
                    identity_html, identity_evidence = fetch('https://fundf10.eastmoney.com/jbgk_' + code + '.html', root / 'evidence', batch_id)
                    parsed['identity'] = parse_identity(identity_html, fund)
                    parsed['identity_evidence'] = identity_evidence
                if source == 'cmf':
                    # Retain latest listed relevant notices as evidence; pagination and
                    # channel coverage are incomplete, so these never assert availability.
                    parsed['notice_evidence'] = []
                    for notice in [n for n in parsed.get('notices', []) if any(t in n['title'] for t in ('申购', '费率', '资料概要', '招募'))][:3]:
                        try:
                            raw, meta = fetch(notice['url'], root / 'evidence', batch_id)
                            parsed['notice_evidence'].append(dict(notice, evidence=meta, text_excerpt=plain(raw)[:14000], coverage_complete=False))
                        except Exception as exc:
                            parsed['notice_evidence'].append(dict(notice, error=type(exc).__name__ + ': ' + str(exc)))
                if source == 'chinaamc':
                    sales_url = 'https://www.chinaamc.com/fund/' + code + '/xiaoshouwangdian.shtml'
                    try:
                        sales_html, sales_evidence = fetch(sales_url, root / 'evidence', batch_id)
                        parsed['sales_agencies'] = parse_chinaamc_sales(sales_html, fund)
                        parsed['sales_evidence'] = sales_evidence
                    except Exception as exc:
                        parsed['sales_agencies'] = []
                        parsed['sales_error'] = type(exc).__name__ + ': ' + str(exc)
                result.update(status='observed', observation=parsed, evidence=evidence, attempts=attempt)
                break
            except ValueError as exc:
                # Schema / identity mismatches are deterministic and non-retryable.
                result.update(error=type(exc).__name__ + ': ' + str(exc), attempts=attempt)
                if evidence: result['evidence'] = evidence
                break
            except Exception as exc:
                result.update(error=type(exc).__name__ + ': ' + str(exc), attempts=attempt)
                if evidence: result['evidence'] = evidence
                if attempt < 3:
                    time.sleep(min(2.0, 0.5 * attempt))
        atomic_write_text(root / 'work' / batch_id / (source + '_' + code + '.json'), json.dumps(result, ensure_ascii=False))
    # This public page throttles short bursts. Keep its own worker sequential;
    # the other independent sources remain concurrent and all keep hard caps.
    with ThreadPoolExecutor(max_workers=1 if source == '10jqka' else 3) as pool:
        futures = [pool.submit(one, fund) for fund in funds]
        for future in as_completed(futures): future.result()
