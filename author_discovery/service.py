from __future__ import annotations

from datetime import datetime, timedelta, timezone
import json
from pathlib import Path
import time
import uuid

from .policy import (
    HARD_INVEST_TERMS,
    bio_invest_clues,
    invest_density,
    invest_term_matches,
    is_seed_invest_pure,
    name_key,
    sent_authors,
    subject_reason,
)
from . import VERSION
from .assessment import Evaluator, sample_posts
from .claim_verifier import current_verification, verify_author_claims
from .sources import (
    Client,
    SourceError,
    archive_posts,
    archive_repost_authors,
    identity,
    load_json,
    references,
    seeds,
)
from .storage import atomic, digest, now

ROLES = ('interest', 'priority', 'tracking', 'exclude')
ACTIONS = ('observe', 'dismiss', 'known', 'reset')
POOL_STATES = (
    'staging_unfetched',
    'new_unfetched',
    'active_evaluating',
    'verified_watch',
    'rejected_auto',
    'dismissed_or_sent',
)
ACTIVE_POOL_STATES = ('staging_unfetched', 'new_unfetched', 'active_evaluating', 'verified_watch')
ACTIVE_CAPACITY_STATES = ('new_unfetched', 'active_evaluating', 'verified_watch')
PLATFORM_WATERLINES = {'x': 35, 'xueqiu': 40, 'weibo': 25, 'rss': 40}
DEFAULT_MAX_CANDIDATES = 1200
REJECT_COOLDOWN_DAYS = 90
# v2 topical clues use hard investment terms; still only schedules collection, never a quality score.
RESEARCH_TERMS = HARD_INVEST_TERMS


def _parse_iso(value):
    if not value:
        return None
    try:
        dt = datetime.fromisoformat(str(value).replace('Z', '+00:00'))
        return dt.replace(tzinfo=dt.tzinfo or timezone.utc)
    except ValueError:
        return None


def is_in_cooldown(author, ref_time=None):
    until = _parse_iso(author.get('cooldown_until'))
    if until is None:
        return False
    ref = ref_time or datetime.now(timezone.utc)
    return until > ref


def mark_rejected(store, key, reason, cooldown_days=REJECT_COOLDOWN_DAYS):
    data = store.get('author', key)
    if not data:
        return
    ts = datetime.now(timezone.utc)
    data['pool_state'] = 'rejected_auto'
    data['rejected_reason'] = str(reason or '未通过领域或反水文门控')[:200]
    data['rejected_at'] = ts.isoformat()
    data['cooldown_until'] = (ts + timedelta(days=cooldown_days)).isoformat()
    store.author(data)


def derive_pool_state(author, feedback_row, sent_keys, sent_names, ref_time=None, is_manual=False, has_posts=False, co_follow_count=0):
    if author.get('seed') or author.get('monitored'):
        return 'dismissed_or_sent'
    fb_state = (feedback_row or {}).get('state')
    n = name_key(author.get('name'))
    if fb_state in ('dismiss', 'known') or author['key'] in sent_keys or (n and n in sent_names):
        return 'dismissed_or_sent'
    if author.get('pool_state') == 'rejected_auto' and is_in_cooldown(author, ref_time=ref_time):
        return 'rejected_auto'
    if author.get('pool_state') == 'verified_watch':
        return 'verified_watch'
    if not author.get('last_fetch_at') and not has_posts:
        if is_manual or fb_state == 'observe' or bio_invest_clues(author) or co_follow_count >= 2:
            return 'new_unfetched'
        return 'staging_unfetched'
    return 'active_evaluating'


def purge_legacy_noise(store):
    """Auto-evict legacy follower-only noise and non-invest accounts into rejected_auto."""
    edges_by_candidate = {}
    for e in store.all('edge'):
        ck = e.get('candidate')
        if ck:
            edges_by_candidate.setdefault(ck, []).append(e)
    feedback_map = store.all_keyed('feedback')
    posts_map = store.all_posts_by_author()
    purged = 0
    for a in store.all('author'):
        if a.get('seed') or a.get('monitored'):
            continue
        author_posts = posts_map.get(a['key'], [])
        if a.get('platform') == 'x':
            newest_x = max((str(p.get('created_at') or '') for p in author_posts), default='')
            rej_reason = str(a.get('rejected_reason') or '')
            wrongly_killed_by_guest_token = (
                a.get('pool_state') == 'rejected_auto'
                and ('长期停更' in rej_reason or '无可获取公开动态' in rej_reason)
                and (not author_posts or newest_x < '2026-01-01')
            )
            if (not a.get('x_auth_fetched') or not author_posts or wrongly_killed_by_guest_token):
                if a.get('uid', '').lower() in ('jurrientimmer', 'howardmarksbook') and not author_posts:
                    mark_rejected(store, a['key'], '无效或空X账号')
                    purged += 1
                    continue
                if a.get('pool_state') == 'rejected_auto' or not author_posts:
                    a['pool_state'] = 'new_unfetched'
                    a['x_auth_fetched'] = False
                    a['last_fetch_at'] = None
                    a['cooldown_until'] = None
                    a['rejected_reason'] = None
                    store.author(a)
                continue
        if a.get('last_fetch_at') and not author_posts:
            mark_rejected(store, a['key'], '无可获取公开动态或空账号', cooldown_days=14)
            purged += 1
            continue
        if a.get('pool_state') == 'rejected_auto' and is_in_cooldown(a):
            if '术语密度不足' in str(a.get('rejected_reason') or '') and not subject_reason(a, author_posts):
                a['pool_state'] = 'active_evaluating' if author_posts else 'new_unfetched'
                a['cooldown_until'] = None
                a['rejected_reason'] = None
                store.author(a)
            continue
        fb = feedback_map.get(a['key']) or {}
        if fb.get('state') in ('observe', 'dismiss', 'known'):
            continue
        edges = edges_by_candidate.get(a['key'], [])
        kinds = {e.get('kind') for e in edges}
        if 'manual' in kinds:
            continue
        if kinds and kinds == {'follower'} and (a.get('profile') or {}).get('status') != 'validated':
            mark_rejected(store, a['key'], '历史粉丝列表噪音清理')
            purged += 1
            continue
        reason = subject_reason(a, posts_map.get(a['key'], []))
        if reason:
            mark_rejected(store, a['key'], reason)
            purged += 1
    return purged


