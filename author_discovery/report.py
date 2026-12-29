from __future__ import annotations

from html import escape
import json
import urllib.parse

from . import VERSION
from .claim_verifier import current_verification, verification_note, case_line
from .evening import build_fallback_author_summary
from .service import candidates
from .sources import load_json
from .storage import atomic, now

DIM_LABELS = {
    'framework': '框架完整',
    'reuse': '跨案例复用',
    'evidence': '证据习惯',
    'revision': '自我修正',
    'risk': '风险意识',
    'falsifiability': '可证伪性',
    'data_grounding': '数据锚定',
    'originality': '独创增量',
    'strong': '较强',
    'some': '有部分证据',
    'insufficient': '证据不足',
    'unknown': '未知',
}
CLAIM_LABELS = {
    'framework': '研究框架',
    'topic': '研究主题',
    'boundary': '边界与反证',
    'match': '相似之处',
    'increment': '增量认识',
}
DOMAIN_LABELS = {
    'equity_fundamental': '权益基本面',
    'macro_rates': '宏观与利率',
    'industry_cycle': '行业与周期',
    'asset_allocation': '大类资产配置',
    'quant_factor': '量化与因子',
    'other_non_invest': '非投资领域',
}
RED_FLAG_LABELS = {
    'both_sides_hedging': '两头堵',
    'hindsight_only': '纯马后炮',
    'macro_handwaving': '宏大叙事空谈',
    'clickbait_certainty': '标题党/确定性喊单',
    'promo_funnel': '卖课/引流',
    'news_recap_or_consensus': '财报/新闻复读机',
    'slogan_investing': '口号式情绪喊单',
}
GRADE_LABELS = {
    'verified_effective': '第一梯队 · 实证有效观察',
    'pending_proof': '第二梯队 · 高干货待市场验证',
    'verified_mixed': '历史指引表现一般（仅观察）',
    'verified_weak_or_contrarian': '实证指引偏弱/反指（已淘汰）',
}
STANCE_LABELS = {'bullish': '看多', 'bearish': '看空/风险提示'}
LABELS = {**DIM_LABELS, **CLAIM_LABELS}
ROLES = {
    'interest': '一般兴趣参考（不代表认可）',
    'priority': '重点参考',
    'tracking': '只跟踪动态',
    'exclude': '不作为种子',
}
EDGE_LABELS = {
    'following': '的关注列表',
    'follower': '的粉丝列表',
    'reference': '的原帖链接提及',
    'repost': '的原帖转发/引用',
    'two_hop': '的受控2跳关注',
    'symbol_topic': '雪球标的深度长文召回',
    'manual': '手动添加',
}


def _safe_http_href(url):
    text = str(url or '').strip()
    return text if text.startswith(('https://', 'http://')) else None


def _safe_link(url, label):
    safe = _safe_http_href(url)
    if safe:
        return '<a href="' + escape(safe, quote=True) + '">' + escape(label) + '</a>'
    return escape(label)


def action(key, verb, label):
    href = 'discovery://action?' + urllib.parse.urlencode(dict(key=key, action=verb))
    return '<a class="button" href="%s">%s</a>' % (escape(href, quote=True), escape(label))


