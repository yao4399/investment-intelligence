#!/usr/bin/env python3
"""
Fetch the latest Weibo post for a target user.


The script uses Weibo's mobile timeline endpoint. Public profiles often work
without a cookie, but Weibo may require login or rate-limit anonymous requests.
If that happens, pass a browser cookie with --cookie or WEIBO_COOKIE.
"""

from __future__ import annotations

import argparse
import datetime as dt
import email.utils
import html
import http.client
import http.cookiejar
import json
import os
import re
import sys
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import asdict, dataclass
from typing import Any


DEFAULT_UID = os.getenv("WEIBO_UID", "")
DEFAULT_SCREEN_NAME = "示例账号"
MOBILE_TIMELINE_URL = "https://m.weibo.cn/api/container/getIndex"
MOBILE_HOME_URL = "https://m.weibo.cn/"
VISITOR_GEN_URL = "https://visitor.passport.weibo.cn/visitor/genvisitor"
VISITOR_SET_URL = "https://visitor.passport.weibo.cn/visitor/visitor"
WEB_MYMBLOG_URL = "https://weibo.com/ajax/statuses/mymblog"


@dataclass
class WeiboPost:
    post_id: str
    bid: str
    user_id: str
    screen_name: str
    created_at: str
    created_at_iso: str | None
    source: str
    text: str
    url: str
    reposts_count: int
    comments_count: int
    attitudes_count: int
    is_pinned: bool


class WeiboCrawlerError(RuntimeError):
    pass


def strip_html(raw_text: str) -> str:
    text = re.sub(r"<br\s*/?>", "\n", raw_text, flags=re.IGNORECASE)
    text = re.sub(r"<[^>]+>", "", text)
    return html.unescape(text).replace("\u200b", "").strip()


def parse_weibo_time(value: str) -> str | None:
    """Convert Weibo's created_at string to ISO-8601 when possible."""
    if not value:
        return None

    try:
        parsed = email.utils.parsedate_to_datetime(value)
    except (TypeError, ValueError):
        return None

    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=dt.timezone.utc)
    return parsed.astimezone().isoformat(timespec="seconds")


def browser_headers(uid: str, cookie: str | None = None) -> dict[str, str]:
    headers = {
        "Accept": "application/json, text/plain, */*",
        "Accept-Language": "zh-CN,zh;q=0.9,en;q=0.8",
        "MWeibo-Pwa": "1",
        "Referer": f"https://m.weibo.cn/u/{uid}",
        "User-Agent": (
            "Mozilla/5.0 (iPhone; CPU iPhone OS 17_0 like Mac OS X) "
            "AppleWebKit/605.1.15 (KHTML, like Gecko) Version/17.0 "
            "Mobile/15E148 Safari/604.1"
        ),
        "X-Requested-With": "XMLHttpRequest",
    }
    if cookie:
        headers["Cookie"] = cookie
    return headers


def desktop_headers(uid: str, cookie: str | None = None) -> dict[str, str]:
    headers = {
        "Accept": "application/json, text/plain, */*",
        "Accept-Language": "zh-CN,zh;q=0.9,en;q=0.8",
        "Client-Version": "v2.47.63",
        "Referer": f"https://weibo.com/u/{uid}",
        "User-Agent": (
            "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
            "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0 Safari/537.36"
        ),
        "X-Requested-With": "XMLHttpRequest",
    }
    if cookie:
        headers["Cookie"] = cookie
    return headers


def build_request(uid: str, page: int, cookie: str | None) -> urllib.request.Request:
    query = urllib.parse.urlencode(
        {
            "type": "uid",
            "value": uid,
            "containerid": f"107603{uid}",
            "page": page,
        }
    )
    headers = browser_headers(uid, cookie)
    return urllib.request.Request(f"{MOBILE_TIMELINE_URL}?{query}", headers=headers)


def build_web_mymblog_request(uid: str, page: int, cookie: str | None) -> urllib.request.Request:
    query = urllib.parse.urlencode({"uid": uid, "page": page, "feature": 0})
    return urllib.request.Request(f"{WEB_MYMBLOG_URL}?{query}", headers=desktop_headers(uid, cookie))