def sync_seeds(store, service):
    current = seeds(service)
    keys = {a['key'] for a in current}
    for a in store.all('author'):
        if a.get('seed') and a['key'] not in keys:
            a['seed'] = False
            store.author(a)
    for platform, filename in [('weibo', 'weibo_accounts.json'), ('xueqiu', 'xueqiu_accounts.json'), ('x', 'x_accounts.json')]:
        for row in load_json(Path(service) / filename, []):
            uid = row.get('uid') or row.get('user_id') or row.get('handle')
            if uid:
                ident = identity(platform, uid, row.get('screen_name') or row.get('name'))
                store.author(
                    dict(
                        ident,
                        monitored=True,
                        seed=ident['key'] in keys,
                    )
                )
    for a in current:
        store.author(a)
    current_model = load_json(Path(service) / 'deepseek_config.json', {}).get('model') or 'deepseek-flash'
    for a in store.all('author'):
        if any(r.get('model') not in (None, current_model) for r in [a.get('profile') or {}, a.get('comparison') or {}]):
            a['assessment_stale'] = True
            store.author(a)
    eligible_seeds = []
    for a in current:
        fb = store.get('feedback', a['key']) or {}
        if fb.get('role', 'interest') in ('tracking', 'exclude'):
            continue
        seed_posts = store.posts(a['key'])
        if not is_seed_invest_pure(seed_posts):
            stored = store.get('author', a['key']) or dict(a)
            stored['seed_purity_warning'] = '该种子归档帖投研词密度低于10%，已暂停从其关注列表扩展'
            store.author(stored)
            continue
        stored = store.get('author', a['key']) or dict(a)
        if stored.get('seed_purity_warning'):
            stored['seed_purity_warning'] = None
            store.author(stored)
        eligible_seeds.append(a)
    return eligible_seeds


def status(store, message, **extra):
    atomic(store.root / 'status.json', dict(message=message, updated_at=now(), **extra))


def add_manual(store, value):
    from .sources import parse_author
    a = parse_author(value)
    a['pool_state'] = 'new_unfetched'
    store.author(a)
    store.put(
        'edge',
        digest(['manual', a['key']]),
        dict(id=digest(['manual', a['key']]), candidate=a['key'], kind='manual', seed=None, observed_at=now(), context='用户手动添加'),
    )
    return a


def feedback(store, key, action):
    author = store.get('author', key)
    if not author:
        raise ValueError('找不到该作者')
    data = store.get('feedback', key) or dict(key=key)
    if action in ROLES:
        data['role'] = action
        for a in store.all('author'):
            if a.get('comparison'):
                a['comparison_stale'] = True
                store.author(a)
    elif action in ACTIONS:
        data['state'] = 'new' if action == 'reset' else action
        data['state_since'] = now()
        if action == 'reset':
            author['pool_state'] = 'active_evaluating' if author.get('last_fetch_at') else 'new_unfetched'
            author['cooldown_until'] = None
            author['rejected_reason'] = None
            store.put('author', author['key'], author)
    else:
        raise ValueError('不支持该操作')
    data['updated_at'] = now()
    store.put('feedback', key, data)


