"""Reviewed identity registry. Identity verification is not purchase availability."""
from ..targets import CN_BROAD_INDICES, CSI_SECTORS, US_INDICES

VERSION = 'fund-registry-v3-20261011'
CHANNELS = {
    'alipay': {'name': '支付宝（销售机构以协议为准）', 'url': 'https://www.alipay.com/', 'reason': '需在登录后基金交易页核实销售机构、费率和额度'},
    'cmb': {'name': '招商银行App', 'url': 'https://fund.cmbchina.com/', 'reason': '公开页面为动态应用，未取得可核验的份额交易字段'},
    'broker_otc': {'name': '券商App场外基金', 'url': None, 'reason': '券商尚未指定；不能推断销售资格或账户折扣'},
    'securities': {'name': '证券账户场内买卖', 'url': None, 'reason': '佣金由账户决定；需核实交易状态、交易单位及折溢价'},
}


def _pair(index, name, codes, source, manager, target):
    return [dict(code=code, name=name + share, full_name=name + share,
                 share_class=share, currency='CNY', instrument='feeder',
                 index_id=index, tracking_index=target, match='exact',
                 identity_source=source, manager_url=manager,
                 reviewed_at='2026-10-07', reviewed_by='Codex：公开管理人/披露文件逐份额核对',
                 review_expiry_condition='基金更名、转型、份额或跟踪指数变更时重新核验',
                 inclusion_reason='普通同指数人民币A/C份额；用于同渠道同金额期限比较，不以额度排序')
            for code, share in zip(codes, ['A', 'C'])]


EF = 'https://vip.efunds.com.cn/'
FUNDS = (
    _pair('CN_CSI300', '易方达沪深300ETF联接', ['110020', '007339'], EF, 'https://www.efunds.com.cn/', '沪深300指数') +
    _pair('CN_CSI500', '易方达中证500ETF联接发起式', ['007028', '007029'], EF, 'https://www.efunds.com.cn/', '中证500指数') +
    _pair('CN_CHINEXT', '易方达创业板ETF联接', ['110026', '004744'], EF, 'https://www.efunds.com.cn/', '创业板指数') +
    _pair('CN_STAR50', '易方达上证科创50联接', ['011608', '011609'], EF, 'https://www.efunds.com.cn/', '上证科创板50成份指数') +
    _pair('CN_CSI1000', '南方中证1000ETF发起联接', ['011860', '011861'],
          'https://www.nffund.com/main/files/2022/09/14/359641369709.pdf', 'https://www.nffund.com/', '中证1000指数') +
    _pair('US_SP500', '博时标普500ETF联接', ['050025', '006075'],
          'https://static.cninfo.com.cn/finalpage/2019-03-29/1205960307.PDF', 'https://www.bosera.com/', '标准普尔500指数') +
    _pair('US_NDX', '招商纳斯达克100ETF发起式联接（QDII）', ['019547', '019548'],
          'https://www.cmfchina.com/upload/20231017/202310171697503022743.pdf', 'https://www.cmfchina.com/', '纳斯达克100指数')
)
FUNDS.append(dict(code='513400', name='鹏华道琼斯工业平均ETF（QDII）', full_name='鹏华道琼斯工业平均交易型开放式指数证券投资基金（QDII）', share_class='ETF', currency='CNY', instrument='etf', index_id='US_DJI', tracking_index='道琼斯工业平均指数', match='exact', identity_source='https://www.phfund.com.cn/fs/uf/ke/file/20240605/20240605103558.pdf', manager_url='https://www.phfund.com.cn/', reviewed_at='2026-10-07', reviewed_by='Codex：管理人产品目录', review_expiry_condition='转型或跟踪指数变更', inclusion_reason='同指数场内路径；不以ETF一级申赎限额充当个人买入额度'))
FUNDS.extend(_pair('CSI_000933', '汇添富中证医药ETF联接', ['007076', '007077'],
    'https://www.99fund.com/main/products/pofund/159929/fundgk.shtml', 'https://www.99fund.com/', '中证医药卫生指数'))
FUNDS.extend(_pair('CSI_000932', '汇添富中证主要消费ETF联接', ['000248', '012857'],
    'https://www.99fund.com/main/index.shtml?web=false', 'https://www.99fund.com/', '中证主要消费指数'))