def evaluation_html(result):
    if not result or result.get('status') != 'validated':
        return '<p class="muted">' + escape((result or {}).get('reason') or '尚未进行DeepSeek证据评估') + '</p>'
    body = (
        '<p class="muted">模型 '
        + escape(str(result.get('model', '未知')))
        + ' · 评估时间 '
        + escape(str(result.get('created_at', '未知')))
        + ' · '
        + escape(str(result.get('rubric_version', '未知')))
        + '</p>'
    )
    domain = DOMAIN_LABELS.get(result.get('primary_domain', ''), '')
    ratio = result.get('invest_content_ratio')
    domain_text = ''
    if domain:
        domain_text = ' · ' + domain + ('（投研占比%d%%）' % int(round(float(ratio) * 100)) if isinstance(ratio, (int, float)) else '')
    body += (
        '<p class="tag">'
        + ('中' if result['confidence'] == 'medium' else '低')
        + '证据置信度 · '
        + str(result['sample_count'])
        + '篇独立原创样本 · 跨'
        + str(result['period_days'])
        + '天'
        + escape(domain_text)
        + '</p>'
    )
    flags = result.get('rhetoric_red_flags') or []
    if flags:
        body += '<p class="notice">修辞红旗提示：' + escape('、'.join(RED_FLAG_LABELS.get(f, f) for f in flags)) + '</p>'
    body += '<p>' + escape('；'.join(DIM_LABELS.get(k, k) + '：' + DIM_LABELS.get(v['level'], v['level']) for k, v in result['dimensions'].items())) + '</p>'
    for claim in result['claims']:
        body += '<details><summary>' + escape(CLAIM_LABELS.get(claim['kind'], claim['kind']) + '：' + claim['text']) + '</summary>'
        for ref in claim['citations']:
            body += '<blockquote>' + escape(ref['quote']) + '<br>' + _safe_link(ref.get('url'), ref['author_key'] + ' · ' + ref['created_at'][:10] + ' · 查看原帖') + '</blockquote>'
        body += '</details>'
    body += '<p class="muted">' + escape('；'.join(result['limitations'])) + '</p>'
    return body


def verification_html(ver):
    if not ver:
        return ''
    grade = ver.get('guidance_grade', 'pending_proof')
    badge_cls = 'tag verified' if grade == 'verified_effective' else 'tag'
    body = '<div class="ver-box"><p><span class="' + badge_cls + '">' + escape(GRADE_LABELS.get(grade, grade)) + '</span></p>'
    body += '<p>' + escape(ver.get('grade_reason', '')) + '</p>'
    body += '<p class="muted">' + escape(verification_note(ver)) + '</p>'
    if ver.get('evidence'):
        body += '<details><summary>行情来源和验证起点</summary>'
        for item in ver['evidence']:
            line = '%s %s → %s · %s %s · %s · %s · 起点 %s' % (
                '前瞻' if item['origin_mode'] == 'live_pit_shadow' else '历史', item['asset_id'],
                item.get('actual_asset_id') or '不可用', item['currency'], item['adjustment'],
                item['price_source'], item.get('proxy_reason') or ('缓存过期' if item.get('cache_stale') else ''),
                item.get('anchor_trade_date') or '待行情')
            body += '<p>' + escape(line) + '</p>'
        body += '</details>'
    cases = ver.get('representative_cases') or []
    if cases:
        body += '<details><summary>代表性已结算观点（' + str(len(cases)) + '条，可点击原帖复核）</summary>'
        for c in cases:
            mode_tag = '实时PIT' if c.get('origin_mode') == 'live_pit_shadow' else '历史回测'
            line = '%s · %s %s · %s · MAE %.1f%%（%s）' % (
                c['published_at'], STANCE_LABELS.get(c['stance'], c['stance']), c['asset_label'],
                case_line(c), c['mae'] * 100, mode_tag)
            body += '<blockquote>' + escape(line) + '<br>' + escape(c.get('quote', '')) + '<br>' + _safe_link(c.get('url'), '查看原帖') + '</blockquote>'
        body += '</details>'
    body += '</div>'
    return body


def group(a):
    p = a.get('profile') or {}
    c = a.get('comparison') or {}
    ver = current_verification(a)
    if a.get('assessment_stale') or a.get('comparison_stale') or a.get('pool_state') == 'rejected_auto':
        return '待观察'
    if ver.get('guidance_grade') in ('verified_weak_or_contrarian', 'verified_mixed'):
        return '待观察'
    if p.get('status') != 'validated' or c.get('status') != 'validated' or p.get('confidence') != 'medium' or c.get('confidence') != 'medium':
        return '待观察'
    if p.get('gate_passed') is False:
        return '待观察'
    dims = p.get('dimensions', {})
    if dims.get('framework', {}).get('level') not in ('strong', 'some'):
        return '待观察'
    if dims.get('falsifiability', {}).get('level', 'some') not in ('strong', 'some'):
        return '待观察'
    if dims.get('data_grounding', {}).get('level', 'some') not in ('strong', 'some'):
        return '待观察'
    if dims.get('originality', {}).get('level', 'some') not in ('strong', 'some'):
        return '待观察'
    if ver.get('guidance_grade') == 'verified_effective':
        return '实证有效观察'
    kinds = {x['kind'] for x in c.get('claims', [])}
    if 'increment' in kinds:
        return '互补研究者'
    if 'match' in kinds:
        return '相似研究者'
    return '待观察'