def candidates(store, include_rejected=False):
    rows = []
    sent_keys, sent_names = sent_authors(store)
    edges_by_candidate = {}
    for e in store.all('edge'):
        ck = e.get('candidate')
        if ck:
            edges_by_candidate.setdefault(ck, []).append(e)
    feedback_map = store.all_keyed('feedback')
    posts_map = store.all_posts_by_author()
    ref_time = datetime.now(timezone.utc)

    for a in store.all('author'):
        author_posts = posts_map.get(a['key'], [])
        if a.get('seed') or a.get('monitored') or a['key'] in sent_keys or (name_key(a['name']) and name_key(a['name']) in sent_names):
            continue
        f = feedback_map.get(a['key']) or {}
        edges = edges_by_candidate.get(a['key'], [])
        is_manual = any(e.get('kind') == 'manual' for e in edges)
        following_seeds = sorted(
            {e['seed'] for e in edges if e.get('kind') in ('following', 'repost', 'reference', 'two_hop') and e.get('seed')}
        )
        co_follow_count = len(following_seeds)
        pstate = derive_pool_state(
            a, f, sent_keys, sent_names, ref_time=ref_time, is_manual=is_manual, has_posts=bool(author_posts), co_follow_count=co_follow_count
        )
        subj_reason = subject_reason(a, author_posts)
        if subj_reason or pstate == 'rejected_auto':
            if not include_rejected:
                continue
            pstate = 'rejected_auto'
            if subj_reason and not a.get('rejected_reason'):
                a = dict(a, rejected_reason=subj_reason)
        a = dict(a, feedback=f, pool_state=pstate, staging=(pstate == 'staging_unfetched'))
        a['paths'] = edges
        a['following_seeds'] = following_seeds
        a['co_follow_count'] = co_follow_count
        a['manual'] = is_manual
        text = ' '.join(str(a.get(k) or '') for k in ('name', 'description', 'verified_reason')) + ' ' + ''.join(p['text'][:500] for p in author_posts[:12])
        a['topic_clues'] = invest_term_matches(text)
        a['invest_density'] = invest_density(author_posts)
        rows.append(a)
    return sorted(
        rows,
        key=lambda a: (
            a['pool_state'] == 'rejected_auto',
            a['feedback'].get('state') in ('dismiss', 'known'),
            a['pool_state'] == 'staging_unfetched',
            not a['manual'],
            -(a['co_follow_count'] >= 2),
            -bool(a['topic_clues']),
            -len(a['following_seeds']),
            -len(a['topic_clues']),
            a['key'],
        ),
    )


def active_pool_count(store):
    return sum(a.get('pool_state') in ACTIVE_POOL_STATES for a in candidates(store))


def _evict_one_staging_candidate(store):
    """Evict the lowest-priority single-source staging_unfetched candidate to make room for a high-signal candidate."""
    staging = [
        c
        for c in candidates(store)
        if c.get('pool_state') == 'staging_unfetched'
        and not c.get('manual')
        and c.get('feedback', {}).get('state') != 'observe'
        and int(c.get('co_follow_count') or 0) <= 1
    ]
    if not staging:
        return False
    staging.sort(key=lambda c: (int(c.get('co_follow_count') or 0), len(c.get('topic_clues') or []), c['key']))
    mark_rejected(store, staging[0]['key'], '低线索待初筛池容量置换')
    return True


def platform_waterlines(store):
    """Return ready-to-evaluate candidate counts per platform (new_unfetched + unvalidated active_evaluating)."""
    counts = {'x': 0, 'xueqiu': 0, 'weibo': 0, 'rss': 0}
    for a in candidates(store):
        plat = a.get('platform')
        if plat not in counts:
            continue
        pstate = a.get('pool_state')
        prof = a.get('profile') or {}
        if pstate == 'new_unfetched' or (pstate == 'active_evaluating' and prof.get('status') != 'validated'):
            counts[plat] += 1
    return counts


def eligible_two_hop_pivots(store):
    """Select high-purity 2-hop pivots including both active verified candidates and already-recommended high-score authors."""
    sent_keys, _ = sent_authors(store)
    waterlines = platform_waterlines(store)
    cand_map = {c['key']: c for c in candidates(store)}
    pivots = []
    seen = set()

    # 1. Already-recommended (sent_author_history) high-quality authors serve as dynamic 2-hop seeds
    for a in store.all('author'):
        if a.get('seed') or a['key'] in seen:
            continue
        if a['key'] in sent_keys:
            prof = a.get('profile') or {}
            if prof.get('gate_passed') is False or a.get('pool_state') == 'rejected_auto':
                continue
            if prof.get('status') == 'validated' or a.get('platform') == 'x':
                pivots.append(dict(a, is_sent_pivot=True))
                seen.add(a['key'])

    # 2. Active verified_watch / observed / high-clue candidates
    for c in cand_map.values():
        if c['key'] in seen:
            continue
        if (
            c.get('pool_state') == 'verified_watch'
            or current_verification(c).get('guidance_grade') == 'verified_effective'
            or (c['feedback'].get('state') == 'observe' and not subject_reason(c, store.posts(c['key'])))
            or (c.get('platform') in ('xueqiu', 'x') and c.get('pool_state') == 'active_evaluating' and len(c.get('topic_clues') or []) >= 5)
        ):
            pivots.append(dict(c, is_sent_pivot=False))
            seen.add(c['key'])

    def _pivot_sort_key(p):
        plat = p.get('platform', 'weibo')
        scan_rec = store.get('scan', p['key'] + ':two_hop_following') or {}
        exhausted = scan_rec.get('status') in ('visible_end', 'repeated_page')
        below_floor = waterlines.get(plat, 0) < PLATFORM_WATERLINES.get(plat, 15)
        next_pg = int(scan_rec.get('next_page') or 1)
        return (
            exhausted,
            not below_floor,
            0 if plat == 'x' else (1 if plat == 'xueqiu' else 2),
            next_pg > 1,
            not p.get('is_sent_pivot', False),
            next_pg,
            p['key'],
        )

    pivots.sort(key=_pivot_sort_key)
    return [p for p in pivots if (store.get('scan', p['key'] + ':two_hop_following') or {}).get('status') not in ('visible_end', 'repeated_page')]