def build_opener(*, direct: bool = False) -> urllib.request.OpenerDirector:
    cookie_jar = http.cookiejar.CookieJar()
    if direct:
        return urllib.request.build_opener(
            urllib.request.ProxyHandler({}),
            urllib.request.HTTPCookieProcessor(cookie_jar),
        )
    return urllib.request.build_opener(urllib.request.HTTPCookieProcessor(cookie_jar))


def warm_up_session(
    opener: urllib.request.OpenerDirector,
    uid: str,
    cookie: str | None,
    timeout: float,
) -> None:
    """Visit browser pages first so Weibo can attach visitor cookies."""
    for url in (MOBILE_HOME_URL, f"https://m.weibo.cn/u/{uid}"):
        request = urllib.request.Request(url, headers=browser_headers(uid, cookie))
        try:
            with opener.open(request, timeout=timeout) as response:
                response.read(1024)
        except (urllib.error.URLError, http.client.HTTPException, TimeoutError, OSError):
            # The timeline request below reports the actionable error.
            pass


def parse_jsonp_callback(payload: str, callback_name: str) -> dict[str, Any]:
    pattern = rf"{re.escape(callback_name)}\((.*)\)\s*;?\s*$"
    match = re.search(pattern, payload)
    if not match:
        raise WeiboCrawlerError(f"Unexpected visitor callback response: {payload[:160]}")
    return json.loads(match.group(1))


def acquire_visitor_session(
    opener: urllib.request.OpenerDirector,
    uid: str,
    timeout: float,
) -> None:
    """Create an anonymous Weibo visitor session for .weibo.cn."""
    headers = browser_headers(uid)
    headers["Referer"] = f"https://m.weibo.cn/u/{uid}"

    gen_request = urllib.request.Request(
        VISITOR_GEN_URL,
        data=b"cb=gen_callback",
        headers=headers,
        method="POST",
    )
    try:
        with opener.open(gen_request, timeout=timeout) as response:
            payload = response.read().decode("utf-8", errors="replace")
    except (urllib.error.URLError, http.client.HTTPException, TimeoutError, OSError) as exc:
        raise WeiboCrawlerError(f"Could not create a Weibo visitor session: {exc}") from exc

    data = parse_jsonp_callback(payload, "gen_callback")
    if data.get("retcode") != 20000000 or "data" not in data:
        raise WeiboCrawlerError(f"Weibo visitor session was rejected: {data.get('msg', data)}")

    tid = data["data"].get("tid")
    confidence = str(data["data"].get("confidence", 100))
    if not tid:
        raise WeiboCrawlerError("Weibo visitor session did not include a tid.")

    query = urllib.parse.urlencode(
        {
            "a": "incarnate",
            "t": tid,
            "w": "2",
            "c": confidence,
            "gc": "",
            "cb": "cross_domain",
            "from": "weibo",
            "_rand": dt.datetime.now().timestamp(),
        }
    )
    set_request = urllib.request.Request(f"{VISITOR_SET_URL}?{query}", headers=headers)
    try:
        with opener.open(set_request, timeout=timeout) as response:
            payload = response.read().decode("utf-8", errors="replace")
    except (urllib.error.URLError, http.client.HTTPException, TimeoutError, OSError) as exc:
        raise WeiboCrawlerError(f"Could not activate a Weibo visitor session: {exc}") from exc

    data = parse_jsonp_callback(payload, "cross_domain")
    if data.get("retcode") != 20000000:
        raise WeiboCrawlerError(f"Weibo visitor activation was rejected: {data.get('msg', data)}")


def fetch_timeline_page(
    opener: urllib.request.OpenerDirector,
    uid: str,
    page: int,
    cookie: str | None,
    timeout: float,
) -> dict[str, Any]:
    request = build_request(uid, page, cookie)
    try:
        with opener.open(request, timeout=timeout) as response:
            charset = response.headers.get_content_charset("utf-8")
            payload = response.read().decode(charset)
    except urllib.error.HTTPError as exc:
        body = exc.read().decode("utf-8", errors="replace")
        raise WeiboCrawlerError(f"Weibo returned HTTP {exc.code}: {body[:240]}") from exc
    except (urllib.error.URLError, http.client.HTTPException, TimeoutError, OSError) as exc:
        raise WeiboCrawlerError(f"Could not reach Weibo: {exc}") from exc

    try:
        data = json.loads(payload)
    except json.JSONDecodeError as exc:
        raise WeiboCrawlerError(f"Weibo returned non-JSON data: {payload[:240]}") from exc

    if data.get("ok") not in (1, True):
        message = data.get("msg") or data.get("message") or json.dumps(data, ensure_ascii=False)[:500]
        raise WeiboCrawlerError(f"Weibo API did not return a successful response: {message}")
    return data