def render(store):
    authors = store.all('author')
    names = {a['key']: a['name'] for a in authors}
    all_rows = candidates(store, include_rejected=True)
    rows = [a for a in all_rows if a.get('pool_state') != 'rejected_auto']
    rejected_auto = [a for a in all_rows if a.get('pool_state') == 'rejected_auto']
    staging = [a for a in rows if a.get('pool_state') == 'staging_unfetched' and a['feedback'].get('state') not in ('dismiss', 'known')]
    visible = [a for a in rows if a.get('pool_state') != 'staging_unfetched' and a['feedback'].get('state') not in ('dismiss', 'known')]
    groups = {'实证有效观察': 0, '相似研究者': 1, '互补研究者': 2, '待观察': 3}
    visible.sort(key=lambda a: (groups.get(group(a), 3), current_verification(a).get('guidance_grade') != 'verified_effective', a['key']))
    body = '''<h1>博主发现</h1><p>强投研领域准入 + 反夸夸其谈红旗 + 事后行情指引验证 + 实时影子防删帖账本。</p>
    <p class="notice">未拉取文章且无投研简介的泛平台账号已隔离在后台初筛池，不再污染主列表；娱乐/非投研/两头堵/反指账号自动移出并释放活跃配额。</p>
    <p class="muted">第一梯队为“实证有效观察”（独立观点事后行情检验达标）；第二梯队为“高干货待市场验证”（已纳入实时影子跟踪）。</p>'''
    state = load_json(store.root / 'status.json', {})
    body += '<p>' + escape(state.get('message', '等待首次发现')) + ' · ' + escape(state.get('updated_at', '')) + '</p>'
    body += '<div class="filters">显示：<select id="filter" onchange="filterCards()"><option>全部</option><option>实证有效观察</option><option>相似研究者</option><option>互补研究者</option><option>待观察</option><option>试观察中</option></select></div>'
    body += '<details><summary>种子研究画像与偏好（' + str(sum(bool(a.get('seed')) for a in authors)) + '名）</summary>'
    for a in authors:
        if not a.get('seed'):
            continue
        role = (store.get('feedback', a['key']) or {}).get('role', 'interest')
        body += '<section><h3>' + escape(a['name']) + '</h3><p>' + escape(ROLES.get(role, str(role))) + '</p>'
        if a.get('seed_purity_warning'):
            body += '<p class="notice">' + escape(a['seed_purity_warning']) + '</p>'
        for r, label in ROLES.items():
            body += action(a['key'], r, label)
        body += evaluation_html(a.get('profile')) + '</section>'
    body += '</details><h2>已初筛投研候选（' + str(len(visible)) + '名）</h2>'
    promoted = 0
    for a in visible:
        g = group(a)
        is_promoted = g != '待观察' and promoted < 5
        if is_promoted:
            promoted += 1
        st = a['feedback'].get('state', 'new')
        obs = '试观察中' if st == 'observe' else g
        body += '<article class="card" data-group="' + g + '" data-observe="' + str(st == 'observe').lower() + '"><h2>' + _safe_link(a.get('url'), a['name']) + ' <small>' + escape(a['platform']) + '</small></h2>'
        body += '<p class="tag">' + escape(obs + (' · 本轮优先阅读' if is_promoted else '')) + '</p>'
        if st == 'observe':
            body += '<p>试观察始于 ' + escape(a['feedback'].get('state_since', '')[:10]) + '，建议2–4周后复核框架与行情表现。</p>'
        density = a.get('invest_density') or {}
        density_note = ''
        if density.get('total'):
            density_note = '（近期%d篇原创长文投研密度%d%%）' % (density['total'], int(round(density['ratio'] * 100)))
        if (a.get('profile') or {}).get('status') == 'validated':
            author_posts = sorted(store.posts(a['key']), key=lambda p: p.get('created_at') or '', reverse=True)
            recent_orig = [p for p in author_posts if not p.get('is_repost') and len(p.get('text', '')) >= 60][:2]
            hi = [dict(post=p, points=[dict(text=p.get('text', '')[:140], citations=[])]) for p in recent_orig]
            s = build_fallback_author_summary(a, hi)
            body += (
                '<div class="ver-box">'
                '<p><b>【推荐定位】</b>' + escape(s['positioning']) + '</p>'
                '<p><b>【近期代表观点】</b>' + escape(s['recent_viewpoint']) + '</p>'
                '<p class="muted"><b>【局限与验证状态】</b>' + escape(s['caveat']) + '</p>'
                '</div>'
            )
        body += '<p class="muted">硬投研术语线索：' + escape('、'.join(a.get('topic_clues', [])[:12]) or '待核实') + escape(density_note) + '；仅用于安排采集顺序，不代表研究质量。</p>'
        body += '<p>文章采集：' + escape(a.get('fetch_status', '未采集')) + '；最近尝试 ' + escape(a.get('last_fetch_at', '未知')) + '；累计保存 ' + str(len(store.posts(a['key']))) + '篇。</p>'
        body += '<details><summary>发现路径（' + str(len(a['paths'])) + '条）</summary>'
        for e in a['paths']:
            seed = names.get(e.get('seed'), e.get('seed') or '系统/用户')
            label = EDGE_LABELS.get(e.get('kind'), '关联来源')
            body += '<p>' + escape(seed + label + ' · ' + e['observed_at'][:10] + ' · ' + e.get('context', '')) + '</p>'
        body += '</details>'
        if a.get('assessment_stale') or a.get('comparison_stale'):
            body += '<p class="notice">以下评估基于旧模型或旧种子偏好，需要重新评估；当前仅列为待观察。</p>'
        body += verification_html(current_verification(a))
        body += evaluation_html(a.get('profile'))
        if a.get('comparison'):
            body += '<h3>与你的阅读池对照</h3>' + evaluation_html(a['comparison'])
        for verb, label in [('observe', '试观察'), ('dismiss', '不感兴趣'), ('known', '已熟悉'), ('enroll', '加入监控')]:
            body += action(a['key'], verb, label)
        body += '</article>'
    if not visible:
        body += '<section>当前暂无已通过投研初筛的可见候选。点击“发现候选”拉取后台初筛池文章，或手动添加含数字ID的投研作者主页。</section>'
    if staging:
        body += '<details><summary>后台待拉文初筛池（' + str(len(staging)) + '名，尚未拉取文章验证，暂不展示在主列表）</summary>'
        for a in staging[:80]:
            body += '<p>' + _safe_link(a.get('url'), a['name']) + ' <small>' + escape(a['platform']) + '</small> ' + action(a['key'], 'dismiss', '不感兴趣') + '</p>'
        body += '</details>'
    hidden = [a for a in rows if a['feedback'].get('state') in ('dismiss', 'known')]
    if hidden:
        body += '<details><summary>已隐藏/已熟悉（' + str(len(hidden)) + '名）</summary>'
        for a in hidden:
            body += '<p>' + escape(a['name']) + ' ' + action(a['key'], 'reset', '恢复候选') + '</p>'
        body += '</details>'
    if rejected_auto:
        body += '<details><summary>已自动过滤审计（娱乐/非投研/水文红旗/行情检验反指，' + str(len(rejected_auto)) + '名，不占活跃配额）</summary>'
        for a in rejected_auto[:120]:
            reason = a.get('rejected_reason') or '未通过领域或反水文门控'
            until = str(a.get('cooldown_until') or '')[:10]
            body += '<p>' + _safe_link(a.get('url'), a['name']) + ' · ' + escape(reason) + (escape('（冷却至 ' + until + '）') if until else '') + ' ' + action(a['key'], 'reset', '恢复候选') + '</p>'
        body += '</details>'
    body += '<details><summary>来源覆盖、分页与访问限制</summary><div class="table-wrap"><table><tr><th>种子/方向</th><th>状态</th><th>最近页返回 / 累计观测 / 平台声明总数</th><th>覆盖与原因</th><th>获取时间</th></tr>'
    for s in store.all('scan'):
        body += '<tr>' + ''.join(
            '<td>' + escape(str(x)) + '</td>'
            for x in [
                names.get(s['seed'], s['seed']) + (' / 关注' if s['direction'] == 'following' else ' / 粉丝'),
                s['status'],
                str(s.get('received_count', '未知')) + ' / ' + str(len(s.get('observed_keys', []))) + ' / ' + str(s.get('declared_total') if s.get('declared_total') is not None else '未知'),
                s.get('coverage', '') + '；' + s.get('reason', ''),
                s['observed_at'],
            ]
        ) + '</tr>'
    body += '</table></div><p>关系只表示记录时间实际可见的部分；列表缺失不能推断取消关注，共同关注不直接提高研究质量。平台排序可能造成样本偏差。</p></details>'
    doc = '''<!doctype html><html lang="zh"><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1"><meta http-equiv="Content-Security-Policy" content="default-src 'none'; style-src 'unsafe-inline'; script-src 'unsafe-inline'"><title>博主发现</title><style>
    *{box-sizing:border-box}body{margin:0 auto;padding:28px 32px 44px;max-width:1140px;font:14.5px/1.72 -apple-system,BlinkMacSystemFont,"SF Pro Text","PingFang SC",sans-serif;color:#2f2b25;background:#faf6ee;overflow-wrap:anywhere;-webkit-font-smoothing:antialiased}h1{font-size:26px;letter-spacing:-.3px;margin:0 0 8px;color:#231f1a}h2{font-size:18px;margin:22px 0 10px;color:#231f1a}h3{font-size:15.5px;margin:14px 0 6px}a{color:#175c65;text-decoration:none}a:hover{text-decoration:underline}.card,section{background:#fffdf9;border:1px solid #e2d8c7;border-radius:15px;padding:20px 22px;margin:16px 0;box-shadow:0 4px 16px rgba(64,48,24,.05)}.ver-box{background:#f7f4ec;border:1px solid #e2d8c7;border-radius:10px;padding:12px 15px;margin:10px 0}.notice{border-left:4px solid #b8843b;padding:11px 16px;background:#f5ecdc;border-radius:0 10px 10px 0}.muted,small{color:#6a6358;font-size:13px}.tag{display:inline-block;color:#6e4b16;background:#f4e8d1;padding:2px 10px;border-radius:999px;font-size:12.5px;font-weight:600}.tag.verified{color:#16543a;background:#ddf3e8}.button{display:inline-block;border:1px solid #d5c9b6;border-radius:8px;padding:5px 12px;margin:6px 6px 3px 0;text-decoration:none;background:#f7f1e6;color:#2f2b25;font-size:13px;transition:background .15s ease}.button:hover{background:#ede3d2;text-decoration:none}details{margin:12px 0}summary{cursor:pointer;font-weight:500}blockquote{margin:10px 0;padding:12px 16px;background:#f7f2e8;border-left:3px solid #9db0a0;border-radius:0 8px 8px 0}.table-wrap{overflow:auto;max-width:100%;border-radius:10px;border:1px solid #e2d8c7}table{border-collapse:collapse;min-width:850px;width:100%;font-size:13px}td,th{border-bottom:1px solid #e6ddd0;padding:10px 12px;text-align:left;max-width:300px}th{background:#f4ede0;font-weight:600}select{font:inherit;padding:6px 10px;border-radius:8px;border:1px solid #d5c9b6;background:#fffdf9}@media(max-width:620px){body{padding:16px}.card{padding:16px}}
    </style>''' + body + '''<script>function filterCards(){let v=document.getElementById('filter').value;document.querySelectorAll('.card').forEach(e=>e.hidden=!(v==='全部'||e.dataset.group===v||(v==='试观察中'&&e.dataset.observe==='true')))}</script></html>'''
    atomic(store.root / 'latest.html', doc)
    atomic(
        store.root / 'latest.json',
        dict(
            version=VERSION,
            generated_at=now(),
            candidates=[dict(a, group=group(a)) for a in visible],
            staging_unfetched=[dict(key=a['key'], name=a['name'], platform=a['platform']) for a in staging],
            rejected_auto=[dict(key=a['key'], name=a['name'], reason=a.get('rejected_reason'), cooldown_until=a.get('cooldown_until')) for a in rejected_auto],
            seeds=[a for a in authors if a.get('seed')],
            scans=store.all('scan'),
        ),
    )
    return doc