def drain_harvested_authors(store, client, max_candidates=DEFAULT_MAX_CANDIDATES):
    """Admit zero-cost harvested repost/quote/who-to-follow authors discovered during timeline fetching."""
    harvested = list(getattr(client, 'harvested_authors', []) or [])
    if not harvested:
        return 0
    client.harvested_authors = []
    active_count = active_pool_count(store)
    existing_follow_sources = {}
    for e in store.all('edge'):
        if e.get('kind') in ('following', 'repost', 'reference', 'two_hop') and e.get('candidate') and e.get('seed'):
            existing_follow_sources.setdefault(e['candidate'], set()).add(e['seed'])
    added = 0
    for cand, src_key, src_url in harvested[:60]:
        co_sources = existing_follow_sources.get(cand['key'], set()) | ({src_key} if src_key else set())
        if not bio_invest_clues(cand) and len(co_sources) < 2:
            continue
        if subject_reason(cand, []):
            continue
        existing = store.get('author', cand['key'])
        if existing:
            if existing.get('pool_state') == 'rejected_auto' and is_in_cooldown(existing):
                continue
            if existing.get('pool_state') == 'staging_unfetched' and (bio_invest_clues(cand) or len(co_sources) >= 2):
                existing['pool_state'] = 'new_unfetched'
            store.author(existing)
        else:
            if active_count >= max_candidates and cand.get('platform') != 'x':
                continue
            cand = dict(cand, pool_state='new_unfetched')
            store.author(cand)
            active_count += 1
            added += 1
        existing_follow_sources[cand['key']] = co_sources
        edge = dict(
            seed=src_key,
            candidate=cand['key'],
            source=src_key,
            target=cand['key'],
            kind='repost',
            post_url=src_url,
            observed_at=now(),
            context='投研候选时间线转发/引用/相似推荐发现',
        )
        store.put('edge', digest([src_key, cand['key'], 'harvested_repost']), edge)
    return added


def _sampled_period_days(posts):
    sampled = sample_posts(posts)
    if len(sampled) < 2:
        return 0
    dates = sorted(p['created_at'] for p in sampled if p.get('created_at'))
    if len(dates) < 2:
        return 0
    try:
        d0 = datetime.fromisoformat(dates[0].replace('Z', '+00:00'))
        d1 = datetime.fromisoformat(dates[-1].replace('Z', '+00:00'))
        return (d1 - d0).days
    except ValueError:
        return 0


def fetch_candidate_with_backfill(store, client, author, max_extra_pages=4, min_reserve_requests=6):
    """Fetch page 1, run instant domain gate, and fast-backfill up to 90+ days if invest-relevant."""
    ps = client.timeline(author, 1)
    store.save_posts(author['key'], ps)
    current = store.get('author', author['key']) or dict(author)
    if author.get('x_user_id') and not current.get('x_user_id'):
        current['x_user_id'] = author['x_user_id']
    if author.get('description') and not current.get('description'):
        current['description'] = author['description']
    if author.get('name') and current.get('name') == current.get('uid'):
        current['name'] = author['name']
    all_posts = store.posts(author['key'])
    used_x_auth = bool(author['_last_fetch_used_x_auth']) if (author.get('platform') == 'x' and '_last_fetch_used_x_auth' in author) else True
    if not all_posts:
        current.update(fetch_status='无可获取动态', last_fetch_at=now())
        store.author(current)
        if author.get('platform') != 'x' or used_x_auth:
            mark_rejected(store, author['key'], '无可获取公开动态或空账号', cooldown_days=14)
        return False, '无可获取公开动态或空账号'
    if author.get('platform') == 'x':
        if not used_x_auth:
            # Never poison an X candidate with stale unauthenticated Guest Token tweets
            current.update(fetch_status='X未登录态降级跳过', last_fetch_at=now())
            store.author(current)
            return False, 'X未登录态降级跳过'
        current['x_auth_fetched'] = True
    current.update(fetch_status='ok', last_fetch_at=now())
    if current.get('pool_state') in (None, 'new_unfetched', 'staging_unfetched'):
        current['pool_state'] = 'active_evaluating'
    store.author(current)
    post_reason = subject_reason(current, all_posts)
    if post_reason:
        mark_rejected(store, author['key'], post_reason)
        return False, post_reason
    if current.get('rejected_reason') or current.get('cooldown_until'):
        current['rejected_reason'] = None
        current['cooldown_until'] = None
        store.author(current)

    older = int(current.get('next_timeline_page', 2))
    extra_done = 0
    target_days = 14 if author['platform'] == 'x' else 95
    max_pages = min(max_extra_pages, 4) if author['platform'] == 'x' else max_extra_pages
    while (
        extra_done < max_pages
        and client.remaining > min_reserve_requests
        and (_sampled_period_days(all_posts) < target_days or len(sample_posts(all_posts)) < 6)
    ):
        extra_done += 1
        try:
            history = client.timeline(author, older)
        except Exception:
            break
        if not history:
            break
        store.save_posts(author['key'], history)
        older += 1
        current = store.get('author', author['key']) or current
        current['next_timeline_page'] = older
        store.author(current)
        all_posts = store.posts(author['key'])
        post_reason = subject_reason(current, all_posts)
        if post_reason:
            mark_rejected(store, author['key'], post_reason)
            return False, post_reason
    return bool(all_posts), None