def fetch_web_mymblog_page(
    opener: urllib.request.OpenerDirector,
    uid: str,
    page: int,
    cookie: str | None,
    timeout: float,
) -> dict[str, Any]:
    request = build_web_mymblog_request(uid, page, cookie)
    try:
        with opener.open(request, timeout=timeout) as response:
            payload = response.read().decode("utf-8", errors="replace")
    except urllib.error.HTTPError as exc:
        body = exc.read().decode("utf-8", errors="replace")
        raise WeiboCrawlerError(f"Web ajax returned HTTP {exc.code}: {body[:240]}") from exc
    except (urllib.error.URLError, http.client.HTTPException, TimeoutError, OSError) as exc:
        raise WeiboCrawlerError(f"Could not reach Weibo web ajax: {exc}") from exc

    try:
        data = json.loads(payload)
    except json.JSONDecodeError as exc:
        raise WeiboCrawlerError(f"Web ajax returned non-JSON data: {payload[:240]}") from exc

    ok = data.get("ok")
    if ok not in (1, True, None):
        message = data.get("msg") or data.get("message") or json.dumps(data, ensure_ascii=False)[:500]
        raise WeiboCrawlerError(f"Web ajax did not return a successful response: {message}")

    statuses = data.get("data", {}).get("list")
    if statuses is None:
        statuses = data.get("list")
    if not isinstance(statuses, list):
        raise WeiboCrawlerError(f"Web ajax response did not include a status list: {json.dumps(data, ensure_ascii=False)[:500]}")

    cards = [{"card_type": 9, "mblog": status} for status in statuses if isinstance(status, dict)]
    total = data.get("data", {}).get("total") or data.get("total")
    return {
        "ok": 1,
        "data": {
            "cardlistInfo": {
                "containerid": f"107603{uid}",
                "total": total if isinstance(total, int) else len(cards),
                "page": page + 1,
            },
            "cards": cards,
        },
        "_strategy": "web_ajax_mymblog",
    }


def fetch_timeline_page_with_strategies(
    opener: urllib.request.OpenerDirector,
    uid: str,
    page: int,
    cookie: str | None,
    timeout: float,
    *,
    cookie_jar_path: str | None = None,
) -> dict[str, Any]:
    failures: list[str] = []

    strategies = [
        ("mobile_api", lambda: fetch_timeline_page(opener, uid, page, cookie, timeout)),
    ]
    if page == 1 and not cookie:
        strategies.append(
            (
                "mobile_api_after_new_visitor_session",
                lambda: _fetch_after_new_visitor_session(opener, uid, page, timeout, cookie_jar_path),
            )
        )
    strategies.append(("web_ajax_mymblog", lambda: fetch_web_mymblog_page(opener, uid, page, cookie, timeout)))

    for name, strategy in strategies:
        try:
            data = strategy()
            data["_strategy"] = data.get("_strategy") or name
            return data
        except WeiboCrawlerError as exc:
            failures.append(f"{name}: {exc}")

    raise WeiboCrawlerError("All fetch strategies failed; " + " | ".join(failures))


def _fetch_after_new_visitor_session(
    opener: urllib.request.OpenerDirector,
    uid: str,
    page: int,
    timeout: float,
    cookie_jar_path: str | None,
) -> dict[str, Any]:
    acquire_visitor_session(opener, uid, timeout)
    if cookie_jar_path:
        for handler in opener.handlers:
            jar = getattr(handler, "cookiejar", None)
            if jar is not None and hasattr(jar, "save"):
                jar.save(ignore_discard=True, ignore_expires=True)
                break
    return fetch_timeline_page(opener, uid, page, None, timeout)