# A second manager family for the core broad indices and Nasdaq 100 makes the
# maintained pool less dependent on one product's temporary suspension. These
# are separate exact-match share classes, not substitutes for the seven sector
# indices for which an exact product has not been verified.
for index_id, name, codes, target, manager, url_for_code in [
    ('CN_CSI300', '华夏沪深300ETF联接', ['000051', '005658'], '沪深300指数',
     'https://www.chinaamc.com/', lambda code: 'https://www.chinaamc.com/fund/' + code + '/index.shtml'),
    ('CN_CSI500', '南方中证500ETF联接（LOF）', ['160119', '004348'], '中证500指数',
     'https://www.nffund.com/', lambda code: 'https://www.nffund.com/new/personal-financing/detail.html?fundCode=' + code),
    ('CN_CHINEXT', '华夏创业板ETF联接', ['006248', '006249'], '创业板指数',
     'https://www.chinaamc.com/', lambda code: 'https://www.chinaamc.com/fund/' + code + '/index.shtml'),
    ('CN_STAR50', '华夏科创50ETF联接', ['011612', '011613'], '上证科创板50成份指数',
     'https://www.chinaamc.com/', lambda code: 'https://www.chinaamc.com/fund/' + code + '/index.shtml'),
    ('US_NDX', '广发纳斯达克100ETF联接人民币（QDII）', ['270042', '006479'], '纳斯达克100指数',
     'https://www.gffunds.com.cn/', lambda code: 'https://store.gf.com.cn/product/index/F_' + code),
]:
    for fund in _pair(index_id, name, codes, '', manager, target):
        fund['identity_source'] = url_for_code(fund['code'])
        fund['inclusion_reason'] = '另一管理人同指数人民币A/C份额；分散单只基金临时暂停或限额风险，不承诺用户渠道可买'
        FUNDS.append(fund)
for code, index_id, name, target in [
    ('159929', 'CSI_000933', '汇添富中证医药卫生ETF', '中证医药卫生指数'),
    ('159930', 'CSI_000928', '汇添富中证能源ETF', '中证能源指数'),
    ('159931', 'CSI_000934', '汇添富中证金融地产ETF', '中证金融地产指数'),
]:
    FUNDS.append(dict(code=code, name=name, full_name=name, share_class='ETF', currency='CNY', instrument='etf',
        index_id=index_id, tracking_index=target, match='exact',
        identity_source='https://www.99fund.com/main/products/pofund/' + code + '/fundgk.shtml',
        manager_url='https://www.99fund.com/', reviewed_at='2026-10-07', reviewed_by='Codex：管理人页面基准指数代码逐项核对',
        review_expiry_condition='转型或指数变更', inclusion_reason='管理人明确披露同一中证指数代码；场内交易单列'))
# Asset-class research references, not index trackers or extra equity scores.
for code, share in [('007360', 'A'), ('007361', 'C')]:
    FUNDS.append(dict(code=code, name='易方达中短期美元债(QDII)人民币' + share,
        full_name='易方达中短期美元债债券型证券投资基金（QDII）', share_class=share,
        currency='CNY', instrument='fund', index_id='ASSET_USD_SHORT_BOND',
        asset_class='overseas_bond', match='asset_reference',
        tracking_index='摩根大通1-3年全球投资级美元债总回报指数',
        benchmark_role='performance_benchmark_not_tracking',
        identity_source='https://www.efunds.com.cn/fund/' + code + '.shtml',
        manager_url='https://www.efunds.com.cn/', reviewed_at='2026-10-11',
        reviewed_by='官方人民币份额、投资范围及费率页面核验',
        review_expiry_condition='更名、转型、份额或合同变化时重新核验',
        inclusion_reason='大陆人民币份额的海外中短债研究工具；非纯美国国债、非现金替代'))
UNIVERSE = {key: val['sector'] for group in (CN_BROAD_INDICES, US_INDICES) for key, val in group.items()}
UNIVERSE.update({'CSI_' + key: val['sector'] for key, val in CSI_SECTORS.items()})
UNIVERSE['ASSET_USD_SHORT_BOND'] = '海外中短债研究工具'


def search(query='', index_id=None):
    query = query.strip().casefold()
    return [dict(f) for f in FUNDS if (not index_id or f['index_id'] == index_id) and
            (not query or query in ' '.join(str(v) for v in (f['code'], f['name'], f['index_id'], f['tracking_index'])).casefold())]