def scan(
    store,
    service,
    client=None,
    max_candidates=DEFAULT_MAX_CANDIDATES,
    pages=2,
    timeline_limit=15,
    include_followers=False,
    enable_two_hop=True,
    enable_symbol_recall=True,
):
    client = client or Client(service, root=store.root)
    purge_legacy_noise(store)
    seed_list = sync_seeds(store, service)
    run_id = now() + ':' + uuid.uuid4().hex[:6]
    status(store, '正在只读整理种子归档与发现关系', stage='collecting', run_id=run_id)

    active_count = active_pool_count(store)

    def _try_admit_candidate(cand, source_limit=None, added_from_source=0, high_signal=False):
        nonlocal active_count
        existing = store.get('author', cand['key'])
        if existing:
            if existing.get('pool_state') == 'rejected_auto' and is_in_cooldown(existing):
                return False, False, False
            store.author(cand)
            return True, False, False
        pre_reason = subject_reason(cand, [])
        if pre_reason:
            return False, False, False
        is_high = high_signal or bool(bio_invest_clues(cand)) or cand.get('platform') in ('x', 'rss')
        if source_limit is not None and added_from_source >= source_limit:
            return False, False, True
        if active_count >= max_candidates:
            if is_high and _evict_one_staging_candidate(store):
                active_count -= 1
            else:
                return False, False, True
        initial_state = 'new_unfetched' if is_high else 'staging_unfetched'
        cand = dict(cand, pool_state=initial_state)
        store.author(cand)
        active_count += 1
        return True, True, False

    for a in seed_list:
        try:
            posts = archive_posts(service, a)
            store.save_posts(a['key'], posts)
        except (OSError, SourceError):
            stored = store.get('author', a['key'])
            stored['archive_status'] = '归档快照未完成，等待重试'
            store.author(stored)
            continue
        for candidate, post in references(posts):
            if candidate['key'] == a['key']:
                continue
            admitted, _, hit_cap = _try_admit_candidate(candidate)
            if hit_cap:
                break
            if not admitted:
                continue
            edge = dict(
                seed=a['key'],
                candidate=candidate['key'],
                source=a['key'],
                target=candidate['key'],
                kind='reference',
                post_url=post['url'],
                observed_at=now(),
                context='原帖链接提及，未判定赞同或批评',
            )
            store.put('edge', digest([a['key'], candidate['key'], 'reference', post['post_id']]), edge)
        try:
            reposts = archive_repost_authors(service, a)
        except (OSError, SourceError):
            reposts = []
        for candidate, post in reposts:
            if candidate['key'] == a['key']:
                continue
            admitted, _, hit_cap = _try_admit_candidate(candidate)
            if hit_cap:
                break
            if not admitted:
                continue
            edge = dict(
                seed=a['key'],
                candidate=candidate['key'],
                source=a['key'],
                target=candidate['key'],
                kind='repost',
                post_url=post['url'],
                observed_at=now(),
                context='种子原帖转发/引用该作者，不代表全面认可',
            )
            store.put('edge', digest([a['key'], candidate['key'], 'repost', post['post_id']]), edge)

    directions = ('following', 'follower') if include_followers else ('following',)
    stopped = False
    for round_index in range(pages):
        if stopped:
            break
        for a in seed_list:
            if stopped:
                break
            for direction in directions:
                scan_id = a['key'] + ':' + direction
                previous = store.get('scan', scan_id) or {}
                if previous.get('run_id') == run_id and previous.get('status') in ('error', 'visible_end', 'repeated_page'):
                    continue
                page = previous.get('next_page', 1) if previous.get('status') in ('limited', 'running', 'error') else 1
                cursor = previous.get('next_cursor') if page > 1 else None
                status(
                    store,
                    '正在获取%s的%s列表，第%s页' % (a['name'], '关注' if direction == 'following' else '粉丝', page),
                    stage='collecting',
                    run_id=run_id,
                )
                try:
                    client.check()
                    relation = client.relations(a, direction, page, cursor)
                    users = relation.pop('users')
                    fingerprint = digest(sorted(u['key'] for u in users))
                    repeated = page > 1 and fingerprint == previous.get('fingerprint')
                    accepted = 0
                    capacity = False
                    new_count = 0
                    source_quota = max(1, max_candidates // max(1, len(seed_list) * len(directions)))
                    for u in users:
                        if u['key'] == a['key']:
                            continue
                        admitted, is_new, hit_cap = _try_admit_candidate(
                            u, source_limit=source_quota, added_from_source=new_count
                        )
                        if hit_cap:
                            capacity = True
                            continue
                        if not admitted:
                            continue
                        if is_new:
                            new_count += 1
                        source, target = (a['key'], u['key']) if direction == 'following' else (u['key'], a['key'])
                        edge = dict(
                            seed=a['key'],
                            candidate=u['key'],
                            source=source,
                            target=target,
                            kind=direction,
                            observed_at=now(),
                            context='关注不代表认可，关系完整性未经证明',
                        )
                        store.put('edge', digest([a['key'], u['key'], direction]), edge)
                        accepted += 1
                    state = 'repeated_page' if repeated else ('visible_end' if relation['ended'] else 'limited')
                    if capacity:
                        state = 'limited'
                    record = dict(
                        id=scan_id,
                        seed=a['key'],
                        direction=direction,
                        run_id=run_id,
                        status=state,
                        next_page=page if capacity else page + 1,
                        next_cursor=cursor if capacity else relation['next_cursor'],
                        page=page,
                        received_count=len(users),
                        accepted_count=accepted,
                        observed_keys=sorted(set(previous.get('observed_keys', [])) | {u['key'] for u in users}),
                        fingerprint=None if capacity else fingerprint,
                        declared_total=relation['declared_total'],
                        coverage=relation['coverage'],
                        sort_order=relation['sort_order'],
                        observed_at=now(),
                        reason='本来源或活跃池预算已满，仍为部分可见'
                        if capacity
                        else ('平台重复返回同一页，停止翻页' if repeated else '列表仅代表实际获取部分'),
                    )
                    store.put('scan', scan_id, record)
                except Exception as exc:
                    reason = str(exc) if isinstance(exc, SourceError) else '采集结构异常，当前来源已隔离'
                    store.put(
                        'scan',
                        scan_id,
                        dict(
                            id=scan_id,
                            seed=a['key'],
                            direction=direction,
                            status='error',
                            run_id=run_id,
                            next_page=page,
                            next_cursor=cursor,
                            reason=reason,
                            observed_at=now(),
                            coverage='不可获取或未完成',
                        ),
                    )
                    if client.remaining <= 0 or time.monotonic() >= client.deadline or (store.root / 'cancel').exists():
                        stopped = True

    # Phase D: Controlled 2-hop expansion from verified / recommended high-purity pivots with persisted pagination.
    if enable_two_hop and not stopped and client.remaining > 10:
        pivots = eligible_two_hop_pivots(store)[:14]
        existing_follow_sources = {}
        for e in store.all('edge'):
            if e.get('kind') in ('following', 'repost', 'reference', 'two_hop') and e.get('candidate') and e.get('seed'):
                existing_follow_sources.setdefault(e['candidate'], set()).add(e['seed'])
        for pivot in pivots:
            if stopped or (active_count >= max_candidates and pivot.get('platform') != 'x') or client.remaining <= 6:
                break
            scan_id = pivot['key'] + ':two_hop_following'
            prev_scan = store.get('scan', scan_id) or {}
            page = int(prev_scan.get('next_page') or 1) if prev_scan.get('status') in ('limited', 'running', 'error') else 1
            if page > 5:
                store.put('scan', scan_id, dict(prev_scan, id=scan_id, status='visible_end', observed_at=now()))
                continue
            cursor = prev_scan.get('next_cursor') if page > 1 else None
            try:
                client.check()
                rel = client.relations(pivot, 'following', page, cursor)
                users = rel.get('users', [])
                fingerprint = digest(sorted(u['key'] for u in users))
                repeated = page > 1 and fingerprint == prev_scan.get('fingerprint')
                declared_tot = int(rel.get('declared_total') or 999)
                accepted_2hop = 0
                for u in users:
                    if u['key'] == pivot['key']:
                        continue
                    co_sources = existing_follow_sources.get(u['key'], set()) | {pivot['key']}
                    is_curated_vertical = (pivot.get('platform') in ('xueqiu', 'x') and declared_tot <= 350)
                    has_clues = bool(bio_invest_clues(u))
                    if not is_curated_vertical and len(co_sources) < 2 and not has_clues:
                        continue
                    if pivot.get('platform') == 'x' and not has_clues and len(co_sources) < 2:
                        continue
                    admitted, _, hit_cap = _try_admit_candidate(u, high_signal=(is_curated_vertical or len(co_sources) >= 2 or has_clues))
                    if hit_cap and u.get('platform') != 'x':
                        break
                    if not admitted:
                        continue
                    accepted_2hop += 1
                    if is_curated_vertical or len(co_sources) >= 2 or has_clues:
                        stored_u = store.get('author', u['key'])
                        if stored_u and stored_u.get('pool_state') == 'staging_unfetched':
                            stored_u['pool_state'] = 'new_unfetched'
                            store.author(stored_u)
                    existing_follow_sources[u['key']] = co_sources
                    edge = dict(
                        seed=pivot['key'],
                        candidate=u['key'],
                        source=pivot['key'],
                        target=u['key'],
                        kind='two_hop',
                        hop=2,
                        observed_at=now(),
                        context='受控2跳扩展（高分投研枢纽关注，且满足共现或垂直投研准入）',
                    )
                    store.put('edge', digest([pivot['key'], u['key'], 'two_hop']), edge)
                ended = bool(rel.get('ended')) or repeated or not users or page >= 5
                store.put(
                    'scan',
                    scan_id,
                    dict(
                        id=scan_id,
                        seed=pivot['key'],
                        direction='two_hop_following',
                        run_id=run_id,
                        status='repeated_page' if repeated else ('visible_end' if ended else 'limited'),
                        page=page,
                        next_page=page + 1,
                        next_cursor=rel.get('next_cursor'),
                        received_count=len(users),
                        accepted_count=accepted_2hop,
                        fingerprint=fingerprint,
                        declared_total=rel.get('declared_total'),
                        observed_at=now(),
                    ),
                )
            except Exception:
                continue

    # Phase D/E: Multi-platform vertical research recall with waterline-triggered extra queries.
    if enable_symbol_recall and not stopped:
        waterlines = platform_waterlines(store)
        x_extra = 6 if waterlines.get('x', 0) < PLATFORM_WATERLINES['x'] else 0
        xq_extra = 6 if waterlines.get('xueqiu', 0) < PLATFORM_WATERLINES['xueqiu'] else 0
        wb_extra = 4 if waterlines.get('weibo', 0) < PLATFORM_WATERLINES['weibo'] else 0
        rss_extra = 3 if waterlines.get('rss', 0) < PLATFORM_WATERLINES['rss'] else 0
        topic_batches = []
        if hasattr(client, 'rss_topic_authors'):
            try:
                topic_batches.extend(client.rss_topic_authors(extra_pages=rss_extra))
            except TypeError:
                topic_batches.extend(client.rss_topic_authors())
            except Exception:
                pass
        if hasattr(client, 'x_topic_authors'):
            try:
                topic_batches.extend(client.x_topic_authors(extra_queries=x_extra))
            except TypeError:
                topic_batches.extend(client.x_topic_authors())
            except Exception:
                pass
        if hasattr(client, 'symbol_topic_authors') and client.remaining > 8:
            try:
                topic_batches.extend(client.symbol_topic_authors(extra_queries=xq_extra))
            except TypeError:
                topic_batches.extend(client.symbol_topic_authors())
            except Exception:
                pass
        if hasattr(client, 'weibo_topic_authors') and client.remaining > 6:
            try:
                topic_batches.extend(client.weibo_topic_authors(extra_queries=wb_extra))
            except TypeError:
                topic_batches.extend(client.weibo_topic_authors())
            except Exception:
                pass
        for cand, symbol, post_url, text in topic_batches:
            min_hits = 1 if cand.get('platform') in ('x', 'rss') or str(symbol).startswith(('雪球', '微博')) else 3
            if len(invest_term_matches(text)) < min_hits and not bio_invest_clues(cand):
                continue
            admitted, _, hit_cap = _try_admit_candidate(cand, high_signal=True)
            if hit_cap and cand.get('platform') not in ('x', 'rss'):
                break
            if not admitted:
                continue
            edge = dict(
                seed=None,
                candidate=cand['key'],
                source='topic:' + str(symbol),
                target=cand['key'],
                kind='symbol_topic',
                post_url=post_url,
                observed_at=now(),
                context='%s垂直投研召回' % symbol,
            )
            store.put('edge', digest(['symbol_topic', str(symbol), cand['key']]), edge)

    queue = candidates(store)
    queue.sort(
        key=lambda a: (
            a['feedback'].get('state') != 'observe',
            bool(a.get('last_fetch_at')),
            a.get('pool_state') == 'staging_unfetched',
            not a['manual'],
            -bool(a['topic_clues']),
            -len(a['following_seeds']),
            -len(a['topic_clues']),
            a.get('last_fetch_at') or '',
            a['key'],
        )
    )
    # Ensure multi-platform diversity (RSS + X + Xueqiu + Weibo) in timeline fetching
    selected_queue = []
    seen_q = set()
    for plat in ('rss', 'x', 'xueqiu', 'weibo'):
        for a in queue:
            if a['platform'] == plat and a['key'] not in seen_q and not a.get('last_fetch_at'):
                selected_queue.append(a)
                seen_q.add(a['key'])
                if sum(1 for x in selected_queue if x['platform'] == plat) >= max(2, timeline_limit // 4):
                    break
    for a in queue:
        if a['key'] not in seen_q:
            selected_queue.append(a)
            seen_q.add(a['key'])
    for a in selected_queue[:timeline_limit]:
        if a['feedback'].get('state') in ('dismiss', 'known'):
            continue
        status(store, '正在读取候选文章：' + a['name'], stage='collecting', run_id=run_id)
        try:
            fetch_candidate_with_backfill(store, client, a, max_extra_pages=3, min_reserve_requests=4)
        except Exception as exc:
            data = store.get('author', a['key'])
            data.update(fetch_status=str(exc) if isinstance(exc, SourceError) else '文章采集异常', last_fetch_at=now())
            store.author(data)
            if client.remaining <= 0 or time.monotonic() >= client.deadline or (store.root / 'cancel').exists():
                break

    # Drain zero-cost harvested repost/quote/who-to-follow authors discovered during timeline fetching
    drain_harvested_authors(store, client, max_candidates=max_candidates)

    active_total = len(candidates(store))
    run = dict(
        id=run_id,
        stage='scan',
        finished_at=now(),
        requests=client.calls,
        candidate_count=active_total,
        limits=dict(
            max_candidates=max_candidates,
            pages_per_seed_direction=pages,
            timeline_authors=timeline_limit,
            include_followers=include_followers,
        ),
        stopped=stopped,
        version=VERSION,
    )
    store.put('run', run_id, run)
    status(store, '发现结束：%s名活跃候选；已自动过滤非投研账号并释放配额' % active_total, stage='idle', run_id=run_id)
    return run


def assess(store, service, limit=5, evaluator=None, allow_network_prices=False):
    purge_legacy_noise(store)
    seed_list = sync_seeds(store, service)
    seed_list.sort(key=lambda a: ((store.get('feedback', a['key']) or {}).get('role') != 'priority', a['key']))
    selected = seed_list[:2]
    config = load_json(Path(service) / 'deepseek_config.json', {})
    evaluator = evaluator or Evaluator(
        store,
        config,
        max_calls=max(12, limit * 3 + 4),
        max_tokens=max(400000, limit * 90000),
        seconds=max(300, limit * 45),
    )
    for a in selected:
        status(store, 'DeepSeek正在提取种子研究画像：' + a['name'], stage='assessing')
        posts = archive_posts(service, a)
        store.save_posts(a['key'], posts)
        result = evaluator.run(a, store.posts(a['key']))
        data = store.get('author', a['key'])
        data['profile'] = result
        store.author(data)
    selected = [a for a in selected if (store.get('author', a['key']).get('profile') or {}).get('status') == 'validated']
    assess_pool = [a for a in candidates(store) if a['feedback'].get('state') not in ('dismiss', 'known')]
    assess_pool.sort(
        key=lambda a: (
            len(sample_posts(store.posts(a['key']))) < 3,
            (a.get('profile') or {}).get('status') == 'validated' and not a.get('assessment_stale'),
            not a.get('manual'),
            -len(a.get('topic_clues') or []),
            a['key'],
        )
    )
    for a in assess_pool[:limit]:
        if (store.root / 'cancel').exists():
            break
        status(store, 'DeepSeek正在核对候选证据：' + a['name'], stage='assessing')
        posts = store.posts(a['key'])
        profile = evaluator.run(a, posts)
        data = store.get('author', a['key'])
        if profile.get('gate_passed') is False:
            data.update(profile=profile, assessment_stale=False, last_assessed_at=now())
            store.author(data)
            mark_rejected(store, a['key'], profile.get('gate_rejection_reason') or profile.get('reason'))
            continue
        comparison = (
            evaluator.run(a, posts, 'compare', selected)
            if profile.get('status') == 'validated' and selected
            else dict(status='pending', reason='需先完成候选画像与种子对照')
        )
        verification = verify_author_claims(
            store, service, data, posts, evaluator=evaluator, allow_network=allow_network_prices
        )
        data.update(
            profile=profile,
            comparison=comparison,
            verification=verification,
            assessment_stale=False,
            comparison_stale=False,
            last_assessed_at=now(),
        )
        if verification.get('guidance_grade') == 'verified_weak_or_contrarian':
            store.author(data)
            mark_rejected(store, a['key'], verification.get('grade_reason'))
            continue
        if (
            verification.get('guidance_grade') == 'verified_effective'
            or (profile.get('status') == 'validated' and profile.get('gate_passed') and profile.get('confidence') == 'medium')
        ):
            data['pool_state'] = 'verified_watch'
        store.author(data)
    result = dict(
        id=now(),
        stage='assess',
        model=config.get('model'),
        calls=evaluator.calls,
        reserved_token_upper_estimate=evaluator.reserved,
        seed_comparison_keys=[a['key'] for a in selected],
        version=VERSION,
    )
    store.put('run', result['id'], result)
    status(store, '评估结束：有效证据、实证战绩、样本不足或自动过滤状态已分别保存', stage='idle')
    return result