def card_to_post(card: dict[str, Any], fallback_uid: str) -> WeiboPost | None:
    mblog = card.get("mblog")
    if not isinstance(mblog, dict):
        return None

    user = mblog.get("user") if isinstance(mblog.get("user"), dict) else {}
    user_id = str(user.get("id") or user.get("idstr") or fallback_uid)
    bid = str(mblog.get("bid") or mblog.get("mblogid") or "")
    post_id = str(mblog.get("id") or mblog.get("idstr") or mblog.get("mid") or "")
    url_key = bid or post_id

    if not url_key:
        return None

    profile_type_id = str(card.get("profile_type_id") or "").lower()
    itemid = str(card.get("itemid") or "").lower()
    card_type_name = str(card.get("card_type_name") or "")
    is_pinned = bool(
        mblog.get("isTop")
        or card_type_name == "置顶"
        or "top" in profile_type_id
        or "top" in itemid
    )

    return WeiboPost(
        post_id=post_id,
        bid=bid,
        user_id=user_id,
        screen_name=str(user.get("screen_name") or DEFAULT_SCREEN_NAME),
        created_at=str(mblog.get("created_at") or ""),
        created_at_iso=parse_weibo_time(str(mblog.get("created_at") or "")),
        source=strip_html(str(mblog.get("source") or "")),
        text=strip_html(str(mblog.get("text_raw") or mblog.get("text") or "")),
        url=f"https://weibo.com/{user_id}/{url_key}",
        reposts_count=int(mblog.get("reposts_count") or 0),
        comments_count=int(mblog.get("comments_count") or 0),
        attitudes_count=int(mblog.get("attitudes_count") or 0),
        is_pinned=is_pinned,
    )


def fetch_latest_post(
    uid: str = DEFAULT_UID,
    *,
    cookie: str | None = None,
    include_pinned: bool = False,
    pages: int = 2,
    timeout: float = 12,
) -> WeiboPost:
    posts: list[WeiboPost] = []
    opener = build_opener()
    warm_up_session(opener, uid, cookie, timeout)
    if not cookie:
        acquire_visitor_session(opener, uid, timeout)

    for page in range(1, pages + 1):
        data = fetch_timeline_page(opener, uid, page, cookie, timeout)
        cards = data.get("data", {}).get("cards", [])
        if not isinstance(cards, list):
            continue
        for card in cards:
            if isinstance(card, dict):
                post = card_to_post(card, uid)
                if post:
                    posts.append(post)

    if not posts:
        raise WeiboCrawlerError("No posts were found in Weibo's response.")

    candidates = posts if include_pinned else [post for post in posts if not post.is_pinned]
    if not candidates:
        raise WeiboCrawlerError("Only pinned posts were found. Retry with --include-pinned.")

    return candidates[0]


def render_text(post: WeiboPost) -> str:
    created = post.created_at_iso or post.created_at
    pinned = " 是" if post.is_pinned else " 否"
    return "\n".join(
        [
            f"博主: {post.screen_name} ({post.user_id})",
            f"时间: {created}",
            f"来源: {post.source or '-'}",
            f"置顶: {pinned}",
            f"链接: {post.url}",
            f"转评赞: {post.reposts_count}/{post.comments_count}/{post.attitudes_count}",
            "",
            post.text,
        ]
    )


def parse_args(argv: list[str]) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Fetch 示例账号's latest Weibo post.")
    parser.add_argument("--uid", required=True, help="Weibo UID")
    parser.add_argument("--cookie", default=os.getenv("WEIBO_COOKIE"), help="Optional Weibo cookie.")
    parser.add_argument(
        "--include-pinned",
        action="store_true",
        help="Allow pinned posts to be returned as the latest item.",
    )
    parser.add_argument("--pages", type=int, default=2, help="Timeline pages to scan, default: 2")
    parser.add_argument("--timeout", type=float, default=12, help="HTTP timeout seconds, default: 12")
    parser.add_argument("--json", action="store_true", help="Print machine-readable JSON.")
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv or sys.argv[1:])

    try:
        post = fetch_latest_post(
            args.uid,
            cookie=args.cookie,
            include_pinned=args.include_pinned,
            pages=max(1, args.pages),
            timeout=args.timeout,
        )
    except WeiboCrawlerError as exc:
        print(f"抓取失败: {exc}", file=sys.stderr)
        print(
            "提示: 如果微博要求登录，请从浏览器复制 weibo.com 或 m.weibo.cn 的 Cookie，"
            "然后用 --cookie 或 WEIBO_COOKIE 传入。",
            file=sys.stderr,
        )
        return 1

    if args.json:
        print(json.dumps(asdict(post), ensure_ascii=False, indent=2))
    else:
        print(render_text(post))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
